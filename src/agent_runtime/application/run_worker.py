"""RunWorker: the single background worker that executes queued Runs."""

import asyncio
import contextlib
from collections.abc import Coroutine
from dataclasses import replace
from datetime import datetime

import structlog

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import (
    AgentExecutionError,
    ConfigurationUnavailableError,
    RunStateConflictError,
)
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ports import (
    AgentBudgetExceededOutcome,
    AgentPausedOutcome,
    AgentResult,
    AgentResume,
    AgentRunner,
    AgentTask,
    Clock,
    ConfigurationSource,
    RunRepository,
)
from agent_runtime.domain.agent_config import AgentId, ProfileSnapshot
from agent_runtime.domain.budgets import RunUsage, wall_clock_elapsed_s
from agent_runtime.domain.errors import RunError
from agent_runtime.domain.runs import JsonValue, Run, RunId, RunStatus
from agent_runtime.domain.tools import ToolSelection

logger = structlog.get_logger(__name__)


class _RunUsageProgress:
    """RunUsageObserver that persists incremental usage of the currently running Run."""

    def __init__(
        self,
        repository: RunRepository,
        *,
        run_id: RunId,
        started_at: datetime,
        clock: Clock,
    ) -> None:
        self._repository = repository
        self._run_id = run_id
        self._started_at = started_at
        self._clock = clock

    async def record(self, usage: RunUsage) -> None:
        try:
            await self._repository.update_usage(
                self._run_id,
                usage=replace(usage, started_at=self._started_at),
                updated_at=self._clock.now(),
            )
        except RunStateConflictError:
            # Best-effort live usage must never turn a concurrent cancellation/terminal
            # transition into an unexpected runner failure; the worker observes the durable
            # Run status and owns the cancellation path.
            return


def _execution_error_details(
    exc: AgentExecutionError | ConfigurationUnavailableError,
) -> tuple[JsonValue | None, RunUsage | None]:
    if isinstance(exc, AgentExecutionError):
        return exc.message_history, exc.usage
    return None, None


