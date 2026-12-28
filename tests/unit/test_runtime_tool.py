"""Runtime Tool delegate_to_agent: selection, MCP-free execution, structured errors and audit."""

from typing import cast

from pydantic_ai import ModelResponse, ToolCallPart
from pydantic_ai.messages import ModelMessage, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage
from tests.support.fakes import (
    FakeClock,
    FakeConfigSource,
    InMemoryAuditRepository,
    InMemoryHitlRepository,
    InMemoryLedgerRepository,
    InMemoryRunRepository,
    RecordingA2AClient,
    SequentialIdGenerator,
    make_hitl_service,
    make_profile_document,
)
from tests.support.fixtures import (
    MINIMAL_OUTPUT_SCHEMA,
    TEST_PROMPT_KEY,
    assert_valid_output,
    build_profile_yaml,
    make_test_snapshot,
)

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.delegation import DelegationService, DelegationTargetResolver
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ledger_service import LedgerService
from agent_runtime.application.ports import (
    A2ADelegationResult,
    AgentOutcome,
    AgentPausedOutcome,
    AgentResult,
    AgentResume,
    AgentTask,
    DeferredCall,
    DeferredCallDecision,
)
from agent_runtime.application.run_worker import RunWorker
from agent_runtime.application.tool_gate import ToolGate
from agent_runtime.domain.a2a import A2ATaskState, derive_delegation_key
from agent_runtime.domain.agent_config import AgentId, ModelConfig
from agent_runtime.domain.audit import AuditEventType
from agent_runtime.domain.hitl import HitlKind, HitlStatus
from agent_runtime.domain.runs import (
    IdempotencyKey,
    RunBudget,
    RunDraft,
    RunId,
    RunStatus,
)
from agent_runtime.domain.tools import (
    PolicyDecision,
    PolicyEngine,
    RiskTier,
    ToolRegistry,
    ToolSelection,
    ToolSpec,
)
from agent_runtime.infrastructure.agent_runner import PydanticAIAgentRunner

RUN_ID = RunId("00000000-0000-4000-8000-0000000000aa")
TASK_ID = IdempotencyKey("coordinator-task-1")
FINAL_ARGS: dict[str, object] = {"answer": "aggregated child answer", "confidence": 0.9}
WAITING_CHILD_RUN_ID = "00000000-0000-4000-8000-0000000000cc"
EXPECTED_DELEGATION_HITL_CONVERSATION: dict[str, object] = {
    "delegation_hitl": {
        "agent_id": "minimal",
        "child_run_id": WAITING_CHILD_RUN_ID,
        "status": "waiting_hitl",
        "code": "child_waiting_hitl",
        "message": "Delegated Run is waiting for human input (approval required).",
    }
}


