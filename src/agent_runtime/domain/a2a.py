"""Domain vocabulary mapping A2A tasks onto Runs without importing the A2A SDK."""

import json
import re
from enum import StrEnum

from agent_runtime.domain.agent_config import AgentId, sha256_text
from agent_runtime.domain.runs import IdempotencyKey, RunId, RunStatus

MAX_DELEGATION_TASK_LENGTH = 10_000

_A2A_IDEMPOTENCY_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_DELEGATION_IDEMPOTENCY_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class A2ATaskState(StrEnum):
    """Protocol-neutral A2A 1.0 task states used by the application and domain layers."""

    SUBMITTED = "TASK_STATE_SUBMITTED"
    WORKING = "TASK_STATE_WORKING"
    INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
    COMPLETED = "TASK_STATE_COMPLETED"
    FAILED = "TASK_STATE_FAILED"
    CANCELED = "TASK_STATE_CANCELED"


class InvalidA2AMessageError(ValueError):
    """Raised when an inbound A2A message cannot be mapped onto a Run submission."""


_RUN_TO_A2A: dict[RunStatus, A2ATaskState] = {
    RunStatus.QUEUED: A2ATaskState.SUBMITTED,
    RunStatus.RUNNING: A2ATaskState.WORKING,
    RunStatus.WAITING_HITL: A2ATaskState.INPUT_REQUIRED,
    RunStatus.COMPLETED: A2ATaskState.COMPLETED,
    RunStatus.FAILED: A2ATaskState.FAILED,
    # Budgets belong to S5; a budget-exceeded Run is reported as failed with metadata.
    RunStatus.BUDGET_EXCEEDED: A2ATaskState.FAILED,
    RunStatus.CANCELLED: A2ATaskState.CANCELED,
}

_A2A_TO_RUN: dict[A2ATaskState, RunStatus] = {
    A2ATaskState.SUBMITTED: RunStatus.QUEUED,
    A2ATaskState.WORKING: RunStatus.RUNNING,
    A2ATaskState.INPUT_REQUIRED: RunStatus.WAITING_HITL,
    A2ATaskState.COMPLETED: RunStatus.COMPLETED,
    A2ATaskState.FAILED: RunStatus.FAILED,
    A2ATaskState.CANCELED: RunStatus.CANCELLED,
}

_TERMINAL_A2A_STATES = frozenset(
    {
        A2ATaskState.COMPLETED,
        A2ATaskState.FAILED,
        A2ATaskState.CANCELED,
    }
)
_OUTCOME_A2A_STATES = _TERMINAL_A2A_STATES | {A2ATaskState.INPUT_REQUIRED}


def run_status_to_a2a_state(status: RunStatus) -> A2ATaskState:
    """Project a Run lifecycle status onto the corresponding A2A 1.0 task state."""
    return _RUN_TO_A2A[status]


def a2a_state_to_run_status(state: A2ATaskState) -> RunStatus:
    """Inverse projection of the unambiguous A2A 1.0 task states onto Run statuses."""
    return _A2A_TO_RUN[state]


def is_terminal_a2a_state(state: A2ATaskState) -> bool:
    """Whether an A2A task has reached a terminal state."""
    return state in _TERMINAL_A2A_STATES


def is_task_outcome_state(state: A2ATaskState) -> bool:
    """Whether a blocking SendMessage should stop at this task state."""
    return state in _OUTCOME_A2A_STATES


def run_reaches_outcome(status: RunStatus) -> bool:
    """Whether a Run status is terminal or waiting_hitl (A2A interrupted state)."""
    return is_task_outcome_state(run_status_to_a2a_state(status))


def derive_a2a_idempotency_key(
    *, message_id: str, metadata_key: str | None = None
) -> IdempotencyKey:
    """Map an A2A messageId/idempotency metadata to a Run idempotency key.

    The metadata idempotency key wins when present; otherwise the messageId is used. Any
    value outside the Run idempotency key alphabet is hashed deterministically so repeated
    deliveries still resolve to the same Run without rejecting valid A2A message ids.
    """
    if not message_id.strip():
        raise InvalidA2AMessageError("A2A message.messageId must not be blank")
    candidate = metadata_key.strip() if metadata_key is not None else ""
    raw = candidate or message_id
    if not raw.strip():
        raise InvalidA2AMessageError("A2A idempotency metadata must not be blank")
    if _A2A_IDEMPOTENCY_KEY_PATTERN.fullmatch(raw):
        return IdempotencyKey(raw)
    return IdempotencyKey(f"a2a-{sha256_text(raw)}")


def normalize_delegation_task(task: str) -> str:
    """Trim leading/trailing whitespace of a delegated task, preserving internal formatting."""
    normalized = task.strip()
    if not normalized:
        raise ValueError("delegation task must not be blank")
    if len(normalized) > MAX_DELEGATION_TASK_LENGTH:
        raise ValueError(f"delegation task must be at most {MAX_DELEGATION_TASK_LENGTH} characters")
    return normalized


def validate_delegation_idempotency_key(value: str) -> str:
    """Validate a caller-supplied delegation idempotency key."""
    if not _DELEGATION_IDEMPOTENCY_KEY_PATTERN.fullmatch(value):
        raise ValueError(
            "idempotency_key must be 1-128 characters of letters, digits, '.', '_', ':' or '-'"
            " and start with a letter or digit"
        )
    return value


def derive_delegation_key(
    *, parent_run_id: RunId, agent_id: AgentId, idempotency_key: str
) -> IdempotencyKey:
    """Derive a deterministic A2A messageId from parent, target agent and caller key."""
    canonical = json.dumps(
        [str(parent_run_id), str(agent_id), idempotency_key],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return IdempotencyKey(f"delegate-{sha256_text(canonical)}")
