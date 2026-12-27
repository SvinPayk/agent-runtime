"""S2.5a Nacos acceptance e2e against the real compose stack and Nacos container.

Prerequisites (see README):
  - the s2.5 compose stack is up with real Postgres, MCP servers, Nacos and agent-runtime;
  - the scripted LLM stub is reachable from the runtime for the existing S0-S2 suites.
This module talks to the public HTTP API and the Nacos Console API published on loopback
(`http://127.0.0.1:${NACOS_CONSOLE_PORT:-8080}`), and stops/starts the real Nacos container
to prove readiness and Run refusal when Nacos is unavailable.
"""

import contextlib
import os
import subprocess
import time
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import pytest

pytestmark = pytest.mark.e2e

BASE_URL = os.environ.get("AGENT_RUNTIME_URL", "http://127.0.0.1:8000").rstrip("/")
CONSOLE_PORT = os.environ.get("NACOS_CONSOLE_PORT", "8080")
CONSOLE_URL = os.environ.get("NACOS_CONSOLE_URL", f"http://127.0.0.1:{CONSOLE_PORT}").rstrip("/")
REPO_ROOT = Path(__file__).resolve().parents[2]
NACOS_UNAVAILABLE_BODY = {
    "error": {
        "code": "nacos_unavailable",
        "message": "Nacos configuration source is unavailable",
    }
}


def _dotenv_value(name: str) -> str | None:
    env_file = REPO_ROOT / ".env"
    if not env_file.exists():
        return None
    for line in env_file.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        if key.strip() == name:
            return value.strip()
    return None


def _setting(name: str, default: str | None = None) -> str:
    value = os.environ.get(name)
    if value is not None and value != "":
        return value
    from_dotenv = _dotenv_value(name)
    if from_dotenv is not None and from_dotenv != "":
        return from_dotenv
    if default is not None:
        return default
    raise AssertionError(f"{name} must be set in the environment or .env for e2e")


def _nacos_namespace() -> str:
    return _setting("NACOS_NAMESPACE", "public")


def _nacos_group() -> str:
    return _setting("NACOS_GROUP", "DEFAULT_GROUP")


def _nacos_login() -> str:
    response = httpx.post(
        f"{CONSOLE_URL}/v3/auth/user/login",
        data={
            "username": _setting("NACOS_USERNAME", "nacos"),
            "password": _setting("NACOS_PASSWORD"),
        },
        timeout=10.0,
    )
    assert response.status_code == 200, response.text
    token = cast(dict[str, object], response.json()).get("accessToken")
    assert isinstance(token, str)
    assert token
    return token


def _ready() -> httpx.Response:
    return httpx.get(f"{BASE_URL}/ready", timeout=10.0)


def _console_state() -> httpx.Response:
    return httpx.get(f"{CONSOLE_URL}/v3/console/server/state", timeout=5.0)


def _wait_console_ready(timeout_s: float = 120.0) -> None:
    deadline = time.monotonic() + timeout_s
    last_status = 0
    last_body: object = None
    while time.monotonic() < deadline:
        try:
            response = _console_state()
            last_status = response.status_code
            last_body = response.text
            if response.status_code == 200:
                body: object = response.json()
                if isinstance(body, dict):
                    state = cast(dict[str, object], body)
                    if state.get("auth_admin_request") == "false":
                        return
        except (httpx.HTTPError, ValueError):
            pass
        time.sleep(0.5)
    raise AssertionError(
        f"Nacos console did not become ready in {timeout_s}s; last: {last_status} {last_body}"
    )


def _wait_ready(expected_status: int, timeout_s: float = 120.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout_s
    last_status = 0
    last_body: object = None
    while time.monotonic() < deadline:
        try:
            response = _ready()
            last_status = response.status_code
            last_body = response.json()
            if response.status_code == expected_status:
                return cast(dict[str, object], response.json())
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise AssertionError(
        f"/ready did not reach {expected_status} in {timeout_s}s; last: {last_status} {last_body}"
    )


def _compose(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", "--profile", "s2.5", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_nacos_config_create_and_read_via_console_api_and_ready_includes_nacos() -> None:
    ready = _ready()
    assert ready.status_code == 200, ready.text
    checks = cast(dict[str, object], cast(dict[str, object], ready.json())["checks"])
    assert checks["nacos"] == "ok"

    token = _nacos_login()
    headers = {"accessToken": token}
    data_id = f"e2e-nacos-config-{uuid4().hex}"
    content = "kind: e2e\nvalue: 1\n"
    namespace = _nacos_namespace()
    group = _nacos_group()
    target = f"{CONSOLE_URL}/v3/console/cs/config"
    params = {"dataId": data_id, "groupName": group, "namespaceId": namespace}

    with httpx.Client(timeout=15.0) as client:
        try:
            published = client.post(
                target,
                headers=headers,
                data={**params, "content": content, "type": "yaml"},
            )
            assert published.status_code == 200, published.text
            assert published.json() == {"code": 0, "message": "success", "data": True}

            fetched = client.get(target, headers=headers, params=params)
            assert fetched.status_code == 200, fetched.text
            body = cast(dict[str, object], fetched.json())
            assert body["code"] == 0
            detail = cast(dict[str, object], body["data"])
            assert detail["dataId"] == data_id
            assert detail["groupName"] == group
            assert detail["namespaceId"] == namespace
            assert detail["content"] == content
            assert isinstance(detail["md5"], str)
            assert detail["md5"]
        finally:
            client.delete(target, headers=headers, params=params)

    ready_after = _ready()
    assert ready_after.status_code == 200, ready_after.text
    checks_after = cast(dict[str, object], cast(dict[str, object], ready_after.json())["checks"])
    assert checks_after["nacos"] == "ok"


def test_nacos_unavailable_makes_ready_503_refuses_new_run_and_recovers() -> None:
    _wait_ready(200)
    stopped_nacos = False
    try:
        stopped = _compose("stop", "nacos")
        assert stopped.returncode == 0, f"{stopped.stdout}\n{stopped.stderr}"
        stopped_nacos = True

        not_ready = _wait_ready(503, timeout_s=45.0)
        assert not_ready["status"] == "not_ready"
        checks = cast(dict[str, object], not_ready["checks"])
        assert checks["nacos"] == "unavailable"
        assert checks["database"] == "ok"
        assert checks["mcp_filesystem"] == "ok"

        health = httpx.get(f"{BASE_URL}/health", timeout=5.0)
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

        key = f"e2e-nacos-down-{uuid4().hex}"
        submitted = httpx.post(
            f"{BASE_URL}/runs",
            json={
                "task": "Read the notes in /data and build the notes report.",
                "idempotency_key": key,
            },
            timeout=15.0,
        )
        assert submitted.status_code == 503, submitted.text
        assert submitted.json() == NACOS_UNAVAILABLE_BODY

        started = _compose("start", "nacos")
        assert started.returncode == 0, f"{started.stdout}\n{started.stderr}"
        stopped_nacos = False
        recovered = _wait_ready(200, timeout_s=120.0)
        _wait_console_ready(timeout_s=120.0)
        assert recovered["status"] == "ready"
        recovered_checks = cast(dict[str, object], recovered["checks"])
        assert recovered_checks["nacos"] == "ok"
        assert all(value == "ok" for value in recovered_checks.values())
    finally:
        if stopped_nacos:
            start = _compose("start", "nacos")
            if start.returncode == 0:
                with contextlib.suppress(AssertionError):
                    _wait_ready(200, timeout_s=120.0)
                with contextlib.suppress(AssertionError):
                    _wait_console_ready(timeout_s=120.0)
