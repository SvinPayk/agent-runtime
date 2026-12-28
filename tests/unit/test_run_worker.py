"""Behavior tests for RunWorker over in-memory repository and scripted runner fakes."""

import asyncio
import contextlib
import logging
from dataclasses import replace
from datetime import timedelta

import pytest
from tests.support.fakes import (
    FakeClock,
    FakeConfigSource,
    InMemoryAuditRepository,
    InMemoryHitlRepository,
    InMemoryRunRepository,
    SequentialIdGenerator,
    make_hitl_service,
    make_keyed_draft,
)
from tests.support.fixtures import (
    TEST_AGENT_ID,
    TEST_COMPOSED_INSTRUCTIONS,
    TEST_OUTPUT_SCHEMA,
)

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import AgentExecutionError
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ports import (
    AgentBudgetExceededOutcome,
    AgentOutcome,
    AgentPausedOutcome,
    AgentResult,
    AgentResume,
    AgentRunner,
    AgentTask,
    DeferredApproval,
    DeferredCallDecision,
    DeferredDecision,
)
from agent_runtime.application.run_worker import RunWorker
from agent_runtime.domain.agent_config import AgentId
from agent_runtime.domain.audit import AuditEvent, AuditEventDraft, AuditEventType
from agent_runtime.domain.budgets import BudgetLimit, RunBudget, RunUsage
from agent_runtime.domain.hitl import HitlKind, HitlStatus
from agent_runtime.domain.ledger import LedgerKey, VerificationOutcome, VerificationResult
from agent_runtime.domain.runs import JsonValue, RunError, RunId, RunStatus

VALID_REPORT: dict[str, JsonValue] = {
    "summary": "Notes cover books.",
    "entities": ["Dune"],
    "observations": ["Dune is a novel by Frank Herbert."],
    "sources": [{"file": "/data/books.md", "quote": "Dune by Frank Herbert."}],
}


class ScriptedRunner:
    """AgentRunner fake returning a configured outcome or raising a configured error."""

    def __init__(
        self,
        *,
        outcome: AgentResult | None = None,
        resume_outcome: AgentResult | None = None,
        error: Exception | None = None,
        resume_error: Exception | None = None,
        block: asyncio.Event | None = None,
    ) -> None:
        self.outcome = outcome
        self.resume_outcome = resume_outcome
        self.error = error
        self.resume_error = resume_error
        self.block = block
        self.tasks: list[AgentTask] = []
        self.resumes: list[tuple[AgentTask, AgentResume]] = []
        self.started = asyncio.Event()
        self.cancelled = False

    async def run(self, task: AgentTask) -> AgentResult:
        self.tasks.append(task)
        self.started.set()
        try:
            if self.block is not None:
                await self.block.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.error is not None:
            raise self.error
        assert self.outcome is not None
        return self.outcome

    async def resume(self, task: AgentTask, resume: AgentResume) -> AgentResult:
        self.resumes.append((task, resume))
        self.started.set()
        try:
            if self.block is not None:
                await self.block.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.resume_error is not None:
            raise self.resume_error
        assert self.resume_outcome is not None
        return self.resume_outcome


async def _enqueue(
    repository: InMemoryRunRepository,
    clock: FakeClock,
    key: str,
    task: str = "Read notes",
    agent_id: AgentId = TEST_AGENT_ID,
) -> RunId:
    draft = make_keyed_draft(
        f"00000000-0000-4000-8000-{len(repository.runs_by_id) + 1:012d}", key, task, clock
    )
    draft = replace(draft, agent_id=agent_id)
    run, _ = await repository.create_if_absent(draft)
    return run.id


def _worker(
    repository: InMemoryRunRepository,
    runner: AgentRunner,
    clock: FakeClock,
    config_source: FakeConfigSource | None = None,
    *,
    agent_id: AgentId = TEST_AGENT_ID,
    hitl: HitlService | None = None,
    poll_interval_s: float = 0.25,
    cancel_poll_interval_s: float = 0.25,
    audit: AuditService | None = None,
) -> RunWorker:
    if hitl is None:
        hitl = make_hitl_service(clock, run_repository=repository)
    if audit is None:
        audit = AuditService(repository.audit_repository, clock)
    return RunWorker(
        repository,
        runner,
        clock,
        config_source if config_source is not None else FakeConfigSource(),
        agent_id=agent_id,
        poll_interval_s=poll_interval_s,
        cancel_poll_interval_s=cancel_poll_interval_s,
        hitl=hitl,
        audit=audit,
    )


async def test_process_next_runs_queued_run_and_persists_typed_outcome() -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    run_id = await _enqueue(repository, clock, "work-key")
    runner = ScriptedRunner(
        outcome=AgentOutcome(
            output=VALID_REPORT,
            message_history=[{"role": "user", "content": "Read notes"}],
            usage=RunUsage(steps=3, input_tokens=300, output_tokens=60),
        )
    )
    worker = _worker(repository, runner, clock)

    processed = await worker.process_next()

    assert processed is True
    assert len(runner.tasks) == 1
    task = runner.tasks[0]
    assert task.run_id == run_id
    assert task.idempotency_key == "work-key"
    assert task.input == "Read notes"
    assert task.agent_id == "default"
    assert task.instructions == TEST_COMPOSED_INSTRUCTIONS
    assert task.output_schema == TEST_OUTPUT_SCHEMA
    assert task.budget.max_steps > 0

    completed = repository.runs_by_id[run_id]
    assert completed.status is RunStatus.COMPLETED
    assert completed.output == VALID_REPORT
    assert completed.error is None
    assert completed.message_history == [{"role": "user", "content": "Read notes"}]
    assert completed.usage.steps == 3
    assert completed.usage.input_tokens == 300
    assert completed.usage.output_tokens == 60
    assert completed.usage.started_at is not None
    assert completed.finished_at is not None
    assert completed.finished_at >= completed.usage.started_at


async def test_process_next_marks_run_failed_on_agent_execution_error() -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    run_id = await _enqueue(repository, clock, "fail-key")
    runner = ScriptedRunner(
        error=AgentExecutionError("llm_unavailable", "LLM endpoint is not reachable")
    )
    worker = _worker(repository, runner, clock)

    processed = await worker.process_next()

    assert processed is True
    failed = repository.runs_by_id[run_id]
    assert failed.status is RunStatus.FAILED
    assert failed.output is None
    assert failed.error is not None
    assert failed.error.code == "llm_unavailable"
    assert failed.error.message == "LLM endpoint is not reachable"
    assert failed.usage.started_at is not None
    assert failed.finished_at is not None
    assert failed.usage.steps == 0
    assert failed.message_history == []


