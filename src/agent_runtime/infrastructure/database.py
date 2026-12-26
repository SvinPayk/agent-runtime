"""Postgres engine construction and the readiness probe adapter."""

import asyncio

from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from agent_runtime.infrastructure.config import Settings


def build_database_url(settings: Settings) -> URL:
    """Build the owner/admin SQLAlchemy URL used by Alembic migrations."""
    return URL.create(
        drivername="postgresql+asyncpg",
        username=settings.postgres_user,
        password=settings.postgres_password.get_secret_value(),
        host=settings.postgres_host,
        port=settings.postgres_port,
        database=settings.postgres_db,
    )


def build_app_database_url(settings: Settings) -> URL:
    """Build the restricted application role URL used by the runtime engine."""
    return URL.create(
        drivername="postgresql+asyncpg",
        username=settings.postgres_app_user,
        password=settings.postgres_app_password.get_secret_value(),
        host=settings.postgres_host,
        port=settings.postgres_port,
        database=settings.postgres_db,
    )


def create_database_engine(settings: Settings) -> AsyncEngine:
    """Create the application's async SQLAlchemy engine using the restricted role."""
    return create_async_engine(
        build_app_database_url(settings),
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
    )


class PostgresReadinessProbe:
    """ReadinessProbe adapter: `SELECT 1` against Postgres with a bounded wait."""

    def __init__(self, engine: AsyncEngine, timeout_s: float) -> None:
        self._engine = engine
        self._timeout_s = timeout_s

    async def check(self) -> bool:
        """Return True only when Postgres answers `SELECT 1` within the timeout."""
        try:
            async with asyncio.timeout(self._timeout_s):
                async with self._engine.connect() as connection:
                    await connection.execute(text("SELECT 1"))
        except (SQLAlchemyError, OSError, TimeoutError):
            return False
        return True
