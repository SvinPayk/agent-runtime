"""Runtime-owned Pydantic AI Tools (not backed by an MCP Server)."""

from typing import cast

from pydantic_ai import RunContext
from pydantic_ai.toolsets import FunctionToolset

from agent_runtime.application.delegation import DelegationService
from agent_runtime.application.tool_gate import ToolGate
from agent_runtime.domain.json import JsonValue
from agent_runtime.infrastructure.tool_gate_toolset import AgentRunDeps

DELEGATE_TOOL_NAME = "delegate_to_agent"
DELEGATE_TOOLSET_ID = "runtime"


def _delegation_audit_details(*, agent_id: str, result: dict[str, JsonValue]) -> dict[str, object]:
    details: dict[str, object] = {
        "target_agent_id": agent_id,
        "delegation_ok": result.get("ok") is True,
    }
    for result_key, audit_key in (
        ("task_id", "task_id"),
        ("child_run_id", "child_run_id"),
        ("status", "child_status"),
    ):
        value = result.get(result_key)
        if isinstance(value, str):
            details[audit_key] = value
    error = result.get("error")
    if isinstance(error, dict):
        code = cast(dict[str, JsonValue], error).get("code")
        if isinstance(code, str):
            details["error_code"] = code
    return details


def build_runtime_toolset(
    *, gate: ToolGate, delegation: DelegationService | None
) -> FunctionToolset[AgentRunDeps]:
    """Build the runtime-owned Toolset exposing delegate_to_agent to an opt-in profile."""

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
            result: dict[str, JsonValue] = {
                "ok": False,
                "agent_id": agent_id,
                "error": {
                    "code": "delegation_unavailable",
                    "message": "Delegation service is not configured in this runtime.",
                },
            }
        else:
            result = await delegation.delegate(
                parent_run_id=ctx.deps.run_id,
                agent_id=agent_id,
                task=task,
                idempotency_key=resolved_key,
            )
        await gate.record_tool_called(
            run_id=ctx.deps.run_id,
            task_id=ctx.deps.task_id,
            tool_name=DELEGATE_TOOL_NAME,
            details=_delegation_audit_details(agent_id=agent_id, result=result),
        )
        return result

    return FunctionToolset[AgentRunDeps](tools=[delegate_to_agent], id=DELEGATE_TOOLSET_ID)
