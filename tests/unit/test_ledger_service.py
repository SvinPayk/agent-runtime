"""LedgerService lease/claim/replay/audit behavior over in-memory fakes."""

import json
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from tests.support.fakes import (
    FakeClock,
    InMemoryAuditRepository,
    InMemoryLedgerRepository,
    SequentialIdGenerator,
)

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import LedgerLeaseConflictError
from agent_runtime.application.ledger_service import LedgerClaimKind, LedgerService
from agent_runtime.domain.audit import AuditEventType
from agent_runtime.domain.ledger import (
    LeaseOwnerId,
    LedgerStatus,
    compute_args_hash,
    compute_idempotency_key,
)
from agent_runtime.domain.runs import JsonValue, RunId

RUN_A = RunId("00000000-0000-4000-8000-00000000000a")
RUN_B = RunId("00000000-0000-4000-8000-00000000000b")
TASK_ID = "task-ledger-1"
TOOL_NAME = "write_tool"
ARGS: dict[str, object] = {"entity": "Dune", "note": "secret-note-content"}
LEASE_TTL = timedelta(seconds=30)
OTHER_OWNER = LeaseOwnerId("other-owner")


class LedgerHarness:
    def __init__(self) -> None:
        self.clock = FakeClock(tick_s=0)
        self.ids = SequentialIdGenerator()
        self.audit_repository = InMemoryAuditRepository()
        self.ledger_repository = InMemoryLedgerRepository()
        self.audit = AuditService(self.audit_repository, self.clock)
        self.service = LedgerService(
            repository=self.ledger_repository,
            audit=self.audit,
            clock=self.clock,
            ids=self.ids,
            lease_ttl=LEASE_TTL,
        )
        self.key = compute_idempotency_key(task_id=TASK_ID, tool_name=TOOL_NAME, args=ARGS)

    @property
    def now(self) -> datetime:
        return self.clock.now()


async def test_first_claim_creates_claimed_row_with_owner_lease_and_audit() -> None:
    h = LedgerHarness()

    claim = await h.service.claim(run_id=RUN_A, task_id=TASK_ID, tool_name=TOOL_NAME, args=ARGS)

    assert claim.kind is LedgerClaimKind.CLAIMED
    assert claim.owner_id is not None
    assert claim.owner_id
    assert claim.entry.idempotency_key == h.key
    assert claim.entry.run_id == RUN_A
    assert claim.entry.task_id == TASK_ID
    assert claim.entry.tool_name == TOOL_NAME
    assert claim.entry.args_hash == compute_args_hash(ARGS)
    assert claim.entry.status is LedgerStatus.CLAIMED
    assert claim.entry.owner_id == claim.owner_id
    assert claim.entry.attempt == 1
    assert claim.entry.lease_expires_at == h.now + LEASE_TTL
    assert claim.entry.result is None
    assert claim.entry.error is None
    assert claim.entry.completed_at is None

    events = await h.audit.list_for_run(RUN_A)
    assert [event.event_type for event in events] == [AuditEventType.LEDGER_CLAIMED]
    event = events[0]
    assert event.actor == "runtime"
    assert event.run_id == RUN_A
    assert event.task_id == TASK_ID
    assert event.tool_name == TOOL_NAME
    assert event.payload == {
        "idempotency_key": h.key,
        "attempt": 1,
        "status": "claimed",
    }
    assert "secret-note-content" not in json.dumps(event.payload)


async def test_active_lease_blocks_parallel_claim_and_is_independent_of_run_id() -> None:
    h = LedgerHarness()
    first = await h.service.claim(run_id=RUN_A, task_id=TASK_ID, tool_name=TOOL_NAME, args=ARGS)

    second = await h.service.claim(run_id=RUN_B, task_id=TASK_ID, tool_name=TOOL_NAME, args=ARGS)

    assert second.kind is LedgerClaimKind.IN_PROGRESS
    assert second.owner_id is None
    assert second.entry.idempotency_key == first.entry.idempotency_key == h.key
    assert second.entry.run_id == RUN_A
    assert second.entry.owner_id == first.owner_id
    assert second.entry.attempt == 1
    assert len(h.ledger_repository.entries) == 1
    assert [event.event_type for event in await h.audit.list_for_run(RUN_A)] == [
        AuditEventType.LEDGER_CLAIMED
    ]
    assert (
        len([event for event in h.audit_repository.events if event.event_type == "ledger.claimed"])
        == 1
    )


