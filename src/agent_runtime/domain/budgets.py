"""Domain rules for Run budgets: limits, usage, wall-clock math and errors."""

import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import cast

from agent_runtime.domain.errors import RunError
from agent_runtime.domain.json import JsonValue

DEFAULT_MAX_STEPS = 20


class BudgetLimit(StrEnum):
    """Kind of Run budget limit that a Run has exceeded."""

    STEPS = "steps"
    TOKENS = "tokens"
    WALL_CLOCK = "wall_clock"


class InvalidBudgetError(ValueError):
    """Raised when a Run budget carries a non-positive or invalid limit."""


@dataclass(frozen=True, slots=True)
class RunBudget:
    """Limits of a single Run (stored with the Run so budgets survive restarts)."""

    max_steps: int = DEFAULT_MAX_STEPS
    max_tokens: int | None = None
    max_wall_clock_s: float | None = None

    def __post_init__(self) -> None:
        if self.max_steps < 1:
            raise InvalidBudgetError("max_steps must be an integer >= 1")
        if self.max_tokens is not None and self.max_tokens < 1:
            raise InvalidBudgetError("max_tokens must be an integer >= 1")
        if self.max_wall_clock_s is not None and (
            not math.isfinite(self.max_wall_clock_s) or self.max_wall_clock_s <= 0
        ):
            raise InvalidBudgetError("max_wall_clock_s must be a finite number > 0")

    def with_overrides(
        self,
        *,
        max_steps: int | None = None,
        max_tokens: int | None = None,
        max_wall_clock_s: float | None = None,
    ) -> "RunBudget":
        """Return a copy with the provided non-None limits replacing the defaults."""
        return replace(
            self,
            max_steps=self.max_steps if max_steps is None else max_steps,
            max_tokens=self.max_tokens if max_tokens is None else max_tokens,
            max_wall_clock_s=(
                self.max_wall_clock_s if max_wall_clock_s is None else max_wall_clock_s
            ),
        )


@dataclass(frozen=True, slots=True)
class RunUsage:
    """Resource usage accumulated by a Run."""

    steps: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    started_at: datetime | None = None


def exceeded_budget_limit(budget: RunBudget, usage: RunUsage) -> BudgetLimit | None:
    """Classify which model-usage limit a Run has crossed, if any.

    Tokens are checked before steps because Pydantic AI raises a token-limit error right
    after the response that crossed it, even when the same response also reached max_steps.
    """
    if (
        budget.max_tokens is not None
        and usage.input_tokens + usage.output_tokens > budget.max_tokens
    ):
        return BudgetLimit.TOKENS
    if usage.steps >= budget.max_steps:
        return BudgetLimit.STEPS
    return None


def clamp_elapsed_s(elapsed_s: float) -> float:
    """Clamp a wall-clock elapsed duration to non-negative seconds."""
    return max(0.0, elapsed_s)


def wall_clock_elapsed_s(*, started_at: datetime, now: datetime) -> float:
    """Return non-negative seconds elapsed since the Run first started."""
    return clamp_elapsed_s((now - started_at).total_seconds())


def remaining_wall_clock_s(budget: RunBudget, *, elapsed_s: float) -> float | None:
    """Return seconds left before the Run wall-clock deadline, or None when unlimited."""
    if budget.max_wall_clock_s is None:
        return None
    elapsed = clamp_elapsed_s(elapsed_s)
    return max(0.0, budget.max_wall_clock_s - elapsed)


def budget_exceeded_error(limit: BudgetLimit, budget: RunBudget) -> RunError:
    """Build the stable Run error exposed for an exceeded budget limit."""
    match limit:
        case BudgetLimit.STEPS:
            return RunError(
                code="step_limit_exceeded",
                message=(
                    f"Run exceeded the maximum number of model steps (max_steps={budget.max_steps})"
                ),
            )
        case BudgetLimit.TOKENS:
            return RunError(
                code="token_limit_exceeded",
                message=(f"Run exceeded the maximum token budget (max_tokens={budget.max_tokens})"),
            )
        case BudgetLimit.WALL_CLOCK:
            return RunError(
                code="wall_clock_limit_exceeded",
                message=(
                    "Run exceeded the wall-clock time budget "
                    f"(max_wall_clock_s={budget.max_wall_clock_s})"
                ),
            )


def run_budget_to_json(budget: RunBudget) -> dict[str, JsonValue]:
    """Map a Run budget to its shared JSON object shape."""
    return {
        "max_steps": budget.max_steps,
        "max_tokens": budget.max_tokens,
        "max_wall_clock_s": budget.max_wall_clock_s,
    }


def run_usage_to_json(usage: RunUsage, *, include_started_at: bool = False) -> dict[str, JsonValue]:
    """Map Run usage to its shared JSON object shape."""
    payload: dict[str, JsonValue] = {
        "steps": usage.steps,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
    }
    if include_started_at:
        payload["started_at"] = (
            usage.started_at.isoformat() if usage.started_at is not None else None
        )
    return payload


def run_budget_from_json(value: object) -> RunBudget:
    """Leniently parse a stored budget JSON object, falling back per invalid field."""
    if not isinstance(value, Mapping):
        return RunBudget()
    raw = cast(Mapping[str, object], value)
    default = RunBudget()
    return RunBudget(
        max_steps=_valid_positive_int(raw.get("max_steps")) or default.max_steps,
        max_tokens=_valid_positive_int(raw.get("max_tokens")),
        max_wall_clock_s=_valid_wall_clock(raw.get("max_wall_clock_s")),
    )


def run_usage_from_json(value: object) -> RunUsage:
    """Leniently parse stored usage JSON, treating malformed fields as zero/absent."""
    if not isinstance(value, Mapping):
        return RunUsage()
    raw = cast(Mapping[str, object], value)
    started_at_raw = raw.get("started_at")
    started_at: datetime | None = None
    if isinstance(started_at_raw, str):
        started_at = datetime.fromisoformat(started_at_raw)
    return RunUsage(
        steps=_non_negative_int(raw.get("steps")),
        input_tokens=_non_negative_int(raw.get("input_tokens")),
        output_tokens=_non_negative_int(raw.get("output_tokens")),
        started_at=started_at,
    )


def _valid_positive_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    try:
        return RunBudget(max_steps=value).max_steps
    except InvalidBudgetError:
        return None


def _valid_wall_clock(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return RunBudget(max_wall_clock_s=float(value)).max_wall_clock_s
    except InvalidBudgetError:
        return None


def _non_negative_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value
