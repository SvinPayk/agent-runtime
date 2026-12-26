"""FastAPI application assembly over application-layer ports."""

from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from agent_runtime import __version__
from agent_runtime.api.schemas import HealthResponse, ReadinessResponse
from agent_runtime.application.ports import ReadinessProbe

type Lifespan = Callable[[FastAPI], AbstractAsyncContextManager[None]]


@asynccontextmanager
async def _empty_lifespan(_: FastAPI) -> AsyncGenerator[None]:
    yield


def build_app(probe: ReadinessProbe, lifespan: Lifespan | None = None) -> FastAPI:
    """Build the HTTP application from its application-layer dependencies."""
    app = FastAPI(
        title="Agent Runtime",
        version=__version__,
        lifespan=lifespan or _empty_lifespan,
    )

    @app.get("/health", response_model=HealthResponse, tags=["health"])
    async def health() -> HealthResponse:
        """Liveness: the process is up and serving HTTP."""
        return HealthResponse()

    @app.get(
        "/ready",
        response_model=ReadinessResponse,
        responses={503: {"model": ReadinessResponse}},
        tags=["health"],
    )
    async def ready() -> JSONResponse:
        """Readiness: runtime dependencies (database) are reachable."""
        database_ok = await probe.check()
        if database_ok:
            body = ReadinessResponse(status="ready", checks={"database": "ok"})
            return JSONResponse(status_code=200, content=body.model_dump())
        body = ReadinessResponse(status="not_ready", checks={"database": "unavailable"})
        return JSONResponse(status_code=503, content=body.model_dump())

    return app
