"""ToolGate read-after-crash recovery, uncertain escalation and audit transitions."""

import asyncio
import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import timedelta
from typing import cast

import pytest
from tests.support.fakes import (
    FakeClock,
    InMemoryAuditRepository,
    InMemoryHitlRepository,
    InMemoryLedgerRepository,
    InMemoryRunRepository,
    SequentialIdGenerator,
)

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import LedgerLeaseConflictError, LedgerUncertainError
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ledger_service import DEFAULT_LEASE_TTL, LedgerService
from agent_runtime.application.ports import Clock, WriteVerifier
from agent_runtime.application.tool_gate import ToolGate
from agent_runtime.domain.audit import AuditEventType
from agent_runtime.domain.hitl import HitlKind, HitlStatus
from agent_runtime.domain.json import JsonValue
from agent_runtime.domain.ledger import (
    LeaseOwnerId,
    LedgerDraft,
    LedgerKey,
    LedgerStatus,
    VerificationOutcome,
    VerificationResult,
    compute_args_hash,
    compute_idempotency_key,
)
from agent_runtime.domain.runs import RunId
from agent_runtime.domain.tools import (
    PolicyDecision,
    PolicyEngine,
    RiskTier,
    ToolRegistry,
    ToolSpec,
)
from agent_runtime.infrastructure.system import SystemClock

RUN_A = RunId("00000000-0000-4000-8000-0000000000a1")
RUN_B = RunId("00000000-0000-4000-8000-0000000000b2")
RUN_C = RunId("00000000-0000-4000-8000-0000000000c3")
TASK_ID = "task-recovery-1"
TOOL_NAME = "write_tool"
ARGS: dict[str, object] = {"observations": [{"entityName": "Dune", "contents": ["secret-note"]}]}
RESULT: dict[str, JsonValue] = {"ok": True, "written": "Dune", "secret": "hidden-result"}
READ_BACK: dict[str, JsonValue] = {
    "entities": [
        {
            "name": "Dune",
            "entityType": "book",
            "observations": ["secret-note"],
        }
    ]
}