async def test_worker_persists_error_history_and_usage_for_failed_runner() -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    run_id = await _enqueue(repository, clock, "invalid-output-key")
    history: list[JsonValue] = [
        {"kind": "request", "parts": [{"part_kind": "user-prompt", "content": "Read notes"}]},
        {"kind": "response", "parts": [{"part_kind": "text", "content": "free text"}]},
    ]
    runner = ScriptedRunner(
        error=AgentExecutionError(
            "invalid_output",
            "Model output did not match output_schema after retries",
            message_history=history,
            usage=RunUsage(steps=2, input_tokens=120, output_tokens=30),
        )
    )
    worker = _worker(repository, runner, clock)

    processed = await worker.process_next()

    assert processed is True
    failed = repository.runs_by_id[run_id]
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None
    assert failed.error.code == "invalid_output"
    assert failed.message_history == history
    assert failed.usage.steps == 2
    assert failed.usage.input_tokens == 120
    assert failed.usage.output_tokens == 30
    assert failed.usage.started_at is not None
    assert failed.finished_at is not None
    assert failed.finished_at >= failed.usage.started_at


async def test_unexpected_runner_exception_marks_failed_without_leaking_details() -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    run_id = await _enqueue(repository, clock, "crash-key")
    runner = ScriptedRunner(error=RuntimeError("token=super-secret-value"))
    worker = _worker(repository, runner, clock)

    await worker.process_next()

    failed = repository.runs_by_id[run_id]
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None
    assert failed.error.code == "internal_error"
    assert "super-secret-value" not in failed.error.message


async def test_paused_outcome_moves_run_to_waiting_hitl_and_persists_conversation() -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    run_id = await _enqueue(repository, clock, "pause-key")
    conversation: JsonValue = {"messages": [], "deferred_tool_requests": {"approvals": []}}
    paused = AgentPausedOutcome(
        approvals=(
            DeferredApproval(
                tool_call_id="call_write_1",
                tool_name="create_entities",
                args={"entities": [{"name": "Dune"}]},
            ),
        ),
        message_history=[{"role": "user", "content": "save Dune"}],
        conversation=conversation,
        usage=RunUsage(steps=1, input_tokens=100, output_tokens=20),
    )
    runner = ScriptedRunner(outcome=paused)
    worker = _worker(repository, runner, clock)

    processed = await worker.process_next()

    assert processed is True
    waiting = repository.runs_by_id[run_id]
    assert waiting.status is RunStatus.WAITING_HITL
    assert waiting.output is None
    assert waiting.error is None
    assert waiting.finished_at is None
    assert waiting.conversation == conversation
    assert waiting.message_history == [{"role": "user", "content": "save Dune"}]
    assert waiting.usage.steps == 1
    assert waiting.usage.input_tokens == 100
    assert waiting.usage.output_tokens == 20
    assert waiting.usage.started_at is not None
    assert waiting.finished_at is None


PAUSED_CONVERSATION: JsonValue = {
    "messages": [{"kind": "request", "parts": []}],
    "deferred_tool_requests": {
        "approvals": [
            {
                "part_kind": "tool-call",
                "tool_name": "write_tool",
                "args": {"name": "Dune"},
                "tool_call_id": "call_write_1",
            }
        ]
    },
}
PAUSED_HISTORY: JsonValue = [{"kind": "request", "parts": [{"part_kind": "user-prompt"}]}]


class _HitlHarness:
    def __init__(self, clock: FakeClock) -> None:
        self.hitl_repository = InMemoryHitlRepository()
        self.audit_repository = InMemoryAuditRepository()
        self.audit = AuditService(self.audit_repository, clock)
        self.runs = InMemoryRunRepository(
            clock,
            hitl_repository=self.hitl_repository,
            audit_repository=self.audit_repository,
        )
        self.hitl = HitlService(
            self.hitl_repository,
            clock,
            SequentialIdGenerator(),
            audit=self.audit,
            runs=self.runs,
        )


async def _waiting_run_with_approval(
    harness: _HitlHarness,
    clock: FakeClock,
    *,
    key: str = "waiting-key",
    resolve: bool | None = None,
    comment: str | None = None,
) -> tuple[RunId, str]:
    run_id = await _enqueue(harness.runs, clock, key, task="Save Dune")
    await harness.runs.claim_next_queued(agent_id=TEST_AGENT_ID)
    await harness.runs.pause_for_hitl(
        run_id,
        conversation=PAUSED_CONVERSATION,
        message_history=PAUSED_HISTORY,
        usage=RunUsage(
            steps=1,
            input_tokens=100,
            output_tokens=20,
            started_at=clock.now(),
        ),
        updated_at=clock.now(),
    )
    request, _created = await harness.hitl.request_approval(
        run_id=run_id,
        tool_call_id="call_write_1",
        tool_name="write_tool",
        args={"name": "Dune"},
    )
    if resolve is not None:
        await harness.hitl.resolve_approval(
            request.id,
            approved=resolve,
            comment=comment,
            decided_by="user",
        )
    return run_id, request.id


PAUSED_CALL_CONVERSATION: JsonValue = {
    "messages": [{"kind": "request", "parts": []}],
    "deferred_tool_requests": {
        "calls": [
            {
                "part_kind": "tool-call",
                "tool_name": "ask_human",
                "args": {"question": "Which token?"},
                "tool_call_id": "call_ask",
            }
        ]
    },
}


