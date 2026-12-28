"""HitlService: creates, resolves and expires durable HITL requests."""

from collections.abc import Mapping
from datetime import datetime

import structlog

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import (
    HitlConflictError,
    HitlExpiredError,
    HitlInvalidResolutionError,
    HitlNotFoundError,
    HitlStateConflictError,
    HitlUnsupportedKindError,
)
from agent_runtime.application.ports import (
    Clock,
    DeferredCallDecision,
    DeferredDecision,
    HitlRepository,
    IdGenerator,
    RunRepository,
)
from agent_runtime.application.tracing import NULL_TRACING, TraceValue, Tracing
from agent_runtime.domain.audit import ACTOR_USER, AuditEventType
from agent_runtime.domain.errors import RunError
from agent_runtime.domain.hitl import (
    DEFAULT_APPROVAL_TTL,
    HitlDecision,
    HitlDraft,
    HitlKind,
    HitlRequest,
    HitlRequestId,
    HitlResolutionVerdict,
    HitlStatus,
    HitlWaitOutcome,
    VerificationReason,
    approval_response,
    clean_approval_comment,
    clean_input_text,
    input_response,
    is_post_action_verification,
    resolution_verdict,
    verification_response,
)
from agent_runtime.domain.json import JsonValue, sanitize_json_object
from agent_runtime.domain.ledger import LedgerKey, VerificationResult
from agent_runtime.domain.runs import Run, RunId

logger = structlog.get_logger(__name__)

