"""Deterministic agent-runner tests: ToolGate allow/refuse/approval without Docker or network."""

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from typing import cast

import pytest
from pydantic_ai import ModelResponse, RunContext, ToolCallPart
from pydantic_ai.messages import ModelMessage, TextPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.toolsets import AbstractToolset, FunctionToolset
from pydantic_ai.usage import RequestUsage
from tests.support.fakes import (
    FakeClock,
    FakeConfigSource,
    InMemoryAuditRepository,
    InMemoryHitlRepository,
    InMemoryRunRepository,
    SequentialIdGenerator,
    make_hitl_service,
    make_keyed_draft,
)
from tests.support.fixtures import (
    MINIMAL_OUTPUT_SCHEMA,
    NOTES_OUTPUT_SCHEMA,
    TEST_OUTPUT_SCHEMA,
    assert_valid_output,
    make_test_snapshot,
)
from tests.support.llm_stub import MINIMAL_ARGS, REPORT_ARGS

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import AgentExecutionError
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ports import (
    AgentBudgetExceededOutcome,
    AgentOutcome,
    AgentPausedOutcome,
    AgentResume,
    AgentTask,
    DeferredDecision,
    RunUsageObserver,
)
from agent_runtime.application.run_worker import RunWorker
from agent_runtime.application.tool_gate import ToolGate
from agent_runtime.domain.agent_config import AgentId, ModelConfig
from agent_runtime.domain.audit import AuditEventType
from agent_runtime.domain.budgets import BudgetLimit, RunBudget, RunUsage
from agent_runtime.domain.hitl import HitlKind, HitlStatus
from agent_runtime.domain.json import JsonValue
from agent_runtime.domain.runs import IdempotencyKey, RunId, RunStatus
from agent_runtime.domain.tools import (
    PolicyDecision,
    PolicyEngine,
    RiskTier,
    ToolRegistry,
    ToolSelection,
    ToolSpec,
)
from agent_runtime.infrastructure.agent_runner import (
    AsyncioDeadlineScheduler,
    PydanticAIAgentRunner,
)
from agent_runtime.infrastructure.tool_gate_toolset import AgentRunDeps, wrap_with_gate

RUN_ID = RunId("00000000-0000-4000-8000-000000000001")
TASK_ID = IdempotencyKey("runner-task-1")
TEST_INSTRUCTIONS = "UNIT_AGENT_INSTRUCTIONS_MARKER: follow the snapshotted config."
INVALID_REPORT_ARGS: dict[str, object] = {
    "summary": "",
    "entities": [],
    "observations": [],
    "sources": [],
    "raw_provider_marker": "RAW_PROVIDER_TEXT_MUST_NOT_LEAK",
}


