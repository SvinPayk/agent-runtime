"""Composition root: the single place that wires settings, adapters and the HTTP/A2A apps."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass

import structlog
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine

from agent_runtime import __version__
from agent_runtime.api.app import Lifespan, build_app
from agent_runtime.application.a2a import A2AService
from agent_runtime.application.agent_config import AgentConfigResolver
from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.delegation import DelegationService, DelegationTargetResolver
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ledger_service import LedgerService
from agent_runtime.application.ports import AgentRunner, Clock, IdGenerator
from agent_runtime.application.run_service import RunService
from agent_runtime.application.run_worker import RunWorker
from agent_runtime.application.tool_gate import ToolGate
from agent_runtime.domain.agent_config import AgentId, ModelConfig, parse_agent_id
from agent_runtime.domain.budgets import RunBudget
from agent_runtime.domain.tools import PolicyEngine
from agent_runtime.infrastructure.a2a.app import create_a2a_app
from agent_runtime.infrastructure.a2a.client import SdkA2AClient
from agent_runtime.infrastructure.a2a.task_store import PostgresA2ATaskStore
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
from agent_runtime.infrastructure.nacos import (
    NacosAgentRegistryClient,
    NacosConfigClient,
    NacosReadinessProbe,
)
from agent_runtime.infrastructure.postgres_audit import PostgresAuditRepository
from agent_runtime.infrastructure.postgres_hitl import PostgresHitlRepository
from agent_runtime.infrastructure.postgres_ledger import PostgresLedgerRepository
from agent_runtime.infrastructure.postgres_runs import PostgresRunRepository
from agent_runtime.infrastructure.system import SystemClock, UuidIdGenerator
from agent_runtime.infrastructure.tool_gate_toolset import build_gated_toolset
from agent_runtime.infrastructure.tools_config import load_tools_config
from agent_runtime.infrastructure.tracing import TracingRuntime, build_tracing
from agent_runtime.infrastructure.write_verifier import (
    McpWriteVerifier,
    PydanticAIMcpReadCaller,
)

logger = structlog.get_logger(__name__)

WORKER_SHUTDOWN_TIMEOUT_S = 10.0
TRACING_SHUTDOWN_TIMEOUT_MS = 3000
TRACING_SHUTDOWN_WAIT_S = 5.0
A2A_RPC_PATH = "/a2a"


def a2a_rpc_url(settings: Settings, agent_id: AgentId) -> str:
    """Return the Agent Card RPC URL for one agent container."""
    configured = settings.a2a_public_url.strip().rstrip("/")
    base = configured or f"http://agent-{agent_id}:{settings.a2a_port}"
    return f"{base}{A2A_RPC_PATH}"


@dataclass(slots=True)
class Runtime:
    """Wired runtime dependencies and factories for the API and internal A2A applications."""

    settings: Settings
    engine: AsyncEngine
    nacos_source: NacosConfigClient
    agent_registry: NacosAgentRegistryClient
    clock: Clock
    ids: IdGenerator
    audit_service: AuditService
    hitl_service: HitlService
    run_service: RunService
    a2a_service: A2AService
    task_store: PostgresA2ATaskStore
    agent_config: AgentConfigResolver
    worker: RunWorker
    runtime_probe: RuntimeReadinessProbe
    agent_id: AgentId
    tracing_runtime: TracingRuntime

    def build_api_app(self) -> FastAPI:
        """Build the public-loopback HTTP API app; its lifespan owns the worker/resources."""
        lifespan_factory: Lifespan = self._lifespan()
        return build_app(
            probe=self.runtime_probe,
            run_service=self.run_service,
            audit_service=self.audit_service,
            hitl_service=self.hitl_service,
            lifespan=lifespan_factory,
        )

    def build_a2a_app(self) -> FastAPI:
        """Build the internal A2A 1.0 app (Agent Card + JSON-RPC) for this agent."""
        rpc_url = a2a_rpc_url(self.settings, self.agent_id)
        return create_a2a_app(
            service=self.a2a_service,
            task_store=self.task_store,
            card_source=self.agent_registry,
            agent_id=self.agent_id,
            rpc_url=rpc_url,
            rpc_path=A2A_RPC_PATH,
            version=__version__,
            clock=self.clock,
            poll_interval_s=self.settings.worker_poll_interval_s,
        )

    def _lifespan(self) -> Lifespan:
        @asynccontextmanager
        async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
            stop_event = asyncio.Event()
            worker_task = asyncio.create_task(self.worker.run_forever(stop_event))
            try:
                yield
            finally:
                logger.info("runtime_shutdown_started", agent_id=str(self.agent_id))
                stop_event.set()
                try:
                    await asyncio.wait_for(
                        asyncio.shield(worker_task), timeout=WORKER_SHUTDOWN_TIMEOUT_S
                    )
                except TimeoutError:
                    worker_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await worker_task
                try:
                    await asyncio.wait_for(
                        asyncio.to_thread(
                            self.tracing_runtime.shutdown, TRACING_SHUTDOWN_TIMEOUT_MS
                        ),
                        timeout=TRACING_SHUTDOWN_WAIT_S,
                    )
                except Exception as exc:
                    event = (
                        "tracing_shutdown_timed_out"
                        if isinstance(exc, TimeoutError)
                        else "tracing_shutdown_failed"
                    )
                    logger.warning(event, error_type=type(exc).__name__)
                await self.engine.dispose()
                await self.nacos_source.aclose()
                await self.agent_registry.aclose()
                logger.info("runtime_shutdown_completed", agent_id=str(self.agent_id))

        return lifespan


def build_runtime(resolved: Settings) -> Runtime:
    """Wire configuration, adapters, worker and app factories; shut tracing on wiring failure."""
    tracing_runtime = build_tracing(resolved)
    try:
        return _build_runtime(resolved, tracing_runtime)
    except BaseException:
        try:
            tracing_runtime.shutdown(TRACING_SHUTDOWN_TIMEOUT_MS)
        except Exception as exc:
            logger.warning("tracing_shutdown_failed", error_type=type(exc).__name__)
        raise


def _build_runtime(resolved: Settings, tracing_runtime: TracingRuntime) -> Runtime:
    engine = create_database_engine(resolved)
    repository = PostgresRunRepository(engine)
    audit_repository = PostgresAuditRepository(engine)
    hitl_repository = PostgresHitlRepository(engine)
    ledger_repository = PostgresLedgerRepository(engine)
    clock = SystemClock()
    ids = UuidIdGenerator()
    audit_service = AuditService(audit_repository, clock)
    hitl_service = HitlService(
        hitl_repository,
        clock,
        ids,
        audit=audit_service,
        runs=repository,
        tracing=tracing_runtime.tracing,
    )
    ledger_service = LedgerService(
        repository=ledger_repository,
        audit=audit_service,
        clock=clock,
        ids=ids,
    )
    nacos_password = resolved.nacos_password.get_secret_value()
    nacos_source = NacosConfigClient(
        url=resolved.nacos_url,
        namespace=resolved.nacos_namespace,
        group=resolved.nacos_group,
        username=resolved.nacos_username,
        password=nacos_password,
        timeout_s=resolved.readiness_timeout_s,
    )
    agent_registry = NacosAgentRegistryClient(
        url=resolved.nacos_url,
        namespace=resolved.nacos_namespace,
        username=resolved.nacos_username,
        password=nacos_password,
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
    write_verifier = McpWriteVerifier(PydanticAIMcpReadCaller(mcp_server_urls))
    tool_gate = ToolGate(
        policy=policy_engine,
        audit=audit_service,
        hitl=hitl_service,
        ledger=ledger_service,
        verifier=write_verifier,
        tracing=tracing_runtime.tracing,
    )
    agent_config = AgentConfigResolver(
        nacos_source,
        registry=registry,
        default_model=default_model,
        mcp_servers=mcp_server_urls,
    )
    default_agent_id = parse_agent_id(resolved.agent_id)
    delegation = DelegationService(
        resolver=DelegationTargetResolver(
            nacos_source,
            a2a_port=resolved.a2a_port,
            card_url_template=resolved.a2a_local_card_url_template,
        ),
        client=SdkA2AClient(timeout_s=resolved.a2a_client_timeout_s),
    )
    runner: AgentRunner = PydanticAIAgentRunner(
        gate=tool_gate,
        model_factory=build_deepseek_model_factory(resolved),
        mcp_servers=mcp_server_urls,
        toolset_factory=lambda server_id, url, gate: build_gated_toolset(
            server_id=server_id, url=url, gate=gate
        ),
        delegation=delegation,
        tracing=tracing_runtime.tracing,
        instrumentation_settings=tracing_runtime.instrumentation_settings,
    )

    run_service = RunService(
        repository=repository,
        clock=clock,
        ids=ids,
        audit=audit_service,
        config_source=nacos_source,
        agent_config=agent_config,
        default_agent_id=default_agent_id,
        default_budget=RunBudget(
            max_steps=resolved.run_budget_max_steps,
            max_tokens=resolved.run_budget_max_tokens,
            max_wall_clock_s=resolved.run_budget_max_wall_clock_s,
        ),
        hitl=hitl_service,
    )
    a2a_service = A2AService(
        run_service=run_service,
        repository=repository,
        poll_interval_s=resolved.worker_poll_interval_s,
    )
    task_store = PostgresA2ATaskStore(
        engine=engine,
        run_repository=repository,
        agent_id=default_agent_id,
        clock=clock,
    )
    worker = RunWorker(
        repository=repository,
        runner=runner,
        clock=clock,
        config_source=nacos_source,
        agent_id=default_agent_id,
        poll_interval_s=resolved.worker_poll_interval_s,
        hitl=hitl_service,
        audit=audit_service,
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
    return Runtime(
        settings=resolved,
        engine=engine,
        nacos_source=nacos_source,
        agent_registry=agent_registry,
        clock=clock,
        ids=ids,
        audit_service=audit_service,
        hitl_service=hitl_service,
        run_service=run_service,
        a2a_service=a2a_service,
        task_store=task_store,
        agent_config=agent_config,
        worker=worker,
        runtime_probe=runtime_probe,
        agent_id=default_agent_id,
        tracing_runtime=tracing_runtime,
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    """Wire configuration and return the HTTP API app (existing single-app entrypoint)."""
    resolved = settings if settings is not None else load_settings()
    return build_runtime(resolved).build_api_app()
