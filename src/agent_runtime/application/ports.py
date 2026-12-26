"""Ports (Protocols) that infrastructure adapters implement for the application layer."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from agent_runtime.domain.reports import NotesReport
from agent_runtime.domain.runs import (
    IdempotencyKey,
    JsonValue,
    Run,
    RunBudget,
    RunDraft,
    RunError,
    RunId,
    RunUsage,
)


class DependencyProbe(Protocol):
    """Checks whether a single runtime dependency is currently reachable and usable."""

    async def check(self) -> bool:
        """Return True when the dependency is available."""
        ...


class ReadinessProbe(Protocol):
    """Reports readiness of every runtime dependency as named checks."""

    async def check(self) -> dict[str, bool]:
        """Return a mapping of dependency name to availability."""
        ...


class Clock(Protocol):
    """Source of the current time."""

    def now(self) -> datetime:
        """Return the current timezone-aware UTC timestamp."""
        ...


class IdGenerator(Protocol):
    """Generator of unique identifiers for Runs."""

    def new_id(self) -> str:
        """Return a new unique identifier."""
        ...


@dataclass(frozen=True, slots=True)
class AgentTask:
    """Task handed to the agent runner for one Run."""

    run_id: RunId
    idempotency_key: IdempotencyKey
    input: str
    budget: RunBudget


@dataclass(frozen=True, slots=True)
class AgentOutcome:
    """Successful typed result of the agent run."""

    output: NotesReport
    message_history: JsonValue
    usage: RunUsage


class AgentRunner(Protocol):
    """Executes the agent loop for one Run and returns a validated NotesReport."""

    async def run(self, task: AgentTask) -> AgentOutcome:
        """Run the agent; raise AgentExecutionError for confirmed failures."""
        ...


class RunRepository(Protocol):
    """Persistence port for Runs."""

    async def create_if_absent(self, draft: RunDraft) -> tuple[Run, bool]:
        """Insert a queued Run unless its idempotency key exists; return (Run, created)."""
        ...

    async def get(self, run_id: RunId) -> Run | None:
        """Fetch a Run by id, or None when it does not exist."""
        ...

    async def claim_next_queued(self) -> Run | None:
        """Atomically move the oldest queued Run to running and return it."""
        ...

    async def complete(
        self,
        run_id: RunId,
        *,
        output: NotesReport,
        message_history: JsonValue,
        usage: RunUsage,
        finished_at: datetime,
    ) -> None:
        """Mark a running Run completed with its typed output, history and usage."""
        ...

    async def fail(
        self,
        run_id: RunId,
        *,
        error: RunError,
        message_history: JsonValue,
        usage: RunUsage,
        finished_at: datetime,
    ) -> None:
        """Mark a running Run failed with an error, history and usage."""
        ...

    async def requeue(self, run_id: RunId, *, updated_at: datetime) -> None:
        """Return a running Run to the queue (graceful worker shutdown)."""
        ...
