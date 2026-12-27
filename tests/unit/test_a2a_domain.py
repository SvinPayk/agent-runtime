"""Pure A2A domain mapping and idempotency-key derivation tests."""

import pytest

from agent_runtime.domain.a2a import (
    A2ATaskState,
    InvalidA2AMessageError,
    a2a_state_to_run_status,
    derive_a2a_idempotency_key,
    is_task_outcome_state,
    is_terminal_a2a_state,
    run_reaches_outcome,
    run_status_to_a2a_state,
)
from agent_runtime.domain.runs import RunStatus


@pytest.mark.parametrize(
    ("run_status", "task_state"),
    [
        (RunStatus.QUEUED, A2ATaskState.SUBMITTED),
        (RunStatus.RUNNING, A2ATaskState.WORKING),
        (RunStatus.WAITING_HITL, A2ATaskState.INPUT_REQUIRED),
        (RunStatus.COMPLETED, A2ATaskState.COMPLETED),
        (RunStatus.FAILED, A2ATaskState.FAILED),
        (RunStatus.BUDGET_EXCEEDED, A2ATaskState.FAILED),
        (RunStatus.CANCELLED, A2ATaskState.CANCELED),
    ],
)
def test_run_status_maps_to_a2a_task_state(run_status: RunStatus, task_state: A2ATaskState) -> None:
    assert run_status_to_a2a_state(run_status) is task_state


@pytest.mark.parametrize(
    ("task_state", "run_status"),
    [
        (A2ATaskState.SUBMITTED, RunStatus.QUEUED),
        (A2ATaskState.WORKING, RunStatus.RUNNING),
        (A2ATaskState.INPUT_REQUIRED, RunStatus.WAITING_HITL),
        (A2ATaskState.COMPLETED, RunStatus.COMPLETED),
        (A2ATaskState.FAILED, RunStatus.FAILED),
        (A2ATaskState.CANCELED, RunStatus.CANCELLED),
    ],
)
def test_a2a_task_state_maps_back_to_run_status(
    task_state: A2ATaskState, run_status: RunStatus
) -> None:
    assert a2a_state_to_run_status(task_state) is run_status


def test_a2a_terminal_and_outcome_states_match_blocking_send_semantics() -> None:
    assert is_terminal_a2a_state(A2ATaskState.COMPLETED)
    assert is_terminal_a2a_state(A2ATaskState.FAILED)
    assert is_terminal_a2a_state(A2ATaskState.CANCELED)
    assert not is_terminal_a2a_state(A2ATaskState.INPUT_REQUIRED)
    assert is_task_outcome_state(A2ATaskState.INPUT_REQUIRED)
    assert is_task_outcome_state(A2ATaskState.COMPLETED)
    assert not is_task_outcome_state(A2ATaskState.WORKING)
    assert run_reaches_outcome(RunStatus.WAITING_HITL)
    assert run_reaches_outcome(RunStatus.COMPLETED)
    assert not run_reaches_outcome(RunStatus.RUNNING)


def test_derive_idempotency_key_prefers_metadata_and_accepts_message_id() -> None:
    assert derive_a2a_idempotency_key(message_id="msg-1") == "msg-1"
    assert (
        derive_a2a_idempotency_key(message_id="msg-1", metadata_key="business-key-1")
        == "business-key-1"
    )


def test_derive_idempotency_key_hashes_unpredictable_values_deterministically() -> None:
    first = derive_a2a_idempotency_key(message_id="message id with spaces/и кириллицу")
    second = derive_a2a_idempotency_key(message_id="message id with spaces/и кириллицу")

    assert first == second
    assert first.startswith("a2a-")
    assert len(first) <= 128


def test_derive_idempotency_key_rejects_blank_message_id() -> None:
    with pytest.raises(InvalidA2AMessageError):
        derive_a2a_idempotency_key(message_id="   ")
