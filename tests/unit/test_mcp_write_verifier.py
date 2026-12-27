"""McpWriteVerifier classification against an injected fake MCP read caller."""

import asyncio
import contextlib
import logging
from collections.abc import Mapping

import pytest

from agent_runtime.domain.json import JsonValue
from agent_runtime.domain.ledger import VerificationOutcome, VerificationResult
from agent_runtime.domain.runs import RunId
from agent_runtime.infrastructure.write_verifier import (
    McpWriteVerifier,
    PydanticAIMcpReadCaller,
)

RUN_ID = RunId("00000000-0000-4000-8000-0000000000d4")


class FakeMcpReadCaller:
    def __init__(self, response: object = None, error: Exception | None = None) -> None:
        self.response = response
        self.error = error
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    async def call_tool(
        self, *, server_id: str, tool_name: str, args: Mapping[str, object]
    ) -> object:
        self.calls.append((server_id, tool_name, dict(args)))
        if self.error is not None:
            raise self.error
        return self.response


async def test_add_observations_reads_open_nodes_and_returns_applied_with_read_back() -> None:
    read_back: dict[str, JsonValue] = {
        "entities": [
            {
                "name": "Dune",
                "entityType": "book",
                "observations": ["Dune by Frank Herbert"],
            }
        ]
    }
    caller = FakeMcpReadCaller(response=read_back)
    verifier = McpWriteVerifier(caller)

    result = await verifier.verify(
        run_id=RUN_ID,
        tool_name="add_observations",
        verifier="memory.open_nodes",
        args={"observations": [{"entityName": "Dune", "contents": ["Dune by Frank Herbert"]}]},
    )

    assert result == VerificationResult(outcome=VerificationOutcome.APPLIED, result=read_back)
    assert caller.calls == [("memory", "open_nodes", {"names": ["Dune"]})]


async def test_add_observations_returns_not_applied_when_nothing_present() -> None:
    caller = FakeMcpReadCaller(response={"entities": []})
    verifier = McpWriteVerifier(caller)

    result = await verifier.verify(
        run_id=RUN_ID,
        tool_name="add_observations",
        verifier="memory.open_nodes",
        args={"observations": [{"entityName": "Dune", "contents": ["fact one"]}]},
    )

    assert result == VerificationResult(outcome=VerificationOutcome.NOT_APPLIED)


async def test_add_observations_partial_presence_or_missing_entity_is_unknown() -> None:
    read_back = {
        "entities": [
            {"name": "Dune", "entityType": "book", "observations": ["fact one"]},
        ]
    }
    caller = FakeMcpReadCaller(response=read_back)
    verifier = McpWriteVerifier(caller)

    partial = await verifier.verify(
        run_id=RUN_ID,
        tool_name="add_observations",
        verifier="memory.open_nodes",
        args={
            "observations": [
                {"entityName": "Dune", "contents": ["fact one", "fact two"]},
                {"entityName": "Lisbon", "contents": ["fact three"]},
            ]
        },
    )
    assert partial.outcome is VerificationOutcome.UNKNOWN
    assert partial.result is None
    assert caller.calls[0] == ("memory", "open_nodes", {"names": ["Dune", "Lisbon"]})


async def test_malformed_args_transport_errors_and_malformed_read_back_are_unknown() -> None:
    malformed_caller = FakeMcpReadCaller(response={"entities": []})
    malformed = McpWriteVerifier(malformed_caller)
    malformed_cases: list[dict[str, object]] = [
        {},
        {"observations": []},
        {"observations": [{"entityName": "", "contents": ["x"]}]},
        {"observations": [{"entityName": "Dune", "contents": "not-a-list"}]},
    ]
    for args in malformed_cases:
        result = await malformed.verify(
            run_id=RUN_ID,
            tool_name="add_observations",
            verifier="memory.open_nodes",
            args=args,
        )
        assert result.outcome is VerificationOutcome.UNKNOWN
    assert malformed_caller.calls == []

    failing = McpWriteVerifier(FakeMcpReadCaller(error=TimeoutError("transport down")))
    assert (
        await failing.verify(
            run_id=RUN_ID,
            tool_name="add_observations",
            verifier="memory.open_nodes",
            args={"observations": [{"entityName": "Dune", "contents": ["x"]}]},
        )
    ).outcome is VerificationOutcome.UNKNOWN

    bad_shape = McpWriteVerifier(FakeMcpReadCaller(response={"entities": "not-a-list"}))
    assert (
        await bad_shape.verify(
            run_id=RUN_ID,
            tool_name="add_observations",
            verifier="memory.open_nodes",
            args={"observations": [{"entityName": "Dune", "contents": ["x"]}]},
        )
    ).outcome is VerificationOutcome.UNKNOWN


