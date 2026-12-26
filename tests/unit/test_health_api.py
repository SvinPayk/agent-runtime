"""HTTP contract tests for the liveness and readiness endpoints."""

import httpx
from fastapi import FastAPI
from tests.support.fakes import (
    FakeClock,
    InMemoryAuditRepository,
    InMemoryHitlRepository,
    InMemoryRunRepository,
    SequentialIdGenerator,
)

from agent_runtime.api.app import build_app
from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.run_service import RunService


class RecordingProbe:
    """Readiness probe fake that records calls and returns fixed dependency checks."""

    def __init__(self, checks: dict[str, bool]) -> None:
        self.checks = checks
        self.calls = 0

    async def check(self) -> dict[str, bool]:
        self.calls += 1
        return dict(self.checks)


def _app(probe: RecordingProbe) -> FastAPI:
    clock = FakeClock()
    ids = SequentialIdGenerator()
    audit_service = AuditService(InMemoryAuditRepository(), clock)
    hitl_service = HitlService(InMemoryHitlRepository(), clock, ids)
    service = RunService(InMemoryRunRepository(clock), clock, ids, audit_service)
    return build_app(
        probe=probe,
        run_service=service,
        audit_service=audit_service,
        hitl_service=hitl_service,
    )


def _client(app: FastAPI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


async def test_health_returns_200_without_checking_dependencies() -> None:
    probe = RecordingProbe({"database": False, "mcp": False})
    app = _app(probe)

    async with _client(app) as client:
        response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert probe.calls == 0


async def test_ready_returns_200_when_database_and_mcp_are_available() -> None:
    probe = RecordingProbe({"database": True, "mcp": True})
    app = _app(probe)

    async with _client(app) as client:
        response = await client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {"database": "ok", "mcp": "ok"},
    }
    assert probe.calls == 1


async def test_ready_returns_503_when_database_is_unavailable() -> None:
    probe = RecordingProbe({"database": False, "mcp": True})
    app = _app(probe)

    async with _client(app) as client:
        response = await client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {"database": "unavailable", "mcp": "ok"},
    }
    assert probe.calls == 1


async def test_ready_returns_503_when_mcp_is_unavailable() -> None:
    probe = RecordingProbe({"database": True, "mcp": False})
    app = _app(probe)

    async with _client(app) as client:
        response = await client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {"database": "ok", "mcp": "unavailable"},
    }
    assert probe.calls == 1
