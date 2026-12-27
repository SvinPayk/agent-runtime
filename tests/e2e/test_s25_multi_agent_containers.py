"""S2.5b-5 e2e: multi-agent compose layout, agent_id routing and worker isolation."""

import contextlib
import json
import os
import subprocess
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest
from tests.support.e2e import api_client as _client
from tests.support.e2e import instruction_text as _instruction_text
from tests.support.e2e import run_audit as _audit
from tests.support.e2e import snapshot_from_db as _snapshot_from_db
from tests.support.e2e import submit_run, wait_terminal
from tests.support.fixtures import (
    COORDINATOR_AGENT_ID,
    DEMO_AGENT_CARDS,
    DEMO_PROMPT_MARKER,
    MINIMAL_AGENT_ID,
    MINIMAL_OUTPUT_SCHEMA,
    MINIMAL_PROMPT_KEY,
    MINIMAL_PROMPT_MARKER,
    MINIMAL_SKILL_MARKER,
    MINIMAL_SKILL_NAME,
    NOTES_OUTPUT_SCHEMA,
    OPERATOR_AGENT_ID,
    assert_valid_output,
    build_profile_yaml,
)
from tests.support.llm_stub import MINIMAL_ARGS, RunningStub, start_stub
from tests.support.nacos_api import NacosConsoleApi

pytestmark = pytest.mark.e2e

STUB_PORT = int(os.environ.get("LLM_STUB_PORT", "18089"))
REPO_ROOT = Path(__file__).resolve().parents[2]
AGENT_SERVICES = {
    "agent-operator": OPERATOR_AGENT_ID,
    "agent-default": "default",
    "agent-minimal": MINIMAL_AGENT_ID,
    "agent-coordinator": COORDINATOR_AGENT_ID,
}


@pytest.fixture(scope="module")
def stub() -> Iterator[RunningStub]:
    running = start_stub(host="0.0.0.0", port=STUB_PORT)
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


