"""Deterministic helpers validating Langfuse Observations API payloads per observation type."""

import json
from collections.abc import Mapping, Sequence
from typing import cast

type JsonObservation = dict[str, object]

_ATTRIBUTE_KEYS = frozenset(
    {
        "run.id",
        "task.id",
        "run.agent.id",
        "run.resumed",
        "hitl.kind",
        "hitl.outcome",
        "hitl.request_id",
        "hitl.waited_s",
        "tool.name",
        "tool.risk_tier",
        "ledger.replayed",
    }
)
_VALID_HITL_KINDS = frozenset({"approval", "input", "verification"})
_VALID_HITL_OUTCOMES = frozenset(
    {"approved", "rejected", "answered", "confirmed", "expired", "cancelled"}
)
_VALID_RISK_TIERS = frozenset({"read_only", "idempotent_write", "non_idempotent_write"})


def _as_object(value: object) -> dict[str, object] | None:
    if isinstance(value, Mapping):
        return dict(cast(Mapping[str, object], value))
    if isinstance(value, str):
        try:
            parsed: object = json.loads(value)
        except json.JSONDecodeError:
            return None
        return _as_object(parsed)
    return None


def observation_attributes(observation: Mapping[str, object]) -> dict[str, object]:
    """Return attributes attached to one observation, never whole-trace payload text."""
    attributes: dict[str, object] = {}
    for container_key in ("attributes", "metadata"):
        nested = _as_object(observation.get(container_key))
        if nested is not None:
            for key, value in nested.items():
                attributes.setdefault(key, value)
                if key.startswith("attributes."):
                    attributes.setdefault(key.removeprefix("attributes."), value)
    for key in _ATTRIBUTE_KEYS:
        if key in observation and observation[key] is not None:
            attributes.setdefault(key, observation[key])
    return attributes


