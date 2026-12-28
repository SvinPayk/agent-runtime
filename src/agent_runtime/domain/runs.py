"""Domain model of a Run: statuses, transitions, task validation and usage values."""

import math
import re
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import NewType
from uuid import UUID

from agent_runtime.domain.agent_config import AgentId, ProfileSnapshot
from agent_runtime.domain.json import JsonValue

RunId = NewType("RunId", str)
IdempotencyKey = NewType("IdempotencyKey", str)

MAX_TASK_LENGTH = 10_000
_IDEMPOTENCY_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class RunStatus(StrEnum):
    """Lifecycle status of a Run."""

    QUEUED = "queued"
    RUNNING = "running"
    WAITING_HITL = "waiting_hitl"
    COMPLETED = "completed"
    FAILED = "failed"
    BUDGET_EXCEEDED = "budget_exceeded"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        """Whether no further transition is possible from this status."""
        return self in _TERMINAL_STATUSES


_TERMINAL_STATUSES = frozenset(
    {
        RunStatus.COMPLETED,
        RunStatus.FAILED,
        RunStatus.BUDGET_EXCEEDED,
        RunStatus.CANCELLED,
    }
)

_ALLOWED_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.QUEUED: frozenset({RunStatus.RUNNING, RunStatus.CANCELLED}),
    RunStatus.RUNNING: frozenset(
        {
            RunStatus.QUEUED,
            RunStatus.WAITING_HITL,
            RunStatus.COMPLETED,
            RunStatus.FAILED,
            RunStatus.BUDGET_EXCEEDED,
            RunStatus.CANCELLED,
        }
    ),
    RunStatus.WAITING_HITL: frozenset({RunStatus.RUNNING, RunStatus.FAILED, RunStatus.CANCELLED}),
    RunStatus.COMPLETED: frozenset(),
    RunStatus.FAILED: frozenset(),
    RunStatus.BUDGET_EXCEEDED: frozenset(),
    RunStatus.CANCELLED: frozenset(),
}


class InvalidRunTransitionError(ValueError):
    """Raised when a Run status change is not allowed by the lifecycle."""


class InvalidTaskError(ValueError):
    """Raised when a submitted Task violates the input contract."""


class InvalidBudgetError(ValueError):
    """Raised when a Run budget carries a non-positive or invalid limit."""


class InvalidParentRunError(ValueError):
    """Raised when a parent_run_id is malformed or names no existing Run."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def parse_parent_run_id(value: str) -> RunId:
    """Validate a parent Run reference UUID and normalize it to canonical form."""
    try:
        parsed = UUID(value)
    except (ValueError, AttributeError, TypeError) as exc:
        raise InvalidParentRunError("parent_run_id must be a valid UUID") from exc
    return RunId(str(parsed))


def can_transition(current: RunStatus, target: RunStatus) -> bool:
    """Return True only when the lifecycle allows moving from current to target."""
    return target in _ALLOWED_TRANSITIONS[current]


def require_transition(current: RunStatus, target: RunStatus) -> None:
    """Raise InvalidRunTransitionError when the status change is not allowed."""
    if not can_transition(current, target):
        raise InvalidRunTransitionError(f"cannot move Run from {current} to {target}")


@dataclass(frozen=True, slots=True)
class TaskSpec:
    """Validated Task input: non-blank task text and a business idempotency key."""

    task: str
    idempotency_key: IdempotencyKey


def parse_task(*, task: str, idempotency_key: str) -> TaskSpec:
    """Validate and normalize a Task submission.

    The idempotency key is a business key stored as `runs.task_id`; it is matched
    literally (no trimming) so two spellings never collide silently.
    """
    normalized_task = task.strip()
    if not normalized_task:
        raise InvalidTaskError("task must not be blank")
    if len(normalized_task) > MAX_TASK_LENGTH:
        raise InvalidTaskError(f"task must be at most {MAX_TASK_LENGTH} characters")
    if not _IDEMPOTENCY_KEY_PATTERN.fullmatch(idempotency_key):
        raise InvalidTaskError(
            "idempotency_key must be 1-128 characters of letters, digits, '.', '_', ':' or '-'"
            " and start with a letter or digit"
        )
    return TaskSpec(task=normalized_task, idempotency_key=IdempotencyKey(idempotency_key))


@dataclass(frozen=True, slots=True)
class RunBudget:
    """Limits of a single Run (stored with the Run so budgets survive restarts)."""

    max_steps: int = 20
    max_tokens: int | None = None
    max_wall_clock_s: float | None = None

    def __post_init__(self) -> None:
        if type(self.max_steps) is not int or self.max_steps < 1:
            raise InvalidBudgetError("max_steps must be an integer >= 1")
        if self.max_tokens is not None and (
            type(self.max_tokens) is not int or self.max_tokens < 1
        ):
            raise InvalidBudgetError("max_tokens must be an integer >= 1")
        if self.max_wall_clock_s is not None and (
            type(self.max_wall_clock_s) not in (int, float)
            or not math.isfinite(self.max_wall_clock_s)
            or self.max_wall_clock_s <= 0
        ):
            raise InvalidBudgetError("max_wall_clock_s must be a finite number > 0")

    def with_overrides(
        self,
        *,
        max_steps: int | None = None,
        max_tokens: int | None = None,
        max_wall_clock_s: float | None = None,
    ) -> "RunBudget":
        """Return a copy with the provided non-None limits replacing the defaults."""
        return replace(
            self,
            max_steps=self.max_steps if max_steps is None else max_steps,
            max_tokens=self.max_tokens if max_tokens is None else max_tokens,
            max_wall_clock_s=(
                self.max_wall_clock_s if max_wall_clock_s is None else max_wall_clock_s
            ),
        )


@dataclass(frozen=True, slots=True)
class RunUsage:
    """Resource usage accumulated by a Run."""

    steps: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    started_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class RunError:
    """Confirmed failure of a Run, exposed through the API."""

    code: str
    message: str


@dataclass(frozen=True, slots=True)
class RunDraft:
    """Fields needed to persist a newly submitted queued Run."""

    id: RunId
    agent_id: AgentId
    idempotency_key: IdempotencyKey
    input: str
    profile_snapshot: ProfileSnapshot
    budget: RunBudget
    created_at: datetime
    parent_run_id: RunId | None = None


@dataclass(frozen=True, slots=True)
class Run:
    """Persisted Run aggregate as seen by the application layer."""

    id: RunId
    agent_id: AgentId
    idempotency_key: IdempotencyKey
    input: str
    status: RunStatus
    output: dict[str, JsonValue] | None
    error: RunError | None
    message_history: JsonValue
    budget: RunBudget
    usage: RunUsage
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None
    profile_snapshot: ProfileSnapshot | None = None
    conversation: JsonValue | None = None
    parent_run_id: RunId | None = None
