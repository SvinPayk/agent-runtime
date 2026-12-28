"""Domain rules for Run budgets: limit classification, wall-clock math and errors."""

from enum import StrEnum

from agent_runtime.domain.runs import RunBudget, RunError, RunUsage


class BudgetLimit(StrEnum):
    """Kind of Run budget limit that a Run has exceeded."""

    STEPS = "steps"
    TOKENS = "tokens"
    WALL_CLOCK = "wall_clock"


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


def remaining_wall_clock_s(budget: RunBudget, *, elapsed_s: float) -> float | None:
    """Return seconds left before the Run wall-clock deadline, or None when unlimited."""
    if budget.max_wall_clock_s is None:
        return None
    elapsed = max(0.0, elapsed_s)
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
