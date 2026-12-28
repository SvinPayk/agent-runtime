"""Postgres AuditRepository adapter: append-only inserts and ordered reads per Run."""

from collections.abc import Mapping
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from agent_runtime.domain.audit import AuditEvent, AuditEventDraft
from agent_runtime.domain.hitl import HitlRequestId
from agent_runtime.domain.json import sanitize_json_object
from agent_runtime.domain.runs import JsonValue, RunId
from agent_runtime.infrastructure.json_codec import as_json_value
from agent_runtime.infrastructure.postgres_tables import audit_events_table


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _optional_uuid_str(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, str):
        return value
    raise ValueError("audit_events uuid column has unexpected type")


def _parse_payload(value: object) -> dict[str, JsonValue]:
    if not isinstance(value, Mapping):
        raise ValueError("audit_events.payload must be a JSON object")
    converted = as_json_value(cast(Mapping[str, object], value))
    if not isinstance(converted, dict):
        raise ValueError("audit_events.payload must be a JSON object")
    return cast(dict[str, JsonValue], converted)


def _row_to_event(values: RowMapping) -> AuditEvent:
    event_id = values["id"]
    if not isinstance(event_id, int):
        raise ValueError("audit_events.id must be an integer")
    occurred_at = values["occurred_at"]
    if not isinstance(occurred_at, datetime):
        raise ValueError("audit_events.occurred_at must be a timestamp")
    hitl_id = _optional_uuid_str(values["hitl_request_id"])
    return AuditEvent(
        id=event_id,
        occurred_at=occurred_at,
        run_id=(
            RunId(run_id) if (run_id := _optional_uuid_str(values["run_id"])) is not None else None
        ),
        task_id=_optional_str(values["task_id"]),
        event_type=_require_str(values["event_type"], "event_type"),
        actor=_require_str(values["actor"], "actor"),
        tool_name=_optional_str(values["tool_name"]),
        hitl_request_id=HitlRequestId(hitl_id) if hitl_id is not None else None,
        payload=_parse_payload(values["payload"]),
    )


def _require_str(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"audit_events.{field} must be a string")
    return value


def _run_uuid(run_id: RunId) -> UUID:
    return UUID(str(run_id))


async def insert_audit_event(connection: AsyncConnection, draft: AuditEventDraft) -> AuditEvent:
    """Insert one Audit event on an existing transaction connection and return the stored row."""
    stmt = (
        audit_events_table.insert()
        .values(
            occurred_at=draft.occurred_at,
            run_id=_run_uuid(draft.run_id) if draft.run_id is not None else None,
            task_id=draft.task_id,
            event_type=draft.event_type,
            actor=draft.actor,
            tool_name=draft.tool_name,
            hitl_request_id=(
                UUID(str(draft.hitl_request_id)) if draft.hitl_request_id is not None else None
            ),
            payload=sanitize_json_object(draft.payload),
        )
        .returning(audit_events_table)
    )
    row = (await connection.execute(stmt)).mappings().one()
    return _row_to_event(row)


class PostgresAuditRepository:
    """Append-only AuditRepository backed by the `audit_events` table."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def append(self, draft: AuditEventDraft) -> AuditEvent:
        """Insert one Audit event with a NUL-sanitized jsonb payload and return the stored row."""
        async with self._engine.begin() as connection:
            return await insert_audit_event(connection, draft)

    async def list_for_run(self, run_id: RunId) -> list[AuditEvent]:
        """Return the audit chain of a Run ordered by append order (id ascending)."""
        stmt = (
            select(audit_events_table)
            .where(audit_events_table.c.run_id == _run_uuid(run_id))
            .order_by(audit_events_table.c.id.asc())
        )
        async with self._engine.connect() as connection:
            rows = (await connection.execute(stmt)).mappings().all()
        return [_row_to_event(row) for row in rows]
