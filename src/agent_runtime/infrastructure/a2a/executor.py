"""A2A AgentExecutor wrapping runtime Run execution and projecting it onto A2A tasks."""

import asyncio
from typing import Any

from a2a.helpers.proto_helpers import new_data_part, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types.a2a_pb2 import Message, Task, TaskState, TaskStatus

from agent_runtime.application.a2a import A2AService
from agent_runtime.application.ports import Clock
from agent_runtime.domain.a2a import A2ATaskState, run_status_to_a2a_state
from agent_runtime.domain.agent_config import AgentId
from agent_runtime.domain.runs import Run


class RuntimeA2AAgentExecutor(AgentExecutor):
    """Bridges A2A SendMessage execution to the durable Run worker lifecycle."""

    def __init__(
        self,
        *,
        service: A2AService,
        agent_id: AgentId,
        clock: Clock,
        poll_interval_s: float = 0.1,
    ) -> None:
        self._service = service
        self._agent_id = agent_id
        self._clock = clock
        self._poll_interval_s = poll_interval_s

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Emit the initial A2A Task, then project Run progress until outcome."""
        task_id = context.task_id
        if not task_id:
            raise ValueError("RequestContext has no task id")
        context_id = context.context_id or task_id
        run = await self._service.require_task_run(self._agent_id, task_id)

        initial_status = TaskStatus(state=TaskState.TASK_STATE_SUBMITTED)
        initial_status.timestamp.FromDatetime(self._clock.now())
        initial_task = Task(id=task_id, context_id=context_id, status=initial_status)
        if context.message is not None:
            initial_task.history.append(context.message)
        initial_task.metadata["runStatus"] = run.status.value
        initial_task.metadata["agentId"] = str(run.agent_id)
        await event_queue.enqueue_event(initial_task)

        updater = TaskUpdater(event_queue, task_id, context_id)
        last_emitted = A2ATaskState.SUBMITTED
        while True:
            run = await self._service.require_task_run(self._agent_id, task_id)
            state = run_status_to_a2a_state(run.status)
            if state is not last_emitted:
                if state is A2ATaskState.WORKING:
                    await updater.update_status(
                        TaskState.TASK_STATE_WORKING,
                        metadata={"runStatus": run.status.value},
                    )
                elif state is A2ATaskState.INPUT_REQUIRED:
                    await updater.update_status(
                        TaskState.TASK_STATE_INPUT_REQUIRED,
                        message=self._status_message(
                            updater, run, "Run is waiting for human input (approval required)."
                        ),
                        metadata={"runStatus": run.status.value},
                    )
                    return
                elif state is A2ATaskState.COMPLETED:
                    if run.output is not None:
                        await updater.add_artifact(
                            [new_data_part(run.output, media_type="application/json")],
                            artifact_id="output",
                            name="output",
                            metadata={"runStatus": run.status.value},
                        )
                    await updater.update_status(
                        TaskState.TASK_STATE_COMPLETED,
                        metadata={"runStatus": run.status.value},
                    )
                    return
                elif state is A2ATaskState.FAILED:
                    await updater.update_status(
                        TaskState.TASK_STATE_FAILED,
                        message=self._status_message(updater, run, self._failure_text(run)),
                        metadata=self._failure_metadata(run),
                    )
                    return
                elif state is A2ATaskState.CANCELED:
                    await updater.update_status(
                        TaskState.TASK_STATE_CANCELED,
                        message=self._status_message(updater, run, "Run was cancelled."),
                        metadata={"runStatus": run.status.value},
                    )
                    return
                last_emitted = state
            await asyncio.sleep(self._poll_interval_s)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Cancel the backing Run and emit the CANCELED A2A task status."""
        task_id = context.task_id
        if not task_id:
            raise ValueError("RequestContext has no task id")
        run = await self._service.cancel_task(self._agent_id, task_id)
        updater = TaskUpdater(event_queue, task_id, context.context_id or task_id)
        await updater.update_status(
            TaskState.TASK_STATE_CANCELED,
            message=updater.new_agent_message(
                [new_text_part("Run was cancelled.")],
                metadata={"runStatus": run.status.value},
            ),
            metadata={"runStatus": run.status.value},
        )

    def _status_message(self, updater: TaskUpdater, run: Run, text: str) -> Message:
        return updater.new_agent_message(
            [new_text_part(text)],
            metadata={"runStatus": run.status.value},
        )

    @staticmethod
    def _failure_text(run: Run) -> str:
        return run.error.message if run.error is not None else "Run failed"

    @staticmethod
    def _failure_metadata(run: Run) -> dict[str, Any]:
        metadata: dict[str, Any] = {"runStatus": run.status.value}
        if run.error is not None:
            metadata["errorCode"] = run.error.code
        return metadata
