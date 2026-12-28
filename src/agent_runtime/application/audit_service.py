"""AuditService: records append-only Audit events without note content or secrets."""

from collections.abc import Mapping
from datetime import datetime

from agent_runtime.application.ports import AuditRepository, Clock
from agent_runtime.domain.agent_config import (
    model_config_to_json,
    profile_snapshot_audit_summary,
)
from agent_runtime.domain.audit import (
    ACTOR_RUNTIME,
    ACTOR_USER,
    AuditEvent,
    AuditEventDraft,
    AuditEventType,
)
from agent_runtime.domain.budgets import (
    BudgetLimit,
    RunBudget,
    RunUsage,
    run_budget_to_json,
    run_usage_to_json,
)
from agent_runtime.domain.hitl import HitlDecision, HitlRequest, HitlRequestId, HitlStatus
from agent_runtime.domain.json import JsonValue, sanitize_json_object
from agent_runtime.domain.ledger import LedgerKey, LedgerStatus
from agent_runtime.domain.runs import Run, RunId, RunStatus
from agent_runtime.domain.tools import PolicyDecision, PolicyEvaluation, RiskTier


class AuditService:
    """Application service that stamps and appends Audit events."""

    def __init__(self, repository: AuditRepository, clock: Clock) -> None:
        self._repository = repository
        self._clock = clock

    async def record_event(
        self,
        *,
        event_type: str,
        actor: str,
        run_id: RunId | None = None,
        task_id: str | None = None,
        tool_name: str | None = None,
        hitl_request_id: HitlRequestId | None = None,
        payload: Mapping[str, object] | None = None,
    ) -> AuditEvent:
        """Append one NUL-sanitized Audit event stamped with the current time."""
        draft = AuditEventDraft(
            occurred_at=self._clock.now(),
            run_id=run_id,
            task_id=task_id,
            event_type=event_type,
            actor=actor,
            tool_name=tool_name,
            hitl_request_id=hitl_request_id,
            payload=sanitize_json_object(payload or {}),
        )
        return await self._repository.append(draft)

    async def record_run_created(self, run: Run) -> AuditEvent:
        """Record that a client created a new Run with its agent and snapshot metadata."""
        payload: dict[str, JsonValue] = {
            "status": run.status.value,
            "agent_id": str(run.agent_id),
        }
        if run.parent_run_id is not None:
            payload["parent_run_id"] = str(run.parent_run_id)
        if run.profile_snapshot is not None:
            payload["model"] = model_config_to_json(run.profile_snapshot.model)
            payload["profile_snapshot"] = profile_snapshot_audit_summary(run.profile_snapshot)
        return await self.record_event(
            event_type=AuditEventType.RUN_CREATED,
            actor=ACTOR_USER,
            run_id=run.id,
            task_id=str(run.idempotency_key),
            payload=payload,
        )

    def run_cancelled_event(self, run: Run, *, cancelled_at: datetime) -> AuditEventDraft:
        """Build the run.cancelled event persisted atomically with the cancel transition."""
        return AuditEventDraft(
            occurred_at=cancelled_at,
            run_id=run.id,
            task_id=str(run.idempotency_key),
            event_type=AuditEventType.RUN_CANCELLED,
            actor=ACTOR_USER,
            tool_name=None,
            hitl_request_id=None,
            payload=sanitize_json_object(
                {"status": RunStatus.CANCELLED.value, "agent_id": str(run.agent_id)}
            ),
        )

    async def record_policy_denied(
        self,
        *,
        run_id: RunId,
        task_id: str,
        evaluation: PolicyEvaluation,
        reason: str,
    ) -> AuditEvent:
        """Record that ToolGate refused a Tool call without executing it."""
        return await self.record_event(
            event_type=AuditEventType.POLICY_DENIED,
            actor=ACTOR_RUNTIME,
            run_id=run_id,
            task_id=task_id,
            tool_name=evaluation.tool_name,
            payload={
                "decision": evaluation.decision.value,
                "reason": reason,
                "risk_tier": _risk_tier_value(evaluation.risk_tier),
            },
        )

    async def record_policy_approval_required(
        self,
        *,
        run_id: RunId,
        task_id: str,
        evaluation: PolicyEvaluation,
        tool_call_id: str,
        hitl_request_id: HitlRequestId,
    ) -> AuditEvent:
        """Record that Policy requires human Approval for a deferred Tool call."""
        spec = evaluation.spec
        return await self.record_event(
            event_type=AuditEventType.POLICY_APPROVAL_REQUIRED,
            actor=ACTOR_RUNTIME,
            run_id=run_id,
            task_id=task_id,
            tool_name=evaluation.tool_name,
            hitl_request_id=hitl_request_id,
            payload={
                "decision": evaluation.decision.value,
                "reason": evaluation.reason,
                "risk_tier": _risk_tier_value(evaluation.risk_tier),
                "policy": (
                    evaluation.policy.value
                    if evaluation.policy is not None
                    else PolicyDecision.REQUIRE_APPROVAL.value
                ),
                "verifier": spec.verifier if spec is not None else None,
                "tool_call_id": tool_call_id,
            },
        )

    async def record_hitl_requested(
        self, *, run_id: RunId, task_id: str, request: HitlRequest
    ) -> AuditEvent:
        """Record that a pending HITL request was created for a Run."""
        return await self.record_event(
            event_type=AuditEventType.HITL_REQUESTED,
            actor=ACTOR_RUNTIME,
            run_id=run_id,
            task_id=task_id,
            tool_name=request.tool_name,
            hitl_request_id=request.id,
            payload={
                "kind": request.kind.value,
                "status": request.status.value,
                "tool_name": request.tool_name,
                "tool_call_id": request.tool_call_id,
                "expires_at": (
                    request.expires_at.isoformat() if request.expires_at is not None else None
                ),
            },
        )

    async def record_hitl_resolved(
        self,
        *,
        run_id: RunId,
        task_id: str | None,
        request: HitlRequest,
        decision: HitlDecision,
        decided_by: str | None,
    ) -> AuditEvent:
        """Record that a human resolved a pending HITL request without its content."""
        return await self.record_event(
            event_type=AuditEventType.HITL_RESOLVED,
            actor=ACTOR_USER,
            run_id=run_id,
            task_id=task_id,
            tool_name=request.tool_name,
            hitl_request_id=request.id,
            payload={
                "kind": request.kind.value,
                "status": HitlStatus.RESOLVED.value,
                "decision": decision.value,
                "tool_name": request.tool_name,
                "tool_call_id": request.tool_call_id,
                "decided_by": decided_by,
            },
        )

    async def record_hitl_expired(
        self,
        *,
        run_id: RunId,
        task_id: str | None,
        request: HitlRequest,
    ) -> AuditEvent:
        """Record that a pending HITL request exceeded its TTL and was expired."""
        return await self.record_event(
            event_type=AuditEventType.HITL_EXPIRED,
            actor=ACTOR_RUNTIME,
            run_id=run_id,
            task_id=task_id,
            tool_name=request.tool_name,
            hitl_request_id=request.id,
            payload={
                "kind": request.kind.value,
                "status": HitlStatus.EXPIRED.value,
                "tool_name": request.tool_name,
                "tool_call_id": request.tool_call_id,
                "expires_at": (
                    request.expires_at.isoformat() if request.expires_at is not None else None
                ),
            },
        )

    async def record_tool_called(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        risk_tier: RiskTier | None,
        details: Mapping[str, object] | None = None,
    ) -> AuditEvent:
        """Record that an allowed Tool was actually invoked through ToolGate."""
        payload: dict[str, JsonValue] = {
            "decision": PolicyDecision.ALLOW.value,
            "risk_tier": _risk_tier_value(risk_tier),
        }
        if details is not None:
            payload.update(sanitize_json_object(details))
        return await self.record_event(
            event_type=AuditEventType.TOOL_CALLED,
            actor=tool_name,
            run_id=run_id,
            task_id=task_id,
            tool_name=tool_name,
            payload=payload,
        )

    async def record_ledger_claimed(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        idempotency_key: LedgerKey,
        attempt: int,
    ) -> AuditEvent:
        """Record that a write Tool call atomically claimed a Ledger key with a Lease."""
        return await self._record_ledger_event(
            event_type=AuditEventType.LEDGER_CLAIMED,
            status=LedgerStatus.CLAIMED,
            run_id=run_id,
            task_id=task_id,
            tool_name=tool_name,
            idempotency_key=idempotency_key,
            attempt=attempt,
        )

    async def record_ledger_completed(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        idempotency_key: LedgerKey,
        attempt: int,
    ) -> AuditEvent:
        """Record that a claimed write Tool call completed and stored its result."""
        return await self._record_ledger_event(
            event_type=AuditEventType.LEDGER_COMPLETED,
            status=LedgerStatus.COMPLETED,
            run_id=run_id,
            task_id=task_id,
            tool_name=tool_name,
            idempotency_key=idempotency_key,
            attempt=attempt,
        )

    async def record_ledger_failed(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        idempotency_key: LedgerKey,
        attempt: int,
        error_code: str | None,
    ) -> AuditEvent:
        """Record that a claimed write Tool call failed with a confirmed error."""
        return await self._record_ledger_event(
            event_type=AuditEventType.LEDGER_FAILED,
            status=LedgerStatus.FAILED,
            run_id=run_id,
            task_id=task_id,
            tool_name=tool_name,
            idempotency_key=idempotency_key,
            attempt=attempt,
            error_code=error_code,
        )

    async def record_ledger_uncertain(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        idempotency_key: LedgerKey,
        attempt: int,
        error_code: str | None,
    ) -> AuditEvent:
        """Record that a claimed write Tool call has an ambiguous, non-retryable outcome."""
        return await self._record_ledger_event(
            event_type=AuditEventType.LEDGER_UNCERTAIN,
            status=LedgerStatus.UNCERTAIN,
            run_id=run_id,
            task_id=task_id,
            tool_name=tool_name,
            idempotency_key=idempotency_key,
            attempt=attempt,
            error_code=error_code,
        )

    async def record_ledger_replayed(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        idempotency_key: LedgerKey,
        attempt: int,
    ) -> AuditEvent:
        """Record that a repeated write Tool call returned a completed stored result."""
        return await self._record_ledger_event(
            event_type=AuditEventType.LEDGER_REPLAYED,
            status=LedgerStatus.COMPLETED,
            run_id=run_id,
            task_id=task_id,
            tool_name=tool_name,
            idempotency_key=idempotency_key,
            attempt=attempt,
        )

    async def _record_ledger_event(
        self,
        *,
        event_type: AuditEventType,
        status: LedgerStatus,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        idempotency_key: LedgerKey,
        attempt: int,
        error_code: str | None = None,
    ) -> AuditEvent:
        payload: dict[str, JsonValue] = {
            "idempotency_key": idempotency_key,
            "attempt": attempt,
            "status": status.value,
        }
        if error_code is not None:
            payload["error_code"] = error_code
        return await self.record_event(
            event_type=event_type,
            actor=ACTOR_RUNTIME,
            run_id=run_id,
            task_id=task_id,
            tool_name=tool_name,
            payload=payload,
        )

    def budget_exceeded_event(
        self,
        *,
        run_id: RunId,
        task_id: str,
        limit: BudgetLimit,
        budget: RunBudget,
        usage: RunUsage,
        error_code: str,
    ) -> AuditEventDraft:
        """Build the budget.exceeded event persisted atomically with the Run transition."""
        return AuditEventDraft(
            occurred_at=self._clock.now(),
            run_id=run_id,
            task_id=task_id,
            event_type=AuditEventType.BUDGET_EXCEEDED,
            actor=ACTOR_RUNTIME,
            tool_name=None,
            hitl_request_id=None,
            payload=sanitize_json_object(
                {
                    "limit": limit.value,
                    "error_code": error_code,
                    "budget": run_budget_to_json(budget),
                    "usage": run_usage_to_json(usage),
                }
            ),
        )

    async def list_for_run(self, run_id: RunId) -> list[AuditEvent]:
        """Return the ordered audit chain of a Run."""
        return await self._repository.list_for_run(run_id)


def _risk_tier_value(risk_tier: RiskTier | None) -> str | None:
    return risk_tier.value if risk_tier is not None else None
