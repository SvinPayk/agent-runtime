"""ToolGateToolset + Ledger integration through a real Pydantic AI runner harness."""

from collections.abc import Mapping
from dataclasses import replace
from datetime import timedelta
from typing import Any, cast

from pydantic_ai import ModelResponse, RunContext, ToolCallPart
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.messages import ModelMessage, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.toolsets import AbstractToolset, FunctionToolset
from pydantic_ai.usage import RequestUsage
from tests.support.fakes import (
    FakeClock,
    FakeConfigSource,
    InMemoryAuditRepository,
    InMemoryHitlRepository,
    InMemoryLedgerRepository,
    InMemoryRunRepository,
    SequentialIdGenerator,
    make_hitl_service,
    make_keyed_draft,
)
from tests.support.fixtures import (
    MINIMAL_OUTPUT_SCHEMA,
    TEST_AGENT_ID,
    assert_valid_output,
    make_test_snapshot,
)
from tests.support.llm_stub import MINIMAL_ARGS

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ledger_service import LedgerService
from agent_runtime.application.ports import (
    AgentOutcome,
    AgentPausedOutcome,
    AgentResume,
    AgentTask,
    DeferredCallDecision,
    DeferredDecision,
)
from agent_runtime.application.run_worker import RunWorker
from agent_runtime.application.tool_gate import ToolGate
from agent_runtime.domain.agent_config import AgentId, ModelConfig
from agent_runtime.domain.audit import AuditEventType
from agent_runtime.domain.hitl import HitlKind, HitlStatus
from agent_runtime.domain.ledger import (
    LedgerStatus,
    VerificationOutcome,
    VerificationResult,
)
from agent_runtime.domain.runs import (
    IdempotencyKey,
    JsonValue,
    RunBudget,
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
from agent_runtime.infrastructure.tool_gate_toolset import AgentRunDeps, wrap_with_gate

RUN_ID = RunId("00000000-0000-4000-8000-0000000000f1")
SEED_RUN_ID = RunId("00000000-0000-4000-8000-0000000000f0")
TASK_ID = "task-adapter-1"
CALL_ARGS: dict[str, object] = {"name": "Dune"}


class FakeVerifier:
    def __init__(
        self,
        outcome: VerificationOutcome = VerificationOutcome.UNKNOWN,
        *,
        result: JsonValue | None = None,
    ) -> None:
        self.outcome = outcome
        self.result = result
        self.calls: list[dict[str, object]] = []

    async def verify(
        self,
        *,
        run_id: RunId,
        tool_name: str,
        verifier: str | None,
        args: Mapping[str, object],
    ) -> VerificationResult:
        self.calls.append(
            {"run_id": run_id, "tool_name": tool_name, "verifier": verifier, "args": dict(args)}
        )
        return VerificationResult(outcome=self.outcome, result=self.result)


class ScriptedModel:
    def __init__(self, turns: list[list[tuple[str, str, dict[str, object]]]]) -> None:
        self._turns = turns
        self._index = 0
        self.tool_returns: list[list[ToolReturnPart]] = []

    def __call__(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        del info
        last = messages[-1]
        self.tool_returns.append([part for part in last.parts if isinstance(part, ToolReturnPart)])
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
            parts=[ToolCallPart("final_result", MINIMAL_ARGS, tool_call_id="call_final")],
            usage=RequestUsage(input_tokens=10, output_tokens=2),
        )


class AdapterHarness:
    def __init__(self, script: ScriptedModel, *, verifier: Any = None) -> None:
        self.clock = FakeClock(tick_s=0)
        ids = SequentialIdGenerator()
        self.audit_repository = InMemoryAuditRepository()
        self.hitl_repository = InMemoryHitlRepository()
        self.ledger_repository = InMemoryLedgerRepository()
        self.audit = AuditService(self.audit_repository, self.clock)
        audit = self.audit
        self.runs = InMemoryRunRepository(clock=self.clock, hitl_repository=self.hitl_repository)
        self.hitl = HitlService(
            self.hitl_repository,
            self.clock,
            ids,
            audit=audit,
            runs=self.runs,
        )
        hitl = self.hitl
        self.ledger = LedgerService(
            repository=self.ledger_repository,
            audit=audit,
            clock=self.clock,
            ids=ids,
        )
        registry = ToolRegistry(
            [
                ToolSpec(
                    name="write_tool",
                    server_id="memory",
                    risk_tier=RiskTier.NON_IDEMPOTENT_WRITE,
                    policy=PolicyDecision.ALLOW,
                    verifier="memory.open_nodes",
                ),
                ToolSpec(
                    name="failing_write_tool",
                    server_id="memory",
                    risk_tier=RiskTier.NON_IDEMPOTENT_WRITE,
                    policy=PolicyDecision.ALLOW,
                    verifier="memory.open_nodes",
                ),
                ToolSpec(
                    name="ambiguous_write_tool",
                    server_id="memory",
                    risk_tier=RiskTier.NON_IDEMPOTENT_WRITE,
                    policy=PolicyDecision.ALLOW,
                    verifier="memory.open_nodes",
                ),
                ToolSpec(
                    name="non_json_write_tool",
                    server_id="memory",
                    risk_tier=RiskTier.NON_IDEMPOTENT_WRITE,
                    policy=PolicyDecision.ALLOW,
                    verifier="memory.open_nodes",
                ),
                ToolSpec(
                    name="read_tool",
                    server_id="memory",
                    risk_tier=RiskTier.READ_ONLY,
                    policy=PolicyDecision.ALLOW,
                ),
                ToolSpec(
                    name="approval_tool",
                    server_id="memory",
                    risk_tier=RiskTier.NON_IDEMPOTENT_WRITE,
                    policy=PolicyDecision.REQUIRE_APPROVAL,
                    verifier="memory.open_nodes",
                ),
            ]
        )
        self.gate = ToolGate(
            policy=PolicyEngine(registry),
            audit=audit,
            hitl=hitl,
            ledger=self.ledger,
            verifier=verifier,
        )
        self.calls: list[tuple[str, dict[str, object]]] = []
        calls = self.calls

        async def write_tool(ctx: RunContext[AgentRunDeps], name: str) -> dict[str, object]:
            del ctx
            calls.append(("write_tool", {"name": name}))
            return {"ok": True, "written": name, "secret": "tool-result-secret"}

        async def failing_write_tool(ctx: RunContext[AgentRunDeps], name: str) -> str:
            del ctx
            calls.append(("failing_write_tool", {"name": name}))
            raise ToolFailed(message=f"confirmed MCP failure for {name}")

        async def ambiguous_write_tool(ctx: RunContext[AgentRunDeps], name: str) -> str:
            del ctx
            calls.append(("ambiguous_write_tool", {"name": name}))
            raise TimeoutError("secret ambiguous transport timeout")

        async def non_json_write_tool(ctx: RunContext[AgentRunDeps], name: str) -> Any:
            del ctx
            calls.append(("non_json_write_tool", {"name": name}))
            return object()

        async def read_tool(ctx: RunContext[AgentRunDeps], path: str) -> str:
            del ctx
            calls.append(("read_tool", {"path": path}))
            return f"content of {path}"

        async def approval_tool(ctx: RunContext[AgentRunDeps], name: str) -> str:
            del ctx
            calls.append(("approval_tool", {"name": name}))
            return f"approved write {name}"

        self.inner: FunctionToolset[AgentRunDeps] = FunctionToolset(
            tools=[
                write_tool,
                failing_write_tool,
                ambiguous_write_tool,
                non_json_write_tool,
                read_tool,
                approval_tool,
            ],
            id="fake-memory",
        )

        def toolset_factory(
            server_id: str, url: str, gate: ToolGate
        ) -> AbstractToolset[AgentRunDeps]:
            assert server_id == "memory"
            assert url == "http://fake/mcp"
            return wrap_with_gate(self.inner, server_id=server_id, gate=gate)

        self.runner = PydanticAIAgentRunner(
            gate=self.gate,
            model_factory=lambda _config: FunctionModel(script),
            mcp_servers={"memory": "http://fake/mcp"},
            toolset_factory=toolset_factory,
        )

    def _task(self, *, mcp_servers: tuple[str, ...] = ("memory",)) -> AgentTask:
        return AgentTask(
            run_id=RUN_ID,
            idempotency_key=IdempotencyKey(TASK_ID),
            input="adapter task",
            budget=RunBudget(),
            agent_id=AgentId("default"),
            instructions="ADAPTER_INSTRUCTIONS",
            output_schema=MINIMAL_OUTPUT_SCHEMA,
            model=ModelConfig(name="deepseek-flash"),
            tool_selection=ToolSelection(servers=frozenset(mcp_servers)),
            required_servers=mcp_servers,
        )

    async def run(self, *, mcp_servers: tuple[str, ...] = ("memory",)) -> object:
        return await self.runner.run(self._task(mcp_servers=mcp_servers))

    async def resume(
        self,
        conversation: JsonValue,
        decisions: tuple[DeferredDecision, ...],
        *,
        call_decisions: tuple[DeferredCallDecision, ...] = (),
    ) -> object:
        return await self.runner.resume(
            self._task(),
            AgentResume(
                conversation=conversation,
                message_history=[],
                decisions=decisions,
                call_decisions=call_decisions,
            ),
        )

    async def confirm_pending_verifications(
        self, *, confirmed: bool = True
    ) -> tuple[DeferredCallDecision, ...]:
        pending = await self.hitl.list_by_status(HitlStatus.PENDING)
        for request in pending:
            if request.kind is HitlKind.VERIFICATION:
                await self.hitl.resolve_verification(
                    request.id, confirmed=confirmed, comment=None, decided_by="user"
                )
        return await self.hitl.resolved_call_decisions(RUN_ID)


async def test_two_identical_write_calls_in_one_run_invoke_tool_once_and_replay_second() -> None:
    script = ScriptedModel(
        [
            [("call_write_1", "write_tool", {"name": "Dune"})],
            [("call_write_2", "write_tool", {"name": "Dune"})],
        ]
    )
    verifier = FakeVerifier(VerificationOutcome.APPLIED, result={"ok": True, "written": "Dune"})
    harness = AdapterHarness(script, verifier=verifier)

    first = await harness.run()

    assert isinstance(first, AgentPausedOutcome)
    assert first.calls[0].tool_call_id == "call_write_1"
    first_decisions = await harness.confirm_pending_verifications()
    second = await harness.resume(first.conversation, (), call_decisions=first_decisions)

    assert isinstance(second, AgentPausedOutcome)
    assert second.calls[0].tool_call_id == "call_write_2"
    second_decisions = await harness.confirm_pending_verifications()
    result = await harness.resume(second.conversation, (), call_decisions=second_decisions)

    assert isinstance(result, AgentOutcome)
    assert_valid_output(MINIMAL_OUTPUT_SCHEMA, result.output)
    assert harness.calls == [("write_tool", {"name": "Dune"})]
    first_return = script.tool_returns[1][0]
    second_return = script.tool_returns[2][0]
    assert first_return.tool_name == "write_tool"
    assert second_return.tool_name == "write_tool"
    assert first_return.content == {"ok": True, "written": "Dune"}
    assert second_return.content == {"ok": True, "written": "Dune"}
    rows = list(harness.ledger_repository.entries.values())
    assert len(rows) == 1
    assert rows[0].status is LedgerStatus.COMPLETED
    assert rows[0].attempt == 1
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.LEDGER_COMPLETED,
        AuditEventType.TOOL_CALLED,
        AuditEventType.HITL_REQUESTED,
        AuditEventType.HITL_RESOLVED,
        AuditEventType.LEDGER_REPLAYED,
        AuditEventType.HITL_REQUESTED,
        AuditEventType.HITL_RESOLVED,
    ]
    verification_requests = [
        request
        for request in harness.hitl_repository.requests.values()
        if request.kind is HitlKind.VERIFICATION
    ]
    assert len(verification_requests) == 2
    assert all(
        request.payload["read_back"]
        == {"outcome": "applied", "result": {"ok": True, "written": "Dune"}}
        for request in verification_requests
    )
    assert all(request.payload["args"] == {"name": "Dune"} for request in verification_requests)