class ScriptedModel:
    """FunctionModel script: emits configured tool calls per turn, then final_result."""

    def __init__(
        self,
        turns: list[list[tuple[str, str, dict[str, object]]]],
        *,
        final_args: dict[str, object] | None = None,
        final_args_sequence: list[dict[str, object]] | None = None,
    ) -> None:
        self._turns = turns
        self._index = 0
        self._final_calls = 0
        if final_args_sequence is not None:
            self._final_args_sequence = final_args_sequence
        else:
            self._final_args_sequence = [final_args if final_args is not None else REPORT_ARGS]
        self.seen_tools: list[set[str]] = []
        self.seen_output_parameters: list[list[dict[str, object]]] = []
        self.seen_instructions: list[str] = []
        self.seen_model_settings: list[dict[str, object]] = []
        self.seen_thinking: list[object] = []
        self.tool_returns: list[list[ToolReturnPart]] = []

    def _response(self, parts: list[ToolCallPart]) -> ModelResponse:
        return ModelResponse(
            parts=parts,
            usage=RequestUsage(input_tokens=10, output_tokens=2),
        )

    def __call__(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.seen_tools.append({tool.name for tool in info.function_tools})
        self.seen_output_parameters.append(
            [dict(tool.parameters_json_schema) for tool in info.output_tools]
        )
        self.seen_instructions.append(info.instructions or "")
        self.seen_model_settings.append(dict(info.model_settings or {}))
        self.seen_thinking.append(info.model_request_parameters.thinking)
        last = messages[-1]
        self.tool_returns.append([part for part in last.parts if isinstance(part, ToolReturnPart)])
        if self._index < len(self._turns):
            turn = self._turns[self._index]
            self._index += 1
            return self._response(
                [ToolCallPart(name, args, tool_call_id=call_id) for call_id, name, args in turn]
            )
        index = min(self._final_calls, len(self._final_args_sequence) - 1)
        args = self._final_args_sequence[index]
        self._final_calls += 1
        return self._response(
            [ToolCallPart("final_result", args, tool_call_id=f"call_final_{self._final_calls}")]
        )


class ManualDeadlineScheduler:
    """Deterministic DeadlineScheduler fake fired explicitly by tests."""

    def __init__(self) -> None:
        self.delays: list[float] = []
        self._callbacks: list[Callable[[], None] | None] = []

    def schedule(self, delay_s: float, callback: Callable[[], None]) -> Callable[[], None]:
        index = len(self._callbacks)
        self._callbacks.append(callback)
        self.delays.append(delay_s)

        def cancel() -> None:
            if index < len(self._callbacks):
                self._callbacks[index] = None

        return cancel

    def fire_due(self) -> None:
        """Invoke every still-scheduled callback once."""
        callbacks = [callback for callback in self._callbacks if callback is not None]
        self._callbacks = [None] * len(self._callbacks)
        for callback in callbacks:
            callback()

    def has_active(self) -> bool:
        """Whether any scheduled callback has not been cancelled or fired."""
        return any(callback is not None for callback in self._callbacks)


class RunnerHarness:
    def __init__(self, script: ScriptedModel) -> None:
        self.clock = FakeClock()
        self.audit_repository = InMemoryAuditRepository()
        self.hitl_repository = InMemoryHitlRepository()
        ids = SequentialIdGenerator()
        self.audit = AuditService(self.audit_repository, self.clock)
        self.runs = InMemoryRunRepository(
            clock=self.clock,
            hitl_repository=self.hitl_repository,
            audit_repository=self.audit_repository,
        )
        self.deadline_scheduler = ManualDeadlineScheduler()
        self.hitl = HitlService(
            self.hitl_repository,
            self.clock,
            ids,
            audit=self.audit,
            runs=self.runs,
        )
        self.policy = PolicyEngine(
            ToolRegistry(
                [
                    ToolSpec(
                        name="read_tool",
                        server_id="filesystem",
                        risk_tier=RiskTier.READ_ONLY,
                        policy=PolicyDecision.ALLOW,
                    ),
                    ToolSpec(
                        name="write_tool",
                        server_id="filesystem",
                        risk_tier=RiskTier.NON_IDEMPOTENT_WRITE,
                        policy=PolicyDecision.REQUIRE_APPROVAL,
                        verifier="memory.open_nodes",
                    ),
                    ToolSpec(
                        name="denied_tool",
                        server_id="filesystem",
                        risk_tier=RiskTier.READ_ONLY,
                        policy=PolicyDecision.DENY,
                    ),
                    ToolSpec(
                        name="human_tool",
                        server_id="filesystem",
                        risk_tier=RiskTier.HUMAN_ONLY,
                        policy=PolicyDecision.HUMAN_ONLY,
                    ),
                ]
            )
        )
        self.gate = ToolGate(policy=self.policy, audit=self.audit, hitl=self.hitl)
        self.calls: list[tuple[str, dict[str, object]]] = []
        calls = self.calls

        async def read_tool(ctx: RunContext[AgentRunDeps], path: str) -> str:
            del ctx
            calls.append(("read_tool", {"path": path}))
            return f"content of {path}"

        async def write_tool(ctx: RunContext[AgentRunDeps], name: str) -> str:
            del ctx
            calls.append(("write_tool", {"name": name}))
            return f"wrote {name}"

        async def denied_tool(ctx: RunContext[AgentRunDeps], value: str) -> str:
            del ctx
            calls.append(("denied_tool", {"value": value}))
            return "must never execute"

        async def human_tool(ctx: RunContext[AgentRunDeps], value: str) -> str:
            del ctx
            calls.append(("human_tool", {"value": value}))
            return "must never execute"

        self.inner: FunctionToolset[AgentRunDeps] = FunctionToolset(
            tools=[read_tool, write_tool, denied_tool, human_tool], id="fake-server"
        )

        def toolset_factory(
            server_id: str, url: str, gate: ToolGate
        ) -> AbstractToolset[AgentRunDeps]:
            assert server_id == "filesystem"
            assert url == "http://fake/mcp"
            return wrap_with_gate(self.inner, server_id=server_id, gate=gate)

        self.runner = PydanticAIAgentRunner(
            gate=self.gate,
            model_factory=lambda _config: FunctionModel(script),
            mcp_servers={"filesystem": "http://fake/mcp"},
            toolset_factory=toolset_factory,
            deadline_scheduler=self.deadline_scheduler,
        )

    def task_for(
        self,
        instructions: str = TEST_INSTRUCTIONS,
        output_schema: dict[str, JsonValue] | None = None,
        model: ModelConfig | None = None,
        mcp_servers: tuple[str, ...] = ("filesystem",),
        tools: tuple[str, ...] = (),
        budget: RunBudget | None = None,
        wall_clock_elapsed_s: float = 0.0,
        usage_observer: RunUsageObserver | None = None,
    ) -> AgentTask:
        required_servers = ("filesystem",) if mcp_servers or tools else ()
        return AgentTask(
            run_id=RUN_ID,
            idempotency_key=TASK_ID,
            input="test task",
            budget=budget if budget is not None else RunBudget(),
            agent_id=AgentId("default"),
            instructions=instructions,
            output_schema=(output_schema if output_schema is not None else TEST_OUTPUT_SCHEMA),
            model=model if model is not None else ModelConfig(name="deepseek-flash"),
            tool_selection=ToolSelection(
                servers=frozenset(mcp_servers),
                tools=frozenset(tools),
            ),
            required_servers=required_servers,
            wall_clock_elapsed_s=wall_clock_elapsed_s,
            usage_observer=usage_observer,
        )

    async def run(
        self,
        instructions: str = TEST_INSTRUCTIONS,
        output_schema: dict[str, JsonValue] | None = None,
        model: ModelConfig | None = None,
        mcp_servers: tuple[str, ...] = ("filesystem",),
        tools: tuple[str, ...] = (),
        budget: RunBudget | None = None,
        wall_clock_elapsed_s: float = 0.0,
        usage_observer: RunUsageObserver | None = None,
    ) -> object:
        return await self.runner.run(
            self.task_for(
                instructions,
                output_schema,
                model,
                mcp_servers,
                tools,
                budget=budget,
                wall_clock_elapsed_s=wall_clock_elapsed_s,
                usage_observer=usage_observer,
            )
        )

    async def resume(
        self,
        conversation: JsonValue,
        decisions: tuple[DeferredDecision, ...],
        *,
        mcp_servers: tuple[str, ...] = ("filesystem",),
        budget: RunBudget | None = None,
        wall_clock_elapsed_s: float = 0.0,
        usage_observer: RunUsageObserver | None = None,
    ) -> object:
        return await self.runner.resume(
            self.task_for(
                mcp_servers=mcp_servers,
                budget=budget,
                wall_clock_elapsed_s=wall_clock_elapsed_s,
                usage_observer=usage_observer,
            ),
            AgentResume(conversation=conversation, message_history=[], decisions=decisions),
        )


async def test_allow_tool_executes_through_gate_and_is_audited() -> None:
    script = ScriptedModel([[("call_read", "read_tool", {"path": "/data/books.md"})]])
    harness = RunnerHarness(script)

    result = await harness.run()

    assert isinstance(result, AgentOutcome)
    assert_valid_output(NOTES_OUTPUT_SCHEMA, result.output)
    assert result.output["summary"] == REPORT_ARGS["summary"]
    assert harness.calls == [("read_tool", {"path": "/data/books.md"})]
    events = harness.audit_repository.events
    assert [event.event_type for event in events] == [AuditEventType.TOOL_CALLED]
    assert events[0].tool_name == "read_tool"
    assert events[0].actor == "read_tool"
    assert script.seen_tools == [{"read_tool", "write_tool"}, {"read_tool", "write_tool"}]
    return_part = script.tool_returns[1][0]
    assert return_part.tool_name == "read_tool"
    assert return_part.content == "content of /data/books.md"
    output_schema_params = script.seen_output_parameters[0][0]
    properties = cast(dict[str, object], output_schema_params["properties"])
    assert "summary" in properties
    assert "sources" in properties


async def test_denied_unknown_and_human_only_tools_never_execute_and_model_gets_refusals() -> None:
    script = ScriptedModel(
        [
            [
                ("call_denied", "denied_tool", {"value": "x"}),
                ("call_human", "human_tool", {"value": "y"}),
                ("call_unknown", "hallucinated_tool", {"value": "z"}),
            ]
        ]
    )
    harness = RunnerHarness(script)

    result = await harness.run()

    assert isinstance(result, AgentOutcome)
    assert_valid_output(NOTES_OUTPUT_SCHEMA, result.output)
    assert harness.calls == []
    events = harness.audit_repository.events
    assert [event.event_type for event in events] == [AuditEventType.POLICY_DENIED] * 3
    assert {event.tool_name for event in events} == {
        "denied_tool",
        "human_tool",
        "hallucinated_tool",
    }
    reasons = {event.tool_name: event.payload["reason"] for event in events}
    assert reasons == {
        "denied_tool": "policy_denied",
        "human_tool": "human_only",
        "hallucinated_tool": "unknown_tool",
    }
    refusals: list[dict[str, object]] = []
    for part in script.tool_returns[1]:
        content = part.content
        assert isinstance(content, dict)
        refusals.append(cast(dict[str, object], content))
    assert len(refusals) == 3
    for refusal in refusals:
        assert set(refusal) == {"tool", "code", "message", "next_action"}
        assert refusal["message"]
        assert refusal["next_action"]
    by_tool = {str(refusal["tool"]): refusal for refusal in refusals}
    assert by_tool["denied_tool"]["code"] == "policy_denied"
    assert by_tool["human_tool"]["code"] == "human_only"
    assert by_tool["hallucinated_tool"]["code"] == "unknown_tool"
    assert all(seen == {"read_tool", "write_tool"} for seen in script.seen_tools)


async def test_write_attempt_pauses_with_pending_hitl_and_never_executes_tool() -> None:
    script = ScriptedModel(
        [
            [
                ("call_read", "read_tool", {"path": "/data/books.md"}),
                ("call_write", "write_tool", {"name": "Dune"}),
            ]
        ]
    )
    harness = RunnerHarness(script)

    result = await harness.run()

    assert isinstance(result, AgentPausedOutcome)
    assert harness.calls == [("read_tool", {"path": "/data/books.md"})]
    assert len(result.approvals) == 1
    approval = result.approvals[0]
    assert approval.tool_call_id == "call_write"
    assert approval.tool_name == "write_tool"
    assert approval.args == {"name": "Dune"}
    assert isinstance(result.conversation, dict)
    assert "deferred_tool_requests" in result.conversation
    assert isinstance(result.message_history, list)

    pending = await harness.hitl.list_by_status(HitlStatus.PENDING)
    assert len(pending) == 1
    request = pending[0]
    assert request.kind is HitlKind.APPROVAL
    assert request.tool_name == "write_tool"
    assert request.tool_call_id == "call_write"
    assert request.payload == {"args": {"name": "Dune"}}
    assert request.expires_at is not None
    assert request.expires_at - request.created_at == timedelta(hours=24)

    event_types = [event.event_type for event in harness.audit_repository.events]
    assert event_types == [
        AuditEventType.TOOL_CALLED,
        AuditEventType.POLICY_APPROVAL_REQUIRED,
        AuditEventType.HITL_REQUESTED,
    ]
    assert "Dune" not in json.dumps(harness.audit_repository.events[1].payload, ensure_ascii=False)


async def test_resume_approved_write_executes_once_and_returns_final_output() -> None:
    script = ScriptedModel([[("call_write", "write_tool", {"name": "Dune"})]])
    harness = RunnerHarness(script)
    paused = await harness.run()
    assert isinstance(paused, AgentPausedOutcome)
    assert harness.calls == []
    assert paused.usage.steps == 1
    assert paused.usage.input_tokens == 10
    assert paused.usage.output_tokens == 2
    assert isinstance(paused.message_history, list)
    paused_history_len = len(paused.message_history)
    assert paused_history_len >= 2

    result = await harness.resume(
        paused.conversation,
        (DeferredDecision(tool_call_id="call_write", approved=True, decided_by="user"),),
    )

    assert isinstance(result, AgentOutcome)
    assert_valid_output(NOTES_OUTPUT_SCHEMA, result.output)
    assert result.usage.steps == paused.usage.steps + 1
    assert result.usage.input_tokens == paused.usage.input_tokens + 10
    assert result.usage.output_tokens == paused.usage.output_tokens + 2
    assert isinstance(result.message_history, list)
    assert len(result.message_history) > paused_history_len
    assert harness.calls == [("write_tool", {"name": "Dune"})]
    assert len(await harness.hitl.list_by_status(HitlStatus.PENDING)) == 1
    last_returns = script.tool_returns[-1]
    assert [part.tool_name for part in last_returns] == ["write_tool"]
    assert last_returns[0].content == "wrote Dune"
    events = harness.audit_repository.events
    assert [event.event_type for event in events] == [
        AuditEventType.POLICY_APPROVAL_REQUIRED,
        AuditEventType.HITL_REQUESTED,
        AuditEventType.TOOL_CALLED,
    ]


async def test_resume_rejected_write_is_denied_to_model_and_never_executes_tool() -> None:
    script = ScriptedModel([[("call_write", "write_tool", {"name": "Dune"})]])
    harness = RunnerHarness(script)
    paused = await harness.run()
    assert isinstance(paused, AgentPausedOutcome)

    result = await harness.resume(
        paused.conversation,
        (
            DeferredDecision(
                tool_call_id="call_write",
                approved=False,
                comment="не сохранять",
                decided_by="user",
            ),
        ),
    )

    assert isinstance(result, AgentOutcome)
    assert_valid_output(NOTES_OUTPUT_SCHEMA, result.output)
    assert harness.calls == []
    last_returns = script.tool_returns[-1]
    assert [part.tool_name for part in last_returns] == ["write_tool"]
    denied_content = last_returns[0].content
    assert isinstance(denied_content, str)
    assert "Отклонено человеком" in denied_content
    assert "не сохранять" in denied_content
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.POLICY_APPROVAL_REQUIRED,
        AuditEventType.HITL_REQUESTED,
    ]


