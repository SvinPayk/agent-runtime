"""Pure Ledger domain rules: canonical JSON, idempotency keys and statuses."""

import pytest

from agent_runtime.domain.ledger import (
    LedgerStatus,
    VerificationOutcome,
    VerificationResult,
    canonical_json,
    classify_presence,
    compute_args_hash,
    compute_idempotency_key,
)

# Independently computed known-good SHA-256 of the canonical JSON below:
# {"args":{"a":1,"b":2},"task_id":"task-1","tool_name":"write_tool"}
KNOWN_KEY = "a973fe42ac27ff091ff087c519b13abcd12df3ad7b5228f29f5d3c0712ac50e2"
# SHA-256 of canonical JSON with NUL-escaped and UTF-8 Cyrillic args for task-1/write_tool:
# {"args":{"note":"a\u0000b","text":"привет"},"task_id":"task-1","tool_name":"write_tool"}
KNOWN_NUL_UNICODE_KEY = "010fdd79faa7a6217eb17ad7ec8964a9a7ff2c7e2041d9ffb99f62ab94c467b3"


def test_ledger_statuses_match_sql_contract() -> None:
    assert [status.value for status in LedgerStatus] == [
        "claimed",
        "completed",
        "failed",
        "uncertain",
    ]


def test_canonical_json_sorts_keys_uses_compact_separators_and_utf8() -> None:
    assert canonical_json({"b": 2, "a": 1}) == '{"a":1,"b":2}'
    assert canonical_json({"z": {"b": [True, None, 1.5], "a": "é"}}) == (
        '{"z":{"a":"é","b":[true,null,1.5]}}'
    )
    assert canonical_json({"b": 1, "a": 2}) == canonical_json({"a": 2, "b": 1})
    assert canonical_json({"text": "привет"}) == '{"text":"привет"}'
    assert canonical_json(["a", {"d": 4, "c": 3}]) == '["a",{"c":3,"d":4}]'


def test_canonical_json_escapes_nul_character() -> None:
    assert canonical_json({"text": "a\x00b"}) == '{"text":"a\\u0000b"}'
    assert canonical_json(["x\x00y"]) == '["x\\u0000y"]'


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_canonical_json_rejects_non_finite_numbers(value: float) -> None:
    with pytest.raises(ValueError, match="Out of range float"):
        canonical_json({"value": value})
    with pytest.raises(ValueError, match="Out of range float"):
        canonical_json([value])


def test_canonical_json_rejects_non_json_and_non_string_keys() -> None:
    with pytest.raises(ValueError, match="not JSON-serializable"):
        canonical_json({"value": object()})
    with pytest.raises(ValueError, match="keys must be strings"):
        canonical_json({1: "one"})
    with pytest.raises(ValueError, match="not JSON-serializable"):
        canonical_json({"tuple": (1, 2)})


def test_compute_idempotency_key_matches_known_literal() -> None:
    key = compute_idempotency_key(task_id="task-1", tool_name="write_tool", args={"b": 2, "a": 1})

    assert key == KNOWN_KEY


def test_compute_idempotency_key_escapes_nul_and_preserves_utf8() -> None:
    key = compute_idempotency_key(
        task_id="task-1",
        tool_name="write_tool",
        args={"note": "a\x00b", "text": "привет"},
    )

    assert key == KNOWN_NUL_UNICODE_KEY
    assert canonical_json({"note": "a\x00b", "text": "привет"}) == (
        '{"note":"a\\u0000b","text":"привет"}'
    )


def test_compute_idempotency_key_is_order_independent_but_changes_with_inputs() -> None:
    base = compute_idempotency_key(
        task_id="task-1", tool_name="write_tool", args={"a": 1, "b": {"x": 2, "y": 3}}
    )
    reordered = compute_idempotency_key(
        task_id="task-1", tool_name="write_tool", args={"b": {"y": 3, "x": 2}, "a": 1}
    )

    assert base == reordered
    assert len(base) == 64
    assert base != compute_idempotency_key(
        task_id="task-2", tool_name="write_tool", args={"a": 1, "b": {"x": 2, "y": 3}}
    )
    assert base != compute_idempotency_key(
        task_id="task-1", tool_name="other_tool", args={"a": 1, "b": {"x": 2, "y": 3}}
    )
    assert base != compute_idempotency_key(
        task_id="task-1", tool_name="write_tool", args={"a": 1, "b": {"x": 2, "y": 4}}
    )


def test_compute_idempotency_key_requires_task_id_and_has_no_run_id_parameter() -> None:
    key = compute_idempotency_key(task_id="task-1", tool_name="write_tool", args={})

    assert key == compute_idempotency_key(task_id="task-1", tool_name="write_tool", args={})
    with pytest.raises(TypeError):
        compute_idempotency_key(
            task_id="task-1",
            tool_name="write_tool",
            args={},
            run_id="run-1",  # pyright: ignore[reportCallIssue]
        )


def test_compute_args_hash_is_sha256_of_canonical_args() -> None:
    assert compute_args_hash({"b": 2, "a": 1}) == compute_args_hash({"a": 1, "b": 2})
    assert len(compute_args_hash({"a": 1})) == 64
    assert compute_args_hash({"a": 1}) != compute_args_hash({"a": 2})


def test_verification_outcomes_are_stable_and_result_carries_optional_read_back() -> None:
    assert [outcome.value for outcome in VerificationOutcome] == [
        "applied",
        "not_applied",
        "unknown",
    ]
    applied = VerificationResult(outcome=VerificationOutcome.APPLIED, result={"entities": []})
    assert applied.outcome is VerificationOutcome.APPLIED
    assert applied.result == {"entities": []}
    assert VerificationResult(outcome=VerificationOutcome.UNKNOWN).result is None


def test_classify_presence_distinguishes_applied_not_applied_and_ambiguous() -> None:
    assert classify_presence(expected=2, present=2) is VerificationOutcome.APPLIED
    assert classify_presence(expected=2, present=0) is VerificationOutcome.NOT_APPLIED
    assert classify_presence(expected=2, present=1) is VerificationOutcome.UNKNOWN
    assert classify_presence(expected=0, present=0) is VerificationOutcome.UNKNOWN
    assert classify_presence(expected=2, present=-1) is VerificationOutcome.UNKNOWN
