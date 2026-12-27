"""Composition root: the single place that wires settings, adapters and the API."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI

from agent_runtime.api.app import Lifespan, build_app
from agent_runtime.application.agent_config import AgentConfigResolver
from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ports import AgentRunner
from agent_runtime.application.run_service import RunService
from agent_runtime.application.run_worker import RunWorker
from agent_runtime.application.tool_gate import ToolGate
from agent_runtime.domain.agent_config import ModelConfig, parse_agent_id
from agent_runtime.domain.tools import PolicyEngine
from agent_runtime.infrastructure.agent_runner import (
    PydanticAIAgentRunner,
    build_deepseek_model_factory,
)
from agent_runtime.infrastructure.config import Settings, load_settings
from agent_runtime.infrastructure.database import PostgresReadinessProbe, create_database_engine
from agent_runtime.infrastructure.mcp_readiness import (
    ProfileMcpReadinessProbe,
    RuntimeReadinessProbe,
)
from agent_runtime.infrastructure.nacos import NacosConfigClient, NacosReadinessProbe
from agent_runtime.infrastructure.postgres_audit import PostgresAuditRepository
from agent_runtime.infrastructure.postgres_hitl import PostgresHitlRepository
from agent_runtime.infrastructure.postgres_runs import PostgresRunRepository
from agent_runtime.infrastructure.system import SystemClock, UuidIdGenerator
from agent_runtime.infrastructure.tool_gate_toolset import build_gated_toolset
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
    nacos_source = NacosConfigClient(
        url=resolved.nacos_url,
        namespace=resolved.nacos_namespace,
        group=resolved.nacos_group,
        username=resolved.nacos_username,
        password=resolved.nacos_password.get_secret_value(),
        timeout_s=resolved.readiness_timeout_s,
    )

    tools_config = load_tools_config(resolved.tools_config_path)
    registry = tools_config.to_registry()
    default_model = ModelConfig(
        name=resolved.llm_model,
        thinking=resolved.llm_thinking,
        temperature=resolved.llm_temperature,
    )
    mcp_server_urls = resolved.mcp_server_urls()
    policy_engine = PolicyEngine(registry)
    tool_gate = ToolGate(policy=policy_engine, audit=audit_service, hitl=hitl_service)
    agent_config = AgentConfigResolver(
        nacos_source,
        registry=registry,
        default_model=default_model,
        mcp_servers=mcp_server_urls,
    )
    default_agent_id = parse_agent_id(resolved.agent_id)
    runner: AgentRunner = PydanticAIAgentRunner(
        gate=tool_gate,
        model_factory=build_deepseek_model_factory(resolved),
        mcp_servers=mcp_server_urls,
        toolset_factory=lambda server_id, url, gate: build_gated_toolset(
            server_id=server_id, url=url, gate=gate
        ),
    )

    run_service = RunService(
        repository=repository,
        clock=clock,
        ids=ids,
        audit=audit_service,
        config_source=nacos_source,
        agent_config=agent_config,
        default_agent_id=default_agent_id,
    )
    worker = RunWorker(
        repository=repository,
        runner=runner,
        clock=clock,
        config_source=nacos_source,
        agent_id=default_agent_id,
        poll_interval_s=resolved.worker_poll_interval_s,
    )
    database_probe = PostgresReadinessProbe(engine=engine, timeout_s=resolved.readiness_timeout_s)
    nacos_probe = NacosReadinessProbe(nacos_source)
    mcp_probe = ProfileMcpReadinessProbe(
        resolver=agent_config,
        agent_id=default_agent_id,
        server_urls=mcp_server_urls,
        timeout_s=resolved.readiness_timeout_s,
    )
    runtime_probe = RuntimeReadinessProbe(
        database=database_probe,
        nacos=nacos_probe,
        mcp=mcp_probe,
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
            await nacos_source.aclose()

    lifespan_factory: Lifespan = lifespan
    return build_app(
        probe=runtime_probe,
        run_service=run_service,
        audit_service=audit_service,
        hitl_service=hitl_service,
        lifespan=lifespan_factory,
    )
