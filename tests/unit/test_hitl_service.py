"""HitlService verification, approval resolution and TTL expiry over in-memory fakes."""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from tests.support.fakes import (
    FakeClock,
    InMemoryAuditRepository,
    InMemoryHitlRepository,
    InMemoryRunRepository,
    SequentialIdGenerator,
    make_hitl_service,
    make_keyed_draft,
)

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import (
    HitlConflictError,
    HitlExpiredError,
    HitlInvalidResolutionError,
    HitlNotFoundError,
    HitlUnsupportedKindError,
)
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ports import DeferredCallDecision, DeferredDecision
from agent_runtime.domain.agent_config import AgentId
from agent_runtime.domain.audit import AuditEventType
from agent_runtime.domain.hitl import HitlKind, HitlRequestId, HitlStatus
from agent_runtime.domain.ledger import LedgerKey, VerificationOutcome, VerificationResult
from agent_runtime.domain.runs import Run, RunId, RunStatus, RunUsage

RUN_ID = RunId("00000000-0000-4000-8000-0000000000c1")
ARGS: dict[str, object] = {"entity": "Dune", "note": "secret-note\x00content"}
KEY = LedgerKey("a" * 64)


async def _waiting_run(
    clock: FakeClock,
    hitl_repository: InMemoryHitlRepository,
) -> tuple[InMemoryRunRepository, RunId]:
    runs = InMemoryRunRepository(clock, hitl_repository=hitl_repository)
    draft = make_keyed_draft(
        "00000000-0000-4000-8000-0000000000d1",
        "hitl-service-key",
        "Save Dune",
        clock,
    )
    run, _ = await runs.create_if_absent(draft)
    await runs.claim_next_queued(agent_id=run.agent_id)
    await runs.pause_for_hitl(
        run.id,
        conversation={"messages": []},
        message_history=[],
        usage=RunUsage(),
        updated_at=clock.now(),
    )
    return runs, run.id


def _service(
    clock: FakeClock,
    hitl_repository: InMemoryHitlRepository,
    runs: InMemoryRunRepository,
    audit_repository: InMemoryAuditRepository,
) -> HitlService:
    return HitlService(
        hitl_repository,
        clock,
        SequentialIdGenerator(),
        audit=AuditService(audit_repository, clock),
        runs=runs,
    )


async def test_request_verification_creates_pending_24h_request_with_deterministic_fallback() -> (
    None
):
    clock = FakeClock(tick_s=0)
    repository = InMemoryHitlRepository()
    service = make_hitl_service(clock, hitl_repository=repository)

    request, created = await service.request_verification(
        run_id=RUN_ID,
        tool_name="write_tool",
        args=ARGS,
        reason="ambiguous outcome",
        error_code="verification_unknown",
        idempotency_key=KEY,
    )

    assert created is True
    assert request.kind is HitlKind.VERIFICATION
    assert request.status is HitlStatus.PENDING
    assert request.tool_name == "write_tool"
    assert request.tool_call_id == f"ledger:{KEY}"
    assert request.expires_at is not None
    assert request.expires_at - request.created_at == timedelta(hours=24)
    assert request.payload == {
        "tool": "write_tool",
        "args": {"entity": "Dune", "note": "secret-notecontent"},
        "reason": "ambiguous outcome",
        "error_code": "verification_unknown",
        "idempotency_key": str(KEY),
    }

    repeat, created_again = await service.request_verification(
        run_id=RUN_ID,
        tool_name="write_tool",
        args=ARGS,
        reason="ambiguous outcome",
        error_code="verification_unknown",
        idempotency_key=KEY,
    )
    assert created_again is False
    assert repeat.id == request.id
    assert len(repository.requests) == 1

    explicit, explicit_created = await service.request_verification(
        run_id=RUN_ID,
        tool_name="write_tool",
        tool_call_id="call_write_1",
        args={"note": "other"},
        reason="ambiguous outcome",
        error_code="tool_outcome_uncertain",
        idempotency_key=LedgerKey("b" * 64),
    )
    assert explicit_created is True
    assert explicit.tool_call_id == "call_write_1"
    assert explicit.id != request.id


