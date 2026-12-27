"""Outbound A2A client adapter unit tests over httpx.MockTransport (no sockets)."""

import json
from typing import cast

import httpx
import pytest

from agent_runtime.application.errors import (
    A2ADelegationProtocolError,
    A2ADelegationTransportError,
)
from agent_runtime.application.ports import A2ADelegationResult
from agent_runtime.domain.a2a import A2ATaskState
from agent_runtime.infrastructure.a2a.client import SdkA2AClient

CARD_URL = "http://external-agent:9000/.well-known/agent-card.json"
RPC_URL = "http://external-agent:9000/a2a"
PARENT_RUN_ID = "00000000-0000-4000-8000-0000000000aa"


def _card() -> dict[str, object]:
    return {
        "name": "External agent",
        "description": "External A2A agent used in tests.",
        "version": "1.0.0",
        "supportedInterfaces": [
            {
                "url": RPC_URL,
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            }
        ],
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["application/json"],
        "skills": [
            {
                "id": "external",
                "name": "External skill",
                "description": "Answers delegated tasks.",
            }
        ],
    }


def _task(
    *, state: str, output: object | None = None, metadata: object = None
) -> dict[str, object]:
    task: dict[str, object] = {
        "id": "child-task-1",
        "contextId": "child-task-1",
        "status": {"state": state},
        "metadata": metadata if isinstance(metadata, dict) else {"runStatus": "completed"},
    }
    if output is not None:
        task["artifacts"] = [
            {
                "artifactId": "output",
                "name": "output",
                "parts": [{"data": output, "mediaType": "application/json"}],
            }
        ]
    return task


def _transport(
    *,
    card_response: object | None = None,
    task: dict[str, object] | None = None,
    status: object | None = None,
    rpc_body: object | None = None,
    http_error: Exception | None = None,
    card_error: Exception | None = None,
    rpc_error: Exception | None = None,
) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET":
            if card_error is not None:
                raise card_error
            if http_error is not None:
                raise http_error
            if status is not None:
                return httpx.Response(cast(int, status), json=card_response)
            return httpx.Response(200, json=_card() if card_response is None else card_response)
        if rpc_error is not None:
            raise rpc_error
        if http_error is not None:
            raise http_error
        body = cast(dict[str, object], json.loads(request.content.decode("utf-8")))
        response_id = body.get("id", 1)
        if rpc_body is not None:
            payload = rpc_body
        else:
            assert task is not None
            payload = {"jsonrpc": "2.0", "id": response_id, "result": {"task": task}}
        return httpx.Response(200, json=payload)

    return httpx.MockTransport(handler), requests


async def test_send_message_fetches_card_sends_rpc_and_extracts_output_artifact() -> None:
    transport, requests = _transport(
        task=_task(
            state="TASK_STATE_COMPLETED",
            output={"answer": "EXTERNAL_ANSWER", "confidence": 0.8},
            metadata={"runStatus": "completed", "agentId": "external"},
        )
    )
    client = SdkA2AClient(timeout_s=5.0, transport=transport)

    result = await client.send_message(
        agent_card_url=CARD_URL,
        message_id="delegate-key-1",
        text="MINIMAL_OUTPUT: answer externally",
        metadata={"idempotency_key": "delegate-key-1", "parent_run_id": PARENT_RUN_ID},
    )

    assert isinstance(result, A2ADelegationResult)
    assert result == A2ADelegationResult(
        task_id="child-task-1",
        state=A2ATaskState.COMPLETED,
        output={"answer": "EXTERNAL_ANSWER", "confidence": 0.8},
    )
    assert [request.method for request in requests] == ["GET", "POST"]
    assert str(requests[0].url) == CARD_URL
    assert str(requests[1].url) == RPC_URL
    rpc = cast(dict[str, object], json.loads(requests[1].content.decode("utf-8")))
    assert rpc["method"] == "SendMessage"
    params = cast(dict[str, object], rpc["params"])
    message = cast(dict[str, object], params["message"])
    assert message["messageId"] == "delegate-key-1"
    assert message["role"] == "ROLE_USER"
    parts = cast(list[object], message["parts"])
    assert cast(dict[str, object], parts[0])["text"] == "MINIMAL_OUTPUT: answer externally"
    metadata = cast(dict[str, object], message["metadata"])
    assert metadata == {
        "idempotency_key": "delegate-key-1",
        "parent_run_id": PARENT_RUN_ID,
    }


