"""Pydantic AI + DeepSeek adapter that runs the notes agent over MCP tools."""

from pydantic_ai import Agent, ModelSettings, RunContext, UsageLimits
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
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.models import Model
from pydantic_ai.models.deepseek import DeepSeekChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset

from agent_runtime.application.errors import AgentExecutionError
from agent_runtime.application.ports import AgentOutcome, AgentTask
from agent_runtime.domain.reports import NotesReport
from agent_runtime.domain.runs import RunUsage
from agent_runtime.infrastructure.config import Settings
from agent_runtime.infrastructure.json_codec import json_value_from_bytes
from agent_runtime.infrastructure.tools_config import ToolsConfig

NOTES_AGENT_INSTRUCTIONS = (
    "You are the Agent Runtime notes assistant. "
    "The personal notes are mounted read-only in /data. "
    "Use the read-only filesystem tools to list, search and read the note files; "
    "do not rely on memory instead of reading them. "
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


def build_filesystem_toolset(
    settings: Settings, tools_config: ToolsConfig
) -> AbstractToolset[None]:
    """Connect to mcp-filesystem and hide every tool outside the registry allowlist."""
    allowed = tools_config.policy_engine().exposed_tool_names("filesystem")
    raw_toolset: MCPToolset[None] = MCPToolset(
        settings.mcp_filesystem_url,
        id="filesystem",
        include_instructions=False,
        tool_error_behavior="failed",
    )

    def is_allowed(_ctx: RunContext[None], tool_definition: ToolDefinition) -> bool:
        return tool_definition.name in allowed

    return raw_toolset.filtered(is_allowed)


class PydanticAIAgentRunner:
    """AgentRunner adapter: typed NotesReport output, filtered MCP tools, usage tracking."""

    def __init__(
        self,
        *,
        model: Model | None,
        toolset: AbstractToolset[None],
        instructions: str = NOTES_AGENT_INSTRUCTIONS,
    ) -> None:
        self._agent: Agent[None, NotesReport] | None = None
        if model is not None:
            agent: Agent[None, NotesReport] = Agent(
                model,
                output_type=NotesReport,
                instructions=instructions,
                toolsets=[toolset],
                name="notes_agent",
                deps_type=type(None),
                model_settings=ModelSettings(thinking=False),
            )
            self._agent = agent

    async def run(self, task: AgentTask) -> AgentOutcome:
        """Execute one Run and return the validated NotesReport, history and usage."""
        if self._agent is None:
            raise AgentExecutionError(
                "llm_not_configured",
                "LLM_API_KEY is not configured; live DeepSeek runs are unavailable",
            )
        try:
            async with self._agent:
                result = await self._agent.run(
                    task.input,
                    usage_limits=UsageLimits(request_limit=task.budget.max_steps),
                    metadata={"run_id": str(task.run_id), "task_id": str(task.idempotency_key)},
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
        return AgentOutcome(
            output=result.output,
            message_history=json_value_from_bytes(result.all_messages_json()),
            usage=RunUsage(
                steps=agent_usage.requests,
                input_tokens=agent_usage.input_tokens,
                output_tokens=agent_usage.output_tokens,
            ),
        )
