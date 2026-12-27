"""ToolGate Ledger integration: claim -> invoke -> complete/fail, replay and parallel guard."""

import asyncio
import json
from dataclasses import replace
from typing import cast

import pytest
from tests.support.fakes import (
    FakeClock,
    InMemoryAuditRepository,
    InMemoryHitlRepository,
    InMemoryLedgerRepository,
    SequentialIdGenerator,
)

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ledger_service import LedgerService
from agent_runtime.application.tool_gate import ToolGate
from agent_runtime.domain.audit import AuditEventType
from agent_runtime.domain.json import JsonValue
from agent_runtime.domain.ledger import LedgerStatus
from agent_runtime.domain.runs import RunId
from agent_runtime.domain.tools import (
    PolicyDecision,
    PolicyEngine,
    RiskTier,
    ToolRegistry,
    ToolSpec,
)

RUN_A = RunId("00000000-0000-4000-8000-0000000000a1")
RUN_B = RunId("00000000-0000-4000-8000-0000000000b2")
TASK_ID = "task-gate-1"
ARGS: dict[str, object] = {"entity": "Dune", "note": "hidden-note-content"}
RESULT: dict[str, JsonValue] = {
    "ok": True,
    "written": "Dune",
    "secret": "hidden-result-content",
}


class LedgerGateHarness:
    def __init__(self) -> None:
        self.clock = FakeClock(tick_s=0)
        ids = SequentialIdGenerator()
        self.audit_repository = InMemoryAuditRepository()
        self.hitl_repository = InMemoryHitlRepository()
        self.ledger_repository = InMemoryLedgerRepository()
        self.audit = AuditService(self.audit_repository, self.clock)
        self.hitl = HitlService(self.hitl_repository, self.clock, ids)
        self.ledger = LedgerService(
            repository=self.ledger_repository,
            audit=self.audit,
            clock=self.clock,
            ids=ids,
        )
        self.policy = PolicyEngine(
            ToolRegistry(
                [
                    ToolSpec(
                        name="write_tool",
                        server_id="memory",
                        risk_tier=RiskTier.NON_IDEMPOTENT_WRITE,
                        policy=PolicyDecision.ALLOW,
                        verifier="memory.open_nodes",
                    ),
                    ToolSpec(
                        name="idempotent_write_tool",
                        server_id="memory",
                        risk_tier=RiskTier.IDEMPOTENT_WRITE,
                        policy=PolicyDecision.ALLOW,
                        verifier="memory.open_nodes",
                    ),
                    ToolSpec(
                        name="approval_write_tool",
                        server_id="memory",
                        risk_tier=RiskTier.NON_IDEMPOTENT_WRITE,
                        policy=PolicyDecision.REQUIRE_APPROVAL,
                        verifier="memory.open_nodes",
                    ),
                    ToolSpec(
                        name="read_tool",
                        server_id="memory",
                        risk_tier=RiskTier.READ_ONLY,
                        policy=PolicyDecision.ALLOW,
                    ),
                    ToolSpec(
                        name="runtime_write_tool",
                        server_id="runtime",
                        risk_tier=RiskTier.IDEMPOTENT_WRITE,
                        policy=PolicyDecision.ALLOW,
                        verifier="runtime.verify",
                        runtime=True,
                    ),
                ]
            )
        )
        self.gate = ToolGate(
            policy=self.policy,
            audit=self.audit,
            hitl=self.hitl,
            ledger=self.ledger,
        )


async def test_write_call_claims_invokes_completes_and_audits_in_order() -> None:
    h = LedgerGateHarness()
    invocations: list[dict[str, object]] = []

    async def invoke() -> object:
        invocations.append(dict(ARGS))
        return dict(RESULT)

    execution = await h.gate.execute_write(
        run_id=RUN_A,
        task_id=TASK_ID,
        tool_name="write_tool",
        args=ARGS,
        invoke=invoke,
    )

    assert execution.invoked is True
    assert execution.result == RESULT
    assert invocations == [ARGS]
    assert len(h.ledger_repository.entries) == 1
    row = next(iter(h.ledger_repository.entries.values()))
    assert row.status is LedgerStatus.COMPLETED
    assert row.attempt == 1
    assert row.result == RESULT
    assert row.task_id == TASK_ID
    assert row.tool_name == "write_tool"
    events = await h.audit.list_for_run(RUN_A)
    assert [event.event_type for event in events] == [
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.TOOL_CALLED,
        AuditEventType.LEDGER_COMPLETED,
    ]
    called = events[1]
    assert called.actor == "write_tool"
    assert called.payload == {"decision": "allow", "risk_tier": "non_idempotent_write"}
    audit_text = json.dumps([event.payload for event in events])
    assert "hidden-note-content" not in audit_text
    assert "hidden-result-content" not in audit_text


async def test_repeated_write_after_complete_replays_stored_result_without_invoking() -> None:
    h = LedgerGateHarness()
    invocations = 0

    async def invoke() -> object:
        nonlocal invocations
        invocations += 1
        return dict(RESULT)

    first = await h.gate.execute_write(
        run_id=RUN_A,
        task_id=TASK_ID,
        tool_name="write_tool",
        args=ARGS,
        invoke=invoke,
    )
    second = await h.gate.execute_write(
        run_id=RUN_B,
        task_id=TASK_ID,
        tool_name="write_tool",
        args={"note": "hidden-note-content", "entity": "Dune"},
        invoke=invoke,
    )

    assert first.invoked is True
    assert second.invoked is False
    assert second.result == RESULT
    assert invocations == 1
    assert len(h.ledger_repository.entries) == 1
    row = next(iter(h.ledger_repository.entries.values()))
    assert row.status is LedgerStatus.COMPLETED
    assert row.attempt == 1
    assert row.run_id == RUN_A
    events = await h.audit.list_for_run(RUN_B)
    assert [event.event_type for event in events] == [AuditEventType.LEDGER_REPLAYED]
    replay = events[0]
    assert replay.actor == "runtime"
    assert replay.tool_name == "write_tool"
    assert replay.task_id == TASK_ID
    payload = cast(dict[str, object], replay.payload)
    assert payload["attempt"] == 1
    assert payload["status"] == "completed"
    assert "hidden-result-content" not in json.dumps(payload)
    # Replay is not a second MCP invocation, so no second tool.called is emitted.
    assert [event.event_type for event in await h.audit.list_for_run(RUN_A)] == [
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.TOOL_CALLED,
        AuditEventType.LEDGER_COMPLETED,
    ]