def normalize_bool(value: object) -> bool | None:
    """Interpret JSON/Langfuse boolean values represented as bool or a case-insensitive string."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    return None


def observation_name(observation: Mapping[str, object]) -> str:
    name = observation.get("name")
    return name if isinstance(name, str) else ""


def observation_type(observation: Mapping[str, object]) -> str:
    kind = observation.get("type")
    return kind if isinstance(kind, str) else ""


def is_tool_observation(observation: Mapping[str, object], tool_name: str | None = None) -> bool:
    """Match raw OTel and Langfuse v4 display names/types for a Tool call observation."""
    name = observation_name(observation)
    if observation_type(observation) == "TOOL":
        if tool_name is None:
            return True
        return name == tool_name or name.startswith(f"execute_tool {tool_name}")
    if not name.startswith("execute_tool"):
        return False
    return tool_name is None or name.startswith(f"execute_tool {tool_name}")


def is_agent_observation(observation: Mapping[str, object]) -> bool:
    """Match raw OTel and Langfuse v4 display names/types for an agent run observation."""
    return observation_type(observation) == "AGENT" or observation_name(observation).startswith(
        "invoke_agent"
    )


def has_chat_observation(observations: Sequence[Mapping[str, object]]) -> bool:
    return any(
        observation_type(observation) == "GENERATION"
        or observation_name(observation).startswith("chat")
        for observation in observations
    )


def has_positive_usage(observation: Mapping[str, object]) -> bool:
    for key in ("usage", "usageDetails"):
        value = _as_object(observation.get(key))
        if value is None:
            continue
        for raw in value.values():
            if isinstance(raw, int | float) and raw > 0:
                return True
    return False


def run_root_observation(
    observations: Sequence[Mapping[str, object]],
) -> Mapping[str, object] | None:
    for observation in observations:
        if observation_name(observation) == "run" and observation.get("isRootObservation") is True:
            return observation
    return None


def hitl_observations_are_nested(observations: Sequence[Mapping[str, object]]) -> bool:
    root = run_root_observation(observations)
    if root is None:
        return False
    hitls = [
        observation
        for observation in observations
        if observation_name(observation).startswith("hitl.")
    ]
    return bool(hitls) and all(
        observation.get("parentObservationId") == root.get("id") for observation in hitls
    )


def _observed_tool_name(observation: Mapping[str, object]) -> str | None:
    name = observation_name(observation)
    if not is_tool_observation(observation) or "final_result" in name:
        return None
    if name.startswith("execute_tool "):
        return name.removeprefix("execute_tool ").strip() or None
    if observation_type(observation) == "TOOL":
        return name.strip() or None
    return None


def _attribute_problems(observation: Mapping[str, object], *, label: str, run_id: str) -> list[str]:
    attributes = observation_attributes(observation)
    problems: list[str] = []
    if attributes.get("run.id") != run_id:
        problems.append(f"{label}: run.id={attributes.get('run.id')!r} != {run_id!r}")
    task_id = attributes.get("task.id")
    if not isinstance(task_id, str) or not task_id:
        problems.append(f"{label}: missing non-empty task.id")
    return problems


def _trace_id_problems(observations: Sequence[Mapping[str, object]], *, trace_id: str) -> list[str]:
    if any(observation.get("traceId") == trace_id for observation in observations):
        return []
    return [f"no observation reports traceId={trace_id!r}"]


def read_trace_attribute_problems(
    observations: Sequence[Mapping[str, object]], *, run_id: str, trace_id: str
) -> list[str]:
    """Validate per-observation attributes of a completed read Run trace."""
    problems = _trace_id_problems(observations, trace_id=trace_id)
    root = run_root_observation(observations)
    if root is None:
        problems.append("missing root run observation")
    else:
        problems.extend(_attribute_problems(root, label="root run", run_id=run_id))
        root_attributes = observation_attributes(root)
        if normalize_bool(root_attributes.get("run.resumed")) is not False:
            problems.append(
                f"root run: run.resumed={root_attributes.get('run.resumed')!r} is not false"
            )

    tool_observations = [
        observation for observation in observations if _observed_tool_name(observation) is not None
    ]
    if not tool_observations:
        problems.append("no annotated tool observation")
    for observation in tool_observations:
        expected_tool = _observed_tool_name(observation)
        assert expected_tool is not None
        label = f"tool {expected_tool}"
        attributes = observation_attributes(observation)
        problems.extend(_attribute_problems(observation, label=label, run_id=run_id))
        if attributes.get("tool.name") != expected_tool:
            problems.append(
                f"{label}: tool.name={attributes.get('tool.name')!r} != {expected_tool!r}"
            )
        risk_tier = attributes.get("tool.risk_tier")
        if risk_tier not in _VALID_RISK_TIERS:
            problems.append(f"{label}: tool.risk_tier={risk_tier!r} is not a risk tier")
    return problems


def hitl_trace_attribute_problems(
    observations: Sequence[Mapping[str, object]],
    *,
    run_id: str,
    trace_id: str,
    expected_tool: str = "create_entities",
    expected_risk_tier: str = "non_idempotent_write",
) -> list[str]:
    """Validate per-observation attributes of an approval + verification HITL trace."""
    problems = _trace_id_problems(observations, trace_id=trace_id)
    root = run_root_observation(observations)
    if root is None:
        problems.append("missing root run observation")
    else:
        problems.extend(_attribute_problems(root, label="root run", run_id=run_id))

    requests = [
        observation
        for observation in observations
        if observation_name(observation) == "hitl.request"
    ]
    waits = [
        observation for observation in observations if observation_name(observation) == "hitl.wait"
    ]
    if len(requests) < 2:
        problems.append("expected at least two hitl.request observations")
    if len(waits) < 2:
        problems.append("expected at least two hitl.wait observations")
    request_ids: set[str] = set()
    request_kinds: set[str] = set()
    for index, observation in enumerate(requests):
        label = f"hitl.request[{index}]"
        attributes = observation_attributes(observation)
        problems.extend(_attribute_problems(observation, label=label, run_id=run_id))
        kind = attributes.get("hitl.kind")
        if kind not in _VALID_HITL_KINDS:
            problems.append(f"{label}: invalid hitl.kind={kind!r}")
        else:
            request_kinds.add(cast(str, kind))
        request_id = attributes.get("hitl.request_id")
        if isinstance(request_id, str) and request_id:
            request_ids.add(request_id)
        else:
            problems.append(f"{label}: missing hitl.request_id")
        tool_name = attributes.get("tool.name")
        if not isinstance(tool_name, str) or not tool_name:
            problems.append(f"{label}: missing tool.name")
    if not {"approval", "verification"}.issubset(request_kinds):
        problems.append(f"hitl.request kinds {sorted(request_kinds)} miss approval/verification")

    wait_outcomes: set[str] = set()
    wait_kinds: set[str] = set()
    for index, observation in enumerate(waits):
        label = f"hitl.wait[{index}]"
        attributes = observation_attributes(observation)
        problems.extend(_attribute_problems(observation, label=label, run_id=run_id))
        kind = attributes.get("hitl.kind")
        if kind not in _VALID_HITL_KINDS:
            problems.append(f"{label}: invalid hitl.kind={kind!r}")
        else:
            wait_kinds.add(cast(str, kind))
        outcome = attributes.get("hitl.outcome")
        if outcome not in _VALID_HITL_OUTCOMES:
            problems.append(f"{label}: invalid hitl.outcome={outcome!r}")
        else:
            wait_outcomes.add(cast(str, outcome))
        request_id = attributes.get("hitl.request_id")
        if not isinstance(request_id, str) or request_id not in request_ids:
            problems.append(f"{label}: hitl.request_id={request_id!r} does not match a request")
        waited_s = attributes.get("hitl.waited_s")
        if not isinstance(waited_s, int | float) or isinstance(waited_s, bool) or waited_s < 0:
            problems.append(f"{label}: hitl.waited_s={waited_s!r} is not non-negative seconds")
        tool_name = attributes.get("tool.name")
        if not isinstance(tool_name, str) or not tool_name:
            problems.append(f"{label}: missing tool.name")
    if not {"approval", "verification"}.issubset(wait_kinds):
        problems.append(f"hitl.wait kinds {sorted(wait_kinds)} miss approval/verification")
    if not {"approved", "confirmed"}.issubset(wait_outcomes):
        problems.append(f"hitl.wait outcomes {sorted(wait_outcomes)} miss approved/confirmed")

    matching_tools = [
        observation
        for observation in observations
        if is_tool_observation(observation, expected_tool)
    ]
    if not matching_tools:
        problems.append(f"missing tool observation for {expected_tool}")
    replayed_values: list[bool] = []
    for index, observation in enumerate(matching_tools):
        label = f"tool {expected_tool}[{index}]"
        attributes = observation_attributes(observation)
        problems.extend(_attribute_problems(observation, label=label, run_id=run_id))
        if attributes.get("tool.name") != expected_tool:
            problems.append(
                f"{label}: tool.name={attributes.get('tool.name')!r} != {expected_tool!r}"
            )
        if attributes.get("tool.risk_tier") != expected_risk_tier:
            problems.append(
                f"{label}: tool.risk_tier={attributes.get('tool.risk_tier')!r}"
                f" != {expected_risk_tier!r}"
            )
        if "ledger.replayed" in attributes:
            replayed = normalize_bool(attributes["ledger.replayed"])
            if replayed is None:
                problems.append(
                    f"{label}: ledger.replayed={attributes['ledger.replayed']!r} is not boolean"
                )
            else:
                replayed_values.append(replayed)
    if not replayed_values:
        problems.append(f"tool {expected_tool}: no ledger.replayed attribute")
    elif False not in replayed_values:
        problems.append(f"tool {expected_tool}: no ledger.replayed=false observation")
    return problems
