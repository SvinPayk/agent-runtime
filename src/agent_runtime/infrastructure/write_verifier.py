"""MCP read-back verifier used by ToolGate for read-after-crash Lease takeover recovery."""

import asyncio
import json
import logging
from collections.abc import Mapping
from typing import Protocol, cast

from pydantic_ai.mcp import MCPToolset
from pydantic_ai.messages import ToolReturn

from agent_runtime.domain.json import to_json_value
from agent_runtime.domain.ledger import (
    VerificationOutcome,
    VerificationResult,
    classify_presence,
)
from agent_runtime.domain.runs import RunId

DEFAULT_MCP_READ_TIMEOUT_S = 10.0
logger = logging.getLogger(__name__)


class McpReadCaller(Protocol):
    """Infrastructure seam for calling an MCP read Tool (injectable for unit tests)."""

    async def call_tool(
        self, *, server_id: str, tool_name: str, args: Mapping[str, object]
    ) -> object:
        """Call one MCP read Tool on the named server and return its mapped result."""
        ...


class PydanticAIMcpReadCaller:
    """Calls a configured MCP Server read Tool through a short-lived Pydantic AI toolset."""

    def __init__(
        self,
        mcp_servers: Mapping[str, str],
        *,
        timeout_s: float = DEFAULT_MCP_READ_TIMEOUT_S,
    ) -> None:
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        self._mcp_servers = dict(mcp_servers)
        self._timeout_s = timeout_s

    async def call_tool(
        self, *, server_id: str, tool_name: str, args: Mapping[str, object]
    ) -> object:
        """Call one MCP read Tool on the named server within a bounded timeout."""
        url = self._mcp_servers.get(server_id, "").strip()
        if not url:
            raise LookupError(f"MCP server {server_id!r} has no configured endpoint")
        toolset = MCPToolset(
            url,
            id=f"verify-{server_id}",
            include_instructions=False,
            tool_error_behavior="error",
        )
        async with asyncio.timeout(self._timeout_s):
            async with toolset:
                result = await toolset.direct_call_tool(tool_name, dict(args))
        if isinstance(result, ToolReturn):
            return result.return_value
        return result


class McpWriteVerifier:
    """Classifies read-back state for Ledger write Tools through their configured verifier."""

    def __init__(self, caller: McpReadCaller) -> None:
        self._caller = caller

    async def verify(
        self,
        *,
        run_id: RunId,
        tool_name: str,
        verifier: str | None,
        args: Mapping[str, object],
    ) -> VerificationResult:
        """Return applied/not_applied/unknown; any missing or ambiguous signal is unknown."""
        target = _verifier_target(verifier)
        if target is None:
            return _unknown()
        server_id, read_tool = target
        try:
            if tool_name == "add_observations":
                if read_tool != "open_nodes":
                    return _unknown()
                expectation = _add_observations_expectation(args)
                if expectation is None:
                    return _unknown()
                names, expected = expectation
                response = await self._caller.call_tool(
                    server_id=server_id, tool_name=read_tool, args={"names": names}
                )
                return _classify_observations(response, expected)
            if tool_name == "create_entities":
                if read_tool != "open_nodes":
                    return _unknown()
                expectations = _create_entities_expectation(args)
                if expectations is None:
                    return _unknown()
                names, expected_entities = expectations
                response = await self._caller.call_tool(
                    server_id=server_id, tool_name=read_tool, args={"names": names}
                )
                return _classify_entities(response, expected_entities)
            response = await self._caller.call_tool(
                server_id=server_id, tool_name=read_tool, args=dict(args)
            )
            return _classify_found(response)
        except Exception as exc:
            logger.warning(
                "MCP write verification failed; treating read-after-crash outcome as unknown",
                extra={
                    "run_id": run_id,
                    "tool_name": tool_name,
                    "verifier": verifier,
                    "error_type": type(exc).__name__,
                },
            )
            return _unknown()


def _unknown() -> VerificationResult:
    return VerificationResult(outcome=VerificationOutcome.UNKNOWN)


def _verifier_target(verifier: str | None) -> tuple[str, str] | None:
    if not isinstance(verifier, str):
        return None
    stripped = verifier.strip()
    if not stripped or "." not in stripped:
        return None
    server_id, read_tool = stripped.split(".", 1)
    if not server_id or not read_tool or read_tool.strip() != read_tool:
        return None
    return server_id, read_tool