async def test_read_tool_stays_on_plain_toolgate_path_without_ledger_rows() -> None:
    script = ScriptedModel([[("call_read", "read_tool", {"path": "/data/books.md"})]])
    harness = AdapterHarness(script)

    result = await harness.run()

    assert isinstance(result, AgentOutcome)
    assert harness.calls == [("read_tool", {"path": "/data/books.md"})]
    assert harness.ledger_repository.entries == {}
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.TOOL_CALLED
    ]


async def test_confirmed_mcp_tool_failure_marks_ledger_failed_without_tool_called() -> None:
    script = ScriptedModel([[("call_failing", "failing_write_tool", {"name": "Dune"})]])
    harness = AdapterHarness(script)

    result = await harness.run()

    assert isinstance(result, AgentOutcome)
    assert harness.calls == [("failing_write_tool", {"name": "Dune"})]
    rows = list(harness.ledger_repository.entries.values())
    assert len(rows) == 1
    assert rows[0].status is LedgerStatus.FAILED
    assert rows[0].error == {"code": "tool_execution_failed", "error_type": "ToolFailed"}
    assert rows[0].result is None
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.LEDGER_FAILED,
    ]


async def test_unapproved_write_still_pauses_before_ledger_claim() -> None:
    script = ScriptedModel([[("call_approval", "approval_tool", {"name": "Dune"})]])
    harness = AdapterHarness(script)

    result = await harness.run()

    assert isinstance(result, AgentPausedOutcome)
    assert len(result.approvals) == 1
    assert harness.calls == []
    assert harness.ledger_repository.entries == {}
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.POLICY_APPROVAL_REQUIRED,
        AuditEventType.HITL_REQUESTED,
    ]
    assert cast(dict[str, object], result.approvals[0].args) == {"name": "Dune"}


