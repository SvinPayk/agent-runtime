"""Application flow: Run snapshots freeze instructions; new config affects new Runs only."""

import json

from tests.support.fakes import (
    FakeClock,
    InMemoryAuditRepository,
    InMemoryRunRepository,
    SequentialIdGenerator,
    make_test_config_source,
)
from tests.support.fixtures import (
    TEST_AGENT_ID,
    TEST_COMPOSED_INSTRUCTIONS,
    TEST_PROMPT_KEY,
    TEST_PROMPT_MD5,
    TEST_PROMPT_VARIABLES,
)

from agent_runtime.application.agent_config import AgentConfigResolver
from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.ports import (
    AgentOutcome,
    AgentResult,
    AgentTask,
    PromptDocument,
)
from agent_runtime.application.run_service import RunService
from agent_runtime.application.run_worker import RunWorker
from agent_runtime.domain.reports import NotesReport
from agent_runtime.domain.runs import RunId, RunUsage

VALID_REPORT = NotesReport.model_validate(
    {
        "summary": "Notes cover books.",
        "entities": ["Dune"],
        "observations": ["Dune is a novel by Frank Herbert."],
        "sources": [{"file": "/data/books.md", "quote": "Dune by Frank Herbert."}],
    }
)


class RecordingRunner:
    """AgentRunner fake recording the AgentTask and returning a completed report."""

    def __init__(self) -> None:
        self.tasks: list[AgentTask] = []

    async def run(self, task: AgentTask) -> AgentResult:
        self.tasks.append(task)
        return AgentOutcome(
            output=VALID_REPORT,
            message_history=[],
            usage=RunUsage(steps=1, input_tokens=10, output_tokens=5),
        )


async def test_run_snapshot_isolated_from_later_nacos_changes_while_new_runs_use_new_config() -> (
    None
):
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    ids = SequentialIdGenerator()
    audit_repository = InMemoryAuditRepository()
    audit = AuditService(audit_repository, clock)
    source = make_test_config_source()
    service = RunService(
        repository,
        clock,
        ids,
        audit,
        source,
        AgentConfigResolver(source),
        TEST_AGENT_ID,
    )
    runner = RecordingRunner()
    worker = RunWorker(repository, runner, clock, source)

    first = await service.submit(task="First task", idempotency_key="snapshot-key-1")
    assert first.run.profile_snapshot is not None
    first_snapshot = first.run.profile_snapshot
    assert first_snapshot.instructions == TEST_COMPOSED_INSTRUCTIONS
    assert first_snapshot.prompt.version == "1.0.0"

    # Simulate editing the Prompt in Nacos after the Run was created.
    source.add_prompt(
        PromptDocument(
            key=TEST_PROMPT_KEY,
            version="2.0.0",
            template="UNIT_PROMPT_MARKER_V2: use {{notes_dir}} for {{audience}}.",
            md5=TEST_PROMPT_MD5,
            variables=TEST_PROMPT_VARIABLES,
        ),
        label="latest",
    )

    await worker.process_next()
    assert len(runner.tasks) == 1
    assert runner.tasks[0].instructions == TEST_COMPOSED_INSTRUCTIONS
    stored_first = await repository.get(first.run.id)
    assert stored_first is not None
    assert stored_first.profile_snapshot == first_snapshot

    second = await service.submit(task="Second task", idempotency_key="snapshot-key-2")
    assert second.run.profile_snapshot is not None
    second_snapshot = second.run.profile_snapshot
    assert second_snapshot.prompt.version == "2.0.0"
    assert "UNIT_PROMPT_MARKER_V2: use /data for operators." in second_snapshot.instructions
    assert second_snapshot.digest != first_snapshot.digest
    first_after = await repository.get(RunId(str(first.run.id)))
    assert first_after is not None
    assert first_after.profile_snapshot == first_snapshot

    await worker.process_next()
    assert len(runner.tasks) == 2
    assert runner.tasks[1].instructions == second_snapshot.instructions

    first_created = audit_repository.events[0]
    second_created = audit_repository.events[1]
    first_payload = json.dumps(first_created.payload, ensure_ascii=False)
    assert "UNIT_PROMPT_MARKER_V1" not in first_payload
    assert "UNIT_PROMPT_MARKER_V2" not in first_payload
    assert first_created.payload["profile_snapshot"] != second_created.payload["profile_snapshot"]