async def test_resume_requesting_second_approval_pauses_again_with_new_conversation() -> None:
    script = ScriptedModel(
        [
            [("call_write_1", "write_tool", {"name": "Dune"})],
            [("call_write_2", "write_tool", {"name": "Lisbon"})],
        ]
    )
    harness = RunnerHarness(script)
    first = await harness.run()
    assert isinstance(first, AgentPausedOutcome)

    second = await harness.resume(
        first.conversation,
        (DeferredDecision(tool_call_id="call_write_1", approved=True),),
    )

    assert isinstance(second, AgentPausedOutcome)
    assert harness.calls == [("write_tool", {"name": "Dune"})]
    assert len(second.approvals) == 1
    assert second.approvals[0].tool_call_id == "call_write_2"
    assert second.approvals[0].tool_name == "write_tool"
    assert isinstance(second.conversation, dict)
    deferred = cast(dict[str, object], second.conversation["deferred_tool_requests"])
    approvals = cast(list[object], deferred["approvals"])
    assert len(approvals) == 1
    assert cast(dict[str, object], approvals[0])["tool_call_id"] == "call_write_2"


async def test_resume_with_missing_or_invalid_conversation_raises_structured_errors() -> None:
    script = ScriptedModel([])
    harness = RunnerHarness(script)

    with pytest.raises(AgentExecutionError) as missing_exc:
        await harness.runner.resume(
            harness.task_for(),
            AgentResume(conversation=None, message_history=[], decisions=()),
        )
    assert missing_exc.value.code == "resume_state_missing"

    with pytest.raises(AgentExecutionError) as marker_exc:
        await harness.resume(
            {"delegation_hitl": {"agent_id": "default"}},
            (DeferredDecision(tool_call_id="call_1", approved=True),),
        )
    assert marker_exc.value.code == "resume_state_invalid"

    script2 = ScriptedModel([[("call_write", "write_tool", {"name": "Dune"})]])
    harness2 = RunnerHarness(script2)
    paused = await harness2.run()
    assert isinstance(paused, AgentPausedOutcome)
    with pytest.raises(AgentExecutionError) as missing_decision_exc:
        await harness2.resume(paused.conversation, ())
    assert missing_decision_exc.value.code == "resume_state_invalid"