class ScriptedModel:
    def __init__(self, turns: list[list[tuple[str, str, dict[str, object]]]]) -> None:
        self._turns = turns
        self._index = 0
        self.seen_tools: list[set[str]] = []
        self.tool_returns: list[list[ToolReturnPart]] = []

    def __call__(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.seen_tools.append({tool.name for tool in info.function_tools})
        self.tool_returns.append(
            [part for part in messages[-1].parts if isinstance(part, ToolReturnPart)]
        )
        if self._index < len(self._turns):
            turn = self._turns[self._index]
            self._index += 1
            return ModelResponse(
                parts=[
                    ToolCallPart(name, args, tool_call_id=call_id) for call_id, name, args in turn
                ],
                usage=RequestUsage(input_tokens=10, output_tokens=2),
            )
        return ModelResponse(
            parts=[ToolCallPart("final_result", FINAL_ARGS, tool_call_id="call_final")],
            usage=RequestUsage(input_tokens=10, output_tokens=2),
        )


class CoordinatorHarness:
    def __init__(
        self,
        script: ScriptedModel,
        *,
        client: RecordingA2AClient | None = None,
        selected_tools: tuple[str, ...] = ("delegate_to_agent",),
    ) -> None:
        self.clock = FakeClock()
        self.audit_repository = InMemoryAuditRepository()
        ids = SequentialIdGenerator()
        audit = AuditService(self.audit_repository, self.clock)
        self.hitl_repository = InMemoryHitlRepository()
        self.runs = InMemoryRunRepository(clock=self.clock, hitl_repository=self.hitl_repository)
        self.hitl = HitlService(
            self.hitl_repository,
            self.clock,
            ids,
            audit=audit,
            runs=self.runs,
        )
        hitl = self.hitl
        registry = ToolRegistry(
            [
                ToolSpec(
                    name="delegate_to_agent",
                    server_id="runtime",
                    risk_tier=RiskTier.IDEMPOTENT_WRITE,
                    policy=PolicyDecision.ALLOW,
                    verifier="delegate_to_agent",
                    runtime=True,
                ),
                ToolSpec(
                    name="ask_human",
                    server_id="runtime",
                    risk_tier=RiskTier.READ_ONLY,
                    policy=PolicyDecision.ALLOW,
                    runtime=True,
                ),
                ToolSpec(
                    name="read_text_file",
                    server_id="filesystem",
                    risk_tier=RiskTier.READ_ONLY,
                    policy=PolicyDecision.ALLOW,
                ),
            ]
        )
        self.ledger_repository = InMemoryLedgerRepository()
        self.ledger = LedgerService(
            repository=self.ledger_repository,
            audit=audit,
            clock=self.clock,
            ids=ids,
        )
        self.gate = ToolGate(
            policy=PolicyEngine(registry), audit=audit, hitl=hitl, ledger=self.ledger
        )
        source = FakeConfigSource()
        source.configs["agent.profile.minimal"] = make_profile_document(
            "minimal",
            build_profile_yaml(
                agent_id="minimal",
                prompt={"key": TEST_PROMPT_KEY, "label": "latest"},
                output_schema=MINIMAL_OUTPUT_SCHEMA,
            ),
        )
        self.client = client or RecordingA2AClient(
            result=A2ADelegationResult(
                task_id="00000000-0000-4000-8000-0000000000cc",
                state=A2ATaskState.COMPLETED,
                output={"answer": "MINIMAL_OUTPUT: child answer", "confidence": 0.9},
            )
        )
        delegation = DelegationService(
            resolver=DelegationTargetResolver(source, a2a_port=8123),
            client=self.client,
        )
        self.runner = PydanticAIAgentRunner(
            gate=self.gate,
            model_factory=lambda _config: FunctionModel(script),
            mcp_servers={},
            delegation=delegation,
        )
        self.selection = ToolSelection(tools=frozenset(selected_tools))

    async def run_result(self) -> AgentResult:
        return await self.runner.run(
            AgentTask(
                run_id=RUN_ID,
                idempotency_key=TASK_ID,
                input="Delegate the task",
                budget=RunBudget(),
                agent_id=AgentId("coordinator"),
                instructions="COORDINATOR_INSTRUCTIONS_MARKER",
                output_schema=MINIMAL_OUTPUT_SCHEMA,
                model=ModelConfig(name="deepseek-flash"),
                tool_selection=self.selection,
                required_servers=(),
            )
        )

    async def run(self) -> AgentOutcome:
        result = await self.run_result()
        assert isinstance(result, AgentOutcome)
        return result

    def task(self) -> AgentTask:
        return AgentTask(
            run_id=RUN_ID,
            idempotency_key=TASK_ID,
            input="Ask the human",
            budget=RunBudget(),
            agent_id=AgentId("coordinator"),
            instructions="COORDINATOR_INSTRUCTIONS_MARKER",
            output_schema=MINIMAL_OUTPUT_SCHEMA,
            model=ModelConfig(name="deepseek-flash"),
            tool_selection=self.selection,
            required_servers=(),
        )

    async def resume_result(self, resume: AgentResume) -> AgentResult:
        return await self.runner.resume(self.task(), resume)


def _waiting_child_harness() -> tuple[CoordinatorHarness, ScriptedModel]:
    script = ScriptedModel(
        [
            [
                (
                    "call_delegate",
                    "delegate_to_agent",
                    {"agent_id": "minimal", "task": "write something"},
                )
            ]
        ]
    )
    harness = CoordinatorHarness(
        script,
        client=RecordingA2AClient(
            result=A2ADelegationResult(
                task_id=WAITING_CHILD_RUN_ID,
                state=A2ATaskState.INPUT_REQUIRED,
                output=None,
            )
        ),
    )
    return harness, script


async def test_selected_delegate_tool_executes_without_mcp_and_audits_child_link() -> None:
    script = ScriptedModel(
        [[("call_delegate", "delegate_to_agent", {"agent_id": "minimal", "task": "  answer  "})]]
    )
    harness = CoordinatorHarness(script)

    result = await harness.run()

    assert_valid_output(MINIMAL_OUTPUT_SCHEMA, result.output)
    assert script.seen_tools == [{"delegate_to_agent"}, {"delegate_to_agent"}]
    assert len(harness.client.calls) == 1
    call = harness.client.calls[0]
    assert call["agent_card_url"] == "http://agent-minimal:8123/.well-known/agent-card.json"
    assert call["text"] == "answer"
    assert call["metadata"] == {
        "idempotency_key": call["message_id"],
        "parent_run_id": str(RUN_ID),
    }
    assert call["message_id"] == derive_delegation_key(
        parent_run_id=RUN_ID, agent_id=AgentId("minimal"), idempotency_key="call_delegate"
    )
    # Runtime-owned delegation keeps its own A2A idempotency and is not wrapped in tool_ledger.
    assert harness.ledger_repository.entries == {}
    tool_return = script.tool_returns[1][0]
    assert tool_return.tool_name == "delegate_to_agent"
    content = tool_return.content
    assert isinstance(content, dict)
    payload = cast(dict[str, object], content)
    assert payload == {
        "ok": True,
        "agent_id": "minimal",
        "task_id": "00000000-0000-4000-8000-0000000000cc",
        "child_run_id": "00000000-0000-4000-8000-0000000000cc",
        "status": "completed",
        "output": {"answer": "MINIMAL_OUTPUT: child answer", "confidence": 0.9},
    }
    events = harness.audit_repository.events
    assert [event.event_type for event in events] == [AuditEventType.TOOL_CALLED]
    event = events[0]
    assert event.tool_name == "delegate_to_agent"
    assert event.actor == "delegate_to_agent"
    assert event.payload == {
        "decision": "allow",
        "risk_tier": "idempotent_write",
        "target_agent_id": "minimal",
        "child_run_id": "00000000-0000-4000-8000-0000000000cc",
        "task_id": "00000000-0000-4000-8000-0000000000cc",
        "delegation_ok": True,
        "child_status": "completed",
    }


async def test_unselected_delegate_tool_is_hidden_and_refused_without_a2a_call() -> None:
    script = ScriptedModel(
        [[("call_delegate", "delegate_to_agent", {"agent_id": "minimal", "task": "answer"})]]
    )
    harness = CoordinatorHarness(script, selected_tools=())

    result = await harness.run()

    assert_valid_output(MINIMAL_OUTPUT_SCHEMA, result.output)
    assert script.seen_tools == [set(), set()]
    assert harness.client.calls == []
    refusal = script.tool_returns[1][0].content
    assert isinstance(refusal, dict)
    assert cast(dict[str, object], refusal)["code"] == "tool_unavailable"
    events = harness.audit_repository.events
    assert [event.event_type for event in events] == [AuditEventType.POLICY_DENIED]
    assert events[0].tool_name == "delegate_to_agent"
    assert events[0].payload["reason"] == "not_selected_by_profile"


async def test_unknown_agent_returns_structured_error_and_parent_run_does_not_crash() -> None:
    script = ScriptedModel(
        [[("call_delegate", "delegate_to_agent", {"agent_id": "ghost", "task": "answer"})]]
    )
    harness = CoordinatorHarness(script)

    result = await harness.run()

    assert_valid_output(MINIMAL_OUTPUT_SCHEMA, result.output)
    assert harness.client.calls == []
    content = script.tool_returns[1][0].content
    assert isinstance(content, dict)
    payload = cast(dict[str, object], content)
    assert payload["ok"] is False
    error = cast(dict[str, object], payload["error"])
    assert error["code"] == "agent_not_found"
    events = harness.audit_repository.events
    assert [event.event_type for event in events] == [AuditEventType.TOOL_CALLED]
    assert events[0].payload["target_agent_id"] == "ghost"
    assert events[0].payload["delegation_ok"] is False
    assert events[0].payload["error_code"] == "agent_not_found"


async def test_distinct_tool_call_ids_with_identical_task_create_distinct_a2a_messages() -> None:
    script = ScriptedModel(
        [
            [("call_a", "delegate_to_agent", {"agent_id": "minimal", "task": "same task"})],
            [("call_b", "delegate_to_agent", {"agent_id": "minimal", "task": "same task"})],
        ]
    )
    harness = CoordinatorHarness(script)

    await harness.run()

    assert len(harness.client.calls) == 2
    first, second = harness.client.calls
    assert first["text"] == second["text"] == "same task"
    assert first["message_id"] != second["message_id"]
    assert first["message_id"] == derive_delegation_key(
        parent_run_id=RUN_ID, agent_id=AgentId("minimal"), idempotency_key="call_a"
    )
    assert second["message_id"] == derive_delegation_key(
        parent_run_id=RUN_ID, agent_id=AgentId("minimal"), idempotency_key="call_b"
    )


async def test_explicit_same_idempotency_key_reuses_the_same_a2a_message_id() -> None:
    script = ScriptedModel(
        [
            [
                (
                    "call_a",
                    "delegate_to_agent",
                    {"agent_id": "minimal", "task": "same task", "idempotency_key": "shared"},
                )
            ],
            [
                (
                    "call_b",
                    "delegate_to_agent",
                    {"agent_id": "minimal", "task": "same task", "idempotency_key": "shared"},
                )
            ],
        ]
    )
    harness = CoordinatorHarness(script)

    await harness.run()

    assert len(harness.client.calls) == 2
    first, second = harness.client.calls
    expected = derive_delegation_key(
        parent_run_id=RUN_ID, agent_id=AgentId("minimal"), idempotency_key="shared"
    )
    assert first["message_id"] == second["message_id"] == expected


async def test_invalid_explicit_idempotency_key_returns_structured_error_without_a2a_call() -> None:
    script = ScriptedModel(
        [
            [
                (
                    "call_bad_key",
                    "delegate_to_agent",
                    {"agent_id": "minimal", "task": "answer", "idempotency_key": "   "},
                )
            ]
        ]
    )
    harness = CoordinatorHarness(script)

    result = await harness.run()

    assert_valid_output(MINIMAL_OUTPUT_SCHEMA, result.output)
    assert harness.client.calls == []
    content = script.tool_returns[1][0].content
    assert isinstance(content, dict)
    payload = cast(dict[str, object], content)
    assert payload["ok"] is False
    error = cast(dict[str, object], payload["error"])
    assert error["code"] == "invalid_idempotency_key"
    events = harness.audit_repository.events
    assert [event.event_type for event in events] == [AuditEventType.TOOL_CALLED]
    assert events[0].payload["error_code"] == "invalid_idempotency_key"


async def test_child_waiting_hitl_pauses_parent_without_second_model_turn() -> None:
    harness, script = _waiting_child_harness()

    result = await harness.run_result()

    assert isinstance(result, AgentPausedOutcome)
    assert result.approvals == ()
    assert result.conversation == EXPECTED_DELEGATION_HITL_CONVERSATION
    assert isinstance(result.message_history, list)
    assert result.usage.steps == 0
    assert result.usage.input_tokens == 0
    assert result.usage.output_tokens == 0
    assert len(script.seen_tools) == 1, "parent model must not get a finalizing second turn"
    assert len(harness.client.calls) == 1
    events = harness.audit_repository.events
    assert [event.event_type for event in events] == [AuditEventType.TOOL_CALLED]
    assert events[0].tool_name == "delegate_to_agent"
    assert events[0].payload == {
        "decision": "allow",
        "risk_tier": "idempotent_write",
        "target_agent_id": "minimal",
        "child_run_id": WAITING_CHILD_RUN_ID,
        "task_id": WAITING_CHILD_RUN_ID,
        "delegation_ok": False,
        "child_status": "waiting_hitl",
        "error_code": "child_waiting_hitl",
    }
    assert await harness.hitl.list_by_status(HitlStatus.PENDING) == []


async def test_worker_persists_parent_run_waiting_hitl_without_parent_hitl_request() -> None:
    harness, script = _waiting_child_harness()
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    run_id = RunId("00000000-0000-4000-8000-0000000000dd")
    snapshot = make_test_snapshot(
        agent_id=AgentId("coordinator"),
        mcp_servers=(),
        tools=("delegate_to_agent",),
    )
    await repository.create_if_absent(
        RunDraft(
            id=run_id,
            agent_id=AgentId("coordinator"),
            idempotency_key=IdempotencyKey("coord-worker-1"),
            input="COORDINATE_DELEGATE agent=minimal task=write something",
            profile_snapshot=snapshot,
            budget=RunBudget(),
            created_at=clock.now(),
        )
    )
    worker = RunWorker(
        repository,
        harness.runner,
        clock,
        FakeConfigSource(),
        agent_id=AgentId("coordinator"),
        hitl=make_hitl_service(clock, run_repository=repository),
        audit=AuditService(harness.audit_repository, clock),
    )

    assert await worker.process_next() is True

    waiting = repository.runs_by_id[run_id]
    assert waiting.status is RunStatus.WAITING_HITL
    assert waiting.output is None
    assert waiting.error is None
    assert waiting.finished_at is None
    assert waiting.conversation == EXPECTED_DELEGATION_HITL_CONVERSATION
    assert waiting.usage.steps == 0
    assert waiting.usage.input_tokens == 0
    assert waiting.usage.output_tokens == 0
    assert len(script.seen_tools) == 1
    assert await harness.hitl.list_by_status(HitlStatus.PENDING) == []
    events = harness.audit_repository.events
    assert [event.event_type for event in events] == [AuditEventType.TOOL_CALLED]
    assert events[0].payload["error_code"] == "child_waiting_hitl"
    assert events[0].payload["child_status"] == "waiting_hitl"


async def test_ask_human_pauses_into_input_hitl_and_resumes_with_answer() -> None:
    script = ScriptedModel(
        [[("call_ask", "ask_human", {"question": "Which token should be saved?"})]]
    )
    harness = CoordinatorHarness(script, selected_tools=("ask_human",))

    paused = await harness.run_result()

    assert isinstance(paused, AgentPausedOutcome)
    assert paused.approvals == ()
    assert paused.calls == (
        DeferredCall(
            tool_call_id="call_ask",
            tool_name="ask_human",
            args={"question": "Which token should be saved?"},
        ),
    )
    assert script.seen_tools == [{"ask_human"}]
    pending = await harness.hitl.list_by_status(HitlStatus.PENDING)
    assert len(pending) == 1
    request = pending[0]
    assert request.kind is HitlKind.INPUT
    assert request.tool_name == "ask_human"
    assert request.tool_call_id == "call_ask"
    assert request.payload == {"question": "Which token should be saved?"}
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.HITL_REQUESTED
    ]

    await harness.hitl.resolve_input(request.id, text="Dune", decided_by="user")
    decisions = await harness.hitl.resolved_call_decisions(RUN_ID)
    assert decisions == (
        DeferredCallDecision(tool_call_id="call_ask", result="Dune", decided_by="user"),
    )
    resumed = await harness.resume_result(
        AgentResume(
            conversation=paused.conversation,
            message_history=paused.message_history,
            call_decisions=decisions,
        )
    )

    assert isinstance(resumed, AgentOutcome)
    assert_valid_output(MINIMAL_OUTPUT_SCHEMA, resumed.output)
    assert len(script.seen_tools) == 2
    tool_return = script.tool_returns[-1][0]
    assert tool_return.tool_name == "ask_human"
    assert tool_return.content == "Dune"
    assert tool_return.answered_by == "user"
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.HITL_REQUESTED,
        AuditEventType.HITL_RESOLVED,
    ]


