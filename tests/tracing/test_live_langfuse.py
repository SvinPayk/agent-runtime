"""Live Langfuse Cloud tracing tests (uv run pytest -m tracing).

Requires a running s5 (or newer) stack configured with Langfuse Cloud credentials and tracing
enabled in .env (or process env, which takes precedence via the project Settings):
  LANGFUSE_TRACING_ENABLED=true
  LANGFUSE_HOST=https://cloud.langfuse.com
  LANGFUSE_PUBLIC_KEY=pk-lf-...
  LANGFUSE_SECRET_KEY=sk-lf-...
  LANGFUSE_CAPTURE_CONTENT=false

The stack may use the real DeepSeek endpoint or the scripted LLM stub:
  LLM_BASE_URL=http://host.docker.internal:18089
  LLM_API_KEY=stub-key
  MCP_SERVERS=filesystem=http://mcp-filesystem:3001/mcp,memory=http://mcp-memory:3001/mcp
When LLM_BASE_URL points to a local/stub host, this test module starts the scripted stub in-process
(like the e2e suites). Then:
  docker compose --profile s5 up -d --build --wait
  uv run pytest -m tracing

The first scenario verifies a read Run trace (spans, metadata, usage, content suppression). The
second scenario drives a scripted approval + verification write Run to verify HITL spans/attrs
and ledger/tool attributes; it is skipped unless the stack uses the scripted stub and configures
the `memory` MCP server. The Ledger replay=true branch itself is covered deterministically in
tests/unit/test_tracing.py (a live replay needs a crash/restart mid-resume).
"""

import json
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError
from tests.support.e2e import api_client, submit_run, wait_terminal
from tests.support.fixtures import NOTES_OUTPUT_SCHEMA, assert_valid_output
from tests.support.llm_stub import RunningStub, start_stub

from agent_runtime.domain.runs import RunId
from agent_runtime.infrastructure.config import Settings, load_settings
from agent_runtime.infrastructure.tracing import trace_id_for_run

pytestmark = pytest.mark.tracing

REPO_ROOT = Path(__file__).resolve().parents[2]
LOCAL_LLM_HOSTS = {"localhost", "127.0.0.1", "host.docker.internal", "::1"}


def _skip_reason(settings: Settings) -> str | None:
    if not settings.langfuse_tracing_enabled:
        return "LANGFUSE_TRACING_ENABLED is not true; live Langfuse verification is skipped"
    if not settings.langfuse_host_valid:
        return "LANGFUSE_HOST is not a valid http(s) URL; live Langfuse verification is skipped"
    missing = [
        name
        for name, value in (
            ("LANGFUSE_HOST", settings.langfuse_host),
            ("LANGFUSE_PUBLIC_KEY", settings.langfuse_public_key.get_secret_value().strip()),
            ("LANGFUSE_SECRET_KEY", settings.langfuse_secret_key.get_secret_value().strip()),
        )
        if not value
    ]
    if missing:
        return f"missing Langfuse configuration: {', '.join(missing)}"
    return None


@pytest.fixture(scope="module")
def live_settings() -> Settings:
    try:
        settings = load_settings(env_file=REPO_ROOT / ".env")
    except ValidationError:
        pytest.skip(
            "runtime Settings cannot be loaded from environment/.env; "
            "live Langfuse verification is skipped"
        )
    reason = _skip_reason(settings)
    if reason is not None:
        pytest.skip(reason)
    return settings


def _local_stub_port(settings: Settings) -> int | None:
    parsed = urlparse(settings.llm_base_url)
    if parsed.hostname not in LOCAL_LLM_HOSTS:
        return None
    return parsed.port or 18089


@pytest.fixture(scope="module", autouse=True)
def stub(live_settings: Settings) -> Iterator[RunningStub | None]:
    port = _local_stub_port(live_settings)
    if port is None:
        yield None
        return
    try:
        running = start_stub(host="0.0.0.0", port=port)
    except OSError:
        # An externally started scripted stub already listens on the configured port.
        yield None
        return
    try:
        yield running
    finally:
        running.stop()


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


def _is_tool_observation(observation: dict[str, object], tool_name: str | None = None) -> bool:
    """Match raw OTel and Langfuse v4 display names/types for a Tool call observation."""
    name = str(observation.get("name", ""))
    if observation.get("type") == "TOOL":
        if tool_name is None:
            return True
        return name == tool_name or name.startswith(f"execute_tool {tool_name}")
    if not name.startswith("execute_tool"):
        return False
    return tool_name is None or name.startswith(f"execute_tool {tool_name}")


def _is_agent_observation(observation: dict[str, object]) -> bool:
    """Match raw OTel and Langfuse v4 display names/types for an agent run observation."""
    name = str(observation.get("name", ""))
    return observation.get("type") == "AGENT" or name.startswith("invoke_agent")


type TraceReady = Callable[[list[dict[str, object]], str], bool]


