"""S4 Input-required and Post-action verification e2e on the running s4 compose stack.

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
the named volume, psql as the restricted application role). Restart scenarios really run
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
    key = f"e2e-s4-iv-{uuid4().hex}"
    response = submit_run(client, task=task, idempotency_key=key, agent_id="default")
    assert response.status_code == 202, response.text
    body = cast(dict[str, object], response.json())
    return str(body["run_id"]), key


def _hitl_for_run(
    client: httpx.Client, run_id: str, status: str = "pending"
) -> list[dict[str, object]]:
    response = client.get("/hitl", params={"status": status})
    assert response.status_code == 200, response.text
    return [
        cast(dict[str, object], item)
        for item in response.json()
        if cast(dict[str, object], item)["run_id"] == run_id
    ]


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


def _audit(client: httpx.Client, run_id: str) -> list[dict[str, object]]:
    response = client.get(f"/runs/{run_id}/audit")
    assert response.status_code == 200, response.text
    return [cast(dict[str, object], item) for item in response.json()]


def _event_types(events: list[dict[str, object]]) -> list[str]:
    return [str(event["event_type"]) for event in events]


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


def test_input_required_question_survives_runtime_restart_and_answer_resumes(
    stub: RunningStub,
) -> None:
    token = uuid4().hex[:12]
    answer = f"S4-ANSWER-{token}"
    task = f"S4_ASK:{token}: ask the operator for the value"
    with _client() as client:
        run_id, _key = _submit(client, task)
        waiting = _wait_for_status(client, run_id, {"waiting_hitl"})
        assert waiting["status"] == "waiting_hitl"
        assert waiting["output"] is None
        assert waiting["error"] is None
        item = _wait_for_pending_hitl(client, run_id, kind="input")
        hitl_id = str(item["id"])
        assert item["status"] == "pending"
        assert item["tool_name"] == "ask_human"
        assert item["tool_call_id"] == "call_s4_ask"
        assert item["payload"] == {"question": f"Which value should be recorded for {token}?"}
        assert item["response"] is None
        assert item["decided_by"] is None
        created_at = datetime.fromisoformat(str(item["created_at"]))
        expires_at = datetime.fromisoformat(str(item["expires_at"]))
        assert expires_at - created_at == timedelta(hours=24)
        events_before_restart = _audit(client, run_id)
        assert _event_types(events_before_restart) == ["run.created", "hitl.requested"]

    stored_run = _run_row(run_id)
    assert stored_run["status"] == "waiting_hitl"
    stored_conversation = cast(dict[str, object], stored_run["conversation"])
    deferred = cast(dict[str, object], stored_conversation["deferred_tool_requests"])
    calls = cast(list[object], deferred["calls"])
    assert len(calls) == 1
    call = cast(dict[str, object], calls[0])
    assert call["tool_name"] == "ask_human"
    assert call["tool_call_id"] == "call_s4_ask"
    stored_history = cast(list[object], stored_run["message_history"])
    assert stored_history
    assert len(stub.state.snapshot()) == 1

    _kill_and_restart_runtime()

    with _client() as client:
        pending_after = _hitl_for_run(client, run_id)
        assert [entry["id"] for entry in pending_after] == [hitl_id]
        assert pending_after[0]["kind"] == "input"
        assert pending_after[0]["status"] == "pending"
        assert _audit(client, run_id) == events_before_restart
    restarted_run = _run_row(run_id)
    assert restarted_run["conversation"] == stored_run["conversation"]
    assert restarted_run["message_history"] == stored_run["message_history"]
    assert len(_hitl_rows(run_id)) == 1
    assert len(stub.state.snapshot()) == 1, "restart while asking must not call the LLM"

    answer_cli = _run_cli("answer", hitl_id, answer)
    assert answer_cli.returncode == 0, answer_cli.stderr
    resolved_body = cast(dict[str, object], json.loads(answer_cli.stdout))
    assert resolved_body["id"] == hitl_id
    assert resolved_body["kind"] == "input"
    assert resolved_body["status"] == "resolved"
    assert resolved_body["response"] == {"text": answer}
    assert resolved_body["decided_by"] == "user"

    with _client() as client:
        completed = _wait_for_status(client, run_id, {"completed", "failed"})
        events = _audit(client, run_id)
        repeat = client.post(f"/hitl/{hitl_id}/resolve", json={"text": "again"})

    assert completed["status"] == "completed", completed
    assert completed["error"] is None
    output = _assert_valid_notes(completed)
    assert answer in str(output["summary"])
    assert any(answer in str(item) for item in cast(list[object], output["observations"]))
    assert _event_types(events) == [
        "run.created",
        "hitl.requested",
        "hitl.resolved",
    ]
    resolved_event = events[-1]
    assert resolved_event["actor"] == "user"
    resolved_payload = cast(dict[str, object], resolved_event["payload"])
    assert resolved_payload["kind"] == "input"
    assert resolved_payload["decision"] == "answered"
    assert resolved_payload["tool_call_id"] == "call_s4_ask"
    assert answer not in json.dumps(resolved_payload, ensure_ascii=False)
    assert repeat.status_code == 409
    assert len(_hitl_rows(run_id)) == 1
    requests = stub.state.snapshot()
    assert len(requests) == 2
    assert any(answer in text for text in tool_messages_text(requests[1]))


def test_input_required_ttl_expires_question_fails_run_and_rejects_late_answer() -> None:
    token = uuid4().hex[:12]
    task = f"S4_ASK:{token}: ask the operator for the value"
    with _client() as client:
        run_id, _key = _submit(client, task)
        _wait_for_status(client, run_id, {"waiting_hitl"})
        item = _wait_for_pending_hitl(client, run_id, kind="input")
        hitl_id = str(item["id"])

    expire = _psql(
        f"UPDATE hitl_requests SET expires_at = now() - interval '1 minute' WHERE id = '{hitl_id}'"
    )
    assert expire.returncode == 0, f"{expire.stdout}\n{expire.stderr}"

    with _client() as client:
        failed = _wait_for_status(client, run_id, {"failed", "completed"}, timeout_s=30.0)
        late_answer = client.post(f"/hitl/{hitl_id}/resolve", json={"text": "late"})
        events = _audit(client, run_id)

    assert failed["status"] == "failed", failed
    failed_error = cast(dict[str, object], failed["error"])
    assert failed_error["code"] == "hitl_expired"
    assert late_answer.status_code == 409
    assert _event_types(events) == [
        "run.created",
        "hitl.requested",
        "hitl.expired",
    ]
    assert _hitl_rows(run_id)[0]["status"] == "expired"


def test_verification_reject_via_cli_fails_run_with_reason(stub: RunningStub) -> None:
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

    reject_cli = _run_cli("confirm", verification_id, "--reject", "--comment", "wrong graph entity")
    assert reject_cli.returncode == 0, reject_cli.stderr
    rejected_body = cast(dict[str, object], json.loads(reject_cli.stdout))
    assert rejected_body["kind"] == "verification"
    assert rejected_body["status"] == "resolved"
    assert rejected_body["response"] == {
        "confirmed": False,
        "comment": "wrong graph entity",
    }

    with _client() as client:
        failed = _wait_for_status(client, run_id, {"failed", "completed"})
        events = _audit(client, run_id)
        repeat = client.post(f"/hitl/{verification_id}/resolve", json={"confirmed": True})

    assert failed["status"] == "failed", failed
    assert failed["output"] is None
    failed_error = cast(dict[str, object], failed["error"])
    assert failed_error["code"] == "verification_rejected"
    assert "wrong graph entity" in str(failed_error["message"])
    assert len(_memory_records_for(entity_name)) == 1
    ledger_rows = _ledger_rows(key)
    assert len(ledger_rows) == 1
    assert ledger_rows[0]["status"] == "completed"
    assert ledger_rows[0]["attempt"] == 1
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
    resolved_events = [event for event in events if event["event_type"] == "hitl.resolved"]
    assert cast(dict[str, object], resolved_events[-1]["payload"])["decision"] == "rejected"
    assert "wrong graph entity" not in str(resolved_events[-1]["payload"])
    assert len(stub.state.snapshot()) == 1


def test_verification_ttl_expiry_fails_run_and_rejects_late_confirm(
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

    expire = _psql(
        "UPDATE hitl_requests SET expires_at = now() - interval '1 minute' "
        f"WHERE id = '{verification_id}'"
    )
    assert expire.returncode == 0, f"{expire.stdout}\n{expire.stderr}"

    with _client() as client:
        failed = _wait_for_status(client, run_id, {"failed", "completed"}, timeout_s=30.0)
        late_confirm = client.post(f"/hitl/{verification_id}/resolve", json={"confirmed": True})
        events = _audit(client, run_id)

    assert failed["status"] == "failed", failed
    failed_error = cast(dict[str, object], failed["error"])
    assert failed_error["code"] == "hitl_expired"
    assert late_confirm.status_code == 409
    assert _hitl_rows(run_id)[-1]["status"] == "expired"
    assert _event_types(events) == [
        "run.created",
        "policy.approval_required",
        "hitl.requested",
        "hitl.resolved",
        "ledger.claimed",
        "ledger.completed",
        "tool.called",
        "hitl.requested",
        "hitl.expired",
    ]
    assert len(_memory_records_for(entity_name)) == 1
    ledger_rows = _ledger_rows(key)
    assert len(ledger_rows) == 1
    assert ledger_rows[0]["status"] == "completed"
    assert len(stub.state.snapshot()) == 1
