"""Pydantic AI + DeepSeek adapter executing a Run with its snapshotted config and Tools."""

from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
from typing import Protocol, cast

from pydantic import StrictBool
from pydantic_ai import (
    Agent,
    Conversation,
    ConversationTypeAdapter,
    DeferredToolRequests,
    DeferredToolResults,
    ModelSettings,
    StructuredDict,
    ToolDenied,
    UsageLimits,
)
from pydantic_ai.exceptions import (
    AgentRunError,
    ModelAPIError,
    ModelAuthenticationError,
    ModelConnectionError,
    ModelHTTPError,
    ModelTimeoutError,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
    UserError,
)
from pydantic_ai.models import Model
from pydantic_ai.models.deepseek import DeepSeekChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider
from pydantic_ai.tools import DeferredToolApprovalResult
from pydantic_ai.toolsets import AbstractToolset

from agent_runtime.application.delegation import DelegationHitlMarker, DelegationService
from agent_runtime.application.errors import (
    AgentExecutionError,
    DelegationHitlPendingError,
    LedgerUncertainError,
)
from agent_runtime.application.ports import (
    AgentOutcome,
    AgentPausedOutcome,
    AgentResult,
    AgentResume,
    AgentTask,
    DeferredApproval,
    DeferredCall,
)
from agent_runtime.application.tool_gate import ToolGate, UncertainHitlMarker
from agent_runtime.domain.agent_config import ModelConfig
from agent_runtime.domain.hitl import HitlKind, metadata_hitl_kind
from agent_runtime.domain.json import JsonValue, strip_nul, to_json_value
from agent_runtime.domain.runs import RunUsage
from agent_runtime.infrastructure.config import Settings
from agent_runtime.infrastructure.json_codec import json_value_from_bytes
from agent_runtime.infrastructure.runtime_tools import (
    ASK_HUMAN_TOOL_NAME,
    DELEGATE_TOOL_NAME,
    build_ask_human_toolset,
    build_delegate_toolset,
)
from agent_runtime.infrastructure.tool_gate_toolset import (
    AgentRunDeps,
    build_gated_toolset,
    build_policy_hooks,
    build_policy_refusal_toolset,
)

type ModelFactory = Callable[[ModelConfig], Model | None]
type ToolsetFactory = Callable[[str, str, ToolGate], AbstractToolset[AgentRunDeps]]


class _HumanDecision(Protocol):
    """Common fields of an approval or deferred-call human decision."""

    @property
    def tool_call_id(self) -> str: ...

    @property
    def decided_by(self) -> str | None: ...


def _collect_decisions[Decision: _HumanDecision](
    tool_call_ids: Iterable[str],
    decisions_by_id: Mapping[str, Decision],
    *,
    missing_message: str,
    answered_by: dict[str, str],
) -> dict[str, Decision]:
    resolved: dict[str, Decision] = {}
    for tool_call_id in tool_call_ids:
        decision = decisions_by_id.get(tool_call_id)
        if decision is None:
            raise AgentExecutionError("resume_state_invalid", missing_message)
        resolved[tool_call_id] = decision
        if decision.decided_by:
            answered_by[tool_call_id] = decision.decided_by
    return resolved


def _default_toolset_factory(
    server_id: str, url: str, gate: ToolGate
) -> AbstractToolset[AgentRunDeps]:
    return build_gated_toolset(server_id=server_id, url=url, gate=gate)


def _failure_details(exc: AgentRunError) -> tuple[JsonValue | None, RunUsage | None]:
    """Extract message history and usage from a failed Pydantic AI run conversation."""
    conversation = exc.conversation
    if conversation is None:
        return None, None
    conversation_json = json_value_from_bytes(ConversationTypeAdapter.dump_json(conversation))
    message_history: JsonValue | None = None
    if isinstance(conversation_json, dict):
        messages = conversation_json.get("messages")
        if isinstance(messages, list):
            message_history = cast(JsonValue, messages)
    agent_usage = conversation.usage
    usage = RunUsage(
        steps=agent_usage.requests,
        input_tokens=agent_usage.input_tokens,
        output_tokens=agent_usage.output_tokens,
    )
    return message_history, usage


