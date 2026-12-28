"""Composition-root behavior: /ready reflects real Postgres and MCP probes."""

import logging
import socket

import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from pydantic import SecretStr

from agent_runtime.application.tracing import NULL_TRACING
from agent_runtime.composition import build_runtime, create_app
from agent_runtime.infrastructure.config import Settings
from agent_runtime.infrastructure.tracing import TracingRuntime


def _unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _settings(postgres_port: int, mcp_port: int) -> Settings:
    return Settings(
        postgres_host="127.0.0.1",
        postgres_port=postgres_port,
        postgres_user="agent_runtime",
        postgres_password=SecretStr("test-password"),
        postgres_app_user="agent_runtime_app",
        postgres_app_password=SecretStr("test-app-password"),
        postgres_db="agent_runtime",
        readiness_timeout_s=0.5,
        mcp_servers=f"filesystem=http://127.0.0.1:{mcp_port}/mcp",
        worker_poll_interval_s=0.05,
        nacos_url=f"http://127.0.0.1:{_unused_local_port()}",
        nacos_password=SecretStr("test-nacos-password"),
    )


async def test_ready_returns_503_when_postgres_and_mcp_are_unreachable() -> None:
    app = create_app(_settings(postgres_port=_unused_local_port(), mcp_port=_unused_local_port()))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        response = await client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {
            "database": "unavailable",
            "mcp_filesystem": "unavailable",
            "nacos": "unavailable",
        },
    }


async def test_health_stays_200_when_dependencies_are_unreachable() -> None:
    app = create_app(_settings(postgres_port=_unused_local_port(), mcp_port=_unused_local_port()))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_ready_checks_memory_when_memory_url_is_configured() -> None:
    settings = _settings(postgres_port=_unused_local_port(), mcp_port=_unused_local_port())
    settings = settings.model_copy(
        update={
            "mcp_servers": (
                f"filesystem={settings.mcp_server_urls()['filesystem']},"
                f"memory=http://127.0.0.1:{_unused_local_port()}/mcp"
            )
        }
    )
    app = create_app(settings)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        response = await client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {
            "database": "unavailable",
            "mcp_filesystem": "unavailable",
            "mcp_memory": "unavailable",
            "nacos": "unavailable",
        },
    }


async def test_composition_starts_and_stops_worker_with_lifespan() -> None:
    app = create_app(_settings(postgres_port=_unused_local_port(), mcp_port=_unused_local_port()))

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        response = await client.get("/health")

    assert response.status_code == 200


async def test_build_runtime_wires_langfuse_tracing_when_configured() -> None:
    settings = _settings(
        postgres_port=_unused_local_port(), mcp_port=_unused_local_port()
    ).model_copy(
        update={
            "langfuse_tracing_enabled": True,
            "langfuse_host": f"http://127.0.0.1:{_unused_local_port()}",
            "langfuse_public_key": SecretStr("pk-lf-test"),
            "langfuse_secret_key": SecretStr("sk-lf-test"),
        }
    )

    runtime = build_runtime(settings)
    try:
        assert runtime.tracing_runtime.enabled is True
        assert runtime.tracing_runtime.instrumentation_settings is not None
    finally:
        runtime.tracing_runtime.shutdown(100)
        await runtime.engine.dispose()
        await runtime.nacos_source.aclose()
        await runtime.agent_registry.aclose()


async def test_build_runtime_degrades_to_disabled_tracing_when_keys_are_missing() -> None:
    settings = _settings(
        postgres_port=_unused_local_port(), mcp_port=_unused_local_port()
    ).model_copy(
        update={
            "langfuse_tracing_enabled": True,
            "langfuse_host": "https://cloud.langfuse.com",
            "langfuse_public_key": SecretStr(""),
            "langfuse_secret_key": SecretStr(""),
        }
    )

    runtime = build_runtime(settings)
    try:
        assert runtime.tracing_runtime.enabled is False
        assert runtime.tracing_runtime.instrumentation_settings is None
    finally:
        runtime.tracing_runtime.shutdown(100)
        await runtime.engine.dispose()
        await runtime.nacos_source.aclose()
        await runtime.agent_registry.aclose()


