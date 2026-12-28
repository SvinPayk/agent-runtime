"""Pydantic AI toolsets and hooks that enforce ToolGate policy over MCP servers."""

import dataclasses
from collections.abc import Callable
from dataclasses import dataclass

from pydantic_ai import CallDeferred, ModelResponse, RunContext, ToolCallPart
from pydantic_ai.capabilities import Hooks
from pydantic_ai.exceptions import ApprovalRequired, ToolFailed
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset, FunctionToolset, ToolsetTool, WrapperToolset

from agent_runtime.application.errors import ConfirmedToolFailure
from agent_runtime.application.tool_gate import ToolGate
from agent_runtime.domain.hitl import HitlKind, hitl_metadata
from agent_runtime.domain.runs import JsonValue, RunId
from agent_runtime.domain.tools import PolicyDecision

POLICY_REFUSAL_TOOL_NAME = "policy_refusal"


@dataclass(frozen=True, slots=True)
class AgentRunDeps:
    """Per-Run dependencies handed to Pydantic AI tools and hooks."""

    run_id: RunId
    task_id: str


@dataclass
class ToolGateToolset(WrapperToolset[AgentRunDeps]):
    """MCP toolset wrapper: exposes only registry tools and routes every call through ToolGate."""

    server_id: str
    gate: ToolGate

    async def get_tools(
        self, ctx: RunContext[AgentRunDeps]
    ) -> dict[str, ToolsetTool[AgentRunDeps]]:
        """Return only Tools that Policy allows to show to the model."""
        tools = await super().get_tools(ctx)
        exposed = self.gate.exposed_tool_names(self.server_id)
        return {name: tool for name, tool in tools.items() if name in exposed}

    async def call_tool(
        self,
        name: str,
        tool_args: dict[str, object],
        ctx: RunContext[AgentRunDeps],
        tool: ToolsetTool[AgentRunDeps],
    ) -> JsonValue:
        """Authorize the Tool through ToolGate, execute MCP on allow, audit the call."""
        evaluation = self.gate.evaluate(name)
        if evaluation.decision is PolicyDecision.REQUIRE_APPROVAL and not ctx.tool_call_approved:
            raise ApprovalRequired
        refusal = await self.gate.authorize_call(
            run_id=ctx.deps.run_id,
            task_id=ctx.deps.task_id,
            tool_name=name,
            args=tool_args,
            approved=ctx.tool_call_approved,
        )
        if refusal is not None:
            return refusal.to_json()
        if self.gate.uses_ledger(name):
            inner_call = super().call_tool

            async def invoke() -> object:
                try:
                    return await inner_call(name, tool_args, ctx, tool)
                except ToolFailed as exc:
                    # MCP tool_error_behavior="failed" reports a completed Tool error result;
                    # transport/protocol failures stay ambiguous and are never marked failed.
                    raise ConfirmedToolFailure(error_type=type(exc).__name__) from exc

            execution = await self.gate.execute_write(
                run_id=ctx.deps.run_id,
                task_id=ctx.deps.task_id,
                tool_name=name,
                args=tool_args,
                invoke=invoke,
                tool_call_id=ctx.tool_call_id,
            )
            completed_key = execution.completed_idempotency_key
            if completed_key is not None and self.gate.requires_post_action_verification(name):
                request = await self.gate.request_post_action_verification(
                    run_id=ctx.deps.run_id,
                    task_id=ctx.deps.task_id,
                    tool_name=name,
                    args=tool_args,
                    idempotency_key=completed_key,
                    tool_call_id=ctx.tool_call_id,
                )
                raise CallDeferred(
                    metadata=hitl_metadata(
                        kind=HitlKind.VERIFICATION,
                        request_id=request.id,
                    ),
                    kind="external",
                )
            return execution.result
        result = await super().call_tool(name, tool_args, ctx, tool)
        await self.gate.record_tool_called(
            run_id=ctx.deps.run_id,
            task_id=ctx.deps.task_id,
            tool_name=name,
        )
        return result


