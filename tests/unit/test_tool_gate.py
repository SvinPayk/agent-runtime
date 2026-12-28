"""ToolGate behavior tests over the pure PolicyEngine and in-memory audit/HITL repositories."""

import json
from datetime import timedelta

import pytest
from tests.support.fakes import (
    FakeClock,
    InMemoryAuditRepository,
    InMemoryHitlRepository,
    InMemoryRunRepository,
    SequentialIdGenerator,
)

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import PolicyViolationError
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.tool_gate import ToolGate
from agent_runtime.domain.audit import AuditEventType
from agent_runtime.domain.hitl import HitlKind, HitlStatus
from agent_runtime.domain.runs import JsonValue, RunId
from agent_runtime.domain.tools import (
    PolicyDecision,
    PolicyEngine,
    PolicyEvaluation,
    RiskTier,
    ToolRegistry,
    ToolSpec,
)

RUN_ID = RunId("00000000-0000-4000-8000-000000000001")
TASK_ID = "task-s2-1"


class GateHarness:
    def __init__(self) -> None:
        self.clock = FakeClock()
        self.audit_repository = InMemoryAuditRepository()
        self.hitl_repository = InMemoryHitlRepository()
        self.ids = SequentialIdGenerator()
        self.audit = AuditService(self.audit_repository, self.clock)
        self.runs = InMemoryRunRepository(self.clock, hitl_repository=self.hitl_repository)
        self.hitl = HitlService(
            self.hitl_repository,
            self.clock,
            self.ids,
            audit=self.audit,
            runs=self.runs,
        )
        self.policy = PolicyEngine(
            ToolRegistry(
                [
                    ToolSpec(
                        name="read_notes",
                        server_id="filesystem",
                        risk_tier=RiskTier.READ_ONLY,
                        policy=PolicyDecision.ALLOW,
                    ),
                    ToolSpec(
                        name="create_entities",
                        server_id="memory",
                        risk_tier=RiskTier.NON_IDEMPOTENT_WRITE,
                        policy=PolicyDecision.REQUIRE_APPROVAL,
                        verifier="memory.open_nodes",
                    ),
                    ToolSpec(
                        name="denied_tool",
                        server_id="memory",
                        risk_tier=RiskTier.READ_ONLY,
                        policy=PolicyDecision.DENY,
                    ),
                    ToolSpec(
                        name="human_tool",
                        server_id="memory",
                        risk_tier=RiskTier.HUMAN_ONLY,
                        policy=PolicyDecision.HUMAN_ONLY,
                    ),
                ]
            )
        )
        self.gate = ToolGate(policy=self.policy, audit=self.audit, hitl=self.hitl)


async def test_allow_decision_authorizes_call_and_records_tool_called_audit() -> None:
    h = GateHarness()

    refusal = await h.gate.authorize_call(
        run_id=RUN_ID, task_id=TASK_ID, tool_name="read_notes", args={"path": "/data/books.md"}
    )
    assert refusal is None

    await h.gate.record_tool_called(run_id=RUN_ID, task_id=TASK_ID, tool_name="read_notes")

    events = await h.audit.list_for_run(RUN_ID)
    assert len(events) == 1
    event = events[0]
    assert event.event_type == AuditEventType.TOOL_CALLED
    assert event.actor == "read_notes"
    assert event.tool_name == "read_notes"
    assert event.task_id == TASK_ID
    assert event.payload == {"decision": "allow", "risk_tier": "read_only"}
    # Tool arguments (which may contain note content) never enter the audit payload.
    assert "/data/books.md" not in json.dumps(event.payload)


class _CountingPolicyEngine(PolicyEngine):
    def __init__(self, registry: ToolRegistry) -> None:
        super().__init__(registry)
        self.evaluate_calls = 0

    def evaluate(self, tool_name: str) -> PolicyEvaluation:
        self.evaluate_calls += 1
        return super().evaluate(tool_name)