def _wait_for_observations(
    client: httpx.Client, *, trace_id: str, ready: TraceReady
) -> tuple[list[dict[str, object]], str]:
    deadline = time.monotonic() + 90.0
    last: object = None
    while time.monotonic() < deadline:
        response = client.get(
            "/api/public/v2/observations",
            params={
                "traceId": trace_id,
                "fields": "core,basic,metadata,usage,io",
                "limit": 100,
            },
        )
        if response.status_code == 200:
            last = response.json()
            observations = _observations(last)
            payload = json.dumps(last, ensure_ascii=False)
            if ready(observations, payload):
                return observations, payload
        time.sleep(1.0)
    raise AssertionError(f"Langfuse trace {trace_id} did not appear in time; last: {last}")


def _has_chat_observation(observations: list[dict[str, object]]) -> bool:
    return any(
        observation.get("type") == "GENERATION"
        or str(observation.get("name", "")).startswith("chat")
        for observation in observations
    )


def _content_captured_matches(payload: str, marker: str, capture_content: bool) -> bool:
    return marker in payload if capture_content else marker not in payload


def _run_root_observation(observations: list[dict[str, object]]) -> dict[str, object] | None:
    for observation in observations:
        if observation.get("name") == "run" and observation.get("isRootObservation") is True:
            return observation
    return None


def _hitl_observations_are_nested(observations: list[dict[str, object]]) -> bool:
    root = _run_root_observation(observations)
    if root is None:
        return False
    hitls = [
        observation
        for observation in observations
        if str(observation.get("name", "")).startswith("hitl.")
    ]
    return bool(hitls) and all(
        observation.get("parentObservationId") == root.get("id") for observation in hitls
    )


def _read_trace_ready(*, trace_id: str, marker: str, capture_content: bool) -> TraceReady:
    def ready(observations: list[dict[str, object]], payload: str) -> bool:
        has_spans = (
            any(_is_agent_observation(observation) for observation in observations)
            and _has_chat_observation(observations)
            and any(_is_tool_observation(observation) for observation in observations)
            and _run_root_observation(observations) is not None
        )
        has_metadata = (
            "run.id" in payload
            and trace_id in payload
            and "tool.name" in payload
            and "tool.risk_tier" in payload
        )
        has_usage = any(_has_positive_usage(observation) for observation in observations)
        return (
            has_spans
            and has_metadata
            and has_usage
            and _content_captured_matches(payload, marker, capture_content)
        )

    return ready


def _hitl_trace_ready(*, trace_id: str, marker: str, capture_content: bool) -> TraceReady:
    def ready(observations: list[dict[str, object]], payload: str) -> bool:
        names = [str(observation.get("name", "")) for observation in observations]
        has_spans = (
            any(_is_agent_observation(observation) for observation in observations)
            and _has_chat_observation(observations)
            and any(
                _is_tool_observation(observation, "create_entities") for observation in observations
            )
            and names.count("hitl.request") >= 2
            and names.count("hitl.wait") >= 2
            and _run_root_observation(observations) is not None
        )
        has_metadata = (
            "run.id" in payload
            and trace_id in payload
            and "task.id" in payload
            and "hitl.kind" in payload
            and "hitl.outcome" in payload
            and "tool.name" in payload
            and "tool.risk_tier" in payload
            and "ledger.replayed" in payload
        )
        has_usage = any(_has_positive_usage(observation) for observation in observations)
        return (
            has_spans
            and has_metadata
            and has_usage
            and _hitl_observations_are_nested(observations)
            and _content_captured_matches(payload, marker, capture_content)
        )

    return ready


def _langfuse_client(settings: Settings) -> httpx.Client:
    return httpx.Client(
        base_url=settings.langfuse_host,
        auth=(
            settings.langfuse_public_key.get_secret_value().strip(),
            settings.langfuse_secret_key.get_secret_value().strip(),
        ),
        timeout=20.0,
        headers={"x-langfuse-ingestion-version": "4"},
    )


def _wait_for_terminal_allowing_hitl(
    client: httpx.Client, run_id: str, *, timeout_s: float = 180.0
) -> dict[str, object]:
    """Wait for a terminal Run status; the Run may still be waiting_hitl before worker resume."""
    deadline = time.monotonic() + timeout_s
    last: dict[str, object] = {}
    while time.monotonic() < deadline:
        response = client.get(f"/runs/{run_id}")
        assert response.status_code == 200, response.text
        body = cast(dict[str, object], response.json())
        last = body
        if body["status"] in ("completed", "failed", "cancelled", "budget_exceeded"):
            return body
        time.sleep(0.2)
    raise AssertionError(f"Run {run_id} did not reach a terminal status in {timeout_s}s: {last}")


def _hitl_for_run(client: httpx.Client, run_id: str) -> list[dict[str, object]]:
    response = client.get("/hitl", params={"status": "pending"})
    assert response.status_code == 200, response.text
    raw = cast(list[object], response.json())
    return [
        cast(dict[str, object], item)
        for item in raw
        if isinstance(item, dict) and cast(dict[str, object], item).get("run_id") == run_id
    ]


