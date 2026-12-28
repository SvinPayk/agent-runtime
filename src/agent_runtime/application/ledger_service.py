"""LedgerService: atomic claim, Lease ownership, replay and Ledger Audit events."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import (
    LedgerLeaseConflictError,
    LedgerStateConflictError,
)
from agent_runtime.application.ports import Clock, IdGenerator, LedgerRepository
from agent_runtime.domain.json import (
    JsonValue,
    sanitize_json_object,
    sanitize_json_value,
    to_json_value,
)
from agent_runtime.domain.ledger import (
    LeaseOwnerId,
    LedgerDraft,
    LedgerEntry,
    LedgerKey,
    LedgerStatus,
    compute_args_hash,
    compute_idempotency_key,
)
from agent_runtime.domain.runs import RunId

DEFAULT_LEASE_TTL = timedelta(seconds=60)
HEARTBEAT_INTERVAL_DIVISOR = 3


class LedgerClaimKind(StrEnum):
    """Outcome of claiming a write Tool call against the Ledger."""

    CLAIMED = "claimed"
    REPLAYED = "replayed"
    IN_PROGRESS = "in_progress"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class LedgerClaimResult:
    """Result of LedgerService.claim: the row plus the Lease owner when claimed."""

    kind: LedgerClaimKind
    entry: LedgerEntry
    owner_id: LeaseOwnerId | None = None
    recovering: bool = False


class LedgerService:
    """Application service owning Ledger claims, Lease checks, completion and replay."""

    def __init__(
        self,
        repository: LedgerRepository,
        audit: AuditService,
        clock: Clock,
        ids: IdGenerator,
        *,
        lease_ttl: timedelta = DEFAULT_LEASE_TTL,
    ) -> None:
        if lease_ttl <= timedelta(0):
            raise ValueError("lease_ttl must be positive")
        self._repository = repository
        self._audit = audit
        self._clock = clock
        self._ids = ids
        self._lease_ttl = lease_ttl

    @property
    def lease_ttl(self) -> timedelta:
        """Configured Lease TTL for one claimed Ledger key."""
        return self._lease_ttl

    @property
    def heartbeat_interval(self) -> timedelta:
        """Safe heartbeat interval well below the Lease TTL."""
        return self._lease_ttl / HEARTBEAT_INTERVAL_DIVISOR

    async def claim(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        args: Mapping[str, object],
    ) -> LedgerClaimResult:
        """Claim the key built from task_id/Tool/args, classify an existing row, or replay.

        A new key is inserted atomically; an expired claimed Lease is taken over atomically with
        attempt+1; a completed row is replayed without re-execution; an active Lease returns
        IN_PROGRESS; failed/uncertain rows are never auto-retried.
        """
        key = compute_idempotency_key(task_id=task_id, tool_name=tool_name, args=args)
        args_hash = compute_args_hash(args)
        now = self._clock.now()
        lease_expires_at = now + self._lease_ttl
        owner_id = LeaseOwnerId(self._ids.new_id())
        draft = LedgerDraft(
            idempotency_key=key,
            run_id=run_id,
            task_id=task_id,
            tool_name=tool_name,
            args_hash=args_hash,
            owner_id=owner_id,
            lease_expires_at=lease_expires_at,
            claimed_at=now,
        )
        inserted = await self._repository.insert_claim(draft)
        if inserted is not None:
            await self._record_claimed(
                run_id=run_id,
                task_id=task_id,
                tool_name=tool_name,
                entry=inserted,
            )
            return LedgerClaimResult(
                kind=LedgerClaimKind.CLAIMED, entry=inserted, owner_id=owner_id
            )

        existing = await self._repository.get(key)
        if existing is None:
            raise LedgerStateConflictError(f"Ledger key {key} disappeared after conflict")
        classified = await self._classify_existing(
            run_id=run_id,
            task_id=task_id,
            tool_name=tool_name,
            entry=existing,
        )
        if classified is not None:
            return classified

        takeover_owner = LeaseOwnerId(self._ids.new_id())
        taken = await self._repository.takeover(
            idempotency_key=key,
            run_id=run_id,
            task_id=task_id,
            tool_name=tool_name,
            args_hash=args_hash,
            owner_id=takeover_owner,
            now=now,
            lease_expires_at=lease_expires_at,
        )
        if taken is not None:
            await self._record_claimed(
                run_id=run_id,
                task_id=task_id,
                tool_name=tool_name,
                entry=taken,
            )
            return LedgerClaimResult(
                kind=LedgerClaimKind.CLAIMED,
                entry=taken,
                owner_id=takeover_owner,
                recovering=True,
            )

        latest = await self._repository.get(key) or existing
        classified_latest = await self._classify_existing(
            run_id=run_id,
            task_id=task_id,
            tool_name=tool_name,
            entry=latest,
        )
        if classified_latest is not None:
            return classified_latest
        return LedgerClaimResult(kind=LedgerClaimKind.IN_PROGRESS, entry=latest)

    async def heartbeat(self, *, idempotency_key: LedgerKey, owner_id: LeaseOwnerId) -> LedgerEntry:
        """Extend the Lease for the current owner; reject an owner/status mismatch."""
        now = self._clock.now()
        renewed = await self._repository.heartbeat(
            idempotency_key=idempotency_key,
            owner_id=owner_id,
            lease_expires_at=now + self._lease_ttl,
        )
        if renewed is None:
            raise LedgerLeaseConflictError(
                f"Ledger key {idempotency_key} is not leased to the given owner"
            )
        return renewed

    async def release_lease(self, *, idempotency_key: LedgerKey, owner_id: LeaseOwnerId) -> None:
        """Release a claimed Lease so it expires immediately and its owner can no longer mutate."""
        await self._repository.release_lease(
            idempotency_key=idempotency_key,
            owner_id=owner_id,
            released_at=self._clock.now(),
        )

    async def complete(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        result: JsonValue,
    ) -> LedgerEntry:
        """Store the JSON-safe result and mark the row completed only for its Lease owner."""
        cleaned = sanitize_json_value(to_json_value(result))
        completed_at = self._clock.now()
        entry = await self._repository.complete(
            idempotency_key=idempotency_key,
            owner_id=owner_id,
            result=cleaned,
            completed_at=completed_at,
        )
        if entry is None:
            raise LedgerLeaseConflictError(
                f"Ledger key {idempotency_key} cannot be completed by this owner"
            )
        await self._audit.record_ledger_completed(
            run_id=entry.run_id,
            task_id=entry.task_id,
            tool_name=entry.tool_name,
            idempotency_key=entry.idempotency_key,
            attempt=entry.attempt,
        )
        return entry

    async def fail(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        error: Mapping[str, object],
    ) -> LedgerEntry:
        """Store a safe confirmed error and mark the row failed only for its Lease owner."""
        cleaned = sanitize_json_object(error)
        completed_at = self._clock.now()
        entry = await self._repository.fail(
            idempotency_key=idempotency_key,
            owner_id=owner_id,
            error=cleaned,
            completed_at=completed_at,
        )
        if entry is None:
            raise LedgerLeaseConflictError(
                f"Ledger key {idempotency_key} cannot be failed by this owner"
            )
        await self._audit.record_ledger_failed(
            run_id=entry.run_id,
            task_id=entry.task_id,
            tool_name=entry.tool_name,
            idempotency_key=entry.idempotency_key,
            attempt=entry.attempt,
            error_code=_error_code(cleaned),
        )
        return entry

    async def mark_uncertain(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        error: Mapping[str, object],
    ) -> LedgerEntry:
        """Store an ambiguous post-effect error as ``uncertain`` only for its Lease owner.

        ``uncertain`` is terminal for automatic retry (human escalation is ticket #6) and is
        never mixed with the confirmed-error status ``failed``.
        """
        cleaned = sanitize_json_object(error)
        completed_at = self._clock.now()
        entry = await self._repository.mark_uncertain(
            idempotency_key=idempotency_key,
            owner_id=owner_id,
            error=cleaned,
            completed_at=completed_at,
        )
        if entry is None:
            raise LedgerLeaseConflictError(
                f"Ledger key {idempotency_key} cannot be marked uncertain by this owner"
            )
        await self._audit.record_ledger_uncertain(
            run_id=entry.run_id,
            task_id=entry.task_id,
            tool_name=entry.tool_name,
            idempotency_key=entry.idempotency_key,
            attempt=entry.attempt,
            error_code=_error_code(cleaned),
        )
        return entry

    async def _record_claimed(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        entry: LedgerEntry,
    ) -> None:
        await self._audit.record_ledger_claimed(
            run_id=run_id,
            task_id=task_id,
            tool_name=tool_name,
            idempotency_key=entry.idempotency_key,
            attempt=entry.attempt,
        )

    async def _classify_existing(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        entry: LedgerEntry,
    ) -> LedgerClaimResult | None:
        if entry.status is LedgerStatus.COMPLETED:
            await self._audit.record_ledger_replayed(
                run_id=run_id,
                task_id=task_id,
                tool_name=tool_name,
                idempotency_key=entry.idempotency_key,
                attempt=entry.attempt,
            )
            return LedgerClaimResult(kind=LedgerClaimKind.REPLAYED, entry=entry)
        if entry.status is LedgerStatus.FAILED:
            return LedgerClaimResult(kind=LedgerClaimKind.FAILED, entry=entry)
        if entry.status is LedgerStatus.UNCERTAIN:
            return LedgerClaimResult(kind=LedgerClaimKind.UNCERTAIN, entry=entry)
        return None


def _error_code(error: Mapping[str, JsonValue]) -> str | None:
    raw = error.get("code")
    return raw if isinstance(raw, str) else None
