"""Pydantic schemas for the HTTP API boundary."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from agent_runtime.domain.reports import NotesReport
from agent_runtime.domain.runs import Run, RunStatus, RunUsage


class HealthResponse(BaseModel):
    """Body of a successful liveness response."""

    status: Literal["ok"] = "ok"


class ReadinessResponse(BaseModel):
    """Body of a readiness response, successful or not."""

    status: Literal["ready", "not_ready"]
    checks: dict[str, Literal["ok", "unavailable"]]


class SubmitRunRequest(BaseModel):
    """Request body for POST /runs."""

    model_config = ConfigDict(extra="forbid")

    task: str
    idempotency_key: str


class SubmitRunResponse(BaseModel):
    """Response body for POST /runs (202 when created, 200 when replayed)."""

    run_id: str
    status: RunStatus


class RunUsageResponse(BaseModel):
    """Usage accumulated by a Run."""

    steps: int
    input_tokens: int
    output_tokens: int
    started_at: datetime | None

    @classmethod
    def from_usage(cls, usage: RunUsage) -> "RunUsageResponse":
        """Map domain usage to the API schema."""
        return cls(
            steps=usage.steps,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            started_at=usage.started_at,
        )


class RunErrorResponse(BaseModel):
    """Confirmed Run failure exposed through the API."""

    code: str
    message: str


class RunResponse(BaseModel):
    """GET /runs/{run_id} body: status, output, usage and error."""

    run_id: str
    status: RunStatus
    output: NotesReport | None
    usage: RunUsageResponse
    error: RunErrorResponse | None
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None

    @classmethod
    def from_run(cls, run: Run) -> "RunResponse":
        """Map a domain Run to the API schema."""
        return cls(
            run_id=str(run.id),
            status=run.status,
            output=run.output,
            usage=RunUsageResponse.from_usage(run.usage),
            error=(
                RunErrorResponse(code=run.error.code, message=run.error.message)
                if run.error is not None
                else None
            ),
            created_at=run.created_at,
            updated_at=run.updated_at,
            finished_at=run.finished_at,
        )