_DECISION_WAIT_OUTCOME: dict[HitlDecision, HitlWaitOutcome] = {
    HitlDecision.APPROVED: HitlWaitOutcome.APPROVED,
    HitlDecision.REJECTED: HitlWaitOutcome.REJECTED,
    HitlDecision.ANSWERED: HitlWaitOutcome.ANSWERED,
    HitlDecision.CONFIRMED: HitlWaitOutcome.CONFIRMED,
}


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
        tracing: Tracing = NULL_TRACING,
    ) -> None:
        self._repository = repository
        self._clock = clock
        self._ids = ids
        self._audit = audit
        self._runs = runs
        self._tracing = tracing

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

    async def request_input(
        self,
        *,
        run_id: RunId,
        tool_call_id: str,
        question: str,
        tool_name: str = "ask_human",
    ) -> tuple[HitlRequest, bool]:
        """Create a pending input-required question with the default 24h TTL."""
        return await self._create_pending(
            run_id=run_id,
            kind=HitlKind.INPUT,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            payload={"question": sanitize_json_object({"question": question})["question"]},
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
        """Create a pending uncertain-write verification request (idempotent per call)."""
        resolved_call_id = _verification_call_id(tool_call_id, idempotency_key)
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

    async def request_post_action_verification(
        self,
        *,
        run_id: RunId,
        tool_name: str,
        args: Mapping[str, object],
        idempotency_key: LedgerKey,
        read_back: VerificationResult,
        tool_call_id: str | None = None,
    ) -> tuple[HitlRequest, bool]:
        """Create a pending post-action verification request with its receipt (idempotent)."""
        resolved_call_id = _verification_call_id(tool_call_id, idempotency_key)
        return await self._create_pending(
            run_id=run_id,
            kind=HitlKind.VERIFICATION,
            tool_call_id=resolved_call_id,
            tool_name=tool_name,
            payload={
                "tool": tool_name,
                "args": sanitize_json_object(args),
                "read_back": {
                    "outcome": read_back.outcome.value,
                    "result": read_back.result,
                },
                "reason": VerificationReason.POST_ACTION.value,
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

    async def record_cancelled_waits(self, *, run: Run, cancelled_at: datetime) -> None:
        """Record hitl.wait spans with outcome cancelled for HITL closed by Run cancellation."""
        requests = await self._repository.list_by_run(run.id)
        for request in requests:
            if request.status is not HitlStatus.CANCELLED:
                continue
            self._record_wait_span(
                run=run,
                request=request,
                outcome=HitlWaitOutcome.CANCELLED,
                end_time=request.resolved_at or cancelled_at,
            )

    async def resolve_approval(
        self,
        hitl_id: HitlRequestId,
        *,
        approved: bool,
        comment: str | None,
        decided_by: str = ACTOR_USER,
    ) -> HitlRequest:
        """Apply a one-time approval decision; repeat, expired or wrong kind -> conflict/error."""
        return await self._resolve(
            hitl_id,
            expected_kind=HitlKind.APPROVAL,
            response=approval_response(approved=approved, comment=comment),
            decision=HitlDecision.APPROVED if approved else HitlDecision.REJECTED,
            decided_by=decided_by,
        )

    async def resolve_input(
        self,
        hitl_id: HitlRequestId,
        *,
        text: str,
        decided_by: str = ACTOR_USER,
    ) -> HitlRequest:
        """Apply a one-time answer to an input-required HITL request."""
        cleaned = clean_input_text(text)
        if not cleaned:
            raise HitlInvalidResolutionError("HITL input answer text must not be blank")
        return await self._resolve(
            hitl_id,
            expected_kind=HitlKind.INPUT,
            response=input_response(text=cleaned),
            decision=HitlDecision.ANSWERED,
            decided_by=decided_by,
        )

    async def resolve_verification(
        self,
        hitl_id: HitlRequestId,
        *,
        confirmed: bool,
        comment: str | None,
        decided_by: str = ACTOR_USER,
    ) -> HitlRequest:
        """Apply a one-time verification decision; rejection atomically fails the waiting Run."""
        now = self._clock.now()
        return await self._resolve(
            hitl_id,
            expected_kind=HitlKind.VERIFICATION,
            response=verification_response(confirmed=confirmed, comment=comment),
            decision=HitlDecision.CONFIRMED if confirmed else HitlDecision.REJECTED,
            decided_by=decided_by,
            now=now,
            rejection=(
                None
                if confirmed
                else RunError(
                    code="verification_rejected",
                    message=_verification_rejection_message(comment),
                )
            ),
        )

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

    async def resolved_call_decisions(self, run_id: RunId) -> tuple[DeferredCallDecision, ...]:
        """Build ordered human answers for deferred input/verification Tool calls of a Run."""
        requests = await self._repository.list_by_run(run_id)
        decisions: list[DeferredCallDecision] = []
        for request in requests:
            if request.status is not HitlStatus.RESOLVED:
                continue
            if request.kind is HitlKind.INPUT:
                decisions.append(_input_call_decision(request))
            elif request.kind is HitlKind.VERIFICATION and is_post_action_verification(request):
                decision = _verification_call_decision(request)
                if decision is not None:
                    decisions.append(decision)
        return tuple(decisions)

    async def _resolve(
        self,
        hitl_id: HitlRequestId,
        *,
        expected_kind: HitlKind,
        response: dict[str, JsonValue],
        decision: HitlDecision,
        decided_by: str,
        now: datetime | None = None,
        rejection: RunError | None = None,
    ) -> HitlRequest:
        resolved_now = self._clock.now() if now is None else now
        request = await self.get(hitl_id)
        result = resolution_verdict(request, expected_kind=expected_kind, now=resolved_now)
        if result is HitlResolutionVerdict.UNSUPPORTED_KIND:
            raise HitlUnsupportedKindError(hitl_id, request.kind)
        if result is HitlResolutionVerdict.UNSUPPORTED_REQUEST:
            raise HitlInvalidResolutionError(
                f"HITL request {hitl_id} is an uncertain-write escalation; "
                "human resolution is not supported"
            )
        if result is HitlResolutionVerdict.ALREADY_RESOLVED:
            raise HitlConflictError()
        if result is HitlResolutionVerdict.CANCELLED:
            raise HitlConflictError(f"HITL request {hitl_id} was cancelled with its Run")
        if result is HitlResolutionVerdict.EXPIRED:
            await self._expire_on_resolve(hitl_id, now=resolved_now)
            raise HitlExpiredError(hitl_id)

        if rejection is None:
            resolved = await self._repository.resolve_if_pending(
                hitl_id,
                response=response,
                decided_by=decided_by,
                resolved_at=resolved_now,
                now=resolved_now,
            )
        else:
            resolved = await self._runs.resolve_rejected_verification(
                hitl_id,
                response=response,
                decided_by=decided_by,
                resolved_at=resolved_now,
                now=resolved_now,
                error=rejection,
                finished_at=resolved_now,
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
            decision=decision,
            decided_by=decided_by,
        )
        self._record_wait_span(
            run=run,
            request=resolved,
            outcome=_DECISION_WAIT_OUTCOME[decision],
            end_time=resolved.resolved_at or resolved_now,
        )
        logger.info(
            "hitl_resolved",
            run_id=str(resolved.run_id),
            hitl_request_id=str(resolved.id),
            kind=resolved.kind.value,
            decision=decision.value,
        )
        return resolved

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
        # Record the wait span before the audit marker: recovery treats the audit event as proof
        # that this expired HITL wait was already observed, so a crash in between re-emits the span
        # instead of silently dropping it.
        self._record_wait_span(
            run=run, request=request, outcome=HitlWaitOutcome.EXPIRED, end_time=now
        )
        await self._audit.record_hitl_expired(
            run_id=request.run_id,
            task_id=_task_id(run),
            request=request,
        )
        await self._fail_waiting_run(request=request, now=now)
        logger.info(
            "hitl_expired",
            run_id=str(request.run_id),
            hitl_request_id=str(request.id),
            kind=request.kind.value,
        )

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
                self._record_wait_span(
                    run=run,
                    request=request,
                    outcome=HitlWaitOutcome.EXPIRED,
                    end_time=now,
                )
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
        request, created = await self._repository.create_if_absent(draft)
        if created:
            run = await self._runs.get(run_id)
            self._tracing.record_span(
                "hitl.request",
                attributes=_hitl_span_attributes(
                    run_id=run_id,
                    kind=request.kind,
                    request_id=request.id,
                    tool_name=request.tool_name,
                    task_id=_task_id(run),
                ),
                start_time=created_at,
                end_time=created_at,
                trace_key=run_id,
            )
            logger.info(
                "hitl_requested",
                run_id=str(run_id),
                hitl_request_id=str(request.id),
                kind=request.kind.value,
            )
        return request, created

    def _record_wait_span(
        self,
        *,
        run: Run | None,
        request: HitlRequest,
        outcome: HitlWaitOutcome,
        end_time: datetime,
    ) -> None:
        attributes = _hitl_span_attributes(
            run_id=request.run_id,
            kind=request.kind,
            request_id=request.id,
            tool_name=request.tool_name,
            task_id=_task_id(run),
        )
        attributes["hitl.outcome"] = outcome.value
        attributes["hitl.waited_s"] = max(0.0, (end_time - request.created_at).total_seconds())
        self._tracing.record_span(
            "hitl.wait",
            attributes=attributes,
            start_time=request.created_at,
            end_time=end_time,
            trace_key=request.run_id,
        )


def _hitl_span_attributes(
    *,
    run_id: RunId,
    kind: HitlKind,
    request_id: HitlRequestId,
    tool_name: str | None,
    task_id: str | None,
) -> dict[str, TraceValue]:
    attributes: dict[str, TraceValue] = {
        "run.id": str(run_id),
        "hitl.kind": kind.value,
        "hitl.request_id": str(request_id),
    }
    if task_id is not None:
        attributes["task.id"] = task_id
    if tool_name:
        attributes["tool.name"] = tool_name
    return attributes


def _verification_call_id(tool_call_id: str | None, idempotency_key: LedgerKey) -> str:
    if tool_call_id is not None and tool_call_id.strip():
        return tool_call_id
    return f"ledger:{idempotency_key}"


def _resolved_call_context(request: HitlRequest) -> tuple[str, dict[str, JsonValue]]:
    if request.tool_call_id is None:
        raise HitlStateConflictError(
            f"Resolved {request.kind.value} HITL request {request.id} has no tool_call_id"
        )
    response = request.response
    if not isinstance(response, dict):
        raise HitlStateConflictError(
            f"HITL request {request.id} has no {request.kind.value} response object"
        )
    return request.tool_call_id, response


def _input_call_decision(request: HitlRequest) -> DeferredCallDecision:
    tool_call_id, response = _resolved_call_context(request)
    text = response.get("text")
    if not isinstance(text, str):
        raise HitlStateConflictError(f"HITL request {request.id} has no text answer")
    return DeferredCallDecision(
        tool_call_id=tool_call_id,
        result=text,
        decided_by=request.decided_by,
    )


def _verification_call_decision(request: HitlRequest) -> DeferredCallDecision | None:
    tool_call_id, response = _resolved_call_context(request)
    confirmed = response.get("confirmed")
    if not isinstance(confirmed, bool):
        raise HitlStateConflictError(f"HITL request {request.id} has no boolean confirmed decision")
    if not confirmed:
        return None
    return DeferredCallDecision(
        tool_call_id=tool_call_id,
        result=_verification_resume_result(request),
        decided_by=request.decided_by,
    )


def _verification_resume_result(request: HitlRequest) -> JsonValue:
    read_back = request.payload.get("read_back")
    if not isinstance(read_back, dict):
        raise HitlStateConflictError(
            f"Post-action verification HITL request {request.id} has no read_back receipt"
        )
    result = read_back.get("result")
    if result is not None:
        return result
    return {
        "tool": request.tool_name,
        "read_back": read_back,
    }


def _verification_rejection_message(comment: str | None) -> str:
    cleaned = clean_approval_comment(comment)
    if cleaned is None:
        return "Post-action verification rejected by human"
    return f"Post-action verification rejected by human: {cleaned}"


def _task_id(run: Run | None) -> str | None:
    return str(run.idempotency_key) if run is not None else None
