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
from collections.abc import Iterator
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import pytest
from tests.support.e2e import api_client, psql_as_app, run_audit, submit_run, wait_terminal
from tests.support.fixtures import (
    DEMO_AGENT_ID,
    DEMO_PROMPT_KEY,
    NOTES_OUTPUT_SCHEMA,
    assert_valid_output,
    build_profile_yaml,
)
from tests.support.llm_stub import (
    S3_NUL_ARGS,
    S3_PARALLEL_ARGS,
    S3_REPEAT_ARGS,
    RunningStub,
    start_stub,
)
from tests.support.mcp_stub import STUB_TOOL_NAME, RunningMcpStub, start_mcp_stub
from tests.support.nacos_api import NacosConsoleApi

from agent_runtime.domain.ledger import compute_idempotency_key

pytestmark = pytest.mark.e2e

BASE_URL = os.environ.get("AGENT_RUNTIME_URL", "http://127.0.0.1:8000").rstrip("/")
STUB_PORT = int(os.environ.get("LLM_STUB_PORT", "18089"))
MCP_STUB_PORT = int(os.environ.get("MCP_STUB_PORT", "18091"))
REPO_ROOT = Path(__file__).resolve().parents[2]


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


def _submit(client: httpx.Client, *, task: str, key: str) -> tuple[str, str]:
    response = submit_run(client, task=task, idempotency_key=key, agent_id="default")
    assert response.status_code == 202, response.text
    body = cast(dict[str, object], response.json())
    return str(body["run_id"]), str(body["status"])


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
        run = wait_terminal(client, run_id, timeout_s=60.0)
        audit = run_audit(client, run_id)
    cli = _run_cli("audit", run_id)

    assert run["status"] == "completed", run
    assert_valid_output(NOTES_OUTPUT_SCHEMA, run["output"])
    assert mcp_stub.state.snapshot_calls() == [S3_REPEAT_ARGS]
    assert mcp_stub.state.snapshot_side_effects() == [S3_REPEAT_ARGS]

    event_types = [str(event["event_type"]) for event in audit]
    assert event_types == [
        "run.created",
        "ledger.claimed",
        "tool.called",
        "ledger.completed",
        "ledger.replayed",
    ]
    assert [event["tool_name"] for event in audit] == [
        None,
        "stub_write",
        "stub_write",
        "stub_write",
        "stub_write",
    ]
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
        run = wait_terminal(client, run_id, timeout_s=60.0)
        audit = run_audit(client, run_id)

    assert run["status"] == "completed", run
    assert_valid_output(NOTES_OUTPUT_SCHEMA, run["output"])
    assert mcp_stub.state.snapshot_calls() == [S3_PARALLEL_ARGS]
    assert mcp_stub.state.snapshot_side_effects() == [S3_PARALLEL_ARGS]

    event_types = [str(event["event_type"]) for event in audit]
    assert event_types == [
        "run.created",
        "ledger.claimed",
        "tool.called",
        "ledger.completed",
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
        run = wait_terminal(client, run_id, timeout_s=60.0)
        audit = run_audit(client, run_id)

    assert run["status"] == "completed", run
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
