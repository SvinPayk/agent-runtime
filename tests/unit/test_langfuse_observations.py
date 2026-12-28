"""Unit tests for deterministic per-observation Langfuse trace attribute validation."""

from tests.support.langfuse_observations import (
    hitl_observations_are_nested,
    hitl_trace_attribute_problems,
    observation_attributes,
    read_trace_attribute_problems,
)

RUN_ID = "00000000-0000-4000-8000-0000000000c1"
TASK_ID = "trace-task-1"
TRACE_ID = "0123456789abcdef0123456789abcdef"


def _root_run() -> dict[str, object]:
    return {
        "id": "root",
        "traceId": TRACE_ID,
        "name": "run",
        "isRootObservation": True,
        "metadata": {
            "run.id": RUN_ID,
            "task.id": TASK_ID,
            "run.resumed": False,
        },
    }


def _read_trace() -> list[dict[str, object]]:
    return [
        _root_run(),
        {
            "id": "chat",
            "traceId": TRACE_ID,
            "name": "chat deepseek-flash",
            "type": "GENERATION",
            "usageDetails": {"input": 10, "output": 2},
            "metadata": {"run.id": RUN_ID, "task.id": TASK_ID},
        },
        {
            "id": "tool-1",
            "traceId": TRACE_ID,
            "name": "execute_tool read_text_file",
            "type": "TOOL",
            "metadata": {
                "run.id": RUN_ID,
                "task.id": TASK_ID,
                "tool.name": "read_text_file",
                "tool.risk_tier": "read_only",
            },
        },
    ]


def test_observation_attributes_reads_nested_and_top_level_fields_only() -> None:
    observation: dict[str, object] = {
        "name": "execute_tool read_text_file",
        "metadata": {"tool.name": "read_text_file"},
        "attributes": '{"tool.risk_tier":"read_only"}',
        "run.id": RUN_ID,
        "input": {"unrelated": "content"},
    }

    attributes = observation_attributes(observation)

    assert attributes["tool.name"] == "read_text_file"
    assert attributes["tool.risk_tier"] == "read_only"
    assert attributes["run.id"] == RUN_ID
    assert "unrelated" not in attributes
    assert "input" not in attributes


def test_observation_attributes_accepts_langfuse_prefixed_metadata_keys() -> None:
    observations = _read_trace()
    observations[0]["metadata"] = {
        "attributes.run.id": RUN_ID,
        "attributes.task.id": TASK_ID,
        "attributes.run.resumed": "false",
    }
    observations[2]["metadata"] = {
        "attributes.run.id": RUN_ID,
        "attributes.task.id": TASK_ID,
        "attributes.tool.name": "read_text_file",
        "attributes.tool.risk_tier": "read_only",
    }

    assert read_trace_attribute_problems(observations, run_id=RUN_ID, trace_id=TRACE_ID) == []


def test_read_trace_attributes_are_validated_per_observation() -> None:
    observations = _read_trace()
    assert read_trace_attribute_problems(observations, run_id=RUN_ID, trace_id=TRACE_ID) == []

    broken = _read_trace()
    # Put tool attributes on the chat observation instead of the tool observation; a whole-payload
    # substring assertion would pass, per-observation validation must fail.
    chat = broken[1]
    chat["metadata"] = {
        "run.id": RUN_ID,
        "task.id": TASK_ID,
        "tool.name": "read_text_file",
        "tool.risk_tier": "read_only",
    }
    tool = broken[2]
    tool["metadata"] = {"run.id": RUN_ID, "task.id": TASK_ID}

    problems = read_trace_attribute_problems(broken, run_id=RUN_ID, trace_id=TRACE_ID)

    assert any("tool read_text_file: tool.name" in problem for problem in problems)
    assert any("tool read_text_file: tool.risk_tier" in problem for problem in problems)


def _hitl_trace() -> list[dict[str, object]]:
    def request_obs(obs_id: str, kind: str, request_id: str) -> dict[str, object]:
        return {
            "id": obs_id,
            "traceId": TRACE_ID,
            "name": "hitl.request",
            "parentObservationId": "root",
            "metadata": {
                "run.id": RUN_ID,
                "task.id": TASK_ID,
                "hitl.kind": kind,
                "hitl.request_id": request_id,
                "tool.name": "create_entities",
            },
        }

    def wait_obs(
        obs_id: str, kind: str, outcome: str, request_id: str, waited_s: float
    ) -> dict[str, object]:
        return {
            "id": obs_id,
            "traceId": TRACE_ID,
            "name": "hitl.wait",
            "parentObservationId": "root",
            "metadata": {
                "run.id": RUN_ID,
                "task.id": TASK_ID,
                "hitl.kind": kind,
                "hitl.outcome": outcome,
                "hitl.request_id": request_id,
                "hitl.waited_s": waited_s,
                "tool.name": "create_entities",
            },
        }

    return [
        _root_run(),
        request_obs("req-1", "approval", "hitl-1"),
        request_obs("req-2", "verification", "hitl-2"),
        wait_obs("wait-1", "approval", "approved", "hitl-1", 1.5),
        wait_obs("wait-2", "verification", "confirmed", "hitl-2", 0.5),
        {
            "id": "tool-1",
            "traceId": TRACE_ID,
            "name": "execute_tool create_entities",
            "metadata": {
                "run.id": RUN_ID,
                "task.id": TASK_ID,
                "tool.name": "create_entities",
                "tool.risk_tier": "non_idempotent_write",
                "ledger.replayed": False,
            },
        },
    ]


def test_hitl_trace_attributes_are_validated_per_span_type() -> None:
    observations = _hitl_trace()

    assert hitl_observations_are_nested(observations)
    assert hitl_trace_attribute_problems(observations, run_id=RUN_ID, trace_id=TRACE_ID) == []

    broken = _hitl_trace()
    wait_one = broken[3]
    wait_one["metadata"] = {
        "run.id": RUN_ID,
        "task.id": TASK_ID,
        "hitl.kind": "approval",
        "hitl.outcome": "approved",
        "hitl.request_id": "hitl-1",
        "tool.name": "create_entities",
        # hitl.waited_s missing
    }
    tool = broken[5]
    tool["metadata"] = {
        "run.id": RUN_ID,
        "task.id": TASK_ID,
        "tool.name": "create_entities",
        "tool.risk_tier": "non_idempotent_write",
    }

    problems = hitl_trace_attribute_problems(broken, run_id=RUN_ID, trace_id=TRACE_ID)

    assert any("hitl.wait[0]: hitl.waited_s" in problem for problem in problems)
    assert any("no ledger.replayed attribute" in problem for problem in problems)