async def test_resume_approved_approval_tool_claims_ledger_completes_and_waits_verification() -> (
    None
):
    script = ScriptedModel([[("call_approval", "approval_tool", {"name": "Dune"})]])
    verifier = FakeVerifier(
        VerificationOutcome.APPLIED, result={"ok": True, "written": "approved write Dune"}
    )
    harness = AdapterHarness(script, verifier=verifier)
    paused = await harness.run()
    assert isinstance(paused, AgentPausedOutcome)
    assert harness.calls == []
    assert harness.ledger_repository.entries == {}

    verification_pause = await harness.resume(
        paused.conversation,
        (DeferredDecision(tool_call_id="call_approval", approved=True),),
    )

    assert isinstance(verification_pause, AgentPausedOutcome)
    assert len(verification_pause.calls) == 1
    assert verification_pause.calls[0].tool_name == "approval_tool"
    assert verification_pause.calls[0].tool_call_id == "call_approval"
    assert harness.calls == [("approval_tool", {"name": "Dune"})]
    rows = list(harness.ledger_repository.entries.values())
    assert len(rows) == 1
    assert rows[0].status is LedgerStatus.COMPLETED
    assert rows[0].attempt == 1
    assert rows[0].result == "approved write Dune"
    pending = [
        request
        for request in await harness.hitl.list_by_status(HitlStatus.PENDING)
        if request.kind is HitlKind.VERIFICATION
    ]
    assert len(pending) == 1
    receipt = pending[0]
    assert receipt.tool_name == "approval_tool"
    assert receipt.tool_call_id == "call_approval"
    assert receipt.payload == {
        "tool": "approval_tool",
        "args": {"name": "Dune"},
        "read_back": {
            "outcome": "applied",
            "result": {"ok": True, "written": "approved write Dune"},
        },
        "reason": "post_action_verification",
        "idempotency_key": rows[0].idempotency_key,
    }
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.POLICY_APPROVAL_REQUIRED,
        AuditEventType.HITL_REQUESTED,
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.LEDGER_COMPLETED,
        AuditEventType.TOOL_CALLED,
        AuditEventType.HITL_REQUESTED,
    ]

    call_decisions = await harness.confirm_pending_verifications()
    result = await harness.resume(
        verification_pause.conversation, (), call_decisions=call_decisions
    )

    assert isinstance(result, AgentOutcome)
    assert_valid_output(MINIMAL_OUTPUT_SCHEMA, result.output)
    assert harness.calls == [("approval_tool", {"name": "Dune"})]
    last_returns = script.tool_returns[-1]
    assert [part.tool_name for part in last_returns] == ["approval_tool"]
    assert last_returns[0].content == {"ok": True, "written": "approved write Dune"}


