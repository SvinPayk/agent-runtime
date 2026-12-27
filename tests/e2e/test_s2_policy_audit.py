"""S2 acceptance e2e against the running s2 compose stack and a scripted LLM stub.

Prerequisites (see README):
  - the s2 compose stack is up with MCP_MEMORY_URL=http://mcp-memory:3001/mcp and a
    non-empty dummy LLM_API_KEY, with LLM_BASE_URL pointing at the in-process stub
    (http://host.docker.internal:${LLM_STUB_PORT:-18089} on Docker Desktop);
  - real Postgres, real mcp-filesystem and real mcp-memory containers are used.
The test talks only to the public HTTP API, the CLI (thin HTTP client), the scripted LLM
stub and data-level checks (memory.jsonl in the named volume, psql as the app DB role).
"""

import json
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import pytest
from tests.support.fixtures import NOTES_OUTPUT_SCHEMA, assert_valid_output
from tests.support.llm_stub import RunningStub, start_stub

pytestmark = pytest.mark.e2e

BASE_URL = os.environ.get("AGENT_RUNTIME_URL", "http://127.0.0.1:8000").rstrip("/")
STUB_PORT = int(os.environ.get("LLM_STUB_PORT", "18089"))
REPO_ROOT = Path(__file__).resolve().parents[2]

FILESYSTEM_READ_TOOLS = {
    "list_directory",
    "directory_tree",
    "search_files",
    "read_text_file",
    "read_multiple_files",
    "get_file_info",
}
MEMORY_READ_TOOLS = {"search_nodes", "open_nodes", "read_graph"}
MEMORY_WRITE_TOOLS = {"create_entities", "add_observations"}
EXPOSED_TOOLS = FILESYSTEM_READ_TOOLS | MEMORY_READ_TOOLS | MEMORY_WRITE_TOOLS
FORBIDDEN_TOOLS = {
    "write_file",
    "append_file",
    "edit_file",
    "delete_file",
    "move_file",
    "create_directory",
    "delete_directory",
    "copy_file",
    "read_file",
    "read_media_file",
    "list_directory_with_sizes",
    "list_allowed_directories",
    "create_relations",
    "delete_entities",
    "delete_observations",
    "delete_relations",
    "policy_refusal",
}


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


def _client() -> httpx.Client:
    return httpx.Client(base_url=BASE_URL, timeout=20.0)