def _decode_response(response: object) -> object:
    """Decode a JSON text Tool result (MCP servers often return JSON as text content)."""
    if isinstance(response, str):
        try:
            parsed: object = json.loads(response)
        except json.JSONDecodeError:
            return response
        if isinstance(parsed, dict):
            return cast(dict[object, object], parsed)
        if isinstance(parsed, list):
            return cast(list[object], parsed)
    return response


def _json_result(outcome: VerificationOutcome, response: object) -> VerificationResult:
    if outcome is VerificationOutcome.APPLIED:
        try:
            return VerificationResult(outcome=outcome, result=to_json_value(response))
        except ValueError:
            return _unknown()
    return VerificationResult(outcome=outcome)


def _add_observations_expectation(
    args: Mapping[str, object],
) -> tuple[list[str], dict[str, list[str]]] | None:
    raw = args.get("observations")
    if not isinstance(raw, list) or not raw:
        return None
    expected: dict[str, list[str]] = {}
    for item in cast(list[object], raw):
        if not isinstance(item, dict):
            return None
        entry = cast(dict[object, object], item)
        name = entry.get("entityName")
        contents = entry.get("contents")
        if not isinstance(name, str) or not name.strip():
            return None
        if not isinstance(contents, list) or not contents:
            return None
        parsed: list[str] = []
        for content in cast(list[object], contents):
            if not isinstance(content, str):
                return None
            parsed.append(content)
        expected.setdefault(name, []).extend(parsed)
    return list(expected), expected


def _create_entities_expectation(
    args: Mapping[str, object],
) -> tuple[list[str], dict[str, tuple[str, ...]]] | None:
    raw = args.get("entities")
    if not isinstance(raw, list) or not raw:
        return None
    expected: dict[str, list[str]] = {}
    for item in cast(list[object], raw):
        if not isinstance(item, dict):
            return None
        entry = cast(dict[object, object], item)
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            return None
        observations_raw = entry.get("observations", [])
        if not isinstance(observations_raw, list):
            return None
        observations = expected.setdefault(name, [])
        for observation in cast(list[object], observations_raw):
            if not isinstance(observation, str):
                return None
            observations.append(observation)
    return list(expected), {name: tuple(items) for name, items in expected.items()}


def _parse_entities(response: object) -> dict[str, list[str]] | None:
    response = _decode_response(response)
    if not isinstance(response, dict):
        return None
    raw_entities = cast(dict[object, object], response).get("entities")
    if not isinstance(raw_entities, list):
        return None
    entities: dict[str, list[str]] = {}
    for item in cast(list[object], raw_entities):
        if not isinstance(item, dict):
            return None
        entry = cast(dict[object, object], item)
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            return None
        observations_raw = entry.get("observations", [])
        if not isinstance(observations_raw, list):
            return None
        observations: list[str] = []
        for observation in cast(list[object], observations_raw):
            if not isinstance(observation, str):
                return None
            observations.append(observation)
        entities.setdefault(name, []).extend(observations)
    return entities


def _classify_observations(
    response: object, expected: Mapping[str, list[str]]
) -> VerificationResult:
    response = _decode_response(response)
    entities = _parse_entities(response)
    if entities is None:
        return _unknown()
    expected_total = 0
    present_total = 0
    for name, contents in expected.items():
        actual = list(entities.get(name, []))
        for content in contents:
            expected_total += 1
            if content in actual:
                actual.remove(content)
                present_total += 1
    outcome = classify_presence(expected=expected_total, present=present_total)
    return _json_result(outcome, response)


def _classify_entities(
    response: object, expected: Mapping[str, tuple[str, ...]]
) -> VerificationResult:
    response = _decode_response(response)
    entities = _parse_entities(response)
    if entities is None:
        return _unknown()
    present = 0
    ambiguous = False
    for name, observations in expected.items():
        actual = entities.get(name)
        if actual is None:
            continue
        remaining = list(actual)
        all_present = True
        for observation in observations:
            if observation in remaining:
                remaining.remove(observation)
            else:
                all_present = False
        if all_present:
            present += 1
        else:
            ambiguous = True
    if present == len(expected) and expected:
        return _json_result(VerificationOutcome.APPLIED, response)
    if present == 0 and not ambiguous:
        return VerificationResult(outcome=VerificationOutcome.NOT_APPLIED)
    return _unknown()


def _classify_found(response: object) -> VerificationResult:
    response = _decode_response(response)
    if not isinstance(response, dict):
        return _unknown()
    data = cast(dict[object, object], response)
    found = data.get("found")
    if found is True:
        return _json_result(VerificationOutcome.APPLIED, data)
    if found is False:
        return VerificationResult(outcome=VerificationOutcome.NOT_APPLIED)
    return _unknown()
