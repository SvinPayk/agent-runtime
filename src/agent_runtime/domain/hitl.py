"""Domain model of durable HITL requests: kinds, statuses, transitions and default TTL."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import NewType

from agent_runtime.domain.runs import JsonValue, RunId

HitlRequestId = NewType("HitlRequestId", str)
DEFAULT_APPROVAL_TTL = timedelta(hours=24)


class HitlKind(StrEnum):
    """Why a Run is waiting for a human decision."""

    APPROVAL = "approval"
    INPUT = "input"
    VERIFICATION = "verification"


class HitlStatus(StrEnum):
    """Lifecycle status of a HITL request."""

    PENDING = "pending"
    RESOLVED = "resolved"
    EXPIRED = "expired"

    @property
    def is_terminal(self) -> bool:
        """Whether no further transition is possible from this status."""
        return self in (HitlStatus.RESOLVED, HitlStatus.EXPIRED)


_HITL_TRANSITIONS: dict[HitlStatus, frozenset[HitlStatus]] = {
    HitlStatus.PENDING: frozenset({HitlStatus.RESOLVED, HitlStatus.EXPIRED}),
    HitlStatus.RESOLVED: frozenset(),
    HitlStatus.EXPIRED: frozenset(),
}


class InvalidHitlTransitionError(ValueError):
    """Raised when a HITL request status change is not allowed."""


def can_transition_hitl(current: HitlStatus, target: HitlStatus) -> bool:
    """Return True only when the HITL lifecycle allows moving from current to target."""
    return target in _HITL_TRANSITIONS[current]


def require_hitl_transition(current: HitlStatus, target: HitlStatus) -> None:
    """Raise InvalidHitlTransitionError when the HITL status change is not allowed."""
    if not can_transition_hitl(current, target):
        raise InvalidHitlTransitionError(f"cannot move HITL request from {current} to {target}")


@dataclass(frozen=True, slots=True)
class HitlRequest:
    """Persisted HITL request as seen by the application layer."""

    id: HitlRequestId
    run_id: RunId
    kind: HitlKind
    tool_call_id: str | None
    tool_name: str | None
    payload: dict[str, JsonValue]
    status: HitlStatus
    response: JsonValue
    decided_by: str | None
    expires_at: datetime | None
    created_at: datetime
    resolved_at: datetime | None


@dataclass(frozen=True, slots=True)
class HitlDraft:
    """Fields needed to persist a newly requested pending HITL item."""

    id: HitlRequestId
    run_id: RunId
    kind: HitlKind
    tool_call_id: str | None
    tool_name: str | None
    payload: dict[str, JsonValue]
    expires_at: datetime | None
    created_at: datetime
