"""S4 Durable Approval e2e against the running s4 compose stack and a scripted LLM stub.

Prerequisites (see README):
  - the s4 compose stack is up with the production tool registry, real mcp-filesystem and
    real mcp-memory, and a scripted LLM stub at LLM_BASE_URL (host.docker.internal:18089):
      LLM_BASE_URL=http://host.docker.internal:18089
      LLM_API_KEY=stub-key
      MCP_SERVERS=filesystem=http://mcp-filesystem:3001/mcp,memory=http://mcp-memory:3001/mcp
      TOOLS_CONFIG_PATH=config/tools.yaml
    docker compose --profile s4 up -d --build --wait
  - the test starts the scripted LLM stub in-process; the container reaches it through
    host.docker.internal.
The test talks to the public HTTP API/CLI, the stub and data-level checks (memory.jsonl in
the named volume, psql as the restricted application role). The restart scenario really runs
`docker kill` against the agent-runtime container followed by `docker compose up -d --wait`.
"""

import json
import os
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
from tests.support.e2e import BASE_URL, psql_as_app, submit_run
from tests.support.fixtures import NOTES_OUTPUT_SCHEMA, assert_valid_output
from tests.support.llm_stub import RunningStub, start_stub, tool_messages_text

pytestmark = pytest.mark.e2e

STUB_PORT = int(os.environ.get("LLM_STUB_PORT", "18089"))
REPO_ROOT = Path(__file__).resolve().parents[2]
EXPOSED_MEMORY_WRITE_TYPES = {"create_entities", "add_observations"}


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


def _wait_for_ready(timeout_s: float = 90.0) -> None:
    deadline = time.monotonic() + timeout_s
    last: object = None
    while time.monotonic() < deadline:
        try:
            with _client() as client:
                response = client.get("/ready")
            last = (response.status_code, response.text)
            if response.status_code == 200:
                return
        except httpx.HTTPError as exc:
            last = str(exc)
        time.sleep(0.5)
    raise AssertionError(f"Agent Runtime did not become ready in {timeout_s}s; last: {last}")


def _submit(client: httpx.Client, task: str) -> tuple[str, str]:
    key = f"e2e-s4-{uuid4().hex}"
    response = submit_run(client, task=task, idempotency_key=key, agent_id="default")
    assert response.status_code == 202, response.text
    body = cast(dict[str, object], response.json())
    return str(body["run_id"]), key


def _hitl_queue(client: httpx.Client, status: str) -> list[dict[str, object]]:
    response = client.get("/hitl", params={"status": status})
    assert response.status_code == 200, response.text
    return [cast(dict[str, object], item) for item in response.json()]


def _hitl_for_run(
    client: httpx.Client, run_id: str, status: str = "pending"
) -> list[dict[str, object]]:
    return [item for item in _hitl_queue(client, status) if item["run_id"] == run_id]


def _wait_for_pending_hitl(
    client: httpx.Client,
    run_id: str,
    *,
    kind: str,
    timeout_s: float = 60.0,
) -> dict[str, object]:
    deadline = time.monotonic() + timeout_s
    last: list[dict[str, object]] = []
    while time.monotonic() < deadline:
        last = _hitl_for_run(client, run_id)
        matching = [item for item in last if item["kind"] == kind]
        if len(matching) == 1:
            return matching[0]
        time.sleep(0.2)
    raise AssertionError(
        f"Run {run_id} did not get one pending {kind} HITL in {timeout_s}s; last: {last}"
    )


def _event_types(events: list[dict[str, object]]) -> list[str]:
    return [str(event["event_type"]) for event in events]


def _audit(client: httpx.Client, run_id: str) -> list[dict[str, object]]:
    response = client.get(f"/runs/{run_id}/audit")
    assert response.status_code == 200, response.text
    return [cast(dict[str, object], item) for item in response.json()]


def _compose(*args: str, timeout: int = 240) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", "--profile", "s4", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _compose_exec(*args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return _compose("exec", "-T", *args, timeout=timeout)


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


def _psql(sql: str) -> subprocess.CompletedProcess[str]:
    return psql_as_app(sql, profile="s4")


