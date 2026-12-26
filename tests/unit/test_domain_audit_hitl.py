"""Domain tests for HITL status transitions, JSON sanitization and approval TTL."""

from datetime import UTC, datetime

import pytest

from agent_runtime.domain.hitl import (
    DEFAULT_APPROVAL_TTL,
    HitlKind,
    HitlStatus,
    InvalidHitlTransitionError,
    can_transition_hitl,
    require_hitl_transition,
)
from agent_runtime.domain.json import sanitize_json_value, to_json_value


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
