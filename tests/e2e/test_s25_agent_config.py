"""S2.5a-2 e2e: Nacos Prompt/Skill/Agent Profile, composition, snapshot and agent_id."""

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
    DEMO_PROMPT_TEMPLATE,
    DEMO_SKILLS,
    NOTES_OUTPUT_SCHEMA,
    assert_valid_output,
    build_profile_yaml,
    demo_skill_markdown,
)
from tests.support.llm_stub import RunningStub, start_stub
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
    key: str | None = None,
    agent_id: str | None = None,
) -> httpx.Response:
    payload: dict[str, object] = {
        "task": task,
        "idempotency_key": key or f"e2e-agent-{uuid4().hex}",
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


def _first_instructions(stub: RunningStub) -> str:
    requests = stub.state.snapshot()
    assert requests, "LLM stub received no requests"
    return _instruction_text(requests[0])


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


def test_default_agent_run_uses_composed_nacos_instructions_and_snapshot_audit(
    stub: RunningStub,
) -> None:
    with _client() as client:
        submitted = _submit(client, task="Read the notes in /data and build a NotesReport.")
        assert submitted.status_code == 202, submitted.text
        run_id = str(cast(dict[str, object], submitted.json())["run_id"])
        terminal = _wait_terminal(client, run_id)
        audit = _audit(client, run_id)

    assert terminal["status"] == "completed", terminal
    assert terminal["agent_id"] == "default"
    assert_valid_output(NOTES_OUTPUT_SCHEMA, terminal["output"])
    instructions = _first_instructions(stub)
    assert DEMO_PROMPT_MARKER in instructions
    assert "{{notes_dir}}" not in instructions
    positions = [instructions.index(DEMO_PROMPT_MARKER)]
    for _, _, body in DEMO_SKILLS:
        assert body in instructions
        positions.append(instructions.index(body))
    assert positions == sorted(positions), "prompt then skills must be composed in order"

    created = audit[0]
    assert created["event_type"] == "run.created"
    payload = cast(dict[str, object], created["payload"])
    assert payload["agent_id"] == "default"
    snapshot_summary = cast(dict[str, object], payload["profile_snapshot"])
    assert isinstance(snapshot_summary["hash"], str)
    assert len(str(snapshot_summary["hash"])) == 64
    assert isinstance(snapshot_summary["output_schema_sha256"], str)
    assert len(str(snapshot_summary["output_schema_sha256"])) == 64
    prompt_summary = cast(dict[str, object], snapshot_summary["prompt"])
    assert prompt_summary["key"] == DEMO_PROMPT_KEY
    assert isinstance(prompt_summary["version"], str)
    assert prompt_summary["version"]
    skills_summary = cast(list[object], snapshot_summary["skills"])
    assert [cast(dict[str, object], item)["name"] for item in skills_summary] == [
        "notes-reading",
        "knowledge-graph",
    ]

    audit_text = json.dumps(audit, ensure_ascii=False)
    assert DEMO_PROMPT_TEMPLATE.splitlines()[0] not in audit_text
    assert DEMO_PROMPT_MARKER not in audit_text
    for _, _, body in DEMO_SKILLS:
        assert body not in audit_text
    assert "api_key" not in audit_text.lower()
    assert "properties" not in audit_text

    snapshot = _snapshot_from_db(run_id)
    assert snapshot["agent_id"] == "default"
    assert cast(dict[str, object], snapshot["prompt"])["key"] == DEMO_PROMPT_KEY
    assert snapshot["instructions"]
    assert DEMO_PROMPT_MARKER in str(snapshot["instructions"])
    assert snapshot["hash"] == snapshot_summary["hash"]
    assert snapshot["output_schema"] == NOTES_OUTPUT_SCHEMA
    assert snapshot["output_schema_sha256"] == snapshot_summary["output_schema_sha256"]


def test_editing_prompt_in_nacos_changes_new_run_but_not_existing_run_snapshot(
    stub: RunningStub, nacos_api: NacosConsoleApi
) -> None:
    suffix = uuid4().hex[:8]
    prompt_key = f"e2e-prompt-{suffix}"
    agent_id = f"e2e-agent-{suffix}"
    pinned_agent_id = f"e2e-pinned-{suffix}"
    marker_v1 = f"E2E_PROMPT_V1_{suffix}"
    marker_v2 = f"E2E_PROMPT_V2_{suffix}"
    variables = [{"name": "notes_dir", "defaultValue": "/data", "description": "notes directory"}]
    profile_latest = build_profile_yaml(
        agent_id=agent_id,
        name="E2E latest agent",
        prompt={"key": prompt_key, "label": "latest"},
        skills=[{"name": "notes-reading", "label": "latest"}],
        output_schema=NOTES_OUTPUT_SCHEMA,
    )
    profile_pinned = build_profile_yaml(
        agent_id=pinned_agent_id,
        name="E2E pinned agent",
        prompt={"key": prompt_key, "version": "1.0.0"},
        skills=[],
        output_schema=NOTES_OUTPUT_SCHEMA,
    )
    try:
        nacos_api.create_and_publish_prompt(
            prompt_key,
            version="1.0.0",
            template=f"{marker_v1} uses {{{{notes_dir}}}}.",
            variables=variables,
            description="E2E prompt v1",
        )
        nacos_api.publish_config(f"agent.profile.{agent_id}", profile_latest)
        nacos_api.publish_config(f"agent.profile.{pinned_agent_id}", profile_pinned)

        with _client() as client:
            first = _submit(
                client,
                task="Read the notes in /data and build a NotesReport.",
                agent_id=agent_id,
            )
            assert first.status_code == 202, first.text
            first_id = str(cast(dict[str, object], first.json())["run_id"])
            first_terminal = _wait_terminal(client, first_id)
            assert first_terminal["status"] == "completed", first_terminal
            first_instructions = _first_instructions(stub)
            assert f"{marker_v1} uses /data." in first_instructions
            assert marker_v2 not in first_instructions
            first_audit_before = _audit(client, first_id)
            first_snapshot_before = _snapshot_from_db(first_id)

            nacos_api.create_and_publish_prompt(
                prompt_key,
                version="2.0.0",
                template=f"{marker_v2} uses {{{{notes_dir}}}}.",
                variables=variables,
                description="E2E prompt v2",
            )

            stub.state.reset()
            second = _submit(
                client,
                task="Read the notes in /data and build a NotesReport.",
                agent_id=agent_id,
            )
            assert second.status_code == 202, second.text
            second_id = str(cast(dict[str, object], second.json())["run_id"])
            second_terminal = _wait_terminal(client, second_id)
            assert second_terminal["status"] == "completed", second_terminal
            second_instructions = _first_instructions(stub)
            assert f"{marker_v2} uses /data." in second_instructions
            assert marker_v1 not in second_instructions

            stub.state.reset()
            pinned = _submit(
                client,
                task="Read the notes in /data and build a NotesReport.",
                agent_id=pinned_agent_id,
            )
            assert pinned.status_code == 202, pinned.text
            pinned_id = str(cast(dict[str, object], pinned.json())["run_id"])
            pinned_terminal = _wait_terminal(client, pinned_id)
            assert pinned_terminal["status"] == "completed", pinned_terminal
            pinned_instructions = _first_instructions(stub)
            assert f"{marker_v1} uses /data." in pinned_instructions
            assert marker_v2 not in pinned_instructions

            first_terminal_after = cast(dict[str, object], client.get(f"/runs/{first_id}").json())
            first_audit_after = _audit(client, first_id)
            second_audit = _audit(client, second_id)
            pinned_audit = _audit(client, pinned_id)

        assert first_terminal_after == first_terminal
        assert first_audit_after == first_audit_before
        assert _snapshot_from_db(first_id) == first_snapshot_before
        first_prompt = cast(dict[str, object], first_snapshot_before["prompt"])
        assert first_prompt["version"] == "1.0.0"
        assert marker_v1 in str(first_snapshot_before["instructions"])

        second_created = cast(dict[str, object], second_audit[0]["payload"])
        second_summary = cast(dict[str, object], second_created["profile_snapshot"])
        assert cast(dict[str, object], second_summary["prompt"])["version"] == "2.0.0"
        pinned_created = cast(dict[str, object], pinned_audit[0]["payload"])
        pinned_summary = cast(dict[str, object], pinned_created["profile_snapshot"])
        assert cast(dict[str, object], pinned_summary["prompt"])["version"] == "1.0.0"
        assert second_summary["hash"] != pinned_summary["hash"]
    finally:
        with contextlib.suppress(Exception):
            nacos_api.delete_config(f"agent.profile.{agent_id}")
            nacos_api.delete_config(f"agent.profile.{pinned_agent_id}")
            nacos_api.delete_prompt(prompt_key)


def test_skill_zip_lifecycle_draft_review_publish_with_optional_files(
    nacos_api: NacosConsoleApi,
) -> None:
    suffix = uuid4().hex[:8]
    skill_name = f"e2e-skill-{suffix}"
    marker = f"E2E_SKILL_BODY_{suffix}"
    skill_md = demo_skill_markdown(
        skill_name,
        "E2E skill with optional package files",
        f"{marker}: read the notes with filesystem tools.",
        version="1.0.0",
    )
    try:
        nacos_api.upload_skill_zip(
            skill_name,
            skill_md,
            extra_files={"references/checklist.md": "Checklist content.\n"},
            target_version="1.0.0",
        )
        draft_detail = nacos_api.get_skill_detail(skill_name)
        assert draft_detail is not None
        versions = cast(list[object], draft_detail["versions"])
        draft = cast(dict[str, object], versions[0])
        assert draft["status"] == "draft"
        assert draft["version"] == "1.0.0"

        nacos_api.submit_skill_version(skill_name, "1.0.0")
        published_detail = nacos_api.wait_skill_published(skill_name, "1.0.0")
        online = next(
            cast(dict[str, object], item)
            for item in cast(list[object], published_detail["versions"])
            if cast(dict[str, object], item)["version"] == "1.0.0"
        )
        assert online["status"] == "online"
        assert cast(dict[str, object], published_detail["labels"])["latest"] == "1.0.0"
        version_payload = nacos_api.get_skill_version(skill_name, "1.0.0")
        assert version_payload["skillMd"] == skill_md
        resources = cast(dict[str, object], version_payload["resource"])
        assert any("references" in key for key in resources)
    finally:
        with contextlib.suppress(Exception):
            nacos_api.delete_skill(skill_name)


def test_idempotency_key_is_scoped_by_agent_and_get_exposes_agent_id(
    stub: RunningStub, nacos_api: NacosConsoleApi
) -> None:
    suffix = uuid4().hex[:8]
    agent_id = f"e2e-scope-{suffix}"
    profile = build_profile_yaml(
        agent_id=agent_id,
        name="E2E scoped agent",
        prompt={"key": DEMO_PROMPT_KEY, "label": "latest"},
        skills=[],
        output_schema=NOTES_OUTPUT_SCHEMA,
    )
    key = f"e2e-shared-{suffix}"
    try:
        nacos_api.publish_config(f"agent.profile.{agent_id}", profile)
        payload = {"task": "Read notes and build a NotesReport.", "idempotency_key": key}
        with _client() as client:
            default_created = client.post("/runs", json=payload)
            scoped_created = client.post("/runs", json={**payload, "agent_id": agent_id})
            assert default_created.status_code == 202, default_created.text
            assert scoped_created.status_code == 202, scoped_created.text
            default_id = str(cast(dict[str, object], default_created.json())["run_id"])
            scoped_id = str(cast(dict[str, object], scoped_created.json())["run_id"])
            assert default_id != scoped_id

            default_replay = client.post("/runs", json=payload)
            scoped_replay = client.post("/runs", json={**payload, "agent_id": agent_id})
            assert default_replay.status_code == 200
            assert scoped_replay.status_code == 200
            assert default_replay.json()["run_id"] == default_id
            assert scoped_replay.json()["run_id"] == scoped_id

            assert _wait_terminal(client, default_id)["agent_id"] == "default"
            assert _wait_terminal(client, scoped_id)["agent_id"] == agent_id
    finally:
        with contextlib.suppress(Exception):
            nacos_api.delete_config(f"agent.profile.{agent_id}")


def test_missing_or_invalid_agent_configuration_gives_structured_error_without_fallback(
    nacos_api: NacosConsoleApi,
) -> None:
    suffix = uuid4().hex[:8]
    missing_agent = f"e2e-missing-{suffix}"
    invalid_agent = f"e2e-invalid-{suffix}"
    no_prompt_agent = f"e2e-noprompt-{suffix}"
    missing_prompt = f"e2e-missing-prompt-{suffix}"
    try:
        nacos_api.publish_config(f"agent.profile.{invalid_agent}", "id: invalid\nprompt: [\n")
        nacos_api.publish_config(
            f"agent.profile.{no_prompt_agent}",
            build_profile_yaml(
                agent_id=no_prompt_agent,
                name="Missing prompt agent",
                prompt={"key": missing_prompt, "label": "latest"},
                skills=[],
                output_schema=NOTES_OUTPUT_SCHEMA,
            ),
        )
        with _client() as client:
            missing_profile = _submit(client, task="Task", agent_id=missing_agent)
            invalid_profile = _submit(client, task="Task", agent_id=invalid_agent)
            missing_prompt_response = _submit(client, task="Task", agent_id=no_prompt_agent)
            invalid_agent_id = _submit(client, task="Task", agent_id="Bad/Id")

        assert missing_profile.status_code == 503
        missing_body = cast(dict[str, object], missing_profile.json())
        missing_error = cast(dict[str, object], missing_body["error"])
        assert missing_error["code"] == "agent_profile_not_found"
        assert f"agent.profile.{missing_agent}" in str(missing_error["message"])

        assert invalid_profile.status_code == 503
        invalid_body = cast(dict[str, object], invalid_profile.json())
        invalid_error = cast(dict[str, object], invalid_body["error"])
        assert invalid_error["code"] == "agent_profile_invalid"
        assert f"agent.profile.{invalid_agent}" in str(invalid_error["message"])

        assert missing_prompt_response.status_code == 503
        prompt_body = cast(dict[str, object], missing_prompt_response.json())
        prompt_error = cast(dict[str, object], prompt_body["error"])
        assert prompt_error["code"] == "prompt_not_found"
        assert missing_prompt in str(prompt_error["message"])

        assert invalid_agent_id.status_code == 422
    finally:
        with contextlib.suppress(Exception):
            nacos_api.delete_config(f"agent.profile.{invalid_agent}")
            nacos_api.delete_config(f"agent.profile.{no_prompt_agent}")