async def test_complete_is_owner_only_and_stores_sanitized_result_without_audit_leak() -> None:
    h = LedgerHarness()
    claim = await h.service.claim(run_id=RUN_A, task_id=TASK_ID, tool_name=TOOL_NAME, args=ARGS)
    assert claim.owner_id is not None
    claim_time = h.now
    h.clock.advance(timedelta(seconds=2))

    with pytest.raises(LedgerLeaseConflictError):
        await h.service.complete(
            idempotency_key=h.key,
            owner_id=OTHER_OWNER,
            result={"entities": ["Dune"]},
        )
    still_claimed = await h.ledger_repository.get(h.key)
    assert still_claimed is not None
    assert still_claimed.status is LedgerStatus.CLAIMED
    assert len(h.audit_repository.events) == 1

    completed = await h.service.complete(
        idempotency_key=h.key,
        owner_id=claim.owner_id,
        result={
            "entities": ["Dune"],
            "count": 1,
            "nested": {"text": "a\x00b"},
            "secret": "result-secret-content",
        },
    )

    assert completed.status is LedgerStatus.COMPLETED
    assert completed.result == {
        "entities": ["Dune"],
        "count": 1,
        "nested": {"text": "ab"},
        "secret": "result-secret-content",
    }
    assert completed.error is None
    assert completed.completed_at == claim_time + timedelta(seconds=2)
    assert completed.lease_expires_at is None
    events = await h.audit.list_for_run(RUN_A)
    assert [event.event_type for event in events] == [
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.LEDGER_COMPLETED,
    ]
    completed_event = events[1]
    assert completed_event.actor == "runtime"
    assert completed_event.tool_name == TOOL_NAME
    assert completed_event.payload == {
        "idempotency_key": h.key,
        "attempt": 1,
        "status": "completed",
    }
    assert "result-secret-content" not in json.dumps(completed_event.payload)

    with pytest.raises(LedgerLeaseConflictError):
        await h.service.complete(
            idempotency_key=h.key, owner_id=claim.owner_id, result={"late": True}
        )


async def test_fail_is_owner_only_stores_confirmed_error_and_is_terminal() -> None:
    h = LedgerHarness()
    claim = await h.service.claim(run_id=RUN_A, task_id=TASK_ID, tool_name=TOOL_NAME, args=ARGS)
    assert claim.owner_id is not None
    error: dict[str, JsonValue] = {
        "code": "tool_execution_failed",
        "error_type": "RuntimeError",
        "secret": "error-secret-content",
    }

    with pytest.raises(LedgerLeaseConflictError):
        await h.service.fail(idempotency_key=h.key, owner_id=OTHER_OWNER, error={"code": "nope"})
    unchanged = await h.ledger_repository.get(h.key)
    assert unchanged is not None
    assert unchanged.status is LedgerStatus.CLAIMED
    assert unchanged.error is None

    failed = await h.service.fail(idempotency_key=h.key, owner_id=claim.owner_id, error=error)

    assert failed.status is LedgerStatus.FAILED
    assert failed.error == error
    assert failed.result is None
    assert failed.completed_at is not None
    assert failed.lease_expires_at is None
    events = await h.audit.list_for_run(RUN_A)
    assert [event.event_type for event in events] == [
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.LEDGER_FAILED,
    ]
    failed_event = events[1]
    assert failed_event.payload == {
        "idempotency_key": h.key,
        "attempt": 1,
        "status": "failed",
        "error_code": "tool_execution_failed",
    }
    assert "error-secret-content" not in json.dumps(failed_event.payload)

    replay = await h.service.claim(run_id=RUN_B, task_id=TASK_ID, tool_name=TOOL_NAME, args=ARGS)
    assert replay.kind is LedgerClaimKind.FAILED
    assert replay.entry.error == error
    assert replay.owner_id is None
    assert len(h.audit_repository.events) == 2


async def test_heartbeat_extends_lease_only_for_the_current_owner() -> None:
    h = LedgerHarness()
    claim = await h.service.claim(run_id=RUN_A, task_id=TASK_ID, tool_name=TOOL_NAME, args=ARGS)
    assert claim.owner_id is not None
    initial_expiry = claim.entry.lease_expires_at
    assert initial_expiry is not None
    h.clock.advance(timedelta(seconds=10))

    with pytest.raises(LedgerLeaseConflictError):
        await h.service.heartbeat(idempotency_key=h.key, owner_id=OTHER_OWNER)
    unchanged = await h.ledger_repository.get(h.key)
    assert unchanged is not None
    assert unchanged.lease_expires_at == initial_expiry

    renewed = await h.service.heartbeat(idempotency_key=h.key, owner_id=claim.owner_id)

    renewed_expiry = renewed.lease_expires_at
    assert renewed_expiry is not None
    assert renewed_expiry == h.now + LEASE_TTL
    assert renewed_expiry > initial_expiry
    assert renewed.attempt == 1
    assert renewed.owner_id == claim.owner_id

    h.clock.advance(timedelta(seconds=25))
    blocked = await h.service.claim(run_id=RUN_B, task_id=TASK_ID, tool_name=TOOL_NAME, args=ARGS)
    assert blocked.kind is LedgerClaimKind.IN_PROGRESS


