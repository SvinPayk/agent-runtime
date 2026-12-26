"""Thin HTTP CLI client for the Agent Runtime API."""

from typing import Annotated

import httpx
import typer

DEFAULT_BASE_URL = "http://127.0.0.1:8000"

app = typer.Typer(
    help="Agent Runtime CLI: a thin HTTP client to the Agent Runtime API.",
    no_args_is_help=True,
)


@app.callback()
def _root() -> None:
    """Agent Runtime CLI: a thin HTTP client to the Agent Runtime API."""


@app.command()
def health(
    base_url: Annotated[
        str,
        typer.Option("--url", envvar="AGENT_RUNTIME_URL", help="Base URL of the HTTP API."),
    ] = DEFAULT_BASE_URL,
) -> None:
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


def main() -> None:
    """Console script entry point."""
    app()