async def test_create_entities_is_verified_through_open_nodes() -> None:
    args = {
        "entities": [
            {"name": "Dune", "entityType": "book", "observations": ["desert"]},
        ]
    }
    present_caller = FakeMcpReadCaller(
        response={"entities": [{"name": "Dune", "entityType": "book", "observations": ["desert"]}]}
    )
    present = await McpWriteVerifier(present_caller).verify(
        run_id=RUN_ID, tool_name="create_entities", verifier="memory.open_nodes", args=args
    )
    assert present.outcome is VerificationOutcome.APPLIED
    assert present.result is not None
    assert present_caller.calls == [("memory", "open_nodes", {"names": ["Dune"]})]

    absent = await McpWriteVerifier(FakeMcpReadCaller(response={"entities": []})).verify(
        run_id=RUN_ID, tool_name="create_entities", verifier="memory.open_nodes", args=args
    )
    assert absent.outcome is VerificationOutcome.NOT_APPLIED

    partial = await McpWriteVerifier(
        FakeMcpReadCaller(
            response={
                "entities": [{"name": "Dune", "entityType": "book", "observations": ["other"]}]
            }
        )
    ).verify(run_id=RUN_ID, tool_name="create_entities", verifier="memory.open_nodes", args=args)
    assert partial.outcome is VerificationOutcome.UNKNOWN


async def test_generic_found_convention_drives_recovery_classification() -> None:
    args: dict[str, object] = {"key": "k", "value": "v"}
    applied_caller = FakeMcpReadCaller(response={"found": True, "key": "k", "value": "v"})
    applied = await McpWriteVerifier(applied_caller).verify(
        run_id=RUN_ID, tool_name="stub_write", verifier="ledgerstub.read_back", args=args
    )
    assert applied.outcome is VerificationOutcome.APPLIED
    assert applied.result == {"found": True, "key": "k", "value": "v"}
    assert applied_caller.calls == [("ledgerstub", "read_back", {"key": "k", "value": "v"})]

    not_applied = await McpWriteVerifier(FakeMcpReadCaller(response={"found": False})).verify(
        run_id=RUN_ID, tool_name="stub_write", verifier="ledgerstub.read_back", args=args
    )
    assert not_applied.outcome is VerificationOutcome.NOT_APPLIED

    ambiguous = await McpWriteVerifier(FakeMcpReadCaller(response={"ok": True})).verify(
        run_id=RUN_ID, tool_name="stub_write", verifier="ledgerstub.read_back", args=args
    )
    assert ambiguous.outcome is VerificationOutcome.UNKNOWN


async def test_json_text_read_back_is_decoded_before_classification() -> None:
    response_text = (
        '{"entities": [{"name": "Dune", "entityType": "book", "observations": ["fact"]}]}'
    )
    verifier = McpWriteVerifier(FakeMcpReadCaller(response=response_text))

    result = await verifier.verify(
        run_id=RUN_ID,
        tool_name="add_observations",
        verifier="memory.open_nodes",
        args={"observations": [{"entityName": "Dune", "contents": ["fact"]}]},
    )

    assert result.outcome is VerificationOutcome.APPLIED
    assert result.result == {
        "entities": [{"name": "Dune", "entityType": "book", "observations": ["fact"]}]
    }


async def test_tool_without_verifier_or_unrecognized_verifier_is_unknown() -> None:
    caller = FakeMcpReadCaller(response={"found": True})
    verifier = McpWriteVerifier(caller)

    for configured in (None, "", "open_nodes", ".open_nodes", "memory."):
        result = await verifier.verify(
            run_id=RUN_ID,
            tool_name="stub_write",
            verifier=configured,
            args={"key": "k"},
        )
        assert result.outcome is VerificationOutcome.UNKNOWN
    assert caller.calls == []


async def test_verifier_exception_logs_structured_warning_without_args_or_secrets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caller = FakeMcpReadCaller(error=TimeoutError("transport down for secret-arg"))
    verifier = McpWriteVerifier(caller)
    args: dict[str, object] = {"key": "secret-arg", "value": "secret-value"}

    with caplog.at_level(logging.WARNING, logger="agent_runtime.infrastructure.write_verifier"):
        result = await verifier.verify(
            run_id=RUN_ID,
            tool_name="stub_write",
            verifier="ledgerstub.read_back",
            args=args,
        )

    assert result.outcome is VerificationOutcome.UNKNOWN
    records = [
        record
        for record in caplog.records
        if record.name == "agent_runtime.infrastructure.write_verifier"
    ]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert getattr(record, "run_id", None) == RUN_ID
    assert getattr(record, "tool_name", None) == "stub_write"
    assert getattr(record, "verifier", None) == "ledgerstub.read_back"
    assert getattr(record, "error_type", None) == "TimeoutError"
    assert "secret-arg" not in caplog.text
    assert "secret-value" not in caplog.text


async def test_pydantic_mcp_read_caller_times_out_hanging_read_back() -> None:
    stop = asyncio.Event()
    writers: list[asyncio.StreamWriter] = []

    async def hang(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        del reader
        writers.append(writer)
        await stop.wait()

    server = await asyncio.start_server(hang, "127.0.0.1", 0)
    sockets = server.sockets
    assert sockets
    port = int(sockets[0].getsockname()[1])
    caller = PydanticAIMcpReadCaller({"ledgerstub": f"http://127.0.0.1:{port}/mcp"}, timeout_s=0.05)
    try:
        with pytest.raises(TimeoutError):
            await caller.call_tool(server_id="ledgerstub", tool_name="read_back", args={"key": "k"})
    finally:
        stop.set()
        server.close()
        for writer in writers:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        await server.wait_closed()
