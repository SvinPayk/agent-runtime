"""FastAPI application exposing the A2A 1.0 Agent Card and JSON-RPC endpoint."""

from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from a2a.server.routes.fastapi_routes import add_a2a_routes_to_fastapi
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.server.tasks import TaskStore
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from agent_runtime.application.a2a import A2AService
from agent_runtime.application.errors import (
    AgentConfigurationError,
    ConfigurationUnavailableError,
)
from agent_runtime.application.ports import AgentCardProfile, AgentCardSource, Clock
from agent_runtime.domain.agent_config import AgentId
from agent_runtime.infrastructure.a2a.card import build_agent_card
from agent_runtime.infrastructure.a2a.executor import RuntimeA2AAgentExecutor
from agent_runtime.infrastructure.a2a.handler import RuntimeA2ARequestHandler


def create_a2a_app(
    *,
    service: A2AService,
    task_store: TaskStore,
    card_source: AgentCardSource,
    agent_id: AgentId,
    rpc_url: str,
    rpc_path: str,
    version: str,
    clock: Clock,
    poll_interval_s: float = 0.1,
) -> FastAPI:
    """Build the internal-only A2A server app for one agent container."""
    placeholder_profile = AgentCardProfile(
        agent_id=agent_id, name=str(agent_id), description=str(agent_id)
    )
    base_card = build_agent_card(placeholder_profile, rpc_url=rpc_url, version=version)
    executor = RuntimeA2AAgentExecutor(
        service=service,
        agent_id=agent_id,
        clock=clock,
        poll_interval_s=poll_interval_s,
    )
    handler = RuntimeA2ARequestHandler(
        service=service,
        task_store=task_store,
        agent_card=base_card,
        agent_id=agent_id,
        executor=executor,
    )
    app = FastAPI(
        title="Agent Runtime A2A",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get(AGENT_CARD_WELL_KNOWN_PATH, tags=["a2a"])
    async def agent_card() -> JSONResponse:
        """Serve the A2A 1.0 Agent Card built from the Agent Profile in Nacos."""
        try:
            profile = await card_source.get_agent_card_profile(agent_id)
        except (ConfigurationUnavailableError, AgentConfigurationError) as exc:
            code = getattr(exc, "code", "agent_card_unavailable")
            message = getattr(exc, "message", str(exc))
            return JSONResponse(
                status_code=503,
                content={"error": {"code": code, "message": message}},
            )
        card = build_agent_card(profile, rpc_url=rpc_url, version=version)
        return JSONResponse(content=agent_card_to_dict(card))

    jsonrpc_routes = create_jsonrpc_routes(
        handler,
        rpc_url=rpc_path,
        enable_v0_3_compat=False,
    )
    add_a2a_routes_to_fastapi(app, jsonrpc_routes=jsonrpc_routes)
    return app