async def test_app_lifespan_starts_and_stops_with_tracing_enabled_and_keys() -> None:
    settings = _settings(
        postgres_port=_unused_local_port(), mcp_port=_unused_local_port()
    ).model_copy(
        update={
            "langfuse_tracing_enabled": True,
            "langfuse_host": f"http://127.0.0.1:{_unused_local_port()}",
            "langfuse_public_key": SecretStr("pk-lf-test"),
            "langfuse_secret_key": SecretStr("sk-lf-test"),
        }
    )
    app = create_app(settings)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        response = await client.get("/health")

    assert response.status_code == 200


def test_build_runtime_shuts_down_tracing_when_subsequent_wiring_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _ShutdownSpyProvider()
    tracing_runtime = TracingRuntime(
        tracing=NULL_TRACING,
        instrumentation_settings=None,
        tracer_provider=provider,
    )

    def fail_engine(_settings: Settings) -> None:
        raise RuntimeError("database engine wiring failed")

    def fake_build_tracing(_settings: Settings) -> TracingRuntime:
        return tracing_runtime

    monkeypatch.setattr("agent_runtime.composition.build_tracing", fake_build_tracing)
    monkeypatch.setattr("agent_runtime.composition.create_database_engine", fail_engine)
    settings = _settings(postgres_port=_unused_local_port(), mcp_port=_unused_local_port())

    with pytest.raises(RuntimeError, match="database engine wiring failed"):
        build_runtime(settings)

    assert provider.shutdown_calls == 1


class _ShutdownSpyProvider(TracerProvider):
    def __init__(self) -> None:
        super().__init__()
        self.shutdown_calls = 0

    def shutdown(self) -> None:
        self.shutdown_calls += 1
        super().shutdown()


def test_build_runtime_logs_structured_error_type_when_tracing_shutdown_fails(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tracing_runtime = TracingRuntime(
        tracing=NULL_TRACING,
        instrumentation_settings=None,
        tracer_provider=TracerProvider(),
    )

    def fail_engine(_settings: Settings) -> None:
        raise RuntimeError("database engine wiring failed")

    def fail_shutdown(_self: TracingRuntime, timeout_millis: int = 3000) -> None:
        del timeout_millis
        raise RuntimeError("shutdown failed with secret-value")

    def fake_build_tracing(_settings: Settings) -> TracingRuntime:
        return tracing_runtime

    monkeypatch.setattr("agent_runtime.composition.build_tracing", fake_build_tracing)
    monkeypatch.setattr("agent_runtime.composition.create_database_engine", fail_engine)
    monkeypatch.setattr(TracingRuntime, "shutdown", fail_shutdown)
    settings = _settings(postgres_port=_unused_local_port(), mcp_port=_unused_local_port())

    with (
        caplog.at_level(logging.WARNING, logger="agent_runtime.composition"),
        pytest.raises(RuntimeError, match="database engine wiring failed"),
    ):
        build_runtime(settings)

    assert "tracing_shutdown_failed" in caplog.text
    assert "RuntimeError" in caplog.text
    assert "secret-value" not in caplog.text


async def test_app_lifespan_starts_and_stops_with_tracing_enabled_but_missing_keys() -> None:
    settings = _settings(
        postgres_port=_unused_local_port(), mcp_port=_unused_local_port()
    ).model_copy(
        update={
            "langfuse_tracing_enabled": True,
            "langfuse_host": "https://cloud.langfuse.com",
            "langfuse_public_key": SecretStr(""),
            "langfuse_secret_key": SecretStr(""),
        }
    )
    app = create_app(settings)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        response = await client.get("/health")

    assert response.status_code == 200
