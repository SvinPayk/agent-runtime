"""RunService: submit Tasks idempotently per agent and read Runs."""

from dataclasses import dataclass

import structlog

from agent_runtime.application.agent_config import AgentConfigResolver
from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import (
    ConfigurationUnavailableError,
    RunNotCancellableError,
    RunNotFoundError,
)
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ports import Clock, ConfigurationSource, IdGenerator, RunRepository
from agent_runtime.domain.agent_config import AgentId, parse_agent_id
from agent_runtime.domain.budgets import RunBudget
from agent_runtime.domain.runs import (
    InvalidParentRunError,
    Run,
    RunDraft,
    RunId,
    parse_parent_run_id,
    parse_task,
)

logger = structlog.get_logger(__name__)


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
        agent_config: AgentConfigResolver,
        default_agent_id: AgentId,
        *,
        default_budget: RunBudget | None = None,
        hitl: HitlService | None = None,
    ) -> None:
        self._repository = repository
        self._clock = clock
        self._ids = ids
        self._audit = audit
        self._config_source = config_source
        self._agent_config = agent_config
        self._default_agent_id = default_agent_id
        self._default_budget = default_budget if default_budget is not None else RunBudget()
        self._hitl = hitl

    @property
    def default_budget(self) -> RunBudget:
        """Return the configured default budget applied to new Runs."""
        return self._default_budget

    async def submit(
        self,
        *,
        task: str,
        idempotency_key: str,
        agent_id: str | None = None,
        parent_run_id: str | None = None,
        budget: RunBudget | None = None,
    ) -> SubmitResult:
        """Validate a Task, snapshot the agent config and create a queued Run if absent."""
        spec = parse_task(task=task, idempotency_key=idempotency_key)
        resolved_agent = (
            parse_agent_id(agent_id) if agent_id is not None else self._default_agent_id
        )
        resolved_parent: RunId | None = None
        if parent_run_id is not None:
            resolved_parent = parse_parent_run_id(parent_run_id)
            if await self._repository.get(resolved_parent) is None:
                raise InvalidParentRunError(f"parent Run {resolved_parent} was not found")
        if not await self._config_source.check_available():
            raise ConfigurationUnavailableError()
        snapshot = await self._agent_config.resolve(resolved_agent)
        resolved_budget = budget if budget is not None else self._default_budget
        draft = RunDraft(
            id=RunId(self._ids.new_id()),
            agent_id=resolved_agent,
            idempotency_key=spec.idempotency_key,
            input=spec.task,
            profile_snapshot=snapshot,
            budget=resolved_budget,
            created_at=self._clock.now(),
            parent_run_id=resolved_parent,
        )
        run, created = await self._repository.create_if_absent(draft)
        if created:
            await self._audit.record_run_created(run)
        logger.info(
            "run_submitted",
            run_id=str(run.id),
            agent_id=str(run.agent_id),
            created_new=created,
            status=run.status.value,
        )
        return SubmitResult(run=run, created=created)

    async def get(self, run_id: RunId) -> Run:
        """Return a Run by id or raise RunNotFoundError."""
        run = await self._repository.get(run_id)
        if run is None:
            raise RunNotFoundError(run_id)
        return run

    async def cancel(self, run_id: RunId) -> Run:
        """Cancel a non-terminal Run atomically, closing HITL and releasing Ledger Lease(s)."""
        existing = await self.get(run_id)
        if existing.status.is_terminal:
            raise RunNotCancellableError(run_id, existing.status)
        cancelled_at = self._clock.now()
        event = self._audit.run_cancelled_event(existing, cancelled_at=cancelled_at)
        cancelled = await self._repository.cancel_run(
            run_id, cancelled_at=cancelled_at, audit_event=event
        )
        if cancelled is None:
            current = await self.get(run_id)
            raise RunNotCancellableError(run_id, current.status)
        if self._hitl is not None:
            await self._hitl.record_cancelled_waits(run=cancelled, cancelled_at=cancelled_at)
        logger.info(
            "run_cancelled",
            run_id=str(run_id),
            status=cancelled.status.value,
        )
        return cancelled