def _execution_error(code: str, message: str, exc: AgentRunError) -> AgentExecutionError:
    message_history, usage = _failure_details(exc)
    return AgentExecutionError(
        code,
        message,
        message_history=message_history,
        usage=usage,
    )


def _is_mcp_connection_failure(exc: BaseException) -> bool:
    """Whether an exception chain describes a failure to reach a selected MCP Server."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (ConnectionError, TimeoutError, OSError)):
            return True
        failure_type = type(current).__name__.lower()
        module_root = type(current).__module__.split(".", 1)[0]
        if "connect" in failure_type and module_root in {
            "httpx",
            "httpx2",
            "httpcore",
            "httpcore2",
        }:
            return True
        message = str(current).lower()
        if "failed to connect" in message:
            return True
        current = current.__cause__ or current.__context__
    return False


class DeepSeekModelFactory:
    """Builds the env-configured DeepSeek model for each Run's snapshotted model name."""

    def __init__(self, *, api_key: str, base_url: str) -> None:
        self._api_key = api_key
        self._base_url = base_url

    def __call__(self, config: ModelConfig) -> Model | None:
        """Return a DeepSeek chat model for the chosen name, or None without an API key."""
        if not self._api_key:
            return None
        provider = DeepSeekProvider(api_key=self._api_key, base_url=self._base_url)
        return DeepSeekChatModel(config.name, provider=provider)


def build_deepseek_model_factory(settings: Settings) -> DeepSeekModelFactory:
    """Build a model factory holding the env-only DeepSeek credentials."""
    return DeepSeekModelFactory(
        api_key=settings.llm_api_key.get_secret_value(),
        base_url=settings.llm_base_url,
    )


