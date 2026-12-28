"""S5 tracing-disabled e2e: the stand starts and a Run completes without Langfuse.

Prerequisites (see README):
  - the compose stack is up on profile `s5` (or `s2.5`) with the scripted LLM stub:
      LLM_BASE_URL=http://host.docker.internal:18089
      LLM_API_KEY=stub-key
      LANGFUSE_TRACING_ENABLED=false
    docker compose --profile s5 up -d --build --wait
  - the test starts the scripted LLM stub (18089) in-process and talks only to the public HTTP API.
The same test passes when LANGFUSE_TRACING_ENABLED=true but Langfuse keys are empty: the runtime
must degrade to disabled tracing instead of failing to start or execute Runs.
"""

import os
from collections.abc import Iterator
from typing import cast

import pytest
from tests.support.e2e import api_client, submit_run, wait_terminal
from tests.support.fixtures import NOTES_OUTPUT_SCHEMA, assert_valid_output
from tests.support.llm_stub import RunningStub, start_stub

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


def test_stand_starts_and_run_completes_with_tracing_disabled(stub: RunningStub) -> None:
    with api_client() as client:
        health = client.get("/health")
        assert health.status_code == 200, health.text
        assert health.json() == {"status": "ok"}

        submitted = submit_run(
            client,
            task="Read the notes in /data and build a NotesReport.",
            key_prefix="e2e-tracing-off",
        )
        assert submitted.status_code == 202, submitted.text
        run_id = str(cast(dict[str, object], submitted.json())["run_id"])
        terminal = wait_terminal(client, run_id)

    assert terminal["status"] == "completed", terminal
    assert terminal["error"] is None
    assert_valid_output(NOTES_OUTPUT_SCHEMA, terminal["output"])