async def test_authorize_call_evaluates_policy_once_despite_span_annotation() -> None:
    h = GateHarness()
    policy = _CountingPolicyEngine(
        ToolRegistry(
            [
                ToolSpec(
                    name="read_notes",
                    server_id="filesystem",
                    risk_tier=RiskTier.READ_ONLY,
                    policy=PolicyDecision.ALLOW,
                )
            ]
        )
    )
    gate = ToolGate(policy=policy, audit=h.audit, hitl=h.hitl)

    refusal = await gate.authorize_call(
        run_id=RUN_ID, task_id=TASK_ID, tool_name="read_notes", args={"path": "/data/books.md"}
    )

    assert refusal is None
    assert policy.evaluate_calls == 1


@pytest.mark.parametrize(
    ("tool_name", "expected_reason", "expected_code"),
    [
        ("not_in_registry", "unknown_tool", "unknown_tool"),
        ("denied_tool", "policy_denied", "policy_denied"),
        ("human_tool", "human_only", "human_only"),
    ],
)
async def test_denied_calls_return_structured_refusal_and_audit_policy_denied(
    tool_name: str, expected_reason: str, expected_code: str
) -> None:
    h = GateHarness()

    refusal = await h.gate.authorize_call(
        run_id=RUN_ID, task_id=TASK_ID, tool_name=tool_name, args={"secret": "note body"}
    )

    assert refusal is not None
    body = refusal.to_json()
    assert set(body) == {"tool", "code", "message", "next_action"}
    assert body["tool"] == tool_name
    assert body["code"] == expected_code
    assert isinstance(body["message"], str)
    assert body["message"]
    assert isinstance(body["next_action"], str)
    assert body["next_action"]
    events = await h.audit.list_for_run(RUN_ID)
    assert len(events) == 1
    event = events[0]
    assert event.event_type == AuditEventType.POLICY_DENIED
    assert event.actor == "runtime"
    assert event.tool_name == tool_name
    assert event.payload["reason"] == expected_reason
    assert event.payload["decision"] in ("deny", "human_only")
    assert "note body" not in json.dumps(event.payload)


async def test_refuse_attempt_returns_structured_refusal_and_never_executes() -> None:
    h = GateHarness()

    body = await h.gate.refuse_attempt(run_id=RUN_ID, task_id=TASK_ID, tool_name="not_in_registry")

    assert body == {
        "tool": "not_in_registry",
        "code": "unknown_tool",
        "message": body["message"],
        "next_action": body["next_action"],
    }
    events = await h.audit.list_for_run(RUN_ID)
    assert [event.event_type for event in events] == [AuditEventType.POLICY_DENIED]


async def test_unavailable_registered_tool_is_refused_with_tool_unavailable() -> None:
    h = GateHarness()

    body = await h.gate.refuse_attempt(
        run_id=RUN_ID,
        task_id=TASK_ID,
        tool_name="read_notes",
        reason="server_not_configured",
    )

    assert body["code"] == "tool_unavailable"
    events = await h.audit.list_for_run(RUN_ID)
    assert events[0].payload["reason"] == "server_not_configured"