async def test_worker_resumes_waiting_run_after_input_answer_and_completes() -> None:
    clock = FakeClock()
    harness = _HitlHarness(clock)
    run_id = await _enqueue(harness.runs, clock, "input-key", task="Ask the human")
    await harness.runs.claim_next_queued(agent_id=TEST_AGENT_ID)
    await harness.runs.pause_for_hitl(
        run_id,
        conversation=PAUSED_CALL_CONVERSATION,
        message_history=PAUSED_HISTORY,
        usage=RunUsage(steps=1, input_tokens=100, output_tokens=20, started_at=clock.now()),
        updated_at=clock.now(),
    )
    request, _ = await harness.hitl.request_input(
        run_id=run_id, tool_call_id="call_ask", question="Which token?"
    )
    runner = ScriptedRunner(
        resume_outcome=AgentOutcome(
            output=VALID_REPORT,
            message_history=[{"kind": "response"}],
            usage=RunUsage(steps=2, input_tokens=250, output_tokens=70),
        )
    )
    worker = RunWorker(
        harness.runs,
        runner,
        clock,
        FakeConfigSource(),
        agent_id=TEST_AGENT_ID,
        hitl=harness.hitl,
        audit=harness.audit,
    )

    assert await worker.process_next() is False
    assert runner.resumes == []

    await harness.hitl.resolve_input(request.id, text="Dune", decided_by="user")
    assert await worker.process_next() is True

    assert len(runner.resumes) == 1
    task, resume = runner.resumes[0]
    assert task.run_id == run_id
    assert resume.conversation == PAUSED_CALL_CONVERSATION
    assert resume.call_decisions == (
        DeferredCallDecision(tool_call_id="call_ask", result="Dune", decided_by="user"),
    )
    completed = harness.runs.runs_by_id[run_id]
    assert completed.status is RunStatus.COMPLETED
    assert completed.output == VALID_REPORT


async def test_worker_resumes_waiting_run_after_confirmed_verification_and_completes() -> None:
    clock = FakeClock()
    harness = _HitlHarness(clock)
    run_id = await _enqueue(harness.runs, clock, "verification-key", task="Verify write")
    await harness.runs.claim_next_queued(agent_id=TEST_AGENT_ID)
    conversation: JsonValue = {
        "deferred_tool_requests": {
            "calls": [
                {
                    "part_kind": "tool-call",
                    "tool_name": "create_entities",
                    "args": {"entities": [{"name": "Dune"}]},
                    "tool_call_id": "call_write",
                }
            ]
        }
    }
    await harness.runs.pause_for_hitl(
        run_id,
        conversation=conversation,
        message_history=PAUSED_HISTORY,
        usage=RunUsage(steps=2, input_tokens=150, output_tokens=30, started_at=clock.now()),
        updated_at=clock.now(),
    )
    request, _ = await harness.hitl.request_post_action_verification(
        run_id=run_id,
        tool_call_id="call_write",
        tool_name="create_entities",
        args={"entities": [{"name": "Dune"}]},
        idempotency_key=LedgerKey("d" * 64),
        read_back=VerificationResult(
            outcome=VerificationOutcome.APPLIED, result={"entities": [{"name": "Dune"}]}
        ),
    )
    runner = ScriptedRunner(
        resume_outcome=AgentOutcome(
            output=VALID_REPORT,
            message_history=[{"kind": "response"}],
            usage=RunUsage(steps=3, input_tokens=300, output_tokens=90),
        )
    )
    worker = RunWorker(
        harness.runs,
        runner,
        clock,
        FakeConfigSource(),
        agent_id=TEST_AGENT_ID,
        hitl=harness.hitl,
        audit=harness.audit,
    )

    assert await worker.process_next() is False
    resolved = await harness.hitl.resolve_verification(
        request.id, confirmed=True, comment="ok", decided_by="user"
    )
    assert resolved.kind is HitlKind.VERIFICATION
    assert harness.runs.runs_by_id[run_id].status is RunStatus.WAITING_HITL
    assert await worker.process_next() is True

    assert len(runner.resumes) == 1
    _task, resume = runner.resumes[0]
    assert resume.conversation == conversation
    assert resume.call_decisions == (
        DeferredCallDecision(
            tool_call_id="call_write",
            result={"entities": [{"name": "Dune"}]},
            decided_by="user",
        ),
    )
    completed = harness.runs.runs_by_id[run_id]
    assert completed.status is RunStatus.COMPLETED
    assert completed.output == VALID_REPORT


async def test_worker_resumes_waiting_run_with_resolved_approval_and_completes() -> None:
    clock = FakeClock()
    harness = _HitlHarness(clock)
    run_id, _hitl_id = await _waiting_run_with_approval(
        harness, clock, key="resume-key", resolve=True, comment="ok"
    )
    stored_before = harness.runs.runs_by_id[run_id]
    assert stored_before.usage.started_at is not None
    runner = ScriptedRunner(
        resume_outcome=AgentOutcome(
            output=VALID_REPORT,
            message_history=[{"kind": "response"}],
            usage=RunUsage(steps=2, input_tokens=250, output_tokens=70),
        )
    )
    worker = RunWorker(
        harness.runs,
        runner,
        clock,
        FakeConfigSource(),
        agent_id=TEST_AGENT_ID,
        hitl=harness.hitl,
        audit=harness.audit,
    )

    processed = await worker.process_next()

    assert processed is True
    assert runner.tasks == []
    assert len(runner.resumes) == 1
    task, resume = runner.resumes[0]
    assert task.run_id == run_id
    assert task.idempotency_key == "resume-key"
    assert resume.conversation == PAUSED_CONVERSATION
    assert resume.message_history == PAUSED_HISTORY
    assert resume.decisions == (
        DeferredDecision(
            tool_call_id="call_write_1", approved=True, comment="ok", decided_by="user"
        ),
    )
    completed = harness.runs.runs_by_id[run_id]
    assert completed.status is RunStatus.COMPLETED
    assert completed.output == VALID_REPORT
    assert completed.error is None
    assert completed.usage.steps == 2
    assert completed.usage.input_tokens == 250
    assert completed.usage.output_tokens == 70
    assert completed.usage.started_at == stored_before.usage.started_at
    assert completed.finished_at is not None


async def test_worker_does_not_claim_waiting_run_with_pending_approval() -> None:
    clock = FakeClock()
    harness = _HitlHarness(clock)
    run_id, hitl_id = await _waiting_run_with_approval(harness, clock, key="pending-key")
    runner = ScriptedRunner(error=AssertionError("must not run"))

    first_worker = RunWorker(
        harness.runs,
        runner,
        clock,
        FakeConfigSource(),
        agent_id=TEST_AGENT_ID,
        hitl=harness.hitl,
        audit=harness.audit,
    )
    assert await first_worker.process_next() is False

    # A restarted worker over the same durable state must not duplicate the HITL request.
    restarted_worker = RunWorker(
        harness.runs,
        runner,
        clock,
        FakeConfigSource(),
        agent_id=TEST_AGENT_ID,
        hitl=harness.hitl,
        audit=harness.audit,
    )
    assert await restarted_worker.process_next() is False

    assert runner.tasks == []
    assert runner.resumes == []
    assert harness.runs.runs_by_id[run_id].status is RunStatus.WAITING_HITL
    requests = [
        request for request in harness.hitl_repository.requests.values() if request.run_id == run_id
    ]
    assert [request.id for request in requests] == [hitl_id]
    assert requests[0].status is HitlStatus.PENDING


