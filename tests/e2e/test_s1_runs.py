"""S1 acceptance e2e against the running compose stack and a scripted LLM stub.

Prerequisites (see README):
  - the stub port (LLM_STUB_PORT, default 18089) is reachable from the runtime container
    via LLM_BASE_URL=http://host.docker.internal:18089 (Docker Desktop on Windows);
  - the s1 compose stack is up with a non-empty dummy LLM_API_KEY.
This test starts the stub in-process on 0.0.0.0 and talks only to the public HTTP API
and CLI; no external network, no DeepSeek.
"""

import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import pytest
from tests.support.fixtures import NOTES_OUTPUT_SCHEMA, assert_valid_output
from tests.support.llm_stub import RunningStub, start_stub

pytestmark = pytest.mark.e2e

BASE_URL = os.environ.get("AGENT_RUNTIME_URL", "http://127.0.0.1:8000").rstrip("/")
STUB_PORT = int(os.environ.get("LLM_STUB_PORT", "18089"))
REPO_ROOT = Path(__file__).resolve().parents[2]

ALLOWED_FILESYSTEM_TOOLS = {
    "list_directory",
    "directory_tree",
    "search_files",
    "read_text_file",
    "read_multiple_files",
    "get_file_info",
}
ALLOWED_MEMORY_TOOLS = {
    "search_nodes",
    "open_nodes",
    "read_graph",
    "create_entities",
    "add_observations",
}
MODEL_VISIBLE_TOOLS = ALLOWED_FILESYSTEM_TOOLS | ALLOWED_MEMORY_TOOLS | {"final_result"}
FORBIDDEN_TOOLS = {
    "write_file",
    "append_file",
    "edit_file",
    "delete_file",
    "move_file",
    "create_directory",
    "delete_directory",
    "copy_file",
    "read_file",
    "read_media_file",
    "list_directory_with_sizes",
    "list_allowed_directories",
    "create_relations",
    "delete_entities",
    "delete_observations",
    "delete_relations",
    "policy_refusal",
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


def _client() -> httpx.Client:
    return httpx.Client(base_url=BASE_URL, timeout=15.0)


def _wait_for_terminal(
    client: httpx.Client, run_id: str, timeout_s: float = 60.0
) -> dict[str, object]:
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
    raise AssertionError(f"Run {run_id} did not finish in {timeout_s}s; last state: {last}")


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


def test_completed_run_returns_typed_report_from_real_filesystem_tools(
    stub: RunningStub,
) -> None:
    key = f"e2e-{uuid4().hex}"
    task = (
        "Прочитай заметки в /data и собери сущности и наблюдения про книги, путешествия и рецепты."
    )
    with _client() as client:
        response = client.post(
            "/runs", json={"task": task, "idempotency_key": key, "agent_id": "default"}
        )
        assert response.status_code == 202, response.text
        created = cast(dict[str, object], response.json())
        assert set(created) == {"run_id", "status"}
        assert created["status"] == "queued"
        run_id = str(created["run_id"])

        final = _wait_for_terminal(client, run_id)

    assert final["status"] == "completed", final
    assert final["error"] is None

    output = cast(dict[str, object], final["output"])
    assert_valid_output(NOTES_OUTPUT_SCHEMA, output)
    assert output["summary"]
    assert output["entities"]
    assert output["observations"]
    sources = cast(list[dict[str, object]], output["sources"])
    assert any(source["file"] == "/data/books.md" for source in sources)
    books_text = (REPO_ROOT / "notes" / "books.md").read_text(encoding="utf-8")
    for source in sources:
        assert str(source["quote"]) in books_text

    usage = cast(dict[str, object], final["usage"])
    assert usage["steps"] == 3
    assert usage["input_tokens"] == 300
    assert usage["output_tokens"] == 60
    assert isinstance(usage["started_at"], str)
    assert isinstance(final["finished_at"], str)

    requests = stub.state.snapshot()
    assert len(requests) == 3, "one Run must produce exactly three LLM turns"
    for request in requests:
        visible = _tool_names(request)
        assert visible >= ALLOWED_FILESYSTEM_TOOLS
        assert visible <= MODEL_VISIBLE_TOOLS
        assert visible & FORBIDDEN_TOOLS == set()

    serialized_requests = [json.dumps(request, ensure_ascii=False) for request in requests]
    assert any("[FILE] books.md" in body for body in serialized_requests)
    assert any(
        "Dune by Frank Herbert is a landmark of science fiction." in body
        for body in serialized_requests[1:]
    )


def test_duplicate_idempotency_key_returns_same_run_without_second_execution(
    stub: RunningStub,
) -> None:
    key = f"e2e-dup-{uuid4().hex}"
    payload = {
        "task": "Read the notes in /data and build a NotesReport.",
        "idempotency_key": key,
        "agent_id": "default",
    }
    with _client() as client:
        first = client.post("/runs", json=payload)
        duplicate_while_pending = client.post("/runs", json=payload)
        assert first.status_code == 202, first.text
        assert duplicate_while_pending.status_code == 200, duplicate_while_pending.text
        run_id = str(cast(dict[str, object], first.json())["run_id"])
        assert cast(dict[str, object], duplicate_while_pending.json())["run_id"] == run_id

        terminal = _wait_for_terminal(client, run_id)
        duplicate_after_finish = client.post("/runs", json=payload)

    assert terminal["status"] == "completed", terminal
    assert duplicate_after_finish.status_code == 200
    assert duplicate_after_finish.json() == {"run_id": run_id, "status": "completed"}
    assert len(stub.state.snapshot()) == 3


def test_free_text_answer_is_rejected_as_final_result(stub: RunningStub) -> None:
    key = f"e2e-text-{uuid4().hex}"
    with _client() as client:
        response = client.post(
            "/runs",
            json={
                "task": "FORCE_TEXT summarize notes",
                "idempotency_key": key,
                "agent_id": "default",
            },
        )
        assert response.status_code == 202, response.text
        run_id = str(cast(dict[str, object], response.json())["run_id"])
        final = _wait_for_terminal(client, run_id)

    assert final["status"] == "failed", final
    assert final["output"] is None
    error = cast(dict[str, object], final["error"])
    assert error["code"] == "invalid_output"


def test_api_validates_requests_and_returns_404_for_unknown_run() -> None:
    with _client() as client:
        unknown = client.get("/runs/00000000-0000-4000-8000-999999999999")
        malformed = client.get("/runs/not-a-uuid")
        blank_task = client.post(
            "/runs", json={"task": "   ", "idempotency_key": f"e2e-bad-{uuid4().hex}"}
        )
        bad_key = client.post("/runs", json={"task": "Read notes", "idempotency_key": "has space"})
        missing_fields = client.post("/runs", json={"task": "Read notes"})

    assert unknown.status_code == 404
    assert malformed.status_code == 422
    assert blank_task.status_code == 422
    assert bad_key.status_code == 422
    assert missing_fields.status_code == 422


def test_cli_run_and_status_work_against_http_api(stub: RunningStub) -> None:
    env = {**os.environ, "AGENT_RUNTIME_URL": BASE_URL, "PYDANTIC_AI_NO_BANNER": "1"}
    key = f"e2e-cli-{uuid4().hex}"

    def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "agent_runtime.cli", *args],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    health = run_cli("health")
    assert health.returncode == 0, health.stderr
    assert "health: 200" in health.stdout
    assert "ready: 200" in health.stdout

    result = run_cli(
        "run",
        "Read the notes in /data and return a NotesReport.",
        "--key",
        key,
        "--agent",
        "default",
    )
    assert result.returncode == 0, result.stderr
    run_id = result.stdout.splitlines()[0].split(": ", 1)[1]

    with _client() as client:
        terminal = _wait_for_terminal(client, run_id)
    assert terminal["status"] == "completed", terminal
    output = cast(dict[str, object], terminal["output"])
    assert_valid_output(NOTES_OUTPUT_SCHEMA, output)
    assert output["sources"]

    status_result = run_cli("status", run_id)
    assert status_result.returncode == 0, status_result.stderr
    printed = cast(dict[str, object], json.loads(status_result.stdout))
    assert printed["run_id"] == run_id
    assert printed["status"] == "completed"
    assert printed["output"] == terminal["output"]
    assert printed["usage"] == terminal["usage"]
    assert printed["error"] is None

    assert run_cli("status", "00000000-0000-4000-8000-999999999999").returncode == 1