async def test_first_model_request_hides_denied_human_only_and_refusal_tools() -> None:
    script = ScriptedModel([])
    harness = RunnerHarness(script)

    result = await harness.run()

    assert isinstance(result, AgentOutcome)
    assert_valid_output(NOTES_OUTPUT_SCHEMA, result.output)
    assert script.seen_tools == [{"read_tool", "write_tool"}]
    assert TEST_INSTRUCTIONS in script.seen_instructions[0]


async def test_runner_uses_task_snapshotted_instructions_for_each_run() -> None:
    script = ScriptedModel([])
    harness = RunnerHarness(script)

    await harness.run(instructions="FIRST_SNAPSHOT_INSTRUCTIONS")
    await harness.run(instructions="SECOND_SNAPSHOT_INSTRUCTIONS")

    assert len(script.seen_instructions) == 2
    assert "FIRST_SNAPSHOT_INSTRUCTIONS" in script.seen_instructions[0]
    assert "SECOND_SNAPSHOT_INSTRUCTIONS" not in script.seen_instructions[0]
    assert "SECOND_SNAPSHOT_INSTRUCTIONS" in script.seen_instructions[1]


async def test_runner_builds_output_tool_dynamically_from_the_task_snapshot_schema() -> None:
    minimal_script = ScriptedModel([], final_args=MINIMAL_ARGS)
    minimal_harness = RunnerHarness(minimal_script)

    minimal_result = await minimal_harness.run(output_schema=MINIMAL_OUTPUT_SCHEMA)

    assert isinstance(minimal_result, AgentOutcome)
    assert_valid_output(MINIMAL_OUTPUT_SCHEMA, minimal_result.output)
    assert minimal_result.output == MINIMAL_ARGS
    minimal_params = minimal_script.seen_output_parameters[0][0]
    minimal_properties = cast(dict[str, object], minimal_params["properties"])
    assert set(minimal_properties) == {"answer", "confidence"}
    assert minimal_params["required"] == ["answer"]
    assert "summary" not in minimal_properties

    notes_script = ScriptedModel([])
    notes_harness = RunnerHarness(notes_script)
    notes_result = await notes_harness.run(output_schema=NOTES_OUTPUT_SCHEMA)
    assert isinstance(notes_result, AgentOutcome)
    assert_valid_output(NOTES_OUTPUT_SCHEMA, notes_result.output)
    notes_params = notes_script.seen_output_parameters[0][0]
    notes_properties = cast(dict[str, object], notes_params["properties"])
    assert "summary" in notes_properties
    assert "answer" not in notes_properties


