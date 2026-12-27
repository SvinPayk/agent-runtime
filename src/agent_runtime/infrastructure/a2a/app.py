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
from agent_runtime.application.ports import AgentCardSource, Clock
from agent_runtime.domain.agent_config import AgentId
from agent_runtime.infrastructure.a2a.card import build_agent_card, build_placeholder_agent_card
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
    base_card = build_placeholder_agent_card(agent_id, rpc_url=rpc_url, version=version)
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
        """Serve the normalized A2A 1.0 Agent Card from the Nacos Agent Registry."""
        try:
            record = await card_source.get_agent_card_record(agent_id)
            if record is None:
                raise AgentConfigurationError(
                    "agent_card_not_found",
                    f"A2A Agent Card for agent '{agent_id}' was not found "
                    "in the Nacos Agent Registry",
                )
            card = build_agent_card(record, rpc_url=rpc_url, version=version)
        except (ConfigurationUnavailableError, AgentConfigurationError) as exc:
            code = getattr(exc, "code", "agent_card_unavailable")
            message = getattr(exc, "message", str(exc))
            return JSONResponse(
                status_code=503,
                content={"error": {"code": code, "message": message}},
            )
        return JSONResponse(content=agent_card_to_dict(card))

    jsonrpc_routes = create_jsonrpc_routes(
        handler,
        rpc_url=rpc_path,
        enable_v0_3_compat=False,
    )
    add_a2a_routes_to_fastapi(app, jsonrpc_routes=jsonrpc_routes)
    return app
