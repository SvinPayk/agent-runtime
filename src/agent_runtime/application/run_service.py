"""RunService: submit Tasks idempotently and read Runs."""

from dataclasses import dataclass

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import ConfigurationUnavailableError, RunNotFoundError
from agent_runtime.application.ports import Clock, ConfigurationSource, IdGenerator, RunRepository
from agent_runtime.domain.runs import (
    Run,
    RunBudget,
    RunDraft,
    RunId,
    parse_task,
)


@dataclass(frozen=True, slots=True)
class SubmitResult:
    """Outcome of submitting a Task: the Run and whether it was newly created."""

    run: Run
    created: bool


class RunService:
    """Application service for creating and reading Runs."""

    def __init__(
        self,
        repository: RunRepository,
        clock: Clock,
        ids: IdGenerator,
        audit: AuditService,
        config_source: ConfigurationSource,
    ) -> None:
        self._repository = repository
        self._clock = clock
        self._ids = ids
        self._audit = audit
        self._config_source = config_source

    async def submit(self, *, task: str, idempotency_key: str) -> SubmitResult:
        """Validate a Task and create a queued Run, or return the existing Run for the key."""
        spec = parse_task(task=task, idempotency_key=idempotency_key)
        if not await self._config_source.check_available():
            raise ConfigurationUnavailableError()
        draft = RunDraft(
            id=RunId(self._ids.new_id()),
            idempotency_key=spec.idempotency_key,
            input=spec.task,
            budget=RunBudget(),
            created_at=self._clock.now(),
        )
        run, created = await self._repository.create_if_absent(draft)
        if created:
            await self._audit.record_run_created(run)
        return SubmitResult(run=run, created=created)

    async def get(self, run_id: RunId) -> Run:
        """Return a Run by id or raise RunNotFoundError."""
        run = await self._repository.get(run_id)
        if run is None:
            raise RunNotFoundError(run_id)
        return run
