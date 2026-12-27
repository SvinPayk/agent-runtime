"""Behavior tests for RunWorker over in-memory repository and scripted runner fakes."""

import asyncio
import contextlib
from dataclasses import replace

from tests.support.fakes import (
    FakeClock,
    FakeConfigSource,
    InMemoryRunRepository,
    make_keyed_draft,
)
from tests.support.fixtures import (
    TEST_AGENT_ID,
    TEST_COMPOSED_INSTRUCTIONS,
    TEST_OUTPUT_SCHEMA,
)

from agent_runtime.application.errors import AgentExecutionError
from agent_runtime.application.ports import (
    AgentOutcome,
    AgentPausedOutcome,
    AgentResult,
    AgentTask,
    DeferredApproval,
)
from agent_runtime.application.run_worker import RunWorker
from agent_runtime.domain.agent_config import AgentId
from agent_runtime.domain.runs import JsonValue, RunStatus, RunUsage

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
        error: Exception | None = None,
        block: asyncio.Event | None = None,
    ) -> None:
        self.outcome = outcome
        self.error = error
        self.block = block
        self.tasks: list[AgentTask] = []
        self.started = asyncio.Event()

    async def run(self, task: AgentTask) -> AgentResult:
        self.tasks.append(task)
        self.started.set()
        if self.block is not None:
            await self.block.wait()
        if self.error is not None:
            raise self.error
        assert self.outcome is not None
        return self.outcome


async def _enqueue(
    repository: InMemoryRunRepository,
    clock: FakeClock,
    key: str,
    task: str = "Read notes",
    agent_id: AgentId = TEST_AGENT_ID,
) -> str:
    draft = make_keyed_draft(
        f"00000000-0000-4000-8000-{len(repository.runs_by_id) + 1:012d}", key, task, clock
    )
    draft = replace(draft, agent_id=agent_id)
    run, _ = await repository.create_if_absent(draft)
    return run.id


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
    worker = RunWorker(repository, runner, clock, FakeConfigSource(), agent_id=TEST_AGENT_ID)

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
    worker = RunWorker(repository, runner, clock, FakeConfigSource(), agent_id=TEST_AGENT_ID)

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
    worker = RunWorker(repository, runner, clock, FakeConfigSource(), agent_id=TEST_AGENT_ID)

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
    worker = RunWorker(repository, runner, clock, FakeConfigSource(), agent_id=TEST_AGENT_ID)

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
    worker = RunWorker(repository, runner, clock, FakeConfigSource(), agent_id=TEST_AGENT_ID)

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


async def test_process_next_fails_queued_run_when_nacos_is_unavailable_without_running_agent() -> (
    None
):
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    run_id = await _enqueue(repository, clock, "nacos-down-key")
    runner = ScriptedRunner(error=AssertionError("must not be called"))
    config = FakeConfigSource(available=False)
    worker = RunWorker(repository, runner, clock, config, agent_id=TEST_AGENT_ID)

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
    worker = RunWorker(repository, runner, clock, config, agent_id=TEST_AGENT_ID)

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
    worker = RunWorker(repository, runner, clock, FakeConfigSource(), agent_id=TEST_AGENT_ID)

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
    worker = RunWorker(repository, runner, clock, FakeConfigSource(), agent_id=TEST_AGENT_ID)

    assert await worker.process_next() is False
    assert runner.tasks == []


async def test_cancelled_run_is_requeued_for_graceful_shutdown() -> None:
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    run_id = await _enqueue(repository, clock, "cancel-key")
    block = asyncio.Event()
    runner = ScriptedRunner(block=block)
    worker = RunWorker(repository, runner, clock, FakeConfigSource(), agent_id=TEST_AGENT_ID)

    processing = asyncio.create_task(worker.process_next())
    await runner.started.wait()
    processing.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await processing

    requeued = repository.runs_by_id[run_id]
    assert requeued.status is RunStatus.QUEUED
    assert requeued.error is None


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
    own_worker = RunWorker(repository, runner, clock, FakeConfigSource(), agent_id=TEST_AGENT_ID)

    assert await own_worker.process_next() is True
    assert repository.runs_by_id[own_id].status is RunStatus.COMPLETED
    assert repository.runs_by_id[other_id].status is RunStatus.QUEUED
    assert [task.run_id for task in runner.tasks] == [own_id]

    assert await own_worker.process_next() is False
    assert repository.runs_by_id[other_id].status is RunStatus.QUEUED

    other_worker = RunWorker(repository, runner, clock, FakeConfigSource(), agent_id=other_agent)
    assert await other_worker.process_next() is True
    assert repository.runs_by_id[other_id].status is RunStatus.COMPLETED
    assert [task.run_id for task in runner.tasks] == [own_id, other_id]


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
    worker = RunWorker(
        repository, runner, clock, FakeConfigSource(), agent_id=TEST_AGENT_ID, poll_interval_s=0.01
    )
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
