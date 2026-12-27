"""ToolGate: the single application gate every Tool call must pass before MCP execution."""

from collections.abc import Mapping

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import PolicyViolationError
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.domain.hitl import HitlRequest
from agent_runtime.domain.runs import JsonValue, RunId
from agent_runtime.domain.tools import (
    PolicyDecision,
    PolicyEngine,
    PolicyEvaluation,
    RefusalCode,
    ToolRefusal,
    ToolSelection,
)


class ToolGate:
    """Evaluates Policy for each Tool call, audits decisions and defers writes for Approval."""

    def __init__(self, policy: PolicyEngine, audit: AuditService, hitl: HitlService) -> None:
        self._policy = policy
        self._audit = audit
        self._hitl = hitl

    def scoped(self, selection: ToolSelection) -> "ToolGate":
        """Return a ToolGate narrowed to one Agent Profile's Tool selection."""
        return ToolGate(
            policy=self._policy.with_selection(selection),
            audit=self._audit,
            hitl=self._hitl,
        )

    def evaluate(self, tool_name: str) -> PolicyEvaluation:
        """Evaluate the Policy for a Tool name."""
        return self._policy.evaluate(tool_name)

    def is_exposed(self, tool_name: str) -> bool:
        """Whether a Tool may be shown to the model."""
        return self._policy.is_exposed(tool_name)

    def exposed_tool_names(self, server_id: str) -> frozenset[str]:
        """Return the Tools of a server that may be shown to the model."""
        return self._policy.exposed_tool_names(server_id)

    async def authorize_call(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        args: Mapping[str, object],
        approved: bool = False,
    ) -> ToolRefusal | None:
        """Return None when the call may execute; otherwise audit denial and return a refusal.

        Unapproved require_approval Tools never reach MCP through this method: the adapter must
        defer them via Pydantic AI, and a direct call fails closed with a refusal.
        """
        evaluation = self._policy.evaluate(tool_name)
        if evaluation.decision is PolicyDecision.ALLOW:
            return None
        if evaluation.decision is PolicyDecision.REQUIRE_APPROVAL and approved:
            return None
        if evaluation.decision is PolicyDecision.REQUIRE_APPROVAL:
            await self._audit.record_policy_denied(
                run_id=run_id,
                task_id=task_id,
                evaluation=evaluation,
                reason="approval_required_without_approval",
            )
            return ToolRefusal(
                tool_name=tool_name,
                code=RefusalCode.POLICY_DENIED,
                message=f"Tool {tool_name!r} requires human approval before execution.",
            )
        refusal = self._policy.refusal(evaluation)
        await self._audit.record_policy_denied(
            run_id=run_id,
            task_id=task_id,
            evaluation=evaluation,
            reason=evaluation.reason,
        )
        return refusal

    async def refuse_attempt(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        reason: str | None = None,
    ) -> dict[str, JsonValue]:
        """Audit policy.denied and return a structured refusal for an attempted Tool call."""
        evaluation = self._policy.evaluate(tool_name)
        if evaluation.decision in (PolicyDecision.ALLOW, PolicyDecision.REQUIRE_APPROVAL):
            refusal = ToolRefusal(
                tool_name=tool_name,
                code=RefusalCode.TOOL_UNAVAILABLE,
                message=(
                    f"Tool {tool_name!r} is not available in the current runtime configuration."
                ),
            )
            effective_reason = reason or "tool_unavailable"
        else:
            refusal = self._policy.refusal(evaluation)
            effective_reason = reason or evaluation.reason
        await self._audit.record_policy_denied(
            run_id=run_id,
            task_id=task_id,
            evaluation=evaluation,
            reason=effective_reason,
        )
        return refusal.to_json()

    async def record_tool_called(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        details: Mapping[str, object] | None = None,
    ) -> None:
        """Record audit tool.called after an allowed Tool invocation."""
        evaluation = self._policy.evaluate(tool_name)
        await self._audit.record_tool_called(
            run_id=run_id,
            task_id=task_id,
            tool_name=tool_name,
            risk_tier=evaluation.risk_tier,
            details=details,
        )

    async def request_approval(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_call_id: str,
        tool_name: str,
        args: Mapping[str, object],
    ) -> HitlRequest:
        """Create a pending approval HITL request and audit the policy decision.

        Nothing is executed here: the MCP Tool is not invoked until a human approves (S4).
        """
        evaluation = self._policy.evaluate(tool_name)
        if evaluation.decision is not PolicyDecision.REQUIRE_APPROVAL:
            raise PolicyViolationError(tool_name=tool_name, decision=evaluation.decision.value)
        request, created = await self._hitl.request_approval(
            run_id=run_id,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            args=args,
        )
        if created:
            await self._audit.record_policy_approval_required(
                run_id=run_id,
                task_id=task_id,
                evaluation=evaluation,
                tool_call_id=tool_call_id,
                hitl_request_id=request.id,
            )
            await self._audit.record_hitl_requested(run_id=run_id, task_id=task_id, request=request)
        return request
