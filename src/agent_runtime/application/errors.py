"""Application-layer errors raised by services and adapters across ports."""

from agent_runtime.domain.json import JsonValue
from agent_runtime.domain.runs import RunId, RunUsage


class RunNotFoundError(LookupError):
    """Raised when a Run with the requested id does not exist."""

    def __init__(self, run_id: RunId) -> None:
        super().__init__(f"Run {run_id} was not found")
        self.run_id = run_id


class RunStateConflictError(RuntimeError):
    """Raised when a repository update does not match the expected Run state."""


class HitlStateConflictError(RuntimeError):
    """Raised when a HITL repository update does not match the expected request state."""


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


class DelegationHitlPendingError(RuntimeError):
    """Raised when a delegated child Run paused in waiting_hitl/input-required.

    The parent Run must not finalize as successful and must not bypass the child's
    human Approval; the runtime catches this to pause the parent Run instead of
    returning a Tool result to the model.
    """

    code = "child_waiting_hitl"

    def __init__(
        self,
        *,
        agent_id: str,
        task_id: str | None,
        status: str = "waiting_hitl",
        message: str | None = None,
    ) -> None:
        self.agent_id = agent_id
        self.task_id = task_id
        self.child_run_id = task_id
        self.status = status
        self.message = message or "Delegated Run is waiting for human input (approval required)."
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