async def test_parallel_write_with_active_lease_does_not_invoke_second_time() -> None:
    h = LedgerGateHarness()
    started = asyncio.Event()
    release = asyncio.Event()
    invocations = 0

    async def slow_invoke() -> object:
        nonlocal invocations
        invocations += 1
        started.set()
        await release.wait()
        return dict(RESULT)

    first_task = asyncio.create_task(
        h.gate.execute_write(
            run_id=RUN_A,
            task_id=TASK_ID,
            tool_name="write_tool",
            args=ARGS,
            invoke=slow_invoke,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=5.0)
    second = await h.gate.execute_write(
        run_id=RUN_B,
        task_id=TASK_ID,
        tool_name="write_tool",
        args=ARGS,
        invoke=slow_invoke,
    )
    release.set()
    first = await asyncio.wait_for(first_task, timeout=5.0)

    assert first.invoked is True
    assert first.result == RESULT
    assert second.invoked is False
    second_result = cast(dict[str, JsonValue], second.result)
    assert second_result["tool"] == "write_tool"
    assert second_result["code"] == "ledger_in_progress"
    assert str(second_result["message"])
    assert invocations == 1
    row = next(iter(h.ledger_repository.entries.values()))
    assert row.status is LedgerStatus.COMPLETED
    assert row.attempt == 1
    assert [event.event_type for event in await h.audit.list_for_run(RUN_A)] == [
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.TOOL_CALLED,
        AuditEventType.LEDGER_COMPLETED,
    ]
    assert await h.audit.list_for_run(RUN_B) == []


async def test_invocation_failure_marks_failed_and_repeat_returns_refusal_without_invoking() -> (
    None
):
    h = LedgerGateHarness()
    invocations = 0

    async def failing_invoke() -> object:
        nonlocal invocations
        invocations += 1
        raise RuntimeError("secret MCP error text")

    with pytest.raises(RuntimeError, match="secret MCP error text"):
        await h.gate.execute_write(
            run_id=RUN_A,
            task_id=TASK_ID,
            tool_name="write_tool",
            args=ARGS,
            invoke=failing_invoke,
        )

    row = next(iter(h.ledger_repository.entries.values()))
    assert row.status is LedgerStatus.FAILED
    assert row.error == {"code": "tool_execution_failed", "error_type": "RuntimeError"}
    assert row.result is None
    events = await h.audit.list_for_run(RUN_A)
    assert [event.event_type for event in events] == [
        AuditEventType.LEDGER_CLAIMED,
        AuditEventType.LEDGER_FAILED,
    ]
    failed_event = events[1]
    assert failed_event.payload["error_code"] == "tool_execution_failed"
    assert "secret MCP error text" not in json.dumps(events[0].payload)
    assert "secret MCP error text" not in json.dumps(failed_event.payload)

    repeat = await h.gate.execute_write(
        run_id=RUN_B,
        task_id=TASK_ID,
        tool_name="write_tool",
        args=ARGS,
        invoke=failing_invoke,
    )

    assert repeat.invoked is False
    repeat_result = cast(dict[str, JsonValue], repeat.result)
    assert repeat_result["code"] == "ledger_failed"
    assert invocations == 1
    assert next(iter(h.ledger_repository.entries.values())).status is LedgerStatus.FAILED
    assert await h.audit.list_for_run(RUN_B) == []


async def test_uncertain_entry_returns_refusal_without_invoking() -> None:
    h = LedgerGateHarness()
    claim = await h.ledger.claim(run_id=RUN_A, task_id=TASK_ID, tool_name="write_tool", args=ARGS)
    key = claim.entry.idempotency_key
    h.ledger_repository.entries[key] = replace(
        claim.entry,
        status=LedgerStatus.UNCERTAIN,
        error={"code": "verification_unknown"},
        lease_expires_at=None,
    )
    invocations = 0

    async def invoke() -> object:
        nonlocal invocations
        invocations += 1
        return dict(RESULT)

    execution = await h.gate.execute_write(
        run_id=RUN_B,
        task_id=TASK_ID,
        tool_name="write_tool",
        args=ARGS,
        invoke=invoke,
    )

    assert execution.invoked is False
    result = cast(dict[str, JsonValue], execution.result)
    assert result["code"] == "ledger_uncertain"
    assert invocations == 0
    assert h.ledger_repository.entries[key].status is LedgerStatus.UNCERTAIN


async def test_ledger_applies_only_to_mcp_write_tools() -> None:
    h = LedgerGateHarness()

    assert h.gate.uses_ledger("write_tool") is True
    assert h.gate.uses_ledger("idempotent_write_tool") is True
    assert h.gate.uses_ledger("approval_write_tool") is True
    assert h.gate.uses_ledger("read_tool") is False
    assert h.gate.uses_ledger("runtime_write_tool") is False
    assert h.gate.uses_ledger("unknown_tool") is False

    gate_without_ledger = ToolGate(policy=h.policy, audit=h.audit, hitl=h.hitl)
    assert gate_without_ledger.uses_ledger("write_tool") is False
