"""Pydantic AI + DeepSeek adapter that runs the notes agent over gated MCP tools."""

from collections.abc import Sequence

from pydantic_ai import (
    Agent,
    ConversationTypeAdapter,
    DeferredToolRequests,
    ModelSettings,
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
from agent_runtime.domain.json import to_json_value
from agent_runtime.domain.reports import NotesReport
from agent_runtime.domain.runs import RunUsage
from agent_runtime.infrastructure.config import Settings
from agent_runtime.infrastructure.json_codec import json_value_from_bytes
from agent_runtime.infrastructure.tool_gate_toolset import (
    AgentRunDeps,
    build_policy_hooks,
    build_policy_refusal_toolset,
)

NOTES_AGENT_INSTRUCTIONS = (
    "You are the Agent Runtime notes assistant. "
    "The personal notes are mounted read-only in /data. "
    "Use the read-only filesystem tools to list, search and read the note files; "
    "do not rely on memory instead of reading them. "
    "When the knowledge-graph (memory) tools are available, use the read-only memory tools "
    "to look up existing entities; write tools (create_entities, add_observations) require "
    "human approval before they execute. Never try to call unregistered or human-only tools. "
    "Then return a NotesReport through the final_result tool: a concise summary, "
    "the key entities and observations found in the notes, and sources where every item "
    "has the note file path and an exact quote taken from that file. "
    "Never invent facts, files or quotes that are not present in the notes."
)


def build_deepseek_model(settings: Settings) -> Model | None:
    """Build the DeepSeek chat model, or None when no API key is configured."""
    api_key = settings.llm_api_key.get_secret_value()
    if not api_key:
        return None
    provider = DeepSeekProvider(api_key=api_key, base_url=settings.llm_base_url)
    return DeepSeekChatModel(settings.llm_model, provider=provider)


class PydanticAIAgentRunner:
    """AgentRunner adapter: typed NotesReport output, gated MCP tools, usage and HITL pauses."""

    def __init__(
        self,
        *,
        model: Model | None,
        toolsets: Sequence[AbstractToolset[AgentRunDeps]],
        gate: ToolGate,
        instructions: str = NOTES_AGENT_INSTRUCTIONS,
    ) -> None:
        self._gate = gate
        self._agent: Agent[AgentRunDeps, NotesReport | DeferredToolRequests] | None = None
        if model is not None:
            agent: Agent[AgentRunDeps, NotesReport | DeferredToolRequests] = Agent(
                model,
                output_type=[NotesReport, DeferredToolRequests],
                instructions=instructions,
                toolsets=[*toolsets, build_policy_refusal_toolset(gate)],
                capabilities=[build_policy_hooks()],
                name="notes_agent",
                deps_type=AgentRunDeps,
                model_settings=ModelSettings(thinking=False),
            )
            self._agent = agent

    async def run(self, task: AgentTask) -> AgentResult:
        """Execute one Run and return a typed report or a paused approval outcome."""
        if self._agent is None:
            raise AgentExecutionError(
                "llm_not_configured",
                "LLM_API_KEY is not configured; live DeepSeek runs are unavailable",
            )
        task_id = str(task.idempotency_key)
        try:
            async with self._agent:
                result = await self._agent.run(
                    task.input,
                    deps=AgentRunDeps(run_id=task.run_id, task_id=task_id),
                    usage_limits=UsageLimits(request_limit=task.budget.max_steps),
                    metadata={"run_id": str(task.run_id), "task_id": task_id},
                )
        except AgentExecutionError:
            raise
        except UsageLimitExceeded as exc:
            raise AgentExecutionError(
                "step_limit_exceeded",
                "Run exceeded the maximum number of model steps",
            ) from exc
        except ModelAuthenticationError as exc:
            raise AgentExecutionError(
                "llm_authentication", "LLM provider rejected the API credentials"
            ) from exc
        except ModelHTTPError as exc:
            raise AgentExecutionError(
                "llm_http_error", f"LLM request failed with HTTP {exc.status_code}"
            ) from exc
        except (ModelConnectionError, ModelTimeoutError) as exc:
            raise AgentExecutionError("llm_unavailable", "LLM endpoint is not reachable") from exc
        except ModelAPIError as exc:
            raise AgentExecutionError("llm_error", "LLM request failed") from exc
        except UnexpectedModelBehavior as exc:
            raise AgentExecutionError(
                "invalid_output", "Model did not produce a valid NotesReport"
            ) from exc
        except AgentRunError as exc:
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
        output = result.output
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
        return AgentOutcome(output=output, message_history=message_history, usage=usage)
