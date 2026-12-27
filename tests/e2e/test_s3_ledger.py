"""S3 Ledger e2e: repeat/parallel write calls produce one MCP side effect via HTTP API.

Prerequisites (see README):
  - the compose stack is up on profile `s3` with the S3 test policy and controlled MCP stub:
      TOOLS_CONFIG_PATH=config/tools.s3-test.yaml
      MCP_SERVERS=filesystem=http://mcp-filesystem:3001/mcp,memory=http://mcp-memory:3001/mcp,ledgerstub=http://host.docker.internal:18091/mcp
      LLM_BASE_URL=http://host.docker.internal:18089
      LLM_API_KEY=stub-key
    docker compose --profile s3 up -d --build --wait
  - the test starts the scripted LLM stub (18089) and controlled MCP stub (18091) in-process;
    the container reaches both through host.docker.internal.
The test talks to the public HTTP API/CLI, the stubs and data-level Postgres checks through
the restricted application role.
"""

import contextlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import pytest
from tests.support.e2e import api_client, psql_as_app, run_audit, submit_run
from tests.support.fixtures import (
    DEMO_AGENT_ID,
    DEMO_PROMPT_KEY,
    NOTES_OUTPUT_SCHEMA,
    assert_valid_output,
    build_profile_yaml,
)
from tests.support.llm_stub import (
    S3_NUL_ARGS,
    S3_ONCE_ARGS,
    S3_PARALLEL_ARGS,
    S3_RECOVERY_ARGS,
    S3_REPEAT_ARGS,
    RunningStub,
    start_stub,
)
from tests.support.mcp_stub import STUB_TOOL_NAME, RunningMcpStub, start_mcp_stub
from tests.support.nacos_api import NacosConsoleApi

from agent_runtime.domain.ledger import compute_args_hash, compute_idempotency_key

pytestmark = pytest.mark.e2e

BASE_URL = os.environ.get("AGENT_RUNTIME_URL", "http://127.0.0.1:8000").rstrip("/")
STUB_PORT = int(os.environ.get("LLM_STUB_PORT", "18089"))
MCP_STUB_PORT = int(os.environ.get("MCP_STUB_PORT", "18091"))
REPO_ROOT = Path(__file__).resolve().parents[2]
SECOND_AGENT_ID = "s3second"


@pytest.fixture(scope="module")
def stub() -> Iterator[RunningStub]:
    running = start_stub(host="0.0.0.0", port=STUB_PORT)
    try:
        yield running
    finally:
        running.stop()


@pytest.fixture(scope="module")
def mcp_stub() -> Iterator[RunningMcpStub]:
    running = start_mcp_stub(host="0.0.0.0", port=MCP_STUB_PORT)
    try:
        yield running
    finally:
        running.stop()


@pytest.fixture(autouse=True)
def _reset_stubs(stub: RunningStub, mcp_stub: RunningMcpStub) -> None:
    stub.state.reset()
    mcp_stub.state.reset()


@pytest.fixture
def ledger_profile(nacos_api: NacosConsoleApi) -> Iterator[None]:
    profile = build_profile_yaml(
        agent_id="default",
        name="S3 ledger e2e agent",
        prompt={"key": DEMO_PROMPT_KEY, "label": "latest"},
        skills=[],
        output_schema=NOTES_OUTPUT_SCHEMA,
        tools=[STUB_TOOL_NAME],
    )
    nacos_api.publish_agent_profile(str(DEMO_AGENT_ID), profile)
    try:
        yield
    finally:
        with contextlib.suppress(Exception):
            nacos_api.restore_demo_profile(DEMO_AGENT_ID)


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


