"""S2.5a-3 e2e: schema-driven JSON output from Agent Profile via Nacos and scripted LLM."""

import contextlib
import json
import os
from collections.abc import Iterator
from typing import cast
from uuid import uuid4

import httpx
import pytest
from tests.support.e2e import api_client as _client
from tests.support.e2e import instruction_text as _instruction_text
from tests.support.e2e import psql_as_app as _psql_as_app
from tests.support.e2e import run_audit as _audit
from tests.support.e2e import snapshot_from_db as _snapshot_from_db
from tests.support.e2e import submit_run
from tests.support.e2e import wait_terminal as _wait_terminal
from tests.support.fixtures import (
    DEMO_PROMPT_KEY,
    DEMO_PROMPT_MARKER,
    MINIMAL_AGENT_ID,
    MINIMAL_OUTPUT_SCHEMA,
    MINIMAL_OUTPUT_SCHEMA_V2,
    MINIMAL_PROMPT_MARKER,
    MINIMAL_SKILL_MARKER,
    NOTES_OUTPUT_SCHEMA,
    assert_valid_output,
    build_profile_yaml,
)
from tests.support.llm_stub import MINIMAL_ARGS, RunningStub, start_stub
from tests.support.nacos_api import NacosConsoleApi

pytestmark = pytest.mark.e2e

STUB_PORT = int(os.environ.get("LLM_STUB_PORT", "18089"))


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
    return submit_run(
        client,
        task=task,
        agent_id=agent_id if agent_id is not None else "default",
        key_prefix="e2e-schema",
    )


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
    stub: RunningStub,
) -> None:
    with _client() as client:
        notes_submitted = _submit(
            client, task="Read the notes in /data and build the notes report."
        )
        assert notes_submitted.status_code == 202, notes_submitted.text
        notes_id = str(cast(dict[str, object], notes_submitted.json())["run_id"])
        minimal_submitted = _submit(
            client,
            task="MINIMAL_OUTPUT: answer with the minimal schema.",
            agent_id=MINIMAL_AGENT_ID,
        )
        assert minimal_submitted.status_code == 202, minimal_submitted.text
        minimal_id = str(cast(dict[str, object], minimal_submitted.json())["run_id"])

        notes_terminal = _wait_terminal(client, notes_id)
        minimal_terminal = _wait_terminal(client, minimal_id)
        notes_audit = _audit(client, notes_id)
        minimal_audit = _audit(client, minimal_id)

    requests = stub.state.snapshot()
    assert notes_terminal["status"] == "completed", notes_terminal
    assert notes_terminal["agent_id"] == "default"
    assert_valid_output(NOTES_OUTPUT_SCHEMA, notes_terminal["output"])
    assert minimal_terminal["status"] == "completed", minimal_terminal
    assert minimal_terminal["agent_id"] == MINIMAL_AGENT_ID
    assert_valid_output(MINIMAL_OUTPUT_SCHEMA, minimal_terminal["output"])
    minimal_output = cast(dict[str, object], minimal_terminal["output"])
    assert minimal_output["answer"] == MINIMAL_ARGS["answer"]
    assert "summary" not in minimal_output

    instructions = [_instruction_text(request) for request in requests]
    assert any(DEMO_PROMPT_MARKER in text for text in instructions)
    minimal_instructions = [text for text in instructions if MINIMAL_PROMPT_MARKER in text]
    assert minimal_instructions
    for text in minimal_instructions:
        assert MINIMAL_SKILL_MARKER in text
        assert DEMO_PROMPT_MARKER not in text

    request_texts = [json.dumps(request, ensure_ascii=False) for request in requests]
    assert any("MINIMAL_OUTPUT_SCHEMA_MARKER_V1" in text for text in request_texts)
    assert any('"sources"' in text for text in request_texts)
    minimal_request_texts = [
        text for text in request_texts if "MINIMAL_OUTPUT_SCHEMA_MARKER_V1" in text
    ]
    assert minimal_request_texts
    for text in minimal_request_texts:
        assert '"answer"' in text
        assert '"summary"' not in text

    notes_created = cast(dict[str, object], notes_audit[0]["payload"])
    minimal_created = cast(dict[str, object], minimal_audit[0]["payload"])
    assert notes_created["agent_id"] == "default"
    assert minimal_created["agent_id"] == MINIMAL_AGENT_ID
    assert notes_created["profile_snapshot"] != minimal_created["profile_snapshot"]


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
    agent_id = MINIMAL_AGENT_ID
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
            nacos_api.restore_demo_profile(agent_id)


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
