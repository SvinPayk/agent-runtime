"""Postgres LedgerRepository adapter with explicit atomic claim/takeover/update SQL."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncEngine

from agent_runtime.domain.json import JsonValue, sanitize_json_value
from agent_runtime.domain.ledger import (
    ArgsHash,
    LeaseOwnerId,
    LedgerDraft,
    LedgerEntry,
    LedgerKey,
    LedgerStatus,
)
from agent_runtime.domain.runs import RunId
from agent_runtime.infrastructure.json_codec import as_json_value
from agent_runtime.infrastructure.postgres_tables import tool_ledger_table


def _require_str(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"tool_ledger.{field} must be a string")
    return value


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _require_uuid_str(value: object, field: str) -> str:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, str):
        return value
    raise ValueError(f"tool_ledger.{field} must be a uuid")


def _require_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"tool_ledger.{field} must be an integer")
    return value


def _optional_datetime(value: object, field: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise ValueError(f"tool_ledger.{field} must be a timestamp")
    return value


def _require_datetime(value: object, field: str) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"tool_ledger.{field} must be a timestamp")
    return value


def _row_to_entry(values: RowMapping) -> LedgerEntry:
    result_raw = values["result"]
    error_raw = values["error"]
    owner_raw = _optional_str(values["owner_id"])
    return LedgerEntry(
        idempotency_key=LedgerKey(_require_str(values["idempotency_key"], "idempotency_key")),
        run_id=RunId(_require_uuid_str(values["run_id"], "run_id")),
        task_id=_require_str(values["task_id"], "task_id"),
        tool_name=_require_str(values["tool_name"], "tool_name"),
        args_hash=ArgsHash(_require_str(values["args_hash"], "args_hash")),
        status=LedgerStatus(_require_str(values["status"], "status")),
        owner_id=LeaseOwnerId(owner_raw) if owner_raw is not None else None,
        attempt=_require_int(values["attempt"], "attempt"),
        lease_expires_at=_optional_datetime(values["lease_expires_at"], "lease_expires_at"),
        result=as_json_value(result_raw) if result_raw is not None else None,
        error=as_json_value(error_raw) if error_raw is not None else None,
        claimed_at=_require_datetime(values["claimed_at"], "claimed_at"),
        completed_at=_optional_datetime(values["completed_at"], "completed_at"),
    )


def _run_uuid(run_id: RunId) -> UUID:
    return UUID(str(run_id))


class PostgresLedgerRepository:
    """LedgerRepository backed by `tool_ledger` with database-atomic Lease operations."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def insert_claim(self, draft: LedgerDraft) -> LedgerEntry | None:
        """INSERT ... ON CONFLICT (idempotency_key) DO NOTHING RETURNING the claimed row."""
        stmt = (
            pg_insert(tool_ledger_table)
            .values(
                idempotency_key=draft.idempotency_key,
                run_id=_run_uuid(draft.run_id),
                task_id=draft.task_id,
                tool_name=draft.tool_name,
                args_hash=draft.args_hash,
                status=LedgerStatus.CLAIMED.value,
                owner_id=draft.owner_id,
                attempt=1,
                lease_expires_at=draft.lease_expires_at,
                result=None,
                error=None,
                claimed_at=draft.claimed_at,
                completed_at=None,
            )
            .on_conflict_do_nothing(index_elements=[tool_ledger_table.c.idempotency_key])
            .returning(tool_ledger_table)
        )
        async with self._engine.begin() as connection:
            row = (await connection.execute(stmt)).mappings().first()
        return None if row is None else _row_to_entry(row)

    async def get(self, idempotency_key: LedgerKey) -> LedgerEntry | None:
        """Fetch one Ledger row by primary key."""
        stmt = select(tool_ledger_table).where(
            tool_ledger_table.c.idempotency_key == idempotency_key
        )
        async with self._engine.connect() as connection:
            row = (await connection.execute(stmt)).mappings().one_or_none()
        return None if row is None else _row_to_entry(row)

    async def takeover(
        self,
        *,
        idempotency_key: LedgerKey,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        args_hash: ArgsHash,
        owner_id: LeaseOwnerId,
        now: datetime,
        lease_expires_at: datetime,
    ) -> LedgerEntry | None:
        """Take over an expired Lease atomically; attempt increments in the same UPDATE."""
        stmt = (
            update(tool_ledger_table)
            .where(
                tool_ledger_table.c.idempotency_key == idempotency_key,
                tool_ledger_table.c.status == LedgerStatus.CLAIMED.value,
                tool_ledger_table.c.lease_expires_at < now,
            )
            .values(
                run_id=_run_uuid(run_id),
                task_id=task_id,
                tool_name=tool_name,
                args_hash=args_hash,
                status=LedgerStatus.CLAIMED.value,
                owner_id=owner_id,
                attempt=tool_ledger_table.c.attempt + 1,
                lease_expires_at=lease_expires_at,
                result=None,
                error=None,
                claimed_at=now,
                completed_at=None,
            )
            .returning(tool_ledger_table)
        )
        async with self._engine.begin() as connection:
            row = (await connection.execute(stmt)).mappings().one_or_none()
        return None if row is None else _row_to_entry(row)

    async def heartbeat(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        lease_expires_at: datetime,
    ) -> LedgerEntry | None:
        """Extend the Lease of a claimed row only when owner_id matches."""
        stmt = (
            update(tool_ledger_table)
            .where(
                tool_ledger_table.c.idempotency_key == idempotency_key,
                tool_ledger_table.c.status == LedgerStatus.CLAIMED.value,
                tool_ledger_table.c.owner_id == owner_id,
            )
            .values(lease_expires_at=lease_expires_at)
            .returning(tool_ledger_table)
        )
        async with self._engine.begin() as connection:
            row = (await connection.execute(stmt)).mappings().one_or_none()
        return None if row is None else _row_to_entry(row)

    async def release_lease(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        released_at: datetime,
    ) -> LedgerEntry | None:
        """Release a claimed Lease owned by owner_id, expiring it at released_at."""
        stmt = (
            update(tool_ledger_table)
            .where(
                tool_ledger_table.c.idempotency_key == idempotency_key,
                tool_ledger_table.c.status == LedgerStatus.CLAIMED.value,
                tool_ledger_table.c.owner_id == owner_id,
            )
            .values(owner_id=None, lease_expires_at=released_at)
            .returning(tool_ledger_table)
        )
        async with self._engine.begin() as connection:
            row = (await connection.execute(stmt)).mappings().one_or_none()
        return None if row is None else _row_to_entry(row)

    async def complete(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        result: JsonValue,
        completed_at: datetime,
    ) -> LedgerEntry | None:
        """Mark a claimed row completed only for its owner and store the sanitized result."""
        return await self._finish(
            idempotency_key=idempotency_key,
            owner_id=owner_id,
            status=LedgerStatus.COMPLETED,
            result=sanitize_json_value(result),
            error=None,
            completed_at=completed_at,
        )

    async def fail(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        error: JsonValue,
        completed_at: datetime,
    ) -> LedgerEntry | None:
        """Mark a claimed row failed only for its owner and store the sanitized error."""
        return await self._finish(
            idempotency_key=idempotency_key,
            owner_id=owner_id,
            status=LedgerStatus.FAILED,
            result=None,
            error=sanitize_json_value(error),
            completed_at=completed_at,
        )

    async def mark_uncertain(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        error: JsonValue,
        completed_at: datetime,
    ) -> LedgerEntry | None:
        """Mark a claimed row uncertain only for its owner and store the sanitized error."""
        return await self._finish(
            idempotency_key=idempotency_key,
            owner_id=owner_id,
            status=LedgerStatus.UNCERTAIN,
            result=None,
            error=sanitize_json_value(error),
            completed_at=completed_at,
        )

    async def _finish(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        status: LedgerStatus,
        result: JsonValue,
        error: JsonValue,
        completed_at: datetime,
    ) -> LedgerEntry | None:
        stmt = (
            update(tool_ledger_table)
            .where(
                tool_ledger_table.c.idempotency_key == idempotency_key,
                tool_ledger_table.c.status == LedgerStatus.CLAIMED.value,
                tool_ledger_table.c.owner_id == owner_id,
            )
            .values(
                status=status.value,
                result=result,
                error=error,
                completed_at=completed_at,
                lease_expires_at=None,
            )
            .returning(tool_ledger_table)
        )
        async with self._engine.begin() as connection:
            row = (await connection.execute(stmt)).mappings().one_or_none()
        return None if row is None else _row_to_entry(row)