async def test_resume_rejected_approval_tool_never_calls_mcp_or_ledger() -> None:
    script = ScriptedModel([[("call_approval", "approval_tool", {"name": "Dune"})]])
    harness = AdapterHarness(script)
    paused = await harness.run()
    assert isinstance(paused, AgentPausedOutcome)

    result = await harness.resume(
        paused.conversation,
        (
            DeferredDecision(
                tool_call_id="call_approval",
                approved=False,
                comment="не сохранять",
            ),
        ),
    )

    assert isinstance(result, AgentOutcome)
    assert_valid_output(MINIMAL_OUTPUT_SCHEMA, result.output)
    assert harness.calls == []
    assert harness.ledger_repository.entries == {}
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.POLICY_APPROVAL_REQUIRED,
        AuditEventType.HITL_REQUESTED,
    ]
    denied_content = script.tool_returns[-1][0].content
    assert isinstance(denied_content, str)
    assert "Отклонено человеком" in denied_content
    assert "не сохранять" in denied_content


async def test_repeated_resume_replays_ledger_without_second_mcp_call_or_hitl_duplicate() -> None:
    script = ScriptedModel([[("call_approval", "approval_tool", {"name": "Dune"})]])
    harness = AdapterHarness(script)
    paused = await harness.run()
    assert isinstance(paused, AgentPausedOutcome)
    decision = (DeferredDecision(tool_call_id="call_approval", approved=True),)

    first = await harness.resume(paused.conversation, decision)
    second = await harness.resume(paused.conversation, decision)

    assert isinstance(first, AgentPausedOutcome)
    assert isinstance(second, AgentPausedOutcome)
    assert first.calls[0].tool_call_id == "call_approval"
    assert second.calls[0].tool_call_id == "call_approval"
    assert harness.calls == [("approval_tool", {"name": "Dune"})]
    rows = list(harness.ledger_repository.entries.values())
    assert len(rows) == 1
    assert rows[0].status is LedgerStatus.COMPLETED
    assert rows[0].attempt == 1
    pending = [
        request
        for request in await harness.hitl.list_by_status(HitlStatus.PENDING)
        if request.kind is HitlKind.VERIFICATION
    ]
    assert len(pending) == 1
    assert pending[0].tool_call_id == "call_approval"
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.POLICY_APPROVAL_REQUIRED,
        AuditEventType.HITL_REQUESTED,
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.LEDGER_COMPLETED,
        AuditEventType.TOOL_CALLED,
        AuditEventType.HITL_REQUESTED,
        AuditEventType.LEDGER_REPLAYED,
    ]