async def test_worker_expires_overdue_hitl_fails_waiting_run_and_audits() -> None:
    clock = FakeClock()
    harness = _HitlHarness(clock)
    run_id, hitl_id = await _waiting_run_with_approval(harness, clock, key="ttl-key")
    runner = ScriptedRunner(error=AssertionError("must not run"))
    clock.advance(timedelta(hours=25))

    worker = RunWorker(
        harness.runs,
        runner,
        clock,
        FakeConfigSource(),
        agent_id=TEST_AGENT_ID,
        hitl=harness.hitl,
        audit=harness.audit,
    )
    assert await worker.process_next() is False

    assert runner.tasks == []
    assert runner.resumes == []
    assert harness.hitl_repository.requests[hitl_id].status is HitlStatus.EXPIRED
    failed = harness.runs.runs_by_id[run_id]
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None
    assert failed.error.code == "hitl_expired"
    assert failed.finished_at is not None
    assert failed.message_history == PAUSED_HISTORY
    event_types = [event.event_type for event in harness.audit_repository.events]
    assert AuditEventType.HITL_EXPIRED in event_types


async def test_worker_resume_pauses_again_when_model_requests_second_approval() -> None:
    clock = FakeClock()
    harness = _HitlHarness(clock)
    run_id, _hitl_id = await _waiting_run_with_approval(
        harness, clock, key="second-pause-key", resolve=True
    )
    second_conversation: JsonValue = {
        "deferred_tool_requests": {
            "approvals": [{"tool_call_id": "call_write_2", "tool_name": "write_tool"}]
        }
    }
    second_history: JsonValue = [{"kind": "response", "parts": []}]
    runner = ScriptedRunner(
        resume_outcome=AgentPausedOutcome(
            approvals=(
                DeferredApproval(
                    tool_call_id="call_write_2",
                    tool_name="write_tool",
                    args={"name": "Lisbon"},
                ),
            ),
            message_history=second_history,
            conversation=second_conversation,
            usage=RunUsage(steps=2, input_tokens=180, output_tokens=40),
        )
    )
    worker = RunWorker(
        harness.runs,
        runner,
        clock,
        FakeConfigSource(),
        agent_id=TEST_AGENT_ID,
        hitl=harness.hitl,
        audit=harness.audit,
    )

    assert await worker.process_next() is True
    waiting = harness.runs.runs_by_id[run_id]
    assert waiting.status is RunStatus.WAITING_HITL
    assert waiting.conversation == second_conversation
    assert waiting.message_history == second_history
    assert waiting.usage.steps == 2
    assert len(runner.resumes) == 1
    second_request, _created = await harness.hitl.request_approval(
        run_id=run_id,
        tool_call_id="call_write_2",
        tool_name="write_tool",
        args={"name": "Lisbon"},
    )

    assert await worker.process_next() is False
    assert len(runner.resumes) == 1
    assert harness.hitl_repository.requests[second_request.id].status is HitlStatus.PENDING


async def test_worker_keeps_uncertain_verification_pause_waiting_without_resuming() -> None:
    clock = FakeClock()
    harness = _HitlHarness(clock)
    run_id = await _enqueue(harness.runs, clock, "uncertain-key", task="uncertain write")
    await harness.runs.claim_next_queued(agent_id=TEST_AGENT_ID)
    marker: JsonValue = {
        "ledger_uncertain": {
            "tool_name": "write_tool",
            "idempotency_key": "a" * 64,
            "error_code": "verification_unknown",
            "hitl_request_id": None,
            "message": "uncertain",
        }
    }
    await harness.runs.pause_for_hitl(
        run_id,
        conversation=marker,
        message_history=[],
        usage=RunUsage(started_at=clock.now()),
        updated_at=clock.now(),
    )
    await harness.hitl.request_verification(
        run_id=run_id,
        tool_name="write_tool",
        args={"name": "Dune"},
        reason="uncertain",
        error_code="verification_unknown",
        idempotency_key=LedgerKey("a" * 64),
    )
    runner = ScriptedRunner(error=AssertionError("must not run"))
    worker = RunWorker(
        harness.runs,
        runner,
        clock,
        FakeConfigSource(),
        agent_id=TEST_AGENT_ID,
        hitl=harness.hitl,
        audit=harness.audit,
    )

    assert await worker.process_next() is False
    assert runner.tasks == []
    assert runner.resumes == []
    assert harness.runs.runs_by_id[run_id].status is RunStatus.WAITING_HITL


async def test_worker_does_not_claim_marker_only_run_with_resolved_legacy_verification() -> None:
    clock = FakeClock()
    harness = _HitlHarness(clock)
    run_id = await _enqueue(harness.runs, clock, "legacy-uncertain-resolved-key")
    await harness.runs.claim_next_queued(agent_id=TEST_AGENT_ID)
    marker: JsonValue = {
        "ledger_uncertain": {
            "tool_name": "write_tool",
            "idempotency_key": "a" * 64,
            "error_code": "verification_unknown",
            "hitl_request_id": None,
            "message": "uncertain",
        }
    }
    await harness.runs.pause_for_hitl(
        run_id,
        conversation=marker,
        message_history=[],
        usage=RunUsage(started_at=clock.now()),
        updated_at=clock.now(),
    )
    request, _ = await harness.hitl.request_verification(
        run_id=run_id,
        tool_name="write_tool",
        args={"name": "Dune"},
        reason="uncertain",
        error_code="verification_unknown",
        idempotency_key=LedgerKey("a" * 64),
    )
    harness.hitl_repository.requests[request.id] = replace(
        request,
        status=HitlStatus.RESOLVED,
        response={"confirmed": True, "comment": None},
        decided_by="user",
        resolved_at=clock.now(),
    )
    runner = ScriptedRunner(error=AssertionError("must not run"))
    worker = _worker(harness.runs, runner, clock, hitl=harness.hitl)

    claimed = await harness.runs.claim_next_resumable(agent_id=TEST_AGENT_ID, now=clock.now())
    assert claimed is None
    assert await worker.process_next() is False
    assert runner.resumes == []
    assert harness.runs.runs_by_id[run_id].status is RunStatus.WAITING_HITL


