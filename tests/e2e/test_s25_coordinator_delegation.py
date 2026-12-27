"""S2.5b-7 e2e: Coordinator delegate_to_agent over A2A (local, external, errors, idempotency)."""

import contextlib
import json
import os
import socket
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import pytest
from tests.support.e2e import (
    api_client,
    instruction_text,
    psql_as_app,
    run_audit,
    submit_run,
    wait_terminal,
)
from tests.support.external_a2a_stub import (
    RunningExternalA2A,
    start_external_a2a_stub,
)
from tests.support.fixtures import (
    COORDINATOR_AGENT_ID,
    COORDINATOR_OUTPUT_SCHEMA,
    COORDINATOR_PROMPT_MARKER,
    MINIMAL_AGENT_ID,
    MINIMAL_OUTPUT_SCHEMA,
    MINIMAL_PROMPT_KEY,
    MINIMAL_PROMPT_MARKER,
    MINIMAL_SKILL_NAME,
    assert_valid_output,
    build_profile_yaml,
)
from tests.support.llm_stub import MINIMAL_ARGS, RunningStub, start_stub
from tests.support.nacos_api import NacosConsoleApi

pytestmark = pytest.mark.e2e

STUB_PORT = int(os.environ.get("LLM_STUB_PORT", "18089"))
EXTERNAL_A2A_PORT = int(os.environ.get("EXTERNAL_A2A_STUB_PORT", "18090"))
REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def stub() -> Iterator[RunningStub]:
    running = start_stub(host="0.0.0.0", port=STUB_PORT)
    try:
        yield running
    finally:
        running.stop()


@pytest.fixture(scope="module")
def external_stub() -> Iterator[RunningExternalA2A]:
    running = start_external_a2a_stub(host="0.0.0.0", port=EXTERNAL_A2A_PORT)
    try:
        yield running
    finally:
        running.stop()


@pytest.fixture(autouse=True)
def _reset_stub(stub: RunningStub) -> None:
    stub.state.reset()


