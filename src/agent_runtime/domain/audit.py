"""Domain model of append-only Audit events."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from agent_runtime.domain.hitl import HitlRequestId
from agent_runtime.domain.runs import JsonValue, RunId


class AuditEventType(StrEnum):
    """Event types written to the append-only audit chain."""

    RUN_CREATED = "run.created"
    RUN_CANCELLED = "run.cancelled"
    POLICY_DENIED = "policy.denied"
    POLICY_APPROVAL_REQUIRED = "policy.approval_required"
    HITL_REQUESTED = "hitl.requested"
    HITL_RESOLVED = "hitl.resolved"
    HITL_EXPIRED = "hitl.expired"
    TOOL_CALLED = "tool.called"
    LEDGER_CLAIMED = "ledger.claimed"
    LEDGER_COMPLETED = "ledger.completed"
    LEDGER_FAILED = "ledger.failed"
    LEDGER_UNCERTAIN = "ledger.uncertain"
    LEDGER_REPLAYED = "ledger.replayed"
    BUDGET_EXCEEDED = "budget.exceeded"


ACTOR_USER = "user"
ACTOR_RUNTIME = "runtime"


@dataclass(frozen=True, slots=True)
class AuditEventDraft:
    """Fields needed to append one Audit event."""

    occurred_at: datetime
    run_id: RunId | None
    task_id: str | None
    event_type: str
    actor: str
    tool_name: str | None
    hitl_request_id: HitlRequestId | None
    payload: dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class AuditEvent:
    """Persisted Audit event as seen by the application layer."""

    id: int
    occurred_at: datetime
    run_id: RunId | None
    task_id: str | None
    event_type: str
    actor: str
    tool_name: str | None
    hitl_request_id: HitlRequestId | None
    payload: dict[str, JsonValue]
