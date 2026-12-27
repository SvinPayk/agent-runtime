"""S2.5b-6 e2e: per-agent A2A 1.0 server, Agent Card, Postgres TaskStore and idempotency."""

import json
import os
import subprocess
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import pytest
from tests.support.e2e import api_client, run_audit, wait_terminal
from tests.support.fixtures import MINIMAL_OUTPUT_SCHEMA, assert_valid_output
from tests.support.llm_stub import MINIMAL_ARGS, RunningStub, start_stub

pytestmark = pytest.mark.e2e

BASE_URL = os.environ.get("AGENT_RUNTIME_URL", "http://127.0.0.1:8000").rstrip("/")
STUB_PORT = int(os.environ.get("LLM_STUB_PORT", "18089"))
A2A_PORT = int(os.environ.get("A2A_PORT", "8001"))
REPO_ROOT = Path(__file__).resolve().parents[2]
MINIMAL_A2A_URL = f"http://agent-minimal:{A2A_PORT}"
DEFAULT_A2A_URL = f"http://agent-default:{A2A_PORT}"


@pytest.fixture(scope="module")
def stub() -> Iterator[RunningStub]:
    running = start_stub(host="0.0.0.0", port=STUB_PORT)
    try:
        yield running
    finally:
        running.stop()


@pytest.fixture(autouse=True)
def _reset_stub(stub: RunningStub) -> None:
    stub.state.reset()


