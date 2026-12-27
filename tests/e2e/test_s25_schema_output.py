"""S2.5a-3 e2e: schema-driven JSON output from Agent Profile via Nacos and scripted LLM."""

import contextlib
import json
import os
import shlex
import subprocess
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import pytest
from tests.support.fixtures import (
    DEMO_PROMPT_KEY,
    DEMO_PROMPT_MARKER,
    MINIMAL_OUTPUT_SCHEMA,
    MINIMAL_OUTPUT_SCHEMA_V2,
    NOTES_OUTPUT_SCHEMA,
    assert_valid_output,
    build_profile_yaml,
    demo_skill_markdown,
)
from tests.support.llm_stub import MINIMAL_ARGS, RunningStub, start_stub
from tests.support.nacos_api import NacosConsoleApi

pytestmark = pytest.mark.e2e

BASE_URL = os.environ.get("AGENT_RUNTIME_URL", "http://127.0.0.1:8000").rstrip("/")
STUB_PORT = int(os.environ.get("LLM_STUB_PORT", "18089"))
REPO_ROOT = Path(__file__).resolve().parents[2]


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


def _client() -> httpx.Client:
    return httpx.Client(base_url=BASE_URL, timeout=20.0)


def _wait_terminal(client: httpx.Client, run_id: str, timeout_s: float = 60.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout_s
    last: dict[str, object] = {}
    while time.monotonic() < deadline:
        response = client.get(f"/runs/{run_id}")
        assert response.status_code == 200, response.text
        body = cast(dict[str, object], response.json())
        last = body
        if body["status"] in ("completed", "failed", "cancelled", "budget_exceeded"):
            return body
        assert body["status"] != "waiting_hitl", f"unexpected HITL pause: {body}"
        time.sleep(0.2)
    raise AssertionError(f"Run {run_id} did not finish in {timeout_s}s; last: {last}")


def _submit(
    client: httpx.Client,
    *,
    task: str,
    agent_id: str | None = None,
) -> httpx.Response:
    payload: dict[str, object] = {
        "task": task,
        "idempotency_key": f"e2e-schema-{uuid4().hex}",
    }
    if agent_id is not None:
        payload["agent_id"] = agent_id
    return client.post("/runs", json=payload)


def _audit(client: httpx.Client, run_id: str) -> list[dict[str, object]]:
    response = client.get(f"/runs/{run_id}/audit")
    assert response.status_code == 200, response.text
    return [cast(dict[str, object], item) for item in response.json()]


def _instruction_text(request_body: Mapping[str, object]) -> str:
    messages = request_body.get("messages")
    assert isinstance(messages, list), f"request has no messages: {request_body}"
    parts: list[str] = []
    for item in cast(list[object], messages):
        if not isinstance(item, Mapping):
            continue
        message = cast(Mapping[str, object], item)
        if message.get("role") != "system":
            continue
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for block in cast(list[object], content):
                if isinstance(block, Mapping):
                    text = cast(Mapping[str, object], block).get("text")
                    if isinstance(text, str):
                        parts.append(text)
    return "\n".join(parts)


def _psql_as_app(sql: str) -> subprocess.CompletedProcess[str]:
    script = (
        'PGPASSWORD="$POSTGRES_APP_PASSWORD" psql -v ON_ERROR_STOP=1 '
        '-U "$POSTGRES_APP_USER" -d "$POSTGRES_DB" -Atc ' + shlex.quote(sql)
    )
    return subprocess.run(
        [
            "docker",
            "compose",
            "--profile",
            "s2.5",
            "exec",
            "-T",
            "postgres",
            "sh",
            "-c",
            script,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _snapshot_from_db(run_id: str) -> dict[str, object]:
    result = _psql_as_app(f"SELECT profile_snapshot::text FROM runs WHERE id = '{run_id}'")
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    raw = result.stdout.strip()
    assert raw, f"runs.profile_snapshot is empty for {run_id}"
    parsed: object = json.loads(raw)
    assert isinstance(parsed, Mapping)
    return cast(dict[str, object], parsed)


def _history_and_usage_from_db(run_id: str) -> tuple[int, int, int]:
    result = _psql_as_app(
        "SELECT jsonb_array_length(message_history) || '|' || "
        "COALESCE(usage->>'steps', '0') || '|' || COALESCE(usage->>'input_tokens', '0') "
        f"FROM runs WHERE id = '{run_id}'"
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    parts = result.stdout.strip().split("|")
    assert len(parts) == 3, result.stdout
    return int(parts[0]), int(parts[1]), int(parts[2])


def test_two_profiles_with_different_schemas_and_instructions_run_without_code_changes(
    stub: RunningStub, nacos_api: NacosConsoleApi
) -> None:
    suffix = uuid4().hex[:8]
    prompt_key = f"minimal-prompt-{suffix}"
    skill_name = f"minimal-skill-{suffix}"
    agent_id = f"minimal-agent-{suffix}"
    prompt_marker = f"MINIMAL_PROMPT_MARKER_{suffix}"
    skill_marker = f"MINIMAL_SKILL_MARKER_{suffix}"
    prompt_template = prompt_marker + ": answer {{question}} through the final_result tool."
    skill_md = demo_skill_markdown(
        skill_name,
        "Minimal profile skill",
        f"{skill_marker}: use the minimal output schema.",
        version="1.0.0",
    )
    cleanup_prompt = False
    cleanup_skill = False
    try:
        nacos_api.create_and_publish_prompt(
            prompt_key,
            version="1.0.0",
            template=prompt_template,
            variables=[
                {"name": "question", "defaultValue": "task", "description": "question to answer"}
            ],
            description="Minimal profile prompt",
        )
        cleanup_prompt = True
        nacos_api.create_and_publish_skill(skill_name, skill_md, version="1.0.0")
        cleanup_skill = True
        nacos_api.publish_config(
            f"agent.profile.{agent_id}",
            build_profile_yaml(
                agent_id=agent_id,
                name="Minimal schema agent",
                prompt={"key": prompt_key, "label": "latest"},
                skills=[{"name": skill_name, "label": "latest"}],
                output_schema=MINIMAL_OUTPUT_SCHEMA,
            ),
        )

        with _client() as client:
            notes_submitted = _submit(
                client, task="Read the notes in /data and build the notes report."
            )
            assert notes_submitted.status_code == 202, notes_submitted.text
            notes_id = str(cast(dict[str, object], notes_submitted.json())["run_id"])
            notes_terminal = _wait_terminal(client, notes_id)
            notes_requests = stub.state.snapshot()

            stub.state.reset()
            minimal_submitted = _submit(
                client,
                task="MINIMAL_OUTPUT: answer with the minimal schema.",
                agent_id=agent_id,
            )
            assert minimal_submitted.status_code == 202, minimal_submitted.text
            minimal_id = str(cast(dict[str, object], minimal_submitted.json())["run_id"])
            minimal_terminal = _wait_terminal(client, minimal_id)
            minimal_requests = stub.state.snapshot()

        assert notes_terminal["status"] == "completed", notes_terminal
        assert_valid_output(NOTES_OUTPUT_SCHEMA, notes_terminal["output"])
        assert minimal_terminal["status"] == "completed", minimal_terminal
        assert_valid_output(MINIMAL_OUTPUT_SCHEMA, minimal_terminal["output"])
        minimal_output = cast(dict[str, object], minimal_terminal["output"])
        assert minimal_output["answer"] == MINIMAL_ARGS["answer"]
        assert "summary" not in minimal_output

        notes_instructions = _instruction_text(notes_requests[0])
        assert DEMO_PROMPT_MARKER in notes_instructions
        minimal_instructions = _instruction_text(minimal_requests[0])
        assert prompt_marker in minimal_instructions
        assert skill_marker in minimal_instructions
        assert DEMO_PROMPT_MARKER not in minimal_instructions

        minimal_request_text = json.dumps(minimal_requests[0], ensure_ascii=False)
        assert "MINIMAL_OUTPUT_SCHEMA_MARKER_V1" in minimal_request_text
        assert '"answer"' in minimal_request_text
        assert '"summary"' not in minimal_request_text
        notes_request_text = json.dumps(notes_requests[0], ensure_ascii=False)
        assert '"sources"' in notes_request_text
    finally:
        with contextlib.suppress(Exception):
            nacos_api.delete_config(f"agent.profile.{agent_id}")
        if cleanup_skill:
            with contextlib.suppress(Exception):
                nacos_api.delete_skill(skill_name)
        if cleanup_prompt:
            with contextlib.suppress(Exception):
                nacos_api.delete_prompt(prompt_key)


def test_schema_validation_retry_and_exhausted_invalid_output(stub: RunningStub) -> None:
    with _client() as client:
        retry_submitted = _submit(
            client, task="RETRY_OUTPUT: produce the notes result after a schema error."
        )
        assert retry_submitted.status_code == 202, retry_submitted.text
        retry_id = str(cast(dict[str, object], retry_submitted.json())["run_id"])
        retry_terminal = _wait_terminal(client, retry_id)
        retry_requests = stub.state.snapshot()

        stub.state.reset()
        invalid_submitted = _submit(
            client, task="INVALID_OUTPUT: always return a result invalid by the schema."
        )
        assert invalid_submitted.status_code == 202, invalid_submitted.text
        invalid_id = str(cast(dict[str, object], invalid_submitted.json())["run_id"])
        invalid_terminal = _wait_terminal(client, invalid_id)
        invalid_requests = stub.state.snapshot()

    assert retry_terminal["status"] == "completed", retry_terminal
    assert_valid_output(NOTES_OUTPUT_SCHEMA, retry_terminal["output"])
    assert len(retry_requests) == 2
    second_request_text = json.dumps(retry_requests[1], ensure_ascii=False)
    assert "json_schema_mismatch" in second_request_text
    assert '"summary"' in second_request_text

    assert invalid_terminal["status"] == "failed", invalid_terminal
    assert invalid_terminal["output"] is None
    error = cast(dict[str, object], invalid_terminal["error"])
    assert error["code"] == "invalid_output"
    assert "output_schema" in str(error["message"])
    assert "NotesReport" not in str(error["message"])
    assert len(invalid_requests) >= 2
    usage = cast(dict[str, object], invalid_terminal["usage"])
    assert int(str(usage["steps"])) >= 1
    assert int(str(usage["input_tokens"])) >= 100
    history_len, steps, input_tokens = _history_and_usage_from_db(invalid_id)
    assert history_len >= 2
    assert steps >= 1
    assert input_tokens >= 100


def test_editing_output_schema_changes_only_new_runs_and_snapshots_include_schema_hash(
    stub: RunningStub, nacos_api: NacosConsoleApi
) -> None:
    suffix = uuid4().hex[:8]
    agent_id = f"e2e-schema-edit-{suffix}"
    try:
        nacos_api.publish_config(
            f"agent.profile.{agent_id}",
            build_profile_yaml(
                agent_id=agent_id,
                name="Schema edit agent",
                prompt={"key": DEMO_PROMPT_KEY, "label": "latest"},
                skills=[],
                output_schema=MINIMAL_OUTPUT_SCHEMA,
            ),
        )
        with _client() as client:
            first_submitted = _submit(
                client, task="MINIMAL_OUTPUT: schema version one.", agent_id=agent_id
            )
            assert first_submitted.status_code == 202, first_submitted.text
            first_id = str(cast(dict[str, object], first_submitted.json())["run_id"])
            first_terminal = _wait_terminal(client, first_id)
            first_requests = stub.state.snapshot()
            first_audit_before = _audit(client, first_id)
            first_snapshot_before = _snapshot_from_db(first_id)

            stub.state.reset()
            nacos_api.publish_config(
                f"agent.profile.{agent_id}",
                build_profile_yaml(
                    agent_id=agent_id,
                    name="Schema edit agent",
                    prompt={"key": DEMO_PROMPT_KEY, "label": "latest"},
                    skills=[],
                    output_schema=MINIMAL_OUTPUT_SCHEMA_V2,
                ),
            )

            second_submitted = _submit(
                client, task="MINIMAL_OUTPUT: schema version two.", agent_id=agent_id
            )
            assert second_submitted.status_code == 202, second_submitted.text
            second_id = str(cast(dict[str, object], second_submitted.json())["run_id"])
            second_terminal = _wait_terminal(client, second_id)
            second_requests = stub.state.snapshot()
            second_audit = _audit(client, second_id)
            second_snapshot = _snapshot_from_db(second_id)

            first_terminal_after = cast(dict[str, object], client.get(f"/runs/{first_id}").json())
            first_audit_after = _audit(client, first_id)
            first_snapshot_after = _snapshot_from_db(first_id)

        assert first_terminal["status"] == "completed", first_terminal
        assert second_terminal["status"] == "completed", second_terminal
        assert_valid_output(MINIMAL_OUTPUT_SCHEMA, first_terminal["output"])
        assert_valid_output(MINIMAL_OUTPUT_SCHEMA_V2, second_terminal["output"])
        assert first_terminal_after == first_terminal
        assert first_audit_after == first_audit_before
        assert first_snapshot_after == first_snapshot_before

        assert first_snapshot_before["output_schema"] == MINIMAL_OUTPUT_SCHEMA
        assert second_snapshot["output_schema"] == MINIMAL_OUTPUT_SCHEMA_V2
        first_hash = str(first_snapshot_before["output_schema_sha256"])
        second_hash = str(second_snapshot["output_schema_sha256"])
        assert len(first_hash) == 64
        assert len(second_hash) == 64
        assert first_hash != second_hash
        assert first_snapshot_before["hash"] != second_snapshot["hash"]

        first_created = cast(dict[str, object], first_audit_before[0]["payload"])
        first_summary = cast(dict[str, object], first_created["profile_snapshot"])
        assert first_summary["output_schema_sha256"] == first_hash
        second_created = cast(dict[str, object], second_audit[0]["payload"])
        second_summary = cast(dict[str, object], second_created["profile_snapshot"])
        assert second_summary["output_schema_sha256"] == second_hash
        assert "properties" not in json.dumps(first_audit_before, ensure_ascii=False)

        first_request_text = json.dumps(first_requests[0], ensure_ascii=False)
        assert "MINIMAL_OUTPUT_SCHEMA_MARKER_V1" in first_request_text
        assert "MINIMAL_OUTPUT_SCHEMA_MARKER_V2" not in first_request_text
        second_request_text = json.dumps(second_requests[0], ensure_ascii=False)
        assert "MINIMAL_OUTPUT_SCHEMA_MARKER_V2" in second_request_text
        assert "MINIMAL_OUTPUT_SCHEMA_MARKER_V1" not in second_request_text
    finally:
        with contextlib.suppress(Exception):
            nacos_api.delete_config(f"agent.profile.{agent_id}")


@pytest.mark.parametrize(
    ("label", "output_schema", "expected_fragment"),
    [
        (
            "recursive",
            {
                "type": "object",
                "properties": {"child": {"$ref": "#/$defs/node"}},
                "$defs": {
                    "node": {
                        "type": "object",
                        "properties": {"child": {"$ref": "#/$defs/node"}},
                    }
                },
            },
            "recursive",
        ),
        (
            "oneof",
            {
                "type": "object",
                "properties": {"answer": {"oneOf": [{"type": "string"}, {"type": "number"}]}},
            },
            "oneOf",
        ),
        (
            "draft07",
            {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "type": "object",
                "properties": {"answer": {"type": "string"}},
            },
            "draft 2020-12",
        ),
    ],
)
def test_invalid_output_schema_profile_is_rejected_at_submit_with_503(
    nacos_api: NacosConsoleApi,
    label: str,
    output_schema: dict[str, object],
    expected_fragment: str,
) -> None:
    suffix = uuid4().hex[:8]
    agent_id = f"e2e-bad-schema-{label}-{suffix}"
    try:
        nacos_api.publish_config(
            f"agent.profile.{agent_id}",
            build_profile_yaml(
                agent_id=agent_id,
                name="Invalid schema agent",
                prompt={"key": DEMO_PROMPT_KEY, "label": "latest"},
                skills=[],
                output_schema=output_schema,
            ),
        )
        with _client() as client:
            response = _submit(
                client, task="MINIMAL_OUTPUT: this must not start.", agent_id=agent_id
            )

        assert response.status_code == 503, response.text
        body = cast(dict[str, object], response.json())
        error = cast(dict[str, object], body["error"])
        assert error["code"] == "output_schema_invalid"
        assert f"agent.profile.{agent_id}" in str(error["message"])
        assert expected_fragment in str(error["message"])
    finally:
        with contextlib.suppress(Exception):
            nacos_api.delete_config(f"agent.profile.{agent_id}")
