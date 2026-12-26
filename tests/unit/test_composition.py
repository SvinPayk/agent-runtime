"""Composition-root behavior: /ready reflects the real Postgres probe."""

import socket

import httpx
from pydantic import SecretStr

from agent_runtime.composition import create_app
from agent_runtime.infrastructure.config import Settings


def _unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _settings(port: int) -> Settings:
    return Settings(
        postgres_host="127.0.0.1",
        postgres_port=port,
        postgres_user="agent_runtime",
        postgres_password=SecretStr("test-password"),
        postgres_db="agent_runtime",
        readiness_timeout_s=1.0,
    )


async def test_ready_returns_503_when_postgres_is_unreachable() -> None:
    app = create_app(_settings(port=_unused_local_port()))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        response = await client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "checks": {"database": "unavailable"}}


async def test_health_stays_200_when_postgres_is_unreachable() -> None:
    app = create_app(_settings(port=_unused_local_port()))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