async def test_expired_lease_is_taken_over_with_new_owner_and_next_attempt() -> None:
    h = LedgerHarness()
    first = await h.service.claim(run_id=RUN_A, task_id=TASK_ID, tool_name=TOOL_NAME, args=ARGS)
    assert first.owner_id is not None
    h.clock.advance(LEASE_TTL + timedelta(seconds=1))
    takeover_time = h.now

    second = await h.service.claim(run_id=RUN_B, task_id=TASK_ID, tool_name=TOOL_NAME, args=ARGS)

    assert first.recovering is False
    assert second.kind is LedgerClaimKind.CLAIMED
    assert second.recovering is True
    assert second.owner_id is not None
    assert second.owner_id != first.owner_id
    assert second.entry.idempotency_key == h.key
    assert second.entry.run_id == RUN_B
    assert second.entry.owner_id == second.owner_id
    assert second.entry.attempt == 2
    assert second.entry.status is LedgerStatus.CLAIMED
    assert second.entry.lease_expires_at == takeover_time + LEASE_TTL
    assert second.entry.result is None
    assert second.entry.error is None
    assert len(h.ledger_repository.entries) == 1

    with pytest.raises(LedgerLeaseConflictError):
        await h.service.complete(
            idempotency_key=h.key, owner_id=first.owner_id, result={"stale": True}
        )
    row = await h.ledger_repository.get(h.key)
    assert row is not None
    assert row.owner_id == second.owner_id
    assert row.attempt == 2

    first_events = await h.audit.list_for_run(RUN_A)
    second_events = await h.audit.list_for_run(RUN_B)
    assert [event.event_type for event in first_events] == [AuditEventType.LEDGER_CLAIMED]
    assert first_events[0].payload["attempt"] == 1
    assert [event.event_type for event in second_events] == [AuditEventType.LEDGER_CLAIMED]
    assert second_events[0].payload["attempt"] == 2
    assert second_events[0].run_id == RUN_B


async def test_completed_key_replays_stored_result_for_another_run_and_audits_replay() -> None:
    h = LedgerHarness()
    claim = await h.service.claim(run_id=RUN_A, task_id=TASK_ID, tool_name=TOOL_NAME, args=ARGS)
    assert claim.owner_id is not None
    stored: dict[str, JsonValue] = {
        "entities": [{"name": "Dune"}],
        "secret": "stored-result-secret",
    }
    await h.service.complete(idempotency_key=h.key, owner_id=claim.owner_id, result=stored)

    replay = await h.service.claim(run_id=RUN_B, task_id=TASK_ID, tool_name=TOOL_NAME, args=ARGS)

    assert replay.kind is LedgerClaimKind.REPLAYED
    assert replay.owner_id is None
    assert replay.entry.status is LedgerStatus.COMPLETED
    assert replay.entry.result == stored
    assert replay.entry.attempt == 1
    row = await h.ledger_repository.get(h.key)
    assert row is not None
    assert row.status is LedgerStatus.COMPLETED
    assert row.result == stored
    assert row.run_id == RUN_A
    assert row.attempt == 1

    events = await h.audit.list_for_run(RUN_B)
    assert [event.event_type for event in events] == [AuditEventType.LEDGER_REPLAYED]
    event = events[0]
    assert event.actor == "runtime"
    assert event.run_id == RUN_B
    assert event.task_id == TASK_ID
    assert event.tool_name == TOOL_NAME
    assert event.payload == {
        "idempotency_key": h.key,
        "attempt": 1,
        "status": "completed",
    }
    assert "stored-result-secret" not in json.dumps(event.payload)
    # The original Run chain keeps only its own claim/complete events.
    assert [event.event_type for event in await h.audit.list_for_run(RUN_A)] == [
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.LEDGER_COMPLETED,
    ]


