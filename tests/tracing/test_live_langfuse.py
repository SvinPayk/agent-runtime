"""Live Langfuse Cloud tracing test (uv run pytest -m tracing).

Requires a running s5 (or s2.5) stack configured with Langfuse Cloud credentials and tracing
enabled in .env:
  LANGFUSE_TRACING_ENABLED=true
  LANGFUSE_HOST=https://cloud.langfuse.com
  LANGFUSE_PUBLIC_KEY=pk-lf-...
  LANGFUSE_SECRET_KEY=sk-lf-...
  LANGFUSE_CAPTURE_CONTENT=false

The stack may use the real DeepSeek endpoint or an externally started scripted LLM stub
(`uv run python -m tests.support.llm_stub --port 18089` with LLM_BASE_URL pointing to it).
Then:
  docker compose --profile s5 up -d --build --wait
  uv run pytest -m tracing
"""

import json
import os
import time
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import pytest
from tests.support.e2e import api_client, submit_run, wait_terminal
from tests.support.fixtures import NOTES_OUTPUT_SCHEMA, assert_valid_output

from agent_runtime.infrastructure.tracing import trace_id_for_run

pytestmark = pytest.mark.tracing

REPO_ROOT = Path(__file__).resolve().parents[2]


def _dotenv_values() -> dict[str, str]:
    env_file = REPO_ROOT / ".env"
    if not env_file.exists():
        return {}
    values: dict[str, str] = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip().strip("\"'")
    return values


def _configured(name: str, default: str = "") -> str:
    """Resolve a setting like pydantic-settings: process env wins over .env."""
    if name in os.environ:
        return os.environ[name]
    return _dotenv_values().get(name, default)


def _skip_reason() -> str | None:
    if _configured("LANGFUSE_TRACING_ENABLED", "false").strip().lower() != "true":
        return "LANGFUSE_TRACING_ENABLED is not true; live Langfuse verification is skipped"
    missing = [
        name
        for name in ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")
        if not _configured(name).strip()
    ]
    if missing:
        return f"missing Langfuse configuration: {', '.join(missing)}"
    return None


@pytest.fixture(scope="module", autouse=True)
def _require_live_langfuse() -> None:
    reason = _skip_reason()
    if reason is not None:
        pytest.skip(reason)


def _observations(body: object) -> list[dict[str, object]]:
    if not isinstance(body, dict):
        return []
    data = cast(dict[str, object], body).get("data")
    if not isinstance(data, list):
        return []
    items = cast(list[object], data)
    return [cast(dict[str, object], item) for item in items if isinstance(item, dict)]


def _has_positive_usage(observation: dict[str, object]) -> bool:
    for key in ("usage", "usageDetails"):
        value = observation.get(key)
        if not isinstance(value, dict):
            continue
        for raw in cast(dict[str, object], value).values():
            if isinstance(raw, int | float) and raw > 0:
                return True
    return False


def _wait_for_trace(
    client: httpx.Client, *, trace_id: str, marker: str, capture_content: bool
) -> list[dict[str, object]]:
    deadline = time.monotonic() + 90.0
    last: object = None
    while time.monotonic() < deadline:
        response = client.get(
            "/api/public/v2/observations",
            params={"traceId": trace_id, "fields": "core,basic,metadata", "limit": 100},
        )
        if response.status_code == 200:
            last = response.json()
            observations = _observations(last)
            payload = json.dumps(last, ensure_ascii=False)
            names = {str(observation.get("name", "")) for observation in observations}
            has_spans = (
                any(name == "run" or name.startswith("invoke_agent") for name in names)
                and any(name.startswith("chat") for name in names)
                and any(name.startswith("execute_tool") for name in names)
            )
            has_metadata = (
                "run.id" in payload
                and str(trace_id) in payload
                and "tool.name" in payload
                and "tool.risk_tier" in payload
            )
            has_usage = any(_has_positive_usage(observation) for observation in observations)
            content_ok = capture_content or marker not in payload
            if has_spans and has_metadata and has_usage and content_ok:
                return observations
        time.sleep(1.0)
    raise AssertionError(f"Langfuse trace {trace_id} did not appear in time; last: {last}")


def test_live_langfuse_receives_run_trace_with_metadata_and_usage() -> None:
    host = _configured("LANGFUSE_HOST").strip().rstrip("/")
    public_key = _configured("LANGFUSE_PUBLIC_KEY").strip()
    secret_key = _configured("LANGFUSE_SECRET_KEY").strip()
    capture_content = _configured("LANGFUSE_CAPTURE_CONTENT", "false").strip().lower() == "true"
    marker = f"TRACE_LIVE_CONTENT_MARKER_{uuid4().hex}"
    task = (
        "Прочитай заметки в /data и собери сущности и наблюдения "
        f"про книги, путешествия и рецепты. Верни NotesReport с цитатами из файлов. {marker}"
    )

    with api_client() as client:
        submitted = submit_run(client, task=task, key_prefix="tracing-live", agent_id="default")
        assert submitted.status_code == 202, submitted.text
        run_id = str(cast(dict[str, object], submitted.json())["run_id"])
        terminal = wait_terminal(client, run_id, timeout_s=180.0)

    assert terminal["status"] == "completed", terminal
    assert_valid_output(NOTES_OUTPUT_SCHEMA, terminal["output"])

    trace_id = trace_id_for_run(run_id)
    with httpx.Client(
        base_url=host,
        auth=(public_key, secret_key),
        timeout=20.0,
        headers={"x-langfuse-ingestion-version": "4"},
    ) as langfuse:
        observations = _wait_for_trace(
            langfuse,
            trace_id=trace_id,
            marker=marker,
            capture_content=capture_content,
        )

    names = {str(observation.get("name", "")) for observation in observations}
    payload = json.dumps(observations, ensure_ascii=False)
    assert any(name == "run" or name.startswith("invoke_agent") for name in names), names
    assert any(name.startswith("chat") for name in names), names
    assert any(name.startswith("execute_tool") for name in names), names
    assert "run.id" in payload
    assert run_id in payload
    assert "task.id" in payload
    assert "tool.name" in payload
    assert "tool.risk_tier" in payload
    assert any(_has_positive_usage(observation) for observation in observations)
    if not capture_content:
        assert marker not in payload