async def test_cancelled_resume_returns_run_to_waiting_hitl() -> None:
    clock = FakeClock()
    harness = _HitlHarness(clock)
    run_id, _hitl_id = await _waiting_run_with_approval(
        harness, clock, key="cancel-resume-key", resolve=True
    )
    block = asyncio.Event()
    runner = ScriptedRunner(resume_outcome=None, block=block)
    worker = RunWorker(
        harness.runs,
        runner,
        clock,
        FakeConfigSource(),
        agent_id=TEST_AGENT_ID,
        hitl=harness.hitl,
        audit=harness.audit,
    )

    processing = asyncio.create_task(worker.process_next())
    await runner.started.wait()
    processing.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await processing

    released = harness.runs.runs_by_id[run_id]
    assert released.status is RunStatus.WAITING_HITL
    assert released.conversation == PAUSED_CONVERSATION
    assert released.error is None


async def test_worker_fails_resumed_run_when_resume_state_is_invalid() -> None:
    clock = FakeClock()
    harness = _HitlHarness(clock)
    run_id, _hitl_id = await _waiting_run_with_approval(
        harness, clock, key="invalid-resume-key", resolve=True
    )
    stored_before = harness.runs.runs_by_id[run_id]
    assert stored_before.message_history == PAUSED_HISTORY
    runner = ScriptedRunner(
        resume_error=AgentExecutionError(
            "resume_state_invalid", "Stored conversation cannot be resumed"
        )
    )
    worker = RunWorker(
        harness.runs,
        runner,
        clock,
        FakeConfigSource(),
        agent_id=TEST_AGENT_ID,
        hitl=harness.hitl,
        audit=harness.audit,
    )

    assert await worker.process_next() is True
    failed = harness.runs.runs_by_id[run_id]
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None
    assert failed.error.code == "resume_state_invalid"
    assert failed.message_history == PAUSED_HISTORY
    assert failed.usage.steps == stored_before.usage.steps
    assert failed.usage.input_tokens == stored_before.usage.input_tokens
    assert failed.usage.output_tokens == stored_before.usage.output_tokens
    assert failed.usage.started_at == stored_before.usage.started_at


async def test_worker_startup_recovers_interrupted_resumed_run_and_completes() -> None:
    clock = FakeClock()
    harness = _HitlHarness(clock)
    run_id, _hitl_id = await _waiting_run_with_approval(
        harness, clock, key="crash-resume-key", resolve=True
    )
    claimed = await harness.runs.claim_next_resumable(agent_id=TEST_AGENT_ID, now=clock.now())
    assert claimed is not None
    assert harness.runs.runs_by_id[run_id].status is RunStatus.RUNNING
    runner = ScriptedRunner(
        resume_outcome=AgentOutcome(
            output=VALID_REPORT,
            message_history=[{"kind": "response"}],
            usage=RunUsage(steps=2, input_tokens=250, output_tokens=70),
        )
    )
    worker = _worker(harness.runs, runner, clock, hitl=harness.hitl)

    processed = await worker.process_next()

    assert processed is True
    assert len(runner.resumes) == 1
    assert runner.resumes[0][1].conversation == PAUSED_CONVERSATION
    completed = harness.runs.runs_by_id[run_id]
    assert completed.status is RunStatus.COMPLETED
    assert completed.output == VALID_REPORT
    assert completed.message_history == [{"kind": "response"}]


async def test_worker_startup_requeues_interrupted_initial_run_and_completes() -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    run_id = await _enqueue(repository, clock, "crash-initial-key")
    claimed = await repository.claim_next_queued(agent_id=TEST_AGENT_ID)
    assert claimed is not None
    assert claimed.id == run_id
    assert repository.runs_by_id[run_id].status is RunStatus.RUNNING
    runner = ScriptedRunner(
        outcome=AgentOutcome(
            output=VALID_REPORT,
            message_history=[{"kind": "response"}],
            usage=RunUsage(steps=1, input_tokens=10, output_tokens=5),
        )
    )
    worker = _worker(repository, runner, clock)

    processed = await worker.process_next()

    assert processed is True
    assert [task.run_id for task in runner.tasks] == [run_id]
    assert repository.runs_by_id[run_id].status is RunStatus.COMPLETED


async def test_worker_startup_recovery_runs_once_and_does_not_reset_running_run() -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    runner = ScriptedRunner(error=AssertionError("must not run"))
    worker = _worker(repository, runner, clock)

    assert await worker.process_next() is False
    run_id = await _enqueue(repository, clock, "inflight-key")
    claimed = await repository.claim_next_queued(agent_id=TEST_AGENT_ID)
    assert claimed is not None
    assert claimed.id == run_id

    assert await worker.process_next() is False
    assert repository.runs_by_id[run_id].status is RunStatus.RUNNING
    assert runner.tasks == []
    assert runner.resumes == []


async def test_worker_does_not_resume_waiting_run_with_only_expired_approval() -> None:
    clock = FakeClock()
    harness = _HitlHarness(clock)
    run_id, hitl_id = await _waiting_run_with_approval(harness, clock, key="expired-only-key")
    request = harness.hitl_repository.requests[hitl_id]
    harness.hitl_repository.requests[hitl_id] = replace(
        request, status=HitlStatus.EXPIRED, resolved_at=clock.now()
    )
    runner = ScriptedRunner(error=AssertionError("must not run"))
    worker = _worker(harness.runs, runner, clock, hitl=harness.hitl)

    claimed = await harness.runs.claim_next_resumable(agent_id=TEST_AGENT_ID, now=clock.now())
    assert claimed is None
    assert await worker.process_next() is False
    assert runner.resumes == []
    failed = harness.runs.runs_by_id[run_id]
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None
    assert failed.error.code == "hitl_expired"


async def test_process_next_fails_queued_run_when_nacos_is_unavailable_without_running_agent() -> (
    None
):
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    run_id = await _enqueue(repository, clock, "nacos-down-key")
    runner = ScriptedRunner(error=AssertionError("must not be called"))
    config = FakeConfigSource(available=False)
    worker = _worker(repository, runner, clock, config)

    processed = await worker.process_next()

    assert processed is True
    failed = repository.runs_by_id[run_id]
    assert failed.status is RunStatus.FAILED
    assert failed.output is None
    assert failed.error is not None
    assert failed.error.code == "nacos_unavailable"
    assert failed.error.message == "Nacos configuration source is unavailable"
    assert failed.usage.started_at is not None
    assert failed.finished_at is not None
    assert runner.tasks == []
    assert config.availability_checks == 1


