"""Composition root: the single place that wires settings, adapters and the API."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI

from agent_runtime.api.app import Lifespan, build_app
from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ports import AgentRunner
from agent_runtime.application.readiness import CompositeReadinessProbe
from agent_runtime.application.run_service import RunService
from agent_runtime.application.run_worker import RunWorker
from agent_runtime.infrastructure.agent_runner import (
    PydanticAIAgentRunner,
    build_deepseek_model,
    build_filesystem_toolset,
)
from agent_runtime.infrastructure.config import Settings, load_settings
from agent_runtime.infrastructure.database import PostgresReadinessProbe, create_database_engine
from agent_runtime.infrastructure.mcp_readiness import McpReadinessProbe
from agent_runtime.infrastructure.postgres_audit import PostgresAuditRepository
from agent_runtime.infrastructure.postgres_hitl import PostgresHitlRepository
from agent_runtime.infrastructure.postgres_runs import PostgresRunRepository
from agent_runtime.infrastructure.system import SystemClock, UuidIdGenerator
from agent_runtime.infrastructure.tools_config import load_tools_config

WORKER_SHUTDOWN_TIMEOUT_S = 10.0


def create_app(settings: Settings | None = None) -> FastAPI:
    """Wire configuration, infrastructure adapters, worker and the HTTP API."""
    resolved = settings if settings is not None else load_settings()

    engine = create_database_engine(resolved)
    repository = PostgresRunRepository(engine)
    audit_repository = PostgresAuditRepository(engine)
    hitl_repository = PostgresHitlRepository(engine)
    clock = SystemClock()
    ids = UuidIdGenerator()
    audit_service = AuditService(audit_repository, clock)
    hitl_service = HitlService(hitl_repository, clock, ids)

    tools_config = load_tools_config(resolved.tools_config_path)
    runner: AgentRunner = PydanticAIAgentRunner(
        model=build_deepseek_model(resolved),
        toolset=build_filesystem_toolset(resolved, tools_config),
    )

    run_service = RunService(repository=repository, clock=clock, ids=ids, audit=audit_service)
    worker = RunWorker(
        repository=repository,
        runner=runner,
        clock=clock,
        poll_interval_s=resolved.worker_poll_interval_s,
    )
    probe = CompositeReadinessProbe(
        {
            "database": PostgresReadinessProbe(
                engine=engine, timeout_s=resolved.readiness_timeout_s
            ),
            "mcp": McpReadinessProbe(
                url=resolved.mcp_filesystem_url, timeout_s=resolved.readiness_timeout_s
            ),
        }
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        stop_event = asyncio.Event()
        worker_task = asyncio.create_task(worker.run_forever(stop_event))
        try:
            yield
        finally:
            stop_event.set()
            try:
                await asyncio.wait_for(
                    asyncio.shield(worker_task), timeout=WORKER_SHUTDOWN_TIMEOUT_S
                )
            except TimeoutError:
                worker_task.cancel()
                with suppress(asyncio.CancelledError):
                    await worker_task
            await engine.dispose()

    lifespan_factory: Lifespan = lifespan
    return build_app(
        probe=probe,
        run_service=run_service,
        audit_service=audit_service,
        hitl_service=hitl_service,
        lifespan=lifespan_factory,
    )