def _wait_for_status(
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


def _submit(client: httpx.Client, task: str) -> str:
    response = client.post(
        "/runs",
        json={
            "task": task,
            "idempotency_key": f"e2e-s2-{uuid4().hex}",
            "agent_id": "default",
        },
    )
    assert response.status_code == 202, response.text
    return str(cast(dict[str, object], response.json())["run_id"])


def _audit(client: httpx.Client, run_id: str) -> list[dict[str, object]]:
    response = client.get(f"/runs/{run_id}/audit")
    assert response.status_code == 200, response.text
    return [cast(dict[str, object], item) for item in response.json()]


def _pending_hitl_for_run(client: httpx.Client, run_id: str) -> list[dict[str, object]]:
    response = client.get("/hitl", params={"status": "pending"})
    assert response.status_code == 200, response.text
    items = [cast(dict[str, object], item) for item in response.json()]
    return [item for item in items if item["run_id"] == run_id]


def _compose_exec(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", "--profile", "s2", "exec", "-T", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _memory_jsonl_state() -> str:
    result = _compose_exec(
        "mcp-memory",
        "sh",
        "-c",
        "if [ -f /data/memory.jsonl ]; then wc -c < /data/memory.jsonl; else echo MISSING; fi",
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    return result.stdout.strip()


def _assert_memory_empty() -> None:
    state = _memory_jsonl_state()
    assert state in ("MISSING", "0"), f"memory.jsonl must stay empty, got {state!r} bytes"


def _psql_as_app(sql: str) -> subprocess.CompletedProcess[str]:
    script = (
        'PGPASSWORD="$POSTGRES_APP_PASSWORD" psql -v ON_ERROR_STOP=1 '
        '-U "$POSTGRES_APP_USER" -d "$POSTGRES_DB" -Atc ' + shlex.quote(sql)
    )
    return _compose_exec("postgres", "sh", "-c", script)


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


def _tool_names(request_body: dict[str, object]) -> set[str]:
    tools = request_body.get("tools")
    names: set[str] = set()
    if not isinstance(tools, list):
        return names
    for tool in cast(list[object], tools):
        if not isinstance(tool, dict):
            continue
        function = cast(dict[str, object], tool).get("function")
        if isinstance(function, dict):
            name = cast(dict[str, object], function).get("name")
            if isinstance(name, str):
                names.add(name)
    return names


def _assert_model_sees_only_exposed_tools(request_body: dict[str, object]) -> None:
    visible = _tool_names(request_body)
    assert visible >= FILESYSTEM_READ_TOOLS
    assert visible >= MEMORY_READ_TOOLS | MEMORY_WRITE_TOOLS
    assert visible <= EXPOSED_TOOLS | {"final_result"}
    assert visible & FORBIDDEN_TOOLS == set()


def _assert_valid_notes_output(run: dict[str, object]) -> dict[str, object]:
    output = cast(dict[str, object], run["output"])
    assert_valid_output(NOTES_OUTPUT_SCHEMA, output)
    return output


def test_ready_checks_database_mcp_servers_and_nacos() -> None:
    with _client() as client:
        response = client.get("/ready")

    assert response.status_code == 200, response.text
    body = cast(dict[str, object], response.json())
    assert body["status"] == "ready"
    checks = cast(dict[str, object], body["checks"])
    # On s2.5 the public API belongs to agent-operator (profile selects filesystem only);
    # agent-default's both-MCP readiness is covered by test_s25_multi_agent_containers.py.
    assert {"database", "mcp_filesystem", "nacos"} <= set(checks)
    for name in ("database", "mcp_filesystem", "mcp_memory", "nacos"):
        if name in checks:
            assert checks[name] == "ok", (name, checks)
    assert all(value == "ok" for value in checks.values())


def test_write_attempt_pauses_for_approval_and_does_not_touch_memory(stub: RunningStub) -> None:
    task = "S2_WRITE_APPROVAL: read existing graph and save Dune to the knowledge graph."
    with _client() as client:
        run_id = _submit(client, task)
        run = _wait_for_status(client, run_id, {"waiting_hitl"})

        assert run["status"] == "waiting_hitl"
        assert run["output"] is None
        assert run["error"] is None
        assert run["finished_at"] is None

        pending = _pending_hitl_for_run(client, run_id)
        assert len(pending) == 1
        item = pending[0]
        assert item["kind"] == "approval"
        assert item["status"] == "pending"
        assert item["tool_name"] == "create_entities"
        assert item["tool_call_id"] == "call_s2_create"
        assert item["response"] is None
        assert item["decided_by"] is None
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

        events = _audit(client, run_id)

    _assert_memory_empty()
    request_body = stub.state.snapshot()
    assert len(request_body) == 1, "write attempt pauses after the first model turn"
    _assert_model_sees_only_exposed_tools(request_body[0])

    event_types = [str(event["event_type"]) for event in events]
    assert event_types[0] == "run.created"
    assert "policy.approval_required" in event_types
    assert "hitl.requested" in event_types
    assert "policy.denied" not in event_types
    assert "tool.called" in event_types
    called_tools = [event["tool_name"] for event in events if event["event_type"] == "tool.called"]
    assert called_tools == ["search_nodes"]
    approval_event = next(
        event for event in events if event["event_type"] == "policy.approval_required"
    )
    assert approval_event["actor"] == "runtime"
    assert approval_event["run_id"] == run_id
    assert approval_event["tool_name"] == "create_entities"
    assert approval_event["hitl_request_id"] == item["id"]
    assert approval_event["task_id"] == events[0]["task_id"]
    assert str(approval_event["task_id"]).startswith("e2e-s2-")
    approval_payload = cast(dict[str, object], approval_event["payload"])
    assert approval_payload["risk_tier"] == "non_idempotent_write"
    assert approval_payload["policy"] == "require_approval"
    assert approval_payload["tool_call_id"] == "call_s2_create"
    assert "S2 observation" not in json.dumps(events)

    hitl_event = next(event for event in events if event["event_type"] == "hitl.requested")
    assert hitl_event["hitl_request_id"] == item["id"]
    assert hitl_event["tool_name"] == "create_entities"

    inbox = _run_cli("inbox")
    assert inbox.returncode == 0, inbox.stderr
    inbox_items = [cast(dict[str, object], entry) for entry in json.loads(inbox.stdout)]
    assert any(entry["id"] == item["id"] for entry in inbox_items)

    audit_cli = _run_cli("audit", run_id)
    assert audit_cli.returncode == 0, audit_cli.stderr
    assert json.loads(audit_cli.stdout) == events
    assert _run_cli("audit", "00000000-0000-4000-8000-999999999999").returncode == 1

    # Still waiting and pending: S2 does not resume approvals yet.
    with _client() as client:
        still = _wait_for_status(client, run_id, {"waiting_hitl"}, timeout_s=5.0)
        assert still["status"] == "waiting_hitl"
        assert len(_pending_hitl_for_run(client, run_id)) == 1
    _assert_memory_empty()


def test_read_calls_to_both_servers_emit_tool_called_and_complete(
    stub: RunningStub,
) -> None:
    task = "S2_READ: read the memory graph and the books note, then return a NotesReport."
    with _client() as client:
        run_id = _submit(client, task)
        terminal = _wait_for_status(client, run_id, {"completed", "failed"})
        events = _audit(client, run_id)

    assert terminal["status"] == "completed", terminal
    assert terminal["error"] is None
    output = _assert_valid_notes_output(terminal)
    assert output["sources"]
    _assert_memory_empty()

    requests = stub.state.snapshot()
    assert len(requests) == 2
    for request in requests:
        _assert_model_sees_only_exposed_tools(request)

    event_types = [str(event["event_type"]) for event in events]
    assert event_types[0] == "run.created"
    assert "policy.approval_required" not in event_types
    assert "policy.denied" not in event_types
    called = [event for event in events if event["event_type"] == "tool.called"]
    assert {event["tool_name"] for event in called} == {"read_graph", "read_text_file"}
    for event in called:
        assert event["actor"] == event["tool_name"]
        payload = cast(dict[str, object], event["payload"])
        assert payload["decision"] == "allow"
        assert payload["risk_tier"] == "read_only"
    assert [event["id"] for event in events] == sorted(int(str(event["id"])) for event in events)


def test_unknown_denied_and_human_hidden_tools_are_not_exposed_and_return_structured_refusal(
    stub: RunningStub,
) -> None:
    task = "S2_DENIED: try delete_entities and write_file."
    with _client() as client:
        run_id = _submit(client, task)
        terminal = _wait_for_status(client, run_id, {"completed", "failed"})
        events = _audit(client, run_id)

    assert terminal["status"] == "completed", terminal
    assert _assert_valid_notes_output(terminal)["sources"]

    requests = stub.state.snapshot()
    assert len(requests) == 2
    _assert_model_sees_only_exposed_tools(requests[0])
    # The model saw structured refusals as tool results on the next turn.
    second = requests[1]
    messages = cast(list[object], second["messages"])
    tool_messages = [
        cast(dict[str, object], message)
        for message in messages
        if isinstance(message, dict) and cast(dict[str, object], message).get("role") == "tool"
    ]
    assert len(tool_messages) == 2
    refusals: list[dict[str, object]] = []
    for message in tool_messages:
        content = message.get("content")
        parsed: object = json.loads(content) if isinstance(content, str) else content
        assert isinstance(parsed, dict)
        refusals.append(cast(dict[str, object], parsed))
    by_tool = {str(refusal["tool"]): refusal for refusal in refusals}
    assert set(by_tool) == {"delete_entities", "write_file"}
    for refusal in refusals:
        assert set(refusal) == {"tool", "code", "message", "next_action"}
        assert refusal["code"] == "unknown_tool"
        assert isinstance(refusal["message"], str)
        assert refusal["message"]
        assert isinstance(refusal["next_action"], str)
        assert refusal["next_action"]

    event_types = [str(event["event_type"]) for event in events]
    assert event_types[0] == "run.created"
    denied = [event for event in events if event["event_type"] == "policy.denied"]
    assert {event["tool_name"] for event in denied} == {"delete_entities", "write_file"}
    for event in denied:
        payload = cast(dict[str, object], event["payload"])
        assert payload["reason"] == "unknown_tool"
        assert payload["decision"] == "deny"
    assert not any(event["event_type"] == "tool.called" for event in events)
    _assert_memory_empty()
    assert not (REPO_ROOT / "notes" / "forbidden.md").exists()


def test_write_args_with_nul_byte_are_sanitized_before_jsonb_storage(
    stub: RunningStub,
) -> None:
    task = "S2_NUL_WRITE: add an observation with a NUL byte."
    with _client() as client:
        run_id = _submit(client, task)
        run = _wait_for_status(client, run_id, {"waiting_hitl"})
        assert run["status"] == "waiting_hitl"
        response = client.get("/hitl", params={"status": "pending"})
        items = [
            cast(dict[str, object], item)
            for item in response.json()
            if cast(dict[str, object], item)["run_id"] == run_id
        ]
        events = _audit(client, run_id)

    assert response.status_code == 200
    assert len(items) == 1
    item = items[0]
    assert item["tool_name"] == "add_observations"
    payload = cast(dict[str, object], item["payload"])
    assert payload == {"args": {"observations": [{"entityName": "Dune", "contents": ["nulbyte"]}]}}
    assert "\\u0000" not in json.dumps(response.json())
    assert any(event["event_type"] == "policy.approval_required" for event in events)
    _assert_memory_empty()


def test_application_role_cannot_update_or_delete_audit_events(stub: RunningStub) -> None:
    task = "Read the notes in /data and build a NotesReport."
    with _client() as client:
        run_id = _submit(client, task)
        _wait_for_status(client, run_id, {"completed", "failed"})
        events = _audit(client, run_id)
    first_event = events[0]
    event_id = int(str(first_event["id"]))
    assert first_event["actor"] == "user"

    select_result = _psql_as_app(f"SELECT actor FROM audit_events WHERE id = {event_id}")
    assert select_result.returncode == 0, f"{select_result.stdout}\n{select_result.stderr}"
    assert select_result.stdout.strip() == "user"

    update_result = _psql_as_app(
        f"UPDATE audit_events SET actor = 'tampered' WHERE id = {event_id}"
    )
    assert update_result.returncode != 0
    assert "permission denied" in (update_result.stdout + update_result.stderr).lower()

    delete_result = _psql_as_app(f"DELETE FROM audit_events WHERE id = {event_id}")
    assert delete_result.returncode != 0
    assert "permission denied" in (delete_result.stdout + delete_result.stderr).lower()

    after = _psql_as_app(f"SELECT actor, count(*) OVER () FROM audit_events WHERE id = {event_id}")
    assert after.returncode == 0, f"{after.stdout}\n{after.stderr}"
    assert after.stdout.strip().startswith("user|")