async def test_send_message_maps_failed_and_input_required_task_states() -> None:
    failed_task = _task(
        state="TASK_STATE_FAILED",
        metadata={"runStatus": "failed", "errorCode": "invalid_output"},
    )
    cast(dict[str, object], failed_task["status"])["message"] = {
        "messageId": "m-status",
        "role": "ROLE_AGENT",
        "parts": [{"text": "Model output was invalid"}],
    }
    transport, _ = _transport(task=failed_task)
    failed = await SdkA2AClient(transport=transport).send_message(
        agent_card_url=CARD_URL, message_id="m1", text="task", metadata={}
    )
    assert failed.state is A2ATaskState.FAILED
    assert failed.error_code == "invalid_output"
    assert failed.error_message == "Model output was invalid"
    assert failed.output is None

    interrupted_transport, _ = _transport(
        task=_task(state="TASK_STATE_INPUT_REQUIRED", metadata={"runStatus": "waiting_hitl"})
    )
    interrupted = await SdkA2AClient(transport=interrupted_transport).send_message(
        agent_card_url=CARD_URL, message_id="m2", text="task", metadata={}
    )
    assert interrupted.state is A2ATaskState.INPUT_REQUIRED
    assert interrupted.output is None


async def test_send_message_preserves_protocol_decoded_output_numbers() -> None:
    transport, _ = _transport(
        task=_task(
            state="TASK_STATE_COMPLETED",
            output={"whole": 1.0, "confidence": 0.9},
        )
    )

    result = await SdkA2AClient(transport=transport).send_message(
        agent_card_url=CARD_URL, message_id="m1", text="task", metadata={}
    )

    assert result.output is not None
    assert type(result.output["whole"]) is float
    assert result.output["whole"] == 1.0
    assert result.output["confidence"] == 0.9


async def test_send_message_reports_transport_failure_for_unreachable_endpoint() -> None:
    transport, _ = _transport(http_error=httpx.ConnectError("connection refused"))

    with pytest.raises(A2ADelegationTransportError, match="unreachable"):
        await SdkA2AClient(transport=transport).send_message(
            agent_card_url=CARD_URL, message_id="m1", text="task", metadata={}
        )


async def test_send_message_reports_transport_error_for_card_fetch_timeout() -> None:
    transport, _ = _transport(card_error=httpx.ReadTimeout("card timed out"))

    with pytest.raises(A2ADelegationTransportError, match="timed out"):
        await SdkA2AClient(transport=transport).send_message(
            agent_card_url=CARD_URL, message_id="m1", text="task", metadata={}
        )


async def test_send_message_reports_transport_error_for_rpc_timeout() -> None:
    transport, requests = _transport(rpc_error=httpx.ReadTimeout("rpc timed out"))

    with pytest.raises(A2ADelegationTransportError, match="timed out"):
        await SdkA2AClient(transport=transport).send_message(
            agent_card_url=CARD_URL, message_id="m1", text="task", metadata={}
        )

    assert [request.method for request in requests] == ["GET", "POST"]


async def test_send_message_reports_transport_error_for_rpc_network_failure() -> None:
    transport, requests = _transport(rpc_error=httpx.ConnectError("connection refused"))

    with pytest.raises(A2ADelegationTransportError, match="unreachable"):
        await SdkA2AClient(transport=transport).send_message(
            agent_card_url=CARD_URL, message_id="m1", text="task", metadata={}
        )

    assert [request.method for request in requests] == ["GET", "POST"]


async def test_send_message_reports_protocol_error_for_invalid_agent_card() -> None:
    transport, _ = _transport(card_response={"not": "an agent card"})

    with pytest.raises(A2ADelegationProtocolError):
        await SdkA2AClient(transport=transport).send_message(
            agent_card_url=CARD_URL, message_id="m1", text="task", metadata={}
        )


async def test_send_message_reports_protocol_error_for_non_object_agent_card() -> None:
    transport, _ = _transport(card_response=["not", "a", "card"])

    with pytest.raises(A2ADelegationProtocolError, match="JSON object"):
        await SdkA2AClient(transport=transport).send_message(
            agent_card_url=CARD_URL, message_id="m1", text="task", metadata={}
        )


async def test_send_message_reports_protocol_error_for_jsonrpc_error() -> None:
    transport, _ = _transport(
        rpc_body={
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32602, "message": "Invalid params"},
        }
    )

    with pytest.raises(A2ADelegationProtocolError, match="Invalid params"):
        await SdkA2AClient(transport=transport).send_message(
            agent_card_url=CARD_URL, message_id="m1", text="task", metadata={}
        )


async def test_send_message_reports_protocol_error_for_message_instead_of_task() -> None:
    transport, _ = _transport(
        rpc_body={
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "message": {
                    "messageId": "reply-1",
                    "role": "ROLE_AGENT",
                    "parts": [{"text": "not a task"}],
                }
            },
        }
    )

    with pytest.raises(A2ADelegationProtocolError):
        await SdkA2AClient(transport=transport).send_message(
            agent_card_url=CARD_URL, message_id="m1", text="task", metadata={}
        )
