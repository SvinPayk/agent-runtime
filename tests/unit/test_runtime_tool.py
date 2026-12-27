"""Runtime Tool delegate_to_agent: selection, MCP-free execution, structured errors and audit."""

from collections.abc import Mapping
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
    SequentialIdGenerator,
)
from tests.support.fixtures import (
    MINIMAL_OUTPUT_SCHEMA,
    TEST_PROMPT_KEY,
    assert_valid_output,
    build_profile_yaml,
)

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.delegation import DelegationService, DelegationTargetResolver
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ports import (
    A2ADelegationResult,
    AgentOutcome,
    AgentTask,
    ConfigDocument,
)
from agent_runtime.application.tool_gate import ToolGate
from agent_runtime.domain.a2a import A2ATaskState
from agent_runtime.domain.agent_config import AgentId, ModelConfig
from agent_runtime.domain.audit import AuditEventType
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

RUN_ID = RunId("00000000-0000-4000-8000-0000000000aa")
TASK_ID = IdempotencyKey("coordinator-task-1")
FINAL_ARGS: dict[str, object] = {"answer": "aggregated child answer", "confidence": 0.9}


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


class RecordingA2AClient:
    def __init__(
        self,
        *,
        result: A2ADelegationResult | None = None,
        error: Exception | None = None,
    ) -> None:
        self.result = result
        self.error = error
        self.calls: list[dict[str, object]] = []

    async def send_message(
        self,
        *,
        agent_card_url: str,
        message_id: str,
        text: str,
        metadata: Mapping[str, str],
    ) -> A2ADelegationResult:
        self.calls.append(
            {
                "agent_card_url": agent_card_url,
                "message_id": message_id,
                "text": text,
                "metadata": dict(metadata),
            }
        )
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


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
        hitl = HitlService(InMemoryHitlRepository(), self.clock, ids)
        registry = ToolRegistry(
            [
                ToolSpec(
                    name="delegate_to_agent",
                    server_id="runtime",
                    risk_tier=RiskTier.IDEMPOTENT_WRITE,
                    policy=PolicyDecision.ALLOW,
                    verifier="delegate_to_agent",
                ),
                ToolSpec(
                    name="read_text_file",
                    server_id="filesystem",
                    risk_tier=RiskTier.READ_ONLY,
                    policy=PolicyDecision.ALLOW,
                ),
            ]
        )
        self.gate = ToolGate(policy=PolicyEngine(registry), audit=audit, hitl=hitl)
        source = FakeConfigSource()
        source.configs["agent.profile.minimal"] = ConfigDocument(
            data_id="agent.profile.minimal",
            group="DEFAULT_GROUP",
            namespace="public",
            content=build_profile_yaml(
                agent_id="minimal",
                prompt={"key": TEST_PROMPT_KEY, "label": "latest"},
                output_schema=MINIMAL_OUTPUT_SCHEMA,
            ),
            config_type="yaml",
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

    async def run(self) -> AgentOutcome:
        result = await self.runner.run(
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
        assert isinstance(result, AgentOutcome)
        return result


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
