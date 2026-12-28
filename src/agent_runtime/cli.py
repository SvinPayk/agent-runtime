"""Thin HTTP CLI client for the Agent Runtime API."""

import json
from typing import Annotated
from uuid import uuid4

import httpx
import typer
from pydantic import BaseModel, ConfigDict

DEFAULT_BASE_URL = "http://127.0.0.1:8000"


class _CliRunBudget(BaseModel):
    """Optional budget override fields sent to POST /runs."""

    model_config = ConfigDict(extra="forbid")

    max_steps: int | None = None
    max_tokens: int | None = None
    max_wall_clock_s: float | None = None


class _CliRunRequest(BaseModel):
    """POST /runs request body built by the CLI."""

    model_config = ConfigDict(extra="forbid")

    task: str
    idempotency_key: str
    agent_id: str | None = None
    budget: _CliRunBudget | None = None


app = typer.Typer(
    help="Agent Runtime CLI: a thin HTTP client to the Agent Runtime API.",
    no_args_is_help=True,
)

UrlOption = Annotated[
    str,
    typer.Option("--url", envvar="AGENT_RUNTIME_URL", help="Base URL of the HTTP API."),
]


@app.callback()
def _root() -> None:
    """Agent Runtime CLI: a thin HTTP client to the Agent Runtime API."""


def _echo_http_error(action: str, response: httpx.Response) -> None:
    typer.echo(
        f"Failed to {action}: HTTP {response.status_code} {response.text}",
        err=True,
    )


