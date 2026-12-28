"""A2AService application behavior: idempotent Run submission and Run lifecycle waiting."""

from dataclasses import replace

import pytest
from a2a.server.context import ServerCallContext
from a2a.types.a2a_pb2 import Message, Part, Role, SendMessageRequest
from a2a.utils.errors import InvalidParamsError
from tests.support.fakes import (
    FakeClock,
    InMemoryAuditRepository,
    InMemoryHitlRepository,
    InMemoryRunRepository,
    SequentialIdGenerator,
    make_test_config_source,
    make_test_resolver,
)

from agent_runtime.application.a2a import A2AService
from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import RunNotCancellableError, RunNotFoundError
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.run_service import RunService
from agent_runtime.domain.agent_config import AgentId
from agent_runtime.domain.audit import AuditEventType
from agent_runtime.domain.runs import (
    InvalidParentRunError,
    InvalidTaskError,
    RunId,
    RunStatus,
)
from agent_runtime.infrastructure.a2a.handler import RunBackedRequestContextBuilder


class _Harness:
    def __init__(self) -> None:
        self.clock = FakeClock()
        self.audit_repository = InMemoryAuditRepository()
        self.repository = InMemoryRunRepository(self.clock, audit_repository=self.audit_repository)
        self.ids = SequentialIdGenerator()
        self.audit = AuditService(self.audit_repository, self.clock)
        self.hitl = HitlService(
            InMemoryHitlRepository(),
            self.clock,
            self.ids,
            audit=self.audit,
            runs=self.repository,
        )
        self.config_source = make_test_config_source()
        self.run_service = RunService(
            self.repository,
            self.clock,
            self.ids,
            self.audit,
            self.config_source,
            make_test_resolver(self.config_source),
            AgentId("default"),
        )
        self.service = A2AService(
            run_service=self.run_service,
            repository=self.repository,
            poll_interval_s=0.0,
        )


async def test_submit_message_creates_idempotent_run_keyed_by_message_id() -> None:
    harness = _Harness()

    first = await harness.service.submit_message(
        AgentId("default"),
        message_id="a2a-message-1",
        text="  Read the notes  ",
    )
    replay = await harness.service.submit_message(
        AgentId("default"),
        message_id="a2a-message-1",
        text="Read the notes",
    )
    found = await harness.service.find_message_run(AgentId("default"), message_id="a2a-message-1")

    assert first.created is True
    assert replay.created is False
    assert replay.run.id == first.run.id
    assert found is not None
    assert found.id == first.run.id
    assert first.run.idempotency_key == "a2a-message-1"
    assert first.run.input == "Read the notes"
    assert first.run.agent_id == "default"
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.RUN_CREATED
    ]


async def test_metadata_idempotency_key_wins_over_message_id() -> None:
    harness = _Harness()

    first = await harness.service.submit_message(
        AgentId("default"),
        message_id="message-a",
        metadata_key="business-key-1",
        text="Task one",
    )
    found = await harness.service.find_message_run(
        AgentId("default"), message_id="message-b", metadata_key="business-key-1"
    )

    assert found is not None
    assert found.id == first.run.id
    assert first.run.idempotency_key == "business-key-1"


async def test_submit_message_rejects_blank_text_without_creating_run() -> None:
    harness = _Harness()

    with pytest.raises(InvalidTaskError, match="blank"):
        await harness.service.submit_message(AgentId("default"), message_id="message-1", text="   ")

    assert harness.repository.runs_by_id == {}


async def test_submit_message_links_child_run_to_existing_parent_run() -> None:
    harness = _Harness()
    parent = await harness.run_service.submit(
        task="Parent task", idempotency_key="parent-key", agent_id="default"
    )

    child = await harness.service.submit_message(
        AgentId("default"),
        message_id="child-message-1",
        text="Delegated task",
        parent_run_id=str(parent.run.id),
    )
    replay = await harness.service.submit_message(
        AgentId("default"),
        message_id="child-message-1",
        text="Delegated task",
        parent_run_id=str(parent.run.id),
    )

    assert child.created is True
    assert child.run.parent_run_id == parent.run.id
    assert replay.created is False
    assert replay.run.id == child.run.id
    created_events = [
        event
        for event in harness.audit_repository.events
        if event.event_type is AuditEventType.RUN_CREATED
    ]
    assert len(created_events) == 2
    assert created_events[1].payload["parent_run_id"] == parent.run.id


