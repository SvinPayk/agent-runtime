"""Domain tests for HITL status transitions, JSON sanitization and approval TTL."""

from datetime import UTC, datetime, timedelta

import pytest

from agent_runtime.domain.hitl import (
    DEFAULT_APPROVAL_TTL,
    ApprovalResolutionVerdict,
    HitlKind,
    HitlRequest,
    HitlRequestId,
    HitlStatus,
    InvalidHitlTransitionError,
    approval_resolution_verdict,
    approval_response,
    can_transition_hitl,
    input_resolution_verdict,
    input_response,
    is_hitl_expired,
    require_hitl_transition,
    verification_resolution_verdict,
    verification_response,
)
from agent_runtime.domain.json import sanitize_json_value, strip_nul, to_json_value
from agent_runtime.domain.runs import RunId


def test_hitl_status_allows_only_pending_to_terminal_transitions() -> None:
    assert can_transition_hitl(HitlStatus.PENDING, HitlStatus.RESOLVED)
    assert can_transition_hitl(HitlStatus.PENDING, HitlStatus.EXPIRED)

    assert not HitlStatus.PENDING.is_terminal
    assert HitlStatus.RESOLVED.is_terminal
    assert HitlStatus.EXPIRED.is_terminal

    for current in (HitlStatus.RESOLVED, HitlStatus.EXPIRED):
        assert not can_transition_hitl(current, HitlStatus.PENDING)
        assert not can_transition_hitl(current, HitlStatus.RESOLVED)
        assert not can_transition_hitl(current, HitlStatus.EXPIRED)
        with pytest.raises(InvalidHitlTransitionError):
            require_hitl_transition(current, HitlStatus.PENDING)


def test_require_hitl_transition_accepts_valid_transition() -> None:
    require_hitl_transition(HitlStatus.PENDING, HitlStatus.RESOLVED)


def test_hitl_kinds_and_default_approval_ttl_are_stable() -> None:
    assert [kind.value for kind in HitlKind] == ["approval", "input", "verification"]
    assert DEFAULT_APPROVAL_TTL.total_seconds() == 24 * 60 * 60


def test_sanitize_json_value_strips_nul_recursively_in_strings_lists_and_keys() -> None:
    dirty = to_json_value(
        {
            "note\u0000key": "hello\u0000world",
            "nested": [{"text": "a\u0000b"}, "plain\u0000"],
            "number": 3,
            "nothing": None,
            "flag": True,
        }
    )

    cleaned = sanitize_json_value(dirty)

    assert cleaned == {
        "notekey": "helloworld",
        "nested": [{"text": "ab"}, "plain"],
        "number": 3,
        "nothing": None,
        "flag": True,
    }


def test_to_json_value_rejects_non_json_objects_and_accepts_nested_data() -> None:
    value = to_json_value({"args": {"entities": [{"name": "Dune", "count": 1}]}})

    assert value == {"args": {"entities": [{"name": "Dune", "count": 1}]}}
    with pytest.raises(ValueError, match="not JSON-serializable"):
        to_json_value({"bad": object()})
    with pytest.raises(ValueError, match="keys must be strings"):
        to_json_value({"bad": {1: "non-string key"}})


def test_utc_datetime_helper_is_timezone_aware() -> None:
    now = datetime.now(UTC)
    assert now.tzinfo is not None


def _request(
    *,
    kind: HitlKind = HitlKind.APPROVAL,
    status: HitlStatus = HitlStatus.PENDING,
    expires_at: datetime | None = None,
) -> HitlRequest:
    created_at = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    return HitlRequest(
        id=HitlRequestId("00000000-0000-4000-8000-000000000010"),
        run_id=RunId("00000000-0000-4000-8000-000000000020"),
        kind=kind,
        tool_call_id="call_1",
        tool_name="write_tool",
        payload={},
        status=status,
        response=None,
        decided_by=None,
        expires_at=expires_at,
        created_at=created_at,
        resolved_at=None,
    )


def test_approval_resolution_verdict_enforces_kind_status_and_ttl_rules() -> None:
    now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    not_expired = now + timedelta(seconds=1)
    expired_at = now

    assert (
        approval_resolution_verdict(_request(expires_at=not_expired), now=now)
        is ApprovalResolutionVerdict.ALLOWED
    )
    assert (
        approval_resolution_verdict(
            _request(kind=HitlKind.VERIFICATION, expires_at=not_expired), now=now
        )
        is ApprovalResolutionVerdict.UNSUPPORTED_KIND
    )
    assert (
        approval_resolution_verdict(
            _request(status=HitlStatus.RESOLVED, expires_at=not_expired), now=now
        )
        is ApprovalResolutionVerdict.ALREADY_RESOLVED
    )
    assert (
        approval_resolution_verdict(
            _request(status=HitlStatus.EXPIRED, expires_at=not_expired), now=now
        )
        is ApprovalResolutionVerdict.EXPIRED
    )
    assert (
        approval_resolution_verdict(_request(expires_at=expired_at), now=now)
        is ApprovalResolutionVerdict.EXPIRED
    )
    assert is_hitl_expired(_request(expires_at=expired_at), now=now)
    assert not is_hitl_expired(_request(expires_at=not_expired), now=now)
    assert not is_hitl_expired(_request(expires_at=None), now=now)


def test_approval_response_and_strip_nul_clean_operator_comment() -> None:
    assert strip_nul("a\x00b") == "ab"
    assert approval_response(approved=True, comment="  keep\x00 it  ") == {
        "approved": True,
        "comment": "keep it",
    }
    assert approval_response(approved=False, comment=" \x00 ") == {
        "approved": False,
        "comment": None,
    }
    assert approval_response(approved=False, comment=None) == {
        "approved": False,
        "comment": None,
    }


def test_input_and_verification_resolution_verdicts_and_responses() -> None:
    now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    expires = now + timedelta(hours=1)

    assert (
        input_resolution_verdict(_request(kind=HitlKind.INPUT, expires_at=expires), now=now)
        is ApprovalResolutionVerdict.ALLOWED
    )
    assert (
        input_resolution_verdict(_request(expires_at=expires), now=now)
        is ApprovalResolutionVerdict.UNSUPPORTED_KIND
    )
    assert (
        verification_resolution_verdict(
            _request(kind=HitlKind.VERIFICATION, expires_at=expires), now=now
        )
        is ApprovalResolutionVerdict.ALLOWED
    )
    assert (
        verification_resolution_verdict(_request(expires_at=expires), now=now)
        is ApprovalResolutionVerdict.UNSUPPORTED_KIND
    )
    assert (
        approval_resolution_verdict(_request(kind=HitlKind.INPUT, expires_at=expires), now=now)
        is ApprovalResolutionVerdict.UNSUPPORTED_KIND
    )

    assert input_response(text="  hello\x00 world  ") == {"text": "hello world"}
    assert verification_response(confirmed=True, comment="  checked\x00 ok  ") == {
        "confirmed": True,
        "comment": "checked ok",
    }
    assert verification_response(confirmed=False, comment=" \x00 ") == {
        "confirmed": False,
        "comment": None,
    }