@app.command()
def health(base_url: UrlOption = DEFAULT_BASE_URL) -> None:
    """Check /health and /ready of a running Agent Runtime."""
    base = base_url.rstrip("/")
    try:
        with httpx.Client(base_url=base, timeout=10.0) as client:
            health_response = client.get("/health")
            ready_response = client.get("/ready")
    except httpx.HTTPError as exc:
        typer.echo(f"Agent Runtime is unreachable at {base}: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(f"health: {health_response.status_code} {health_response.text}")
    typer.echo(f"ready: {ready_response.status_code} {ready_response.text}")
    if health_response.status_code != 200 or ready_response.status_code != 200:
        raise typer.Exit(code=1)


@app.command()
def run(
    task: Annotated[str, typer.Argument(help="Task text for the agent.")],
    key: Annotated[
        str | None,
        typer.Option("--key", help="Idempotency key; a unique key is generated when omitted."),
    ] = None,
    agent: Annotated[
        str | None,
        typer.Option("--agent", help="Agent Profile id; defaults to the container profile."),
    ] = None,
    max_steps: Annotated[
        int | None,
        typer.Option("--max-steps", help="Override the Run max_steps budget."),
    ] = None,
    max_tokens: Annotated[
        int | None,
        typer.Option("--max-tokens", help="Override the Run max_tokens budget."),
    ] = None,
    max_wall_clock_s: Annotated[
        float | None,
        typer.Option("--max-wall-clock-s", help="Override the Run wall-clock budget in seconds."),
    ] = None,
    base_url: UrlOption = DEFAULT_BASE_URL,
) -> None:
    """Submit a Task via POST /runs and print the Run id and status."""
    base = base_url.rstrip("/")
    idempotency_key = key if key is not None else f"cli-{uuid4().hex}"
    budget = (
        _CliRunBudget(
            max_steps=max_steps,
            max_tokens=max_tokens,
            max_wall_clock_s=max_wall_clock_s,
        )
        if any(value is not None for value in (max_steps, max_tokens, max_wall_clock_s))
        else None
    )
    payload = _CliRunRequest(
        task=task,
        idempotency_key=idempotency_key,
        agent_id=agent,
        budget=budget,
    ).model_dump(mode="json", exclude_none=True)
    try:
        with httpx.Client(base_url=base, timeout=10.0) as client:
            response = client.post("/runs", json=payload)
    except httpx.HTTPError as exc:
        typer.echo(f"Agent Runtime is unreachable at {base}: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if response.status_code not in (200, 202):
        _echo_http_error("submit Run", response)
        raise typer.Exit(code=1)

    body = response.json()
    typer.echo(f"run_id: {body['run_id']}")
    typer.echo(f"status: {body['status']}")


@app.command()
def status(
    run_id: Annotated[str, typer.Argument(help="Run id returned by `runtime run`.")],
    base_url: UrlOption = DEFAULT_BASE_URL,
) -> None:
    """Fetch a Run by id via GET /runs/{run_id} and print its JSON state."""
    base = base_url.rstrip("/")
    try:
        with httpx.Client(base_url=base, timeout=10.0) as client:
            response = client.get(f"/runs/{run_id}")
    except httpx.HTTPError as exc:
        typer.echo(f"Agent Runtime is unreachable at {base}: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if response.status_code != 200:
        _echo_http_error("fetch Run", response)
        raise typer.Exit(code=1)

    typer.echo(json.dumps(response.json(), ensure_ascii=False, indent=2))


@app.command()
def cancel(
    run_id: Annotated[str, typer.Argument(help="Run id returned by `runtime run`.")],
    base_url: UrlOption = DEFAULT_BASE_URL,
) -> None:
    """Cancel a queued, running or waiting HitL Run via POST /runs/{run_id}/cancel."""
    base = base_url.rstrip("/")
    try:
        with httpx.Client(base_url=base, timeout=10.0) as client:
            response = client.post(f"/runs/{run_id}/cancel")
    except httpx.HTTPError as exc:
        typer.echo(f"Agent Runtime is unreachable at {base}: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if response.status_code != 200:
        _echo_http_error("cancel Run", response)
        raise typer.Exit(code=1)

    typer.echo(json.dumps(response.json(), ensure_ascii=False, indent=2))


@app.command()
def audit(
    run_id: Annotated[str, typer.Argument(help="Run id returned by `runtime run`.")],
    base_url: UrlOption = DEFAULT_BASE_URL,
) -> None:
    """Fetch the ordered Audit chain of a Run via GET /runs/{run_id}/audit."""
    base = base_url.rstrip("/")
    try:
        with httpx.Client(base_url=base, timeout=10.0) as client:
            response = client.get(f"/runs/{run_id}/audit")
    except httpx.HTTPError as exc:
        typer.echo(f"Agent Runtime is unreachable at {base}: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if response.status_code != 200:
        _echo_http_error("fetch audit chain", response)
        raise typer.Exit(code=1)

    typer.echo(json.dumps(response.json(), ensure_ascii=False, indent=2))


@app.command()
def inbox(base_url: UrlOption = DEFAULT_BASE_URL) -> None:
    """List pending HITL requests via GET /hitl?status=pending."""
    base = base_url.rstrip("/")
    try:
        with httpx.Client(base_url=base, timeout=10.0) as client:
            response = client.get("/hitl", params={"status": "pending"})
    except httpx.HTTPError as exc:
        typer.echo(f"Agent Runtime is unreachable at {base}: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if response.status_code != 200:
        _echo_http_error("fetch HITL inbox", response)
        raise typer.Exit(code=1)

    typer.echo(json.dumps(response.json(), ensure_ascii=False, indent=2))


def _resolve_hitl(
    hitl_id: str,
    *,
    payload: dict[str, object],
    base_url: str,
) -> None:
    base = base_url.rstrip("/")
    try:
        with httpx.Client(base_url=base, timeout=10.0) as client:
            response = client.post(f"/hitl/{hitl_id}/resolve", json=payload)
    except httpx.HTTPError as exc:
        typer.echo(f"Agent Runtime is unreachable at {base}: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if response.status_code != 200:
        _echo_http_error("resolve HITL request", response)
        raise typer.Exit(code=1)

    typer.echo(json.dumps(response.json(), ensure_ascii=False, indent=2))


@app.command()
def approve(
    hitl_id: Annotated[str, typer.Argument(help="HITL request id from `runtime inbox`.")],
    comment: Annotated[
        str | None, typer.Option("--comment", help="Optional comment shown to the model.")
    ] = None,
    base_url: UrlOption = DEFAULT_BASE_URL,
) -> None:
    """Approve a pending HITL approval request via POST /hitl/{id}/resolve."""
    payload: dict[str, object] = {"approved": True}
    if comment is not None:
        payload["comment"] = comment
    _resolve_hitl(hitl_id, payload=payload, base_url=base_url)


@app.command()
def reject(
    hitl_id: Annotated[str, typer.Argument(help="HITL request id from `runtime inbox`.")],
    comment: Annotated[
        str | None, typer.Option("--comment", help="Optional rejection comment.")
    ] = None,
    base_url: UrlOption = DEFAULT_BASE_URL,
) -> None:
    """Reject a pending HITL approval request via POST /hitl/{id}/resolve."""
    payload: dict[str, object] = {"approved": False}
    if comment is not None:
        payload["comment"] = comment
    _resolve_hitl(hitl_id, payload=payload, base_url=base_url)


@app.command()
def answer(
    hitl_id: Annotated[str, typer.Argument(help="HITL request id from `runtime inbox`.")],
    text: Annotated[str, typer.Argument(help="Answer to the agent's question.")],
    base_url: UrlOption = DEFAULT_BASE_URL,
) -> None:
    """Answer a pending input-required HITL request via POST /hitl/{id}/resolve."""
    _resolve_hitl(hitl_id, payload={"text": text}, base_url=base_url)


@app.command()
def confirm(
    hitl_id: Annotated[str, typer.Argument(help="HITL request id from `runtime inbox`.")],
    reject_verification: Annotated[
        bool,
        typer.Option(
            "--reject",
            help="Confirm that the receipt is wrong (confirmed=false) and fail the Run.",
        ),
    ] = False,
    comment: Annotated[
        str | None,
        typer.Option("--comment", help="Optional verification comment or rejection reason."),
    ] = None,
    base_url: UrlOption = DEFAULT_BASE_URL,
) -> None:
    """Confirm or reject a pending verification receipt via POST /hitl/{id}/resolve."""
    payload: dict[str, object] = {"confirmed": not reject_verification}
    if comment is not None:
        payload["comment"] = comment
    _resolve_hitl(hitl_id, payload=payload, base_url=base_url)


def main() -> None:
    """Console script entry point."""
    app()


if __name__ == "__main__":
    main()