async def test_schema_validation_error_is_returned_to_model_and_retried() -> None:
    script = ScriptedModel(
        [],
        final_args_sequence=[INVALID_REPORT_ARGS, dict(REPORT_ARGS)],
    )
    harness = RunnerHarness(script)

    result = await harness.run()

    assert isinstance(result, AgentOutcome)
    assert_valid_output(NOTES_OUTPUT_SCHEMA, result.output)
    assert result.output["summary"] == REPORT_ARGS["summary"]
    assert len(script.seen_output_parameters) == 2
    assert script.tool_returns[1], "model must receive the schema validation error on retry"
    retry_text = json.dumps(
        [str(part.content) for part in script.tool_returns[1]], ensure_ascii=False
    )
    assert "json_schema_mismatch" in retry_text
    assert "summary" in retry_text


async def test_exhausted_retries_raise_invalid_output_with_history_and_usage() -> None:
    script = ScriptedModel([], final_args=INVALID_REPORT_ARGS)
    harness = RunnerHarness(script)

    with pytest.raises(AgentExecutionError) as exc_info:
        await harness.run()

    error = exc_info.value
    assert error.code == "invalid_output"
    assert (
        error.message == "Model output did not match the Agent Profile output_schema after retries"
    )
    assert "NotesReport" not in error.message
    assert "RAW_PROVIDER_TEXT_MUST_NOT_LEAK" not in error.message
    assert isinstance(error.message_history, list)
    assert error.message_history
    assert error.usage is not None
    assert error.usage.steps >= 1
    assert error.usage.input_tokens > 0
    assert error.usage.output_tokens > 0


async def test_tool_selection_hides_unselected_registered_tools_and_refuses_attempts() -> None:
    script = ScriptedModel(
        [
            [
                ("call_read", "read_tool", {"path": "/data/books.md"}),
                ("call_write", "write_tool", {"name": "Dune"}),
            ]
        ]
    )
    harness = RunnerHarness(script)

    result = await harness.run(mcp_servers=(), tools=("read_tool",))

    assert isinstance(result, AgentOutcome)
    assert harness.calls == [("read_tool", {"path": "/data/books.md"})]
    assert script.seen_tools == [{"read_tool"}, {"read_tool"}]
    events = harness.audit_repository.events
    assert [event.event_type for event in events] == [
        AuditEventType.TOOL_CALLED,
        AuditEventType.POLICY_DENIED,
    ]
    denied = events[1]
    assert denied.tool_name == "write_tool"
    assert denied.payload["reason"] == "not_selected_by_profile"
    assert denied.payload["decision"] == "deny"
    refusal = script.tool_returns[1][1].content
    assert isinstance(refusal, dict)
    assert cast(dict[str, object], refusal)["code"] == "tool_unavailable"


async def test_runner_passes_snapshot_model_to_factory_and_applies_settings() -> None:
    script = ScriptedModel([])
    clock = FakeClock()
    audit_repository = InMemoryAuditRepository()
    policy = PolicyEngine(ToolRegistry([]))
    audit = AuditService(audit_repository, clock)
    gate = ToolGate(policy=policy, audit=audit, hitl=make_hitl_service(clock))
    seen_models: list[ModelConfig] = []

    def model_factory(config: ModelConfig) -> FunctionModel:
        seen_models.append(config)
        return FunctionModel(script, profile={"supports_thinking": True})

    runner = PydanticAIAgentRunner(gate=gate, model_factory=model_factory)
    model_config = ModelConfig(name="alt-model", thinking=True, temperature=0.35)

    result = await runner.run(
        AgentTask(
            run_id=RUN_ID,
            idempotency_key=TASK_ID,
            input="test task",
            budget=RunBudget(),
            agent_id=AgentId("default"),
            instructions=TEST_INSTRUCTIONS,
            output_schema=TEST_OUTPUT_SCHEMA,
            model=model_config,
        )
    )

    assert isinstance(result, AgentOutcome)
    assert seen_models == [model_config]
    assert script.seen_model_settings[0]["temperature"] == 0.35
    assert script.seen_thinking[0] is True