async def test_uncertain_entry_is_not_retried_and_is_preserved() -> None:
    h = LedgerHarness()
    claim = await h.service.claim(run_id=RUN_A, task_id=TASK_ID, tool_name=TOOL_NAME, args=ARGS)
    uncertain = replace(
        claim.entry,
        status=LedgerStatus.UNCERTAIN,
        error={"code": "verification_unknown"},
        completed_at=h.now,
        lease_expires_at=None,
    )
    h.ledger_repository.entries[h.key] = uncertain

    replay = await h.service.claim(run_id=RUN_B, task_id=TASK_ID, tool_name=TOOL_NAME, args=ARGS)

    assert replay.kind is LedgerClaimKind.UNCERTAIN
    assert replay.owner_id is None
    assert replay.entry.status is LedgerStatus.UNCERTAIN
    assert replay.entry.error == {"code": "verification_unknown"}
    assert h.ledger_repository.entries[h.key] == uncertain
    assert [event.event_type for event in h.audit_repository.events] == [
        AuditEventType.LEDGER_CLAIMED
    ]


async def test_args_with_nul_still_claim_under_deterministic_key() -> None:
    h = LedgerHarness()
    args: dict[str, object] = {"content": "a\x00b"}
    expected_key = compute_idempotency_key(task_id=TASK_ID, tool_name=TOOL_NAME, args=args)

    first = await h.service.claim(run_id=RUN_A, task_id=TASK_ID, tool_name=TOOL_NAME, args=args)
    second = await h.service.claim(
        run_id=RUN_B, task_id=TASK_ID, tool_name=TOOL_NAME, args={"content": "a\x00b"}
    )

    assert first.entry.idempotency_key == expected_key
    assert second.kind is LedgerClaimKind.IN_PROGRESS
    assert second.entry.idempotency_key == expected_key
    assert expected_key != compute_idempotency_key(
        task_id=TASK_ID, tool_name=TOOL_NAME, args={"content": "ab"}
    )


async def test_mark_uncertain_is_owner_only_sanitized_and_terminal() -> None:
    h = LedgerHarness()
    claim = await h.service.claim(run_id=RUN_A, task_id=TASK_ID, tool_name=TOOL_NAME, args=ARGS)
    assert claim.owner_id is not None

    with pytest.raises(LedgerLeaseConflictError):
        await h.service.mark_uncertain(
            idempotency_key=h.key,
            owner_id=OTHER_OWNER,
            error={"code": "tool_outcome_uncertain"},
        )
    unchanged = await h.ledger_repository.get(h.key)
    assert unchanged is not None
    assert unchanged.status is LedgerStatus.CLAIMED

    uncertain = await h.service.mark_uncertain(
        idempotency_key=h.key,
        owner_id=claim.owner_id,
        error={
            "code": "tool_outcome_uncertain",
            "error_type": "TimeoutError",
            "secret": "error-secret-content\x00",
        },
    )

    assert uncertain.status is LedgerStatus.UNCERTAIN
    assert uncertain.result is None
    assert uncertain.error == {
        "code": "tool_outcome_uncertain",
        "error_type": "TimeoutError",
        "secret": "error-secret-content",
    }
    assert uncertain.lease_expires_at is None
    events = await h.audit.list_for_run(RUN_A)
    assert [event.event_type for event in events] == [
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.LEDGER_UNCERTAIN,
    ]
    assert events[1].payload == {
        "idempotency_key": h.key,
        "attempt": 1,
        "status": "uncertain",
        "error_code": "tool_outcome_uncertain",
    }
    assert "error-secret-content" not in json.dumps(events[1].payload)

    replay = await h.service.claim(run_id=RUN_B, task_id=TASK_ID, tool_name=TOOL_NAME, args=ARGS)
    assert replay.kind is LedgerClaimKind.UNCERTAIN
    assert replay.owner_id is None
    assert len(h.audit_repository.events) == 2


def test_lease_ttl_must_be_positive_and_heartbeat_interval_is_safely_below_ttl() -> None:
    clock = FakeClock(tick_s=0)
    audit = AuditService(InMemoryAuditRepository(), clock)
    service = LedgerService(
        repository=InMemoryLedgerRepository(),
        audit=audit,
        clock=clock,
        ids=SequentialIdGenerator(),
        lease_ttl=timedelta(seconds=60),
    )
    assert service.lease_ttl == timedelta(seconds=60)
    assert service.heartbeat_interval == timedelta(seconds=20)
    assert service.heartbeat_interval < service.lease_ttl

    with pytest.raises(ValueError, match="lease_ttl must be positive"):
        LedgerService(
            repository=InMemoryLedgerRepository(),
            audit=audit,
            clock=clock,
            ids=SequentialIdGenerator(),
            lease_ttl=timedelta(0),
        )
