"""Postgres-backed A2A TaskStore that persists tasks and reconciles them with Runs."""

from typing import Any, cast
from uuid import UUID

from a2a.server.context import ServerCallContext
from a2a.server.tasks.task_store import TaskStore
from a2a.types.a2a_pb2 import ListTasksRequest, ListTasksResponse, Task
from google.protobuf.json_format import MessageToDict, ParseDict
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from agent_runtime.application.ports import Clock, RunRepository
from agent_runtime.domain.agent_config import AgentId
from agent_runtime.domain.json import JsonValue, sanitize_json_object
from agent_runtime.domain.runs import RunId
from agent_runtime.infrastructure.a2a.projection import (
    is_terminal_proto_state,
    project_run_to_task,
)
from agent_runtime.infrastructure.postgres_tables import a2a_tasks_table

DEFAULT_PAGE_SIZE = 50


def _task_to_json(task: Task) -> dict[str, JsonValue]:
    raw = cast(dict[str, object], MessageToDict(task, preserving_proto_field_name=False))
    return sanitize_json_object(raw)


def _task_from_json(value: object) -> Task:
    if not isinstance(value, dict):
        raise ValueError("a2a_tasks.task must be a JSON object")
    task = Task()
    return ParseDict(cast(dict[str, Any], value), task, ignore_unknown_fields=True)


class PostgresA2ATaskStore(TaskStore):
    """A2A TaskStore in Postgres: survives container restarts and reflects Run state."""

    def __init__(
        self,
        *,
        engine: AsyncEngine,
        run_repository: RunRepository,
        agent_id: AgentId,
        clock: Clock,
    ) -> None:
        self._engine = engine
        self._run_repository = run_repository
        self._agent_id = agent_id
        self._clock = clock

    async def save(self, task: Task, context: ServerCallContext) -> None:
        """Persist a task snapshot, never regressing a terminal task to a non-terminal state."""
        del context
        now = self._clock.now()
        async with self._engine.begin() as connection:
            existing_row = (
                await connection.execute(
                    select(a2a_tasks_table.c.task).where(
                        a2a_tasks_table.c.id == task.id,
                        a2a_tasks_table.c.agent_id == str(self._agent_id),
                    )
                )
            ).scalar_one_or_none()
            if existing_row is not None:
                existing = _task_from_json(existing_row)
                if is_terminal_proto_state(existing.status.state) and not is_terminal_proto_state(
                    task.status.state
                ):
                    return
            stmt = (
                pg_insert(a2a_tasks_table)
                .values(
                    id=task.id,
                    agent_id=str(self._agent_id),
                    context_id=task.context_id,
                    task=_task_to_json(task),
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_update(
                    index_elements=[a2a_tasks_table.c.id],
                    set_={
                        "agent_id": str(self._agent_id),
                        "context_id": task.context_id,
                        "task": _task_to_json(task),
                        "updated_at": now,
                    },
                )
            )
            await connection.execute(stmt)

    async def get(self, task_id: str, context: ServerCallContext) -> Task | None:
        """Load a task for this agent and reconcile its state/artifacts with the Run."""
        try:
            UUID(task_id)
        except (ValueError, AttributeError):
            return None
        async with self._engine.connect() as connection:
            row = (
                await connection.execute(
                    select(a2a_tasks_table.c.task).where(
                        a2a_tasks_table.c.id == task_id,
                        a2a_tasks_table.c.agent_id == str(self._agent_id),
                    )
                )
            ).scalar_one_or_none()
        if row is None:
            return None
        task = _task_from_json(row)
        return await self._reconcile(task, context)

    async def list(
        self,
        params: ListTasksRequest,
        context: ServerCallContext,
    ) -> ListTasksResponse:
        """List this agent's tasks filtered by context/status with offset page tokens."""
        async with self._engine.connect() as connection:
            raw_rows = list(
                (
                    await connection.execute(
                        select(a2a_tasks_table.c.task)
                        .where(a2a_tasks_table.c.agent_id == str(self._agent_id))
                        .order_by(a2a_tasks_table.c.updated_at.desc(), a2a_tasks_table.c.id)
                    )
                ).scalars()
            )
        tasks: list[Task] = []
        for raw_row in raw_rows:
            task = await self._reconcile(_task_from_json(raw_row), context)
            if params.context_id and task.context_id != params.context_id:
                continue
            if params.status and task.status.state != params.status:
                continue
            if params.HasField("status_timestamp_after"):
                after_ns = params.status_timestamp_after.ToNanoseconds()
                if (
                    not task.status.HasField("timestamp")
                    or task.status.timestamp.ToNanoseconds() < after_ns
                ):
                    continue
            tasks.append(task)
        tasks.sort(
            key=lambda item: (
                item.status.timestamp.ToNanoseconds() if item.status.HasField("timestamp") else 0,
                item.id,
            ),
            reverse=True,
        )
        page_size = params.page_size or DEFAULT_PAGE_SIZE
        try:
            start = int(params.page_token) if params.page_token else 0
        except ValueError:
            start = 0
        total = len(tasks)
        page = tasks[start : start + page_size]
        next_token = str(start + page_size) if start + page_size < total else ""
        return ListTasksResponse(
            tasks=page,
            next_page_token=next_token,
            page_size=page_size,
            total_size=total,
        )

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        """Delete a task snapshot for this agent."""
        del context
        async with self._engine.begin() as connection:
            await connection.execute(
                delete(a2a_tasks_table).where(
                    a2a_tasks_table.c.id == task_id,
                    a2a_tasks_table.c.agent_id == str(self._agent_id),
                )
            )

    async def _reconcile(self, task: Task, context: ServerCallContext) -> Task:
        run = await self._run_repository.get(RunId(task.id))
        if run is None or run.agent_id != self._agent_id:
            return task
        projected = project_run_to_task(run, existing=task, context_id=task.context_id)
        if projected != task:
            await self.save(projected, context)
        return projected
