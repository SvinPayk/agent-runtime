"""Stack acceptance checks against a running Docker stand (uv run pytest -m e2e)."""

import os

import httpx
import pytest

pytestmark = pytest.mark.e2e

BASE_URL = os.environ.get("AGENT_RUNTIME_URL", "http://127.0.0.1:8000")


def test_health_returns_200() -> None:
    response = httpx.get(f"{BASE_URL}/health", timeout=5.0)
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_ready_returns_200_with_database_mcp_and_nacos_checks() -> None:
    response = httpx.get(f"{BASE_URL}/ready", timeout=5.0)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["checks"]["database"] == "ok"
    assert body["checks"]["nacos"] == "ok"
    assert body["checks"]["mcp_filesystem"] == "ok"
    assert all(value == "ok" for value in body["checks"].values())
    mcp_names = {name for name in body["checks"] if name.startswith("mcp_")}
    assert mcp_names >= {"mcp_filesystem"}
