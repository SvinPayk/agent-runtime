"""Runtime A2A request handler: Run-backed tasks, idempotent SendMessage and projection."""

from typing import cast

from a2a.helpers.proto_helpers import get_message_text
from a2a.server.agent_execution import AgentExecutor, RequestContext, RequestContextBuilder
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.server.tasks import TaskStore
from a2a.types.a2a_pb2 import (
    AgentCard,
    CancelTaskRequest,
    Message,
    SendMessageRequest,
    Task,
)
from a2a.utils.errors import (
    InvalidParamsError,
    TaskNotCancelableError,
    TaskNotFoundError,
)
from a2a.utils.proto_utils import validate_proto_required_fields
from google.protobuf.json_format import MessageToDict
from google.protobuf.struct_pb2 import Struct

from agent_runtime.application.a2a import A2AService
from agent_runtime.application.errors import RunNotCancellableError, RunNotFoundError
from agent_runtime.domain.a2a import InvalidA2AMessageError
from agent_runtime.domain.agent_config import AgentId
from agent_runtime.domain.runs import Run
from agent_runtime.infrastructure.a2a.projection import project_run_to_task

_IDEMPOTENCY_METADATA_KEYS = ("idempotency_key", "idempotencyKey", "idempotency-key")
_PARENT_RUN_METADATA_KEYS = ("parent_run_id", "parentRunId", "parent-run-id")


def _metadata_dict(metadata: Struct) -> dict[str, object]:
    return cast(dict[str, object], MessageToDict(metadata))


def _metadata_string(params: SendMessageRequest, keys: tuple[str, ...]) -> str | None:
    for metadata in (params.metadata, params.message.metadata):
        values = _metadata_dict(metadata)
        for key in keys:
            candidate = values.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate
    return None


def _metadata_idempotency_key(params: SendMessageRequest) -> str | None:
    return _metadata_string(params, _IDEMPOTENCY_METADATA_KEYS)


def _metadata_parent_run_id(params: SendMessageRequest) -> str | None:
    return _metadata_string(params, _PARENT_RUN_METADATA_KEYS)


class RunBackedRequestContextBuilder(RequestContextBuilder):
    """Builds A2A RequestContexts with task_id equal to the idempotently submitted Run id."""

    def __init__(self, *, service: A2AService, agent_id: AgentId) -> None:
        self._service = service
        self._agent_id = agent_id

    async def build(
        self,
        context: ServerCallContext,
        params: SendMessageRequest | None = None,
        task_id: str | None = None,
        context_id: str | None = None,
        task: Task | None = None,
    ) -> RequestContext:
        resolved_task_id = task_id
        if resolved_task_id is None:
            if params is None:
                raise ValueError("SendMessageRequest is required to resolve a task id")
            message = params.message
            try:
                submitted = await self._service.submit_message(
                    self._agent_id,
                    message_id=message.message_id,
                    text=get_message_text(message),
                    metadata_key=_metadata_idempotency_key(params),
                    parent_run_id=_metadata_parent_run_id(params),
                )
            except InvalidA2AMessageError as exc:
                raise InvalidParamsError(message=str(exc)) from exc
            except ValueError as exc:
                raise InvalidParamsError(message=str(exc)) from exc
            resolved_task_id = str(submitted.run.id)
        resolved_context_id = context_id
        if not resolved_context_id:
            if params is not None and params.message.context_id:
                resolved_context_id = params.message.context_id
            else:
                resolved_context_id = resolved_task_id
        return RequestContext(
            call_context=context,
            request=params,
            task_id=resolved_task_id,
            context_id=resolved_context_id,
            task=task,
        )


class RuntimeA2ARequestHandler(DefaultRequestHandlerV2):
    """DefaultRequestHandlerV2 plus runtime idempotency and Run projection semantics."""

    def __init__(
        self,
        *,
        service: A2AService,
        task_store: TaskStore,
        agent_card: AgentCard,
        agent_id: AgentId,
        executor: AgentExecutor,
    ) -> None:
        super().__init__(
            agent_executor=executor,
            task_store=task_store,
            agent_card=agent_card,
            request_context_builder=RunBackedRequestContextBuilder(
                service=service, agent_id=agent_id
            ),
        )
        self._service = service
        self._task_store = task_store
        self._agent_id = agent_id

    async def on_message_send(
        self,
        params: SendMessageRequest,
        context: ServerCallContext,
    ) -> Message | Task:
        """Create/replay the Run for a message, or return the existing task projection."""
        validate_proto_required_fields(params)
        message = params.message
        if message.task_id:
            return await self._existing_task_response(
                task_id=message.task_id,
                context=context,
                return_immediately=bool(params.configuration.return_immediately),
            )
        message_id = message.message_id
        if not message_id.strip():
            raise InvalidParamsError(message="message.messageId must not be blank")
        text = get_message_text(message)
        if not text.strip():
            raise InvalidParamsError(message="message must contain non-blank text")
        metadata_key = _metadata_idempotency_key(params)
        try:
            existing = await self._service.find_message_run(
                self._agent_id, message_id=message_id, metadata_key=metadata_key
            )
        except InvalidA2AMessageError as exc:
            raise InvalidParamsError(message=str(exc)) from exc
        if existing is not None:
            run = existing
            if not params.configuration.return_immediately:
                run = await self._service.wait_for_outcome(existing.id)
            return await self._task_for_run(run, context)
        raw_result = await super().on_message_send(params, context)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        return cast(Message | Task, raw_result)

    async def on_cancel_task(
        self,
        params: CancelTaskRequest,
        context: ServerCallContext,
    ) -> Task | None:
        """Cancel the Run behind an A2A task id and return the projected CANCELED task."""
        try:
            run = await self._service.cancel_task(self._agent_id, params.id)
        except RunNotFoundError as exc:
            raise TaskNotFoundError(f"Task {params.id} not found") from exc
        except RunNotCancellableError as exc:
            raise TaskNotCancelableError(message=str(exc)) from exc
        task = project_run_to_task(run, context_id=str(run.id))
        existing = await self._task_store.get(str(run.id), context)
        if existing is not None:
            task = project_run_to_task(run, existing=existing, context_id=existing.context_id)
        await self._task_store.save(task, context)
        return task

    async def _existing_task_response(
        self,
        *,
        task_id: str,
        context: ServerCallContext,
        return_immediately: bool,
    ) -> Task:
        try:
            run = await self._service.require_task_run(self._agent_id, task_id)
        except RunNotFoundError as exc:
            raise TaskNotFoundError(f"Task {task_id} not found") from exc
        if not return_immediately:
            run = await self._service.wait_for_outcome(run.id)
        return await self._task_for_run(run, context)

    async def _task_for_run(self, run: Run, context: ServerCallContext) -> Task:
        task_id = str(run.id)
        existing = await self._task_store.get(task_id, context)
        if existing is not None:
            return existing
        task = project_run_to_task(run, context_id=task_id)
        await self._task_store.save(task, context)
        return task
