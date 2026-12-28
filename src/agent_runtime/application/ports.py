"""Ports (Protocols) that infrastructure adapters implement for the application layer."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from agent_runtime.domain.a2a import A2ATaskState
from agent_runtime.domain.agent_config import AgentId, ModelConfig, PromptVariable
from agent_runtime.domain.audit import AuditEvent, AuditEventDraft
from agent_runtime.domain.budgets import BudgetLimit, RunBudget, RunUsage
from agent_runtime.domain.errors import RunError
from agent_runtime.domain.hitl import HitlDraft, HitlRequest, HitlRequestId, HitlStatus
from agent_runtime.domain.ledger import (
    ArgsHash,
    LeaseOwnerId,
    LedgerDraft,
    LedgerEntry,
    LedgerKey,
    VerificationResult,
)
from agent_runtime.domain.runs import (
    IdempotencyKey,
    JsonValue,
    Run,
    RunDraft,
    RunId,
    RunStatus,
)
from agent_runtime.domain.tools import ToolSelection


class DependencyProbe(Protocol):
    """Checks whether a single runtime dependency is currently reachable and usable."""

    async def check(self) -> bool:
        """Return True when the dependency is available."""
        ...


class ReadinessProbe(Protocol):
    """Reports readiness of every runtime dependency as named checks."""

    async def check(self) -> dict[str, bool]:
        """Return a mapping of dependency name to availability."""
        ...


@dataclass(frozen=True, slots=True)
class ConfigDocument:
    """Configuration entry read from the external configuration source."""

    data_id: str
    group: str
    namespace: str
    content: str
    md5: str | None = None
    config_type: str | None = None


@dataclass(frozen=True, slots=True)
class PromptDocument:
    """Versioned Prompt template read from the AI Prompt registry."""

    key: str
    version: str
    template: str
    md5: str | None = None
    variables: tuple[PromptVariable, ...] = ()


@dataclass(frozen=True, slots=True)
class SkillDocument:
    """Skill instructions read from the AI Skill registry."""

    name: str
    content: str
    version: str | None = None
    md5: str | None = None


@dataclass(frozen=True, slots=True)
class AgentProviderInfo:
    """Provider metadata of an Agent Registry record."""

    name: str | None = None
    url: str | None = None


@dataclass(frozen=True, slots=True)
class AgentRegistryMetadata:
    """Descriptive Agent metadata from the Nacos Agent Registry (admin view)."""

    display_name: str | None = None
    description: str | None = None
    icon_url: str | None = None
    provider: AgentProviderInfo | None = None


@dataclass(frozen=True, slots=True)
class AgentCardRecord:
    """Published Agent Registry record backing one A2A Agent Card."""

    metadata: AgentRegistryMetadata
    native_descriptor: JsonValue


class AgentCardSource(Protocol):
    """Reads the published Agent Registry record for serving an A2A Agent Card."""

    async def get_agent_card_record(self, agent_id: AgentId) -> AgentCardRecord | None:
        """Return the latest a2a Agent Registry record, or None when unavailable."""
        ...


class ConfigurationSource(Protocol):
    """Reads configuration, Prompts and Skills from the external configuration source.

    Methods raise ConfigurationUnavailableError when the source is unreachable or unusable.
    """

    async def check_available(self) -> bool:
        """Return True when the configuration source is reachable and usable."""
        ...

    async def get_config(self, data_id: str) -> ConfigDocument | None:
        """Return a configuration entry, or None when it does not exist."""
        ...

    async def get_prompt(
        self, prompt_key: str, *, version: str | None = None, label: str | None = None
    ) -> PromptDocument | None:
        """Return a published Prompt version, or None when it does not exist."""
        ...

    async def get_skill(
        self, skill_name: str, *, version: str | None = None, label: str | None = None
    ) -> SkillDocument | None:
        """Return a published Skill package, or None when it does not exist."""
        ...


class Clock(Protocol):
    """Source of the current time."""

    def now(self) -> datetime:
        """Return the current timezone-aware UTC timestamp."""
        ...


class IdGenerator(Protocol):
    """Generator of unique identifiers for Runs and HITL requests."""

    def new_id(self) -> str:
        """Return a new unique identifier."""
        ...


class RunUsageObserver(Protocol):
    """Receives incremental usage updates from a running agent loop."""

    async def record(self, usage: RunUsage) -> None:
        """Persist or forward cumulative usage observed during the Run."""
        ...


@dataclass(frozen=True, slots=True)
class AgentTask:
    """Task handed to the runner for one Run with its snapshotted instructions, schema and tools."""

    run_id: RunId
    idempotency_key: IdempotencyKey
    input: str
    budget: RunBudget
    agent_id: AgentId
    instructions: str
    output_schema: dict[str, JsonValue]
    model: ModelConfig
    tool_selection: ToolSelection = field(default_factory=ToolSelection)
    required_servers: tuple[str, ...] = ()
    wall_clock_elapsed_s: float = 0.0
    usage_observer: RunUsageObserver | None = None


@dataclass(frozen=True, slots=True)
class AgentOutcome:
    """Successful validated JSON result of the agent run."""

    output: dict[str, JsonValue]
    message_history: JsonValue
    usage: RunUsage


@dataclass(frozen=True, slots=True)
class DeferredApproval:
    """One write Tool call deferred by Pydantic AI for human Approval."""

    tool_call_id: str
    tool_name: str
    args: JsonValue


@dataclass(frozen=True, slots=True)
class DeferredCall:
    """One external/question Tool call deferred by Pydantic AI for a human or runtime answer."""

    tool_call_id: str
    tool_name: str
    args: JsonValue


@dataclass(frozen=True, slots=True)
class DeferredDecision:
    """One recorded human decision for a deferred approval Tool call."""

    tool_call_id: str
    approved: bool
    comment: str | None = None
    decided_by: str | None = None


@dataclass(frozen=True, slots=True)
class DeferredCallDecision:
    """One recorded human answer for a deferred external/question Tool call."""

    tool_call_id: str
    result: JsonValue
    decided_by: str | None = None


@dataclass(frozen=True, slots=True)
class AgentResume:
    """Persisted conversation state and human decisions needed to resume a paused Run."""

    conversation: JsonValue | None
    message_history: JsonValue
    decisions: tuple[DeferredDecision, ...] = ()
    call_decisions: tuple[DeferredCallDecision, ...] = ()


@dataclass(frozen=True, slots=True)
class AgentBudgetExceededOutcome:
    """Result of an agent loop stopped deterministically by a Run budget limit."""

    limit: BudgetLimit
    output: dict[str, JsonValue] | None
    error: RunError
    message_history: JsonValue
    usage: RunUsage


@dataclass(frozen=True, slots=True)
class AgentPausedOutcome:
    """Paused result of the agent run awaiting human Approval or deferred Tool answers."""

    approvals: tuple[DeferredApproval, ...]
    message_history: JsonValue
    conversation: JsonValue
    usage: RunUsage
    calls: tuple[DeferredCall, ...] = ()


type AgentResult = AgentOutcome | AgentPausedOutcome | AgentBudgetExceededOutcome


class AgentRunner(Protocol):
    """Executes the agent loop for one Run and returns a report or a HITL pause."""

    async def run(self, task: AgentTask) -> AgentResult:
        """Run the agent; raise AgentExecutionError for confirmed failures."""
        ...

    async def resume(self, task: AgentTask, resume: AgentResume) -> AgentResult:
        """Resume a paused Run from its stored conversation and HITL decisions."""
        ...


@dataclass(frozen=True, slots=True)
class A2ADelegationResult:
    """Protocol-neutral outcome of one outbound A2A SendMessage delegation."""

    task_id: str
    state: A2ATaskState
    output: dict[str, JsonValue] | None
    error_code: str | None = None
    error_message: str | None = None


class A2ADelegationClient(Protocol):
    """Outbound A2A client port: resolves a card URL and sends one blocking message."""

    async def send_message(
        self,
        *,
        agent_card_url: str,
        message_id: str,
        text: str,
        metadata: Mapping[str, str],
    ) -> A2ADelegationResult:
        """Send a blocking A2A message and return the resulting Task state/output."""
        ...


class WriteVerifier(Protocol):
    """Read-back verifier used by ToolGate before retrying after an expired Lease."""

    async def verify(
        self,
        *,
        run_id: RunId,
        tool_name: str,
        verifier: str | None,
        args: Mapping[str, object],
    ) -> VerificationResult:
        """Classify whether a previously claimed write already applied (applied/not/unknown)."""
        ...


class RunRepository(Protocol):
    """Persistence port for Runs."""

    async def create_if_absent(self, draft: RunDraft) -> tuple[Run, bool]:
        """Insert a queued Run unless its idempotency key exists; return (Run, created)."""
        ...

    async def get(self, run_id: RunId) -> Run | None:
        """Fetch a Run by id, or None when it does not exist."""
        ...

    async def get_status(self, run_id: RunId) -> RunStatus | None:
        """Fetch only the current status of a Run, or None when it does not exist."""
        ...

    async def cancel_run(
        self,
        run_id: RunId,
        *,
        cancelled_at: datetime,
        audit_event: AuditEventDraft,
    ) -> Run | None:
        """Atomically cancel a queued/running/waiting_hitl Run.

        Closes pending HITL requests of the Run as cancelled, releases claimed Ledger
        Lease(s) of the Run, and appends the run.cancelled Audit event in one transaction.
        Returns the cancelled Run, or None when the Run is absent or already terminal.
        """
        ...

    async def get_by_idempotency_key(
        self, *, agent_id: AgentId, idempotency_key: IdempotencyKey
    ) -> Run | None:
        """Fetch a Run by its (agent_id, idempotency_key) business key, or None."""
        ...

    async def claim_next_queued(self, *, agent_id: AgentId) -> Run | None:
        """Atomically move the oldest queued Run of one agent to running and return it."""
        ...

    async def claim_next_resumable(self, *, agent_id: AgentId, now: datetime) -> Run | None:
        """Atomically move the oldest waiting_hitl Run with decided HITL requests to running."""
        ...

    async def recover_interrupted_runs(self, *, agent_id: AgentId, updated_at: datetime) -> None:
        """Recover Runs left running by a crash: resumed -> waiting_hitl, initial -> queued."""
        ...

    async def list_waiting_hitl_with_expired_hitl(self) -> list[Run]:
        """Return waiting_hitl Runs that have an expired HITL request needing recovery."""
        ...

    async def update_usage(self, run_id: RunId, *, usage: RunUsage, updated_at: datetime) -> None:
        """Persist incremental usage of a running Run for live observability."""
        ...

    async def pause_for_hitl(
        self,
        run_id: RunId,
        *,
        conversation: JsonValue,
        message_history: JsonValue,
        usage: RunUsage,
        updated_at: datetime,
    ) -> None:
        """Move a running Run to waiting_hitl with its deferred conversation."""
        ...

    async def fail_waiting_hitl(
        self,
        run_id: RunId,
        *,
        error: RunError,
        finished_at: datetime,
    ) -> Run | None:
        """Mark a waiting_hitl Run failed (for example on HITL TTL expiry)."""
        ...

    async def resolve_rejected_verification(
        self,
        hitl_id: HitlRequestId,
        *,
        response: JsonValue,
        decided_by: str | None,
        resolved_at: datetime,
        now: datetime,
        error: RunError,
        finished_at: datetime,
    ) -> HitlRequest | None:
        """Atomically resolve a pending verification as rejected and fail its waiting Run.

        Doing both state changes in one transaction guarantees a worker can never claim the
        Run between the HITL commit and the Run failure.
        """
        ...

    async def release_resumed(self, run_id: RunId, *, updated_at: datetime) -> None:
        """Return a resumed running Run to waiting_hitl (graceful worker shutdown)."""
        ...

    async def complete(
        self,
        run_id: RunId,
        *,
        output: dict[str, JsonValue],
        message_history: JsonValue,
        usage: RunUsage,
        finished_at: datetime,
    ) -> None:
        """Mark a running Run completed with its JSON object output, history and usage."""
        ...

    async def fail(
        self,
        run_id: RunId,
        *,
        error: RunError,
        message_history: JsonValue,
        usage: RunUsage,
        finished_at: datetime,
    ) -> None:
        """Mark a running Run failed with an error, history and usage."""
        ...

    async def budget_exceeded(
        self,
        run_id: RunId,
        *,
        output: dict[str, JsonValue] | None,
        error: RunError,
        message_history: JsonValue,
        usage: RunUsage,
        finished_at: datetime,
        audit_event: AuditEventDraft,
    ) -> None:
        """Atomically mark a running Run budget_exceeded and append its budget.exceeded audit.

        Both the terminal Run transition and the Audit event must commit together so an audit
        failure never leaves a terminal Run whose budget.exceeded event was lost.
        """
        ...

    async def requeue(self, run_id: RunId, *, updated_at: datetime) -> None:
        """Return a running Run to the queue (graceful worker shutdown)."""
        ...


class AuditRepository(Protocol):
    """Append-only persistence port for Audit events."""

    async def append(self, draft: AuditEventDraft) -> AuditEvent:
        """Append one Audit event and return the stored row."""
        ...

    async def list_for_run(self, run_id: RunId) -> list[AuditEvent]:
        """Return the audit chain of a Run ordered by append order."""
        ...


class HitlRepository(Protocol):
    """Persistence port for durable HITL requests."""

    async def create_if_absent(self, draft: HitlDraft) -> tuple[HitlRequest, bool]:
        """Insert a pending HITL request unless (run, kind, tool_call_id) exists."""
        ...

    async def get(self, hitl_id: HitlRequestId) -> HitlRequest | None:
        """Fetch one HITL request by id, or None when absent."""
        ...

    async def list_by_status(self, status: HitlStatus) -> list[HitlRequest]:
        """Return HITL requests with the given status, oldest first."""
        ...

    async def list_by_run(self, run_id: RunId) -> list[HitlRequest]:
        """Return every HITL request of a Run, oldest first."""
        ...

    async def resolve_if_pending(
        self,
        hitl_id: HitlRequestId,
        *,
        response: JsonValue,
        decided_by: str | None,
        resolved_at: datetime,
        now: datetime,
    ) -> HitlRequest | None:
        """Atomically resolve a pending, non-expired HITL request, or return None."""
        ...

    async def expire_if_pending(
        self, hitl_id: HitlRequestId, *, now: datetime
    ) -> HitlRequest | None:
        """Atomically expire one pending HITL request whose TTL elapsed, or return None."""
        ...

    async def expire_due(self, *, now: datetime) -> list[HitlRequest]:
        """Atomically expire every pending HITL request whose TTL elapsed, oldest first."""
        ...


class LedgerRepository(Protocol):
    """Persistence port for the Ledger with atomic claim, takeover and Lease ownership."""

    async def insert_claim(self, draft: LedgerDraft) -> LedgerEntry | None:
        """Atomically insert a claimed row, or return None when the key already exists."""
        ...

    async def get(self, idempotency_key: LedgerKey) -> LedgerEntry | None:
        """Fetch one Ledger row by its idempotency key, or None when absent."""
        ...

    async def takeover(
        self,
        *,
        idempotency_key: LedgerKey,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        args_hash: ArgsHash,
        owner_id: LeaseOwnerId,
        now: datetime,
        lease_expires_at: datetime,
    ) -> LedgerEntry | None:
        """Atomically take over an expired claimed Lease, incrementing attempt, or return None."""
        ...

    async def heartbeat(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        lease_expires_at: datetime,
    ) -> LedgerEntry | None:
        """Extend the Lease of a claimed row only when owner_id matches, or return None."""
        ...

    async def release_lease(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        released_at: datetime,
    ) -> LedgerEntry | None:
        """Release a claimed Lease owned by owner_id, expiring it at released_at."""
        ...

    async def complete(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        result: JsonValue,
        completed_at: datetime,
    ) -> LedgerEntry | None:
        """Mark a claimed row completed only for its owner and store the result."""
        ...

    async def fail(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        error: JsonValue,
        completed_at: datetime,
    ) -> LedgerEntry | None:
        """Mark a claimed row failed only for its owner and store the error."""
        ...

    async def mark_uncertain(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        error: JsonValue,
        completed_at: datetime,
    ) -> LedgerEntry | None:
        """Mark a claimed row uncertain only for its owner and store the error."""
        ...