async def test_ambiguous_invoke_exception_pauses_run_with_verification_hitl() -> None:
    script = ScriptedModel([[("call_ambiguous", "ambiguous_write_tool", CALL_ARGS)]])
    harness = AdapterHarness(script)

    result = await harness.run()

    assert isinstance(result, AgentPausedOutcome)
    assert result.approvals == ()
    conversation = cast(dict[str, object], result.conversation)
    marker = cast(dict[str, object], conversation["ledger_uncertain"])
    assert marker["tool_name"] == "ambiguous_write_tool"
    assert marker["error_code"] == "tool_outcome_uncertain"
    assert marker["hitl_request_id"] is not None
    assert result.usage.steps == 0
    assert harness.calls == [("ambiguous_write_tool", CALL_ARGS)]
    rows = list(harness.ledger_repository.entries.values())
    assert len(rows) == 1
    assert rows[0].status is LedgerStatus.UNCERTAIN
    assert rows[0].error == {
        "code": "tool_outcome_uncertain",
        "error_type": "TimeoutError",
    }
    pending = await harness.hitl_repository.list_by_status(HitlStatus.PENDING)
    assert len(pending) == 1
    request = pending[0]
    assert request.kind is HitlKind.VERIFICATION
    assert request.tool_call_id == "call_ambiguous"
    assert request.payload["error_code"] == "tool_outcome_uncertain"
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.LEDGER_UNCERTAIN,
        AuditEventType.HITL_REQUESTED,
    ]


