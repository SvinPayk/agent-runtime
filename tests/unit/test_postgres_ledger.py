"""PostgresLedgerRepository row mapping: statuses (including uncertain) and JSON values."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncEngine

from agent_runtime.domain.ledger import ArgsHash, LedgerKey, LedgerStatus
from agent_runtime.domain.runs import RunId
from agent_runtime.infrastructure.postgres_ledger import PostgresLedgerRepository

RUN_ID = RunId("00000000-0000-4000-8000-000000000001")
KEY = LedgerKey("a" * 64)
ARGS_HASH = ArgsHash("b" * 64)
TIMESTAMP = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)


def _ledger_row() -> dict[str, object]:
    return {
        "idempotency_key": KEY,
        "run_id": UUID(str(RUN_ID)),
        "task_id": "task-1",
        "tool_name": "write_tool",
        "args_hash": ARGS_HASH,
        "status": "uncertain",
        "owner_id": None,
        "attempt": 2,
        "lease_expires_at": None,
        "result": None,
        "error": {"code": "verification_unknown"},
        "claimed_at": TIMESTAMP,
        "completed_at": TIMESTAMP,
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


async def test_get_maps_uncertain_status_and_json_columns() -> None:
    engine = cast(AsyncEngine, cast(object, _FakeEngine(_ledger_row())))
    repository = PostgresLedgerRepository(engine)

    entry = await repository.get(KEY)

    assert entry is not None
    assert entry.idempotency_key == KEY
    assert entry.run_id == RUN_ID
    assert entry.task_id == "task-1"
    assert entry.tool_name == "write_tool"
    assert entry.args_hash == ARGS_HASH
    assert entry.status is LedgerStatus.UNCERTAIN
    assert entry.owner_id is None
    assert entry.attempt == 2
    assert entry.lease_expires_at is None
    assert entry.result is None
    assert entry.error == {"code": "verification_unknown"}
    assert entry.claimed_at == TIMESTAMP
    assert entry.completed_at == TIMESTAMP


async def test_get_returns_none_when_row_is_absent() -> None:
    engine = cast(AsyncEngine, cast(object, _FakeEngine(None)))
    repository = PostgresLedgerRepository(engine)

    assert await repository.get(KEY) is None
