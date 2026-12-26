"""Postgres HitlRepository adapter over the Alembic-managed `hitl_requests` table."""

from collections.abc import Mapping
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncEngine

from agent_runtime.application.errors import HitlStateConflictError
from agent_runtime.domain.hitl import (
    HitlDraft,
    HitlKind,
    HitlRequest,
    HitlRequestId,
    HitlStatus,
)
from agent_runtime.domain.json import sanitize_json_object
from agent_runtime.domain.runs import JsonValue, RunId
from agent_runtime.infrastructure.json_codec import as_json_value
from agent_runtime.infrastructure.postgres_tables import hitl_requests_table


def _require_str(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"hitl_requests.{field} must be a string")
    return value


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _require_uuid_str(value: object, field: str) -> str:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, str):
        return value
    raise ValueError(f"hitl_requests.{field} must be a uuid")


def _optional_datetime(value: object, field: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise ValueError(f"hitl_requests.{field} must be a timestamp")
    return value


def _require_datetime(value: object, field: str) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"hitl_requests.{field} must be a timestamp")
    return value


def _parse_payload(value: object) -> dict[str, JsonValue]:
    if not isinstance(value, Mapping):
        raise ValueError("hitl_requests.payload must be a JSON object")
    converted = as_json_value(cast(Mapping[str, object], value))
    if not isinstance(converted, dict):
        raise ValueError("hitl_requests.payload must be a JSON object")
    return cast(dict[str, JsonValue], converted)


def _row_to_hitl(values: RowMapping) -> HitlRequest:
    response_raw = values["response"]
    return HitlRequest(
        id=HitlRequestId(_require_uuid_str(values["id"], "id")),
        run_id=RunId(_require_uuid_str(values["run_id"], "run_id")),
        kind=HitlKind(_require_str(values["kind"], "kind")),
        tool_call_id=_optional_str(values["tool_call_id"]),
        tool_name=_optional_str(values["tool_name"]),
        payload=_parse_payload(values["payload"]),
        status=HitlStatus(_require_str(values["status"], "status")),
        response=as_json_value(response_raw) if response_raw is not None else None,
        decided_by=_optional_str(values["decided_by"]),
        expires_at=_optional_datetime(values["expires_at"], "expires_at"),
        created_at=_require_datetime(values["created_at"], "created_at"),
        resolved_at=_optional_datetime(values["resolved_at"], "resolved_at"),
    )


class PostgresHitlRepository:
    """HitlRepository adapter backed by the `hitl_requests` table."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def create_if_absent(self, draft: HitlDraft) -> tuple[HitlRequest, bool]:
        """Insert a pending HITL request, or return the existing (run, kind, tool_call_id) row."""
        insert_stmt = (
            pg_insert(hitl_requests_table)
            .values(
                id=UUID(str(draft.id)),
                run_id=UUID(str(draft.run_id)),
                kind=draft.kind.value,
                tool_call_id=draft.tool_call_id,
                tool_name=draft.tool_name,
                payload=sanitize_json_object(draft.payload),
                status=HitlStatus.PENDING.value,
                response=None,
                decided_by=None,
                expires_at=draft.expires_at,
                created_at=draft.created_at,
                resolved_at=None,
            )
            .on_conflict_do_nothing(
                index_elements=[
                    hitl_requests_table.c.run_id,
                    hitl_requests_table.c.kind,
                    hitl_requests_table.c.tool_call_id,
                ]
            )
            .returning(hitl_requests_table)
        )
        async with self._engine.begin() as connection:
            inserted = (await connection.execute(insert_stmt)).mappings().first()
            if inserted is not None:
                return _row_to_hitl(inserted), True
            existing_stmt = select(hitl_requests_table).where(
                hitl_requests_table.c.run_id == UUID(str(draft.run_id)),
                hitl_requests_table.c.kind == draft.kind.value,
                (
                    hitl_requests_table.c.tool_call_id.is_(None)
                    if draft.tool_call_id is None
                    else hitl_requests_table.c.tool_call_id == draft.tool_call_id
                ),
            )
            existing = (await connection.execute(existing_stmt)).mappings().one_or_none()
            if existing is None:
                raise HitlStateConflictError(
                    f"HITL conflict for Run {draft.run_id} resolved to no existing request"
                )
            return _row_to_hitl(existing), False

    async def list_by_status(self, status: HitlStatus) -> list[HitlRequest]:
        """Return HITL requests with the given status, oldest first."""
        stmt = (
            select(hitl_requests_table)
            .where(hitl_requests_table.c.status == status.value)
            .order_by(hitl_requests_table.c.created_at.asc(), hitl_requests_table.c.id.asc())
        )
        async with self._engine.connect() as connection:
            rows = (await connection.execute(stmt)).mappings().all()
        return [_row_to_hitl(row) for row in rows]
