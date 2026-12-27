"""HitlService: creates, resolves and expires durable HITL requests."""

from collections.abc import Mapping
from datetime import datetime

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import (
    HitlConflictError,
    HitlExpiredError,
    HitlNotFoundError,
    HitlStateConflictError,
    HitlUnsupportedKindError,
)
from agent_runtime.application.ports import (
    Clock,
    DeferredDecision,
    HitlRepository,
    IdGenerator,
    RunRepository,
)
from agent_runtime.domain.audit import ACTOR_USER, AuditEventType
from agent_runtime.domain.hitl import (
    DEFAULT_APPROVAL_TTL,
    ApprovalResolutionVerdict,
    HitlDraft,
    HitlKind,
    HitlRequest,
    HitlRequestId,
    HitlStatus,
    approval_resolution_verdict,
    approval_response,
)
from agent_runtime.domain.json import sanitize_json_object
from agent_runtime.domain.ledger import LedgerKey
from agent_runtime.domain.runs import Run, RunError, RunId


class HitlService:
    """Application service for durable human-in-the-loop requests."""

    def __init__(
        self,
        repository: HitlRepository,
        clock: Clock,
        ids: IdGenerator,
        *,
        audit: AuditService,
        runs: RunRepository,
    ) -> None:
        self._repository = repository
        self._clock = clock
        self._ids = ids
        self._audit = audit
        self._runs = runs

    async def request_approval(
        self,
        *,
        run_id: RunId,
        tool_call_id: str,
        tool_name: str,
        args: Mapping[str, object],
    ) -> tuple[HitlRequest, bool]:
        """Create a pending approval request with the default 24h TTL (idempotent per call)."""
        return await self._create_pending(
            run_id=run_id,
            kind=HitlKind.APPROVAL,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            payload={"args": sanitize_json_object(args)},
            created_at=self._clock.now(),
        )

    async def request_verification(
        self,
        *,
        run_id: RunId,
        tool_name: str,
        args: Mapping[str, object],
        reason: str,
        error_code: str,
        idempotency_key: LedgerKey,
        tool_call_id: str | None = None,
    ) -> tuple[HitlRequest, bool]:
        """Create a pending verification request with the default 24h TTL (idempotent per call)."""
        resolved_call_id = (
            tool_call_id
            if tool_call_id is not None and tool_call_id.strip()
            else f"ledger:{idempotency_key}"
        )
        return await self._create_pending(
            run_id=run_id,
            kind=HitlKind.VERIFICATION,
            tool_call_id=resolved_call_id,
            tool_name=tool_name,
            payload={
                "tool": tool_name,
                "args": sanitize_json_object(args),
                "reason": reason,
                "error_code": error_code,
                "idempotency_key": str(idempotency_key),
            },
            created_at=self._clock.now(),
        )

    async def get(self, hitl_id: HitlRequestId) -> HitlRequest:
        """Fetch one HITL request, raising HitlNotFoundError when absent."""
        request = await self._repository.get(hitl_id)
        if request is None:
            raise HitlNotFoundError(hitl_id)
        return request

    async def list_by_status(self, status: HitlStatus) -> list[HitlRequest]:
        """Return the operator queue for one HITL status, oldest first."""
        return await self._repository.list_by_status(status)

    async def list_for_run(self, run_id: RunId) -> list[HitlRequest]:
        """Return every HITL request of a Run, oldest first."""
        return await self._repository.list_by_run(run_id)

    async def resolve_approval(
        self,
        hitl_id: HitlRequestId,
        *,
        approved: bool,
        comment: str | None,
        decided_by: str = ACTOR_USER,
    ) -> HitlRequest:
        """Apply a one-time approval decision; repeat, expired or non-approval -> conflict/error."""
        now = self._clock.now()
        request = await self.get(hitl_id)
        verdict = approval_resolution_verdict(request, now=now)
        if verdict is ApprovalResolutionVerdict.UNSUPPORTED_KIND:
            raise HitlUnsupportedKindError(hitl_id, request.kind)
        if verdict is ApprovalResolutionVerdict.ALREADY_RESOLVED:
            raise HitlConflictError()
        if verdict is ApprovalResolutionVerdict.EXPIRED:
            await self._expire_on_resolve(hitl_id, now=now)
            raise HitlExpiredError(hitl_id)

        resolved = await self._repository.resolve_if_pending(
            hitl_id,
            response=approval_response(approved=approved, comment=comment),
            decided_by=decided_by,
            resolved_at=now,
            now=now,
        )
        if resolved is None:
            current = await self._repository.get(hitl_id)
            if current is not None and current.status is HitlStatus.EXPIRED:
                raise HitlExpiredError(hitl_id)
            raise HitlConflictError()
        run = await self._runs.get(resolved.run_id)
        await self._audit.record_hitl_resolved(
            run_id=resolved.run_id,
            task_id=_task_id(run),
            request=resolved,
            approved=approved,
            decided_by=decided_by,
        )
        return resolved

    async def expire_overdue(self) -> list[HitlRequest]:
        """Expire due pending HITL requests and heal waiting Runs left by a crash window."""
        now = self._clock.now()
        expired = await self._repository.expire_due(now=now)
        for request in expired:
            await self._after_expired(request, now=now)
        await self._recover_expired_waiting_runs(now=now)
        return expired

    async def resolved_approval_decisions(self, run_id: RunId) -> tuple[DeferredDecision, ...]:
        """Build ordered approval decisions for the current deferred batch of a Run."""
        requests = await self._repository.list_by_run(run_id)
        decisions: list[DeferredDecision] = []
        for request in requests:
            if request.kind is not HitlKind.APPROVAL or request.status is not HitlStatus.RESOLVED:
                continue
            if request.tool_call_id is None:
                raise HitlStateConflictError(
                    f"Resolved approval HITL request {request.id} has no tool_call_id"
                )
            response = request.response
            if not isinstance(response, dict):
                raise HitlStateConflictError(
                    f"HITL request {request.id} has no approval response object"
                )
            approved = response.get("approved")
            if not isinstance(approved, bool):
                raise HitlStateConflictError(
                    f"HITL request {request.id} has no boolean approved decision"
                )
            raw_comment = response.get("comment")
            decisions.append(
                DeferredDecision(
                    tool_call_id=request.tool_call_id,
                    approved=approved,
                    comment=raw_comment if isinstance(raw_comment, str) else None,
                    decided_by=request.decided_by,
                )
            )
        return tuple(decisions)

    async def _expire_on_resolve(self, hitl_id: HitlRequestId, *, now: datetime) -> None:
        expired = await self._repository.expire_if_pending(hitl_id, now=now)
        if expired is not None:
            await self._after_expired(expired, now=now)
            return
        current = await self._repository.get(hitl_id)
        if current is not None and current.status is HitlStatus.EXPIRED:
            return
        raise HitlConflictError()

    async def _after_expired(self, request: HitlRequest, *, now: datetime) -> None:
        run = await self._runs.get(request.run_id)
        await self._audit.record_hitl_expired(
            run_id=request.run_id,
            task_id=_task_id(run),
            request=request,
        )
        await self._fail_waiting_run(request=request, now=now)

    async def _recover_expired_waiting_runs(self, *, now: datetime) -> None:
        for run in await self._runs.list_waiting_hitl_with_expired_hitl():
            requests = [
                request
                for request in await self._repository.list_by_run(run.id)
                if request.status is HitlStatus.EXPIRED
            ]
            if not requests:
                continue
            events = await self._audit.list_for_run(run.id)
            audited_ids = {
                event.hitl_request_id
                for event in events
                if event.event_type == AuditEventType.HITL_EXPIRED
            }
            for request in requests:
                if request.id in audited_ids:
                    continue
                await self._audit.record_hitl_expired(
                    run_id=request.run_id,
                    task_id=_task_id(run),
                    request=request,
                )
            await self._fail_waiting_run(request=requests[0], now=now)

    async def _fail_waiting_run(self, *, request: HitlRequest, now: datetime) -> None:
        await self._runs.fail_waiting_hitl(
            request.run_id,
            error=RunError(
                code="hitl_expired",
                message=f"HITL request {request.id} expired before a decision",
            ),
            finished_at=now,
        )

    async def _create_pending(
        self,
        *,
        run_id: RunId,
        kind: HitlKind,
        tool_call_id: str,
        tool_name: str,
        payload: Mapping[str, object],
        created_at: datetime,
    ) -> tuple[HitlRequest, bool]:
        draft = HitlDraft(
            id=HitlRequestId(self._ids.new_id()),
            run_id=run_id,
            kind=kind,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            payload=sanitize_json_object(payload),
            expires_at=created_at + DEFAULT_APPROVAL_TTL,
            created_at=created_at,
        )
        return await self._repository.create_if_absent(draft)


def _task_id(run: Run | None) -> str | None:
    return str(run.idempotency_key) if run is not None else None