def _compose(*args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", "--profile", "s2.5", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _container_ready_body(service: str) -> dict[str, object] | None:
    script = (
        "import urllib.request; "
        "print(urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=5)"
        ".read().decode())"
    )
    result = _compose("exec", "-T", service, "python", "-c", script, timeout=30)
    if result.returncode != 0:
        return None
    lines = result.stdout.strip().splitlines()
    if not lines:
        return None
    parsed: object = json.loads(lines[-1])
    assert isinstance(parsed, dict), parsed
    return cast(dict[str, object], parsed)


def _wait_coordinator_ready(timeout_s: float = 60.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        body = _container_ready_body("agent-coordinator")
        if body is not None and body.get("status") == "ready":
            return body
        time.sleep(0.5)
    raise AssertionError(f"agent-coordinator did not answer /ready in {timeout_s}s")


def _unused_host_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _count_child_runs(parent_id: str, agent_id: str) -> int:
    result = psql_as_app(
        f"SELECT count(*) FROM runs WHERE parent_run_id = '{parent_id}' AND agent_id = '{agent_id}'"
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    return int(result.stdout.strip())


def _tool_called_events(audit: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        event
        for event in audit
        if event["event_type"] == "tool.called" and event["tool_name"] == "delegate_to_agent"
    ]


def _created_event(audit: list[dict[str, object]]) -> dict[str, object]:
    return next(event for event in audit if event["event_type"] == "run.created")


def test_coordinator_delegates_to_local_minimal_agent_in_another_container(
    stub: RunningStub,
) -> None:
    ready = _wait_coordinator_ready()
    assert ready["status"] == "ready", ready
    assert ready["checks"] == {"database": "ok", "nacos": "ok"}

    with api_client() as client:
        submitted = submit_run(
            client,
            task=(
                "COORDINATE_DELEGATE agent=minimal "
                "task=MINIMAL_OUTPUT: answer delegated from coordinator"
            ),
            agent_id=str(COORDINATOR_AGENT_ID),
            key_prefix="e2e-coord-local",
        )
        assert submitted.status_code == 202, submitted.text
        parent_id = str(cast(dict[str, object], submitted.json())["run_id"])
        parent = wait_terminal(client, parent_id, timeout_s=90.0)
        parent_audit = run_audit(client, parent_id)
        tool_events = _tool_called_events(parent_audit)
        assert len(tool_events) == 1, parent_audit
        tool_payload = cast(dict[str, object], tool_events[0]["payload"])
        child_id = str(tool_payload["child_run_id"])
        child = wait_terminal(client, child_id, timeout_s=60.0)
        child_audit = run_audit(client, child_id)

    assert parent["status"] == "completed", parent
    assert parent["agent_id"] == COORDINATOR_AGENT_ID
    assert parent["parent_run_id"] is None
    output = cast(dict[str, object], parent["output"])
    assert_valid_output(COORDINATOR_OUTPUT_SCHEMA, output)
    assert output["delegated_agent_id"] == MINIMAL_AGENT_ID
    assert output["ok"] is True
    assert output["child_status"] == "completed"
    child_output = cast(dict[str, object], output["child_output"])
    assert child_output["answer"] == MINIMAL_ARGS["answer"]
    assert child_output["confidence"] == MINIMAL_ARGS["confidence"]

    assert tool_payload["target_agent_id"] == MINIMAL_AGENT_ID
    assert tool_payload["task_id"] == child_id
    assert tool_payload["delegation_ok"] is True
    assert tool_payload["child_status"] == "completed"
    assert child_id != parent_id

    assert child["status"] == "completed", child
    assert child["agent_id"] == MINIMAL_AGENT_ID
    assert child["parent_run_id"] == parent_id
    assert child["output"] == MINIMAL_ARGS
    assert_valid_output(MINIMAL_OUTPUT_SCHEMA, child["output"])

    parent_created = cast(dict[str, object], _created_event(parent_audit)["payload"])
    assert parent_created["agent_id"] == COORDINATOR_AGENT_ID
    assert "parent_run_id" not in parent_created
    child_created_events = [event for event in child_audit if event["event_type"] == "run.created"]
    assert len(child_created_events) == 1
    child_created = cast(dict[str, object], child_created_events[0]["payload"])
    assert child_created["agent_id"] == MINIMAL_AGENT_ID
    assert child_created["parent_run_id"] == parent_id
    # The parent audit references the child Run, and the child audit references the parent.
    assert str(tool_payload["child_run_id"]) == str(child_created_events[0]["run_id"])

    requests = stub.state.snapshot()
    assert any(COORDINATOR_PROMPT_MARKER in instruction_text(request) for request in requests)
    assert any(MINIMAL_PROMPT_MARKER in instruction_text(request) for request in requests)


def test_repeated_identical_delegation_reuses_the_same_child_run(
    stub: RunningStub,
) -> None:
    _wait_coordinator_ready()
    marker = f"replay-delegation-{uuid4().hex[:8]}"
    with api_client() as client:
        submitted = submit_run(
            client,
            task=(f"COORDINATE_DELEGATE_TWICE agent=minimal task=MINIMAL_OUTPUT: {marker}"),
            agent_id=str(COORDINATOR_AGENT_ID),
            key_prefix="e2e-coord-idempotent",
        )
        assert submitted.status_code == 202, submitted.text
        parent_id = str(cast(dict[str, object], submitted.json())["run_id"])
        parent = wait_terminal(client, parent_id, timeout_s=90.0)
        parent_audit = run_audit(client, parent_id)
        tool_events = _tool_called_events(parent_audit)

    assert parent["status"] == "completed", parent
    output = cast(dict[str, object], parent["output"])
    assert output["ok"] is True
    child_ids = {
        str(cast(dict[str, object], event["payload"])["child_run_id"]) for event in tool_events
    }
    assert len(tool_events) == 2, parent_audit
    assert len(child_ids) == 1, tool_events
    child_id = next(iter(child_ids))
    assert _count_child_runs(parent_id, MINIMAL_AGENT_ID) == 1
    with api_client() as client:
        child = wait_terminal(client, child_id, timeout_s=60.0)
        child_audit = run_audit(client, child_id)
    assert child["parent_run_id"] == parent_id
    assert child["status"] == "completed"
    assert child["output"] == MINIMAL_ARGS
    created = [event for event in child_audit if event["event_type"] == "run.created"]
    assert len(created) == 1

    minimal_requests = [
        request
        for request in stub.state.snapshot()
        if MINIMAL_PROMPT_MARKER in instruction_text(request)
        and marker in json.dumps(request, ensure_ascii=False)
    ]
    assert len(minimal_requests) == 1, "repeated delegation must not re-run the child LLM"


def test_external_a2a_agent_registered_in_nacos_by_agent_card_url_works_like_local(
    nacos_api: NacosConsoleApi,
    external_stub: RunningExternalA2A,
) -> None:
    _wait_coordinator_ready()
    suffix = uuid4().hex[:8]
    external_agent_id = f"e2e-external-{suffix}"
    profile = build_profile_yaml(
        agent_id=external_agent_id,
        name="External A2A agent",
        description="External A2A agent registered by Agent Card URL.",
        prompt={"key": MINIMAL_PROMPT_KEY, "label": "latest"},
        skills=[{"name": MINIMAL_SKILL_NAME, "label": "latest"}],
        output_schema=MINIMAL_OUTPUT_SCHEMA,
        agent_card_url=external_stub.card_url,
    )
    try:
        nacos_api.publish_agent_profile(external_agent_id, profile)
        external_stub.state.requests.clear()
        with api_client() as client:
            submitted = submit_run(
                client,
                task=(f"COORDINATE_DELEGATE agent={external_agent_id} task=ask the external agent"),
                agent_id=str(COORDINATOR_AGENT_ID),
                key_prefix="e2e-coord-external",
            )
            assert submitted.status_code == 202, submitted.text
            parent_id = str(cast(dict[str, object], submitted.json())["run_id"])
            parent = wait_terminal(client, parent_id, timeout_s=90.0)
            parent_audit = run_audit(client, parent_id)

        assert parent["status"] == "completed", parent
        output = cast(dict[str, object], parent["output"])
        assert_valid_output(COORDINATOR_OUTPUT_SCHEMA, output)
        assert output["delegated_agent_id"] == external_agent_id
        assert output["ok"] is True
        assert output["child_status"] == "completed"
        child_output = cast(dict[str, object], output["child_output"])
        assert child_output == {
            "answer": "EXTERNAL_ANSWER: ask the external agent",
            "confidence": 0.8,
        }
        tool_events = _tool_called_events(parent_audit)
        assert len(tool_events) == 1
        tool_payload = cast(dict[str, object], tool_events[0]["payload"])
        assert tool_payload["target_agent_id"] == external_agent_id
        assert tool_payload["delegation_ok"] is True
        assert tool_payload["child_status"] == "completed"
        external_requests = external_stub.state.snapshot()
        assert len(external_requests) == 1, external_requests
        message = external_requests[0]
        message_id = str(message["messageId"])
        metadata = cast(dict[str, object], message["metadata"])
        assert message_id.startswith("delegate-")
        assert metadata["idempotency_key"] == message_id
        assert metadata["parent_run_id"] == parent_id
        assert tool_payload["child_run_id"] == f"external-task-{message_id}"
        assert external_stub.state.card_requests >= 1
    finally:
        with contextlib.suppress(AssertionError, httpx.HTTPError):
            nacos_api.delete_config(f"agent.profile.{external_agent_id}")


def test_unavailable_endpoint_and_unknown_agent_return_structured_tool_errors(
    nacos_api: NacosConsoleApi,
) -> None:
    _wait_coordinator_ready()
    suffix = uuid4().hex[:8]
    unreachable_agent_id = f"e2e-unreachable-{suffix}"
    unreachable_port = _unused_host_port()
    profile = build_profile_yaml(
        agent_id=unreachable_agent_id,
        name="Unreachable external agent",
        description="External A2A agent whose endpoint is down.",
        prompt={"key": MINIMAL_PROMPT_KEY, "label": "latest"},
        output_schema=MINIMAL_OUTPUT_SCHEMA,
        agent_card_url=(
            f"http://host.docker.internal:{unreachable_port}/.well-known/agent-card.json"
        ),
    )
    try:
        nacos_api.publish_agent_profile(unreachable_agent_id, profile)
        with api_client() as client:
            unreachable = submit_run(
                client,
                task=f"COORDINATE_DELEGATE agent={unreachable_agent_id} task=reach the agent",
                agent_id=str(COORDINATOR_AGENT_ID),
                key_prefix="e2e-coord-unreachable",
            )
            assert unreachable.status_code == 202, unreachable.text
            unreachable_id = str(cast(dict[str, object], unreachable.json())["run_id"])
            unreachable_run = wait_terminal(client, unreachable_id, timeout_s=90.0)
            unreachable_audit = run_audit(client, unreachable_id)

            unknown_agent_id = f"e2e-unknown-{suffix}"
            unknown = submit_run(
                client,
                task=f"COORDINATE_DELEGATE agent={unknown_agent_id} task=do something",
                agent_id=str(COORDINATOR_AGENT_ID),
                key_prefix="e2e-coord-unknown",
            )
            assert unknown.status_code == 202, unknown.text
            unknown_id = str(cast(dict[str, object], unknown.json())["run_id"])
            unknown_run = wait_terminal(client, unknown_id, timeout_s=90.0)
            unknown_audit = run_audit(client, unknown_id)

        assert unreachable_run["status"] == "completed", unreachable_run
        unreachable_output = cast(dict[str, object], unreachable_run["output"])
        assert_valid_output(COORDINATOR_OUTPUT_SCHEMA, unreachable_output)
        assert unreachable_output["ok"] is False
        assert unreachable_output["delegated_agent_id"] == unreachable_agent_id
        assert unreachable_output["error_code"] == "a2a_unavailable"
        unreachable_tool = _tool_called_events(unreachable_audit)
        assert len(unreachable_tool) == 1
        unreachable_payload = cast(dict[str, object], unreachable_tool[0]["payload"])
        assert unreachable_payload["delegation_ok"] is False
        assert unreachable_payload["error_code"] == "a2a_unavailable"
        assert unreachable_payload["target_agent_id"] == unreachable_agent_id

        assert unknown_run["status"] == "completed", unknown_run
        unknown_output = cast(dict[str, object], unknown_run["output"])
        assert_valid_output(COORDINATOR_OUTPUT_SCHEMA, unknown_output)
        assert unknown_output["ok"] is False
        assert unknown_output["delegated_agent_id"] == unknown_agent_id
        assert unknown_output["error_code"] == "agent_not_found"
        unknown_tool = _tool_called_events(unknown_audit)
        assert len(unknown_tool) == 1
        unknown_payload = cast(dict[str, object], unknown_tool[0]["payload"])
        assert unknown_payload["delegation_ok"] is False
        assert unknown_payload["error_code"] == "agent_not_found"
        assert unknown_payload["target_agent_id"] == unknown_agent_id
    finally:
        with contextlib.suppress(AssertionError, httpx.HTTPError):
            nacos_api.delete_config(f"agent.profile.{unreachable_agent_id}")
