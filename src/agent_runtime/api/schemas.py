"""Pydantic schemas for the HTTP API boundary."""

from typing import Literal

from pydantic import BaseModel


class HealthResponse(BaseModel):
    """Body of a successful liveness response."""

    status: Literal["ok"] = "ok"


class ReadinessResponse(BaseModel):
    """Body of a readiness response, successful or not."""

    status: Literal["ready", "not_ready"]
    checks: dict[str, Literal["ok", "unavailable"]]
