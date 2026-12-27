"""S2.5b-8 e2e: HITL during A2A delegation (INPUT_REQUIRED, parent pause, idempotency, restart)."""

import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import pytest
from tests.support.e2e import (
    api_client,
    instruction_text,
    psql_as_app,
    run_audit,
    submit_run,
)
from tests.support.fixtures import (
    COORDINATOR_AGENT_ID,
    COORDINATOR_PROMPT_MARKER,
    DEMO_PROMPT_MARKER,
)
from tests.support.llm_stub import RunningStub, start_stub

pytestmark = pytest.mark.e2e

BASE_URL = os.environ.get("AGENT_RUNTIME_URL", "http://127.0.0.1:8000").rstrip("/")
STUB_PORT = int(os.environ.get("LLM_STUB_PORT", "18089"))
A2A_PORT = int(os.environ.get("A2A_PORT", "8001"))
DEFAULT_A2A_URL = f"http://agent-default:{A2A_PORT}"
REPO_ROOT = Path(__file__).resolve().parents[2]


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


def _wait_ready(service: str, timeout_s: float = 90.0) -> dict[str, object]:
    script = """
import json, urllib.request
with urllib.request.urlopen("http://127.0.0.1:8000/ready", timeout=5) as response:
    print(json.dumps({"status": response.status, "body": json.loads(response.read().decode())}))
"""
    deadline = time.monotonic() + timeout_s
    last: object = None
    while time.monotonic() < deadline:
        try:
            result = _exec_python(service, script)
        except AssertionError as exc:
            last = str(exc)
        else:
            last = result
            body = result.get("body")
            if (
                result.get("status") == 200
                and isinstance(body, dict)
                and cast(dict[str, object], body).get("status") == "ready"
            ):
                return cast(dict[str, object], body)
        time.sleep(0.5)
    raise AssertionError(f"{service} /ready did not reach 200 in {timeout_s}s: {last}")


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


def _task_state(task: Mapping[str, object]) -> str:
    status = cast(Mapping[str, object], task["status"])
    return str(status["state"])


def _task_metadata(task: Mapping[str, object]) -> dict[str, object]:
    metadata = task.get("metadata")
    assert isinstance(metadata, dict), task
    return cast(dict[str, object], metadata)


def _wait_run_status(
    client: httpx.Client, run_id: str, expected: set[str], timeout_s: float = 60.0
) -> dict[str, object]:
    deadline = time.monotonic() + timeout_s
    last: dict[str, object] = {}
    while time.monotonic() < deadline:
        response = client.get(f"/runs/{run_id}")
        assert response.status_code == 200, response.text
        body = cast(dict[str, object], response.json())
        last = body
        if str(body["status"]) in expected:
            return body
        time.sleep(0.2)
    raise AssertionError(f"Run {run_id} did not reach {expected} in {timeout_s}s; last: {last}")


def _pending_hitl_for_run(client: httpx.Client, run_id: str) -> list[dict[str, object]]:
    response = client.get("/hitl", params={"status": "pending"})
    assert response.status_code == 200, response.text
    return [
        cast(dict[str, object], item)
        for item in cast(list[object], response.json())
        if cast(dict[str, object], item)["run_id"] == run_id
    ]


def _assert_pending_approval(client: httpx.Client, child_id: str) -> dict[str, object]:
    pending = _pending_hitl_for_run(client, child_id)
    assert len(pending) == 1, pending
    item = pending[0]
    assert item["kind"] == "approval"
    assert item["status"] == "pending"
    assert item["run_id"] == child_id
    assert item["tool_name"] == "create_entities"
    assert item["tool_call_id"] == "call_s2_create"
    assert item["response"] is None
    assert item["decided_by"] is None
    assert item["resolved_at"] is None
    payload = cast(dict[str, object], item["payload"])
    assert payload == {
        "args": {
            "entities": [
                {
                    "name": "S2Dune",
                    "entityType": "book",
                    "observations": ["S2 observation that must not be written"],
                }
            ]
        }
    }
    created_at = datetime.fromisoformat(str(item["created_at"]))
    expires_at = datetime.fromisoformat(str(item["expires_at"]))
    assert expires_at - created_at == timedelta(hours=24)
    return item


def _delegation_tool_events(audit: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        event
        for event in audit
        if event["event_type"] == "tool.called" and event["tool_name"] == "delegate_to_agent"
    ]