@pytest.mark.parametrize(
    ("approved", "expected_decision"),
    [(True, "approved"), (False, "rejected")],
)
async def test_resolve_approval_decides_once_and_audits_without_args(
    approved: bool, expected_decision: str
) -> None:
    clock = FakeClock(tick_s=0)
    hitl_repository = InMemoryHitlRepository()
    runs, run_id = await _waiting_run(clock, hitl_repository)
    audit_repository = InMemoryAuditRepository()
    service = _service(clock, hitl_repository, runs, audit_repository)
    request, _created = await service.request_approval(
        run_id=run_id,
        tool_call_id="call_write_1",
        tool_name="create_entities",
        args=ARGS,
    )

    resolved = await service.resolve_approval(
        request.id,
        approved=approved,
        comment="  keep\x00 it  ",
        decided_by="user",
    )

    assert resolved.status is HitlStatus.RESOLVED
    assert resolved.response == {"approved": approved, "comment": "keep it"}
    assert resolved.decided_by == "user"
    assert resolved.resolved_at == request.created_at

    events = audit_repository.events
    assert [event.event_type for event in events] == [AuditEventType.HITL_RESOLVED]
    event = events[0]
    assert event.actor == "user"
    assert event.run_id == run_id
    assert event.task_id == "hitl-service-key"
    assert event.tool_name == "create_entities"
    assert event.hitl_request_id == request.id
    assert event.payload["kind"] == "approval"
    assert event.payload["status"] == "resolved"
    assert event.payload["decision"] == expected_decision
    assert event.payload["tool_call_id"] == "call_write_1"
    assert "Dune" not in str(event.payload)

    with pytest.raises(HitlConflictError):
        await service.resolve_approval(request.id, approved=not approved, comment=None)
    assert len(audit_repository.events) == 1
    stored = hitl_repository.requests[request.id]
    assert stored.response == {"approved": approved, "comment": "keep it"}


async def test_resolve_approval_marks_expired_after_ttl_fails_run_and_rejects_repeat() -> None:
    clock = FakeClock(tick_s=0)
    hitl_repository = InMemoryHitlRepository()
    runs, run_id = await _waiting_run(clock, hitl_repository)
    audit_repository = InMemoryAuditRepository()
    service = _service(clock, hitl_repository, runs, audit_repository)
    request, _created = await service.request_approval(
        run_id=run_id,
        tool_call_id="call_write_1",
        tool_name="create_entities",
        args=ARGS,
    )
    assert request.expires_at is not None
    assert request.expires_at - request.created_at == timedelta(hours=24)

    clock.advance(timedelta(hours=24))

    with pytest.raises(HitlExpiredError):
        await service.resolve_approval(request.id, approved=True, comment=None)

    stored = hitl_repository.requests[request.id]
    assert stored.status is HitlStatus.EXPIRED
    assert stored.resolved_at is not None
    assert stored.response is None
    failed = runs.runs_by_id[run_id]
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None
    assert failed.error.code == "hitl_expired"
    assert failed.finished_at is not None
    assert [event.event_type for event in audit_repository.events] == [AuditEventType.HITL_EXPIRED]
    assert audit_repository.events[0].payload["status"] == "expired"

    with pytest.raises(HitlExpiredError):
        await service.resolve_approval(request.id, approved=False, comment=None)
    assert len(audit_repository.events) == 1


async def test_expire_overdue_expires_only_due_requests_and_fails_waiting_run() -> None:
    clock = FakeClock(tick_s=0)
    hitl_repository = InMemoryHitlRepository()
    runs, run_id = await _waiting_run(clock, hitl_repository)
    audit_repository = InMemoryAuditRepository()
    service = _service(clock, hitl_repository, runs, audit_repository)
    due, _ = await service.request_approval(
        run_id=run_id, tool_call_id="call_due", tool_name="create_entities", args=ARGS
    )
    clock.advance(timedelta(hours=23))
    fresh, _ = await service.request_approval(
        run_id=run_id, tool_call_id="call_fresh", tool_name="create_entities", args={"x": 1}
    )
    clock.advance(timedelta(hours=2))

    expired = await service.expire_overdue()

    assert [request.id for request in expired] == [due.id]
    assert hitl_repository.requests[due.id].status is HitlStatus.EXPIRED
    assert hitl_repository.requests[fresh.id].status is HitlStatus.PENDING
    failed = runs.runs_by_id[run_id]
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None
    assert failed.error.code == "hitl_expired"
    assert [event.event_type for event in audit_repository.events] == [AuditEventType.HITL_EXPIRED]
    assert audit_repository.events[0].hitl_request_id == due.id

    assert await service.expire_overdue() == []


