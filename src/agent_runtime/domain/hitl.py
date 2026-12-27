"""Domain model of durable HITL requests: kinds, statuses, transitions and default TTL."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import NewType

from agent_runtime.domain.json import strip_nul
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


class ApprovalResolutionVerdict(StrEnum):
    """Pure domain decision for a one-time approval resolution attempt."""

    ALLOWED = "allowed"
    UNSUPPORTED_KIND = "unsupported_kind"
    ALREADY_RESOLVED = "already_resolved"
    EXPIRED = "expired"


def is_hitl_expired(request: HitlRequest, *, now: datetime) -> bool:
    """Return True when a pending HITL request's TTL has elapsed at now."""
    return request.expires_at is not None and request.expires_at <= now


def _resolution_verdict(
    request: HitlRequest,
    *,
    expected_kind: HitlKind,
    now: datetime,
) -> ApprovalResolutionVerdict:
    if request.kind is not expected_kind:
        return ApprovalResolutionVerdict.UNSUPPORTED_KIND
    if request.status is HitlStatus.RESOLVED:
        return ApprovalResolutionVerdict.ALREADY_RESOLVED
    if request.status is HitlStatus.EXPIRED or is_hitl_expired(request, now=now):
        return ApprovalResolutionVerdict.EXPIRED
    return ApprovalResolutionVerdict.ALLOWED


def approval_resolution_verdict(
    request: HitlRequest, *, now: datetime
) -> ApprovalResolutionVerdict:
    """Classify whether a HITL request can still receive an approval decision."""
    return _resolution_verdict(request, expected_kind=HitlKind.APPROVAL, now=now)


def input_resolution_verdict(request: HitlRequest, *, now: datetime) -> ApprovalResolutionVerdict:
    """Classify whether a HITL question request can still receive a human answer."""
    return _resolution_verdict(request, expected_kind=HitlKind.INPUT, now=now)


def verification_resolution_verdict(
    request: HitlRequest, *, now: datetime
) -> ApprovalResolutionVerdict:
    """Classify whether a HITL verification request can still be confirmed or rejected."""
    return _resolution_verdict(request, expected_kind=HitlKind.VERIFICATION, now=now)


def clean_approval_comment(comment: str | None) -> str | None:
    """Normalize an operator comment for durable storage: NUL-free, trimmed, blank as None."""
    if comment is None:
        return None
    cleaned = strip_nul(comment).strip()
    return cleaned or None


def clean_input_text(text: str) -> str:
    """Normalize a human answer for durable storage: NUL-free and trimmed."""
    return strip_nul(text).strip()


def approval_response(*, approved: bool, comment: str | None) -> dict[str, JsonValue]:
    """Build the stored response object of one approval decision."""
    return {"approved": approved, "comment": clean_approval_comment(comment)}


def input_response(*, text: str) -> dict[str, JsonValue]:
    """Build the stored response object of one human answer to an input request."""
    return {"text": clean_input_text(text)}


def verification_response(*, confirmed: bool, comment: str | None) -> dict[str, JsonValue]:
    """Build the stored response object of one post-action verification decision."""
    return {"confirmed": confirmed, "comment": clean_approval_comment(comment)}
