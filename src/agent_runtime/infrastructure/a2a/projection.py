"""Projection of persisted Runs onto A2A 1.0 Task protos (Task id == Run id)."""

from datetime import UTC, datetime

from a2a.helpers.proto_helpers import new_data_part, new_text_part
from a2a.types.a2a_pb2 import (
    Artifact,
    Message,
    Role,
    Task,
    TaskState,
)

from agent_runtime.domain.a2a import A2ATaskState, run_status_to_a2a_state
from agent_runtime.domain.runs import Run, RunStatus

OUTPUT_ARTIFACT_ID = "output"
OUTPUT_ARTIFACT_NAME = "output"

_PROTO_STATES: dict[A2ATaskState, TaskState] = {
    A2ATaskState.SUBMITTED: TaskState.TASK_STATE_SUBMITTED,
    A2ATaskState.WORKING: TaskState.TASK_STATE_WORKING,
    A2ATaskState.INPUT_REQUIRED: TaskState.TASK_STATE_INPUT_REQUIRED,
    A2ATaskState.COMPLETED: TaskState.TASK_STATE_COMPLETED,
    A2ATaskState.FAILED: TaskState.TASK_STATE_FAILED,
    A2ATaskState.CANCELED: TaskState.TASK_STATE_CANCELED,
}

_TERMINAL_PROTO_STATES = frozenset(
    {
        TaskState.TASK_STATE_COMPLETED,
        TaskState.TASK_STATE_FAILED,
        TaskState.TASK_STATE_CANCELED,
        TaskState.TASK_STATE_REJECTED,
    }
)


def proto_state_for(state: A2ATaskState) -> TaskState:
    """Map a protocol-neutral task state onto the a2a-sdk TaskState enum."""
    return _PROTO_STATES[state]


def is_terminal_proto_state(state: TaskState) -> bool:
    """Whether an a2a-sdk task state is terminal."""
    return state in _TERMINAL_PROTO_STATES


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _agent_message(run: Run, context_id: str, text: str) -> Message:
    return Message(
        message_id=f"{run.id}:status",
        task_id=str(run.id),
        context_id=context_id,
        role=Role.ROLE_AGENT,
        parts=[new_text_part(text)],
    )


def _upsert_output_artifact(task: Task, run: Run) -> None:
    if run.output is None:
        return
    artifact = Artifact(
        artifact_id=OUTPUT_ARTIFACT_ID,
        name=OUTPUT_ARTIFACT_NAME,
        description="Validated Run output",
        parts=[new_data_part(run.output, media_type="application/json")],
    )
    for index, existing in enumerate(task.artifacts):
        if existing.artifact_id == OUTPUT_ARTIFACT_ID:
            task.artifacts[index].CopyFrom(artifact)
            return
    task.artifacts.append(artifact)


def _set_status_message(task: Task, message: Message | None) -> None:
    if message is None:
        task.status.ClearField("message")
    else:
        task.status.message.CopyFrom(message)


def project_run_to_task(
    run: Run,
    *,
    existing: Task | None = None,
    context_id: str | None = None,
) -> Task:
    """Build (or reconcile) the A2A Task for a Run, preserving history/context on updates."""
    task = Task()
    if existing is not None:
        task.CopyFrom(existing)
    else:
        task.id = str(run.id)
        task.context_id = context_id or str(run.id)
    resolved_context_id = task.context_id or str(run.id)
    task.context_id = resolved_context_id

    state = run_status_to_a2a_state(run.status)
    task.status.state = proto_state_for(state)
    task.status.timestamp.FromDatetime(_aware(run.updated_at))
    task.metadata["runStatus"] = run.status.value
    task.metadata["agentId"] = str(run.agent_id)

    if run.status is RunStatus.COMPLETED:
        _set_status_message(task, None)
        _upsert_output_artifact(task, run)
    elif run.status is RunStatus.FAILED:
        failure_text = run.error.message if run.error is not None else "Run failed"
        _set_status_message(task, _agent_message(run, resolved_context_id, failure_text))
        if run.error is not None:
            task.metadata["errorCode"] = run.error.code
    elif run.status is RunStatus.BUDGET_EXCEEDED:
        _set_status_message(
            task,
            _agent_message(
                run,
                resolved_context_id,
                run.error.message if run.error else "Run budget exceeded",
            ),
        )
        task.metadata["errorCode"] = run.error.code if run.error is not None else "budget_exceeded"
    elif run.status is RunStatus.WAITING_HITL:
        _set_status_message(
            task,
            _agent_message(
                run,
                resolved_context_id,
                "Run is waiting for human input (approval required).",
            ),
        )
    elif run.status is RunStatus.CANCELLED:
        _set_status_message(
            task,
            _agent_message(run, resolved_context_id, "Run was cancelled."),
        )
    else:
        _set_status_message(task, None)
    return task