async def test_expire_overdue_heals_expired_hitl_left_with_waiting_run() -> None:
    clock = FakeClock(tick_s=0)
    hitl_repository = InMemoryHitlRepository()
    runs, run_id = await _waiting_run(clock, hitl_repository)
    audit_repository = InMemoryAuditRepository()
    service = _service(clock, hitl_repository, runs, audit_repository)
    request, _ = await service.request_approval(
        run_id=run_id, tool_call_id="call_crashed", tool_name="create_entities", args=ARGS
    )
    # Simulate a crash after the HITL row commit but before audit/Run failure.
    hitl_repository.requests[request.id] = replace(
        hitl_repository.requests[request.id],
        status=HitlStatus.EXPIRED,
        resolved_at=clock.now(),
    )

    assert await service.expire_overdue() == []

    failed = runs.runs_by_id[run_id]
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None
    assert failed.error.code == "hitl_expired"
    assert [event.event_type for event in audit_repository.events] == [AuditEventType.HITL_EXPIRED]
    assert audit_repository.events[0].hitl_request_id == request.id

    assert await service.expire_overdue() == []
    assert len(audit_repository.events) == 1


async def test_expire_overdue_fails_waiting_run_without_duplicate_expired_audit() -> None:
    clock = FakeClock(tick_s=0)
    hitl_repository = InMemoryHitlRepository()
    runs, run_id = await _waiting_run(clock, hitl_repository)
    audit_repository = InMemoryAuditRepository()
    service = _service(clock, hitl_repository, runs, audit_repository)
    request, _ = await service.request_approval(
        run_id=run_id, tool_call_id="call_audited", tool_name="create_entities", args=ARGS
    )
    clock.advance(timedelta(hours=25))
    expired = await hitl_repository.expire_due(now=clock.now())
    assert [entry.id for entry in expired] == [request.id]
    audit = AuditService(audit_repository, clock)
    await audit.record_hitl_expired(run_id=run_id, task_id="hitl-service-key", request=expired[0])

    assert await service.expire_overdue() == []

    failed = runs.runs_by_id[run_id]
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None
    assert failed.error.code == "hitl_expired"
    assert [event.event_type for event in audit_repository.events] == [AuditEventType.HITL_EXPIRED]


async def test_resolve_unknown_id_and_unsupported_kind() -> None:
    clock = FakeClock(tick_s=0)
    hitl_repository = InMemoryHitlRepository()
    runs, run_id = await _waiting_run(clock, hitl_repository)
    audit_repository = InMemoryAuditRepository()
    service = _service(clock, hitl_repository, runs, audit_repository)

    with pytest.raises(HitlNotFoundError):
        await service.resolve_approval(
            HitlRequestId("00000000-0000-4000-8000-000000000099"),
            approved=True,
            comment=None,
        )

    verification, _ = await service.request_verification(
        run_id=run_id,
        tool_name="write_tool",
        args=ARGS,
        reason="ambiguous outcome",
        error_code="verification_unknown",
        idempotency_key=KEY,
    )
    with pytest.raises(HitlUnsupportedKindError):
        await service.resolve_approval(verification.id, approved=True, comment=None)
    assert hitl_repository.requests[verification.id].status is HitlStatus.PENDING
    assert audit_repository.events == []