async def test_process_next_fails_legacy_run_without_snapshot_without_fallback() -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    run_id = await _enqueue(repository, clock, "legacy-key")
    repository.runs_by_id[run_id] = replace(repository.runs_by_id[run_id], profile_snapshot=None)
    runner = ScriptedRunner(error=AssertionError("must not be called"))
    config = FakeConfigSource(available=False)
    worker = _worker(repository, runner, clock, config)

    processed = await worker.process_next()

    assert processed is True
    failed = repository.runs_by_id[run_id]
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None
    assert failed.error.code == "run_snapshot_missing"
    assert runner.tasks == []
    assert config.availability_checks == 0


async def test_process_next_fails_legacy_run_and_still_processes_next_valid_queued_run() -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    legacy_id = await _enqueue(repository, clock, "legacy-head-key")
    repository.runs_by_id[legacy_id] = replace(
        repository.runs_by_id[legacy_id], profile_snapshot=None
    )
    valid_id = await _enqueue(repository, clock, "valid-next-key")
    runner = ScriptedRunner(
        outcome=AgentOutcome(
            output=VALID_REPORT,
            message_history=[],
            usage=RunUsage(steps=1, input_tokens=10, output_tokens=5),
        )
    )
    worker = _worker(repository, runner, clock)

    assert await worker.process_next() is True
    legacy_failed = repository.runs_by_id[legacy_id]
    assert legacy_failed.status is RunStatus.FAILED
    assert legacy_failed.output is None
    assert legacy_failed.error is not None
    assert legacy_failed.error.code == "run_snapshot_missing"
    assert runner.tasks == []

    assert await worker.process_next() is True
    valid_completed = repository.runs_by_id[valid_id]
    assert valid_completed.status is RunStatus.COMPLETED
    assert valid_completed.output == VALID_REPORT
    assert [task.run_id for task in runner.tasks] == [valid_id]


async def test_process_next_returns_false_when_queue_is_empty() -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    runner = ScriptedRunner(error=AssertionError("must not be called"))
    worker = _worker(repository, runner, clock)

    assert await worker.process_next() is False
    assert runner.tasks == []


async def test_cancelled_run_is_requeued_for_graceful_shutdown() -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    run_id = await _enqueue(repository, clock, "cancel-key")
    block = asyncio.Event()
    runner = ScriptedRunner(block=block)
    worker = _worker(repository, runner, clock)

    processing = asyncio.create_task(worker.process_next())
    await runner.started.wait()
    processing.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await processing

    requeued = repository.runs_by_id[run_id]
    assert requeued.status is RunStatus.QUEUED
    assert requeued.error is None


async def test_worker_cancels_in_flight_run_when_run_is_cancelled() -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    run_id = await _enqueue(repository, clock, "run-cancel-key")
    block = asyncio.Event()
    runner = ScriptedRunner(
        outcome=AgentOutcome(
            output=VALID_REPORT,
            message_history=[],
            usage=RunUsage(steps=1, input_tokens=10, output_tokens=5),
        ),
        block=block,
    )
    worker = _worker(
        repository,
        runner,
        clock,
        poll_interval_s=0.01,
        cancel_poll_interval_s=0.01,
    )

    processing = asyncio.create_task(worker.process_next())
    await asyncio.wait_for(runner.started.wait(), timeout=2.0)
    current = repository.runs_by_id[run_id]
    cancelled_at = clock.now()
    await repository.cancel_run(
        run_id,
        cancelled_at=cancelled_at,
        audit_event=AuditService(repository.audit_repository, clock).run_cancelled_event(
            current, cancelled_at=cancelled_at
        ),
    )

    processed = await asyncio.wait_for(processing, timeout=2.0)

    assert processed is True
    assert runner.cancelled is True
    stored = repository.runs_by_id[run_id]
    assert stored.status is RunStatus.CANCELLED
    assert stored.output is None
    assert stored.error is None
    assert stored.finished_at == cancelled_at
    assert [event.event_type for event in repository.audit_repository.events] == [
        AuditEventType.RUN_CANCELLED
    ]


async def test_worker_claims_only_runs_of_its_own_agent() -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    own_id = await _enqueue(repository, clock, "own-key")
    other_agent = AgentId("other")
    other_id = await _enqueue(repository, clock, "other-key", agent_id=other_agent)
    runner = ScriptedRunner(
        outcome=AgentOutcome(
            output=VALID_REPORT,
            message_history=[],
            usage=RunUsage(steps=1, input_tokens=10, output_tokens=5),
        )
    )
    own_worker = _worker(repository, runner, clock)

    assert await own_worker.process_next() is True
    assert repository.runs_by_id[own_id].status is RunStatus.COMPLETED
    assert repository.runs_by_id[other_id].status is RunStatus.QUEUED
    assert [task.run_id for task in runner.tasks] == [own_id]

    assert await own_worker.process_next() is False
    assert repository.runs_by_id[other_id].status is RunStatus.QUEUED

    other_worker = _worker(repository, runner, clock, agent_id=other_agent)
    assert await other_worker.process_next() is True
    assert repository.runs_by_id[other_id].status is RunStatus.COMPLETED
    assert [task.run_id for task in runner.tasks] == [own_id, other_id]


class ObservingRunner:
    """AgentRunner fake that reports incremental usage and blocks before completing."""

    def __init__(self) -> None:
        self.reported = asyncio.Event()
        self.release = asyncio.Event()
        self.tasks: list[AgentTask] = []

    async def run(self, task: AgentTask) -> AgentResult:
        self.tasks.append(task)
        assert task.usage_observer is not None
        await task.usage_observer.record(RunUsage(steps=1, input_tokens=10, output_tokens=2))
        self.reported.set()
        await self.release.wait()
        await task.usage_observer.record(RunUsage(steps=2, input_tokens=20, output_tokens=5))
        return AgentOutcome(
            output=VALID_REPORT,
            message_history=[{"kind": "response"}],
            usage=RunUsage(steps=2, input_tokens=20, output_tokens=5),
        )

    async def resume(self, task: AgentTask, resume: AgentResume) -> AgentResult:
        raise AssertionError("ObservingRunner does not resume")