async def test_non_serializable_successful_result_pauses_run_with_verification_hitl() -> None:
    script = ScriptedModel([[("call_non_json", "non_json_write_tool", CALL_ARGS)]])
    harness = AdapterHarness(script)

    result = await harness.run()

    assert isinstance(result, AgentPausedOutcome)
    conversation = cast(dict[str, object], result.conversation)
    marker = cast(dict[str, object], conversation["ledger_uncertain"])
    assert marker["tool_name"] == "non_json_write_tool"
    assert marker["error_code"] == "tool_result_not_serializable"
    assert harness.calls == [("non_json_write_tool", CALL_ARGS)]
    rows = list(harness.ledger_repository.entries.values())
    assert rows[0].status is LedgerStatus.UNCERTAIN
    pending = await harness.hitl_repository.list_by_status(HitlStatus.PENDING)
    assert len(pending) == 1
    assert pending[0].payload["error_code"] == "tool_result_not_serializable"
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.LEDGER_UNCERTAIN,
        AuditEventType.HITL_REQUESTED,
    ]


async def test_unknown_recovery_pauses_run_through_runner_and_worker() -> None:
    script = ScriptedModel([[("call_unknown", "write_tool", CALL_ARGS)]])
    verifier = FakeVerifier(VerificationOutcome.UNKNOWN)
    harness = AdapterHarness(script, verifier=verifier)
    seed = await harness.ledger.claim(
        run_id=SEED_RUN_ID,
        task_id=TASK_ID,
        tool_name="write_tool",
        args=CALL_ARGS,
    )
    harness.clock.advance(timedelta(seconds=61))
    repository = InMemoryRunRepository(harness.clock)
    draft = replace(
        make_keyed_draft(
            "00000000-0000-4000-8000-0000000000f1",
            TASK_ID,
            "recover an unknown write",
            harness.clock,
        ),
        profile_snapshot=make_test_snapshot(mcp_servers=("memory",)),
    )
    run, _created = await repository.create_if_absent(draft)
    worker = RunWorker(
        repository,
        harness.runner,
        harness.clock,
        FakeConfigSource(),
        agent_id=TEST_AGENT_ID,
        hitl=make_hitl_service(harness.clock, run_repository=repository),
        audit=harness.audit,
    )

    assert await worker.process_next() is True

    waiting = repository.runs_by_id[run.id]
    assert waiting.status is RunStatus.WAITING_HITL
    assert waiting.output is None
    assert waiting.error is None
    conversation = cast(dict[str, object], waiting.conversation)
    marker = cast(dict[str, object], conversation["ledger_uncertain"])
    assert marker["tool_name"] == "write_tool"
    assert marker["error_code"] == "verification_unknown"
    assert harness.calls == []
    assert verifier.calls
    row = harness.ledger_repository.entries[seed.entry.idempotency_key]
    assert row.status is LedgerStatus.UNCERTAIN
    assert row.attempt == 2
    assert row.error == {"code": "verification_unknown"}
    pending = await harness.hitl_repository.list_by_status(HitlStatus.PENDING)
    assert len(pending) == 1
    request = pending[0]
    assert request.kind is HitlKind.VERIFICATION
    assert request.tool_call_id == "call_unknown"
    assert request.payload["error_code"] == "verification_unknown"
    assert request.payload["idempotency_key"] == seed.entry.idempotency_key
    assert request.payload["args"] == CALL_ARGS
    events = await harness.audit.list_for_run(run.id)
    assert [event.event_type for event in events] == [
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.LEDGER_UNCERTAIN,
        AuditEventType.HITL_REQUESTED,
    ]
    assert [event.payload.get("attempt") for event in events[:2]] == [2, 2]