def _select_json_rows(sql: str) -> list[dict[str, object]]:
    result = _psql(sql)
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    rows: list[dict[str, object]] = []
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if stripped:
            parsed: object = json.loads(stripped)
            assert isinstance(parsed, dict), parsed
            rows.append(cast(dict[str, object], parsed))
    return rows


def _hitl_rows(run_id: str) -> list[dict[str, object]]:
    return _select_json_rows(
        "SELECT row_to_json(t)::text FROM hitl_requests t "
        f"WHERE run_id = '{run_id}' ORDER BY created_at"
    )


def _ledger_rows(task_id: str) -> list[dict[str, object]]:
    return _select_json_rows(
        "SELECT row_to_json(t)::text FROM tool_ledger t "
        f"WHERE task_id = '{task_id}' ORDER BY claimed_at"
    )


def _run_row(run_id: str) -> dict[str, object]:
    rows = _select_json_rows(f"SELECT row_to_json(t)::text FROM runs t WHERE id = '{run_id}'")
    assert len(rows) == 1, rows
    return rows[0]


def _container_started_at(container_id: str) -> str:
    inspected = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.StartedAt}}", container_id],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert inspected.returncode == 0, inspected.stderr
    return inspected.stdout.strip()


def _kill_and_restart_runtime() -> None:
    listed = _compose("ps", "-q", "agent-runtime")
    assert listed.returncode == 0, listed.stderr
    container_id = listed.stdout.strip()
    assert container_id, "agent-runtime container is not running"
    started_before = _container_started_at(container_id)
    killed = subprocess.run(
        ["docker", "kill", container_id],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert killed.returncode == 0, killed.stderr
    up = _compose("up", "-d", "--wait", timeout=240)
    assert up.returncode == 0, f"{up.stdout}\n{up.stderr}"
    _wait_for_ready()
    listed_after = _compose("ps", "-q", "agent-runtime")
    assert listed_after.returncode == 0, listed_after.stderr
    container_after = listed_after.stdout.strip()
    assert container_after, "agent-runtime container is not running after restart"
    started_after = _container_started_at(container_after)
    assert started_after != started_before


def _memory_lines() -> list[str]:
    result = _compose_exec(
        "mcp-memory",
        "sh",
        "-c",
        "if [ -f /data/memory.jsonl ]; then cat /data/memory.jsonl; fi",
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _memory_records_for(entity_name: str) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for line in _memory_lines():
        if entity_name not in line:
            continue
        parsed: object = json.loads(line)
        assert isinstance(parsed, dict), parsed
        records.append(cast(dict[str, object], parsed))
    return records


def _assert_valid_notes(run: dict[str, object]) -> dict[str, object]:
    output = cast(dict[str, object], run["output"])
    assert_valid_output(NOTES_OUTPUT_SCHEMA, output)
    return output


def test_s4_stack_is_ready_with_both_mcp_servers() -> None:
    with _client() as client:
        response = client.get("/ready")
    assert response.status_code == 200, response.text
    body = cast(dict[str, object], response.json())
    assert body["status"] == "ready"
    checks = cast(dict[str, object], body["checks"])
    assert checks["database"] == "ok"
    assert checks["mcp_filesystem"] == "ok"
    assert checks["mcp_memory"] == "ok"
    assert checks["nacos"] == "ok"


def test_approval_survives_runtime_kill_and_approve_then_confirm_completes_once(
    stub: RunningStub,
) -> None:
    token = uuid4().hex[:12]
    entity_name = f"S4Entity-{token}"
    task = f"S4_WRITE:{token}: save the entity to the knowledge graph"
    with _client() as client:
        run_id, key = _submit(client, task)
        waiting = _wait_for_status(client, run_id, {"waiting_hitl"})
        assert waiting["status"] == "waiting_hitl"
        assert waiting["output"] is None
        assert waiting["error"] is None
        assert waiting["finished_at"] is None

        pending = _hitl_for_run(client, run_id)
        assert len(pending) == 1
        item = pending[0]
        hitl_id = str(item["id"])
        assert item["kind"] == "approval"
        assert item["status"] == "pending"
        assert item["tool_name"] in EXPOSED_MEMORY_WRITE_TYPES
        assert item["tool_call_id"] == "call_s4_create"
        assert item["response"] is None
        assert item["decided_by"] is None
        payload = cast(dict[str, object], item["payload"])
        assert payload == {
            "args": {
                "entities": [
                    {
                        "name": entity_name,
                        "entityType": "note",
                        "observations": [f"S4 observation {token}"],
                    }
                ]
            }
        }
        created_at = datetime.fromisoformat(str(item["created_at"]))
        expires_at = datetime.fromisoformat(str(item["expires_at"]))
        assert expires_at - created_at == timedelta(hours=24)
        events_before_restart = _audit(client, run_id)

    stored_run = _run_row(run_id)
    assert stored_run["status"] == "waiting_hitl"
    stored_conversation = cast(dict[str, object], stored_run["conversation"])
    deferred = cast(dict[str, object], stored_conversation["deferred_tool_requests"])
    approvals = cast(list[object], deferred["approvals"])
    assert [cast(dict[str, object], item)["tool_call_id"] for item in approvals] == [
        "call_s4_create"
    ]
    stored_history = cast(list[object], stored_run["message_history"])
    assert stored_history
    assert _memory_records_for(entity_name) == []
    assert _ledger_rows(key) == []
    requests_before_restart = stub.state.snapshot()
    assert len(requests_before_restart) == 1
    assert _event_types(events_before_restart) == [
        "run.created",
        "policy.approval_required",
        "hitl.requested",
    ]

    _kill_and_restart_runtime()

    with _client() as client:
        pending_after = _hitl_for_run(client, run_id)
        assert [entry["id"] for entry in pending_after] == [hitl_id]
        assert pending_after[0]["status"] == "pending"
        assert _audit(client, run_id) == events_before_restart
    restarted_run = _run_row(run_id)
    assert restarted_run["conversation"] == stored_run["conversation"]
    assert restarted_run["message_history"] == stored_run["message_history"]
    assert len(_hitl_rows(run_id)) == 1
    assert len(stub.state.snapshot()) == 1, "restart while waiting must not call the LLM"

    approve_cli = _run_cli("approve", hitl_id)
    assert approve_cli.returncode == 0, approve_cli.stderr
    resolved_body = cast(dict[str, object], json.loads(approve_cli.stdout))
    assert resolved_body["id"] == hitl_id
    assert resolved_body["status"] == "resolved"
    assert resolved_body["response"] == {"approved": True, "comment": None}
    assert resolved_body["decided_by"] == "user"

    with _client() as client:
        verification_item = _wait_for_pending_hitl(client, run_id, kind="verification")
        assert verification_item["status"] == "pending"
        assert verification_item["tool_name"] == "create_entities"
        assert verification_item["tool_call_id"] == "call_s4_create"
        verification_id = str(verification_item["id"])
        verification_payload = cast(dict[str, object], verification_item["payload"])
        assert verification_payload["tool"] == "create_entities"
        assert verification_payload["args"] == {
            "entities": [
                {
                    "name": entity_name,
                    "entityType": "note",
                    "observations": [f"S4 observation {token}"],
                }
            ]
        }
        receipt = cast(dict[str, object], verification_payload["read_back"])
        assert receipt["outcome"] == "applied"
        assert isinstance(receipt["result"], (dict, list, str))
        assert verification_item["expires_at"] is not None
        assert verification_item["response"] is None
        still_waiting = _wait_for_status(client, run_id, {"waiting_hitl"})
        assert still_waiting["status"] == "waiting_hitl"
        assert still_waiting["output"] is None

    assert len(_memory_records_for(entity_name)) == 1
    ledger_rows = _ledger_rows(key)
    assert len(ledger_rows) == 1
    assert ledger_rows[0]["status"] == "completed"
    assert ledger_rows[0]["attempt"] == 1
    assert len(stub.state.snapshot()) == 1, "approve runs the write and pauses without LLM"

    confirm_cli = _run_cli("confirm", verification_id)
    assert confirm_cli.returncode == 0, confirm_cli.stderr
    confirm_body = cast(dict[str, object], json.loads(confirm_cli.stdout))
    assert confirm_body["id"] == verification_id
    assert confirm_body["kind"] == "verification"
    assert confirm_body["status"] == "resolved"
    assert confirm_body["response"] == {"confirmed": True, "comment": None}
    assert confirm_body["decided_by"] == "user"

    with _client() as client:
        completed = _wait_for_status(client, run_id, {"completed", "failed"})
        events = _audit(client, run_id)
        resolved_queue = _hitl_queue(client, "resolved")
        pending_queue = _hitl_queue(client, "pending")
        repeat = client.post(f"/hitl/{hitl_id}/resolve", json={"approved": True})
        repeat_confirm = client.post(f"/hitl/{verification_id}/resolve", json={"confirmed": False})

    assert completed["status"] == "completed", completed
    assert completed["error"] is None
    output = _assert_valid_notes(completed)
    assert entity_name in cast(list[object], output["entities"])
    memory_records = _memory_records_for(entity_name)
    assert len(memory_records) == 1
    assert memory_records[0]["type"] == "entity"
    assert memory_records[0]["name"] == entity_name
    assert memory_records[0]["entityType"] == "note"
    assert memory_records[0]["observations"] == [f"S4 observation {token}"]
    ledger_rows = _ledger_rows(key)
    assert len(ledger_rows) == 1
    ledger = ledger_rows[0]
    assert ledger["status"] == "completed"
    assert ledger["tool_name"] == "create_entities"
    assert ledger["attempt"] == 1
    assert ledger["result"] is not None
    assert _event_types(events) == [
        "run.created",
        "policy.approval_required",
        "hitl.requested",
        "hitl.resolved",
        "ledger.claimed",
        "ledger.completed",
        "tool.called",
        "hitl.requested",
        "hitl.resolved",
    ]
    resolved_events = [event for event in events if event["event_type"] == "hitl.resolved"]
    assert [cast(dict[str, object], event["payload"])["decision"] for event in resolved_events] == [
        "approved",
        "confirmed",
    ]
    assert [cast(dict[str, object], event["payload"])["kind"] for event in resolved_events] == [
        "approval",
        "verification",
    ]
    for event in resolved_events:
        assert token not in json.dumps(event["payload"], ensure_ascii=False)
    assert any(entry["id"] == hitl_id for entry in resolved_queue)
    assert any(entry["id"] == verification_id for entry in resolved_queue)
    assert pending_queue == []
    assert repeat.status_code == 409
    assert repeat_confirm.status_code == 409
    repeat_cli = _run_cli("approve", hitl_id)
    assert repeat_cli.returncode == 1

    requests = stub.state.snapshot()
    assert len(requests) == 2
    assert any("create_entities" in json.dumps(request) for request in requests[1:])
    assert tool_messages_text(requests[1]), "resumed model request must contain the tool result"
    assert len(_hitl_rows(run_id)) == 2


def test_rejected_approval_never_calls_mcp_and_completes_with_refusal_report(
    stub: RunningStub,
) -> None:
    token = uuid4().hex[:12]
    entity_name = f"S4Entity-{token}"
    task = f"S4_WRITE:{token}: save the entity to the knowledge graph"
    with _client() as client:
        run_id, key = _submit(client, task)
        _wait_for_status(client, run_id, {"waiting_hitl"})
        pending = _hitl_for_run(client, run_id)
        assert len(pending) == 1
        hitl_id = str(pending[0]["id"])
        assert _hitl_rows(run_id)[0]["status"] == "pending"

    reject_cli = _run_cli("reject", hitl_id, "--comment", "не сохранять")
    assert reject_cli.returncode == 0, reject_cli.stderr
    rejected_body = cast(dict[str, object], json.loads(reject_cli.stdout))
    assert rejected_body["status"] == "resolved"
    assert rejected_body["response"] == {"approved": False, "comment": "не сохранять"}
    assert rejected_body["decided_by"] == "user"

    with _client() as client:
        completed = _wait_for_status(client, run_id, {"completed", "failed"})
        events = _audit(client, run_id)
        repeat = client.post(f"/hitl/{hitl_id}/resolve", json={"approved": True})
        repeat_again = client.post(f"/hitl/{hitl_id}/resolve", json={"approved": False})

    assert completed["status"] == "completed", completed
    assert completed["error"] is None
    output = _assert_valid_notes(completed)
    assert "отклонена человеком" in str(output["summary"]).lower()
    observations = cast(list[object], output["observations"])
    assert any("отклонена человеком" in str(item).lower() for item in observations)
    assert _memory_records_for(entity_name) == []
    assert _ledger_rows(key) == []
    assert _event_types(events) == [
        "run.created",
        "policy.approval_required",
        "hitl.requested",
        "hitl.resolved",
    ]
    resolved_event = next(event for event in events if event["event_type"] == "hitl.resolved")
    assert cast(dict[str, object], resolved_event["payload"])["decision"] == "rejected"
    assert repeat.status_code == 409
    assert repeat_again.status_code == 409

    requests = stub.state.snapshot()
    assert len(requests) == 2
    tool_texts = tool_messages_text(requests[1])
    assert tool_texts
    assert any("Отклонено человеком" in text and "не сохранять" in text for text in tool_texts), (
        tool_texts
    )


def test_approval_ttl_expiry_expires_hitl_fails_run_and_rejects_late_resolve(
    stub: RunningStub,
) -> None:
    token = uuid4().hex[:12]
    entity_name = f"S4Entity-{token}"
    task = f"S4_WRITE:{token}: save the entity to the knowledge graph"
    with _client() as client:
        run_id, key = _submit(client, task)
        _wait_for_status(client, run_id, {"waiting_hitl"})
        pending = _hitl_for_run(client, run_id)
        assert len(pending) == 1
        hitl_id = str(pending[0]["id"])

    expire = _psql(
        f"UPDATE hitl_requests SET expires_at = now() - interval '1 minute' WHERE id = '{hitl_id}'"
    )
    assert expire.returncode == 0, f"{expire.stdout}\n{expire.stderr}"

    with _client() as client:
        failed = _wait_for_status(client, run_id, {"failed", "completed"}, timeout_s=30.0)
        late_resolve = client.post(f"/hitl/{hitl_id}/resolve", json={"approved": True})
        expired_queue = _hitl_queue(client, "expired")
        pending_queue = _hitl_queue(client, "pending")
        events = _audit(client, run_id)

    assert failed["status"] == "failed", failed
    failed_error = cast(dict[str, object], failed["error"])
    assert failed_error["code"] == "hitl_expired"
    assert failed["output"] is None
    assert failed["finished_at"] is not None
    assert late_resolve.status_code == 409
    assert "expired" in str(late_resolve.json()["detail"])
    assert any(entry["id"] == hitl_id for entry in expired_queue)
    assert all(entry["id"] != hitl_id for entry in pending_queue)
    stored = _hitl_rows(run_id)[0]
    assert stored["status"] == "expired"
    assert stored["response"] is None
    assert _memory_records_for(entity_name) == []
    assert _ledger_rows(key) == []
    assert _event_types(events) == [
        "run.created",
        "policy.approval_required",
        "hitl.requested",
        "hitl.expired",
    ]
    expired_event = next(event for event in events if event["event_type"] == "hitl.expired")
    assert expired_event["actor"] == "runtime"
    assert len(stub.state.snapshot()) == 1


def test_verification_restart_keeps_pending_request_and_ledger_without_repeat(
    stub: RunningStub,
) -> None:
    token = uuid4().hex[:12]
    entity_name = f"S4Entity-{token}"
    task = f"S4_WRITE:{token}: save the entity to the knowledge graph"
    with _client() as client:
        run_id, key = _submit(client, task)
        _wait_for_status(client, run_id, {"waiting_hitl"})
        approval = _wait_for_pending_hitl(client, run_id, kind="approval")
        approval_resolve = client.post(
            f"/hitl/{approval['id']}/resolve", json={"approved": True, "comment": "ok"}
        )
        assert approval_resolve.status_code == 200, approval_resolve.text
        verification_item = _wait_for_pending_hitl(client, run_id, kind="verification")
        verification_id = str(verification_item["id"])
        events_before = _audit(client, run_id)

    run_before = _run_row(run_id)
    assert run_before["status"] == "waiting_hitl"
    assert _event_types(events_before) == [
        "run.created",
        "policy.approval_required",
        "hitl.requested",
        "hitl.resolved",
        "ledger.claimed",
        "ledger.completed",
        "tool.called",
        "hitl.requested",
    ]
    assert len(_memory_records_for(entity_name)) == 1
    ledger_rows = _ledger_rows(key)
    assert len(ledger_rows) == 1
    assert ledger_rows[0]["status"] == "completed"
    assert ledger_rows[0]["attempt"] == 1
    assert len(_hitl_rows(run_id)) == 2
    requests_before = stub.state.snapshot()
    assert len(requests_before) == 1, "approve executes the write without an LLM call"

    _kill_and_restart_runtime()

    with _client() as client:
        pending_after = _hitl_for_run(client, run_id)
        assert [entry["id"] for entry in pending_after] == [verification_id]
        assert pending_after[0]["kind"] == "verification"
        assert pending_after[0]["status"] == "pending"
        assert _audit(client, run_id) == events_before
    run_after = _run_row(run_id)
    assert run_after["conversation"] == run_before["conversation"]
    assert run_after["message_history"] == run_before["message_history"]
    restored_history = cast(list[object], run_after["message_history"])
    assert restored_history
    assert len(_hitl_rows(run_id)) == 2
    assert len(_memory_records_for(entity_name)) == 1
    ledger_after_restart = _ledger_rows(key)
    assert len(ledger_after_restart) == 1
    assert ledger_after_restart[0]["status"] == "completed"
    assert ledger_after_restart[0]["attempt"] == 1
    assert len(stub.state.snapshot()) == 1, "restart while verification waits must not call LLM"

    with _client() as client:
        confirmed = client.post(
            f"/hitl/{verification_id}/resolve",
            json={"confirmed": True, "comment": "checked"},
        )
        assert confirmed.status_code == 200, confirmed.text
        completed = _wait_for_status(client, run_id, {"completed", "failed"})
        repeat = client.post(f"/hitl/{verification_id}/resolve", json={"confirmed": False})
        events = _audit(client, run_id)

    assert completed["status"] == "completed", completed
    assert completed["error"] is None
    _assert_valid_notes(completed)
    assert len(_memory_records_for(entity_name)) == 1
    ledger_rows_final = _ledger_rows(key)
    assert len(ledger_rows_final) == 1
    assert ledger_rows_final[0]["status"] == "completed"
    assert ledger_rows_final[0]["attempt"] == 1
    assert repeat.status_code == 409
    assert _event_types(events) == [
        "run.created",
        "policy.approval_required",
        "hitl.requested",
        "hitl.resolved",
        "ledger.claimed",
        "ledger.completed",
        "tool.called",
        "hitl.requested",
        "hitl.resolved",
    ]
    assert len(_hitl_rows(run_id)) == 2
    assert len(stub.state.snapshot()) == 2


def test_kill_during_confirmed_resume_recovers_without_second_write(
    stub: RunningStub,
) -> None:
    token = uuid4().hex[:12]
    entity_name = f"S4Entity-{token}"
    task = f"S4_WRITE:{token}: save the entity to the knowledge graph"
    with _client() as client:
        run_id, key = _submit(client, task)
        _wait_for_status(client, run_id, {"waiting_hitl"})
        approval = _wait_for_pending_hitl(client, run_id, kind="approval")
        resolved = client.post(f"/hitl/{approval['id']}/resolve", json={"approved": True})
        assert resolved.status_code == 200, resolved.text
        verification = _wait_for_pending_hitl(client, run_id, kind="verification")
        verification_id = str(verification["id"])

    stub.state.block_next_response(marker=f"S4_WRITE:{token}", min_turns=1)
    try:
        with _client() as client:
            confirmed = client.post(f"/hitl/{verification_id}/resolve", json={"confirmed": True})
        assert confirmed.status_code == 200, confirmed.text
        assert stub.state.block_entered.wait(timeout=60.0), "resume never reached the LLM"
        with _client() as client:
            running = _wait_for_status(client, run_id, {"running"})
        assert running["status"] == "running"

        _kill_and_restart_runtime()
    finally:
        stub.state.release_blocked_response()

    with _client() as client:
        completed = _wait_for_status(client, run_id, {"completed", "failed"})
        events = _audit(client, run_id)

    assert completed["status"] == "completed", completed
    assert completed["error"] is None
    _assert_valid_notes(completed)
    assert len(_memory_records_for(entity_name)) == 1
    ledger_rows = _ledger_rows(key)
    assert len(ledger_rows) == 1
    assert ledger_rows[0]["status"] == "completed"
    assert ledger_rows[0]["attempt"] == 1
    assert _event_types(events) == [
        "run.created",
        "policy.approval_required",
        "hitl.requested",
        "hitl.resolved",
        "ledger.claimed",
        "ledger.completed",
        "tool.called",
        "hitl.requested",
        "hitl.resolved",
    ]
    assert len(_hitl_rows(run_id)) == 2
    assert len(stub.state.snapshot()) == 3


def test_expired_hitl_left_with_waiting_run_is_healed(stub: RunningStub) -> None:
    token = uuid4().hex[:12]
    entity_name = f"S4Entity-{token}"
    task = f"S4_WRITE:{token}: save the entity to the knowledge graph"
    with _client() as client:
        run_id, key = _submit(client, task)
        _wait_for_status(client, run_id, {"waiting_hitl"})
        pending = _hitl_for_run(client, run_id)
        assert len(pending) == 1
        hitl_id = str(pending[0]["id"])

    # Simulate a crash after HITL expiry committed but before the waiting Run failed.
    mark = _psql(
        f"UPDATE hitl_requests SET status = 'expired', resolved_at = now() WHERE id = '{hitl_id}'"
    )
    assert mark.returncode == 0, f"{mark.stdout}\n{mark.stderr}"

    with _client() as client:
        failed = _wait_for_status(client, run_id, {"failed", "completed"}, timeout_s=30.0)
        late_resolve = client.post(f"/hitl/{hitl_id}/resolve", json={"approved": True})
        events = _audit(client, run_id)

    assert failed["status"] == "failed", failed
    failed_error = cast(dict[str, object], failed["error"])
    assert failed_error["code"] == "hitl_expired"
    assert failed["output"] is None
    assert failed["finished_at"] is not None
    assert late_resolve.status_code == 409
    assert "expired" in str(late_resolve.json()["detail"])
    assert _event_types(events) == [
        "run.created",
        "policy.approval_required",
        "hitl.requested",
        "hitl.expired",
    ]
    assert _memory_records_for(entity_name) == []
    assert _ledger_rows(key) == []
    assert len(stub.state.snapshot()) == 1


def test_resolve_endpoint_validation_over_http() -> None:
    with _client() as client:
        unknown = client.post(
            "/hitl/00000000-0000-4000-8000-999999999999/resolve",
            json={"approved": True},
        )
        malformed = client.post("/hitl/not-a-uuid/resolve", json={"approved": True})
        missing = client.post("/hitl/00000000-0000-4000-8000-999999999999/resolve", json={})
        wrong_type = client.post(
            "/hitl/00000000-0000-4000-8000-999999999999/resolve",
            json={"approved": "yes"},
        )
        wrong_field = client.post(
            "/hitl/00000000-0000-4000-8000-999999999999/resolve",
            json={"approved": True, "confirmed": True},
        )
        text_with_comment = client.post(
            "/hitl/00000000-0000-4000-8000-999999999999/resolve",
            json={"text": "answer", "comment": "extra"},
        )
    assert unknown.status_code == 404
    assert malformed.status_code == 422
    assert missing.status_code == 422
    assert wrong_type.status_code == 422
    assert wrong_field.status_code == 422
    assert text_with_comment.status_code == 422