async def test_request_approval_creates_pending_hitl_with_24h_ttl_and_audits() -> None:
    h = GateHarness()
    args: dict[str, JsonValue] = {
        "entities": [{"name": "Dune", "entityType": "book", "observations": ["desert"]}]
    }

    request = await h.gate.request_approval(
        run_id=RUN_ID,
        task_id=TASK_ID,
        tool_call_id="call_write_1",
        tool_name="create_entities",
        args=args,
    )

    assert request.id == "00000000-0000-4000-8000-000000000001"
    assert request.run_id == RUN_ID
    assert request.kind is HitlKind.APPROVAL
    assert request.status is HitlStatus.PENDING
    assert request.tool_call_id == "call_write_1"
    assert request.tool_name == "create_entities"
    assert request.payload == {"args": args}
    assert request.created_at == request.created_at.replace(microsecond=0)
    assert request.expires_at is not None
    assert request.expires_at - request.created_at == timedelta(hours=24)
    pending = await h.hitl.list_by_status(HitlStatus.PENDING)
    assert [item.id for item in pending] == [request.id]

    events = await h.audit.list_for_run(RUN_ID)
    assert [event.event_type for event in events] == [
        AuditEventType.POLICY_APPROVAL_REQUIRED,
        AuditEventType.HITL_REQUESTED,
    ]
    approval_event, hitl_event = events
    assert approval_event.actor == "runtime"
    assert approval_event.tool_name == "create_entities"
    assert approval_event.hitl_request_id == request.id
    assert approval_event.payload["risk_tier"] == "non_idempotent_write"
    assert approval_event.payload["policy"] == "require_approval"
    assert approval_event.payload["verifier"] == "memory.open_nodes"
    assert approval_event.payload["tool_call_id"] == "call_write_1"
    # Audit payload must not duplicate the tool arguments / note content.
    assert "desert" not in json.dumps(approval_event.payload)
    assert hitl_event.tool_name == "create_entities"
    assert hitl_event.hitl_request_id == request.id
    assert hitl_event.payload["kind"] == "approval"
    assert hitl_event.payload["status"] == "pending"


async def test_repeated_approval_request_for_same_call_creates_no_duplicate_rows_or_audit() -> None:
    h = GateHarness()
    args: dict[str, JsonValue] = {
        "entities": [{"name": "Dune", "entityType": "book", "observations": []}]
    }

    first = await h.gate.request_approval(
        run_id=RUN_ID,
        task_id=TASK_ID,
        tool_call_id="call_write_1",
        tool_name="create_entities",
        args=args,
    )
    second = await h.gate.request_approval(
        run_id=RUN_ID,
        task_id=TASK_ID,
        tool_call_id="call_write_1",
        tool_name="create_entities",
        args=args,
    )

    assert second.id == first.id
    assert len(h.hitl_repository.requests) == 1
    assert len(h.audit_repository.events) == 2


async def test_approval_request_sanitizes_nul_bytes_in_args_and_audit_payload() -> None:
    h = GateHarness()
    args = {"observations": [{"entityName": "Dune", "contents": ["a\u0000b"]}]}

    request = await h.gate.request_approval(
        run_id=RUN_ID,
        task_id=TASK_ID,
        tool_call_id="call_write_nul",
        tool_name="create_entities",
        args=args,
    )

    assert request.payload == {
        "args": {"observations": [{"entityName": "Dune", "contents": ["ab"]}]}
    }
    # AuditService sanitizes any payload before handing it to the repository.
    await h.audit.record_event(
        event_type="test.nul",
        actor="runtime",
        run_id=RUN_ID,
        payload={"note": "x\u0000y", "nested": ["\u0000"]},
    )
    stored = h.audit_repository.events[-1]
    assert stored.payload == {"note": "xy", "nested": [""]}


async def test_request_approval_rejects_tool_whose_policy_is_not_require_approval() -> None:
    h = GateHarness()

    with pytest.raises(PolicyViolationError, match="read_notes"):
        await h.gate.request_approval(
            run_id=RUN_ID,
            task_id=TASK_ID,
            tool_call_id="call_read",
            tool_name="read_notes",
            args={},
        )

    assert h.hitl_repository.requests == {}
    assert h.audit_repository.events == []


async def test_authorize_call_refuses_unapproved_require_approval_tool() -> None:
    h = GateHarness()

    refusal = await h.gate.authorize_call(
        run_id=RUN_ID,
        task_id=TASK_ID,
        tool_name="create_entities",
        args={"entities": []},
        approved=False,
    )

    assert refusal is not None
    assert refusal.to_json()["code"] == "policy_denied"
    events = await h.audit.list_for_run(RUN_ID)
    assert events[0].event_type == AuditEventType.POLICY_DENIED
