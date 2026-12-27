"""Pydantic AI + DeepSeek adapter executing a Run with snapshotted instructions and schema."""

from collections.abc import Sequence
from copy import deepcopy
from typing import cast

from pydantic_ai import (
    Agent,
    ConversationTypeAdapter,
    DeferredToolRequests,
    ModelSettings,
    StructuredDict,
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
)
from pydantic_ai.models import Model
from pydantic_ai.models.deepseek import DeepSeekChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider
from pydantic_ai.toolsets import AbstractToolset

from agent_runtime.application.errors import AgentExecutionError
from agent_runtime.application.ports import (
    AgentOutcome,
    AgentPausedOutcome,
    AgentResult,
    AgentTask,
    DeferredApproval,
)
from agent_runtime.application.tool_gate import ToolGate
from agent_runtime.domain.json import JsonValue, to_json_value
from agent_runtime.domain.runs import RunUsage
from agent_runtime.infrastructure.config import Settings
from agent_runtime.infrastructure.json_codec import json_value_from_bytes
from agent_runtime.infrastructure.tool_gate_toolset import (
    AgentRunDeps,
    build_policy_hooks,
    build_policy_refusal_toolset,
)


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


def build_deepseek_model(settings: Settings) -> Model | None:
    """Build the DeepSeek chat model, or None when no API key is configured."""
    api_key = settings.llm_api_key.get_secret_value()
    if not api_key:
        return None
    provider = DeepSeekProvider(api_key=api_key, base_url=settings.llm_base_url)
    return DeepSeekChatModel(settings.llm_model, provider=provider)


class PydanticAIAgentRunner:
    """AgentRunner adapter: typed output, gated MCP tools, usage and HITL pauses."""

    def __init__(
        self,
        *,
        model: Model | None,
        toolsets: Sequence[AbstractToolset[AgentRunDeps]],
        gate: ToolGate,
    ) -> None:
        self._model = model
        self._gate = gate
        self._toolsets = list(toolsets)
        self._refusal_toolset = build_policy_refusal_toolset(gate)

    async def run(self, task: AgentTask) -> AgentResult:
        """Execute one Run with its snapshotted instructions/schema and return result or pause."""
        if self._model is None:
            raise AgentExecutionError(
                "llm_not_configured",
                "LLM_API_KEY is not configured; live DeepSeek runs are unavailable",
            )
        structured_output = StructuredDict(deepcopy(task.output_schema), validate=True)
        agent: Agent[AgentRunDeps, object] = Agent(
            self._model,
            output_type=[structured_output, DeferredToolRequests],
            instructions=task.instructions,
            toolsets=[*self._toolsets, self._refusal_toolset],
            capabilities=[build_policy_hooks()],
            deps_type=AgentRunDeps,
            model_settings=ModelSettings(thinking=False),
        )
        task_id = str(task.idempotency_key)
        try:
            async with agent:
                result = await agent.run(
                    task.input,
                    deps=AgentRunDeps(run_id=task.run_id, task_id=task_id),
                    usage_limits=UsageLimits(request_limit=task.budget.max_steps),
                    metadata={"run_id": str(task.run_id), "task_id": task_id},
                )
        except AgentExecutionError:
            raise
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
                "Model output did not satisfy the Agent Profile output_schema after retries: "
                f"{exc.message}",
                exc,
            ) from exc
        except AgentRunError as exc:
            raise _execution_error(
                "agent_error", f"Agent run failed: {type(exc).__name__}", exc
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
            if output.calls:
                raise AgentExecutionError(
                    "deferred_unsupported",
                    "External deferred tool calls are not supported yet",
                )
            if not output.approvals:
                raise AgentExecutionError(
                    "unexpected_deferred", "Agent paused without pending approvals"
                )
            approvals: list[DeferredApproval] = []
            for part in output.approvals:
                args_dict = part.args_as_dict()
                await self._gate.request_approval(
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
            conversation = json_value_from_bytes(
                ConversationTypeAdapter.dump_json(result.conversation)
            )
            return AgentPausedOutcome(
                approvals=tuple(approvals),
                message_history=message_history,
                conversation=conversation,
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