async def test_runner_fails_with_structured_error_when_selected_mcp_server_has_no_endpoint() -> (
    None
):
    script = ScriptedModel([])
    clock = FakeClock()
    audit = AuditService(InMemoryAuditRepository(), clock)
    gate = ToolGate(
        policy=PolicyEngine(ToolRegistry([])),
        audit=audit,
        hitl=make_hitl_service(clock),
    )
    runner = PydanticAIAgentRunner(
        gate=gate,
        model_factory=lambda _config: FunctionModel(script),
        mcp_servers={},
    )

    with pytest.raises(AgentExecutionError) as exc_info:
        await runner.run(
            AgentTask(
                run_id=RUN_ID,
                idempotency_key=TASK_ID,
                input="test task",
                budget=RunBudget(),
                agent_id=AgentId("default"),
                instructions=TEST_INSTRUCTIONS,
                output_schema=TEST_OUTPUT_SCHEMA,
                model=ModelConfig(name="deepseek-flash"),
                required_servers=("filesystem",),
            )
        )

    error = exc_info.value
    assert error.code == "mcp_server_unavailable"
    assert "filesystem" in error.message


async def test_runner_reports_unreachable_mcp_server_as_mcp_server_unavailable() -> None:
    script = ScriptedModel([])
    clock = FakeClock()
    audit = AuditService(InMemoryAuditRepository(), clock)
    gate = ToolGate(
        policy=PolicyEngine(ToolRegistry([])),
        audit=audit,
        hitl=make_hitl_service(clock),
    )
    runner = PydanticAIAgentRunner(
        gate=gate,
        model_factory=lambda _config: FunctionModel(script),
        mcp_servers={"filesystem": "http://127.0.0.1:1/mcp"},
    )

    with pytest.raises(AgentExecutionError) as exc_info:
        await runner.run(
            AgentTask(
                run_id=RUN_ID,
                idempotency_key=TASK_ID,
                input="test task",
                budget=RunBudget(),
                agent_id=AgentId("default"),
                instructions=TEST_INSTRUCTIONS,
                output_schema=TEST_OUTPUT_SCHEMA,
                model=ModelConfig(name="deepseek-flash"),
                tool_selection=ToolSelection(servers=frozenset({"filesystem"})),
                required_servers=("filesystem",),
            )
        )

    error = exc_info.value
    assert error.code == "mcp_server_unavailable"
    assert "unreachable" in error.message


class RecordingUsageObserver:
    """RunUsageObserver fake recording the cumulative usage snapshots it receives."""

    def __init__(self) -> None:
        self.snapshots: list[RunUsage] = []

    async def record(self, usage: RunUsage) -> None:
        self.snapshots.append(usage)


async def test_successful_run_within_budget_completes_unchanged() -> None:
    script = ScriptedModel([])
    harness = RunnerHarness(script)
    observer = RecordingUsageObserver()

    result = await harness.run(
        budget=RunBudget(max_steps=2, max_tokens=12, max_wall_clock_s=60.0),
        usage_observer=observer,
    )

    assert isinstance(result, AgentOutcome)
    assert_valid_output(NOTES_OUTPUT_SCHEMA, result.output)
    assert result.usage.steps == 1
    assert result.usage.input_tokens == 10
    assert result.usage.output_tokens == 2
    assert len(observer.snapshots) == 1
    assert observer.snapshots[0] == result.usage
    assert harness.deadline_scheduler.delays == [60.0]
    assert not harness.deadline_scheduler.has_active()


async def test_run_at_exact_step_and_token_boundary_completes_normally() -> None:
    script = ScriptedModel([[("call_read", "read_tool", {"path": "/data/books.md"})]])
    harness = RunnerHarness(script)
    observer = RecordingUsageObserver()

    result = await harness.run(
        budget=RunBudget(max_steps=2, max_tokens=24, max_wall_clock_s=60.0),
        usage_observer=observer,
    )

    assert isinstance(result, AgentOutcome)
    assert_valid_output(NOTES_OUTPUT_SCHEMA, result.output)
    assert result.usage.steps == 2
    assert result.usage.input_tokens == 20
    assert result.usage.output_tokens == 4
    assert harness.calls == [("read_tool", {"path": "/data/books.md"})]
    assert [snapshot.steps for snapshot in observer.snapshots] == [1, 2]
    assert not harness.deadline_scheduler.has_active()


async def test_step_limit_stops_agent_loop_and_returns_budget_outcome() -> None:
    script = ScriptedModel(
        [
            [("call_read_1", "read_tool", {"path": "/data/a.md"})],
            [("call_read_2", "read_tool", {"path": "/data/b.md"})],
            [("call_read_3", "read_tool", {"path": "/data/c.md"})],
        ]
    )
    harness = RunnerHarness(script)
    observer = RecordingUsageObserver()

    result = await harness.run(
        budget=RunBudget(max_steps=2),
        usage_observer=observer,
    )

    assert isinstance(result, AgentBudgetExceededOutcome)
    assert result.limit is BudgetLimit.STEPS
    assert result.error.code == "step_limit_exceeded"
    assert result.output is not None
    assert result.output["partial"] is True
    assert result.usage.steps == 2
    assert result.usage.input_tokens == 20
    assert result.usage.output_tokens == 4
    assert len(harness.calls) == 2
    assert [snapshot.steps for snapshot in observer.snapshots] == [1, 2]
    assert isinstance(result.message_history, list)
    assert result.message_history


async def test_token_limit_accounts_from_usage_and_returns_budget_outcome() -> None:
    script = ScriptedModel([[("call_read", "read_tool", {"path": "/data/books.md"})]])
    harness = RunnerHarness(script)
    observer = RecordingUsageObserver()

    result = await harness.run(
        budget=RunBudget(max_steps=5, max_tokens=15),
        usage_observer=observer,
    )

    assert isinstance(result, AgentBudgetExceededOutcome)
    assert result.limit is BudgetLimit.TOKENS
    assert result.error.code == "token_limit_exceeded"
    assert result.output is not None
    assert result.output["partial"] is True
    assert result.usage.steps == 2
    assert result.usage.input_tokens == 20
    assert result.usage.output_tokens == 4
    assert harness.calls == [("read_tool", {"path": "/data/books.md"})]
    assert observer.snapshots
    assert observer.snapshots[0].steps == 1
    assert observer.snapshots[0].input_tokens == 10
    assert observer.snapshots[0].output_tokens == 2


