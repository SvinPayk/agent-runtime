"""ToolGateToolset + Ledger integration through a real Pydantic AI runner harness."""

from typing import cast

from pydantic_ai import ModelResponse, RunContext, ToolCallPart
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.messages import ModelMessage, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.toolsets import AbstractToolset, FunctionToolset
from pydantic_ai.usage import RequestUsage
from tests.support.fakes import (
    FakeClock,
    InMemoryAuditRepository,
    InMemoryHitlRepository,
    InMemoryLedgerRepository,
    SequentialIdGenerator,
)
from tests.support.fixtures import MINIMAL_OUTPUT_SCHEMA, assert_valid_output
from tests.support.llm_stub import MINIMAL_ARGS

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ledger_service import LedgerService
from agent_runtime.application.ports import AgentOutcome, AgentPausedOutcome, AgentTask
from agent_runtime.application.tool_gate import ToolGate
from agent_runtime.domain.agent_config import AgentId, ModelConfig
from agent_runtime.domain.audit import AuditEventType
from agent_runtime.domain.ledger import LedgerStatus
from agent_runtime.domain.runs import IdempotencyKey, RunBudget, RunId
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
TASK_ID = "task-adapter-1"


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
    def __init__(self, script: ScriptedModel) -> None:
        self.clock = FakeClock(tick_s=0)
        ids = SequentialIdGenerator()
        self.audit_repository = InMemoryAuditRepository()
        self.hitl_repository = InMemoryHitlRepository()
        self.ledger_repository = InMemoryLedgerRepository()
        audit = AuditService(self.audit_repository, self.clock)
        hitl = HitlService(self.hitl_repository, self.clock, ids)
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

        async def read_tool(ctx: RunContext[AgentRunDeps], path: str) -> str:
            del ctx
            calls.append(("read_tool", {"path": path}))
            return f"content of {path}"

        async def approval_tool(ctx: RunContext[AgentRunDeps], name: str) -> str:
            del ctx
            calls.append(("approval_tool", {"name": name}))
            return f"approved write {name}"

        self.inner: FunctionToolset[AgentRunDeps] = FunctionToolset(
            tools=[write_tool, failing_write_tool, read_tool, approval_tool], id="fake-memory"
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

    async def run(self, *, mcp_servers: tuple[str, ...] = ("memory",)) -> object:
        return await self.runner.run(
            AgentTask(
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
        )


async def test_two_identical_write_calls_in_one_run_invoke_tool_once_and_replay_second() -> None:
    script = ScriptedModel(
        [
            [("call_write_1", "write_tool", {"name": "Dune"})],
            [("call_write_2", "write_tool", {"name": "Dune"})],
        ]
    )
    harness = AdapterHarness(script)

    result = await harness.run()

    assert isinstance(result, AgentOutcome)
    assert_valid_output(MINIMAL_OUTPUT_SCHEMA, result.output)
    assert harness.calls == [("write_tool", {"name": "Dune"})]
    first_return = script.tool_returns[1][0]
    second_return = script.tool_returns[2][0]
    assert first_return.tool_name == "write_tool"
    assert second_return.tool_name == "write_tool"
    expected: dict[str, object] = {
        "ok": True,
        "written": "Dune",
        "secret": "tool-result-secret",
    }
    assert first_return.content == expected
    assert second_return.content == expected
    rows = list(harness.ledger_repository.entries.values())
    assert len(rows) == 1
    assert rows[0].status is LedgerStatus.COMPLETED
    assert rows[0].attempt == 1
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.LEDGER_COMPLETED,
        AuditEventType.TOOL_CALLED,
        AuditEventType.LEDGER_REPLAYED,
    ]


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
