"""Postgres RunRepository adapter using SQLAlchemy Core over the Alembic-managed schema."""

from collections.abc import Mapping
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncEngine

from agent_runtime.application.errors import RunStateConflictError
from agent_runtime.domain.agent_config import (
    AgentId,
    ProfileSnapshot,
    profile_snapshot_from_json,
    profile_snapshot_to_json,
)
from agent_runtime.domain.audit import AuditEventDraft
from agent_runtime.domain.budgets import (
    RunUsage,
    run_budget_from_json,
    run_budget_to_json,
    run_usage_from_json,
    run_usage_to_json,
)
from agent_runtime.domain.errors import RunError
from agent_runtime.domain.hitl import (
    HitlKind,
    HitlRequest,
    HitlRequestId,
    HitlStatus,
    VerificationReason,
)
from agent_runtime.domain.json import sanitize_json_value, to_json_object
from agent_runtime.domain.ledger import LedgerStatus
from agent_runtime.domain.runs import (
    IdempotencyKey,
    JsonValue,
    Run,
    RunDraft,
    RunId,
    RunStatus,
    statuses_transitioning_to,
)
from agent_runtime.infrastructure.json_codec import as_json_value
from agent_runtime.infrastructure.postgres_audit import insert_audit_event
from agent_runtime.infrastructure.postgres_hitl import hitl_request_from_row
from agent_runtime.infrastructure.postgres_tables import (
    hitl_requests_table,
    runs_table,
    tool_ledger_table,
)


def _require_str(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"runs.{field} must be a string")
    return value


def _require_datetime(value: object, field: str) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"runs.{field} must be a timestamp")
    return value


def _optional_datetime(value: object, field: str) -> datetime | None:
    if value is None:
        return None
    return _require_datetime(value, field)


def _parse_error(value: object) -> RunError | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("runs.error must be a JSON object")
    error = cast(Mapping[str, object], value)
    return RunError(
        code=_require_str(error.get("code"), "error.code"),
        message=_require_str(error.get("message"), "error.message"),
    )


def _serialize_output(output: dict[str, JsonValue]) -> JsonValue:
    return sanitize_json_value(output)


def _parse_output(value: object) -> dict[str, JsonValue] | None:
    if value is None:
        return None
    try:
        return to_json_object(value)
    except ValueError as exc:
        raise ValueError("runs.output must be a JSON object") from exc


def _serialize_error(error: RunError) -> dict[str, JsonValue]:
    return {"code": error.code, "message": error.message}


def _require_run_id(value: object) -> RunId:
    if isinstance(value, UUID):
        return RunId(str(value))
    return RunId(_require_str(value, "id"))


def _parse_snapshot(value: object) -> ProfileSnapshot | None:
    if value is None:
        return None
    try:
        return profile_snapshot_from_json(value)
    except ValueError:
        # Legacy pre-#15 snapshots lack output_schema/output_schema_sha256 and other malformed
        # JSON is unusable: treat them as absent so GET stays readable and the worker fails the
        # Run with run_snapshot_missing instead of head-of-line blocking the queue.
        return None


def _optional_run_id(value: object, field: str) -> RunId | None:
    if value is None:
        return None
    if isinstance(value, UUID):
        return RunId(str(value))
    return RunId(_require_str(value, field))


def _row_to_run(values: RowMapping) -> Run:
    output = _parse_output(values["output"])
    conversation_raw = values["conversation"]
    raw_parent = values.get("parent_run_id")
    return Run(
        id=_require_run_id(values["id"]),
        agent_id=AgentId(_require_str(values["agent_id"], "agent_id")),
        idempotency_key=IdempotencyKey(_require_str(values["task_id"], "task_id")),
        input=_require_str(values["input"], "input"),
        status=RunStatus(_require_str(values["status"], "status")),
        output=output,
        error=_parse_error(values["error"]),
        message_history=as_json_value(values["message_history"]),
        budget=run_budget_from_json(values["budget"]),
        usage=run_usage_from_json(values["usage"]),
        created_at=_require_datetime(values["created_at"], "created_at"),
        updated_at=_require_datetime(values["updated_at"], "updated_at"),
        finished_at=_optional_datetime(values["finished_at"], "finished_at"),
        profile_snapshot=_parse_snapshot(values["profile_snapshot"]),
        conversation=as_json_value(conversation_raw) if conversation_raw is not None else None,
        parent_run_id=_optional_run_id(raw_parent, "parent_run_id"),
    )


