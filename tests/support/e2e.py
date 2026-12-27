"""Shared HTTP, stub-request and Postgres helpers for e2e tests against the compose stack."""

import json
import os
import shlex
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_URL = os.environ.get("AGENT_RUNTIME_URL", "http://127.0.0.1:8000").rstrip("/")


def api_client() -> httpx.Client:
    """Create an HTTP client for the agent-runtime API."""
    return httpx.Client(base_url=BASE_URL, timeout=20.0)


def wait_terminal(client: httpx.Client, run_id: str, timeout_s: float = 60.0) -> dict[str, object]:
    """Poll GET /runs/{id} until the Run reaches a terminal status."""
    deadline = time.monotonic() + timeout_s
    last: dict[str, object] = {}
    while time.monotonic() < deadline:
        response = client.get(f"/runs/{run_id}")
        assert response.status_code == 200, response.text
        body = cast(dict[str, object], response.json())
        last = body
        if body["status"] in ("completed", "failed", "cancelled", "budget_exceeded"):
            return body
        assert body["status"] != "waiting_hitl", f"unexpected HITL pause: {body}"
        time.sleep(0.2)
    raise AssertionError(f"Run {run_id} did not finish in {timeout_s}s; last: {last}")


def submit_run(
    client: httpx.Client,
    *,
    task: str,
    idempotency_key: str | None = None,
    agent_id: str | None = None,
    key_prefix: str = "e2e",
) -> httpx.Response:
    """Submit a Run with a fresh idempotency key unless one is supplied."""
    payload: dict[str, object] = {
        "task": task,
        "idempotency_key": idempotency_key or f"{key_prefix}-{uuid4().hex}",
    }
    if agent_id is not None:
        payload["agent_id"] = agent_id
    return client.post("/runs", json=payload)


def run_audit(client: httpx.Client, run_id: str) -> list[dict[str, object]]:
    """Fetch the audit event chain of a Run."""
    response = client.get(f"/runs/{run_id}/audit")
    assert response.status_code == 200, response.text
    return [cast(dict[str, object], item) for item in response.json()]


def instruction_text(request_body: Mapping[str, object]) -> str:
    """Extract the system/instruction text from an LLM stub request body."""
    messages = request_body.get("messages")
    assert isinstance(messages, list), f"request has no messages: {request_body}"
    parts: list[str] = []
    for item in cast(list[object], messages):
        if not isinstance(item, Mapping):
            continue
        message = cast(Mapping[str, object], item)
        if message.get("role") != "system":
            continue
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for block in cast(list[object], content):
                if isinstance(block, Mapping):
                    text = cast(Mapping[str, object], block).get("text")
                    if isinstance(text, str):
                        parts.append(text)
    return "\n".join(parts)


def psql_as_app(sql: str, *, profile: str = "s2.5") -> subprocess.CompletedProcess[str]:
    """Run a SQL query as the restricted application role inside the Postgres container."""
    script = (
        'PGPASSWORD="$POSTGRES_APP_PASSWORD" psql -v ON_ERROR_STOP=1 '
        '-U "$POSTGRES_APP_USER" -d "$POSTGRES_DB" -Atc ' + shlex.quote(sql)
    )
    return subprocess.run(
        [
            "docker",
            "compose",
            "--profile",
            profile,
            "exec",
            "-T",
            "postgres",
            "sh",
            "-c",
            script,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def snapshot_from_db(run_id: str) -> dict[str, object]:
    """Read the stored JSONB profile_snapshot of a Run from Postgres."""
    result = psql_as_app(f"SELECT profile_snapshot::text FROM runs WHERE id = '{run_id}'")
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    raw = result.stdout.strip()
    assert raw, f"runs.profile_snapshot is empty for {run_id}"
    parsed: object = json.loads(raw)
    assert isinstance(parsed, Mapping)
    return cast(dict[str, object], parsed)
