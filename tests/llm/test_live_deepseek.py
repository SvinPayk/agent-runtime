"""Live DeepSeek mini-eval (`uv run pytest -m llm`); requires LLM_API_KEY and an s5/s1 stack.

The stack must be running with the real DeepSeek endpoint configured in .env and the demo
notes Agent Profile seeded in Nacos (GUIDE.md, section 3.2):
  LLM_BASE_URL=https://api.deepseek.com
  LLM_API_KEY=<your key>
  LLM_MODEL=deepseek-flash
Then: docker compose --profile s5 up -d --build --wait && uv run pytest -m llm

The mini-eval contains four fixed tasks over the demo notes; each task asserts that the
expected read tool ran, the Run completed with a schema-valid NotesReport, quotes are exact
substrings of the cited demo note, and usage was recorded.
"""

import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import pytest
from tests.support.fixtures import NOTES_OUTPUT_SCHEMA, assert_valid_output

pytestmark = pytest.mark.llm

BASE_URL = os.environ.get("AGENT_RUNTIME_URL", "http://127.0.0.1:8000").rstrip("/")
REPO_ROOT = Path(__file__).resolve().parents[2]
LOCAL_LLM_HOSTS = {"localhost", "127.0.0.1", "host.docker.internal", "::1"}
ALLOWED_LIVE_TOOLS = frozenset(
    {
        "list_directory",
        "directory_tree",
        "search_files",
        "read_text_file",
        "read_multiple_files",
        "get_file_info",
        "search_nodes",
        "open_nodes",
        "read_graph",
    }
)


@dataclass(frozen=True, slots=True)
class MiniEvalTask:
    """One fixed live DeepSeek task and its expected read-tool/file outcome."""

    name: str
    task: str
    expected_files: tuple[str, ...]
    allowed_source_files: tuple[str, ...]
    expected_read_tools: tuple[str, ...] = ("read_text_file",)


MINI_EVAL_TASKS: tuple[MiniEvalTask, ...] = (
    MiniEvalTask(
        name="books",
        task=(
            "Прочитай файл /data/books.md инструментом read_text_file и верни NotesReport "
            "про книги из этих заметок: summary, entities, observations и sources с точными "
            "цитатами из /data/books.md."
        ),
        expected_files=("/data/books.md",),
        allowed_source_files=("/data/books.md",),
    ),
    MiniEvalTask(
        name="travel",
        task=(
            "Прочитай файл /data/travel.md инструментом read_text_file и верни NotesReport "
            "про путешествия из этих заметок: summary, entities, observations и sources с "
            "точными цитатами из /data/travel.md."
        ),
        expected_files=("/data/travel.md",),
        allowed_source_files=("/data/travel.md",),
    ),
    MiniEvalTask(
        name="recipes",
        task=(
            "Прочитай файл /data/recipes.md инструментом read_text_file и верни NotesReport "
            "про рецепты из этих заметок: summary, entities, observations и sources с точными "
            "цитатами из /data/recipes.md."
        ),
        expected_files=("/data/recipes.md",),
        allowed_source_files=("/data/recipes.md",),
    ),
    MiniEvalTask(
        name="all-notes",
        task=(
            "Прочитай заметки в /data инструментом read_text_file и собери NotesReport про "
            "книги, путешествия и рецепты: summary, entities, observations и sources с точными "
            "цитатами из файлов заметок."
        ),
        expected_files=("/data/books.md", "/data/travel.md", "/data/recipes.md"),
        allowed_source_files=(
            "/data/books.md",
            "/data/travel.md",
            "/data/recipes.md",
            "/data/films.md",
            "/data/hiking.md",
            "/data/coffee.md",
        ),
        expected_read_tools=("read_text_file", "read_multiple_files"),
    ),
)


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
    if not _configured("LLM_API_KEY"):
        return "LLM_API_KEY is not configured; live DeepSeek verification is pending a key"
    base_url = _configured("LLM_BASE_URL", "https://api.deepseek.com")
    host = urlparse(base_url).hostname or ""
    if host in LOCAL_LLM_HOSTS:
        return f"LLM_BASE_URL points to local stub {base_url!r}; live DeepSeek is not configured"
    return None


@pytest.fixture(scope="module", autouse=True)
def _require_live_deepseek() -> None:
    reason = _skip_reason()
    if reason is not None:
        pytest.skip(reason)


def _wait_terminal(
    client: httpx.Client, run_id: str, timeout_s: float = 180.0
) -> dict[str, object]:
    deadline = time.monotonic() + timeout_s
    final: dict[str, object] = {}
    while time.monotonic() < deadline:
        status_response = client.get(f"/runs/{run_id}")
        assert status_response.status_code == 200, status_response.text
        final = cast(dict[str, object], status_response.json())
        if final["status"] in ("completed", "failed", "cancelled", "budget_exceeded"):
            return final
        time.sleep(1.0)
    raise AssertionError(f"Run {run_id} did not finish in {timeout_s}s; last: {final}")


def _called_tools(client: httpx.Client, run_id: str) -> list[str]:
    audit_response = client.get(f"/runs/{run_id}/audit")
    assert audit_response.status_code == 200, audit_response.text
    events = cast(list[dict[str, object]], audit_response.json())
    return [
        str(event["tool_name"])
        for event in events
        if event["event_type"] == "tool.called" and event["tool_name"] is not None
    ]


@pytest.mark.parametrize("case", MINI_EVAL_TASKS, ids=[case.name for case in MINI_EVAL_TASKS])
def test_live_deepseek_mini_eval_task(case: MiniEvalTask) -> None:
    key = f"llm-{case.name}-{uuid4().hex}"
    with httpx.Client(base_url=BASE_URL, timeout=30.0) as client:
        response = client.post(
            "/runs", json={"task": case.task, "idempotency_key": key, "agent_id": "default"}
        )
        assert response.status_code == 202, response.text
        run_id = str(cast(dict[str, object], response.json())["run_id"])
        final = _wait_terminal(client, run_id)
        called_tools = _called_tools(client, run_id)

    assert final.get("status") == "completed", final
    assert final["error"] is None
    assert any(tool in called_tools for tool in case.expected_read_tools)
    assert set(called_tools) <= ALLOWED_LIVE_TOOLS

    output = cast(dict[str, object], final["output"])
    assert_valid_output(NOTES_OUTPUT_SCHEMA, output)
    sources = cast(list[dict[str, object]], output["sources"])
    assert sources
    cited_files: set[str] = set()
    for source in sources:
        file_name = str(source["file"])
        quote = str(source["quote"])
        assert file_name in case.allowed_source_files, f"unexpected source file {file_name!r}"
        cited_files.add(file_name)
        note_path = REPO_ROOT / "notes" / file_name.removeprefix("/data/")
        assert note_path.is_file(), f"source file {file_name!r} is not a demo note"
        assert quote in note_path.read_text(encoding="utf-8")
    assert any(file_name in cited_files for file_name in case.expected_files)

    usage = cast(dict[str, object], final["usage"])
    steps = usage["steps"]
    input_tokens = usage["input_tokens"]
    output_tokens = usage["output_tokens"]
    assert isinstance(steps, int)
    assert steps >= 2
    assert isinstance(input_tokens, int)
    assert input_tokens > 0
    assert isinstance(output_tokens, int)
    assert output_tokens > 0