class PydanticAIAgentRunner:
    """AgentRunner adapter: per-Run model/Tools, gated MCP tools, usage and HITL pauses."""

    def __init__(
        self,
        *,
        gate: ToolGate,
        model_factory: ModelFactory,
        mcp_servers: Mapping[str, str] | None = None,
        toolset_factory: ToolsetFactory | None = None,
        delegation: DelegationService | None = None,
    ) -> None:
        self._gate = gate
        self._model_factory = model_factory
        self._mcp_servers = dict(mcp_servers or {})
        self._toolset_factory: ToolsetFactory = toolset_factory or _default_toolset_factory
        self._delegation = delegation

    def _toolsets_for(self, task: AgentTask, gate: ToolGate) -> list[AbstractToolset[AgentRunDeps]]:
        toolsets: list[AbstractToolset[AgentRunDeps]] = []
        for server_id in task.required_servers:
            url = self._mcp_servers.get(server_id, "").strip()
            if not url:
                raise AgentExecutionError(
                    "mcp_server_unavailable",
                    f"MCP server '{server_id}' selected by the Run snapshot has no configured "
                    "endpoint",
                )
            if not url.startswith(("http://", "https://")):
                raise AgentExecutionError(
                    "mcp_server_unavailable",
                    f"MCP server '{server_id}' selected by the Run snapshot has an unsupported "
                    "endpoint; expected an http(s) URL",
                )
            toolsets.append(self._toolset_factory(server_id, url, gate))
        if gate.is_exposed(DELEGATE_TOOL_NAME):
            toolsets.append(build_delegate_toolset(gate=gate, delegation=self._delegation))
        if gate.is_exposed(ASK_HUMAN_TOOL_NAME):
            toolsets.append(build_ask_human_toolset(gate=gate))
        return toolsets

    def _build_agent(self, task: AgentTask) -> tuple[Agent[AgentRunDeps, object], ToolGate]:
        model = self._model_factory(task.model)
        if model is None:
            raise AgentExecutionError(
                "llm_not_configured",
                "LLM_API_KEY is not configured; live DeepSeek runs are unavailable",
            )
        gate = self._gate.scoped(task.tool_selection)
        toolsets = self._toolsets_for(task, gate)
        refusal_toolset = build_policy_refusal_toolset(gate)
        structured_output = StructuredDict(deepcopy(task.output_schema), validate=True)
        if task.model.temperature is None:
            model_settings = ModelSettings(thinking=task.model.thinking)
        else:
            model_settings = ModelSettings(
                thinking=task.model.thinking,
                temperature=task.model.temperature,
            )
        agent: Agent[AgentRunDeps, object] = Agent(
            model,
            output_type=[structured_output, DeferredToolRequests],
            instructions=task.instructions,
            toolsets=[*toolsets, refusal_toolset],
            capabilities=[build_policy_hooks()],
            deps_type=AgentRunDeps,
            model_settings=model_settings,
        )
        return agent, gate

    async def run(self, task: AgentTask) -> AgentResult:
        """Execute one Run with its snapshotted instructions/schema/model/Tools."""
        return await self._execute(
            task, conversation=None, deferred_tool_results=None, resuming=False
        )

    async def resume(self, task: AgentTask, resume: AgentResume) -> AgentResult:
        """Resume a paused Run from its stored Conversation and human approval decisions."""
        if resume.conversation is None:
            raise AgentExecutionError(
                "resume_state_missing", "Run has no stored conversation to resume"
            )
        try:
            conversation = ConversationTypeAdapter.validate_python(resume.conversation)
        except ValueError as exc:
            raise AgentExecutionError(
                "resume_state_invalid", "Stored conversation cannot be resumed"
            ) from exc
        deferred = conversation.deferred_tool_requests
        if deferred is None or (not deferred.approvals and not deferred.calls):
            raise AgentExecutionError(
                "resume_state_invalid",
                "Stored conversation has no pending deferred tool calls",
            )
        decisions_by_id = {decision.tool_call_id: decision for decision in resume.decisions}
        call_decisions_by_id = {
            decision.tool_call_id: decision for decision in resume.call_decisions
        }
        answered_by: dict[str, str] = {}
        approval_decisions = _collect_decisions(
            (call.tool_call_id for call in deferred.approvals),
            decisions_by_id,
            missing_message="Missing human decision for a deferred approval",
            answered_by=answered_by,
        )
        call_decisions = _collect_decisions(
            (call.tool_call_id for call in deferred.calls),
            call_decisions_by_id,
            missing_message="Missing human decision for a deferred tool call",
            answered_by=answered_by,
        )
        approval_results: dict[str, DeferredToolApprovalResult | StrictBool] = {
            tool_call_id: (
                True if decision.approved else ToolDenied(message=_denial_message(decision.comment))
            )
            for tool_call_id, decision in approval_decisions.items()
        }
        call_results: dict[str, JsonValue] = {
            tool_call_id: decision.result for tool_call_id, decision in call_decisions.items()
        }
        results = DeferredToolResults(
            approvals=approval_results,
            calls=call_results,
            answered_by=answered_by,
        )
        return await self._execute(
            task,
            conversation=conversation,
            deferred_tool_results=results,
            resuming=True,
        )

    async def _execute(
        self,
        task: AgentTask,
        *,
        conversation: Conversation | None,
        deferred_tool_results: DeferredToolResults | None,
        resuming: bool,
    ) -> AgentResult:
        agent, gate = self._build_agent(task)
        task_id = str(task.idempotency_key)
        deps = AgentRunDeps(run_id=task.run_id, task_id=task_id)
        usage_limits = UsageLimits(request_limit=task.budget.max_steps)
        metadata = {"run_id": str(task.run_id), "task_id": task_id}
        try:
            async with agent:
                if conversation is not None:
                    result = await agent.run(
                        conversation=conversation,
                        deferred_tool_results=deferred_tool_results,
                        deps=deps,
                        usage_limits=usage_limits,
                        metadata=metadata,
                    )
                else:
                    result = await agent.run(
                        task.input,
                        deps=deps,
                        usage_limits=usage_limits,
                        metadata=metadata,
                    )
        except AgentExecutionError:
            raise
        except DelegationHitlPendingError as exc:
            return AgentPausedOutcome(
                approvals=(),
                conversation=DelegationHitlMarker.from_error(exc).to_json(),
                message_history=[],
                usage=RunUsage(),
            )
        except LedgerUncertainError as exc:
            return AgentPausedOutcome(
                approvals=(),
                conversation=UncertainHitlMarker.from_error(exc).to_json(),
                message_history=[],
                usage=RunUsage(),
            )
        except UsageLimitExceeded as exc:
            raise _execution_error(
                "step_limit_exceeded",
                "Run exceeded the maximum number of model steps",
                exc,
            ) from exc
        except ModelAuthenticationError as exc:
            raise _execution_error(
                "llm_authentication", "LLM provider rejected the API credentials", exc
            ) from exc
        except ModelHTTPError as exc:
            raise _execution_error(
                "llm_http_error", f"LLM request failed with HTTP {exc.status_code}", exc
            ) from exc
        except (ModelConnectionError, ModelTimeoutError) as exc:
            raise _execution_error("llm_unavailable", "LLM endpoint is not reachable", exc) from exc
        except ModelAPIError as exc:
            raise _execution_error("llm_error", "LLM request failed", exc) from exc
        except UnexpectedModelBehavior as exc:
            raise _execution_error(
                "invalid_output",
                "Model output did not match the Agent Profile output_schema after retries",
                exc,
            ) from exc
        except AgentRunError as exc:
            raise _execution_error(
                "agent_error", f"Agent run failed: {type(exc).__name__}", exc
            ) from exc
        except UserError as exc:
            if resuming:
                raise AgentExecutionError(
                    "resume_state_invalid",
                    "Stored conversation cannot be resumed with the provided decisions",
                ) from exc
            raise AgentExecutionError(
                "agent_error", f"Agent run failed: {type(exc).__name__}"
            ) from exc
        except RuntimeError as exc:
            if _is_mcp_connection_failure(exc):
                raise AgentExecutionError(
                    "mcp_server_unavailable",
                    "An MCP server selected by the Run snapshot is unreachable",
                ) from exc
            raise AgentExecutionError(
                "agent_error", f"Agent run failed: {type(exc).__name__}"
            ) from exc

        agent_usage = result.usage
        usage = RunUsage(
            steps=agent_usage.requests,
            input_tokens=agent_usage.input_tokens,
            output_tokens=agent_usage.output_tokens,
        )
        message_history = json_value_from_bytes(result.all_messages_json())
        output: object = result.output
        if isinstance(output, DeferredToolRequests):
            if not output.calls and not output.approvals:
                raise AgentExecutionError(
                    "unexpected_deferred", "Agent paused without pending deferred calls"
                )
            approvals: list[DeferredApproval] = []
            for part in output.approvals:
                args_dict = part.args_as_dict()
                await gate.request_approval(
                    run_id=task.run_id,
                    task_id=task_id,
                    tool_call_id=part.tool_call_id,
                    tool_name=part.tool_name,
                    args=args_dict,
                )
                approvals.append(
                    DeferredApproval(
                        tool_call_id=part.tool_call_id,
                        tool_name=part.tool_name,
                        args=to_json_value(args_dict),
                    )
                )
            calls: list[DeferredCall] = []
            for part in output.calls:
                args_dict = part.args_as_dict()
                if part.tool_name == ASK_HUMAN_TOOL_NAME:
                    raw_question = args_dict.get("question")
                    question = raw_question if isinstance(raw_question, str) else ""
                    await gate.request_input(
                        run_id=task.run_id,
                        task_id=task_id,
                        tool_call_id=part.tool_call_id,
                        question=question,
                    )
                else:
                    metadata = output.metadata.get(part.tool_call_id, {})
                    if metadata_hitl_kind(metadata) is not HitlKind.VERIFICATION:
                        raise AgentExecutionError(
                            "deferred_unsupported",
                            "External deferred tool calls are not supported",
                        )
                calls.append(
                    DeferredCall(
                        tool_call_id=part.tool_call_id,
                        tool_name=part.tool_name,
                        args=to_json_value(args_dict),
                    )
                )
            conversation_json = json_value_from_bytes(
                ConversationTypeAdapter.dump_json(result.conversation)
            )
            return AgentPausedOutcome(
                approvals=tuple(approvals),
                calls=tuple(calls),
                message_history=message_history,
                conversation=conversation_json,
                usage=usage,
            )
        output_json = to_json_value(output)
        if not isinstance(output_json, dict):
            raise AgentExecutionError(
                "invalid_output",
                "Model output did not satisfy the Agent Profile output_schema: "
                "expected a JSON object",
            )
        return AgentOutcome(
            output=cast(dict[str, JsonValue], output_json),
            message_history=message_history,
            usage=usage,
        )


def _denial_message(comment: str | None) -> str:
    base = "Отклонено человеком"
    if comment is None:
        return base
    cleaned = " ".join(strip_nul(comment).split())
    if not cleaned:
        return base
    return f"{base}: {cleaned[:1000]}"