def _ledger_rows(task_id: str) -> list[dict[str, object]]:
    result = psql_as_app(
        "SELECT row_to_json(t)::text FROM tool_ledger t "
        f"WHERE task_id = '{task_id}' ORDER BY claimed_at",
        profile="s3",
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    rows: list[dict[str, object]] = []
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parsed: object = json.loads(stripped)
        assert isinstance(parsed, dict), parsed
        rows.append(cast(dict[str, object], parsed))
    return rows


def _seed_expired_ledger_row(*, key: str, args: dict[str, object]) -> str:
    dummy_run_id = str(uuid4())
    ledger_key = compute_idempotency_key(task_id=key, tool_name=STUB_TOOL_NAME, args=args)
    args_hash = compute_args_hash(args)
    run_insert = psql_as_app(
        "INSERT INTO runs (id, agent_id, task_id, input, status, message_history, budget, "
        "usage, created_at, updated_at) "
        f"VALUES ('{dummy_run_id}', 'ledger-seed', '{key}', 'crashed ledger seed', "
        "'completed', '[]'::jsonb, '{}'::jsonb, '{}'::jsonb, now(), now())",
        profile="s3",
    )
    assert run_insert.returncode == 0, f"{run_insert.stdout}\n{run_insert.stderr}"
    ledger_insert = psql_as_app(
        "INSERT INTO tool_ledger (idempotency_key, run_id, task_id, tool_name, args_hash, "
        "status, owner_id, attempt, lease_expires_at, result, error, claimed_at, "
        "completed_at) "
        f"VALUES ('{ledger_key}', '{dummy_run_id}', '{key}', '{STUB_TOOL_NAME}', "
        f"'{args_hash}', 'claimed', '00000000-0000-4000-8000-000000000099', 1, "
        "now() - interval '1 minute', NULL, NULL, now() - interval '2 minutes', NULL)",
        profile="s3",
    )
    assert ledger_insert.returncode == 0, f"{ledger_insert.stdout}\n{ledger_insert.stderr}"
    return ledger_key


def _submit(
    client: httpx.Client, *, task: str, key: str, agent_id: str = "default"
) -> tuple[str, str]:
    response = submit_run(client, task=task, idempotency_key=key, agent_id=agent_id)
    assert response.status_code == 202, response.text
    body = cast(dict[str, object], response.json())
    return str(body["run_id"]), str(body["status"])


def _wait_run_status(
    client: httpx.Client, run_id: str, expected: set[str], timeout_s: float = 60.0
) -> dict[str, object]:
    """Poll GET /runs/{id} until one of the expected statuses is reached (HITL allowed)."""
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


def _complete_run(
    client: httpx.Client,
    run_id: str,
    *,
    timeout_s: float = 60.0,
) -> tuple[dict[str, object], int]:
    """Wait for a terminal Run, confirming each post-action verification receipt."""
    deadline = time.monotonic() + timeout_s
    last: dict[str, object] = {}
    confirmations = 0
    while time.monotonic() < deadline:
        response = client.get(f"/runs/{run_id}")
        assert response.status_code == 200, response.text
        body = cast(dict[str, object], response.json())
        last = body
        status = str(body["status"])
        if status in {"completed", "failed"}:
            return body, confirmations
        if status == "waiting_hitl":
            for item in _pending_hitl_for_run(client, run_id):
                if item["kind"] != "verification":
                    continue
                resolved = client.post(f"/hitl/{item['id']}/resolve", json={"confirmed": True})
                assert resolved.status_code == 200, resolved.text
                confirmations += 1
        time.sleep(0.2)
    raise AssertionError(f"Run {run_id} did not finish in {timeout_s}s; last: {last}")


def _compose_s3(*args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", "--profile", "s3", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def test_stack_uses_s3_test_policy_with_controlled_mcp(
    ledger_profile: None, mcp_stub: RunningMcpStub
) -> None:
    del ledger_profile, mcp_stub
    with api_client() as client:
        response = client.get("/ready")

    assert response.status_code == 200, response.text
    body = cast(dict[str, object], response.json())
    checks = cast(dict[str, object], body["checks"])
    assert checks["database"] == "ok"
    assert checks["mcp_ledgerstub"] == "ok"
    assert checks["nacos"] == "ok"


def test_repeated_write_replays_stored_result_without_second_mcp_effect(
    ledger_profile: None,
    stub: RunningStub,
    mcp_stub: RunningMcpStub,
) -> None:
    del ledger_profile
    key = f"e2e-s3-repeat-{uuid4().hex}"
    task = "S3_WRITE_REPEAT: write the same entity twice through the controlled MCP server."
    with api_client() as client:
        run_id, status = _submit(client, task=task, key=key)
        assert status == "queued"
        run, confirmations = _complete_run(client, run_id)
        audit = run_audit(client, run_id)
    cli = _run_cli("audit", run_id)

    assert run["status"] == "completed", run
    assert confirmations == 2
    assert_valid_output(NOTES_OUTPUT_SCHEMA, run["output"])
    assert mcp_stub.state.snapshot_calls() == [S3_REPEAT_ARGS]
    assert mcp_stub.state.snapshot_side_effects() == [S3_REPEAT_ARGS]

    event_types = [str(event["event_type"]) for event in audit]
    assert event_types == [
        "run.created",
        "ledger.claimed",
        "ledger.completed",
        "tool.called",
        "hitl.requested",
        "hitl.resolved",
        "ledger.replayed",
        "hitl.requested",
        "hitl.resolved",
    ]
    assert [event["tool_name"] for event in audit] == [None, *([STUB_TOOL_NAME] * 8)]
    expected_key = compute_idempotency_key(
        task_id=key, tool_name=STUB_TOOL_NAME, args=S3_REPEAT_ARGS
    )
    ledger_events = [event for event in audit if str(event["event_type"]).startswith("ledger.")]
    expected_payloads: list[dict[str, object]] = [
        {"idempotency_key": expected_key, "attempt": 1, "status": "claimed"},
        {"idempotency_key": expected_key, "attempt": 1, "status": "completed"},
        {"idempotency_key": expected_key, "attempt": 1, "status": "completed"},
    ]
    for event, expected_payload in zip(ledger_events, expected_payloads, strict=True):
        assert event["actor"] == "runtime"
        assert event["run_id"] == run_id
        assert event["task_id"] == key
        assert event["tool_name"] == STUB_TOOL_NAME
        assert event["payload"] == expected_payload
    tool_called = next(event for event in audit if event["event_type"] == "tool.called")
    assert tool_called["payload"] == {
        "decision": "allow",
        "risk_tier": "non_idempotent_write",
    }
    audit_text = json.dumps(audit, ensure_ascii=False)
    assert "S3_REPEAT_SECRET_VALUE" not in audit_text
    assert "repeat-entity" not in audit_text

    rows = _ledger_rows(key)
    assert len(rows) == 1
    row = rows[0]
    assert row["idempotency_key"] == expected_key
    assert row["run_id"] == run_id
    assert row["task_id"] == key
    assert row["tool_name"] == STUB_TOOL_NAME
    assert row["status"] == "completed"
    assert row["attempt"] == 1
    assert row["owner_id"] is not None
    assert row["completed_at"] is not None
    assert row["result"] == {
        "ok": True,
        "key": "repeat-entity",
        "value": "S3_REPEAT_SECRET_VALUE",
        "effect_id": 1,
    }

    assert cli.returncode == 0, cli.stderr
    assert json.loads(cli.stdout) == audit

    requests = stub.state.snapshot()
    assert len(requests) == 3, "first write, replayed write, final_result"
    assert len(mcp_stub.state.snapshot_calls()) == 1


def test_parallel_write_calls_share_one_lease_and_one_mcp_side_effect(
    ledger_profile: None,
    stub: RunningStub,
    mcp_stub: RunningMcpStub,
) -> None:
    del ledger_profile
    mcp_stub.state.set_delay(1.0)
    key = f"e2e-s3-parallel-{uuid4().hex}"
    task = "S3_WRITE_PARALLEL: write the same entity twice in one model turn."
    with api_client() as client:
        run_id, _ = _submit(client, task=task, key=key)
        run, confirmations = _complete_run(client, run_id)
        audit = run_audit(client, run_id)

    assert run["status"] == "completed", run
    assert confirmations == 1
    assert_valid_output(NOTES_OUTPUT_SCHEMA, run["output"])
    assert mcp_stub.state.snapshot_calls() == [S3_PARALLEL_ARGS]
    assert mcp_stub.state.snapshot_side_effects() == [S3_PARALLEL_ARGS]

    event_types = [str(event["event_type"]) for event in audit]
    assert event_types == [
        "run.created",
        "ledger.claimed",
        "ledger.completed",
        "tool.called",
        "hitl.requested",
        "hitl.resolved",
    ]
    assert "S3_PARALLEL_SECRET_VALUE" not in json.dumps(audit, ensure_ascii=False)

    rows = _ledger_rows(key)
    assert len(rows) == 1
    row = rows[0]
    expected_key = compute_idempotency_key(
        task_id=key, tool_name=STUB_TOOL_NAME, args=S3_PARALLEL_ARGS
    )
    assert row["idempotency_key"] == expected_key
    assert row["status"] == "completed"
    assert row["attempt"] == 1
    assert row["run_id"] == run_id
    assert row["result"] == {
        "ok": True,
        "key": "parallel-entity",
        "value": "S3_PARALLEL_SECRET_VALUE",
        "effect_id": 1,
    }

    requests = stub.state.snapshot()
    assert len(requests) == 2, "one turn with two parallel calls, then final_result"
    assert "ledger_in_progress" in json.dumps(requests[1], ensure_ascii=False)


def test_write_args_with_nul_use_escaped_key_and_sanitized_jsonb_result(
    ledger_profile: None,
    stub: RunningStub,
    mcp_stub: RunningMcpStub,
) -> None:
    del ledger_profile, stub
    key = f"e2e-s3-nul-{uuid4().hex}"
    task = "S3_NUL_WRITE: write an entity whose argument contains a NUL byte."
    with api_client() as client:
        run_id, _ = _submit(client, task=task, key=key)
        run, confirmations = _complete_run(client, run_id)
        audit = run_audit(client, run_id)

    assert run["status"] == "completed", run
    assert confirmations == 1
    assert_valid_output(NOTES_OUTPUT_SCHEMA, run["output"])
    assert mcp_stub.state.snapshot_calls() == [S3_NUL_ARGS]
    assert mcp_stub.state.snapshot_side_effects() == [S3_NUL_ARGS]

    rows = _ledger_rows(key)
    assert len(rows) == 1
    row = rows[0]
    expected_key = compute_idempotency_key(task_id=key, tool_name=STUB_TOOL_NAME, args=S3_NUL_ARGS)
    assert row["idempotency_key"] == expected_key
    assert row["status"] == "completed"
    assert row["result"] == {
        "ok": True,
        "key": "nul-entity",
        "value": "nulbyte",
        "effect_id": 1,
    }
    assert "\\u0000" not in json.dumps(audit, ensure_ascii=False)
    assert "nulbyte" not in json.dumps(audit, ensure_ascii=False)


def test_crash_after_effect_is_recovered_via_read_back_without_second_write(
    ledger_profile: None,
    mcp_stub: RunningMcpStub,
) -> None:
    del ledger_profile
    key = f"e2e-s3-recovery-applied-{uuid4().hex}"
    expected_key = _seed_expired_ledger_row(key=key, args=S3_RECOVERY_ARGS)
    mcp_stub.state.record_side_effect(dict(S3_RECOVERY_ARGS))
    task = "S3_WRITE_RECOVERY: recover an already applied write after an expired Lease."
    with api_client() as client:
        run_id, _ = _submit(client, task=task, key=key)
        run, confirmations = _complete_run(client, run_id)
        audit = run_audit(client, run_id)

    assert run["status"] == "completed", run
    assert confirmations == 1
    assert_valid_output(NOTES_OUTPUT_SCHEMA, run["output"])
    assert mcp_stub.state.snapshot_calls() == []
    # One read-back for recovery, then one for the post-action verification receipt.
    assert mcp_stub.state.snapshot_read_calls() == [S3_RECOVERY_ARGS, S3_RECOVERY_ARGS]
    assert mcp_stub.state.snapshot_side_effects() == [S3_RECOVERY_ARGS]

    event_types = [str(event["event_type"]) for event in audit]
    assert event_types == [
        "run.created",
        "ledger.claimed",
        "ledger.completed",
        "hitl.requested",
        "hitl.resolved",
    ]
    ledger_events = [event for event in audit if str(event["event_type"]).startswith("ledger.")]
    assert [event["payload"] for event in ledger_events] == [
        {"idempotency_key": expected_key, "attempt": 2, "status": "claimed"},
        {"idempotency_key": expected_key, "attempt": 2, "status": "completed"},
    ]

    rows = _ledger_rows(key)
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "completed"
    assert row["attempt"] == 2
    assert row["run_id"] == run_id
    assert row["result"] == {
        "found": True,
        "key": "recovery-entity",
        "value": "S3_RECOVERY_SECRET_VALUE",
        "effect_id": 1,
    }
    assert "S3_RECOVERY_SECRET_VALUE" not in json.dumps(audit, ensure_ascii=False)


def test_crash_before_effect_retries_once_under_new_attempt(
    ledger_profile: None,
    stub: RunningStub,
    mcp_stub: RunningMcpStub,
) -> None:
    del ledger_profile
    key = f"e2e-s3-recovery-not-applied-{uuid4().hex}"
    expected_key = _seed_expired_ledger_row(key=key, args=S3_RECOVERY_ARGS)
    task = "S3_WRITE_RECOVERY: retry a write that did not apply before an expired Lease."
    with api_client() as client:
        run_id, _ = _submit(client, task=task, key=key)
        run, confirmations = _complete_run(client, run_id)
        audit = run_audit(client, run_id)

    assert run["status"] == "completed", run
    assert confirmations == 1
    assert_valid_output(NOTES_OUTPUT_SCHEMA, run["output"])
    assert mcp_stub.state.snapshot_calls() == [S3_RECOVERY_ARGS]
    # One read-back for recovery, then one for the post-action verification receipt.
    assert mcp_stub.state.snapshot_read_calls() == [S3_RECOVERY_ARGS, S3_RECOVERY_ARGS]
    assert mcp_stub.state.snapshot_side_effects() == [S3_RECOVERY_ARGS]

    event_types = [str(event["event_type"]) for event in audit]
    assert event_types == [
        "run.created",
        "ledger.claimed",
        "ledger.completed",
        "tool.called",
        "hitl.requested",
        "hitl.resolved",
    ]
    ledger_events = [event for event in audit if str(event["event_type"]).startswith("ledger.")]
    assert [event["payload"] for event in ledger_events] == [
        {"idempotency_key": expected_key, "attempt": 2, "status": "claimed"},
        {"idempotency_key": expected_key, "attempt": 2, "status": "completed"},
    ]
    rows = _ledger_rows(key)
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "completed"
    assert row["attempt"] == 2
    assert row["run_id"] == run_id
    assert row["result"] == {
        "ok": True,
        "key": "recovery-entity",
        "value": "S3_RECOVERY_SECRET_VALUE",
        "effect_id": 1,
    }
    assert len(stub.state.snapshot()) == 2


def test_unknown_read_back_escalates_to_uncertain_hitl_without_retry(
    ledger_profile: None,
    stub: RunningStub,
    mcp_stub: RunningMcpStub,
) -> None:
    del ledger_profile, stub
    key = f"e2e-s3-recovery-unknown-{uuid4().hex}"
    expected_key = _seed_expired_ledger_row(key=key, args=S3_RECOVERY_ARGS)
    mcp_stub.state.set_read_back_unknown(True)
    task = "S3_WRITE_RECOVERY: recover a write with an ambiguous read-back after an expired Lease."
    with api_client() as client:
        run_id, _ = _submit(client, task=task, key=key)
        run = _wait_run_status(client, run_id, {"waiting_hitl"}, timeout_s=60.0)
        pending = _pending_hitl_for_run(client, run_id)
        assert len(pending) == 1, pending
        pending_id = str(pending[0]["id"])
        audit = run_audit(client, run_id)
        replay = submit_run(client, task=task, idempotency_key=key, agent_id="default")
        assert replay.status_code == 200, replay.text
        unsupported = client.post(f"/hitl/{pending_id}/resolve", json={"confirmed": True})
        time.sleep(0.5)
        audit_after_replay = run_audit(client, run_id)
        pending_after_resolve = _pending_hitl_for_run(client, run_id)
        run_after_resolve = client.get(f"/runs/{run_id}")

    assert unsupported.status_code == 422, unsupported.text
    assert [entry["id"] for entry in pending_after_resolve] == [pending_id]
    assert run_after_resolve.json()["status"] == "waiting_hitl"
    assert run["status"] == "waiting_hitl", run
    assert run["error"] is None
    assert mcp_stub.state.snapshot_calls() == []
    assert mcp_stub.state.snapshot_side_effects() == []
    assert mcp_stub.state.snapshot_read_calls() == [S3_RECOVERY_ARGS]

    assert len(pending) == 1, pending
    hitl_request = pending[0]
    assert hitl_request["kind"] == "verification"
    assert hitl_request["status"] == "pending"
    assert hitl_request["run_id"] == run_id
    assert hitl_request["tool_name"] == STUB_TOOL_NAME
    assert hitl_request["tool_call_id"] == "call_s3_recovery"
    payload = cast(dict[str, object], hitl_request["payload"])
    assert payload["tool"] == STUB_TOOL_NAME
    assert payload["args"] == S3_RECOVERY_ARGS
    assert payload["idempotency_key"] == expected_key
    assert payload["error_code"] == "verification_unknown"
    reason = payload["reason"]
    assert isinstance(reason, str)
    assert reason

    rows = _ledger_rows(key)
    assert len(rows) == 1
    row = rows[0]
    assert row["idempotency_key"] == expected_key
    assert row["status"] == "uncertain"
    assert row["attempt"] == 2
    assert row["run_id"] == run_id
    assert row["result"] is None
    assert row["error"] == {"code": "verification_unknown"}

    event_types = [str(event["event_type"]) for event in audit]
    assert event_types == [
        "run.created",
        "ledger.claimed",
        "ledger.uncertain",
        "hitl.requested",
    ]
    ledger_events = [event for event in audit if str(event["event_type"]).startswith("ledger.")]
    assert [event["payload"] for event in ledger_events] == [
        {"idempotency_key": expected_key, "attempt": 2, "status": "claimed"},
        {
            "idempotency_key": expected_key,
            "attempt": 2,
            "status": "uncertain",
            "error_code": "verification_unknown",
        },
    ]
    hitl_event = audit[3]
    assert hitl_event["tool_name"] == STUB_TOOL_NAME
    assert hitl_event["hitl_request_id"] == hitl_request["id"]
    hitl_payload = cast(dict[str, object], hitl_event["payload"])
    assert hitl_payload["kind"] == "verification"
    assert hitl_payload["tool_call_id"] == "call_s3_recovery"
    assert "S3_RECOVERY_SECRET_VALUE" not in json.dumps(audit, ensure_ascii=False)

    replay_body = cast(dict[str, object], replay.json())
    assert replay_body["run_id"] == run_id
    assert replay_body["status"] == "waiting_hitl"
    assert len(audit_after_replay) == len(audit)
    assert mcp_stub.state.snapshot_calls() == []
    assert mcp_stub.state.snapshot_read_calls() == [S3_RECOVERY_ARGS]


def test_application_role_cannot_delete_tool_ledger_rows(
    ledger_profile: None,
    stub: RunningStub,
    mcp_stub: RunningMcpStub,
) -> None:
    del ledger_profile, stub
    key = f"e2e-s3-delete-deny-{uuid4().hex}"
    task = "S3_WRITE_ONCE: write once via the controlled MCP server."
    with api_client() as client:
        run_id, _ = _submit(client, task=task, key=key)
        run, confirmations = _complete_run(client, run_id)
    assert confirmations == 1
    assert run["status"] == "completed", run
    rows = _ledger_rows(key)
    assert len(rows) == 1
    ledger_key = str(rows[0]["idempotency_key"])
    assert mcp_stub.state.snapshot_calls() == [S3_ONCE_ARGS]

    update_result = psql_as_app(
        f"UPDATE tool_ledger SET tool_name = tool_name WHERE idempotency_key = '{ledger_key}'",
        profile="s3",
    )
    assert update_result.returncode == 0, f"{update_result.stdout}\n{update_result.stderr}"

    delete_result = psql_as_app(
        f"DELETE FROM tool_ledger WHERE idempotency_key = '{ledger_key}'",
        profile="s3",
    )
    assert delete_result.returncode != 0
    assert "permission denied" in (delete_result.stdout + delete_result.stderr).lower()

    after = psql_as_app(
        f"SELECT count(*) FROM tool_ledger WHERE idempotency_key = '{ledger_key}'",
        profile="s3",
    )
    assert after.returncode == 0, f"{after.stdout}\n{after.stderr}"
    assert after.stdout.strip() == "1"


def test_same_business_task_replays_across_different_run_ids_and_agents(
    ledger_profile: None,
    nacos_api: NacosConsoleApi,
    stub: RunningStub,
    mcp_stub: RunningMcpStub,
) -> None:
    del ledger_profile, stub
    second_profile = build_profile_yaml(
        agent_id=SECOND_AGENT_ID,
        name="S3 ledger cross-run agent",
        prompt={"key": DEMO_PROMPT_KEY, "label": "latest"},
        skills=[],
        output_schema=NOTES_OUTPUT_SCHEMA,
        tools=[STUB_TOOL_NAME],
    )
    nacos_api.publish_agent_profile(SECOND_AGENT_ID, second_profile)
    container_name = f"s3-ledger-second-{uuid4().hex[:8]}"
    key = f"e2e-s3-cross-run-{uuid4().hex}"
    task = "S3_WRITE_ONCE: write once via the controlled MCP server."
    try:
        with api_client() as client:
            first_run_id, _ = _submit(client, task=task, key=key)
            first_run, first_confirmations = _complete_run(client, first_run_id)

            stack_env = {
                "MCP_SERVERS": os.environ.get(
                    "MCP_SERVERS",
                    "filesystem=http://mcp-filesystem:3001/mcp,"
                    "memory=http://mcp-memory:3001/mcp,"
                    f"ledgerstub=http://host.docker.internal:{MCP_STUB_PORT}/mcp",
                ),
                "TOOLS_CONFIG_PATH": os.environ.get(
                    "TOOLS_CONFIG_PATH", "config/tools.s3-test.yaml"
                ),
                "LLM_BASE_URL": os.environ.get("LLM_BASE_URL", "http://host.docker.internal:18089"),
                "LLM_API_KEY": os.environ.get("LLM_API_KEY", "stub-key"),
            }
            env_args = [
                arg for name, value in stack_env.items() for arg in ("-e", f"{name}={value}")
            ]
            started = _compose_s3(
                "run",
                "-d",
                "--no-deps",
                "--name",
                container_name,
                "-e",
                f"AGENT_ID={SECOND_AGENT_ID}",
                "-e",
                "RUN_MIGRATIONS=false",
                *env_args,
                "agent-runtime",
                timeout=60,
            )
            assert started.returncode == 0, f"{started.stdout}\n{started.stderr}"

            second_run_id, _ = _submit(client, task=task, key=key, agent_id=SECOND_AGENT_ID)
            assert second_run_id != first_run_id
            second_run, second_confirmations = _complete_run(client, second_run_id)
            second_audit = run_audit(client, second_run_id)
    finally:
        with contextlib.suppress(Exception):
            subprocess.run(
                ["docker", "rm", "-f", container_name],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        with contextlib.suppress(Exception):
            nacos_api.delete_config(f"agent.profile.{SECOND_AGENT_ID}")

    assert first_run["status"] == "completed", first_run
    assert first_confirmations == 1
    assert second_run["status"] == "completed", second_run
    assert second_confirmations == 1
    assert_valid_output(NOTES_OUTPUT_SCHEMA, second_run["output"])
    assert mcp_stub.state.snapshot_calls() == [S3_ONCE_ARGS]
    assert mcp_stub.state.snapshot_side_effects() == [S3_ONCE_ARGS]

    event_types = [str(event["event_type"]) for event in second_audit]
    assert event_types == [
        "run.created",
        "ledger.replayed",
        "hitl.requested",
        "hitl.resolved",
    ]
    replayed = second_audit[1]
    expected_key = compute_idempotency_key(task_id=key, tool_name=STUB_TOOL_NAME, args=S3_ONCE_ARGS)
    assert replayed["actor"] == "runtime"
    assert replayed["run_id"] == second_run_id
    assert replayed["task_id"] == key
    assert replayed["tool_name"] == STUB_TOOL_NAME
    assert replayed["payload"] == {
        "idempotency_key": expected_key,
        "attempt": 1,
        "status": "completed",
    }

    rows = _ledger_rows(key)
    assert len(rows) == 1
    row = rows[0]
    assert row["idempotency_key"] == expected_key
    assert row["run_id"] == first_run_id
    assert row["status"] == "completed"
    assert row["attempt"] == 1
    assert row["result"] == {
        "ok": True,
        "key": "cross-run-entity",
        "value": "S3_ONCE_SECRET_VALUE",
        "effect_id": 1,
    }


_LEDGER_SQL_PROBE = """
import asyncio
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import create_async_engine

from agent_runtime.domain.ledger import (
    ArgsHash,
    LeaseOwnerId,
    LedgerDraft,
    LedgerKey,
    LedgerStatus,
)
from agent_runtime.domain.runs import RunId
from agent_runtime.infrastructure.postgres_ledger import PostgresLedgerRepository


async def main() -> None:
    url = URL.create(
        drivername="postgresql+asyncpg",
        username=os.environ["POSTGRES_APP_USER"],
        password=os.environ["POSTGRES_APP_PASSWORD"],
        host=os.environ["POSTGRES_HOST"],
        port=int(os.environ["POSTGRES_PORT"]),
        database=os.environ["POSTGRES_DB"],
    )
    engine = create_async_engine(url)
    try:
        run_id = RunId(str(uuid4()))
        task_id = "sql-probe-" + uuid4().hex
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO runs (id, agent_id, task_id, input, status, "
                    "message_history, budget, usage, created_at, updated_at) "
                    "VALUES (:id, 'default', :task_id, 'sql probe', 'completed', "
                    "'[]'::jsonb, '{}'::jsonb, '{}'::jsonb, now(), now())"
                ),
                {"id": UUID(str(run_id)), "task_id": task_id},
            )
        repository = PostgresLedgerRepository(engine)
        now = datetime.now(UTC)
        owner_a = LeaseOwnerId("sql-owner-a")
        owner_b = LeaseOwnerId("sql-owner-b")
        args_hash = ArgsHash("h" * 64)
        prefix = uuid4().hex
        base = LedgerDraft(
            idempotency_key=LedgerKey(prefix + "-1"),
            run_id=run_id,
            task_id=task_id,
            tool_name="sql_tool",
            args_hash=args_hash,
            owner_id=owner_a,
            lease_expires_at=now + timedelta(seconds=60),
            claimed_at=now,
        )

        first = await repository.insert_claim(base)
        assert first is not None
        assert first.status is LedgerStatus.CLAIMED
        assert first.attempt == 1
        assert first.owner_id == owner_a
        assert (
            await repository.insert_claim(replace(base, owner_id=owner_b))
        ) is None
        loaded = await repository.get(base.idempotency_key)
        assert loaded is not None
        assert loaded.owner_id == owner_a
        assert loaded.attempt == 1

        renewed_expiry = now + timedelta(seconds=120)
        assert (
            await repository.heartbeat(
                idempotency_key=base.idempotency_key,
                owner_id=owner_b,
                lease_expires_at=renewed_expiry,
            )
        ) is None
        renewed = await repository.heartbeat(
            idempotency_key=base.idempotency_key,
            owner_id=owner_a,
            lease_expires_at=renewed_expiry,
        )
        assert renewed is not None
        assert renewed.owner_id == owner_a
        assert renewed.lease_expires_at == renewed_expiry

        assert (
            await repository.complete(
                idempotency_key=base.idempotency_key,
                owner_id=owner_b,
                result={"stale": True},
                completed_at=now,
            )
        ) is None
        completed = await repository.complete(
            idempotency_key=base.idempotency_key,
            owner_id=owner_a,
            result={"value": 1, "nested": {"text": "a\\x00b"}},
            completed_at=now + timedelta(seconds=1),
        )
        assert completed is not None
        assert completed.status is LedgerStatus.COMPLETED
        assert completed.result == {"value": 1, "nested": {"text": "ab"}}
        assert completed.lease_expires_at is None

        fail_key = LedgerKey(prefix + "-2")
        claimed2 = await repository.insert_claim(replace(base, idempotency_key=fail_key))
        assert claimed2 is not None
        assert (
            await repository.fail(
                idempotency_key=fail_key,
                owner_id=owner_b,
                error={"code": "wrong-owner"},
                completed_at=now,
            )
        ) is None
        failed = await repository.fail(
            idempotency_key=fail_key,
            owner_id=owner_a,
            error={"code": "confirmed"},
            completed_at=now,
        )
        assert failed is not None
        assert failed.status is LedgerStatus.FAILED
        assert failed.error == {"code": "confirmed"}

        uncertain_key = LedgerKey(prefix + "-3")
        claimed3 = await repository.insert_claim(
            replace(base, idempotency_key=uncertain_key)
        )
        assert claimed3 is not None
        assert (
            await repository.mark_uncertain(
                idempotency_key=uncertain_key,
                owner_id=owner_b,
                error={"code": "wrong-owner"},
                completed_at=now,
            )
        ) is None
        uncertain = await repository.mark_uncertain(
            idempotency_key=uncertain_key,
            owner_id=owner_a,
            error={"code": "ambiguous"},
            completed_at=now,
        )
        assert uncertain is not None
        assert uncertain.status is LedgerStatus.UNCERTAIN
        assert uncertain.error == {"code": "ambiguous"}

        takeover_key = LedgerKey(prefix + "-4")
        claimed4 = await repository.insert_claim(
            replace(base, idempotency_key=takeover_key)
        )
        assert claimed4 is not None
        assert (
            await repository.takeover(
                idempotency_key=takeover_key,
                run_id=run_id,
                task_id=task_id,
                tool_name="sql_tool",
                args_hash=ArgsHash("i" * 64),
                owner_id=owner_b,
                now=now + timedelta(seconds=30),
                lease_expires_at=now + timedelta(seconds=90),
            )
        ) is None
        taken = await repository.takeover(
            idempotency_key=takeover_key,
            run_id=run_id,
            task_id=task_id,
            tool_name="sql_tool",
            args_hash=ArgsHash("i" * 64),
            owner_id=owner_b,
            now=now + timedelta(seconds=61),
            lease_expires_at=now + timedelta(seconds=121),
        )
        assert taken is not None
        assert taken.attempt == 2
        assert taken.owner_id == owner_b
        assert taken.status is LedgerStatus.CLAIMED
        assert (
            await repository.complete(
                idempotency_key=takeover_key,
                owner_id=owner_a,
                result={"stale": True},
                completed_at=now + timedelta(seconds=62),
            )
        ) is None
        fresh = await repository.complete(
            idempotency_key=takeover_key,
            owner_id=owner_b,
            result={"fresh": True},
            completed_at=now + timedelta(seconds=62),
        )
        assert fresh is not None
        assert fresh.attempt == 2
        assert fresh.status is LedgerStatus.COMPLETED
        assert fresh.result == {"fresh": True}
    finally:
        await engine.dispose()
    print("LEDGER_SQL_OK")


asyncio.run(main())
"""


def test_postgres_ledger_repository_atomic_sql_against_real_postgres(
    ledger_profile: None,
    stub: RunningStub,
    mcp_stub: RunningMcpStub,
) -> None:
    del ledger_profile, stub, mcp_stub
    # Run the probe through stdin so the script is not affected by shell/argv length limits.
    result = subprocess.run(
        ["docker", "compose", "--profile", "s3", "exec", "-T", "agent-runtime", "python", "-"],
        cwd=REPO_ROOT,
        input=_LEDGER_SQL_PROBE,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert result.stdout.strip().splitlines()[-1] == "LEDGER_SQL_OK"