def _wait_delegation_tool_events(
    client: httpx.Client, parent_id: str, timeout_s: float = 30.0
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    deadline = time.monotonic() + timeout_s
    audit: list[dict[str, object]] = []
    while time.monotonic() < deadline:
        audit = run_audit(client, parent_id)
        tool_events = _delegation_tool_events(audit)
        if tool_events:
            return audit, tool_events
        time.sleep(0.2)
    raise AssertionError(f"parent Run {parent_id} has no delegate_to_agent audit event: {audit}")


def _memory_jsonl_state() -> str:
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


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "AGENT_RUNTIME_URL": BASE_URL, "PYDANTIC_AI_NO_BANNER": "1"}
    return subprocess.run(
        [sys.executable, "-m", "agent_runtime.cli", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _runs_with_idempotency_key(key: str) -> int:
    result = psql_as_app(f"SELECT count(*) FROM runs WHERE task_id = {_sql_literal(key)}")
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    return int(result.stdout.strip())


def _child_task_id(child_id: str) -> str:
    result = psql_as_app(f"SELECT task_id FROM runs WHERE id = {_sql_literal(child_id)}")
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    value = result.stdout.strip()
    assert value, f"child Run {child_id} has no task_id"
    return value


def _child_run_count(parent_id: str, agent_id: str) -> int:
    result = psql_as_app(
        "SELECT count(*) FROM runs WHERE parent_run_id = "
        f"{_sql_literal(parent_id)} AND agent_id = {_sql_literal(agent_id)}"
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    return int(result.stdout.strip())


@dataclass(frozen=True, slots=True)
class HitlDelegationScenario:
    task: str
    parent_key: str
    parent: dict[str, object]
    child: dict[str, object]
    parent_audit: list[dict[str, object]]
    tool_events: list[dict[str, object]]
    child_audit: list[dict[str, object]]
    parent_id: str


def _start_hitl_delegation(client: httpx.Client, marker: str) -> HitlDelegationScenario:
    task = (
        "COORDINATE_DELEGATE agent=default "
        f"task=S2_WRITE_APPROVAL: save Dune to the graph for {marker}."
    )
    parent_key = f"e2e-hitl-delegation-{marker}"
    submitted = submit_run(
        client,
        task=task,
        idempotency_key=parent_key,
        agent_id=str(COORDINATOR_AGENT_ID),
    )
    assert submitted.status_code == 202, submitted.text
    parent_id = str(cast(dict[str, object], submitted.json())["run_id"])
    parent = _wait_run_status(client, parent_id, {"waiting_hitl"}, timeout_s=90.0)
    parent_audit, tool_events = _wait_delegation_tool_events(client, parent_id)
    assert len(tool_events) == 1, parent_audit
    tool_payload = cast(dict[str, object], tool_events[0]["payload"])
    child_id = str(tool_payload["child_run_id"])
    child = _wait_run_status(client, child_id, {"waiting_hitl"}, timeout_s=60.0)
    _assert_pending_approval(client, child_id)
    child_audit = run_audit(client, child_id)
    return HitlDelegationScenario(
        task=task,
        parent_key=parent_key,
        parent=parent,
        child=child,
        parent_audit=parent_audit,
        tool_events=tool_events,
        child_audit=child_audit,
        parent_id=parent_id,
    )


def test_coordinator_delegation_child_write_approval_pauses_parent_and_child(
    stub: RunningStub,
) -> None:
    ready = _wait_ready("agent-coordinator")
    assert ready["status"] == "ready", ready
    marker = uuid4().hex[:8]

    with api_client() as client:
        memory_before = _memory_jsonl_state()
        scenario = _start_hitl_delegation(client, marker)
        task = scenario.task
        parent_key = scenario.parent_key
        parent = scenario.parent
        child = scenario.child
        parent_audit = scenario.parent_audit
        child_audit = scenario.child_audit
        parent_id = scenario.parent_id
        tool_event = scenario.tool_events[0]
        tool_payload = cast(dict[str, object], tool_event["payload"])
        child_id = str(child["run_id"])
        assert child_id == str(tool_payload["child_run_id"])
        pending_item = _assert_pending_approval(client, child_id)
        assert _pending_hitl_for_run(client, parent_id) == []

        inbox = _run_cli("inbox")
        assert inbox.returncode == 0, inbox.stderr
        inbox_items = [cast(dict[str, object], entry) for entry in json.loads(inbox.stdout)]
        assert any(
            entry["id"] == pending_item["id"] and entry["run_id"] == child_id
            for entry in inbox_items
        )
        child_status_cli = _run_cli("status", child_id)
        assert child_status_cli.returncode == 0, child_status_cli.stderr
        child_cli = cast(dict[str, object], json.loads(child_status_cli.stdout))
        assert child_cli["status"] == "waiting_hitl"
        assert child_cli["agent_id"] == "default"
        assert child_cli["parent_run_id"] == parent_id
        assert child_cli["output"] is None
        parent_audit_cli = _run_cli("audit", parent_id)
        assert parent_audit_cli.returncode == 0, parent_audit_cli.stderr
        assert json.loads(parent_audit_cli.stdout) == parent_audit
        child_audit_cli = _run_cli("audit", child_id)
        assert child_audit_cli.returncode == 0, child_audit_cli.stderr
        assert json.loads(child_audit_cli.stdout) == child_audit

        parent_requests = stub.state.snapshot()
        memory_after_scenario = _memory_jsonl_state()

        child_task_id = _child_task_id(child_id)
        requests_before_replay = len(parent_requests)
        replay_tasks = _a2a_steps(
            "agent-operator",
            [
                {
                    "op": "send",
                    "base_url": DEFAULT_A2A_URL,
                    "message_id": child_task_id,
                    "text": "S2_WRITE_APPROVAL: replay must not create a second Run.",
                },
                {
                    "op": "send",
                    "base_url": DEFAULT_A2A_URL,
                    "message_id": f"a2a-hitl-meta-{uuid4().hex}",
                    "metadata": {"idempotency_key": child_task_id},
                    "text": "S2_WRITE_APPROVAL: metadata replay must not create a second Run.",
                },
                {"op": "get", "base_url": DEFAULT_A2A_URL, "task_id": child_id},
            ],
        )
        for replayed in replay_tasks:
            assert replayed["id"] == child_id
            assert _task_state(replayed) == "TASK_STATE_INPUT_REQUIRED"
            assert _task_metadata(replayed)["runStatus"] == "waiting_hitl"
            assert "artifacts" not in replayed or replayed["artifacts"] == []
        assert _runs_with_idempotency_key(child_task_id) == 1
        assert len(_pending_hitl_for_run(client, child_id)) == 1
        assert _pending_hitl_for_run(client, parent_id) == []
        child_audit_replay = run_audit(client, child_id)
        created_events = [
            event for event in child_audit_replay if event["event_type"] == "run.created"
        ]
        assert len(created_events) == 1
        assert [event["id"] for event in child_audit_replay] == [
            event["id"] for event in child_audit
        ]

        parent_replay = submit_run(
            client,
            task=task,
            idempotency_key=parent_key,
            agent_id=str(COORDINATOR_AGENT_ID),
        )
        assert parent_replay.status_code == 200, parent_replay.text
        assert str(cast(dict[str, object], parent_replay.json())["run_id"]) == parent_id
        assert _child_run_count(parent_id, "default") == 1
        assert len(_pending_hitl_for_run(client, child_id)) == 1
        assert _pending_hitl_for_run(client, parent_id) == []
        assert run_audit(client, parent_id) == parent_audit
        assert len(stub.state.snapshot()) == requests_before_replay

    assert parent["status"] == "waiting_hitl", parent
    assert parent["agent_id"] == COORDINATOR_AGENT_ID
    assert parent["parent_run_id"] is None
    assert parent["output"] is None
    assert parent["error"] is None
    assert parent["finished_at"] is None

    assert child["status"] == "waiting_hitl", child
    assert child["agent_id"] == "default"
    assert child["parent_run_id"] == parent_id
    assert child["output"] is None
    assert child["error"] is None
    assert child["finished_at"] is None

    parent_event_types = [str(event["event_type"]) for event in parent_audit]
    assert parent_event_types[0] == "run.created"
    assert "policy.approval_required" not in parent_event_types
    assert "hitl.requested" not in parent_event_types
    assert "policy.denied" not in parent_event_types
    parent_created = cast(dict[str, object], parent_audit[0]["payload"])
    assert parent_created["agent_id"] == COORDINATOR_AGENT_ID
    assert "parent_run_id" not in parent_created
    assert tool_event["actor"] == "delegate_to_agent"
    assert tool_payload == {
        "decision": "allow",
        "risk_tier": "idempotent_write",
        "target_agent_id": "default",
        "child_run_id": child_id,
        "task_id": child_id,
        "delegation_ok": False,
        "child_status": "waiting_hitl",
        "error_code": "child_waiting_hitl",
    }

    child_event_types = [str(event["event_type"]) for event in child_audit]
    assert child_event_types[0] == "run.created"
    assert "policy.approval_required" in child_event_types
    assert "hitl.requested" in child_event_types
    assert "policy.denied" not in child_event_types
    child_created_events = [event for event in child_audit if event["event_type"] == "run.created"]
    assert len(child_created_events) == 1
    child_created = cast(dict[str, object], child_created_events[0]["payload"])
    assert child_created["agent_id"] == "default"
    assert child_created["parent_run_id"] == parent_id
    assert str(child_created_events[0]["run_id"]) == child_id
    called_tools = [
        str(event["tool_name"]) for event in child_audit if event["event_type"] == "tool.called"
    ]
    assert called_tools == ["search_nodes"]
    approval_event = next(
        event for event in child_audit if event["event_type"] == "policy.approval_required"
    )
    assert approval_event["actor"] == "runtime"
    assert approval_event["run_id"] == child_id
    assert approval_event["tool_name"] == "create_entities"
    assert approval_event["hitl_request_id"] == pending_item["id"]
    approval_payload = cast(dict[str, object], approval_event["payload"])
    assert approval_payload["risk_tier"] == "non_idempotent_write"
    assert approval_payload["policy"] == "require_approval"
    assert approval_payload["tool_call_id"] == "call_s2_create"
    hitl_event = next(event for event in child_audit if event["event_type"] == "hitl.requested")
    assert hitl_event["hitl_request_id"] == pending_item["id"]
    assert hitl_event["tool_name"] == "create_entities"
    assert "S2 observation" not in json.dumps(child_audit)

    assert memory_before in ("MISSING", "0")
    assert memory_after_scenario == memory_before
    assert memory_after_scenario in ("MISSING", "0")

    stub_requests = stub.state.snapshot()
    matching = [
        request for request in stub_requests if marker in json.dumps(request, ensure_ascii=False)
    ]
    assert len(matching) == 2, "coordinator and child each get exactly one model turn"
    coordinator_requests = [
        request for request in matching if COORDINATOR_PROMPT_MARKER in instruction_text(request)
    ]
    child_requests = [
        request for request in matching if DEMO_PROMPT_MARKER in instruction_text(request)
    ]
    assert len(coordinator_requests) == 1
    assert len(child_requests) == 1


def test_hitl_delegation_state_survives_container_restart(stub: RunningStub) -> None:
    _wait_ready("agent-coordinator")
    marker = uuid4().hex[:8]
    with api_client() as client:
        memory_before = _memory_jsonl_state()
        scenario = _start_hitl_delegation(client, marker)
        task = scenario.task
        parent_key = scenario.parent_key
        child = scenario.child
        parent_audit = scenario.parent_audit
        child_audit = scenario.child_audit
        parent_id = scenario.parent_id
        tool_payload = cast(dict[str, object], scenario.tool_events[0]["payload"])
        child_id = str(child["run_id"])
        assert str(tool_payload["child_run_id"]) == child_id
        pending_item = _assert_pending_approval(client, child_id)
        assert _pending_hitl_for_run(client, parent_id) == []

    restarted = _compose("restart", "agent-default", "agent-coordinator", timeout=120)
    assert restarted.returncode == 0, f"{restarted.stdout}\n{restarted.stderr}"
    _wait_ready("agent-default")
    _wait_ready("agent-coordinator")

    with api_client() as client:
        parent_after = _wait_run_status(client, parent_id, {"waiting_hitl"}, timeout_s=10.0)
        child_after = _wait_run_status(client, child_id, {"waiting_hitl"}, timeout_s=10.0)
        task_after = _a2a_steps(
            "agent-operator",
            [{"op": "get", "base_url": DEFAULT_A2A_URL, "task_id": child_id}],
        )[0]
        assert task_after["id"] == child_id
        assert _task_state(task_after) == "TASK_STATE_INPUT_REQUIRED"
        assert _task_metadata(task_after)["runStatus"] == "waiting_hitl"
        assert "artifacts" not in task_after or task_after["artifacts"] == []
        pending_after = _assert_pending_approval(client, child_id)
        assert pending_after["id"] == pending_item["id"]
        assert _pending_hitl_for_run(client, parent_id) == []
        assert run_audit(client, parent_id) == parent_audit
        assert run_audit(client, child_id) == child_audit

        child_task_id = _child_task_id(child_id)
        replay = _a2a_steps(
            "agent-operator",
            [
                {
                    "op": "send",
                    "base_url": DEFAULT_A2A_URL,
                    "message_id": child_task_id,
                    "text": "S2_WRITE_APPROVAL: replay after container restart.",
                }
            ],
        )[0]
        assert replay["id"] == child_id
        assert _task_state(replay) == "TASK_STATE_INPUT_REQUIRED"
        assert _task_metadata(replay)["runStatus"] == "waiting_hitl"
        assert _runs_with_idempotency_key(child_task_id) == 1
        assert len(_pending_hitl_for_run(client, child_id)) == 1

        parent_replay = submit_run(
            client,
            task=task,
            idempotency_key=parent_key,
            agent_id=str(COORDINATOR_AGENT_ID),
        )
        assert parent_replay.status_code == 200, parent_replay.text
        assert str(cast(dict[str, object], parent_replay.json())["run_id"]) == parent_id

    assert parent_after["status"] == "waiting_hitl"
    assert parent_after["output"] is None
    assert parent_after["error"] is None
    assert child_after["status"] == "waiting_hitl"
    assert child_after["output"] is None
    assert child_after["error"] is None
    assert _memory_jsonl_state() == memory_before
    assert memory_before in ("MISSING", "0")
    matching = [
        request
        for request in stub.state.snapshot()
        if marker in json.dumps(request, ensure_ascii=False)
    ]
    assert len(matching) == 2, "restart and replays must not call the LLM again"
