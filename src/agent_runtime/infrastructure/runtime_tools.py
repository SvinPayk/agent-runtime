"""Runtime-owned Pydantic AI Tools (not backed by an MCP Server)."""

from pydantic_ai import CallDeferred, RunContext, Tool
from pydantic_ai.toolsets import FunctionToolset

from agent_runtime.application.delegation import DelegationOutcome, DelegationService
from agent_runtime.application.errors import DelegationErrorCode
from agent_runtime.application.tool_gate import ToolGate
from agent_runtime.domain.json import JsonValue
from agent_runtime.infrastructure.tool_gate_toolset import AgentRunDeps

DELEGATE_TOOL_NAME = "delegate_to_agent"
ASK_HUMAN_TOOL_NAME = "ask_human"
DELEGATE_TOOLSET_ID = "runtime"


def build_runtime_toolset(
    *,
    gate: ToolGate,
    delegation: DelegationService | None,
    include_delegate: bool = True,
    include_ask_human: bool = True,
) -> FunctionToolset[AgentRunDeps]:
    """Build the runtime-owned Toolset exposing only profile-selected runtime Tools."""
    tools: list[Tool[AgentRunDeps]] = []

    if include_delegate:

        async def delegate_to_agent(
            ctx: RunContext[AgentRunDeps],
            agent_id: str,
            task: str,
            idempotency_key: str | None = None,
        ) -> dict[str, JsonValue]:
            """Delegate a task to another agent via A2A and return its structured result.

            Pass ``idempotency_key`` to reuse one child Run across repeated calls; when omitted,
            the current model tool call id scopes the child Run for this call only.
            """
            refusal = await gate.authorize_call(
                run_id=ctx.deps.run_id,
                task_id=ctx.deps.task_id,
                tool_name=DELEGATE_TOOL_NAME,
                args={"agent_id": agent_id, "task": task},
            )
            if refusal is not None:
                return refusal.to_json()
            resolved_key = idempotency_key if idempotency_key is not None else ctx.tool_call_id
            if delegation is None:
                outcome = DelegationOutcome.failure(
                    agent_id=agent_id,
                    code=DelegationErrorCode.DELEGATION_UNAVAILABLE,
                    message="Delegation service is not configured in this runtime.",
                )
            else:
                outcome = await delegation.delegate(
                    parent_run_id=ctx.deps.run_id,
                    agent_id=agent_id,
                    task=task,
                    idempotency_key=resolved_key,
                )
            await gate.record_tool_called(
                run_id=ctx.deps.run_id,
                task_id=ctx.deps.task_id,
                tool_name=DELEGATE_TOOL_NAME,
                details=outcome.audit_details(target_agent_id=agent_id),
            )
            paused = outcome.hitl_pending_error()
            if paused is not None:
                raise paused
            return outcome.to_json()

        tools.append(Tool(delegate_to_agent, name=DELEGATE_TOOL_NAME))

    if include_ask_human:

        async def ask_human(
            ctx: RunContext[AgentRunDeps],
            question: str,
        ) -> str | dict[str, JsonValue]:
            """Ask the operator a clarifying question and wait for their durable answer."""
            refusal = await gate.authorize_call(
                run_id=ctx.deps.run_id,
                task_id=ctx.deps.task_id,
                tool_name=ASK_HUMAN_TOOL_NAME,
                args={"question": question},
            )
            if refusal is not None:
                return refusal.to_json()
            raise CallDeferred(kind="question")

        tools.append(Tool(ask_human, name=ASK_HUMAN_TOOL_NAME))

    return FunctionToolset[AgentRunDeps](tools=tools, id=DELEGATE_TOOLSET_ID)
