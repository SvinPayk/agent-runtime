"""PostgresRunRepository row mapping: legacy or unparseable snapshots are treated as absent."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from agent_runtime.domain.runs import RunId, RunStatus
from agent_runtime.infrastructure.postgres_runs import PostgresRunRepository

RUN_ID = RunId("00000000-0000-4000-8000-000000000001")

LEGACY_SNAPSHOT: dict[str, object] = {
    "agent_id": "default",
    "profile": {
        "data_id": "agent.profile.default",
        "md5": "profile-md5",
        "sha256": "profile-sha",
    },
    "prompt": {
        "key": "notes-base",
        "version": "1.0.0",
        "label": "latest",
        "md5": "prompt-md5",
        "sha256": "prompt-sha",
    },
    "skills": [],
    "instructions": "Legacy instructions without a schema.",
    "hash": "legacy-hash",
}


def _run_row(profile_snapshot: object) -> dict[str, object]:
    timestamp = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    return {
        "id": UUID(str(RUN_ID)),
        "agent_id": "default",
        "task_id": "legacy-key",
        "input": "Legacy task",
        "status": RunStatus.QUEUED.value,
        "output": None,
        "error": None,
        "message_history": [],
        "budget": {"max_steps": 5},
        "usage": {"steps": 0, "input_tokens": 0, "output_tokens": 0, "started_at": None},
        "created_at": timestamp,
        "updated_at": timestamp,
        "finished_at": None,
        "profile_snapshot": profile_snapshot,
        "conversation": None,
        "parent_run_id": None,
    }


class _FakeMappings:
    def __init__(self, row: Mapping[str, object] | None) -> None:
        self._row = row

    def one_or_none(self) -> Mapping[str, object] | None:
        return self._row


class _FakeResult:
    def __init__(self, row: Mapping[str, object] | None) -> None:
        self._row = row

    def mappings(self) -> _FakeMappings:
        return _FakeMappings(self._row)


class _FakeConnection:
    def __init__(self, row: Mapping[str, object] | None) -> None:
        self._row = row

    async def execute(self, statement: object) -> _FakeResult:
        del statement
        return _FakeResult(self._row)


class _FakeConnectContext:
    def __init__(self, row: Mapping[str, object] | None) -> None:
        self._connection = _FakeConnection(row)

    async def __aenter__(self) -> _FakeConnection:
        return self._connection

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb


class _FakeEngine:
    def __init__(self, row: Mapping[str, object] | None) -> None:
        self._row = row

    def connect(self) -> _FakeConnectContext:
        return _FakeConnectContext(self._row)


@pytest.mark.parametrize(
    "profile_snapshot",
    [
        LEGACY_SNAPSHOT,
        {"agent_id": "default", "instructions": "missing fields"},
        ["not", "a", "json", "object"],
    ],
)
async def test_get_treats_legacy_or_unparseable_snapshot_as_absent(
    profile_snapshot: object,
) -> None:
    engine = cast(AsyncEngine, cast(object, _FakeEngine(_run_row(profile_snapshot))))
    repository = PostgresRunRepository(engine)

    run = await repository.get(RUN_ID)

    assert run is not None
    assert run.status is RunStatus.QUEUED
    assert run.input == "Legacy task"
    assert run.profile_snapshot is None
    assert run.parent_run_id is None


async def test_get_falls_back_to_safe_defaults_for_malformed_budget_values() -> None:
    row = _run_row(LEGACY_SNAPSHOT)
    row["budget"] = {"max_steps": 0, "max_tokens": -5, "max_wall_clock_s": "bad"}
    engine = cast(AsyncEngine, cast(object, _FakeEngine(row)))
    repository = PostgresRunRepository(engine)

    run = await repository.get(RUN_ID)

    assert run is not None
    assert run.budget.max_steps == 20
    assert run.budget.max_tokens is None
    assert run.budget.max_wall_clock_s is None


async def test_get_maps_parent_run_id_uuid_to_run_id() -> None:
    row = _run_row(LEGACY_SNAPSHOT)
    parent_id = UUID("00000000-0000-4000-8000-0000000000aa")
    row["parent_run_id"] = parent_id
    engine = cast(AsyncEngine, cast(object, _FakeEngine(row)))
    repository = PostgresRunRepository(engine)

    run = await repository.get(RUN_ID)

    assert run is not None
    assert run.parent_run_id == RunId(str(parent_id))
