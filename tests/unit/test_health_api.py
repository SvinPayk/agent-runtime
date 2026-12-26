"""HTTP contract tests for the liveness and readiness endpoints."""

import httpx
from fastapi import FastAPI

from agent_runtime.api.app import build_app
from agent_runtime.application.ports import ReadinessProbe


class RecordingProbe:
    """Readiness probe fake that records calls."""

    def __init__(self, ready: bool) -> None:
        self.ready = ready
        self.calls = 0

    async def check(self) -> bool:
        self.calls += 1
        return self.ready


def _as_probe(probe: RecordingProbe) -> ReadinessProbe:
    return probe


def _client(app: FastAPI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


async def test_health_returns_200_without_checking_database() -> None:
    probe = RecordingProbe(ready=False)
    app = build_app(_as_probe(probe))

    async with _client(app) as client:
        response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert probe.calls == 0


async def test_ready_returns_200_when_database_is_available() -> None:
    probe = RecordingProbe(ready=True)
    app = build_app(_as_probe(probe))

    async with _client(app) as client:
        response = await client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {"database": "ok"}}
    assert probe.calls == 1


async def test_ready_returns_503_when_database_is_unavailable() -> None:
    probe = RecordingProbe(ready=False)
    app = build_app(_as_probe(probe))

    async with _client(app) as client:
        response = await client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "checks": {"database": "unavailable"}}
    assert probe.calls == 1
