"""Deterministic in-memory fakes for application and API tests."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from agent_runtime.application.errors import RunStateConflictError
from agent_runtime.domain.reports import NotesReport
from agent_runtime.domain.runs import (
    IdempotencyKey,
    JsonValue,
    Run,
    RunBudget,
    RunDraft,
    RunError,
    RunId,
    RunStatus,
    RunUsage,
    parse_task,
    require_transition,
)


class FakeClock:
    """Clock that advances by a fixed tick on every read so ordering is deterministic."""

    def __init__(self, start: datetime | None = None, tick_s: float = 1.0) -> None:
        self._now = start or datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
        self._tick = timedelta(seconds=tick_s)

    def now(self) -> datetime:
        current = self._now
        self._now = self._now + self._tick
        return current


class SequentialIdGenerator:
    """Deterministic UUID-like id generator."""

    def __init__(self) -> None:
        self._counter = 0

    def new_id(self) -> str:
        self._counter += 1
        return f"00000000-0000-4000-8000-{self._counter:012d}"


class InMemoryRunRepository:
    """In-memory RunRepository fake preserving idempotency and status invariants."""

    def __init__(self, clock: FakeClock | None = None) -> None:
        self.runs_by_id: dict[str, Run] = {}
        self.runs_by_key: dict[str, str] = {}
        self._clock = clock or FakeClock()

    async def create_if_absent(self, draft: RunDraft) -> tuple[Run, bool]:
        existing_id = self.runs_by_key.get(draft.idempotency_key)
        if existing_id is not None:
            return self.runs_by_id[existing_id], False
        run = Run(
            id=draft.id,
            idempotency_key=draft.idempotency_key,
            input=draft.input,
            status=RunStatus.QUEUED,
            output=None,
            error=None,
            message_history=[],
            budget=draft.budget,
            usage=RunUsage(),
            created_at=draft.created_at,
            updated_at=draft.created_at,
            finished_at=None,
        )
        self.runs_by_id[draft.id] = run
        self.runs_by_key[draft.idempotency_key] = draft.id
        return run, True

    async def get(self, run_id: RunId) -> Run | None:
        return self.runs_by_id.get(run_id)

    async def claim_next_queued(self) -> Run | None:
        queued = sorted(
            (run for run in self.runs_by_id.values() if run.status is RunStatus.QUEUED),
            key=lambda run: (run.created_at, run.id),
        )
        if not queued:
            return None
        current = queued[0]
        require_transition(current.status, RunStatus.RUNNING)
        claimed = replace(current, status=RunStatus.RUNNING, updated_at=self._clock.now())
        self.runs_by_id[claimed.id] = claimed
        return claimed

    async def complete(
        self,
        run_id: RunId,
        *,
        output: NotesReport,
        message_history: JsonValue,
        usage: RunUsage,
        finished_at: datetime,
    ) -> None:
        current = self._require_running(run_id)
        require_transition(current.status, RunStatus.COMPLETED)
        self.runs_by_id[run_id] = replace(
            current,
            status=RunStatus.COMPLETED,
            output=output,
            error=None,
            message_history=message_history,
            usage=usage,
            updated_at=finished_at,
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
        current = self._require_running(run_id)
        require_transition(current.status, RunStatus.FAILED)
        self.runs_by_id[run_id] = replace(
            current,
            status=RunStatus.FAILED,
            output=None,
            error=error,
            message_history=message_history,
            usage=usage,
            updated_at=finished_at,
            finished_at=finished_at,
        )

    async def requeue(self, run_id: RunId, *, updated_at: datetime) -> None:
        current = self._require_running(run_id)
        require_transition(current.status, RunStatus.QUEUED)
        self.runs_by_id[run_id] = replace(current, status=RunStatus.QUEUED, updated_at=updated_at)

    def _require_running(self, run_id: RunId) -> Run:
        current = self.runs_by_id.get(run_id)
        if current is None:
            raise RunStateConflictError(f"run {run_id} was not found")
        if current.status is not RunStatus.RUNNING:
            raise RunStateConflictError(f"run {run_id} is not running ({current.status})")
        return current


def make_keyed_draft(run_id: str, key: str, task: str, clock: FakeClock) -> RunDraft:
    """Build a RunDraft for repository fakes in worker tests."""
    spec = parse_task(task=task, idempotency_key=key)
    return RunDraft(
        id=RunId(run_id),
        idempotency_key=IdempotencyKey(spec.idempotency_key),
        input=spec.task,
        budget=RunBudget(),
        created_at=clock.now(),
    )