def _requires_approval(
    gate: ToolGate,
) -> Callable[[RunContext[AgentRunDeps], ToolDefinition, dict[str, object]], bool]:
    def predicate(
        _ctx: RunContext[AgentRunDeps],
        tool_definition: ToolDefinition,
        _tool_args: dict[str, object],
    ) -> bool:
        return gate.evaluate(tool_definition.name).decision is PolicyDecision.REQUIRE_APPROVAL

    return predicate


def wrap_with_gate(
    wrapped: AbstractToolset[AgentRunDeps], *, server_id: str, gate: ToolGate
) -> AbstractToolset[AgentRunDeps]:
    """Wrap any Pydantic AI toolset with ToolGate filtering and approval deferral."""
    gated = ToolGateToolset(wrapped=wrapped, server_id=server_id, gate=gate)
    return gated.approval_required(_requires_approval(gate))


def build_gated_toolset(
    *, server_id: str, url: str, gate: ToolGate
) -> AbstractToolset[AgentRunDeps]:
    """Connect to an MCP Server and wrap it with ToolGate and Pydantic AI approval deferral."""
    raw: MCPToolset[AgentRunDeps] = MCPToolset(
        url,
        id=server_id,
        include_instructions=False,
        tool_error_behavior="failed",
    )
    return wrap_with_gate(raw, server_id=server_id, gate=gate)


def build_policy_refusal_toolset(gate: ToolGate) -> FunctionToolset[AgentRunDeps]:
    """Runtime-only function tool that returns structured refusals for denied model calls."""

    async def policy_refusal(ctx: RunContext[AgentRunDeps], tool_name: str) -> dict[str, JsonValue]:
        """Return a structured policy refusal for an attempted Tool call."""
        return await gate.refuse_attempt(
            run_id=ctx.deps.run_id,
            task_id=ctx.deps.task_id,
            tool_name=tool_name,
        )

    return FunctionToolset[AgentRunDeps](tools=[policy_refusal], id="runtime-policy")


def build_policy_hooks(gate: ToolGate) -> Hooks[AgentRunDeps]:
    """Annotate Tool spans with Policy risk tier and hide/rewrite disallowed Tool calls.

    ``before_tool_execute`` attaches ``run.id``/``task.id``/``tool.name``/``tool.risk_tier`` to
    the active Pydantic AI Tool span (including deferred Approval calls), while the model-request
    hooks hide the refusal helper tool and rewrite disallowed calls into refusals.
    """

    def before_tool_execute(
        ctx: RunContext[AgentRunDeps],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: dict[str, object],
    ) -> dict[str, object]:
        del tool_def
        gate.annotate_tool_call(
            run_id=ctx.deps.run_id,
            task_id=ctx.deps.task_id,
            tool_name=call.tool_name,
        )
        return args

    def before_model_request(
        _ctx: RunContext[AgentRunDeps], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        params = request_context.model_request_parameters
        visible = [tool for tool in params.function_tools if tool.name != POLICY_REFUSAL_TOOL_NAME]
        if len(visible) == len(params.function_tools):
            return request_context
        return dataclasses.replace(
            request_context,
            model_request_parameters=dataclasses.replace(params, function_tools=visible),
        )

    def after_model_request(
        _ctx: RunContext[AgentRunDeps],
        *,
        request_context: ModelRequestContext,
        response: ModelResponse,
    ) -> ModelResponse:
        params = request_context.model_request_parameters
        callable_names = (
            {tool.name for tool in params.function_tools}
            | {tool.name for tool in params.output_tools}
            | {POLICY_REFUSAL_TOOL_NAME}
        )
        new_parts = list(response.parts)
        changed = False
        for index, part in enumerate(response.parts):
            if isinstance(part, ToolCallPart) and part.tool_name not in callable_names:
                new_parts[index] = ToolCallPart(
                    tool_name=POLICY_REFUSAL_TOOL_NAME,
                    args={"tool_name": part.tool_name},
                    tool_call_id=part.tool_call_id,
                )
                changed = True
        if not changed:
            return response
        return dataclasses.replace(response, parts=new_parts)

    return Hooks[AgentRunDeps](
        before_model_request=before_model_request,
        after_model_request=after_model_request,
        before_tool_execute=before_tool_execute,
    )
