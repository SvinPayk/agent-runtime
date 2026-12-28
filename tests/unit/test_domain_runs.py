"""Domain tests for Task validation, idempotency-key rules and Run status transitions."""

import pytest

from agent_runtime.domain.runs import (
    InvalidParentRunError,
    InvalidRunTransitionError,
    InvalidTaskError,
    RunId,
    RunStatus,
    can_transition,
    parse_parent_run_id,
    parse_task,
    require_transition,
    statuses_transitioning_to,
)


def test_parse_task_trims_task_text_and_keeps_business_key() -> None:
    spec = parse_task(task="  Read the notes in /data  ", idempotency_key="notes-2026.12:run_1")

    assert spec.task == "Read the notes in /data"
    assert spec.idempotency_key == "notes-2026.12:run_1"


@pytest.mark.parametrize(
    "key",
    [
        "a",
        "notes-run-1",
        "Notes_2026.12.27:abc",
        "A" * 128,
    ],
)
def test_parse_task_accepts_business_idempotency_keys(key: str) -> None:
    spec = parse_task(task="task", idempotency_key=key)

    assert spec.idempotency_key == key


@pytest.mark.parametrize(
    "key",
    [
        "",
        "   ",
        " leading-space",
        "trailing-space ",
        "-leading-dash",
        "_leading-underscore",
        "has space",
        "has/slash",
        "ключ",
        "A" * 129,
        "bad\nnewline",
    ],
)
def test_parse_task_rejects_invalid_idempotency_keys(key: str) -> None:
    with pytest.raises(InvalidTaskError):
        parse_task(task="task", idempotency_key=key)


@pytest.mark.parametrize("task", ["", "   ", "\n\t", "x" * 10_001])
def test_parse_task_rejects_blank_or_oversized_task_text(task: str) -> None:
    with pytest.raises(InvalidTaskError):
        parse_task(task=task, idempotency_key="valid-key")


def test_parse_parent_run_id_normalizes_uuids_and_rejects_invalid_values() -> None:
    assert parse_parent_run_id("00000000-0000-4000-8000-00000000000a") == RunId(
        "00000000-0000-4000-8000-00000000000a"
    )
    assert parse_parent_run_id("00000000-0000-4000-8000-00000000000A") == RunId(
        "00000000-0000-4000-8000-00000000000a"
    )
    for invalid in ("", "   ", "not-a-uuid", "00000000-0000-4000-8000"):
        with pytest.raises(InvalidParentRunError):
            parse_parent_run_id(invalid)


def test_statuses_transitioning_to_derives_sources_from_lifecycle_rules() -> None:
    assert statuses_transitioning_to(RunStatus.CANCELLED) == frozenset(
        {RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.WAITING_HITL}
    )
    assert statuses_transitioning_to(RunStatus.RUNNING) == frozenset(
        {RunStatus.QUEUED, RunStatus.WAITING_HITL}
    )
    assert statuses_transitioning_to(RunStatus.QUEUED) == frozenset({RunStatus.RUNNING})
    for target in (
        RunStatus.COMPLETED,
        RunStatus.FAILED,
        RunStatus.BUDGET_EXCEEDED,
    ):
        assert all(can_transition(source, target) for source in statuses_transitioning_to(target))
    assert statuses_transitioning_to(RunStatus.CANCELLED) == frozenset(
        source for source in RunStatus if can_transition(source, RunStatus.CANCELLED)
    )


def test_run_status_allows_only_forward_transitions() -> None:
    assert can_transition(RunStatus.QUEUED, RunStatus.RUNNING)
    assert can_transition(RunStatus.QUEUED, RunStatus.CANCELLED)
    assert can_transition(RunStatus.RUNNING, RunStatus.QUEUED)
    assert can_transition(RunStatus.RUNNING, RunStatus.WAITING_HITL)
    assert can_transition(RunStatus.RUNNING, RunStatus.COMPLETED)
    assert can_transition(RunStatus.RUNNING, RunStatus.FAILED)
    assert can_transition(RunStatus.RUNNING, RunStatus.BUDGET_EXCEEDED)
    assert can_transition(RunStatus.RUNNING, RunStatus.CANCELLED)
    assert can_transition(RunStatus.WAITING_HITL, RunStatus.RUNNING)
    assert can_transition(RunStatus.WAITING_HITL, RunStatus.FAILED)
    assert can_transition(RunStatus.WAITING_HITL, RunStatus.CANCELLED)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (RunStatus.QUEUED, RunStatus.COMPLETED),
        (RunStatus.QUEUED, RunStatus.FAILED),
        (RunStatus.QUEUED, RunStatus.QUEUED),
        (RunStatus.COMPLETED, RunStatus.RUNNING),
        (RunStatus.COMPLETED, RunStatus.FAILED),
        (RunStatus.FAILED, RunStatus.COMPLETED),
        (RunStatus.CANCELLED, RunStatus.RUNNING),
        (RunStatus.BUDGET_EXCEEDED, RunStatus.QUEUED),
    ],
)
def test_run_status_rejects_invalid_transitions(current: RunStatus, target: RunStatus) -> None:
    assert not can_transition(current, target)
    with pytest.raises(InvalidRunTransitionError):
        require_transition(current, target)


def test_terminal_statuses_have_no_outgoing_transitions() -> None:
    for terminal in (
        RunStatus.COMPLETED,
        RunStatus.FAILED,
        RunStatus.BUDGET_EXCEEDED,
        RunStatus.CANCELLED,
    ):
        assert terminal.is_terminal
        for target in RunStatus:
            assert not can_transition(terminal, target)
    for active in (RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.WAITING_HITL):
        assert not active.is_terminal