async def test_unselected_ask_human_is_hidden_and_refused_without_hitl() -> None:
    script = ScriptedModel(
        [[("call_ask", "ask_human", {"question": "Which token should be saved?"})]]
    )
    harness = CoordinatorHarness(script, selected_tools=())

    result = await harness.run()

    assert_valid_output(MINIMAL_OUTPUT_SCHEMA, result.output)
    assert script.seen_tools == [set(), set()]
    assert await harness.hitl.list_by_status(HitlStatus.PENDING) == []
    refusal = script.tool_returns[1][0].content
    assert isinstance(refusal, dict)
    assert cast(dict[str, object], refusal)["code"] == "tool_unavailable"


async def test_child_failed_delegation_still_returns_error_result_and_parent_completes() -> None:
    script = ScriptedModel(
        [
            [
                (
                    "call_delegate",
                    "delegate_to_agent",
                    {"agent_id": "minimal", "task": "fail this"},
                )
            ]
        ]
    )
    harness = CoordinatorHarness(
        script,
        client=RecordingA2AClient(
            result=A2ADelegationResult(
                task_id="00000000-0000-4000-8000-0000000000ee",
                state=A2ATaskState.FAILED,
                output=None,
                error_code="invalid_output",
                error_message="Model output was invalid",
            )
        ),
    )

    result = await harness.run()

    assert_valid_output(MINIMAL_OUTPUT_SCHEMA, result.output)
    assert len(script.seen_tools) == 2
    tool_return = script.tool_returns[1][0]
    content = tool_return.content
    assert isinstance(content, dict)
    payload = cast(dict[str, object], content)
    assert payload["ok"] is False
    error = cast(dict[str, object], payload["error"])
    assert error["code"] == "child_failed"
    assert error["child_error_code"] == "invalid_output"
    assert payload["status"] == "failed"
    assert await harness.hitl.list_by_status(HitlStatus.PENDING) == []