async def test_submit_message_rejects_invalid_or_missing_parent_run() -> None:
    harness = _Harness()

    with pytest.raises(InvalidParentRunError):
        await harness.service.submit_message(
            AgentId("default"),
            message_id="child-bad-parent",
            text="Delegated task",
            parent_run_id="not-a-uuid",
        )
    with pytest.raises(InvalidParentRunError):
        await harness.service.submit_message(
            AgentId("default"),
            message_id="child-missing-parent",
            text="Delegated task",
            parent_run_id="00000000-0000-4000-8000-999999999999",
        )

    assert harness.repository.runs_by_id == {}


def _send_request(message_id: str, text: str, metadata: dict[str, str]) -> SendMessageRequest:
    message = Message(
        message_id=message_id,
        role=Role.ROLE_USER,
        parts=[Part(text=text)],
    )
    message.metadata.update(metadata)
    return SendMessageRequest(message=message)


async def test_request_context_builder_extracts_parent_run_id_metadata() -> None:
    harness = _Harness()
    parent = await harness.run_service.submit(
        task="Parent task", idempotency_key="parent-key", agent_id="default"
    )
    builder = RunBackedRequestContextBuilder(service=harness.service, agent_id=AgentId("default"))
    request = _send_request(
        "child-message-1", "Delegated task", {"parentRunId": str(parent.run.id)}
    )

    context = await builder.build(ServerCallContext(), params=request)

    child = harness.repository.runs_by_id[RunId(context.task_id or "")]
    assert child.parent_run_id == parent.run.id
    assert child.idempotency_key == "child-message-1"


async def test_cancel_task_cancels_run_and_rejects_foreign_or_terminal_tasks() -> None:
    harness = _Harness()
    submitted = await harness.run_service.submit(
        task="Read notes", idempotency_key="a2a-cancel-key", agent_id="default"
    )
    run_id = submitted.run.id

    cancelled = await harness.service.cancel_task(AgentId("default"), str(run_id))

    assert cancelled.status is RunStatus.CANCELLED
    assert harness.repository.runs_by_id[run_id].status is RunStatus.CANCELLED
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.RUN_CREATED,
        AuditEventType.RUN_CANCELLED,
    ]
    with pytest.raises(RunNotFoundError):
        await harness.service.cancel_task(AgentId("other-agent"), str(run_id))
    with pytest.raises(RunNotCancellableError):
        await harness.service.cancel_task(AgentId("default"), str(run_id))


async def test_request_context_builder_maps_invalid_parent_run_to_invalid_params() -> None:
    harness = _Harness()
    builder = RunBackedRequestContextBuilder(service=harness.service, agent_id=AgentId("default"))
    request = _send_request("child-message-bad", "Delegated task", {"parent_run_id": "not-a-uuid"})

    with pytest.raises(InvalidParamsError, match="parent_run_id"):
        await builder.build(ServerCallContext(), params=request)


async def test_wait_for_outcome_stops_on_waiting_hitl_run() -> None:
    harness = _Harness()
    submitted = await harness.service.submit_message(
        AgentId("default"), message_id="message-hitl", text="write to memory"
    )
    run = harness.repository.runs_by_id[submitted.run.id]
    harness.repository.runs_by_id[run.id] = replace(run, status=RunStatus.WAITING_HITL)

    outcome = await harness.service.wait_for_outcome(run.id)

    assert outcome.status is RunStatus.WAITING_HITL


async def test_get_task_run_rejects_unknown_ids_and_foreign_agents() -> None:
    harness = _Harness()
    submitted = await harness.service.submit_message(
        AgentId("default"), message_id="message-1", text="task"
    )
    run = harness.repository.runs_by_id[submitted.run.id]
    harness.repository.runs_by_id[run.id] = replace(run, agent_id=AgentId("other"))

    assert await harness.service.get_task_run(AgentId("default"), "not-a-uuid") is None
    assert await harness.service.get_task_run(AgentId("default"), str(run.id)) is None
    assert await harness.service.get_task_run(AgentId("other"), str(run.id)) is not None


async def test_wait_for_outcome_returns_terminal_run_immediately() -> None:
    harness = _Harness()
    submitted = await harness.service.submit_message(
        AgentId("default"), message_id="message-2", text="task"
    )
    run = harness.repository.runs_by_id[submitted.run.id]
    harness.repository.runs_by_id[run.id] = replace(run, status=RunStatus.COMPLETED)

    outcome = await harness.service.wait_for_outcome(RunId(str(run.id)))

    assert outcome.status is RunStatus.COMPLETED
