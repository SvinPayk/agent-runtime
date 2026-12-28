"""A2AService: bridges inbound A2A messages to Run submission and Run lifecycle observation."""

import asyncio
from uuid import UUID

from agent_runtime.application.errors import RunNotFoundError
from agent_runtime.application.ports import RunRepository
from agent_runtime.application.run_service import RunService, SubmitResult
from agent_runtime.domain.a2a import (
    derive_a2a_idempotency_key,
    run_reaches_outcome,
)
from agent_runtime.domain.agent_config import AgentId
from agent_runtime.domain.runs import Run, RunId


class A2AService:
    """Application entry point for the infrastructure A2A adapter.

    A2A messages are idempotent Run submissions keyed by messageId/idempotency metadata;
    the A2A Task id is the Run id. The service never imports the A2A SDK.
    """

    def __init__(
        self,
        *,
        run_service: RunService,
        repository: RunRepository,
        poll_interval_s: float = 0.1,
    ) -> None:
        self._run_service = run_service
        self._repository = repository
        self._poll_interval_s = poll_interval_s

    async def find_message_run(
        self, agent_id: AgentId, *, message_id: str, metadata_key: str | None = None
    ) -> Run | None:
        """Return the Run already created for this A2A message idempotency key, if any."""
        key = derive_a2a_idempotency_key(message_id=message_id, metadata_key=metadata_key)
        return await self._repository.get_by_idempotency_key(agent_id=agent_id, idempotency_key=key)

    async def submit_message(
        self,
        agent_id: AgentId,
        *,
        message_id: str,
        text: str,
        metadata_key: str | None = None,
        parent_run_id: str | None = None,
    ) -> SubmitResult:
        """Create or replay the queued Run for an inbound A2A message."""
        key = derive_a2a_idempotency_key(message_id=message_id, metadata_key=metadata_key)
        return await self._run_service.submit(
            task=text,
            idempotency_key=str(key),
            agent_id=str(agent_id),
            parent_run_id=parent_run_id,
        )

    async def get_task_run(self, agent_id: AgentId, task_id: str) -> Run | None:
        """Return the Run behind an A2A task id owned by this agent, or None."""
        try:
            UUID(task_id)
        except (ValueError, AttributeError):
            return None
        run = await self._run_service.get(RunId(task_id))
        if run.agent_id != agent_id:
            return None
        return run

    async def wait_for_outcome(self, run_id: RunId) -> Run:
        """Wait until the Run is terminal or waiting for HITL, returning its latest state."""
        while True:
            run = await self._run_service.get(run_id)
            if run_reaches_outcome(run.status):
                return run
            await asyncio.sleep(self._poll_interval_s)

    async def require_task_run(self, agent_id: AgentId, task_id: str) -> Run:
        """Return the Run behind an A2A task id or raise RunNotFoundError."""
        run = await self.get_task_run(agent_id, task_id)
        if run is None:
            raise RunNotFoundError(RunId(task_id))
        return run

    async def cancel_task(self, agent_id: AgentId, task_id: str) -> Run:
        """Cancel the Run behind an A2A task id owned by this agent."""
        run = await self.require_task_run(agent_id, task_id)
        return await self._run_service.cancel(run.id)
