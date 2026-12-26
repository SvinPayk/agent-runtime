"""Application-layer errors raised by services and adapters across ports."""

from agent_runtime.domain.runs import RunId


class RunNotFoundError(LookupError):
    """Raised when a Run with the requested id does not exist."""

    def __init__(self, run_id: RunId) -> None:
        super().__init__(f"Run {run_id} was not found")
        self.run_id = run_id


class RunStateConflictError(RuntimeError):
    """Raised when a repository update does not match the expected Run state."""


class HitlStateConflictError(RuntimeError):
    """Raised when a HITL repository update does not match the expected request state."""


class AgentExecutionError(RuntimeError):
    """Confirmed failure of the agent run, safe to expose through the API."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