def _compose(*args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", "--profile", "s2.5", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _exec_python(service: str, script: str, timeout: int = 90) -> dict[str, object]:
    result = subprocess.run(
        ["docker", "compose", "--profile", "s2.5", "exec", "-T", service, "python", "-"],
        cwd=REPO_ROOT,
        input=script,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    lines = [line for line in result.stdout.strip().splitlines() if line.strip()]
    assert lines, f"{service} python script produced no output: {result.stderr}"
    parsed: object = json.loads(lines[-1])
    assert isinstance(parsed, dict), parsed
    return cast(dict[str, object], parsed)


def _compose_ps() -> list[dict[str, object]]:
    result = _compose("ps", "--format", "json")
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    raw = result.stdout.strip()
    assert raw
    try:
        parsed: object = json.loads(raw)
    except json.JSONDecodeError:
        return [
            cast(dict[str, object], json.loads(line)) for line in raw.splitlines() if line.strip()
        ]
    if isinstance(parsed, list):
        return [cast(dict[str, object], item) for item in cast(list[object], parsed)]
    assert isinstance(parsed, dict), parsed
    return [cast(dict[str, object], parsed)]


def _card_raw(client_service: str, base_url: str) -> dict[str, object]:
    script = f"""
import asyncio, json
import httpx

async def main():
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get({json.dumps(base_url)} + "/.well-known/agent-card.json")
        print(json.dumps({{"status": response.status_code, "body": response.json()}}))

asyncio.run(main())
"""
    return _exec_python(client_service, script)


def _wait_card(client_service: str, base_url: str, timeout_s: float = 60.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout_s
    last: object = None
    while time.monotonic() < deadline:
        try:
            result = _card_raw(client_service, base_url)
            last = result
            if result.get("status") == 200:
                body = result.get("body")
                assert isinstance(body, dict), body
                return cast(dict[str, object], body)
        except AssertionError as exc:
            last = str(exc)
        time.sleep(0.5)
    raise AssertionError(f"Agent Card at {base_url} did not become ready: {last}")


def _a2a_steps(service: str, steps: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    script = f"""
import asyncio, json
import httpx
from a2a.client import ClientConfig, ClientFactory
from a2a.types.a2a_pb2 import GetTaskRequest, Message, Part, Role, SendMessageRequest
from google.protobuf.json_format import MessageToDict

STEPS = json.loads({json.dumps(json.dumps(list(steps)))})

async def main():
    http = httpx.AsyncClient(timeout=60.0)
    factory = ClientFactory(ClientConfig(streaming=False, httpx_client=http))
    clients = {{}}
    results = []
    try:
        for step in STEPS:
            base_url = step["base_url"]
            if base_url not in clients:
                clients[base_url] = await factory.create_from_url(base_url)
            client = clients[base_url]
            if step["op"] == "send":
                message = Message(
                    message_id=step["message_id"],
                    role=Role.ROLE_USER,
                    parts=[Part(text=step["text"])],
                )
                metadata = step.get("metadata")
                if metadata:
                    message.metadata.update(metadata)
                request = SendMessageRequest(message=message)
                if step.get("return_immediately"):
                    request.configuration.return_immediately = True
                response = None
                async for item in client.send_message(request):
                    response = item
                results.append(MessageToDict(response.task, preserving_proto_field_name=False))
            elif step["op"] == "get":
                task_id = step["task_id"]
                if task_id == "$last":
                    task_id = results[-1]["id"]
                task = await client.get_task(GetTaskRequest(id=task_id))
                results.append(MessageToDict(task, preserving_proto_field_name=False))
    finally:
        for client in clients.values():
            await client.close()
        await http.aclose()
    print(json.dumps({{"tasks": results}}))

asyncio.run(main())
"""
    result = _exec_python(service, script)
    tasks = result.get("tasks")
    assert isinstance(tasks, list), result
    return [cast(dict[str, object], item) for item in cast(list[object], tasks)]


def _a2a_raw_post(
    service: str,
    url: str,
    *,
    headers: Mapping[str, str],
    method: str,
    params: Mapping[str, object],
) -> dict[str, object]:
    payload = {"jsonrpc": "2.0", "id": "raw-1", "method": method, "params": dict(params)}
    script = f"""
import asyncio, json
import httpx

async def main():
    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(
            {json.dumps(url)},
            headers={json.dumps(dict(headers))},
            json=json.loads({json.dumps(json.dumps(payload))}),
        )
        print(json.dumps({{"status": response.status_code, "body": response.json()}}))

asyncio.run(main())
"""
    return _exec_python(service, script)


def _task_state(task: Mapping[str, object]) -> str:
    status = cast(Mapping[str, object], task["status"])
    return str(status["state"])


def _task_metadata(task: Mapping[str, object]) -> dict[str, object]:
    metadata = task.get("metadata")
    assert isinstance(metadata, dict), task
    return cast(dict[str, object], metadata)


def _task_output(task: Mapping[str, object]) -> object:
    artifacts = task.get("artifacts")
    assert isinstance(artifacts, list), task
    assert artifacts, task
    artifact = cast(Mapping[str, object], artifacts[0])
    assert artifact["artifactId"] == "output"
    parts = cast(list[object], artifact["parts"])
    assert parts, artifact
    part = cast(Mapping[str, object], parts[0])
    return part.get("data")


def _pending_hitl_for_run(client: httpx.Client, run_id: str) -> list[dict[str, object]]:
    response = client.get("/hitl", params={"status": "pending"})
    assert response.status_code == 200, response.text
    return [
        cast(dict[str, object], item)
        for item in cast(list[object], response.json())
        if cast(dict[str, object], item)["run_id"] == run_id
    ]


def _memory_jsonl_bytes() -> str:
    result = _compose(
        "exec",
        "-T",
        "mcp-memory",
        "sh",
        "-c",
        "if [ -f /data/memory.jsonl ]; then wc -c < /data/memory.jsonl; else echo MISSING; fi",
        timeout=30,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    return result.stdout.strip()


def _runs_with_idempotency_key(key: str) -> int:
    result = _compose(
        "exec",
        "-T",
        "postgres",
        "sh",
        "-c",
        (
            'PGPASSWORD="$POSTGRES_APP_PASSWORD" psql -v ON_ERROR_STOP=1 '
            '-U "$POSTGRES_APP_USER" -d "$POSTGRES_DB" -Atc '
            f"\"SELECT count(*) FROM runs WHERE task_id = '{key}'\""
        ),
        timeout=30,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    return int(result.stdout.strip())


def test_agent_card_is_profile_backed_and_a2a_is_internal_only() -> None:
    card = _wait_card("agent-operator", MINIMAL_A2A_URL)

    assert card["name"] == "Minimal schema agent"
    assert str(card["description"]).startswith("MINIMAL_AGENT_CARD_DESCRIPTION")
    supported = cast(list[object], card["supportedInterfaces"])
    assert supported == [
        {
            "url": f"{MINIMAL_A2A_URL}/a2a",
            "protocolBinding": "JSONRPC",
            "protocolVersion": "1.0",
        }
    ]
    capabilities = cast(dict[str, object], card["capabilities"])
    assert capabilities["streaming"] is False
    assert capabilities["pushNotifications"] is False
    assert card["defaultInputModes"] == ["text/plain"]
    assert card["defaultOutputModes"] == ["application/json"]
    skills = cast(list[object], card["skills"])
    assert cast(dict[str, object], skills[0])["id"] == "minimal"

    # The published loopback API port does not serve A2A routes/card.
    with httpx.Client(base_url=BASE_URL, timeout=10.0) as client:
        response = client.get("/.well-known/agent-card.json")
    assert response.status_code == 404, response.text

    # Only the operator loopback HTTP API port is published; the A2A port never is.
    agent_services = {"agent-operator", "agent-default", "agent-minimal"}
    agent_rows = [row for row in _compose_ps() if str(row.get("Service")) in agent_services]
    assert {str(row.get("Service")) for row in agent_rows} == agent_services
    for row in agent_rows:
        publishers = cast(list[object], row.get("Publishers", []))
        published_ports = {
            int(str(cast(dict[str, object], publisher).get("PublishedPort", "0")))
            for publisher in publishers
            if isinstance(publisher, dict)
            and int(str(cast(dict[str, object], publisher).get("PublishedPort", "0"))) != 0
        }
        if str(row.get("Service")) == "agent-operator":
            assert published_ports == {8000}, row
        else:
            assert A2A_PORT not in published_ports, row
            assert published_ports == set(), row


def test_a2a_send_message_get_task_artifacts_and_idempotency(stub: RunningStub) -> None:
    message_id = f"a2a-minimal-{uuid4().hex}"
    tasks = _a2a_steps(
        "agent-operator",
        [
            {
                "op": "send",
                "base_url": MINIMAL_A2A_URL,
                "message_id": message_id,
                "text": "MINIMAL_OUTPUT: answer through the A2A JSON-RPC server.",
            },
            {"op": "get", "base_url": MINIMAL_A2A_URL, "task_id": "$last"},
        ],
    )
    sent, fetched = tasks
    run_id = str(sent["id"])
    assert sent["id"] == fetched["id"]
    assert sent["contextId"] == fetched["contextId"]
    assert _task_state(sent) == "TASK_STATE_COMPLETED"
    assert _task_state(fetched) == "TASK_STATE_COMPLETED"
    output = _task_output(sent)
    assert output == MINIMAL_ARGS
    assert_valid_output(MINIMAL_OUTPUT_SCHEMA, output)
    assert _task_output(fetched) == MINIMAL_ARGS
    assert _task_metadata(sent)["runStatus"] == "completed"
    assert _task_metadata(sent)["agentId"] == "minimal"

    with api_client() as client:
        run = client.get(f"/runs/{run_id}")
        assert run.status_code == 200, run.text
        run_body = cast(dict[str, object], run.json())
        assert run_body["status"] == "completed"
        assert run_body["agent_id"] == "minimal"
        assert run_body["output"] == MINIMAL_ARGS
        audit = run_audit(client, run_id)
        assert [event["event_type"] for event in audit].count("run.created") == 1
        created_payload = cast(dict[str, object], audit[0]["payload"])
        assert created_payload["agent_id"] == "minimal"

    # Raw JSON-RPC with the mandatory A2A-Version: 1.0 header also works.
    raw = _a2a_raw_post(
        "agent-operator",
        f"{MINIMAL_A2A_URL}/a2a",
        headers={"A2A-Version": "1.0"},
        method="GetTask",
        params={"id": run_id},
    )
    assert raw["status"] == 200, raw
    raw_body = cast(dict[str, object], raw["body"])
    raw_result = cast(dict[str, object], raw_body["result"])
    assert raw_result["id"] == run_id
    assert _task_state(raw_result) == "TASK_STATE_COMPLETED"

    # Repeating the same messageId returns the same Task/Run and never duplicates it.
    stub_requests_before = len(stub.state.snapshot())
    replay = _a2a_steps(
        "agent-operator",
        [
            {
                "op": "send",
                "base_url": MINIMAL_A2A_URL,
                "message_id": message_id,
                "text": "MINIMAL_OUTPUT: duplicate delivery must be idempotent.",
            }
        ],
    )[0]
    assert replay["id"] == run_id
    assert _task_state(replay) == "TASK_STATE_COMPLETED"
    assert _task_output(replay) == MINIMAL_ARGS
    assert len(stub.state.snapshot()) == stub_requests_before
    assert _runs_with_idempotency_key(message_id) == 1

    # Same idempotency metadata under a fresh messageId resolves to the same Run.
    metadata_replay = _a2a_steps(
        "agent-operator",
        [
            {
                "op": "send",
                "base_url": MINIMAL_A2A_URL,
                "message_id": f"a2a-minimal-other-{uuid4().hex}",
                "metadata": {"idempotency_key": message_id},
                "text": "MINIMAL_OUTPUT: replay by idempotency metadata.",
            }
        ],
    )[0]
    assert metadata_replay["id"] == run_id
    assert _runs_with_idempotency_key(message_id) == 1


def test_a2a_write_approval_pauses_as_input_required_without_mcp_write(
    stub: RunningStub,
) -> None:
    message_id = f"a2a-write-{uuid4().hex}"
    tasks = _a2a_steps(
        "agent-operator",
        [
            {
                "op": "send",
                "base_url": DEFAULT_A2A_URL,
                "message_id": message_id,
                "text": "S2_WRITE_APPROVAL: save Dune through A2A and wait for approval.",
            },
            {"op": "get", "base_url": DEFAULT_A2A_URL, "task_id": "$last"},
        ],
    )
    sent, fetched = tasks
    run_id = str(sent["id"])
    assert _task_state(sent) == "TASK_STATE_INPUT_REQUIRED"
    assert _task_state(fetched) == "TASK_STATE_INPUT_REQUIRED"
    assert "artifacts" not in sent or sent["artifacts"] == []
    assert _task_metadata(sent)["runStatus"] == "waiting_hitl"

    with api_client() as client:
        response = client.get(f"/runs/{run_id}")
        assert response.status_code == 200, response.text
        run = cast(dict[str, object], response.json())
        pending = _pending_hitl_for_run(client, run_id)
        audit = run_audit(client, run_id)
        event_types = [str(event["event_type"]) for event in audit]
        assert "run.created" in event_types
        assert "policy.approval_required" in event_types
        assert "hitl.requested" in event_types
        assert "tool.called" not in [
            str(event["event_type"]) for event in audit if event["tool_name"] == "create_entities"
        ]

    assert run["status"] == "waiting_hitl"
    assert run["agent_id"] == "default"
    assert run["output"] is None
    assert run["error"] is None
    assert len(pending) == 1
    assert pending[0]["tool_name"] == "create_entities"
    assert pending[0]["kind"] == "approval"
    assert _memory_jsonl_bytes() in ("MISSING", "0")

    # Replaying the same blocked messageId stays idempotent and keeps one pending HITL.
    replay = _a2a_steps(
        "agent-operator",
        [
            {
                "op": "send",
                "base_url": DEFAULT_A2A_URL,
                "message_id": message_id,
                "text": "S2_WRITE_APPROVAL: replay must not create a second Run.",
            }
        ],
    )[0]
    assert replay["id"] == run_id
    assert _task_state(replay) == "TASK_STATE_INPUT_REQUIRED"
    with api_client() as client:
        assert len(_pending_hitl_for_run(client, run_id)) == 1
    assert _runs_with_idempotency_key(message_id) == 1


def test_a2a_task_survives_container_restart_via_postgres_task_store(stub: RunningStub) -> None:
    del stub
    _wait_card("agent-operator", MINIMAL_A2A_URL)
    message_id = f"a2a-restart-{uuid4().hex}"
    sent = _a2a_steps(
        "agent-operator",
        [
            {
                "op": "send",
                "base_url": MINIMAL_A2A_URL,
                "message_id": message_id,
                "text": "MINIMAL_OUTPUT: persist the A2A task across restart.",
            }
        ],
    )[0]
    run_id = str(sent["id"])
    assert _task_state(sent) == "TASK_STATE_COMPLETED"
    assert _task_output(sent) == MINIMAL_ARGS

    restarted = _compose("restart", "agent-minimal", timeout=120)
    assert restarted.returncode == 0, f"{restarted.stdout}\n{restarted.stderr}"
    deadline = time.monotonic() + 90.0
    ready_body: dict[str, object] | None = None
    while time.monotonic() < deadline:
        exec_ready = _compose(
            "exec",
            "-T",
            "agent-minimal",
            "python",
            "-c",
            (
                "import urllib.request; "
                "print(urllib.request.urlopen('http://127.0.0.1:8000/ready', "
                "timeout=5).read().decode())"
            ),
            timeout=30,
        )
        if exec_ready.returncode == 0 and exec_ready.stdout.strip():
            lines = exec_ready.stdout.strip().splitlines()
            parsed: object = json.loads(lines[-1])
            assert isinstance(parsed, dict), parsed
            ready_body = cast(dict[str, object], parsed)
            break
        time.sleep(0.5)
    assert ready_body is not None, "agent-minimal did not answer /ready after restart"
    assert ready_body["status"] == "ready", ready_body
    _wait_card("agent-operator", MINIMAL_A2A_URL)

    after_restart = _a2a_steps(
        "agent-operator",
        [{"op": "get", "base_url": MINIMAL_A2A_URL, "task_id": run_id}],
    )[0]
    assert after_restart["id"] == run_id
    assert _task_state(after_restart) == "TASK_STATE_COMPLETED"
    assert _task_output(after_restart) == MINIMAL_ARGS
    assert _task_metadata(after_restart)["runStatus"] == "completed"

    replay = _a2a_steps(
        "agent-operator",
        [
            {
                "op": "send",
                "base_url": MINIMAL_A2A_URL,
                "message_id": message_id,
                "text": "MINIMAL_OUTPUT: replay after container restart.",
            }
        ],
    )[0]
    assert replay["id"] == run_id
    assert _task_state(replay) == "TASK_STATE_COMPLETED"
    assert _runs_with_idempotency_key(message_id) == 1
    with api_client() as client:
        terminal = wait_terminal(client, run_id)
    assert terminal["status"] == "completed"
