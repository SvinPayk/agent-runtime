"""CLI contract tests over a mocked HTTP transport (thin client to POST /runs)."""

import json
from typing import cast

import httpx
import pytest
from typer.testing import CliRunner

from agent_runtime.cli import app


@pytest.mark.parametrize(
    ("extra_args", "expected_budget"),
    [
        (
            ["--max-steps", "2", "--max-tokens", "100", "--max-wall-clock-s", "5.5"],
            {"max_steps": 2, "max_tokens": 100, "max_wall_clock_s": 5.5},
        ),
        ([], None),
    ],
)
def test_cli_run_sends_budget_overrides_only_when_provided(
    monkeypatch: pytest.MonkeyPatch,
    extra_args: list[str],
    expected_budget: dict[str, object] | None,
) -> None:
    captured: dict[str, object] = {}
    original_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        captured["json"] = json.loads(request.content)
        return httpx.Response(202, json={"run_id": "run-1", "status": "queued"})

    def client_factory(*args: object, **kwargs: object) -> httpx.Client:
        del args
        base_url = cast(str, kwargs["base_url"])
        return original_client(
            transport=httpx.MockTransport(handler), base_url=base_url, timeout=10.0
        )

    monkeypatch.setattr("agent_runtime.cli.httpx.Client", client_factory)

    result = CliRunner().invoke(app, ["run", "Read notes", "--key", "cli-key", *extra_args])

    assert result.exit_code == 0, result.output
    payload = cast(dict[str, object], captured["json"])
    assert payload["task"] == "Read notes"
    assert payload["idempotency_key"] == "cli-key"
    if expected_budget is None:
        assert "budget" not in payload
    else:
        assert payload["budget"] == expected_budget


def test_cli_cancel_posts_to_cancel_endpoint_and_prints_run_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    original_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        return httpx.Response(
            200,
            json={"run_id": "run-1", "status": "cancelled", "finished_at": "2026-12-27T12:00:00Z"},
        )

    def client_factory(*args: object, **kwargs: object) -> httpx.Client:
        del args
        base_url = cast(str, kwargs["base_url"])
        return original_client(
            transport=httpx.MockTransport(handler), base_url=base_url, timeout=10.0
        )

    monkeypatch.setattr("agent_runtime.cli.httpx.Client", client_factory)

    result = CliRunner().invoke(app, ["cancel", "run-1"])

    assert result.exit_code == 0, result.output
    assert captured == {"method": "POST", "path": "/runs/run-1/cancel"}
    body = json.loads(result.output)
    assert body["run_id"] == "run-1"
    assert body["status"] == "cancelled"


def test_cli_cancel_reports_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    original_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(409, json={"detail": "Run is already terminal"})

    def client_factory(*args: object, **kwargs: object) -> httpx.Client:
        del args
        base_url = cast(str, kwargs["base_url"])
        return original_client(
            transport=httpx.MockTransport(handler), base_url=base_url, timeout=10.0
        )

    monkeypatch.setattr("agent_runtime.cli.httpx.Client", client_factory)

    result = CliRunner().invoke(app, ["cancel", "run-1"])

    assert result.exit_code == 1
    assert "HTTP 409" in result.output