class FailingAfterUsageRunner:
    """AgentRunner fake that reports live usage, then crashes unexpectedly."""

    def __init__(self) -> None:
        self.tasks: list[AgentTask] = []

    async def run(self, task: AgentTask) -> AgentResult:
        self.tasks.append(task)
        assert task.usage_observer is not None
        await task.usage_observer.record(RunUsage(steps=1, input_tokens=10, output_tokens=2))
        raise RuntimeError("unexpected runner crash")

    async def resume(self, task: AgentTask, resume: AgentResume) -> AgentResult:
        raise AssertionError("FailingAfterUsageRunner does not resume")


async def test_unexpected_runner_exception_preserves_live_usage() -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    run_id = await _enqueue(repository, clock, "live-usage-fail-key")
    runner = FailingAfterUsageRunner()
    worker = _worker(repository, runner, clock)

    assert await worker.process_next() is True

    failed = repository.runs_by_id[run_id]
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None
    assert failed.error.code == "internal_error"
    assert failed.usage.steps == 1
    assert failed.usage.input_tokens == 10
    assert failed.usage.output_tokens == 2
    assert failed.usage.started_at is not None
    assert failed.finished_at is not None


class CancellingBeforeUsageRunner:
    """Runner fake that loses the cancel/usage race after the model response."""

    def __init__(self, repository: InMemoryRunRepository, clock: FakeClock) -> None:
        self._repository = repository
        self._clock = clock

    async def run(self, task: AgentTask) -> AgentResult:
        assert task.usage_observer is not None
        current = self._repository.runs_by_id[task.run_id]
        assert current is not None
        cancelled_at = self._clock.now()
        await self._repository.cancel_run(
            task.run_id,
            cancelled_at=cancelled_at,
            audit_event=AuditService(
                self._repository.audit_repository, self._clock
            ).run_cancelled_event(current, cancelled_at=cancelled_at),
        )
        await task.usage_observer.record(RunUsage(steps=1, input_tokens=10, output_tokens=2))
        return AgentOutcome(
            output=VALID_REPORT,
            message_history=[],
            usage=RunUsage(steps=1, input_tokens=10, output_tokens=2),
        )

    async def resume(self, task: AgentTask, resume: AgentResume) -> AgentResult:
        del task, resume
        raise AssertionError("CancellingBeforeUsageRunner does not resume")


async def test_cancel_between_model_response_and_usage_hook_is_handled_as_cancellation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    run_id = await _enqueue(repository, clock, "cancel-usage-race-key")
    runner = CancellingBeforeUsageRunner(repository, clock)
    worker = _worker(repository, runner, clock)

    with caplog.at_level(logging.INFO, logger="agent_runtime.application.run_worker"):
        processed = await worker.process_next()

    assert processed is True
    stored = repository.runs_by_id[run_id]
    assert stored.status is RunStatus.CANCELLED
    assert stored.error is None
    assert stored.output is None
    assert "run_failed_unexpected" not in caplog.text
    assert "run_cancelled_before_persist" in caplog.text


async def test_worker_persists_incremental_usage_while_run_is_running() -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    run_id = await _enqueue(repository, clock, "live-usage-key")
    runner = ObservingRunner()
    worker = _worker(repository, runner, clock)

    processing = asyncio.create_task(worker.process_next())
    await asyncio.wait_for(runner.reported.wait(), timeout=2.0)

    in_progress = repository.runs_by_id[run_id]
    assert in_progress.status is RunStatus.RUNNING
    assert in_progress.usage.steps == 1
    assert in_progress.usage.input_tokens == 10
    assert in_progress.usage.output_tokens == 2
    assert in_progress.usage.started_at is not None

    runner.release.set()
    assert await asyncio.wait_for(processing, timeout=2.0) is True
    completed = repository.runs_by_id[run_id]
    assert completed.status is RunStatus.COMPLETED
    assert completed.usage.steps == 2
    assert completed.usage.input_tokens == 20
    assert completed.usage.output_tokens == 5
    assert completed.usage.started_at == in_progress.usage.started_at


async def test_worker_marks_budget_exceeded_with_partial_output_error_and_audit() -> None:
    clock = FakeClock()
    audit_repository = InMemoryAuditRepository()
    audit = AuditService(audit_repository, clock)
    repository = InMemoryRunRepository(clock, audit_repository=audit_repository)
    draft = replace(
        make_keyed_draft(
            "00000000-0000-4000-8000-000000000001", "budget-run-key", "Read notes", clock
        ),
        budget=RunBudget(max_steps=5, max_tokens=100, max_wall_clock_s=30.0),
    )
    run_id = (await repository.create_if_absent(draft))[0].id
    history: list[JsonValue] = [{"kind": "response", "parts": []}]
    runner = ScriptedRunner(
        outcome=AgentBudgetExceededOutcome(
            limit=BudgetLimit.TOKENS,
            output={"partial": True, "text": "halfway report"},
            error=RunError(
                code="token_limit_exceeded",
                message="Run exceeded the maximum token budget (max_tokens=100)",
            ),
            message_history=history,
            usage=RunUsage(steps=2, input_tokens=80, output_tokens=30),
        )
    )
    worker = _worker(repository, runner, clock, audit=audit)

    assert await worker.process_next() is True

    stored = repository.runs_by_id[run_id]
    assert stored.status is RunStatus.BUDGET_EXCEEDED
    assert stored.output == {"partial": True, "text": "halfway report"}
    assert stored.error == RunError(
        code="token_limit_exceeded",
        message="Run exceeded the maximum token budget (max_tokens=100)",
    )
    assert stored.message_history == history
    assert stored.usage.steps == 2
    assert stored.usage.input_tokens == 80
    assert stored.usage.output_tokens == 30
    assert stored.usage.started_at is not None
    assert stored.finished_at is not None
    events = audit_repository.events
    assert [event.event_type for event in events] == [AuditEventType.BUDGET_EXCEEDED]
    event = events[0]
    assert event.actor == "runtime"
    assert event.run_id == run_id
    assert event.task_id == "budget-run-key"
    assert event.payload["limit"] == "tokens"
    assert event.payload["error_code"] == "token_limit_exceeded"
    assert event.payload["budget"] == {
        "max_steps": 5,
        "max_tokens": 100,
        "max_wall_clock_s": 30.0,
    }
    assert event.payload["usage"] == {
        "steps": 2,
        "input_tokens": 80,
        "output_tokens": 30,
    }
    assert "halfway report" not in str(event.payload)