def _uuid(run_id: RunId) -> UUID:
    return UUID(str(run_id))


class PostgresRunRepository:
    """RunRepository adapter backed by the `runs` table."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def create_if_absent(self, draft: RunDraft) -> tuple[Run, bool]:
        """Insert a queued Run, or select the existing Run with the same idempotency key."""
        insert_stmt = (
            pg_insert(runs_table)
            .values(
                id=_uuid(draft.id),
                agent_id=str(draft.agent_id),
                parent_run_id=(
                    _uuid(draft.parent_run_id) if draft.parent_run_id is not None else None
                ),
                task_id=str(draft.idempotency_key),
                input=draft.input,
                status=RunStatus.QUEUED.value,
                profile_snapshot=sanitize_json_value(
                    profile_snapshot_to_json(draft.profile_snapshot)
                ),
                output=None,
                error=None,
                message_history=[],
                conversation=None,
                budget=run_budget_to_json(draft.budget),
                usage=run_usage_to_json(RunUsage(), include_started_at=True),
                created_at=draft.created_at,
                updated_at=draft.created_at,
                finished_at=None,
            )
            .on_conflict_do_nothing(index_elements=[runs_table.c.agent_id, runs_table.c.task_id])
            .returning(runs_table)
        )
        async with self._engine.begin() as connection:
            inserted = (await connection.execute(insert_stmt)).mappings().first()
            if inserted is not None:
                return _row_to_run(inserted), True
            existing_stmt = select(runs_table).where(
                runs_table.c.agent_id == str(draft.agent_id),
                runs_table.c.task_id == str(draft.idempotency_key),
            )
            existing = (await connection.execute(existing_stmt)).mappings().one_or_none()
            if existing is None:
                raise RunStateConflictError("idempotency conflict resolved to no existing Run")
            return _row_to_run(existing), False

    async def get(self, run_id: RunId) -> Run | None:
        """Fetch a Run by id."""
        stmt = select(runs_table).where(runs_table.c.id == _uuid(run_id))
        async with self._engine.connect() as connection:
            row = (await connection.execute(stmt)).mappings().one_or_none()
        return None if row is None else _row_to_run(row)

    async def get_status(self, run_id: RunId) -> RunStatus | None:
        """Fetch only the current status of a Run."""
        stmt = select(runs_table.c.status).where(runs_table.c.id == _uuid(run_id))
        async with self._engine.connect() as connection:
            value = (await connection.execute(stmt)).scalar_one_or_none()
        if not isinstance(value, str):
            return None
        return RunStatus(value)

    async def cancel_run(
        self,
        run_id: RunId,
        *,
        cancelled_at: datetime,
        audit_event: AuditEventDraft,
    ) -> Run | None:
        """Atomically cancel a non-terminal Run, close pending HITL and release Ledger Lease(s)."""
        cancellable = tuple(
            status.value for status in statuses_transitioning_to(RunStatus.CANCELLED)
        )
        cancel_stmt = (
            update(runs_table)
            .where(
                runs_table.c.id == _uuid(run_id),
                runs_table.c.status.in_(cancellable),
            )
            .values(
                status=RunStatus.CANCELLED.value,
                output=None,
                error=None,
                updated_at=cancelled_at,
                finished_at=cancelled_at,
            )
            .returning(runs_table)
        )
        close_hitl_stmt = (
            update(hitl_requests_table)
            .where(
                hitl_requests_table.c.run_id == _uuid(run_id),
                hitl_requests_table.c.status == HitlStatus.PENDING.value,
            )
            .values(
                status=HitlStatus.CANCELLED.value,
                response=None,
                decided_by=None,
                resolved_at=cancelled_at,
            )
        )
        release_leases_stmt = (
            update(tool_ledger_table)
            .where(
                tool_ledger_table.c.run_id == _uuid(run_id),
                tool_ledger_table.c.status == LedgerStatus.CLAIMED.value,
            )
            .values(owner_id=None, lease_expires_at=cancelled_at)
        )
        async with self._engine.begin() as connection:
            row = (await connection.execute(cancel_stmt)).mappings().one_or_none()
            if row is None:
                return None
            await connection.execute(close_hitl_stmt)
            await connection.execute(release_leases_stmt)
            await insert_audit_event(connection, audit_event)
        return _row_to_run(row)

    async def get_by_idempotency_key(
        self, *, agent_id: AgentId, idempotency_key: IdempotencyKey
    ) -> Run | None:
        """Fetch a Run by its agent-scoped idempotency key."""
        stmt = select(runs_table).where(
            runs_table.c.agent_id == str(agent_id),
            runs_table.c.task_id == str(idempotency_key),
        )
        async with self._engine.connect() as connection:
            row = (await connection.execute(stmt)).mappings().one_or_none()
        return None if row is None else _row_to_run(row)

    async def claim_next_queued(self, *, agent_id: AgentId) -> Run | None:
        """Atomically claim the oldest queued Run of one agent and mark it running."""
        next_queued = (
            select(runs_table.c.id)
            .where(
                runs_table.c.status == RunStatus.QUEUED.value,
                runs_table.c.agent_id == str(agent_id),
            )
            .order_by(runs_table.c.created_at, runs_table.c.id)
            .limit(1)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        stmt = (
            update(runs_table)
            .where(runs_table.c.id == next_queued)
            .values(status=RunStatus.RUNNING.value, updated_at=func.now())
            .returning(runs_table)
        )
        async with self._engine.begin() as connection:
            row = (await connection.execute(stmt)).mappings().one_or_none()
        return None if row is None else _row_to_run(row)

    async def claim_next_resumable(self, *, agent_id: AgentId, now: datetime) -> Run | None:
        """Atomically claim the oldest Run whose pending human decisions are all resolved."""
        confirmed_post_action_verification = and_(
            hitl_requests_table.c.kind == HitlKind.VERIFICATION.value,
            hitl_requests_table.c.response["confirmed"].astext == "true",
            hitl_requests_table.c.payload["reason"].astext == VerificationReason.POST_ACTION.value,
        )
        has_resolved_decision = (
            select(hitl_requests_table.c.id)
            .where(
                hitl_requests_table.c.run_id == runs_table.c.id,
                hitl_requests_table.c.status == HitlStatus.RESOLVED.value,
                or_(
                    hitl_requests_table.c.kind != HitlKind.VERIFICATION.value,
                    confirmed_post_action_verification,
                ),
            )
            .correlate(runs_table)
            .exists()
        )
        has_blocking_hitl = (
            select(hitl_requests_table.c.id)
            .where(
                hitl_requests_table.c.run_id == runs_table.c.id,
                hitl_requests_table.c.status.in_(
                    (HitlStatus.PENDING.value, HitlStatus.EXPIRED.value)
                ),
            )
            .correlate(runs_table)
            .exists()
        )
        next_resumable = (
            select(runs_table.c.id)
            .where(
                runs_table.c.status == RunStatus.WAITING_HITL.value,
                runs_table.c.agent_id == str(agent_id),
                has_resolved_decision,
                ~has_blocking_hitl,
            )
            .order_by(runs_table.c.updated_at, runs_table.c.id)
            .limit(1)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        stmt = (
            update(runs_table)
            .where(runs_table.c.id == next_resumable)
            .values(status=RunStatus.RUNNING.value, updated_at=now)
            .returning(runs_table)
        )
        async with self._engine.begin() as connection:
            row = (await connection.execute(stmt)).mappings().one_or_none()
        return None if row is None else _row_to_run(row)

    async def recover_interrupted_runs(self, *, agent_id: AgentId, updated_at: datetime) -> None:
        """Recover Runs left running by a crash: resumed -> waiting_hitl, initial -> queued."""
        resumed = (
            update(runs_table)
            .where(
                runs_table.c.agent_id == str(agent_id),
                runs_table.c.status == RunStatus.RUNNING.value,
                runs_table.c.conversation.is_not(None),
            )
            .values(status=RunStatus.WAITING_HITL.value, updated_at=updated_at)
            .returning(runs_table.c.id)
        )
        requeued = (
            update(runs_table)
            .where(
                runs_table.c.agent_id == str(agent_id),
                runs_table.c.status == RunStatus.RUNNING.value,
            )
            .values(status=RunStatus.QUEUED.value, updated_at=updated_at)
            .returning(runs_table.c.id)
        )
        async with self._engine.begin() as connection:
            await connection.execute(resumed)
            await connection.execute(requeued)

    async def list_waiting_hitl_with_expired_hitl(self) -> list[Run]:
        """Return waiting_hitl Runs that have an expired HITL request needing recovery."""
        has_expired_hitl = (
            select(hitl_requests_table.c.id)
            .where(
                hitl_requests_table.c.run_id == runs_table.c.id,
                hitl_requests_table.c.status == HitlStatus.EXPIRED.value,
            )
            .correlate(runs_table)
            .exists()
        )
        stmt = (
            select(runs_table)
            .where(
                runs_table.c.status == RunStatus.WAITING_HITL.value,
                has_expired_hitl,
            )
            .order_by(runs_table.c.updated_at, runs_table.c.id)
        )
        async with self._engine.connect() as connection:
            rows = (await connection.execute(stmt)).mappings().all()
        return [_row_to_run(row) for row in rows]

    async def update_usage(self, run_id: RunId, *, usage: RunUsage, updated_at: datetime) -> None:
        """Persist incremental usage of a running Run for live observability."""
        stmt = (
            update(runs_table)
            .where(
                runs_table.c.id == _uuid(run_id),
                runs_table.c.status == RunStatus.RUNNING.value,
            )
            .values(usage=run_usage_to_json(usage, include_started_at=True), updated_at=updated_at)
            .returning(runs_table.c.id)
        )
        async with self._engine.begin() as connection:
            row = (await connection.execute(stmt)).one_or_none()
        if row is None:
            raise RunStateConflictError(f"Run {run_id} is not running")

    async def pause_for_hitl(
        self,
        run_id: RunId,
        *,
        conversation: JsonValue,
        message_history: JsonValue,
        usage: RunUsage,
        updated_at: datetime,
    ) -> None:
        """Move a running Run to waiting_hitl and persist its deferred conversation."""
        stmt = (
            update(runs_table)
            .where(
                runs_table.c.id == _uuid(run_id),
                runs_table.c.status == RunStatus.RUNNING.value,
            )
            .values(
                status=RunStatus.WAITING_HITL.value,
                conversation=sanitize_json_value(conversation),
                message_history=sanitize_json_value(message_history),
                usage=run_usage_to_json(usage, include_started_at=True),
                updated_at=updated_at,
            )
            .returning(runs_table.c.id)
        )
        async with self._engine.begin() as connection:
            row = (await connection.execute(stmt)).one_or_none()
        if row is None:
            raise RunStateConflictError(f"Run {run_id} is not running")

    async def fail_waiting_hitl(
        self,
        run_id: RunId,
        *,
        error: RunError,
        finished_at: datetime,
    ) -> Run | None:
        """Mark a waiting_hitl Run failed (for example on HITL TTL expiry)."""
        stmt = (
            update(runs_table)
            .where(
                runs_table.c.id == _uuid(run_id),
                runs_table.c.status == RunStatus.WAITING_HITL.value,
            )
            .values(
                status=RunStatus.FAILED.value,
                output=None,
                error=_serialize_error(error),
                updated_at=finished_at,
                finished_at=finished_at,
            )
            .returning(runs_table)
        )
        async with self._engine.begin() as connection:
            row = (await connection.execute(stmt)).mappings().one_or_none()
        return None if row is None else _row_to_run(row)

    async def resolve_rejected_verification(
        self,
        hitl_id: HitlRequestId,
        *,
        response: JsonValue,
        decided_by: str | None,
        resolved_at: datetime,
        now: datetime,
        error: RunError,
        finished_at: datetime,
    ) -> HitlRequest | None:
        """Atomically resolve a pending verification as rejected and fail its waiting Run."""
        resolve_stmt = (
            update(hitl_requests_table)
            .where(
                hitl_requests_table.c.id == UUID(str(hitl_id)),
                hitl_requests_table.c.status == HitlStatus.PENDING.value,
                or_(
                    hitl_requests_table.c.expires_at.is_(None),
                    hitl_requests_table.c.expires_at > now,
                ),
            )
            .values(
                status=HitlStatus.RESOLVED.value,
                response=sanitize_json_value(response),
                decided_by=decided_by,
                resolved_at=resolved_at,
            )
            .returning(hitl_requests_table)
        )
        fail_stmt = update(runs_table)
        async with self._engine.begin() as connection:
            resolved_row = (await connection.execute(resolve_stmt)).mappings().one_or_none()
            if resolved_row is None:
                return None
            await connection.execute(
                fail_stmt.where(
                    runs_table.c.id == resolved_row["run_id"],
                    runs_table.c.status == RunStatus.WAITING_HITL.value,
                ).values(
                    status=RunStatus.FAILED.value,
                    output=None,
                    error=_serialize_error(error),
                    updated_at=finished_at,
                    finished_at=finished_at,
                )
            )
        return hitl_request_from_row(resolved_row)

    async def release_resumed(self, run_id: RunId, *, updated_at: datetime) -> None:
        """Return a resumed running Run to waiting_hitl (graceful worker shutdown)."""
        stmt = (
            update(runs_table)
            .where(
                runs_table.c.id == _uuid(run_id),
                runs_table.c.status == RunStatus.RUNNING.value,
            )
            .values(status=RunStatus.WAITING_HITL.value, updated_at=updated_at)
            .returning(runs_table.c.id)
        )
        async with self._engine.begin() as connection:
            row = (await connection.execute(stmt)).one_or_none()
        if row is None:
            raise RunStateConflictError(f"Run {run_id} is not running")

    async def complete(
        self,
        run_id: RunId,
        *,
        output: dict[str, JsonValue],
        message_history: JsonValue,
        usage: RunUsage,
        finished_at: datetime,
    ) -> None:
        """Persist a completed Run with JSON object output, message history and usage."""
        await self._finish(
            run_id,
            status=RunStatus.COMPLETED,
            output=_serialize_output(output),
            error=None,
            message_history=message_history,
            usage=usage,
            finished_at=finished_at,
        )

    async def fail(
        self,
        run_id: RunId,
        *,
        error: RunError,
        message_history: JsonValue,
        usage: RunUsage,
        finished_at: datetime,
    ) -> None:
        """Persist a failed Run with error details, message history and usage."""
        await self._finish(
            run_id,
            status=RunStatus.FAILED,
            output=None,
            error=_serialize_error(error),
            message_history=message_history,
            usage=usage,
            finished_at=finished_at,
        )

    async def budget_exceeded(
        self,
        run_id: RunId,
        *,
        output: dict[str, JsonValue] | None,
        error: RunError,
        message_history: JsonValue,
        usage: RunUsage,
        finished_at: datetime,
        audit_event: AuditEventDraft,
    ) -> None:
        """Atomically persist the budget-exceeded Run and its budget.exceeded audit event."""
        await self._finish(
            run_id,
            status=RunStatus.BUDGET_EXCEEDED,
            output=_serialize_output(output) if output is not None else None,
            error=_serialize_error(error),
            message_history=message_history,
            usage=usage,
            finished_at=finished_at,
            audit_event=audit_event,
        )

    async def requeue(self, run_id: RunId, *, updated_at: datetime) -> None:
        """Return a running Run to queued state (graceful worker shutdown)."""
        stmt = (
            update(runs_table)
            .where(
                runs_table.c.id == _uuid(run_id),
                runs_table.c.status == RunStatus.RUNNING.value,
            )
            .values(status=RunStatus.QUEUED.value, updated_at=updated_at)
            .returning(runs_table.c.id)
        )
        async with self._engine.begin() as connection:
            row = (await connection.execute(stmt)).one_or_none()
        if row is None:
            raise RunStateConflictError(f"Run {run_id} is not running")

    async def _finish(
        self,
        run_id: RunId,
        *,
        status: RunStatus,
        output: JsonValue | None,
        error: dict[str, JsonValue] | None,
        message_history: JsonValue,
        usage: RunUsage,
        finished_at: datetime,
        audit_event: AuditEventDraft | None = None,
    ) -> None:
        stmt = (
            update(runs_table)
            .where(
                runs_table.c.id == _uuid(run_id),
                runs_table.c.status == RunStatus.RUNNING.value,
            )
            .values(
                status=status.value,
                output=output,
                error=error,
                message_history=sanitize_json_value(message_history),
                usage=run_usage_to_json(usage, include_started_at=True),
                updated_at=finished_at,
                finished_at=finished_at,
            )
            .returning(runs_table.c.id)
        )
        async with self._engine.begin() as connection:
            row = (await connection.execute(stmt)).one_or_none()
            if row is None:
                raise RunStateConflictError(f"Run {run_id} is not running")
            if audit_event is not None:
                await insert_audit_event(connection, audit_event)