async def test_resolved_approval_decisions_parses_only_resolved_approvals() -> None:
    clock = FakeClock(tick_s=0)
    hitl_repository = InMemoryHitlRepository()
    runs, run_id = await _waiting_run(clock, hitl_repository)
    audit_repository = InMemoryAuditRepository()
    service = _service(clock, hitl_repository, runs, audit_repository)
    approved, _ = await service.request_approval(
        run_id=run_id, tool_call_id="call_1", tool_name="create_entities", args=ARGS
    )
    rejected, _ = await service.request_approval(
        run_id=run_id, tool_call_id="call_2", tool_name="add_observations", args={"x": 1}
    )
    pending, _ = await service.request_approval(
        run_id=run_id, tool_call_id="call_3", tool_name="create_entities", args={"x": 2}
    )
    await service.resolve_approval(approved.id, approved=True, comment=None, decided_by="alice")
    await service.resolve_approval(rejected.id, approved=False, comment="no", decided_by="bob")

    decisions = await service.resolved_approval_decisions(run_id)

    assert decisions == (
        DeferredDecision(tool_call_id="call_1", approved=True, comment=None, decided_by="alice"),
        DeferredDecision(tool_call_id="call_2", approved=False, comment="no", decided_by="bob"),
    )
    assert pending.id in hitl_repository.requests
    assert hitl_repository.requests[pending.id].status is HitlStatus.PENDING


async def test_request_input_creates_pending_question_with_24h_ttl_and_is_idempotent() -> None:
    clock = FakeClock(tick_s=0)
    repository = InMemoryHitlRepository()
    service = make_hitl_service(clock, hitl_repository=repository)

    request, created = await service.request_input(
        run_id=RUN_ID,
        tool_call_id="call_ask_1",
        question="Which token?\x00 please",
    )

    assert created is True
    assert request.kind is HitlKind.INPUT
    assert request.status is HitlStatus.PENDING
    assert request.tool_name == "ask_human"
    assert request.tool_call_id == "call_ask_1"
    assert request.payload == {"question": "Which token? please"}
    assert request.expires_at is not None
    assert request.expires_at - request.created_at == timedelta(hours=24)

    repeat, created_again = await service.request_input(
        run_id=RUN_ID,
        tool_call_id="call_ask_1",
        question="Another question",
    )
    assert created_again is False
    assert repeat.id == request.id
    assert len(repository.requests) == 1


async def test_resolve_input_decides_once_stores_text_and_audits_without_answer() -> None:
    clock = FakeClock(tick_s=0)
    hitl_repository = InMemoryHitlRepository()
    runs, run_id = await _waiting_run(clock, hitl_repository)
    audit_repository = InMemoryAuditRepository()
    service = _service(clock, hitl_repository, runs, audit_repository)
    request, _ = await service.request_input(
        run_id=run_id, tool_call_id="call_ask_1", question="Which token?"
    )

    resolved = await service.resolve_input(
        request.id, text="  secret-answer\x00 ", decided_by="user"
    )

    assert resolved.status is HitlStatus.RESOLVED
    assert resolved.response == {"text": "secret-answer"}
    assert resolved.decided_by == "user"
    events = audit_repository.events
    assert [event.event_type for event in events] == [AuditEventType.HITL_RESOLVED]
    event = events[0]
    assert event.actor == "user"
    assert event.payload["kind"] == "input"
    assert event.payload["decision"] == "answered"
    assert event.payload["tool_call_id"] == "call_ask_1"
    assert "secret-answer" not in str(event.payload)
    assert "Which token" not in str(event.payload)

    with pytest.raises(HitlConflictError):
        await service.resolve_input(request.id, text="again")
    assert len(audit_repository.events) == 1


async def test_resolve_input_rejects_wrong_kind_and_ttl_expiry_fails_run() -> None:
    clock = FakeClock(tick_s=0)
    hitl_repository = InMemoryHitlRepository()
    runs, run_id = await _waiting_run(clock, hitl_repository)
    audit_repository = InMemoryAuditRepository()
    service = _service(clock, hitl_repository, runs, audit_repository)
    approval, _ = await service.request_approval(
        run_id=run_id, tool_call_id="call_write", tool_name="create_entities", args=ARGS
    )
    with pytest.raises(HitlUnsupportedKindError):
        await service.resolve_input(approval.id, text="not an answer")
    assert hitl_repository.requests[approval.id].status is HitlStatus.PENDING

    question, _ = await service.request_input(
        run_id=run_id, tool_call_id="call_ask_ttl", question="Which token?"
    )
    clock.advance(timedelta(hours=24))
    with pytest.raises(HitlExpiredError):
        await service.resolve_input(question.id, text="late")
    assert hitl_repository.requests[question.id].status is HitlStatus.EXPIRED
    failed = runs.runs_by_id[run_id]
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None
    assert failed.error.code == "hitl_expired"


