"""S5c e2e: Run cancellation, graceful worker behavior and JSON logs with run_id.

Prerequisites (see README):
  - the compose stack is up on profile `s5` (or `s2.5`) with the scripted LLM stub:
      LLM_BASE_URL=http://host.docker.internal:18089
      LLM_API_KEY=stub-key
      MCP_SERVERS=filesystem=http://mcp-filesystem:3001/mcp,memory=http://mcp-memory:3001/mcp
    docker compose --profile s5 up -d --build --wait
  - the test starts the scripted LLM stub (18089) in-process and talks only to the public HTTP API
    plus `docker compose logs` for the structured JSON log assertion.
"""

import json
import os
import subprocess
import time
from collections.abc import Iterator
from typing import cast

import httpx
import pytest
from tests.support.e2e import REPO_ROOT, api_client, run_audit, submit_run, wait_terminal
from tests.support.llm_stub import RunningStub, start_stub

pytestmark = pytest.mark.e2e

STUB_PORT = int(os.environ.get("LLM_STUB_PORT", "18089"))
TERMINAL = {"completed", "failed", "cancelled", "budget_exceeded"}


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


def _wait_for_status(
    client: httpx.Client, run_id: str, expected: set[str], timeout_s: float = 60.0
) -> dict[str, object]:
    deadline = time.monotonic() + timeout_s
    last: dict[str, object] = {}
    while time.monotonic() < deadline:
        response = client.get(f"/runs/{run_id}")
        assert response.status_code == 200, response.text
        last = cast(dict[str, object], response.json())
        if str(last["status"]) in expected:
            return last
        time.sleep(0.2)
    raise AssertionError(f"Run {run_id} did not reach {expected} in {timeout_s}s; last: {last}")


def _container_logs() -> str:
    chunks: list[str] = []
    for profile, service in (
        ("s5", "agent-runtime"),
        ("s2.5", "agent-default"),
        ("s2.5", "agent-operator"),
    ):
        result = subprocess.run(
            [
                "docker",
                "compose",
                "--profile",
                profile,
                "logs",
                "--no-color",
                "--no-log-prefix",
                "--tail",
                "5000",
                service,
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode == 0 and result.stdout.strip():
            chunks.append(result.stdout)
    if not chunks:
        pytest.skip("runtime container logs are not available")
    return "\n".join(chunks)


def test_cancel_waiting_hitl_run_closes_pending_hitl_and_audits() -> None:
    with api_client() as client:
        submitted = submit_run(
            client,
            task="S2_WRITE_APPROVAL: save Dune to memory",
            agent_id="default",
            key_prefix="e2e-cancel-hitl",
        )
        assert submitted.status_code == 202, submitted.text
        run_id = str(cast(dict[str, object], submitted.json())["run_id"])
        waiting = _wait_for_status(client, run_id, {"waiting_hitl"})

        assert waiting["status"] == "waiting_hitl"
        pending = client.get("/hitl", params={"status": "pending"})
        assert pending.status_code == 200, pending.text
        pending_items = cast(list[dict[str, object]], pending.json())
        hitl = next(item for item in pending_items if item["run_id"] == run_id)
        hitl_id = str(hitl["id"])

        cancelled = client.post(f"/runs/{run_id}/cancel")

        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
        assert cancelled.json()["finished_at"] is not None
        pending_after = cast(
            list[dict[str, object]],
            client.get("/hitl", params={"status": "pending"}).json(),
        )
        assert all(item["run_id"] != run_id for item in pending_after)
        closed = cast(
            list[dict[str, object]],
            client.get("/hitl", params={"status": "cancelled"}).json(),
        )
        closed_item = next(item for item in closed if item["id"] == hitl_id)
        assert closed_item["status"] == "cancelled"
        assert closed_item["resolved_at"] is not None

        late_resolve = client.post(f"/hitl/{hitl_id}/resolve", json={"approved": True})
        assert late_resolve.status_code == 409, late_resolve.text
        second_cancel = client.post(f"/runs/{run_id}/cancel")
        assert second_cancel.status_code == 409, second_cancel.text
        audit = run_audit(client, run_id)

    assert next(event["event_type"] for event in audit) == "run.created"
    assert audit[-1]["event_type"] == "run.cancelled"
    cancelled_event = audit[-1]
    assert cancelled_event["actor"] == "user"
    assert cast(dict[str, object], cancelled_event["payload"])["status"] == "cancelled"


def test_cancel_running_run_interrupts_worker_and_logs_are_json_with_run_id(
    stub: RunningStub,
) -> None:
    task_marker = "SECRET_TASK_CONTENT_MUST_NOT_BE_LOGGED"
    stub.state.block_next_response(marker="CANCEL_BLOCK", min_turns=0)
    with api_client() as client:
        submitted = submit_run(
            client,
            task=("CANCEL_BLOCK: Read the notes in /data and build a NotesReport. " + task_marker),
            agent_id="default",
            key_prefix="e2e-cancel-running",
        )
        assert submitted.status_code == 202, submitted.text
        run_id = str(cast(dict[str, object], submitted.json())["run_id"])
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and not stub.state.block_entered.is_set():
            time.sleep(0.05)
        assert stub.state.block_entered.is_set(), "LLM stub never received the running request"
        _wait_for_status(client, run_id, {"running"})
        try:
            cancelled = client.post(f"/runs/{run_id}/cancel")
        finally:
            stub.state.release_blocked_response()
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
        final = wait_terminal(client, run_id, timeout_s=30.0)
        assert final["status"] == "cancelled", final
        assert final["output"] is None
        audit = run_audit(client, run_id)
        assert [event["event_type"] for event in audit][-1] == "run.cancelled"

        logs = _container_logs()

    assert task_marker not in logs
    json_lines: list[dict[str, object]] = []
    for line in logs.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        parsed = json.loads(stripped)
        assert isinstance(parsed, dict)
        json_lines.append(cast(dict[str, object], parsed))
    assert json_lines, "runtime logs contain no JSON lines"
    run_lines = [entry for entry in json_lines if entry.get("run_id") == run_id]
    assert run_lines, f"no JSON log line carries run_id={run_id}"
    assert all("run_id" in entry for entry in json_lines)
    assert any(entry.get("event") == "run_cancelled" for entry in run_lines)
    assert any(entry.get("event") in {"run_submitted", "run_claimed"} for entry in run_lines)
