"""Application-layer errors raised by services and adapters across ports."""

from enum import StrEnum

from agent_runtime.domain.agent_config import AgentId
from agent_runtime.domain.budgets import RunUsage
from agent_runtime.domain.hitl import HitlKind, HitlRequestId
from agent_runtime.domain.json import JsonValue
from agent_runtime.domain.ledger import LedgerKey
from agent_runtime.domain.runs import RunId, RunStatus


class RunNotFoundError(LookupError):
    """Raised when a Run with the requested id does not exist."""

    def __init__(self, run_id: RunId) -> None:
        super().__init__(f"Run {run_id} was not found")
        self.run_id = run_id


class RunNotCancellableError(RuntimeError):
    """Raised when a Run cannot be cancelled in its current lifecycle status."""

    def __init__(self, run_id: RunId, status: RunStatus) -> None:
        super().__init__(f"Run {run_id} cannot be cancelled in status {status.value!r}")
        self.run_id = run_id
        self.status = status


class RunStateConflictError(RuntimeError):
    """Raised when a repository update does not match the expected Run state."""


class HitlStateConflictError(RuntimeError):
    """Raised when a HITL repository update does not match the expected request state."""


class HitlNotFoundError(LookupError):
    """Raised when a HITL request with the requested id does not exist."""

    def __init__(self, hitl_id: HitlRequestId) -> None:
        super().__init__(f"HITL request {hitl_id} was not found")
        self.hitl_id = hitl_id


class HitlConflictError(RuntimeError):
    """Raised when a human decision conflicts with the current HITL request state."""

    def __init__(self, message: str = "HITL request is already resolved") -> None:
        super().__init__(message)
        self.message = message


class HitlExpiredError(HitlConflictError):
    """Raised when a decision targets a HITL request whose TTL has elapsed."""

    def __init__(self, hitl_id: HitlRequestId) -> None:
        super().__init__(f"HITL request {hitl_id} has expired")
        self.hitl_id = hitl_id


class HitlUnsupportedKindError(ValueError):
    """Raised when a HITL request kind cannot be resolved through the requested decision."""

    def __init__(self, hitl_id: HitlRequestId, kind: HitlKind) -> None:
        super().__init__(
            f"HITL request {hitl_id} of kind {kind.value!r} cannot be resolved with this decision"
        )
        self.hitl_id = hitl_id
        self.kind = kind


class HitlInvalidResolutionError(ValueError):
    """Raised when a resolution body does not match the HITL request kind or constraints."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ConfirmedToolFailure(RuntimeError):
    """Confirmed Tool failure reported by an adapter (the side effect did not apply).

    Ambiguous failures (for example transport timeouts) must escape as their original exception
    type instead, so the Ledger never records them as terminal ``failed``.
    """

    def __init__(self, *, error_type: str) -> None:
        super().__init__("Tool execution failed")
        self.error_type = error_type


class LedgerLeaseConflictError(RuntimeError):
    """Raised when a Ledger mutation is attempted without the current Lease."""


class LedgerStateConflictError(RuntimeError):
    """Raised when an atomic Ledger operation resolves to an inconsistent state."""


class LedgerUncertainError(RuntimeError):
    """Raised when a write Tool outcome is uncertain and escalated to human verification.

    The Runner turns this into a paused Run in ``waiting_hitl``; it must never be treated as
    a confirmed Tool error (``failed``) or an internal Run failure.
    """

    def __init__(
        self,
        *,
        tool_name: str,
        idempotency_key: LedgerKey,
        error_code: str,
        hitl_request_id: HitlRequestId | None = None,
        message: str | None = None,
    ) -> None:
        self.tool_name = tool_name
        self.idempotency_key = idempotency_key
        self.error_code = error_code
        self.hitl_request_id = hitl_request_id
        self.message = message or (
            f"Tool {tool_name!r} outcome is uncertain ({error_code}); "
            "human verification is required before any retry."
        )
        super().__init__(self.message)


class ConfigurationUnavailableError(RuntimeError):
    """Raised when new Runs cannot start because the configuration source is unavailable."""

    code = "nacos_unavailable"
    default_message = "Nacos configuration source is unavailable"

    def __init__(self, message: str | None = None) -> None:
        self.message = message or self.default_message
        super().__init__(self.message)


class AgentConfigurationError(RuntimeError):
    """Structured error for a missing or invalid external agent configuration."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class AgentExecutionError(RuntimeError):
    """Confirmed failure of the agent run, safe to expose through the API."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        message_history: JsonValue | None = None,
        usage: RunUsage | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.message_history = message_history
        self.usage = usage


class DelegationErrorCode(StrEnum):
    """Stable machine-readable codes of a structured delegation Tool result."""

    INVALID_AGENT_ID = "invalid_agent_id"
    INVALID_TASK = "invalid_task"
    INVALID_IDEMPOTENCY_KEY = "invalid_idempotency_key"
    AGENT_NOT_FOUND = "agent_not_found"
    AGENT_CONFIG_INVALID = "agent_config_invalid"
    NACOS_UNAVAILABLE = "nacos_unavailable"
    A2A_UNAVAILABLE = "a2a_unavailable"
    A2A_PROTOCOL_ERROR = "a2a_protocol_error"
    DELEGATION_UNAVAILABLE = "delegation_unavailable"
    CHILD_FAILED = "child_failed"
    CHILD_WAITING_HITL = "child_waiting_hitl"
    CHILD_CANCELLED = "child_cancelled"
    CHILD_INCOMPLETE = "child_incomplete"
    INVALID_CHILD_OUTPUT = "invalid_child_output"


CHILD_WAITING_HITL_MESSAGE = "Delegated Run is waiting for human input (approval required)."


class DelegationHitlPendingError(RuntimeError):
    """Raised when a delegated child Run paused in waiting_hitl/input-required.

    The parent Run must not finalize as successful and must not bypass the child's
    human Approval; the runtime catches this to pause the parent Run instead of
    returning a Tool result to the model.
    """

    code: DelegationErrorCode = DelegationErrorCode.CHILD_WAITING_HITL

    def __init__(
        self,
        *,
        agent_id: AgentId,
        child_run_id: RunId,
        status: RunStatus = RunStatus.WAITING_HITL,
        message: str | None = None,
    ) -> None:
        self.agent_id = agent_id
        self.child_run_id = child_run_id
        self.status = status
        self.message = message or CHILD_WAITING_HITL_MESSAGE
        super().__init__(self.message)


class A2ADelegationTransportError(RuntimeError):
    """Raised when the target A2A endpoint or Agent Card cannot be reached."""


class A2ADelegationProtocolError(RuntimeError):
    """Raised when the target A2A endpoint returns an invalid card or protocol response."""


class PolicyViolationError(RuntimeError):
    """Raised when runtime code asks for an action Policy does not allow."""

    def __init__(self, *, tool_name: str, decision: str) -> None:
        super().__init__(f"Tool {tool_name!r} has policy decision {decision!r}")
        self.tool_name = tool_name
        self.decision = decision