async def test_request_post_action_verification_stores_receipt_and_is_idempotent() -> None:
    clock = FakeClock(tick_s=0)
    repository = InMemoryHitlRepository()
    service = make_hitl_service(clock, hitl_repository=repository)
    read_back = VerificationResult(
        outcome=VerificationOutcome.APPLIED,
        result={"entities": [{"name": "Dune"}]},
    )

    request, created = await service.request_post_action_verification(
        run_id=RUN_ID,
        tool_call_id="call_write_1",
        tool_name="create_entities",
        args=ARGS,
        idempotency_key=KEY,
        read_back=read_back,
    )

    assert created is True
    assert request.kind is HitlKind.VERIFICATION
    assert request.status is HitlStatus.PENDING
    assert request.tool_name == "create_entities"
    assert request.tool_call_id == "call_write_1"
    assert request.payload == {
        "tool": "create_entities",
        "args": {"entity": "Dune", "note": "secret-notecontent"},
        "read_back": {"outcome": "applied", "result": {"entities": [{"name": "Dune"}]}},
        "reason": "post_action_verification",
        "idempotency_key": str(KEY),
    }
    assert request.expires_at is not None
    assert request.expires_at - request.created_at == timedelta(hours=24)

    repeat, created_again = await service.request_post_action_verification(
        run_id=RUN_ID,
        tool_call_id="call_write_1",
        tool_name="create_entities",
        args={"other": "args"},
        idempotency_key=KEY,
        read_back=VerificationResult(outcome=VerificationOutcome.UNKNOWN),
    )
    assert created_again is False
    assert repeat.id == request.id
    assert len(repository.requests) == 1


class _LegacyClaimRunRepository(InMemoryRunRepository):
    """Run repository whose claim query still treats any resolved HITL decision as resumable."""

    async def claim_next_resumable(self, *, agent_id: AgentId, now: datetime) -> Run | None:
        candidates = sorted(
            (
                run
                for run in self.runs_by_id.values()
                if run.status is RunStatus.WAITING_HITL and run.agent_id == agent_id
            ),
            key=lambda run: (run.updated_at, run.id),
        )
        for current in candidates:
            requests = [
                request
                for request in self.hitl_repository.requests.values()
                if request.run_id == current.id
            ]
            if any(
                request.status in (HitlStatus.PENDING, HitlStatus.EXPIRED) for request in requests
            ):
                continue
            if not any(request.status is HitlStatus.RESOLVED for request in requests):
                continue
            claimed = replace(current, status=RunStatus.RUNNING, updated_at=now)
            self.runs_by_id[claimed.id] = claimed
            return claimed
        return None


class _InterleavingRunRepository(_LegacyClaimRunRepository):
    def __init__(self, clock: FakeClock, *, hitl_repository: InMemoryHitlRepository) -> None:
        super().__init__(clock, hitl_repository=hitl_repository)
        self.after_get: Callable[[], Awaitable[None]] | None = None

    async def get(self, run_id: RunId) -> Run | None:
        current = await super().get(run_id)
        callback = self.after_get
        if callback is not None:
            self.after_get = None
            await callback()
        return current