class BlockingModel:
    """Scripted model that blocks until cancelled, signalling when the request started."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, _messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        self.started.set()
        await self.release.wait()
        return ModelResponse(parts=[TextPart("too late")])


async def test_wall_clock_deadline_interrupts_long_model_step() -> None:
    model = BlockingModel()
    clock = FakeClock()
    audit = AuditService(InMemoryAuditRepository(), clock)
    gate = ToolGate(
        policy=PolicyEngine(ToolRegistry([])),
        audit=audit,
        hitl=make_hitl_service(clock),
    )
    scheduler = ManualDeadlineScheduler()
    runner = PydanticAIAgentRunner(
        gate=gate,
        model_factory=lambda _config: FunctionModel(model),
        deadline_scheduler=scheduler,
    )

    run_task = asyncio.create_task(
        runner.run(
            AgentTask(
                run_id=RUN_ID,
                idempotency_key=TASK_ID,
                input="test task",
                budget=RunBudget(max_steps=5, max_wall_clock_s=2.5),
                agent_id=AgentId("default"),
                instructions=TEST_INSTRUCTIONS,
                output_schema=TEST_OUTPUT_SCHEMA,
                model=ModelConfig(name="deepseek-flash"),
            )
        )
    )
    await model.started.wait()
    assert scheduler.delays == [2.5]
    scheduler.fire_due()
    result = await asyncio.wait_for(run_task, timeout=2.0)

    assert isinstance(result, AgentBudgetExceededOutcome)
    assert result.limit is BudgetLimit.WALL_CLOCK
    assert result.error.code == "wall_clock_limit_exceeded"
    assert result.output == {"partial": True}
    assert result.usage.steps == 0
    assert isinstance(result.message_history, list)
    assert result.message_history
    assert not scheduler.has_active()


async def test_asyncio_deadline_scheduler_fires_and_cancels_callbacks() -> None:
    scheduler = AsyncioDeadlineScheduler()
    fired = asyncio.Event()
    scheduler.schedule(0.0, fired.set)
    await asyncio.wait_for(fired.wait(), timeout=1.0)

    cancelled = asyncio.Event()
    cancel = scheduler.schedule(3600.0, cancelled.set)
    cancel()
    assert not cancelled.is_set()


async def test_exhausted_wall_clock_stops_before_any_model_request() -> None:
    script = ScriptedModel([])
    harness = RunnerHarness(script)

    result = await harness.run(
        budget=RunBudget(max_steps=5, max_wall_clock_s=10.0),
        wall_clock_elapsed_s=10.0,
    )

    assert isinstance(result, AgentBudgetExceededOutcome)
    assert result.limit is BudgetLimit.WALL_CLOCK
    assert result.error.code == "wall_clock_limit_exceeded"
    assert script.seen_tools == []


async def test_resume_from_hitl_enforces_persisted_step_budget_before_next_step() -> None:
    script = ScriptedModel([[("call_write", "write_tool", {"name": "Dune"})]])
    harness = RunnerHarness(script)
    paused = await harness.run()
    assert isinstance(paused, AgentPausedOutcome)

    result = await harness.resume(
        paused.conversation,
        (DeferredDecision(tool_call_id="call_write", approved=True, decided_by="user"),),
        budget=RunBudget(max_steps=1),
    )

    assert isinstance(result, AgentBudgetExceededOutcome)
    assert result.limit is BudgetLimit.STEPS
    assert result.error.code == "step_limit_exceeded"
    assert result.usage == paused.usage
    assert harness.calls == []
    assert result.output is not None
    assert result.output["partial"] is True


async def test_resume_from_hitl_enforces_persisted_token_budget() -> None:
    script = ScriptedModel([[("call_write", "write_tool", {"name": "Dune"})]])
    harness = RunnerHarness(script)
    paused = await harness.run()
    assert isinstance(paused, AgentPausedOutcome)

    result = await harness.resume(
        paused.conversation,
        (DeferredDecision(tool_call_id="call_write", approved=True, decided_by="user"),),
        budget=RunBudget(max_steps=5, max_tokens=11),
    )

    assert isinstance(result, AgentBudgetExceededOutcome)
    assert result.limit is BudgetLimit.TOKENS
    assert result.error.code == "token_limit_exceeded"
    assert result.usage == paused.usage
    assert harness.calls == []


async def test_resume_from_hitl_with_remaining_steps_exceeds_budget_during_later_turn() -> None:
    script = ScriptedModel(
        [
            [("call_write", "write_tool", {"name": "Dune"})],
            [("call_read", "read_tool", {"path": "/data/books.md"})],
        ]
    )
    harness = RunnerHarness(script)
    budget = RunBudget(max_steps=2, max_tokens=100)
    draft = replace(
        make_keyed_draft(
            "00000000-0000-4000-8000-0000000000a1",
            "resume-steps-key",
            "Save Dune",
            harness.clock,
        ),
        budget=budget,
        profile_snapshot=make_test_snapshot(mcp_servers=("filesystem",)),
    )
    run, _ = await harness.runs.create_if_absent(draft)
    worker = RunWorker(
        harness.runs,
        harness.runner,
        harness.clock,
        FakeConfigSource(),
        agent_id=AgentId("default"),
        hitl=harness.hitl,
        audit=harness.audit,
    )

    assert await worker.process_next() is True
    waiting = harness.runs.runs_by_id[run.id]
    assert waiting.status is RunStatus.WAITING_HITL
    assert waiting.usage.steps == 1
    pending = await harness.hitl.list_by_status(HitlStatus.PENDING)
    assert len(pending) == 1
    await harness.hitl.resolve_approval(
        pending[0].id, approved=True, comment=None, decided_by="user"
    )

    assert await worker.process_next() is True

    exceeded = harness.runs.runs_by_id[run.id]
    assert exceeded.status is RunStatus.BUDGET_EXCEEDED
    assert exceeded.error is not None
    assert exceeded.error.code == "step_limit_exceeded"
    assert exceeded.output is not None
    assert exceeded.output["partial"] is True
    assert "tool_calls" in exceeded.output
    assert exceeded.usage.steps == 2
    assert exceeded.usage.input_tokens == 20
    assert exceeded.usage.output_tokens == 4
    assert exceeded.finished_at is not None
    budget_events = [
        event
        for event in harness.audit_repository.events
        if event.event_type is AuditEventType.BUDGET_EXCEEDED
    ]
    assert len(budget_events) == 1
    assert budget_events[0].payload["limit"] == "steps"
    assert budget_events[0].payload["error_code"] == "step_limit_exceeded"
    assert budget_events[0].payload["usage"] == {
        "steps": 2,
        "input_tokens": 20,
        "output_tokens": 4,
    }


async def test_resume_from_hitl_with_remaining_tokens_exceeds_budget_during_later_turn() -> None:
    script = ScriptedModel(
        [
            [("call_write", "write_tool", {"name": "Dune"})],
            [("call_read", "read_tool", {"path": "/data/books.md"})],
        ]
    )
    harness = RunnerHarness(script)
    budget = RunBudget(max_steps=5, max_tokens=20)
    draft = replace(
        make_keyed_draft(
            "00000000-0000-4000-8000-0000000000a2",
            "resume-tokens-key",
            "Save Dune",
            harness.clock,
        ),
        budget=budget,
        profile_snapshot=make_test_snapshot(mcp_servers=("filesystem",)),
    )
    run, _ = await harness.runs.create_if_absent(draft)
    worker = RunWorker(
        harness.runs,
        harness.runner,
        harness.clock,
        FakeConfigSource(),
        agent_id=AgentId("default"),
        hitl=harness.hitl,
        audit=harness.audit,
    )

    assert await worker.process_next() is True
    assert harness.runs.runs_by_id[run.id].usage.steps == 1
    pending = await harness.hitl.list_by_status(HitlStatus.PENDING)
    assert len(pending) == 1
    await harness.hitl.resolve_approval(
        pending[0].id, approved=True, comment=None, decided_by="user"
    )

    assert await worker.process_next() is True

    exceeded = harness.runs.runs_by_id[run.id]
    assert exceeded.status is RunStatus.BUDGET_EXCEEDED
    assert exceeded.error is not None
    assert exceeded.error.code == "token_limit_exceeded"
    assert exceeded.output is not None
    assert exceeded.output["partial"] is True
    assert "tool_calls" in exceeded.output
    assert exceeded.usage.steps == 2
    assert exceeded.usage.input_tokens == 20
    assert exceeded.usage.output_tokens == 4
    budget_events = [
        event
        for event in harness.audit_repository.events
        if event.event_type is AuditEventType.BUDGET_EXCEEDED
    ]
    assert len(budget_events) == 1
    assert budget_events[0].payload["limit"] == "tokens"
    assert budget_events[0].payload["error_code"] == "token_limit_exceeded"


async def test_resume_from_hitl_enforces_wall_clock_elapsed_before_next_step() -> None:
    script = ScriptedModel([[("call_write", "write_tool", {"name": "Dune"})]])
    harness = RunnerHarness(script)
    paused = await harness.run()
    assert isinstance(paused, AgentPausedOutcome)

    result = await harness.resume(
        paused.conversation,
        (DeferredDecision(tool_call_id="call_write", approved=True, decided_by="user"),),
        budget=RunBudget(max_steps=5, max_wall_clock_s=10.0),
        wall_clock_elapsed_s=10.0,
    )

    assert isinstance(result, AgentBudgetExceededOutcome)
    assert result.limit is BudgetLimit.WALL_CLOCK
    assert result.error.code == "wall_clock_limit_exceeded"
    assert harness.calls == []


async def test_runner_rejects_unsupported_mcp_endpoint_scheme_as_mcp_server_unavailable() -> None:
    script = ScriptedModel([])
    clock = FakeClock()
    audit = AuditService(InMemoryAuditRepository(), clock)
    gate = ToolGate(
        policy=PolicyEngine(ToolRegistry([])),
        audit=audit,
        hitl=make_hitl_service(clock),
    )
    runner = PydanticAIAgentRunner(
        gate=gate,
        model_factory=lambda _config: FunctionModel(script),
        mcp_servers={"filesystem": "ws://127.0.0.1:1/mcp"},
    )

    with pytest.raises(AgentExecutionError) as exc_info:
        await runner.run(
            AgentTask(
                run_id=RUN_ID,
                idempotency_key=TASK_ID,
                input="test task",
                budget=RunBudget(),
                agent_id=AgentId("default"),
                instructions=TEST_INSTRUCTIONS,
                output_schema=TEST_OUTPUT_SCHEMA,
                model=ModelConfig(name="deepseek-flash"),
                tool_selection=ToolSelection(servers=frozenset({"filesystem"})),
                required_servers=("filesystem",),
            )
        )

    error = exc_info.value
    assert error.code == "mcp_server_unavailable"
    assert "unsupported endpoint" in error.message