class FakeVerifier:
    def __init__(
        self,
        result: VerificationResult | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.result = result or VerificationResult(outcome=VerificationOutcome.UNKNOWN)
        self.error = error
        self.calls: list[dict[str, object]] = []

    async def verify(
        self,
        *,
        run_id: RunId,
        tool_name: str,
        verifier: str | None,
        args: Mapping[str, object],
    ) -> VerificationResult:
        self.calls.append(
            {"run_id": run_id, "tool_name": tool_name, "verifier": verifier, "args": dict(args)}
        )
        if self.error is not None:
            raise self.error
        return self.result


class RecoveryHarness:
    def __init__(
        self,
        *,
        verifier: WriteVerifier | None = None,
        clock: Clock | None = None,
        lease_ttl: timedelta = DEFAULT_LEASE_TTL,
    ) -> None:
        self.clock: Clock = clock if clock is not None else FakeClock(tick_s=0)
        ids = SequentialIdGenerator()
        self.audit_repository = InMemoryAuditRepository()
        self.hitl_repository = InMemoryHitlRepository()
        self.ledger_repository = InMemoryLedgerRepository()
        self.audit = AuditService(self.audit_repository, self.clock)
        self.runs = InMemoryRunRepository(clock=self.clock, hitl_repository=self.hitl_repository)
        self.hitl = HitlService(
            self.hitl_repository,
            self.clock,
            ids,
            audit=self.audit,
            runs=self.runs,
        )
        self.ledger = LedgerService(
            repository=self.ledger_repository,
            audit=self.audit,
            clock=self.clock,
            ids=ids,
            lease_ttl=lease_ttl,
        )
        self.verifier: WriteVerifier = verifier if verifier is not None else FakeVerifier()
        self.policy = PolicyEngine(
            ToolRegistry(
                [
                    ToolSpec(
                        name="write_tool",
                        server_id="memory",
                        risk_tier=RiskTier.NON_IDEMPOTENT_WRITE,
                        policy=PolicyDecision.ALLOW,
                        verifier="memory.open_nodes",
                    ),
                    ToolSpec(
                        name="unverified_write_tool",
                        server_id="memory",
                        risk_tier=RiskTier.NON_IDEMPOTENT_WRITE,
                        policy=PolicyDecision.ALLOW,
                        verifier=None,
                    ),
                ]
            )
        )
        self.gate = ToolGate(
            policy=self.policy,
            audit=self.audit,
            hitl=self.hitl,
            ledger=self.ledger,
            verifier=self.verifier,
        )

    async def seed_expired_claim(
        self, *, tool_name: str = TOOL_NAME, run_id: RunId = RUN_A
    ) -> tuple[LedgerKey, LeaseOwnerId]:
        claim = await self.ledger.claim(
            run_id=run_id, task_id=TASK_ID, tool_name=tool_name, args=ARGS
        )
        if isinstance(self.clock, FakeClock):
            self.clock.advance(DEFAULT_LEASE_TTL + timedelta(seconds=1))
        assert claim.owner_id is not None
        return claim.entry.idempotency_key, claim.owner_id

    async def seed_expired_claim_direct(
        self, *, tool_name: str = TOOL_NAME, run_id: RunId = RUN_A
    ) -> tuple[LedgerKey, LeaseOwnerId]:
        key = compute_idempotency_key(task_id=TASK_ID, tool_name=tool_name, args=ARGS)
        owner_id = LeaseOwnerId("00000000-0000-4000-8000-000000000099")
        now = self.clock.now()
        inserted = await self.ledger_repository.insert_claim(
            LedgerDraft(
                idempotency_key=key,
                run_id=run_id,
                task_id=TASK_ID,
                tool_name=tool_name,
                args_hash=compute_args_hash(ARGS),
                owner_id=owner_id,
                lease_expires_at=now - timedelta(seconds=1),
                claimed_at=now - timedelta(seconds=2),
            )
        )
        assert inserted is not None
        return key, owner_id


async def test_recovery_applied_completes_with_read_back_and_never_invokes_mcp() -> None:
    verifier = FakeVerifier(
        VerificationResult(outcome=VerificationOutcome.APPLIED, result=READ_BACK)
    )
    h = RecoveryHarness(verifier=verifier)
    key, first_owner = await h.seed_expired_claim()
    side_effects = 1  # the crashed worker already applied the effect externally
    invocations = 0

    async def invoke() -> object:
        nonlocal invocations, side_effects
        invocations += 1
        side_effects += 1
        return dict(RESULT)

    execution = await h.gate.execute_write(
        run_id=RUN_B,
        task_id=TASK_ID,
        tool_name=TOOL_NAME,
        args=ARGS,
        invoke=invoke,
    )

    assert execution.invoked is False
    assert execution.result == READ_BACK
    assert invocations == 0
    assert side_effects == 1
    assert verifier.calls == [
        {
            "run_id": RUN_B,
            "tool_name": TOOL_NAME,
            "verifier": "memory.open_nodes",
            "args": ARGS,
        }
    ]
    row = h.ledger_repository.entries[key]  # type: ignore[index]
    assert row.status is LedgerStatus.COMPLETED
    assert row.attempt == 2
    assert row.run_id == RUN_B
    assert row.owner_id is not None
    assert row.owner_id != first_owner
    assert row.result == READ_BACK
    assert h.hitl_repository.requests == {}

    events = await h.audit.list_for_run(RUN_B)
    assert [event.event_type for event in events] == [
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.LEDGER_COMPLETED,
    ]
    assert [event.payload["attempt"] for event in events] == [2, 2]
    assert [event.payload["status"] for event in events] == ["claimed", "completed"]
    original = await h.audit.list_for_run(RUN_A)
    assert [event.event_type for event in original] == [AuditEventType.LEDGER_CLAIMED]
    assert original[0].payload["attempt"] == 1


async def test_recovery_not_applied_invokes_once_under_new_attempt_and_lease() -> None:
    verifier = FakeVerifier(VerificationResult(outcome=VerificationOutcome.NOT_APPLIED))
    h = RecoveryHarness(verifier=verifier)
    key, first_owner = await h.seed_expired_claim()
    invocations = 0

    async def invoke() -> object:
        nonlocal invocations
        invocations += 1
        return dict(RESULT)

    execution = await h.gate.execute_write(
        run_id=RUN_B,
        task_id=TASK_ID,
        tool_name=TOOL_NAME,
        args=ARGS,
        invoke=invoke,
    )

    assert execution.invoked is True
    assert execution.result == RESULT
    assert invocations == 1
    assert verifier.calls
    row = h.ledger_repository.entries[key]  # type: ignore[index]
    assert row.status is LedgerStatus.COMPLETED
    assert row.attempt == 2
    assert row.run_id == RUN_B
    assert row.owner_id is not None
    assert row.owner_id != first_owner
    assert row.result == RESULT
    assert row.lease_expires_at is None
    assert h.hitl_repository.requests == {}

    events = await h.audit.list_for_run(RUN_B)
    assert [event.event_type for event in events] == [
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.LEDGER_COMPLETED,
        AuditEventType.TOOL_CALLED,
    ]
    assert events[0].payload["attempt"] == 2
    assert events[1].payload["attempt"] == 2
    assert [event.payload["attempt"] for event in await h.audit.list_for_run(RUN_A)] == [1]


async def test_recovery_unknown_marks_uncertain_escalates_and_never_retries() -> None:
    verifier = FakeVerifier(VerificationResult(outcome=VerificationOutcome.UNKNOWN))
    h = RecoveryHarness(verifier=verifier)
    key, _first_owner = await h.seed_expired_claim()
    invocations = 0

    async def invoke() -> object:
        nonlocal invocations
        invocations += 1
        return dict(RESULT)

    with pytest.raises(LedgerUncertainError) as exc_info:
        await h.gate.execute_write(
            run_id=RUN_B,
            task_id=TASK_ID,
            tool_name=TOOL_NAME,
            args=ARGS,
            invoke=invoke,
        )

    assert exc_info.value.error_code == "verification_unknown"
    assert exc_info.value.idempotency_key == key
    assert invocations == 0
    row = h.ledger_repository.entries[key]  # type: ignore[index]
    assert row.status is LedgerStatus.UNCERTAIN
    assert row.attempt == 2
    assert row.result is None
    assert row.error == {"code": "verification_unknown"}
    assert row.lease_expires_at is None

    pending = await h.hitl.list_by_status(HitlStatus.PENDING)
    assert len(pending) == 1
    request = pending[0]
    assert request.kind is HitlKind.VERIFICATION
    assert request.tool_name == TOOL_NAME
    assert request.tool_call_id == f"ledger:{key}"
    assert request.payload == {
        "tool": TOOL_NAME,
        "args": ARGS,
        "reason": request.payload["reason"],
        "error_code": "verification_unknown",
        "idempotency_key": key,
    }
    assert isinstance(request.payload["reason"], str)
    assert request.payload["reason"]
    assert request.expires_at is not None
    assert request.expires_at - request.created_at == timedelta(hours=24)

    events = await h.audit.list_for_run(RUN_B)
    assert [event.event_type for event in events] == [
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.LEDGER_UNCERTAIN,
        AuditEventType.HITL_REQUESTED,
    ]
    assert [event.payload.get("attempt") for event in events[:2]] == [2, 2]
    assert events[1].payload["status"] == "uncertain"
    assert events[1].payload["error_code"] == "verification_unknown"
    audit_text = json.dumps([event.payload for event in events], ensure_ascii=False)
    assert "secret-note" not in audit_text
    assert "hidden-result" not in audit_text

    repeat = await h.gate.execute_write(
        run_id=RUN_C,
        task_id=TASK_ID,
        tool_name=TOOL_NAME,
        args=ARGS,
        invoke=invoke,
    )
    assert repeat.invoked is False
    refusal = cast(dict[str, JsonValue], repeat.result)
    assert refusal["code"] == "ledger_uncertain"
    assert invocations == 0
    assert h.ledger_repository.entries[key].status is LedgerStatus.UNCERTAIN
    assert len(h.hitl_repository.requests) == 1
    assert await h.audit.list_for_run(RUN_C) == []


async def test_recovery_without_spec_verifier_or_configured_verifier_is_unknown() -> None:
    h = RecoveryHarness(verifier=FakeVerifier())
    h.verifier = FakeVerifier(VerificationResult(outcome=VerificationOutcome.APPLIED))
    key, _owner = await h.seed_expired_claim(tool_name="unverified_write_tool")
    invocations = 0

    async def invoke() -> object:
        nonlocal invocations
        invocations += 1
        return dict(RESULT)

    with pytest.raises(LedgerUncertainError):
        await h.gate.execute_write(
            run_id=RUN_B,
            task_id=TASK_ID,
            tool_name="unverified_write_tool",
            args=ARGS,
            invoke=invoke,
        )
    assert invocations == 0
    assert h.verifier.calls == []
    assert h.ledger_repository.entries[key].status is LedgerStatus.UNCERTAIN

    unconfigured = RecoveryHarness()
    unconfigured.gate = ToolGate(
        policy=unconfigured.policy,
        audit=unconfigured.audit,
        hitl=unconfigured.hitl,
        ledger=unconfigured.ledger,
        verifier=None,
    )
    key2, _owner2 = await unconfigured.seed_expired_claim()
    with pytest.raises(LedgerUncertainError):
        await unconfigured.gate.execute_write(
            run_id=RUN_B,
            task_id=TASK_ID,
            tool_name=TOOL_NAME,
            args=ARGS,
            invoke=invoke,
        )
    assert invocations == 0
    assert unconfigured.ledger_repository.entries[key2].status is LedgerStatus.UNCERTAIN


async def test_recovery_verifier_exception_is_unknown_never_not_applied() -> None:
    verifier = FakeVerifier(error=TimeoutError("verifier transport down"))
    h = RecoveryHarness(verifier=verifier)
    key, _owner = await h.seed_expired_claim()
    invocations = 0

    async def invoke() -> object:
        nonlocal invocations
        invocations += 1
        return dict(RESULT)

    with pytest.raises(LedgerUncertainError):
        await h.gate.execute_write(
            run_id=RUN_B,
            task_id=TASK_ID,
            tool_name=TOOL_NAME,
            args=ARGS,
            invoke=invoke,
        )
    assert invocations == 0
    assert h.ledger_repository.entries[key].status is LedgerStatus.UNCERTAIN
    assert len(h.hitl_repository.requests) == 1


async def test_request_verification_is_idempotent_and_audited_once() -> None:
    h = RecoveryHarness()

    first = await h.gate.request_verification(
        run_id=RUN_A,
        task_id=TASK_ID,
        tool_name=TOOL_NAME,
        args=ARGS,
        reason="ambiguous",
        error_code="verification_unknown",
        idempotency_key=LedgerKey("key-1"),
        tool_call_id="call_1",
    )
    second = await h.gate.request_verification(
        run_id=RUN_A,
        task_id=TASK_ID,
        tool_name=TOOL_NAME,
        args=ARGS,
        reason="ambiguous",
        error_code="verification_unknown",
        idempotency_key=LedgerKey("key-1"),
        tool_call_id="call_1",
    )

    assert second.id == first.id
    assert first.kind is HitlKind.VERIFICATION
    assert first.tool_call_id == "call_1"
    assert len(h.hitl_repository.requests) == 1
    events = await h.audit.list_for_run(RUN_A)
    assert [event.event_type for event in events] == [AuditEventType.HITL_REQUESTED]
    assert events[0].hitl_request_id == first.id
    assert events[0].payload["kind"] == "verification"
    assert "secret-note" not in json.dumps(events[0].payload, ensure_ascii=False)


async def test_uncertain_escalation_lease_conflict_propagates_without_hitl() -> None:
    verifier = FakeVerifier(VerificationResult(outcome=VerificationOutcome.NOT_APPLIED))
    h = RecoveryHarness(verifier=verifier)
    key, _first_owner = await h.seed_expired_claim()

    async def invoke_and_lose_lease() -> object:
        row = h.ledger_repository.entries[key]  # type: ignore[index]
        h.ledger_repository.entries[key] = replace(row, owner_id=LeaseOwnerId("other-owner"))
        raise TimeoutError("ambiguous invocation after lease loss")

    with pytest.raises(LedgerLeaseConflictError):
        await h.gate.execute_write(
            run_id=RUN_B,
            task_id=TASK_ID,
            tool_name=TOOL_NAME,
            args=ARGS,
            invoke=invoke_and_lose_lease,
        )

    assert h.hitl_repository.requests == {}
    row = h.ledger_repository.entries[key]  # type: ignore[index]
    assert row.status is LedgerStatus.CLAIMED
    assert row.owner_id == LeaseOwnerId("other-owner")
    events = await h.audit.list_for_run(RUN_B)
    assert [event.event_type for event in events] == [AuditEventType.LEDGER_CLAIMED]
    assert events[0].payload["attempt"] == 2


async def test_heartbeat_keeps_lease_owned_during_slow_recovery_verification() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    verifications = 0

    class SlowVerifier:
        async def verify(
            self,
            *,
            run_id: RunId,
            tool_name: str,
            verifier: str | None,
            args: Mapping[str, object],
        ) -> VerificationResult:
            nonlocal verifications
            del run_id, tool_name, verifier, args
            verifications += 1
            if verifications == 1:
                started.set()
                await release.wait()
                return VerificationResult(outcome=VerificationOutcome.APPLIED, result=READ_BACK)
            return VerificationResult(outcome=VerificationOutcome.NOT_APPLIED)

    h = RecoveryHarness(
        verifier=SlowVerifier(),
        clock=SystemClock(),
        lease_ttl=timedelta(seconds=0.6),
    )
    key, _first_owner = await h.seed_expired_claim_direct()
    invocations = 0

    async def invoke() -> object:
        nonlocal invocations
        invocations += 1
        return dict(RESULT)

    first_task = asyncio.create_task(
        h.gate.execute_write(
            run_id=RUN_B,
            task_id=TASK_ID,
            tool_name=TOOL_NAME,
            args=ARGS,
            invoke=invoke,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5.0)
        # Wait longer than the Lease TTL: heartbeat starts before verification, so the Lease stays
        # owned by RUN_B and a second worker must see an active Lease, not take over.
        await asyncio.sleep(0.9)
        second = await asyncio.wait_for(
            h.gate.execute_write(
                run_id=RUN_C,
                task_id=TASK_ID,
                tool_name=TOOL_NAME,
                args=ARGS,
                invoke=invoke,
            ),
            timeout=5.0,
        )
    finally:
        release.set()
    first = await asyncio.wait_for(first_task, timeout=5.0)

    assert second.invoked is False
    refusal = cast(dict[str, JsonValue], second.result)
    assert refusal["code"] == "ledger_in_progress"
    assert first.invoked is False
    assert first.result == READ_BACK
    assert invocations == 0
    assert verifications == 1
    row = h.ledger_repository.entries[key]  # type: ignore[index]
    assert row.status is LedgerStatus.COMPLETED
    assert row.attempt == 2
    assert row.run_id == RUN_B
    assert row.result == READ_BACK
