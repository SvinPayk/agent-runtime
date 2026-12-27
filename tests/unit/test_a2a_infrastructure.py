"""A2A infrastructure adapter unit tests: Agent Card and Run -> A2A Task projection."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from a2a.helpers.proto_helpers import new_text_part
from a2a.types.a2a_pb2 import Message, Role, Task, TaskState
from google.protobuf.json_format import MessageToDict
from tests.support.fixtures import make_test_snapshot

from agent_runtime.application.errors import AgentConfigurationError
from agent_runtime.application.ports import (
    AgentCardRecord,
    AgentProviderInfo,
    AgentRegistryMetadata,
)
from agent_runtime.domain.agent_config import AgentId
from agent_runtime.domain.json import to_json_value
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


_DEFAULT_REGISTRY_PROVIDER = AgentProviderInfo(
    name="Registry provider", url="https://registry.example"
)


def _registry_record(
    *,
    display_name: str | None = "Registry display name",
    description: str | None = "Registry description",
    icon_url: str | None = "https://registry.example/icon.png",
    provider: AgentProviderInfo | None = _DEFAULT_REGISTRY_PROVIDER,
    descriptor: object | None = None,
) -> AgentCardRecord:
    if descriptor is None:
        descriptor = {
            "name": "Descriptor name",
            "description": "Descriptor description",
            "provider": {"organization": "Descriptor provider", "url": "https://desc.example"},
            "iconUrl": "https://descriptor.example/icon.png",
            "documentationUrl": "https://docs.example/agent",
            "skills": [
                {
                    "id": "minimal",
                    "name": "Minimal answers",
                    "description": "Answer with the minimal schema.",
                    "tags": ["minimal", "schema"],
                    "examples": ["MINIMAL_OUTPUT: answer."],
                    "inputModes": ["image/png"],
                    "outputModes": ["text/html"],
                }
            ],
            "supportedInterfaces": [
                {
                    "url": "http://evil.example/a2a",
                    "protocolBinding": "GRPC",
                    "protocolVersion": "0.3",
                }
            ],
            "capabilities": {"streaming": True, "pushNotifications": True},
            "version": "9.9.9",
            "defaultInputModes": ["application/json"],
            "defaultOutputModes": ["text/plain"],
            "extraField": "ignored",
        }
    return AgentCardRecord(
        metadata=AgentRegistryMetadata(
            display_name=display_name,
            description=description,
            icon_url=icon_url,
            provider=provider,
        ),
        native_descriptor=to_json_value(descriptor),
    )


def test_agent_card_uses_registry_metadata_and_runtime_structural_fields() -> None:
    card = build_agent_card(
        _registry_record(),
        rpc_url="http://agent-minimal:8001/a2a",
        version="0.1.0",
    )

    assert card.name == "Registry display name"
    assert card.description == "Registry description"
    assert card.icon_url == "https://registry.example/icon.png"
    assert card.documentation_url == "https://docs.example/agent"
    assert card.provider.organization == "Registry provider"
    assert card.provider.url == "https://registry.example"
    assert card.version == "0.1.0"
    interface = card.supported_interfaces[0]
    assert len(card.supported_interfaces) == 1
    assert interface.url == "http://agent-minimal:8001/a2a"
    assert interface.protocol_binding == "JSONRPC"
    assert interface.protocol_version == "1.0"
    assert card.capabilities.streaming is False
    assert card.capabilities.push_notifications is False
    assert list(card.default_input_modes) == ["text/plain"]
    assert list(card.default_output_modes) == ["application/json"]
    assert len(card.skills) == 1
    skill = card.skills[0]
    assert skill.id == "minimal"
    assert skill.name == "Minimal answers"
    assert skill.description == "Answer with the minimal schema."
    assert list(skill.tags) == ["minimal", "schema"]
    assert list(skill.examples) == ["MINIMAL_OUTPUT: answer."]
    assert list(skill.input_modes) == ["text/plain"]
    assert list(skill.output_modes) == ["application/json"]


def test_agent_card_falls_back_to_descriptor_descriptive_fields() -> None:
    card = build_agent_card(
        _registry_record(
            display_name="  ",
            description="",
            icon_url=None,
            provider=None,
        ),
        rpc_url="http://agent-minimal:8001/a2a",
        version="0.1.0",
    )

    assert card.name == "Descriptor name"
    assert card.description == "Descriptor description"
    assert card.icon_url == "https://descriptor.example/icon.png"
    assert card.provider.organization == "Descriptor provider"
    assert card.provider.url == "https://desc.example"


def test_agent_card_uses_metadata_provider_atomically_without_mixing_descriptor_fields() -> None:
    name_only = build_agent_card(
        _registry_record(provider=AgentProviderInfo(name="Registry provider", url=None)),
        rpc_url="http://agent-minimal:8001/a2a",
        version="0.1.0",
    )
    assert name_only.provider.organization == "Registry provider"
    assert name_only.provider.url == ""

    url_only = build_agent_card(
        _registry_record(provider=AgentProviderInfo(name=None, url="https://registry.example")),
        rpc_url="http://agent-minimal:8001/a2a",
        version="0.1.0",
    )
    assert url_only.provider.organization == ""
    assert url_only.provider.url == "https://registry.example"


def test_agent_card_falls_back_to_descriptor_provider_when_metadata_provider_is_blank() -> None:
    card = build_agent_card(
        _registry_record(provider=AgentProviderInfo(name="  ", url="")),
        rpc_url="http://agent-minimal:8001/a2a",
        version="0.1.0",
    )

    assert card.provider.organization == "Descriptor provider"
    assert card.provider.url == "https://desc.example"


def test_agent_card_accepts_metadata_name_and_description_without_descriptor_copies() -> None:
    card = build_agent_card(
        _registry_record(
            descriptor={
                "skills": [
                    {
                        "id": "skill-1",
                        "name": "Skill one",
                        "description": "Does one thing.",
                    }
                ]
            }
        ),
        rpc_url="http://agent-minimal:8001/a2a",
        version="0.1.0",
    )

    assert card.name == "Registry display name"
    assert card.description == "Registry description"
    assert card.skills[0].id == "skill-1"
    assert list(card.skills[0].tags) == []
    assert list(card.skills[0].examples) == []
    assert card.documentation_url == ""


@pytest.mark.parametrize(
    "descriptor",
    [
        "not-an-object",
        ["not", "an", "object"],
        {},
        {"name": "Only name"},
        {
            "name": "Agent",
            "description": "Description",
            "skills": [],
        },
        {
            "name": "Agent",
            "description": "Description",
            "skills": [{"id": "", "name": "Skill", "description": "Does."}],
        },
        {
            "name": "Agent",
            "description": "Description",
            "skills": [{"id": "s", "name": "Skill"}],
        },
        {
            "name": "Agent",
            "description": "Description",
            "skills": "not-a-list",
        },
        {
            "name": "Agent",
            "description": "Description",
            "skills": [{"id": "s", "name": "Skill", "description": "Does.", "tags": "x"}],
        },
        {
            "name": "Agent",
            "description": "Description",
            "skills": [{"id": "s", "name": "Skill", "description": "Does."}],
            "iconUrl": 123,
        },
        {
            "name": "Agent",
            "description": "Description",
            "skills": [{"id": "s", "name": "Skill", "description": "Does."}],
            "provider": "Acme",
        },
    ],
)
def test_agent_card_rejects_invalid_or_incomplete_native_descriptor(descriptor: object) -> None:
    record = _registry_record(
        display_name="",
        description="",
        icon_url=None,
        provider=None,
        descriptor=descriptor,
    )

    with pytest.raises(AgentConfigurationError) as exc_info:
        build_agent_card(record, rpc_url="http://agent-minimal:8001/a2a", version="0.1.0")

    assert exc_info.value.code == "agent_card_invalid"


def test_agent_card_rejects_missing_description_even_when_name_is_present() -> None:
    record = _registry_record(
        description="",
        descriptor={
            "name": "Agent",
            "description": " ",
            "skills": [{"id": "s", "name": "Skill", "description": "Does."}],
        },
    )

    with pytest.raises(AgentConfigurationError) as exc_info:
        build_agent_card(record, rpc_url="http://agent-minimal:8001/a2a", version="0.1.0")

    assert exc_info.value.code == "agent_card_invalid"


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