class _FailingAuditRepository(InMemoryAuditRepository):
    async def append(self, draft: AuditEventDraft) -> AuditEvent:
        del draft
        raise RuntimeError("audit insert failed")


async def test_budget_exceeded_audit_failure_leaves_run_running_without_terminal_state() -> None:
    clock = FakeClock()
    audit_repository = _FailingAuditRepository()
    repository = InMemoryRunRepository(clock, audit_repository=audit_repository)
    audit = AuditService(audit_repository, clock)
    draft = replace(
        make_keyed_draft(
            "00000000-0000-4000-8000-000000000001", "budget-atomic-key", "Read notes", clock
        ),
        budget=RunBudget(max_steps=5, max_tokens=100),
    )
    run_id = (await repository.create_if_absent(draft))[0].id
    runner = ScriptedRunner(
        outcome=AgentBudgetExceededOutcome(
            limit=BudgetLimit.STEPS,
            output={"partial": True},
            error=RunError(code="step_limit_exceeded", message="limit"),
            message_history=[],
            usage=RunUsage(steps=5, input_tokens=10, output_tokens=2),
        )
    )
    worker = _worker(repository, runner, clock, audit=audit)

    with pytest.raises(RuntimeError, match="audit insert failed"):
        await worker.process_next()

    stored = repository.runs_by_id[run_id]
    assert stored.status is RunStatus.RUNNING
    assert stored.error is None
    assert stored.finished_at is None
    assert audit_repository.events == []


async def test_worker_completes_run_within_budget_at_exact_boundary_without_budget_audit() -> None:
    clock = FakeClock()
    audit_repository = InMemoryAuditRepository()
    audit = AuditService(audit_repository, clock)
    repository = InMemoryRunRepository(clock, audit_repository=audit_repository)
    budget = RunBudget(max_steps=2, max_tokens=24, max_wall_clock_s=60.0)
    draft = replace(
        make_keyed_draft(
            "00000000-0000-4000-8000-000000000001", "boundary-key", "Read notes", clock
        ),
        budget=budget,
    )
    run_id = (await repository.create_if_absent(draft))[0].id
    runner = ScriptedRunner(
        outcome=AgentOutcome(
            output=VALID_REPORT,
            message_history=[{"kind": "response"}],
            usage=RunUsage(steps=2, input_tokens=20, output_tokens=4),
        )
    )
    worker = _worker(repository, runner, clock, audit=audit)

    assert await worker.process_next() is True

    completed = repository.runs_by_id[run_id]
    assert completed.status is RunStatus.COMPLETED
    assert completed.output == VALID_REPORT
    assert completed.error is None
    assert completed.usage.steps == 2
    assert completed.usage.input_tokens == 20
    assert completed.usage.output_tokens == 4
    assert [event.event_type for event in audit_repository.events] == []


async def test_worker_resume_passes_stored_budget_and_elapsed_and_records_budget_exceeded() -> None:
    clock = FakeClock()
    harness = _HitlHarness(clock)
    budget = RunBudget(max_steps=4, max_tokens=200, max_wall_clock_s=30.0)
    draft = replace(
        make_keyed_draft(
            "00000000-0000-4000-8000-000000000001", "resume-budget-key", "Save Dune", clock
        ),
        budget=budget,
    )
    run_id = (await harness.runs.create_if_absent(draft))[0].id
    await harness.runs.claim_next_queued(agent_id=TEST_AGENT_ID)
    started_at = clock.now()
    await harness.runs.pause_for_hitl(
        run_id,
        conversation=PAUSED_CONVERSATION,
        message_history=PAUSED_HISTORY,
        usage=RunUsage(steps=1, input_tokens=100, output_tokens=20, started_at=started_at),
        updated_at=clock.now(),
    )
    request, _ = await harness.hitl.request_approval(
        run_id=run_id,
        tool_call_id="call_write_1",
        tool_name="write_tool",
        args={"name": "Dune"},
    )
    await harness.hitl.resolve_approval(request.id, approved=True, comment="ok", decided_by="user")
    clock.advance(timedelta(seconds=40))
    runner = ScriptedRunner(
        resume_outcome=AgentBudgetExceededOutcome(
            limit=BudgetLimit.WALL_CLOCK,
            output={"partial": True},
            error=RunError(
                code="wall_clock_limit_exceeded",
                message="Run exceeded the wall-clock time budget (max_wall_clock_s=30.0)",
            ),
            message_history=PAUSED_HISTORY,
            usage=RunUsage(steps=1, input_tokens=100, output_tokens=20),
        )
    )
    worker = _worker(harness.runs, runner, clock, hitl=harness.hitl, audit=harness.audit)

    assert await worker.process_next() is True

    assert len(runner.resumes) == 1
    task, _resume = runner.resumes[0]
    assert task.budget == budget
    assert task.wall_clock_elapsed_s >= 40.0
    stored = harness.runs.runs_by_id[run_id]
    assert stored.status is RunStatus.BUDGET_EXCEEDED
    assert stored.usage.started_at == started_at
    assert stored.error is not None
    assert stored.error.code == "wall_clock_limit_exceeded"
    budget_events = [
        event
        for event in harness.audit_repository.events
        if event.event_type is AuditEventType.BUDGET_EXCEEDED
    ]
    assert len(budget_events) == 1
    assert budget_events[0].payload["limit"] == "wall_clock"


async def test_run_forever_polls_queue_and_stops_on_event() -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    run_id = await _enqueue(repository, clock, "loop-key")
    runner = ScriptedRunner(
        outcome=AgentOutcome(
            output=VALID_REPORT,
            message_history=[],
            usage=RunUsage(steps=1, input_tokens=10, output_tokens=5),
        )
    )
    worker = _worker(repository, runner, clock, poll_interval_s=0.01)
    stop = asyncio.Event()
    loop_task = asyncio.create_task(worker.run_forever(stop))

    for _ in range(200):
        if repository.runs_by_id[run_id].status is RunStatus.COMPLETED:
            break
        await asyncio.sleep(0.01)

    stop.set()
    await asyncio.wait_for(loop_task, timeout=2.0)

    assert repository.runs_by_id[run_id].status is RunStatus.COMPLETED
    assert len(runner.tasks) == 1
