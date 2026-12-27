"""A2A infrastructure adapter unit tests: Agent Card and Run -> A2A Task projection."""

from dataclasses import replace
from datetime import UTC, datetime

from a2a.helpers.proto_helpers import new_text_part
from a2a.types.a2a_pb2 import Message, Role, Task, TaskState
from google.protobuf.json_format import MessageToDict
from tests.support.fixtures import make_test_snapshot

from agent_runtime.application.ports import AgentCardProfile
from agent_runtime.domain.agent_config import AgentId
from agent_runtime.domain.runs import (
    IdempotencyKey,
    JsonValue,
    Run,
    RunBudget,
    RunError,
    RunId,
    RunStatus,
    RunUsage,
)
from agent_runtime.infrastructure.a2a.card import build_agent_card
from agent_runtime.infrastructure.a2a.projection import (
    OUTPUT_ARTIFACT_ID,
    project_run_to_task,
)


def _run(
    *,
    status: RunStatus,
    output: dict[str, JsonValue] | None = None,
    error: RunError | None = None,
) -> Run:
    now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    return Run(
        id=RunId("00000000-0000-4000-8000-000000000001"),
        agent_id=AgentId("default"),
        idempotency_key=IdempotencyKey("message-1"),
        input="do the task",
        status=status,
        output=output,
        error=error,
        message_history=[],
        budget=RunBudget(),
        usage=RunUsage(),
        created_at=now,
        updated_at=now,
        finished_at=now if status.is_terminal else None,
        profile_snapshot=make_test_snapshot(),
    )


def test_agent_card_exposes_profile_identity_and_a2a_1_0_jsonrpc_interface() -> None:
    profile = AgentCardProfile(
        agent_id=AgentId("minimal"),
        name="Minimal schema agent",
        description="MINIMAL_AGENT_CARD_DESCRIPTION",
    )

    card = build_agent_card(
        profile,
        rpc_url="http://agent-minimal:8001/a2a",
        version="0.1.0",
    )

    assert card.name == "Minimal schema agent"
    assert card.description == "MINIMAL_AGENT_CARD_DESCRIPTION"
    interface = card.supported_interfaces[0]
    assert interface.url == "http://agent-minimal:8001/a2a"
    assert interface.protocol_binding == "JSONRPC"
    assert interface.protocol_version == "1.0"
    assert card.capabilities.streaming is False
    assert card.capabilities.push_notifications is False
    assert list(card.default_input_modes) == ["text/plain"]
    assert list(card.default_output_modes) == ["application/json"]
    assert len(card.skills) == 1
    assert card.skills[0].id == "minimal"
    assert card.skills[0].name == "Minimal schema agent"


def test_agent_card_description_falls_back_to_name() -> None:
    card = build_agent_card(
        AgentCardProfile(agent_id=AgentId("default"), name="Default agent", description=""),
        rpc_url="http://agent-default:8001/a2a",
        version="0.1.0",
    )

    assert card.description == "Default agent"


def test_completed_run_projects_validated_output_as_artifact_and_preserves_history() -> None:
    run = _run(status=RunStatus.COMPLETED, output={"summary": "ok", "entities": ["Dune"]})
    existing = Task(
        id=str(run.id),
        context_id="conversation-1",
        history=[
            Message(
                message_id="message-1",
                role=Role.ROLE_USER,
                parts=[new_text_part("do the task")],
            )
        ],
    )

    task = project_run_to_task(run, existing=existing)
    again = project_run_to_task(run, existing=task)

    assert task.id == str(run.id)
    assert task.context_id == "conversation-1"
    assert task.status.state == TaskState.TASK_STATE_COMPLETED
    assert len(task.history) == 1
    assert task.metadata["runStatus"] == "completed"
    assert task.metadata["agentId"] == "default"
    assert [artifact.artifact_id for artifact in again.artifacts] == [OUTPUT_ARTIFACT_ID]
    task_json = MessageToDict(again, preserving_proto_field_name=False)
    parts = task_json["artifacts"][0]["parts"]
    assert parts[0]["data"] == {"summary": "ok", "entities": ["Dune"]}


def test_waiting_hitl_run_maps_to_input_required_task() -> None:
    task = project_run_to_task(_run(status=RunStatus.WAITING_HITL))

    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert "human input" in task.status.message.parts[0].text
    assert task.metadata["runStatus"] == "waiting_hitl"
    assert len(task.artifacts) == 0


def test_failed_run_maps_to_failed_task_with_error_metadata() -> None:
    run = _run(
        status=RunStatus.FAILED,
        error=RunError(code="invalid_output", message="Model output was invalid"),
    )

    task = project_run_to_task(run)

    assert task.status.state == TaskState.TASK_STATE_FAILED
    assert task.status.message.parts[0].text == "Model output was invalid"
    assert task.metadata["runStatus"] == "failed"
    assert task.metadata["errorCode"] == "invalid_output"


def test_budget_exceeded_run_is_failed_with_run_status_in_metadata() -> None:
    run = _run(status=RunStatus.BUDGET_EXCEEDED)

    task = project_run_to_task(run)

    assert task.status.state == TaskState.TASK_STATE_FAILED
    assert task.metadata["runStatus"] == "budget_exceeded"


def test_cancelled_and_active_runs_map_to_expected_states() -> None:
    assert (
        project_run_to_task(_run(status=RunStatus.CANCELLED)).status.state
        == TaskState.TASK_STATE_CANCELED
    )
    assert (
        project_run_to_task(_run(status=RunStatus.QUEUED)).status.state
        == TaskState.TASK_STATE_SUBMITTED
    )
    assert (
        project_run_to_task(_run(status=RunStatus.RUNNING)).status.state
        == TaskState.TASK_STATE_WORKING
    )


def test_projection_uses_run_id_as_task_id_and_default_context_id() -> None:
    run = replace(_run(status=RunStatus.QUEUED), id=RunId("00000000-0000-4000-8000-000000000009"))

    task = project_run_to_task(run)

    assert task.id == "00000000-0000-4000-8000-000000000009"
    assert task.context_id == "00000000-0000-4000-8000-000000000009"
