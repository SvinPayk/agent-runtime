"""Composition root: the single place that wires settings, adapters and the API."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from agent_runtime.api.app import Lifespan, build_app
from agent_runtime.infrastructure.config import Settings, load_settings
from agent_runtime.infrastructure.database import PostgresReadinessProbe, create_database_engine


def create_app(settings: Settings | None = None) -> FastAPI:
    """Wire configuration, infrastructure adapters and the HTTP API."""
    resolved = settings if settings is not None else load_settings()
    engine = create_database_engine(resolved)
    probe = PostgresReadinessProbe(engine=engine, timeout_s=resolved.readiness_timeout_s)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            await engine.dispose()

    lifespan_factory: Lifespan = lifespan
    return build_app(probe=probe, lifespan=lifespan_factory)
