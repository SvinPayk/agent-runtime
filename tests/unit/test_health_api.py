"""HTTP contract tests for the liveness and readiness endpoints."""

import httpx
from fastapi import FastAPI
from tests.support.fakes import (
    FakeClock,
    InMemoryAuditRepository,
    InMemoryHitlRepository,
    InMemoryRunRepository,
    SequentialIdGenerator,
    make_test_config_source,
)

from agent_runtime.api.app import build_app
from agent_runtime.application.agent_config import AgentConfigResolver
from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.run_service import RunService
from agent_runtime.domain.agent_config import AgentId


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
    config_source = make_test_config_source()
    service = RunService(
        InMemoryRunRepository(clock),
        clock,
        ids,
        audit_service,
        config_source,
        AgentConfigResolver(config_source),
        AgentId("default"),
    )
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


async def test_ready_includes_nacos_ok_and_returns_503_when_nacos_is_unavailable() -> None:
    ready_probe = RecordingProbe({"database": True, "mcp": True, "nacos": True})
    async with _client(_app(ready_probe)) as client:
        ready = await client.get("/ready")

    assert ready.status_code == 200
    assert ready.json() == {
        "status": "ready",
        "checks": {"database": "ok", "mcp": "ok", "nacos": "ok"},
    }

    down_probe = RecordingProbe({"database": True, "mcp": True, "nacos": False})
    app = _app(down_probe)
    async with _client(app) as client:
        not_ready = await client.get("/ready")
        health = await client.get("/health")

    assert not_ready.status_code == 503
    assert not_ready.json() == {
        "status": "not_ready",
        "checks": {"database": "ok", "mcp": "ok", "nacos": "unavailable"},
    }
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
