"""FastAPI application assembly over application-layer ports."""

from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import JSONResponse

from agent_runtime import __version__
from agent_runtime.api.schemas import (
    ApiErrorDetail,
    ApiErrorResponse,
    AuditEventResponse,
    HealthResponse,
    HitlRequestResponse,
    ReadinessResponse,
    ResolveHitlRequest,
    RunResponse,
    SubmitRunRequest,
    SubmitRunResponse,
)
from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import (
    AgentConfigurationError,
    ConfigurationUnavailableError,
    HitlConflictError,
    HitlExpiredError,
    HitlInvalidResolutionError,
    HitlNotFoundError,
    HitlUnsupportedKindError,
    RunNotFoundError,
)
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ports import ReadinessProbe
from agent_runtime.application.run_service import RunService
from agent_runtime.domain.agent_config import InvalidAgentIdError
from agent_runtime.domain.hitl import HitlKind, HitlRequestId, HitlStatus
from agent_runtime.domain.runs import InvalidTaskError, RunId

type Lifespan = Callable[[FastAPI], AbstractAsyncContextManager[None]]


@asynccontextmanager
async def _empty_lifespan(_: FastAPI) -> AsyncGenerator[None]:
    yield


def build_app(
    probe: ReadinessProbe,
    run_service: RunService,
    audit_service: AuditService,
    hitl_service: HitlService,
    lifespan: Lifespan | None = None,
) -> FastAPI:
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
        """Readiness: runtime dependencies (database and MCP) are reachable."""
        results = await probe.check()
        checks: dict[str, Literal["ok", "unavailable"]] = {
            name: "ok" if ok else "unavailable" for name, ok in results.items()
        }
        is_ready = bool(results) and all(results.values())
        body = ReadinessResponse(
            status="ready" if is_ready else "not_ready",
            checks=checks,
        )
        return JSONResponse(status_code=200 if is_ready else 503, content=body.model_dump())

    @app.post(
        "/runs",
        status_code=202,
        response_model=SubmitRunResponse,
        responses={
            200: {"model": SubmitRunResponse},
            503: {
                "model": ApiErrorResponse,
                "description": "Nacos unavailable or agent configuration missing/invalid",
            },
        },
        tags=["runs"],
    )
    async def submit_run(
        payload: SubmitRunRequest, response: Response
    ) -> SubmitRunResponse | JSONResponse:
        """Submit a Task; 202 creates a queued Run, 200 replays the existing Run."""
        try:
            result = await run_service.submit(
                task=payload.task,
                idempotency_key=payload.idempotency_key,
                agent_id=payload.agent_id,
            )
        except (InvalidTaskError, InvalidAgentIdError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (ConfigurationUnavailableError, AgentConfigurationError) as exc:
            body = ApiErrorResponse(error=ApiErrorDetail(code=exc.code, message=exc.message))
            return JSONResponse(status_code=503, content=body.model_dump())
        if not result.created:
            response.status_code = 200
        return SubmitRunResponse(run_id=str(result.run.id), status=result.run.status)

    @app.get(
        "/runs/{run_id}",
        response_model=RunResponse,
        responses={404: {"description": "Run not found"}},
        tags=["runs"],
    )
    async def get_run(run_id: UUID) -> RunResponse:
        """Return Run status, typed output, usage and error."""
        try:
            run = await run_service.get(RunId(str(run_id)))
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc
        return RunResponse.from_run(run)

    @app.get(
        "/runs/{run_id}/audit",
        response_model=list[AuditEventResponse],
        responses={404: {"description": "Run not found"}},
        tags=["audit"],
    )
    async def get_run_audit(run_id: UUID) -> list[AuditEventResponse]:
        """Return the ordered append-only Audit chain of a Run."""
        try:
            await run_service.get(RunId(str(run_id)))
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc
        events = await audit_service.list_for_run(RunId(str(run_id)))
        return [AuditEventResponse.from_event(event) for event in events]

    @app.get(
        "/hitl",
        response_model=list[HitlRequestResponse],
        tags=["hitl"],
    )
    async def list_hitl(status: HitlStatus = HitlStatus.PENDING) -> list[HitlRequestResponse]:
        """Return the operator queue of HITL requests with the requested status."""
        requests = await hitl_service.list_by_status(status)
        return [HitlRequestResponse.from_request(request) for request in requests]

    @app.post(
        "/hitl/{hitl_id}/resolve",
        response_model=HitlRequestResponse,
        responses={
            404: {"description": "HITL request not found"},
            409: {"description": "HITL request already resolved or expired"},
            422: {"description": "Invalid HITL resolution or unsupported request kind"},
        },
        tags=["hitl"],
    )
    async def resolve_hitl(hitl_id: UUID, payload: ResolveHitlRequest) -> HitlRequestResponse:
        """Record a one-time approval, answer or verification decision for a HITL request."""
        request_id = HitlRequestId(str(hitl_id))
        try:
            pending = await hitl_service.get(request_id)
            if pending.kind is HitlKind.APPROVAL:
                if payload.approved is None:
                    raise HitlInvalidResolutionError(
                        "Approval HITL request requires {'approved': bool}"
                    )
                request = await hitl_service.resolve_approval(
                    request_id,
                    approved=payload.approved,
                    comment=payload.comment,
                )
            elif pending.kind is HitlKind.INPUT:
                if payload.text is None:
                    raise HitlInvalidResolutionError("Input HITL request requires {'text': string}")
                request = await hitl_service.resolve_input(request_id, text=payload.text)
            else:
                if payload.confirmed is None:
                    raise HitlInvalidResolutionError(
                        "Verification HITL request requires {'confirmed': bool}"
                    )
                request = await hitl_service.resolve_verification(
                    request_id,
                    confirmed=payload.confirmed,
                    comment=payload.comment,
                )
        except HitlNotFoundError as exc:
            raise HTTPException(status_code=404, detail="HITL request not found") from exc
        except HitlExpiredError as exc:
            raise HTTPException(status_code=409, detail="HITL request has expired") from exc
        except HitlConflictError as exc:
            raise HTTPException(status_code=409, detail=exc.message) from exc
        except (HitlUnsupportedKindError, HitlInvalidResolutionError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return HitlRequestResponse.from_request(request)

    return app