def _wait_for_pending_hitl(
    client: httpx.Client, run_id: str, *, kind: str, timeout_s: float = 120.0
) -> dict[str, object]:
    deadline = time.monotonic() + timeout_s
    last: list[dict[str, object]] = []
    while time.monotonic() < deadline:
        last = _hitl_for_run(client, run_id)
        matching = [item for item in last if item.get("kind") == kind]
        if len(matching) == 1:
            return matching[0]
        time.sleep(0.2)
    raise AssertionError(
        f"Run {run_id} did not get one pending {kind} HITL in {timeout_s}s; last: {last}"
    )


def _hitl_stack_skip_reason(settings: Settings) -> str | None:
    if _local_stub_port(settings) is None:
        return (
            "live HITL tracing needs the scripted LLM stub (LLM_BASE_URL pointing to a local "
            "stub such as host.docker.internal:18089); skipped"
        )
    try:
        servers = settings.mcp_server_urls()
    except ValueError:
        return "MCP_SERVERS cannot be parsed; live HITL tracing is skipped"
    if "memory" not in servers:
        return "live HITL tracing needs MCP_SERVERS to include the memory server; skipped"
    return None


def test_live_langfuse_receives_run_trace_with_metadata_and_usage(
    live_settings: Settings,
) -> None:
    capture_content = live_settings.langfuse_capture_content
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

    trace_id = trace_id_for_run(RunId(run_id))
    with _langfuse_client(live_settings) as langfuse:
        observations, payload = _wait_for_observations(
            langfuse,
            trace_id=trace_id,
            ready=_read_trace_ready(
                trace_id=trace_id,
                marker=marker,
                capture_content=capture_content,
            ),
        )

    names = [str(observation.get("name", "")) for observation in observations]
    assert any(_is_agent_observation(observation) for observation in observations), names
    assert _has_chat_observation(observations), names
    assert any(_is_tool_observation(observation) for observation in observations), names
    assert _run_root_observation(observations) is not None, observations
    assert "run.id" in payload
    assert run_id in payload
    assert "task.id" in payload
    assert "tool.name" in payload
    assert "tool.risk_tier" in payload
    assert any(_has_positive_usage(observation) for observation in observations)
    assert _content_captured_matches(payload, marker, capture_content)


def test_live_langfuse_receives_hitl_and_ledger_trace(live_settings: Settings) -> None:
    reason = _hitl_stack_skip_reason(live_settings)
    if reason is not None:
        pytest.skip(reason)
    capture_content = live_settings.langfuse_capture_content
    marker = f"TRACE_LIVE_HITL_MARKER_{uuid4().hex}"
    token = uuid4().hex[:12]
    task = f"S4_WRITE:{token}: save the entity to the knowledge graph {marker}"

    with api_client() as client:
        submitted = submit_run(
            client, task=task, key_prefix="tracing-live-hitl", agent_id="default"
        )
        assert submitted.status_code == 202, submitted.text
        run_id = str(cast(dict[str, object], submitted.json())["run_id"])
        approval = _wait_for_pending_hitl(client, run_id, kind="approval")
        resolved = client.post(f"/hitl/{approval['id']}/resolve", json={"approved": True})
        assert resolved.status_code == 200, resolved.text
        verification = _wait_for_pending_hitl(client, run_id, kind="verification")
        confirmed = client.post(f"/hitl/{verification['id']}/resolve", json={"confirmed": True})
        assert confirmed.status_code == 200, confirmed.text
        terminal = _wait_for_terminal_allowing_hitl(client, run_id, timeout_s=180.0)

    assert terminal["status"] == "completed", terminal
    assert_valid_output(NOTES_OUTPUT_SCHEMA, terminal["output"])

    trace_id = trace_id_for_run(RunId(run_id))
    with _langfuse_client(live_settings) as langfuse:
        observations, payload = _wait_for_observations(
            langfuse,
            trace_id=trace_id,
            ready=_hitl_trace_ready(
                trace_id=trace_id,
                marker=marker,
                capture_content=capture_content,
            ),
        )

    names = [str(observation.get("name", "")) for observation in observations]
    assert any(_is_agent_observation(observation) for observation in observations), names
    assert _has_chat_observation(observations), names
    assert any(
        _is_tool_observation(observation, "create_entities") for observation in observations
    ), names
    assert names.count("hitl.request") >= 2, names
    assert names.count("hitl.wait") >= 2, names
    assert _hitl_observations_are_nested(observations), observations
    assert "run.id" in payload
    assert run_id in payload
    assert "task.id" in payload
    assert "hitl.kind" in payload
    assert "hitl.outcome" in payload
    assert "approved" in payload
    assert "confirmed" in payload
    assert str(approval["id"]) in payload
    assert str(verification["id"]) in payload
    assert "tool.name" in payload
    assert "tool.risk_tier" in payload
    assert "non_idempotent_write" in payload
    assert "ledger.replayed" in payload
    assert _content_captured_matches(payload, marker, capture_content)