async def test_rejected_verification_atomically_fails_run_before_worker_can_claim() -> None:
    clock = FakeClock(tick_s=0)
    hitl_repository = InMemoryHitlRepository()
    runs = _InterleavingRunRepository(clock, hitl_repository=hitl_repository)
    draft = make_keyed_draft(
        "00000000-0000-4000-8000-0000000000d2",
        "reject-race-key",
        "Save Dune",
        clock,
    )
    run, _ = await runs.create_if_absent(draft)
    await runs.claim_next_queued(agent_id=run.agent_id)
    await runs.pause_for_hitl(
        run.id,
        conversation={"messages": []},
        message_history=[],
        usage=RunUsage(),
        updated_at=clock.now(),
    )
    audit_repository = InMemoryAuditRepository()
    service = _service(clock, hitl_repository, runs, audit_repository)
    request, _ = await service.request_post_action_verification(
        run_id=run.id,
        tool_call_id="call_write_race",
        tool_name="create_entities",
        args=ARGS,
        idempotency_key=KEY,
        read_back=VerificationResult(outcome=VerificationOutcome.APPLIED, result={"ok": True}),
    )
    claimed: list[Run] = []

    async def interleave_claim() -> None:
        claimed_run = await runs.claim_next_resumable(agent_id=run.agent_id, now=clock.now())
        if claimed_run is not None:
            claimed.append(claimed_run)

    runs.after_get = interleave_claim
    resolved = await service.resolve_verification(
        request.id, confirmed=False, comment="wrong entity", decided_by="user"
    )

    assert resolved.status is HitlStatus.RESOLVED
    assert claimed == []
    failed = runs.runs_by_id[run.id]
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None
    assert failed.error.code == "verification_rejected"
    assert "wrong entity" in failed.error.message


@pytest.mark.parametrize("confirmed", [True, False])
async def test_resolve_verification_keeps_legacy_uncertain_escalation_paused_and_unsupported(
    confirmed: bool,
) -> None:
    clock = FakeClock(tick_s=0)
    hitl_repository = InMemoryHitlRepository()
    runs, run_id = await _waiting_run(clock, hitl_repository)
    audit_repository = InMemoryAuditRepository()
    service = _service(clock, hitl_repository, runs, audit_repository)
    request, _ = await service.request_verification(
        run_id=run_id,
        tool_name="write_tool",
        args=ARGS,
        reason="ambiguous outcome",
        error_code="verification_unknown",
        idempotency_key=KEY,
    )

    with pytest.raises(HitlInvalidResolutionError):
        await service.resolve_verification(request.id, confirmed=confirmed, comment=None)

    assert hitl_repository.requests[request.id].status is HitlStatus.PENDING
    assert runs.runs_by_id[run_id].status is RunStatus.WAITING_HITL
    assert audit_repository.events == []


async def test_resolve_verification_confirmed_false_fails_waiting_run_with_reason() -> None:
    clock = FakeClock(tick_s=0)
    hitl_repository = InMemoryHitlRepository()
    runs, run_id = await _waiting_run(clock, hitl_repository)
    audit_repository = InMemoryAuditRepository()
    service = _service(clock, hitl_repository, runs, audit_repository)
    request, _ = await service.request_post_action_verification(
        run_id=run_id,
        tool_call_id="call_write_1",
        tool_name="create_entities",
        args=ARGS,
        idempotency_key=KEY,
        read_back=VerificationResult(outcome=VerificationOutcome.APPLIED, result={"ok": True}),
    )

    resolved = await service.resolve_verification(
        request.id, confirmed=False, comment="  wrong entity\x00 ", decided_by="user"
    )

    assert resolved.status is HitlStatus.RESOLVED
    assert resolved.response == {"confirmed": False, "comment": "wrong entity"}
    failed = runs.runs_by_id[run_id]
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None
    assert failed.error.code == "verification_rejected"
    assert "wrong entity" in failed.error.message
    assert failed.finished_at is not None
    events = audit_repository.events
    assert [event.event_type for event in events] == [AuditEventType.HITL_RESOLVED]
    assert events[0].payload["kind"] == "verification"
    assert events[0].payload["decision"] == "rejected"
    assert "wrong entity" not in str(events[0].payload)

    with pytest.raises(HitlConflictError):
        await service.resolve_verification(request.id, confirmed=True, comment=None)
    assert len(audit_repository.events) == 1


