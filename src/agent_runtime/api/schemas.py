"""Pydantic schemas for the HTTP API boundary."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from agent_runtime.domain.audit import AuditEvent
from agent_runtime.domain.budgets import (
    RunBudget,
    RunUsage,
    run_budget_to_json,
    run_usage_to_json,
)
from agent_runtime.domain.hitl import (
    ApprovalResolution,
    HitlKind,
    HitlRequest,
    HitlResolution,
    HitlStatus,
    InputAnswer,
    VerificationResolution,
)
from agent_runtime.domain.runs import JsonValue, Run, RunStatus


class HealthResponse(BaseModel):
    """Body of a successful liveness response."""

    status: Literal["ok"] = "ok"


class ReadinessResponse(BaseModel):
    """Body of a readiness response, successful or not."""

    status: Literal["ready", "not_ready"]
    checks: dict[str, Literal["ok", "unavailable"]]


class ApiErrorDetail(BaseModel):
    """Structured error code and human-readable message."""

    code: str
    message: str


class ApiErrorResponse(BaseModel):
    """Body of a structured API error response."""

    error: ApiErrorDetail


class SubmitRunBudget(BaseModel):
    """Optional per-Run budget overrides; omitted fields use the configured defaults."""

    model_config = ConfigDict(extra="forbid", strict=True)

    max_steps: int | None = Field(default=None, ge=1)
    max_tokens: int | None = Field(default=None, ge=1)
    max_wall_clock_s: float | None = Field(default=None, gt=0.0, allow_inf_nan=False)

    def to_budget(self, default: RunBudget) -> RunBudget:
        """Resolve validated overrides into a complete RunBudget over the configured default."""
        return default.with_overrides(
            max_steps=self.max_steps,
            max_tokens=self.max_tokens,
            max_wall_clock_s=self.max_wall_clock_s,
        )


class SubmitRunRequest(BaseModel):
    """Request body for POST /runs."""

    model_config = ConfigDict(extra="forbid")

    task: str
    idempotency_key: str
    agent_id: str | None = None
    budget: SubmitRunBudget | None = None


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
        return cls.model_validate(run_usage_to_json(usage, include_started_at=True))


class RunBudgetResponse(BaseModel):
    """Limits stored with a Run."""

    max_steps: int
    max_tokens: int | None
    max_wall_clock_s: float | None

    @classmethod
    def from_budget(cls, budget: RunBudget) -> "RunBudgetResponse":
        """Map domain budget to the API schema."""
        return cls.model_validate(run_budget_to_json(budget))


class RunErrorResponse(BaseModel):
    """Confirmed Run failure exposed through the API."""

    code: str
    message: str


class RunResponse(BaseModel):
    """GET /runs/{run_id} body: status, output, usage and error."""

    run_id: str
    agent_id: str
    parent_run_id: str | None
    status: RunStatus
    output: dict[str, JsonValue] | None
    usage: RunUsageResponse
    budget: RunBudgetResponse
    error: RunErrorResponse | None
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None

    @classmethod
    def from_run(cls, run: Run) -> "RunResponse":
        """Map a domain Run to the API schema."""
        return cls(
            run_id=str(run.id),
            agent_id=str(run.agent_id),
            parent_run_id=str(run.parent_run_id) if run.parent_run_id is not None else None,
            status=run.status,
            output=run.output,
            usage=RunUsageResponse.from_usage(run.usage),
            budget=RunBudgetResponse.from_budget(run.budget),
            error=(
                RunErrorResponse(code=run.error.code, message=run.error.message)
                if run.error is not None
                else None
            ),
            created_at=run.created_at,
            updated_at=run.updated_at,
            finished_at=run.finished_at,
        )


class AuditEventResponse(BaseModel):
    """One event of a Run's ordered audit chain."""

    id: int
    occurred_at: datetime
    run_id: str | None
    task_id: str | None
    event_type: str
    actor: str
    tool_name: str | None
    hitl_request_id: str | None
    payload: dict[str, JsonValue]

    @classmethod
    def from_event(cls, event: AuditEvent) -> "AuditEventResponse":
        """Map a domain Audit event to the API schema."""
        return cls(
            id=event.id,
            occurred_at=event.occurred_at,
            run_id=str(event.run_id) if event.run_id is not None else None,
            task_id=event.task_id,
            event_type=event.event_type,
            actor=event.actor,
            tool_name=event.tool_name,
            hitl_request_id=(
                str(event.hitl_request_id) if event.hitl_request_id is not None else None
            ),
            payload=event.payload,
        )


class ResolveHitlRequest(BaseModel):
    """Request body for POST /hitl/{id}/resolve with one kind-specific resolution."""

    model_config = ConfigDict(extra="forbid")

    approved: StrictBool | None = None
    confirmed: StrictBool | None = None
    text: str | None = Field(default=None, min_length=1)
    comment: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def _validate_decision_shape(self) -> "ResolveHitlRequest":
        provided = (
            int(self.approved is not None)
            + int(self.confirmed is not None)
            + int(self.text is not None)
        )
        if provided != 1:
            raise ValueError("provide exactly one of 'approved', 'text' or 'confirmed'")
        if self.text is not None and self.comment is not None:
            raise ValueError("'comment' is not allowed together with 'text'")
        return self

    def to_resolution(self) -> HitlResolution:
        """Convert the validated one-of body into its typed domain resolution."""
        if self.approved is not None:
            return ApprovalResolution(approved=self.approved, comment=self.comment)
        if self.text is not None:
            return InputAnswer(text=self.text)
        if self.confirmed is not None:
            return VerificationResolution(confirmed=self.confirmed, comment=self.comment)
        raise ValueError("HITL resolution must contain exactly one decision")


class HitlRequestResponse(BaseModel):
    """One HITL request in the operator queue."""

    id: str
    run_id: str
    kind: HitlKind
    tool_call_id: str | None
    tool_name: str | None
    payload: dict[str, JsonValue]
    status: HitlStatus
    response: JsonValue
    decided_by: str | None
    expires_at: datetime | None
    created_at: datetime
    resolved_at: datetime | None

    @classmethod
    def from_request(cls, request: HitlRequest) -> "HitlRequestResponse":
        """Map a domain HITL request to the API schema."""
        return cls(
            id=str(request.id),
            run_id=str(request.run_id),
            kind=request.kind,
            tool_call_id=request.tool_call_id,
            tool_name=request.tool_name,
            payload=request.payload,
            status=request.status,
            response=request.response,
            decided_by=request.decided_by,
            expires_at=request.expires_at,
            created_at=request.created_at,
            resolved_at=request.resolved_at,
        )
