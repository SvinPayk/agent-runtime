"""A2AService application behavior: idempotent Run submission and Run lifecycle waiting."""

from dataclasses import replace

import pytest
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
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.run_service import RunService
from agent_runtime.domain.agent_config import AgentId
from agent_runtime.domain.audit import AuditEventType
from agent_runtime.domain.runs import InvalidTaskError, RunId, RunStatus


class _Harness:
    def __init__(self) -> None:
        self.clock = FakeClock()
        self.repository = InMemoryRunRepository(self.clock)
        self.ids = SequentialIdGenerator()
        self.audit_repository = InMemoryAuditRepository()
        self.audit = AuditService(self.audit_repository, self.clock)
        self.hitl = HitlService(InMemoryHitlRepository(), self.clock, self.ids)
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