async def test_resolve_verification_confirmed_true_keeps_waiting_run_for_resume() -> None:
    clock = FakeClock(tick_s=0)
    hitl_repository = InMemoryHitlRepository()
    runs, run_id = await _waiting_run(clock, hitl_repository)
    audit_repository = InMemoryAuditRepository()
    service = _service(clock, hitl_repository, runs, audit_repository)
    request, _ = await service.request_post_action_verification(
        run_id=run_id,
        tool_call_id="call_write_1",
        tool_name="create_entities",
        args=ARGS,
        idempotency_key=KEY,
        read_back=VerificationResult(outcome=VerificationOutcome.APPLIED, result={"ok": True}),
    )

    resolved = await service.resolve_verification(
        request.id, confirmed=True, comment="looks good", decided_by="user"
    )

    assert resolved.status is HitlStatus.RESOLVED
    assert resolved.response == {"confirmed": True, "comment": "looks good"}
    assert runs.runs_by_id[run_id].status is RunStatus.WAITING_HITL
    events = audit_repository.events
    assert [event.event_type for event in events] == [AuditEventType.HITL_RESOLVED]
    assert events[0].payload["decision"] == "confirmed"
    assert "looks good" not in str(events[0].payload)


async def test_resolve_verification_wrong_kind_and_ttl_expiry_fail_run() -> None:
    clock = FakeClock(tick_s=0)
    hitl_repository = InMemoryHitlRepository()
    runs, run_id = await _waiting_run(clock, hitl_repository)
    audit_repository = InMemoryAuditRepository()
    service = _service(clock, hitl_repository, runs, audit_repository)
    approval, _ = await service.request_approval(
        run_id=run_id, tool_call_id="call_write", tool_name="create_entities", args=ARGS
    )
    with pytest.raises(HitlUnsupportedKindError):
        await service.resolve_verification(approval.id, confirmed=True, comment=None)
    assert hitl_repository.requests[approval.id].status is HitlStatus.PENDING

    verification, _ = await service.request_post_action_verification(
        run_id=run_id,
        tool_call_id="call_write_ttl",
        tool_name="create_entities",
        args=ARGS,
        idempotency_key=KEY,
        read_back=VerificationResult(outcome=VerificationOutcome.APPLIED),
    )
    clock.advance(timedelta(hours=24))
    with pytest.raises(HitlExpiredError):
        await service.resolve_verification(verification.id, confirmed=True, comment=None)
    assert hitl_repository.requests[verification.id].status is HitlStatus.EXPIRED
    failed = runs.runs_by_id[run_id]
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None
    assert failed.error.code == "hitl_expired"


async def test_resolved_call_decisions_parses_input_answers_and_confirmed_verifications() -> None:
    clock = FakeClock(tick_s=0)
    hitl_repository = InMemoryHitlRepository()
    runs, run_id = await _waiting_run(clock, hitl_repository)
    audit_repository = InMemoryAuditRepository()
    service = _service(clock, hitl_repository, runs, audit_repository)
    question, _ = await service.request_input(
        run_id=run_id, tool_call_id="call_ask", question="Which token?"
    )
    verification, _ = await service.request_post_action_verification(
        run_id=run_id,
        tool_call_id="call_write",
        tool_name="create_entities",
        args=ARGS,
        idempotency_key=KEY,
        read_back=VerificationResult(
            outcome=VerificationOutcome.APPLIED, result={"entities": [{"name": "Dune"}]}
        ),
    )
    pending, _ = await service.request_input(
        run_id=run_id, tool_call_id="call_pending", question="Still waiting?"
    )
    await service.resolve_input(question.id, text="Dune", decided_by="alice")
    await service.resolve_verification(
        verification.id, confirmed=True, comment="ok", decided_by="bob"
    )

    decisions = await service.resolved_call_decisions(run_id)

    assert decisions == (
        DeferredCallDecision(tool_call_id="call_ask", result="Dune", decided_by="alice"),
        DeferredCallDecision(
            tool_call_id="call_write",
            result={"entities": [{"name": "Dune"}]},
            decided_by="bob",
        ),
    )
    assert hitl_repository.requests[pending.id].status is HitlStatus.PENDING