class RunWorker:
    """Claims queued Runs, executes the agent and persists the outcome."""

    def __init__(
        self,
        repository: RunRepository,
        runner: AgentRunner,
        clock: Clock,
        config_source: ConfigurationSource,
        *,
        agent_id: AgentId,
        hitl: HitlService,
        audit: AuditService,
        poll_interval_s: float = 0.25,
        cancel_poll_interval_s: float = 0.25,
    ) -> None:
        if cancel_poll_interval_s <= 0:
            raise ValueError("cancel_poll_interval_s must be positive")
        self._repository = repository
        self._runner = runner
        self._clock = clock
        self._config_source = config_source
        self._agent_id = agent_id
        self._poll_interval_s = poll_interval_s
        self._cancel_poll_interval_s = cancel_poll_interval_s
        self._hitl = hitl
        self._audit = audit
        self._recovered = False

    async def recover_interrupted_runs(self) -> None:
        """Recover Runs left running by a hard crash of this single-replica worker."""
        await self._repository.recover_interrupted_runs(
            agent_id=self._agent_id, updated_at=self._clock.now()
        )
        self._recovered = True

    async def process_next(self) -> bool:
        """Expire overdue HITL, then claim and execute one queued or resumable Run."""
        if not self._recovered:
            await self.recover_interrupted_runs()
        await self._hitl.expire_overdue()
        run = await self._repository.claim_next_queued(agent_id=self._agent_id)
        resumed = False
        if run is None:
            run = await self._repository.claim_next_resumable(
                agent_id=self._agent_id, now=self._clock.now()
            )
            resumed = run is not None
        if run is None:
            return False
        logger.info(
            "run_claimed",
            run_id=str(run.id),
            agent_id=str(run.agent_id),
            resumed=resumed,
        )

        started_at = self._clock.now()
        usage_started_at = (
            run.usage.started_at if resumed and run.usage.started_at is not None else started_at
        )
        try:
            snapshot = run.profile_snapshot
            if snapshot is None:
                raise AgentExecutionError(
                    "run_snapshot_missing",
                    "Run has no Agent Profile snapshot; it cannot be executed without fallback",
                )
            if not await self._config_source.check_available():
                raise ConfigurationUnavailableError()
            task = self._task_for(
                run,
                snapshot,
                usage_started_at=usage_started_at,
                current_time=started_at,
            )
            if resumed:
                decisions = await self._hitl.resolved_approval_decisions(run.id)
                call_decisions = await self._hitl.resolved_call_decisions(run.id)
                outcome = await self._execute_agent(
                    run,
                    self._runner.resume(
                        task,
                        AgentResume(
                            conversation=run.conversation,
                            message_history=run.message_history,
                            decisions=decisions,
                            call_decisions=call_decisions,
                        ),
                    ),
                )
            else:
                outcome = await self._execute_agent(run, self._runner.run(task))
        except asyncio.CancelledError:
            await self._requeue_after_cancel(run, resumed=resumed)
            raise
        except (AgentExecutionError, ConfigurationUnavailableError) as exc:
            message_history, usage = _execution_error_details(exc)
            try:
                await self._fail(
                    run,
                    error=RunError(code=exc.code, message=exc.message),
                    started_at=usage_started_at,
                    message_history=message_history,
                    usage=usage,
                )
            except RunStateConflictError:
                if await self._handle_cancelled_conflict(run.id):
                    return True
                raise
            return True
        except Exception as exc:
            logger.error(
                "run_failed_unexpected",
                run_id=str(run.id),
                error_type=type(exc).__name__,
            )
            try:
                await self._fail(
                    run,
                    error=RunError(
                        code="internal_error",
                        message=f"Unexpected runtime error: {type(exc).__name__}",
                    ),
                    started_at=usage_started_at,
                )
            except RunStateConflictError:
                if await self._handle_cancelled_conflict(run.id):
                    return True
                raise
            return True

        if outcome is None:
            return True

        try:
            return await self._apply_outcome(
                run,
                outcome,
                usage_started_at=usage_started_at,
            )
        except RunStateConflictError:
            if await self._handle_cancelled_conflict(
                run.id, log_event="run_cancelled_before_persist"
            ):
                return True
            raise

    async def _execute_agent(
        self, run: Run, coroutine: Coroutine[object, object, AgentResult]
    ) -> AgentResult | None:
        """Run the agent while watching durable Run state; return None if cancelled."""
        if await self._run_was_cancelled(run.id):
            coroutine.close()
            logger.info("run_cancelled_before_start", run_id=str(run.id))
            return None
        agent_task: asyncio.Task[AgentResult] = asyncio.create_task(coroutine)
        try:
            while True:
                done, _pending = await asyncio.wait(
                    {agent_task}, timeout=self._cancel_poll_interval_s
                )
                if done:
                    return await agent_task
                try:
                    status = await self._repository.get_status(run.id)
                except Exception as exc:
                    logger.error(
                        "run_cancel_status_check_failed",
                        run_id=str(run.id),
                        error_type=type(exc).__name__,
                    )
                    continue
                if status is RunStatus.CANCELLED:
                    agent_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await agent_task
                    logger.info("run_cancelled_detected", run_id=str(run.id))
                    return None
        except asyncio.CancelledError:
            if not agent_task.done():
                agent_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await agent_task
            raise

    async def _run_was_cancelled(self, run_id: RunId) -> bool:
        try:
            return await self._repository.get_status(run_id) is RunStatus.CANCELLED
        except Exception as exc:
            logger.error(
                "run_cancel_status_check_failed",
                run_id=str(run_id),
                error_type=type(exc).__name__,
            )
            return False

    async def _handle_cancelled_conflict(
        self, run_id: RunId, *, log_event: str | None = None
    ) -> bool:
        """Return True when RunStateConflictError came from a concurrent cancellation."""
        if not await self._run_was_cancelled(run_id):
            return False
        if log_event is not None:
            logger.info(log_event, run_id=str(run_id))
        return True

    async def _apply_outcome(
        self,
        run: Run,
        outcome: AgentResult,
        *,
        usage_started_at: datetime,
    ) -> bool:
        if isinstance(outcome, AgentBudgetExceededOutcome):
            stored_usage = replace(outcome.usage, started_at=usage_started_at)
            audit_event = self._audit.budget_exceeded_event(
                run_id=run.id,
                task_id=str(run.idempotency_key),
                limit=outcome.limit,
                budget=run.budget,
                usage=stored_usage,
                error_code=outcome.error.code,
            )
            await self._repository.budget_exceeded(
                run.id,
                output=outcome.output,
                error=outcome.error,
                message_history=outcome.message_history,
                usage=stored_usage,
                finished_at=self._clock.now(),
                audit_event=audit_event,
            )
            logger.info(
                "run_budget_exceeded",
                run_id=str(run.id),
                error_code=outcome.error.code,
            )
            return True

        if isinstance(outcome, AgentPausedOutcome):
            await self._repository.pause_for_hitl(
                run.id,
                conversation=outcome.conversation,
                message_history=outcome.message_history,
                usage=replace(outcome.usage, started_at=usage_started_at),
                updated_at=self._clock.now(),
            )
            logger.info("run_paused", run_id=str(run.id))
            return True

        finished_at = self._clock.now()
        await self._repository.complete(
            run.id,
            output=outcome.output,
            message_history=outcome.message_history,
            usage=replace(outcome.usage, started_at=usage_started_at),
            finished_at=finished_at,
        )
        logger.info(
            "run_completed",
            run_id=str(run.id),
            steps=outcome.usage.steps,
            input_tokens=outcome.usage.input_tokens,
            output_tokens=outcome.usage.output_tokens,
        )
        return True

    def _task_for(
        self,
        run: Run,
        snapshot: ProfileSnapshot,
        *,
        usage_started_at: datetime,
        current_time: datetime,
    ) -> AgentTask:
        elapsed_s = 0.0
        if run.budget.max_wall_clock_s is not None:
            elapsed_s = wall_clock_elapsed_s(started_at=usage_started_at, now=current_time)
        return AgentTask(
            run_id=run.id,
            idempotency_key=run.idempotency_key,
            input=run.input,
            budget=run.budget,
            agent_id=run.agent_id,
            instructions=snapshot.instructions,
            output_schema=snapshot.output_schema,
            model=snapshot.model,
            tool_selection=ToolSelection(
                servers=frozenset(snapshot.mcp_servers),
                tools=frozenset(snapshot.tools),
            ),
            required_servers=snapshot.required_servers,
            wall_clock_elapsed_s=elapsed_s,
            usage_observer=_RunUsageProgress(
                self._repository,
                run_id=run.id,
                started_at=usage_started_at,
                clock=self._clock,
            ),
        )

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        """Poll queued Runs until stop_event is set, surviving transient poll errors."""
        logger.info("run_worker_started", agent_id=str(self._agent_id))
        while not stop_event.is_set():
            try:
                processed = await self.process_next()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(
                    "run_worker_poll_failed",
                    agent_id=str(self._agent_id),
                    error_type=type(exc).__name__,
                )
                processed = False
            if processed:
                continue
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self._poll_interval_s)
            except TimeoutError:
                continue
        logger.info("run_worker_stopped", agent_id=str(self._agent_id))

    async def _fail(
        self,
        run: Run,
        *,
        error: RunError,
        started_at: datetime,
        message_history: JsonValue | None = None,
        usage: RunUsage | None = None,
    ) -> None:
        finished_at = self._clock.now()
        latest = await self._repository.get(run.id)
        current = latest if latest is not None else run
        stored_started_at = current.usage.started_at
        resolved_started_at = stored_started_at if stored_started_at is not None else started_at
        resolved_usage = current.usage if usage is None else usage
        await self._repository.fail(
            run.id,
            error=error,
            message_history=run.message_history if message_history is None else message_history,
            usage=replace(resolved_usage, started_at=resolved_started_at),
            finished_at=finished_at,
        )
        logger.warning(
            "run_failed",
            run_id=str(run.id),
            error_code=error.code,
        )

    async def _requeue_after_cancel(self, run: Run, *, resumed: bool) -> None:
        try:
            if resumed:
                await self._repository.release_resumed(run.id, updated_at=self._clock.now())
            else:
                await self._repository.requeue(run.id, updated_at=self._clock.now())
            logger.info(
                "run_released_after_shutdown",
                run_id=str(run.id),
                resumed=resumed,
            )
        except Exception as exc:
            logger.error(
                "run_release_after_shutdown_failed",
                run_id=str(run.id),
                error_type=type(exc).__name__,
            )
