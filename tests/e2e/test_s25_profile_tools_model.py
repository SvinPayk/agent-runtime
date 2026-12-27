"""S2.5a-4 e2e: profile-selected Tools, model settings, snapshot and audit via Nacos/stub."""

import contextlib
import json
import os
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import pytest
from tests.support.e2e import api_client as _client
from tests.support.e2e import run_audit as _audit
from tests.support.e2e import snapshot_from_db as _snapshot_from_db
from tests.support.e2e import submit_run
from tests.support.fixtures import (
    DEMO_PROMPT_KEY,
    DEMO_PROMPT_MARKER,
    NOTES_OUTPUT_SCHEMA,
    assert_valid_output,
    build_profile_yaml,
)
from tests.support.llm_stub import RunningStub, start_stub
from tests.support.nacos_api import NacosConsoleApi

pytestmark = pytest.mark.e2e

STUB_PORT = int(os.environ.get("LLM_STUB_PORT", "18089"))
REPO_ROOT = Path(__file__).resolve().parents[2]

FILESYSTEM_TOOLS = {
    "list_directory",
    "directory_tree",
    "search_files",
    "read_text_file",
    "read_multiple_files",
    "get_file_info",
}
MEMORY_TOOLS = {
    "search_nodes",
    "open_nodes",
    "read_graph",
    "create_entities",
    "add_observations",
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


def _submit(
    client: httpx.Client,
    *,
    task: str,
    agent_id: str | None = None,
) -> httpx.Response:
    return submit_run(client, task=task, agent_id=agent_id, key_prefix="e2e-tools-model")


def _wait_status(
    client: httpx.Client,
    run_id: str,
    expected: set[str],
    timeout_s: float = 60.0,
) -> dict[str, object]:
    deadline = time.monotonic() + timeout_s
    last: dict[str, object] = {}
    while time.monotonic() < deadline:
        response = client.get(f"/runs/{run_id}")
        assert response.status_code == 200, response.text
        body = cast(dict[str, object], response.json())
        last = body
        if str(body["status"]) in expected:
            return body
        time.sleep(0.2)
    raise AssertionError(f"Run {run_id} did not reach {expected} in {timeout_s}s; last: {last}")


def _tool_names(request_body: dict[str, object]) -> set[str]:
    tools = request_body.get("tools")
    names: set[str] = set()
    if not isinstance(tools, list):
        return names
    for tool in cast(list[object], tools):
        if not isinstance(tool, dict):
            continue
        function = cast(dict[str, object], tool).get("function")
        if isinstance(function, dict):
            name = cast(dict[str, object], function).get("name")
            if isinstance(name, str):
                names.add(name)
    return names


def _self_contained_profile(
    *,
    agent_id: str,
    name: str,
    mcp_servers: list[str] | None = None,
    tools: list[str] | None = None,
    model: dict[str, object] | None = None,
) -> str:
    return build_profile_yaml(
        agent_id=agent_id,
        name=name,
        prompt={"key": DEMO_PROMPT_KEY, "label": "latest"},
        skills=[],
        output_schema=NOTES_OUTPUT_SCHEMA,
        mcp_servers=mcp_servers,
        tools=tools,
        model=model,
    )


def _memory_empty() -> None:
    result = subprocess.run(
        [
            "docker",
            "compose",
            "--profile",
            "s2.5",
            "exec",
            "-T",
            "mcp-memory",
            "sh",
            "-c",
            "if [ -f /data/memory.jsonl ]; then wc -c < /data/memory.jsonl; else echo MISSING; fi",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    state = result.stdout.strip()
    assert state in ("MISSING", "0"), f"memory.jsonl must stay empty, got {state!r}"


def test_restricted_tool_selection_and_alternate_model_work_with_snapshot_and_audit(
    stub: RunningStub, nacos_api: NacosConsoleApi
) -> None:
    suffix = uuid4().hex[:8]
    agent_id = f"e2e-tools-model-{suffix}"
    profile = _self_contained_profile(
        agent_id=agent_id,
        name="Restricted tools model agent",
        tools=["read_text_file"],
        model={"name": "deepseek-alt-model", "thinking": True, "temperature": 0.25},
    )
    try:
        nacos_api.publish_config(f"agent.profile.{agent_id}", profile)
        with _client() as client:
            submitted = _submit(
                client,
                task="Read the notes in /data and build a report using only read_text_file.",
                agent_id=agent_id,
            )
            assert submitted.status_code == 202, submitted.text
            run_id = str(cast(dict[str, object], submitted.json())["run_id"])
            terminal = _wait_status(client, run_id, {"completed", "failed"})
            audit = _audit(client, run_id)

        assert terminal["status"] == "completed", terminal
        assert terminal["agent_id"] == agent_id
        assert_valid_output(NOTES_OUTPUT_SCHEMA, terminal["output"])

        requests = stub.state.snapshot()
        assert len(requests) == 3, (
            "hidden calls are refused, then read_text_file, then final_result"
        )
        for request in requests:
            assert request["model"] == "deepseek-alt-model"
            visible = _tool_names(request)
            assert visible == {"read_text_file", "final_result"}
            assert visible & (FILESYSTEM_TOOLS | MEMORY_TOOLS) == {"read_text_file"}
        assert requests[0]["temperature"] == 0.25

        created = audit[0]
        assert created["event_type"] == "run.created"
        payload = cast(dict[str, object], created["payload"])
        assert payload["agent_id"] == agent_id
        assert payload["model"] == {
            "name": "deepseek-alt-model",
            "thinking": True,
            "temperature": 0.25,
        }
        summary = cast(dict[str, object], payload["profile_snapshot"])
        assert isinstance(summary["hash"], str)
        assert len(str(summary["hash"])) == 64
        assert isinstance(summary["output_schema_sha256"], str)
        assert summary["model"] == payload["model"]
        assert summary["mcp_servers"] == []
        assert summary["tools"] == ["read_text_file"]
        assert summary["required_servers"] == ["filesystem"]
        decisions = {
            str(cast(dict[str, object], item)["name"]): cast(dict[str, object], item)
            for item in cast(list[object], summary["tool_decisions"])
        }
        assert decisions["read_text_file"]["selected"] is True
        assert decisions["read_text_file"]["decision"] == "allow"
        assert decisions["list_directory"]["selected"] is False
        assert decisions["list_directory"]["decision"] == "deny"
        assert decisions["list_directory"]["reason"] == "not_selected_by_profile"
        assert decisions["create_entities"]["decision"] == "deny"
        assert decisions["create_entities"]["reason"] == "not_selected_by_profile"

        audit_text = json.dumps(audit, ensure_ascii=False)
        assert DEMO_PROMPT_MARKER not in audit_text
        assert "properties" not in audit_text
        assert "api_key" not in audit_text.lower()
        denied = [event for event in audit if event["event_type"] == "policy.denied"]
        assert {event["tool_name"] for event in denied} == {"list_directory", "search_files"}
        for event in denied:
            denied_payload = cast(dict[str, object], event["payload"])
            assert denied_payload["reason"] == "not_selected_by_profile"
            assert denied_payload["decision"] == "deny"
        called = [event for event in audit if event["event_type"] == "tool.called"]
        assert [event["tool_name"] for event in called] == ["read_text_file"]

        snapshot = _snapshot_from_db(run_id)
        assert snapshot["agent_id"] == agent_id
        assert snapshot["model"] == payload["model"]
        assert snapshot["mcp_servers"] == []
        assert snapshot["tools"] == ["read_text_file"]
        assert snapshot["required_servers"] == ["filesystem"]
        assert snapshot["hash"] == summary["hash"]
        assert snapshot["output_schema"] == NOTES_OUTPUT_SCHEMA
        assert DEMO_PROMPT_MARKER in str(snapshot["instructions"])
        snapshot_decisions = {
            str(cast(dict[str, object], item)["name"]): cast(dict[str, object], item)
            for item in cast(list[object], snapshot["tool_decisions"])
        }
        assert snapshot_decisions["read_text_file"]["decision"] == "allow"
        assert snapshot_decisions["list_directory"]["reason"] == "not_selected_by_profile"
    finally:
        with contextlib.suppress(Exception):
            nacos_api.delete_config(f"agent.profile.{agent_id}")


def test_invalid_profile_tool_server_and_secret_references_are_structured_503(
    nacos_api: NacosConsoleApi,
) -> None:
    suffix = uuid4().hex[:8]
    bad_tool_agent = f"e2e-bad-tool-{suffix}"
    bad_server_agent = f"e2e-bad-server-{suffix}"
    secret_agent = f"e2e-secret-{suffix}"
    profiles = {
        bad_tool_agent: _self_contained_profile(
            agent_id=bad_tool_agent,
            name="Unknown tool agent",
            mcp_servers=["filesystem"],
            tools=["write_file"],
        ),
        bad_server_agent: _self_contained_profile(
            agent_id=bad_server_agent,
            name="Unknown server agent",
            mcp_servers=["ghost"],
        ),
        secret_agent: _self_contained_profile(
            agent_id=secret_agent,
            name="Secret field agent",
            mcp_servers=["filesystem"],
            model={"name": "deepseek-alt-model", "api_key": "sk-must-not-leak"},
        ),
    }
    try:
        for agent_id, content in profiles.items():
            nacos_api.publish_config(f"agent.profile.{agent_id}", content)
        with _client() as client:
            tool_response = _submit(client, task="Task", agent_id=bad_tool_agent)
            server_response = _submit(client, task="Task", agent_id=bad_server_agent)
            secret_response = _submit(client, task="Task", agent_id=secret_agent)

        assert tool_response.status_code == 503, tool_response.text
        tool_error = cast(dict[str, object], tool_response.json()["error"])
        assert tool_error["code"] == "agent_profile_invalid"
        assert "write_file" in str(tool_error["message"])

        assert server_response.status_code == 503, server_response.text
        server_error = cast(dict[str, object], server_response.json()["error"])
        assert server_error["code"] == "agent_profile_invalid"
        assert "ghost" in str(server_error["message"])

        assert secret_response.status_code == 503, secret_response.text
        secret_error = cast(dict[str, object], secret_response.json()["error"])
        assert secret_error["code"] == "agent_profile_invalid"
        assert "api_key" in str(secret_error["message"])
        assert "sk-must-not-leak" not in secret_response.text
    finally:
        with contextlib.suppress(Exception):
            for agent_id in profiles:
                nacos_api.delete_config(f"agent.profile.{agent_id}")


def test_profile_limited_to_filesystem_hides_memory_tools_and_write_never_pauses(
    stub: RunningStub, nacos_api: NacosConsoleApi
) -> None:
    suffix = uuid4().hex[:8]
    agent_id = f"e2e-fs-only-{suffix}"
    profile = _self_contained_profile(
        agent_id=agent_id,
        name="Filesystem only agent",
        mcp_servers=["filesystem"],
    )
    try:
        nacos_api.publish_config(f"agent.profile.{agent_id}", profile)
        with _client() as client:
            submitted = _submit(
                client,
                task="S2_WRITE_APPROVAL: save Dune to memory, but memory is not selected.",
                agent_id=agent_id,
            )
            assert submitted.status_code == 202, submitted.text
            run_id = str(cast(dict[str, object], submitted.json())["run_id"])
            terminal = _wait_status(client, run_id, {"completed", "failed", "waiting_hitl"})
            audit = _audit(client, run_id)
            pending_response = client.get("/hitl", params={"status": "pending"})
            pending = [
                item
                for item in cast(list[dict[str, object]], pending_response.json())
                if item["run_id"] == run_id
            ]

        assert terminal["status"] == "completed", terminal
        assert pending == []
        requests = stub.state.snapshot()
        assert len(requests) == 2
        for request in requests:
            visible = _tool_names(request)
            assert visible <= FILESYSTEM_TOOLS | {"final_result"}
            assert visible >= {"final_result"}
            assert visible & MEMORY_TOOLS == set()

        event_types = [str(event["event_type"]) for event in audit]
        assert "policy.approval_required" not in event_types
        assert "hitl.requested" not in event_types
        denied = [event for event in audit if event["event_type"] == "policy.denied"]
        assert {event["tool_name"] for event in denied} == {"search_nodes", "create_entities"}
        for event in denied:
            denied_payload = cast(dict[str, object], event["payload"])
            assert denied_payload["reason"] == "not_selected_by_profile"
        assert not any(event["event_type"] == "tool.called" for event in audit)
        _memory_empty()
    finally:
        with contextlib.suppress(Exception):
            nacos_api.delete_config(f"agent.profile.{agent_id}")


def test_profile_selecting_require_approval_memory_tool_cannot_weaken_policy(
    stub: RunningStub, nacos_api: NacosConsoleApi
) -> None:
    suffix = uuid4().hex[:8]
    agent_id = f"e2e-memory-approval-{suffix}"
    profile = _self_contained_profile(
        agent_id=agent_id,
        name="Memory approval agent",
        tools=["search_nodes", "create_entities"],
    )
    try:
        nacos_api.publish_config(f"agent.profile.{agent_id}", profile)
        with _client() as client:
            submitted = _submit(
                client,
                task="S2_WRITE_APPROVAL: save Dune to the knowledge graph.",
                agent_id=agent_id,
            )
            assert submitted.status_code == 202, submitted.text
            run_id = str(cast(dict[str, object], submitted.json())["run_id"])
            terminal = _wait_status(client, run_id, {"waiting_hitl", "completed", "failed"})
            audit = _audit(client, run_id)
            pending_response = client.get("/hitl", params={"status": "pending"})
            pending = [
                item
                for item in cast(list[dict[str, object]], pending_response.json())
                if item["run_id"] == run_id
            ]

        assert terminal["status"] == "waiting_hitl", terminal
        assert len(pending) == 1
        assert pending[0]["tool_name"] == "create_entities"
        requests = stub.state.snapshot()
        assert len(requests) == 1
        visible = _tool_names(requests[0])
        assert visible == {"search_nodes", "create_entities", "final_result"}

        created_payload = cast(dict[str, object], audit[0]["payload"])
        summary = cast(dict[str, object], created_payload["profile_snapshot"])
        assert summary["required_servers"] == ["memory"]
        decisions = {
            str(cast(dict[str, object], item)["name"]): cast(dict[str, object], item)
            for item in cast(list[object], summary["tool_decisions"])
        }
        assert decisions["search_nodes"]["selected"] is True
        assert decisions["search_nodes"]["decision"] == "allow"
        assert decisions["create_entities"]["selected"] is True
        assert decisions["create_entities"]["decision"] == "require_approval"
        assert decisions["read_text_file"]["selected"] is False
        assert decisions["read_text_file"]["decision"] == "deny"
        assert any(event["event_type"] == "policy.approval_required" for event in audit)
        _memory_empty()
    finally:
        with contextlib.suppress(Exception):
            nacos_api.delete_config(f"agent.profile.{agent_id}")
