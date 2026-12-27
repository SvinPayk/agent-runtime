"""Live DeepSeek acceptance test (uv run pytest -m llm); requires LLM_API_KEY and s1 stack.

The stack must be running with the real DeepSeek endpoint configured in .env:
  LLM_BASE_URL=https://api.deepseek.com
  LLM_API_KEY=<your key>
  LLM_MODEL=deepseek-flash
Then: docker compose --profile s1 up -d --build --wait && uv run pytest -m llm
"""

import os
import time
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


def test_live_deepseek_produces_valid_notes_report_from_filesystem_notes() -> None:
    key = f"llm-{uuid4().hex}"
    task = (
        "Прочитай заметки в /data и собери сущности и наблюдения "
        "про книги, путешествия и рецепты. Верни NotesReport с цитатами из файлов."
    )
    with httpx.Client(base_url=BASE_URL, timeout=30.0) as client:
        response = client.post(
            "/runs", json={"task": task, "idempotency_key": key, "agent_id": "default"}
        )
        assert response.status_code == 202, response.text
        run_id = str(cast(dict[str, object], response.json())["run_id"])

        deadline = time.monotonic() + 180.0
        final: dict[str, object] = {}
        while time.monotonic() < deadline:
            status_response = client.get(f"/runs/{run_id}")
            assert status_response.status_code == 200, status_response.text
            final = cast(dict[str, object], status_response.json())
            if final["status"] in ("completed", "failed", "cancelled", "budget_exceeded"):
                break
            time.sleep(1.0)

    assert final.get("status") == "completed", final
    assert final["error"] is None
    output = cast(dict[str, object], final["output"])
    assert_valid_output(NOTES_OUTPUT_SCHEMA, output)
    sources = cast(list[dict[str, object]], output["sources"])
    assert sources
    for source in sources:
        file_name = str(source["file"])
        quote = str(source["quote"])
        assert file_name.startswith("/data/")
        note_path = REPO_ROOT / "notes" / file_name.removeprefix("/data/")
        assert note_path.is_file(), f"source file {file_name!r} is not a demo note"
        assert quote in note_path.read_text(encoding="utf-8")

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
