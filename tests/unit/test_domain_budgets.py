"""Domain tests for Run budget validation, limit classification and error wording."""

from datetime import UTC, datetime

import pytest

from agent_runtime.domain.budgets import (
    BudgetLimit,
    InvalidBudgetError,
    RunBudget,
    RunUsage,
    budget_exceeded_error,
    exceeded_budget_limit,
    remaining_wall_clock_s,
    run_budget_from_json,
    run_budget_to_json,
    run_usage_from_json,
    run_usage_to_json,
    wall_clock_elapsed_s,
)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_steps": 0},
        {"max_steps": -1},
        {"max_tokens": 0},
        {"max_tokens": -5},
        {"max_wall_clock_s": 0.0},
        {"max_wall_clock_s": -0.1},
        {"max_wall_clock_s": float("inf")},
        {"max_wall_clock_s": float("nan")},
    ],
)
def test_run_budget_rejects_non_positive_or_invalid_limits(kwargs: dict[str, object]) -> None:
    with pytest.raises(InvalidBudgetError):
        # kwargs is a parametrized table of deliberately malformed limit values.
        RunBudget(**kwargs)  # type: ignore[arg-type]


def test_run_budget_accepts_default_and_explicit_limits() -> None:
    default = RunBudget()
    assert default.max_steps == 20
    assert default.max_tokens is None
    assert default.max_wall_clock_s is None

    explicit = RunBudget(max_steps=5, max_tokens=1000, max_wall_clock_s=30.5)
    assert explicit.max_steps == 5
    assert explicit.max_tokens == 1000
    assert explicit.max_wall_clock_s == 30.5


def test_exceeded_budget_limit_classifies_tokens_before_steps_and_respects_limits() -> None:
    budget = RunBudget(max_steps=2, max_tokens=100, max_wall_clock_s=60.0)

    assert (
        exceeded_budget_limit(budget, RunUsage(steps=2, input_tokens=50, output_tokens=50))
        is BudgetLimit.STEPS
    )
    assert exceeded_budget_limit(budget, RunUsage(steps=2, input_tokens=60, output_tokens=41)) is (
        BudgetLimit.TOKENS
    )
    assert (
        exceeded_budget_limit(budget, RunUsage(steps=2, input_tokens=10, output_tokens=5))
        is BudgetLimit.STEPS
    )
    assert (
        exceeded_budget_limit(budget, RunUsage(steps=1, input_tokens=10, output_tokens=5)) is None
    )


def test_remaining_wall_clock_is_none_when_unlimited_and_clamped_at_zero() -> None:
    assert remaining_wall_clock_s(RunBudget(max_wall_clock_s=None), elapsed_s=99.0) is None
    assert remaining_wall_clock_s(RunBudget(max_wall_clock_s=10.0), elapsed_s=4.0) == 6.0
    assert remaining_wall_clock_s(RunBudget(max_wall_clock_s=10.0), elapsed_s=12.0) == 0.0
    assert remaining_wall_clock_s(RunBudget(max_wall_clock_s=10.0), elapsed_s=-5.0) == 10.0


def test_budget_exceeded_error_has_stable_codes_and_limit_specific_messages() -> None:
    budget = RunBudget(max_steps=3, max_tokens=500, max_wall_clock_s=12.5)

    steps = budget_exceeded_error(BudgetLimit.STEPS, budget)
    assert steps.code == "step_limit_exceeded"
    assert "max_steps" in steps.message
    assert "3" in steps.message

    tokens = budget_exceeded_error(BudgetLimit.TOKENS, budget)
    assert tokens.code == "token_limit_exceeded"
    assert "max_tokens" in tokens.message
    assert "500" in tokens.message

    wall_clock = budget_exceeded_error(BudgetLimit.WALL_CLOCK, budget)
    assert wall_clock.code == "wall_clock_limit_exceeded"
    assert "max_wall_clock_s" in wall_clock.message
    assert "12.5" in wall_clock.message


def test_wall_clock_elapsed_is_clamped_to_non_negative_seconds() -> None:
    started = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)

    assert wall_clock_elapsed_s(started_at=started, now=started) == 0.0
    assert (
        wall_clock_elapsed_s(started_at=started, now=datetime(2026, 12, 27, 12, 0, 5, tzinfo=UTC))
        == 5.0
    )
    assert (
        wall_clock_elapsed_s(started_at=started, now=datetime(2026, 12, 27, 11, 59, 59, tzinfo=UTC))
        == 0.0
    )


def test_budget_and_usage_json_helpers_round_trip_stored_shapes() -> None:
    budget = RunBudget(max_steps=5, max_tokens=100, max_wall_clock_s=12.5)
    assert run_budget_to_json(budget) == {
        "max_steps": 5,
        "max_tokens": 100,
        "max_wall_clock_s": 12.5,
    }
    assert run_budget_from_json(run_budget_to_json(budget)) == budget

    started = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    usage = RunUsage(steps=2, input_tokens=20, output_tokens=4, started_at=started)
    assert run_usage_to_json(usage) == {"steps": 2, "input_tokens": 20, "output_tokens": 4}
    stored_usage = run_usage_to_json(usage, include_started_at=True)
    assert stored_usage["started_at"] == started.isoformat()
    assert run_usage_from_json(stored_usage) == usage

    assert run_budget_from_json({"max_steps": 0, "max_tokens": -1, "max_wall_clock_s": "bad"}) == (
        RunBudget()
    )
    assert run_usage_from_json({"steps": True, "input_tokens": -1, "output_tokens": "bad"}) == (
        RunUsage()
    )