def _wait_container_ready(service: str, timeout_s: float = 60.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        body = _container_ready_body(service)
        if body is not None:
            return body
        time.sleep(0.5)
    raise AssertionError(f"{service} did not answer /ready in {timeout_s}s")


def _compose_ps() -> list[dict[str, object]]:
    result = _compose("ps", "--format", "json")
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    raw = result.stdout.strip()
    assert raw, "docker compose ps returned no containers"
    try:
        parsed: object = json.loads(raw)
    except json.JSONDecodeError:
        return [
            cast(dict[str, object], json.loads(line)) for line in raw.splitlines() if line.strip()
        ]
    if isinstance(parsed, list):
        return [cast(dict[str, object], item) for item in cast(list[object], parsed)]
    assert isinstance(parsed, dict), parsed
    return [cast(dict[str, object], parsed)]


def _image_id(service: str) -> str:
    container = _compose("ps", "-q", service)
    assert container.returncode == 0, container.stderr
    container_id = container.stdout.strip().splitlines()[0]
    inspected = subprocess.run(
        ["docker", "inspect", "--format", "{{.Image}}", container_id],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert inspected.returncode == 0, inspected.stderr
    return inspected.stdout.strip()


def _request_with_marker(requests: list[dict[str, object]], marker: str) -> dict[str, object]:
    for request in requests:
        if marker in json.dumps(request, ensure_ascii=False):
            return request
    raise AssertionError(f"no LLM stub request contained {marker!r}")


def test_each_container_readiness_checks_its_own_profile_mcp_servers() -> None:
    expected_checks = {
        "agent-operator": {"database", "mcp_filesystem", "mcp_memory", "nacos"},
        "agent-default": {"database", "mcp_filesystem", "mcp_memory", "nacos"},
        "agent-minimal": {"database", "mcp_memory", "nacos"},
        "agent-coordinator": {"database", "nacos"},
    }
    for service, expected in expected_checks.items():
        body = _wait_container_ready(service)
        assert body["status"] == "ready", (service, body)
        checks = cast(dict[str, object], body["checks"])
        assert set(checks) == expected, (service, checks)
        assert all(value == "ok" for value in checks.values()), (service, checks)


def test_all_agent_containers_use_one_image_and_only_operator_publishes_loopback_port() -> None:
    image_ids = {_image_id(service) for service in AGENT_SERVICES}
    assert len(image_ids) == 1, f"all agents must run the same generic image: {image_ids}"

    rows = {str(row["Service"]): row for row in _compose_ps() if "Service" in row}
    for service in AGENT_SERVICES:
        assert service in rows, (service, rows)
        row = rows[service]
        assert str(row.get("State", "")).lower() == "running", row
        publishers = cast(list[object], row.get("Publishers", []))
        published = [
            cast(dict[str, object], publisher)
            for publisher in publishers
            if isinstance(publisher, dict)
            and int(str(cast(dict[str, object], publisher).get("PublishedPort", "0"))) != 0
        ]
        if service == "agent-operator":
            assert len(published) == 1, row
            assert published[0]["URL"] == "127.0.0.1", published
        else:
            assert published == [], (service, published)


def test_post_runs_routes_by_agent_id_and_agents_complete_runs_independently(
    stub: RunningStub,
) -> None:
    suffix = uuid4().hex[:8]
    shared_key = f"e2e-shared-agents-{suffix}"
    default_payload = {
        "task": "Read the notes in /data and build the notes report.",
        "idempotency_key": shared_key,
        "agent_id": "default",
    }
    minimal_payload = {
        "task": "MINIMAL_OUTPUT: answer with the minimal schema.",
        "idempotency_key": shared_key,
        "agent_id": MINIMAL_AGENT_ID,
    }
    operator_payload = {
        "task": "Read the notes in /data and build the notes report.",
        "idempotency_key": f"e2e-operator-default-{suffix}",
    }

    with _client() as client:
        default_submitted = client.post("/runs", json=default_payload)
        minimal_submitted = client.post("/runs", json=minimal_payload)
        operator_submitted = client.post("/runs", json=operator_payload)
        assert default_submitted.status_code == 202, default_submitted.text
        assert minimal_submitted.status_code == 202, minimal_submitted.text
        assert operator_submitted.status_code == 202, operator_submitted.text

        default_id = str(cast(dict[str, object], default_submitted.json())["run_id"])
        minimal_id = str(cast(dict[str, object], minimal_submitted.json())["run_id"])
        operator_id = str(cast(dict[str, object], operator_submitted.json())["run_id"])
        assert len({default_id, minimal_id, operator_id}) == 3

        default_replay = client.post("/runs", json=default_payload)
        minimal_replay = client.post("/runs", json=minimal_payload)
        assert default_replay.status_code == 200
        assert minimal_replay.status_code == 200
        assert default_replay.json()["run_id"] == default_id
        assert minimal_replay.json()["run_id"] == minimal_id

        default_terminal = wait_terminal(client, default_id)
        minimal_terminal = wait_terminal(client, minimal_id)
        operator_terminal = wait_terminal(client, operator_id)
        default_audit = _audit(client, default_id)
        minimal_audit = _audit(client, minimal_id)
        operator_audit = _audit(client, operator_id)
        default_snapshot = _snapshot_from_db(default_id)
        minimal_snapshot = _snapshot_from_db(minimal_id)

    assert default_terminal["status"] == "completed", default_terminal
    assert default_terminal["agent_id"] == "default"
    assert_valid_output(NOTES_OUTPUT_SCHEMA, default_terminal["output"])
    assert minimal_terminal["status"] == "completed", minimal_terminal
    assert minimal_terminal["agent_id"] == MINIMAL_AGENT_ID
    assert_valid_output(MINIMAL_OUTPUT_SCHEMA, minimal_terminal["output"])
    assert cast(dict[str, object], minimal_terminal["output"])["answer"] == MINIMAL_ARGS["answer"]
    assert operator_terminal["status"] == "completed", operator_terminal
    assert operator_terminal["agent_id"] == OPERATOR_AGENT_ID
    assert_valid_output(NOTES_OUTPUT_SCHEMA, operator_terminal["output"])

    requests = stub.state.snapshot()
    minimal_request = _request_with_marker(requests, MINIMAL_PROMPT_MARKER)
    minimal_instructions = _instruction_text(minimal_request)
    assert MINIMAL_PROMPT_MARKER in minimal_instructions
    assert MINIMAL_SKILL_MARKER in minimal_instructions
    assert DEMO_PROMPT_MARKER not in minimal_instructions
    assert any(DEMO_PROMPT_MARKER in _instruction_text(request) for request in requests)

    for audit, expected_agent in (
        (default_audit, "default"),
        (minimal_audit, MINIMAL_AGENT_ID),
        (operator_audit, OPERATOR_AGENT_ID),
    ):
        created = cast(dict[str, object], audit[0]["payload"])
        assert audit[0]["event_type"] == "run.created"
        assert created["agent_id"] == expected_agent
    assert default_snapshot["agent_id"] == "default"
    assert minimal_snapshot["agent_id"] == MINIMAL_AGENT_ID
    assert default_snapshot["hash"] != minimal_snapshot["hash"]


def test_worker_claims_only_runs_of_its_own_agent_id(stub: RunningStub) -> None:
    _wait_container_ready("agent-minimal")
    stopped = False
    try:
        stop = _compose("stop", "agent-minimal", timeout=60)
        assert stop.returncode == 0, f"{stop.stdout}\n{stop.stderr}"
        stopped = True

        suffix = uuid4().hex[:8]
        with _client() as client:
            default_submitted = submit_run(
                client,
                task="Read the notes in /data and build the notes report.",
                idempotency_key=f"e2e-isolation-default-{suffix}",
                agent_id="default",
            )
            minimal_submitted = submit_run(
                client,
                task="MINIMAL_OUTPUT: must wait for the minimal container.",
                idempotency_key=f"e2e-isolation-minimal-{suffix}",
                agent_id=MINIMAL_AGENT_ID,
            )
            assert default_submitted.status_code == 202, default_submitted.text
            assert minimal_submitted.status_code == 202, minimal_submitted.text
            default_id = str(cast(dict[str, object], default_submitted.json())["run_id"])
            minimal_id = str(cast(dict[str, object], minimal_submitted.json())["run_id"])

            default_terminal = wait_terminal(client, default_id)
            assert default_terminal["status"] == "completed", default_terminal

            # Another Run on a running peer acts as a barrier: the remaining workers keep
            # polling, yet the minimal Run must stay queued until its own container starts.
            peer_submitted = submit_run(
                client,
                task="Read the notes in /data and build the notes report.",
                idempotency_key=f"e2e-isolation-peer-{suffix}",
                agent_id="default",
            )
            assert peer_submitted.status_code == 202, peer_submitted.text
            peer_id = str(cast(dict[str, object], peer_submitted.json())["run_id"])
            peer_terminal = wait_terminal(client, peer_id)
            assert peer_terminal["status"] == "completed", peer_terminal

            pending = client.get(f"/runs/{minimal_id}")
            assert pending.status_code == 200, pending.text
            pending_body = cast(dict[str, object], pending.json())
            assert pending_body["status"] == "queued", (
                "other agent containers must not claim a foreign agent's Run",
                pending_body,
            )

        started = _compose("start", "agent-minimal", timeout=60)
        assert started.returncode == 0, f"{started.stdout}\n{started.stderr}"
        stopped = False
        _wait_container_ready("agent-minimal")

        with _client() as client:
            minimal_terminal = wait_terminal(client, minimal_id)
            minimal_audit = _audit(client, minimal_id)
        assert minimal_terminal["status"] == "completed", minimal_terminal
        assert minimal_terminal["agent_id"] == MINIMAL_AGENT_ID
        assert minimal_terminal["output"] == MINIMAL_ARGS
        assert any(
            "MINIMAL_OUTPUT" in json.dumps(request, ensure_ascii=False)
            for request in stub.state.snapshot()
        )
        created = cast(dict[str, object], minimal_audit[0]["payload"])
        assert created["agent_id"] == MINIMAL_AGENT_ID
    finally:
        if stopped:
            _compose("start", "agent-minimal", timeout=60)


def test_new_agent_is_added_by_profile_and_same_image_container_without_code_changes(
    stub: RunningStub, nacos_api: NacosConsoleApi
) -> None:
    suffix = uuid4().hex[:8]
    agent_id = f"e2e-new-agent-{suffix}"
    container_name = f"e2e-new-agent-{suffix}"
    profile = build_profile_yaml(
        agent_id=agent_id,
        name="Dynamic new agent",
        prompt={"key": MINIMAL_PROMPT_KEY, "label": "latest"},
        skills=[{"name": MINIMAL_SKILL_NAME, "label": "latest"}],
        output_schema=MINIMAL_OUTPUT_SCHEMA,
        tools=["search_nodes"],
    )
    card = replace(
        DEMO_AGENT_CARDS[MINIMAL_AGENT_ID],
        display_name="Dynamic new agent",
        description="Dynamic new agent card published in the Nacos Agent Registry.",
        skills=(
            {
                "id": f"skill-{suffix}",
                "name": "Dynamic skill",
                "description": "Skill discovered from the Agent Registry card.",
                "tags": ["dynamic"],
                "examples": ["MINIMAL_OUTPUT: answer from a dynamically added agent."],
            },
        ),
    )
    container_started = False
    try:
        nacos_api.publish_config(f"agent.profile.{agent_id}", profile)
        nacos_api.create_and_publish_agent_card(
            agent_id,
            version=card.version,
            native_descriptor=card.native_descriptor(agent_id, version=card.version),
            display_name=card.display_name,
            description=card.description,
            icon_url=card.icon_url,
            provider=card.provider(),
            tags=card.tags,
            endpoint_url=f"http://agent-{agent_id}:8001/a2a",
        )
        started = _compose(
            "run",
            "--rm",
            "-d",
            "--no-deps",
            "--name",
            container_name,
            "-e",
            f"AGENT_ID={agent_id}",
            "-e",
            f"LLM_BASE_URL=http://host.docker.internal:{STUB_PORT}",
            "-e",
            "LLM_API_KEY=stub-key",
            "agent-minimal",
            timeout=60,
        )
        assert started.returncode == 0, f"{started.stdout}\n{started.stderr}"
        container_started = True

        deadline = time.monotonic() + 60.0
        ready_body: dict[str, object] | None = None
        while time.monotonic() < deadline:
            exec_ready = subprocess.run(
                [
                    "docker",
                    "exec",
                    container_name,
                    "python",
                    "-c",
                    (
                        "import urllib.request; "
                        "print(urllib.request.urlopen('http://127.0.0.1:8000/ready', "
                        "timeout=5).read().decode())"
                    ),
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if exec_ready.returncode == 0 and exec_ready.stdout.strip():
                lines = exec_ready.stdout.strip().splitlines()
                parsed: object = json.loads(lines[-1])
                assert isinstance(parsed, dict), parsed
                ready_body = cast(dict[str, object], parsed)
                break
            time.sleep(0.5)
        assert ready_body is not None, f"{container_name} did not become ready"
        assert ready_body["status"] == "ready", ready_body
        assert ready_body["checks"] == {"database": "ok", "mcp_memory": "ok", "nacos": "ok"}

        card_script = (
            "import json, urllib.request; "
            "print(urllib.request.urlopen("
            "'http://127.0.0.1:8001/.well-known/agent-card.json', timeout=10"
            ").read().decode())"
        )
        card_exec = subprocess.run(
            ["docker", "exec", container_name, "python", "-c", card_script],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert card_exec.returncode == 0, card_exec.stderr
        card_body = cast(dict[str, object], json.loads(card_exec.stdout.strip()))
        assert card_body["name"] == card.display_name
        assert card_body["description"] == card.description
        card_skills = cast(list[object], card_body["skills"])
        assert cast(dict[str, object], card_skills[0])["id"] == f"skill-{suffix}"

        with _client() as client:
            submitted = submit_run(
                client,
                task="MINIMAL_OUTPUT: answer from a dynamically added agent.",
                agent_id=agent_id,
                key_prefix="e2e-new-agent",
            )
            assert submitted.status_code == 202, submitted.text
            run_id = str(cast(dict[str, object], submitted.json())["run_id"])
            terminal = wait_terminal(client, run_id)
            audit = _audit(client, run_id)

        assert terminal["status"] == "completed", terminal
        assert terminal["agent_id"] == agent_id
        assert_valid_output(MINIMAL_OUTPUT_SCHEMA, terminal["output"])
        created = cast(dict[str, object], audit[0]["payload"])
        assert created["agent_id"] == agent_id
        assert any(
            MINIMAL_PROMPT_MARKER in json.dumps(request, ensure_ascii=False)
            for request in stub.state.snapshot()
        )
    finally:
        if container_started:
            subprocess.run(
                ["docker", "rm", "-f", container_name],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        with contextlib.suppress(Exception):
            nacos_api.delete_config(f"agent.profile.{agent_id}")
        with contextlib.suppress(Exception):
            nacos_api.delete_agent(agent_id)


def test_operator_api_rejects_unknown_agent_profile_without_creating_run() -> None:
    missing_agent = f"e2e-missing-route-{uuid4().hex[:8]}"
    with _client() as client:
        response = submit_run(
            client,
            task="Task for a missing profile.",
            agent_id=missing_agent,
            key_prefix="e2e-missing-route",
        )
    assert response.status_code == 503, response.text
    error = cast(dict[str, object], cast(dict[str, object], response.json())["error"])
    assert error["code"] == "agent_profile_not_found"
