"""Domain model of durable HITL requests: kinds, statuses, transitions and default TTL."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import NewType

from agent_runtime.domain.json import strip_nul
from agent_runtime.domain.runs import JsonValue, RunId

HitlRequestId = NewType("HitlRequestId", str)
DEFAULT_APPROVAL_TTL = timedelta(hours=24)
HITL_METADATA_KIND_KEY = "hitl_kind"
HITL_METADATA_REQUEST_ID_KEY = "hitl_request_id"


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
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        """Whether no further transition is possible from this status."""
        return self in (HitlStatus.RESOLVED, HitlStatus.EXPIRED, HitlStatus.CANCELLED)


_HITL_TRANSITIONS: dict[HitlStatus, frozenset[HitlStatus]] = {
    HitlStatus.PENDING: frozenset({HitlStatus.RESOLVED, HitlStatus.EXPIRED, HitlStatus.CANCELLED}),
    HitlStatus.RESOLVED: frozenset(),
    HitlStatus.EXPIRED: frozenset(),
    HitlStatus.CANCELLED: frozenset(),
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


class HitlResolutionVerdict(StrEnum):
    """Pure domain decision for a one-time human resolution attempt."""

    ALLOWED = "allowed"
    UNSUPPORTED_KIND = "unsupported_kind"
    UNSUPPORTED_REQUEST = "unsupported_request"
    ALREADY_RESOLVED = "already_resolved"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class HitlDecision(StrEnum):
    """Kind-specific human decision recorded in the HITL resolved Audit event."""

    APPROVED = "approved"
    REJECTED = "rejected"
    ANSWERED = "answered"
    CONFIRMED = "confirmed"


class HitlWaitOutcome(StrEnum):
    """Outcome recorded on the hitl.wait trace span for a finished HITL wait."""

    APPROVED = "approved"
    REJECTED = "rejected"
    ANSWERED = "answered"
    CONFIRMED = "confirmed"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class VerificationReason(StrEnum):
    """Reason stored on a verification HITL request."""

    POST_ACTION = "post_action_verification"


@dataclass(frozen=True, slots=True)
class ApprovalResolution:
    """Human approve/reject decision for an approval HITL request."""

    approved: bool
    comment: str | None


@dataclass(frozen=True, slots=True)
class InputAnswer:
    """Human free-text answer for an input HITL request."""

    text: str


@dataclass(frozen=True, slots=True)
class VerificationResolution:
    """Human confirm/reject decision for a post-action verification request."""

    confirmed: bool
    comment: str | None


type HitlResolution = ApprovalResolution | InputAnswer | VerificationResolution


def is_post_action_verification(request: HitlRequest) -> bool:
    """Whether a verification request checks a completed post-action receipt."""
    return (
        request.kind is HitlKind.VERIFICATION
        and request.payload.get("reason") == VerificationReason.POST_ACTION.value
    )


def hitl_metadata(*, kind: HitlKind, request_id: HitlRequestId) -> dict[str, str]:
    """Build Pydantic AI deferred Tool metadata tagging the HITL request kind."""
    return {
        HITL_METADATA_KIND_KEY: kind.value,
        HITL_METADATA_REQUEST_ID_KEY: str(request_id),
    }


def metadata_hitl_kind(metadata: Mapping[str, object]) -> HitlKind | None:
    """Parse the HITL kind out of deferred Tool metadata, or None when absent/invalid."""
    raw = metadata.get(HITL_METADATA_KIND_KEY)
    if not isinstance(raw, str):
        return None
    try:
        return HitlKind(raw)
    except ValueError:
        return None


def is_hitl_expired(request: HitlRequest, *, now: datetime) -> bool:
    """Return True when a pending HITL request's TTL has elapsed at now."""
    return request.expires_at is not None and request.expires_at <= now


def resolution_verdict(
    request: HitlRequest,
    *,
    expected_kind: HitlKind,
    now: datetime,
) -> HitlResolutionVerdict:
    """Classify whether a HITL request can still receive the expected human resolution."""
    if request.kind is not expected_kind:
        return HitlResolutionVerdict.UNSUPPORTED_KIND
    if expected_kind is HitlKind.VERIFICATION and not is_post_action_verification(request):
        return HitlResolutionVerdict.UNSUPPORTED_REQUEST
    if request.status is HitlStatus.RESOLVED:
        return HitlResolutionVerdict.ALREADY_RESOLVED
    if request.status is HitlStatus.CANCELLED:
        return HitlResolutionVerdict.CANCELLED
    if request.status is HitlStatus.EXPIRED or is_hitl_expired(request, now=now):
        return HitlResolutionVerdict.EXPIRED
    return HitlResolutionVerdict.ALLOWED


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
