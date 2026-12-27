"""Outbound A2A 1.0 client adapter over a2a-sdk (isolated in infrastructure)."""

from collections.abc import Mapping
from typing import Any, cast

import httpx
from a2a.client import ClientConfig, ClientFactory
from a2a.client.card_resolver import parse_agent_card
from a2a.helpers.proto_helpers import get_data_parts, get_message_text
from a2a.types.a2a_pb2 import (
    Message,
    Part,
    Role,
    SendMessageRequest,
    StreamResponse,
    Task,
    TaskState,
)
from a2a.utils.errors import A2AError
from google.protobuf.json_format import MessageToDict, ParseError

from agent_runtime.application.errors import (
    A2ADelegationProtocolError,
    A2ADelegationTransportError,
)
from agent_runtime.application.ports import A2ADelegationResult
from agent_runtime.domain.a2a import A2ATaskState
from agent_runtime.domain.json import JsonValue, to_json_object

_PROTO_TO_A2A: dict[int, A2ATaskState] = {
    TaskState.TASK_STATE_SUBMITTED: A2ATaskState.SUBMITTED,
    TaskState.TASK_STATE_WORKING: A2ATaskState.WORKING,
    TaskState.TASK_STATE_INPUT_REQUIRED: A2ATaskState.INPUT_REQUIRED,
    TaskState.TASK_STATE_COMPLETED: A2ATaskState.COMPLETED,
    TaskState.TASK_STATE_FAILED: A2ATaskState.FAILED,
    TaskState.TASK_STATE_CANCELED: A2ATaskState.CANCELED,
    TaskState.TASK_STATE_REJECTED: A2ATaskState.FAILED,
    TaskState.TASK_STATE_AUTH_REQUIRED: A2ATaskState.INPUT_REQUIRED,
}


def _task_metadata(task: Task) -> dict[str, object]:
    return cast(dict[str, object], MessageToDict(task.metadata))


def _normalize_numbers(value: object) -> object:
    """Restore integral numbers that protobuf Value stores as doubles back to ints."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, list):
        return [_normalize_numbers(item) for item in cast(list[object], value)]
    if isinstance(value, dict):
        return {
            str(key): _normalize_numbers(item)
            for key, item in cast(dict[object, object], value).items()
        }
    return value


def _task_output(task: Task) -> dict[str, JsonValue] | None:
    artifact = next(
        (item for item in task.artifacts if item.artifact_id == "output"),
        None,
    )
    if artifact is None:
        return None
    for value in get_data_parts(artifact.parts):
        if value is None:
            continue
        try:
            return to_json_object(_normalize_numbers(value))
        except ValueError as exc:
            raise A2ADelegationProtocolError(
                "A2A output artifact data is not a JSON object"
            ) from exc
    return None


def _task_result(task: Task) -> A2ADelegationResult:
    if not task.id:
        raise A2ADelegationProtocolError("A2A Task response has no task id")
    state = _PROTO_TO_A2A.get(task.status.state)
    if state is None:
        raise A2ADelegationProtocolError(
            f"A2A Task returned unsupported state {task.status.state!r}"
        )
    metadata = _task_metadata(task)
    raw_error_code = metadata.get("errorCode")
    error_code = raw_error_code if isinstance(raw_error_code, str) else None
    error_message: str | None = None
    if task.status.HasField("message"):
        text = get_message_text(task.status.message).strip()
        if text:
            error_message = text
    return A2ADelegationResult(
        task_id=task.id,
        state=state,
        output=_task_output(task) if state is A2ATaskState.COMPLETED else None,
        error_code=error_code,
        error_message=error_message,
    )


class SdkA2AClient:
    """A2ADelegationClient adapter: fetch Agent Card, then SendMessage with streaming off."""

    def __init__(
        self,
        *,
        timeout_s: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._timeout_s = timeout_s
        self._transport = transport

    async def send_message(
        self,
        *,
        agent_card_url: str,
        message_id: str,
        text: str,
        metadata: Mapping[str, str],
    ) -> A2ADelegationResult:
        """Fetch the Agent Card from its URL and perform one blocking A2A SendMessage."""
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(self._timeout_s),
            transport=self._transport,
        ) as http:
            try:
                card_response = await http.get(agent_card_url)
                card_response.raise_for_status()
                card_payload: object = card_response.json()
                card = parse_agent_card(
                    cast(dict[str, Any], card_payload)
                    if isinstance(card_payload, dict)
                    else card_payload  # type: ignore[arg-type]
                )
            except httpx.HTTPError as exc:
                raise A2ADelegationTransportError(
                    f"A2A Agent Card endpoint is unreachable: {agent_card_url}"
                ) from exc
            except (ParseError, ValueError, TypeError) as exc:
                raise A2ADelegationProtocolError(
                    f"A2A Agent Card at {agent_card_url} is invalid: {exc}"
                ) from exc

            factory = ClientFactory(ClientConfig(streaming=False, httpx_client=http))
            try:
                client = factory.create(card)
            except ValueError as exc:
                raise A2ADelegationProtocolError(
                    f"A2A Agent Card has no compatible JSON-RPC transport: {exc}"
                ) from exc

            message = Message(
                message_id=message_id,
                role=Role.ROLE_USER,
                parts=[Part(text=text)],
            )
            if metadata:
                message.metadata.update(dict(metadata))
            request = SendMessageRequest(message=message)
            stream_response: StreamResponse | None = None
            try:
                async for item in client.send_message(request):
                    stream_response = item
            except httpx.HTTPError as exc:
                raise A2ADelegationTransportError(
                    "A2A endpoint is unreachable during SendMessage"
                ) from exc
            except (A2AError, ValueError) as exc:
                raise A2ADelegationProtocolError(f"A2A SendMessage failed: {exc}") from exc
            finally:
                await client.close()

        if stream_response is None:
            raise A2ADelegationProtocolError("A2A SendMessage returned no response")
        if not stream_response.HasField("task"):
            raise A2ADelegationProtocolError(
                "A2A SendMessage did not return a Task"
                " (streaming/message responses are unsupported)"
            )
        return _task_result(stream_response.task)
