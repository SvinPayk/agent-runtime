"""Application delegation service: resolve Nacos Agent Profiles and delegate via A2A."""

from collections.abc import Callable
from dataclasses import dataclass

from agent_runtime.application.agent_config import parse_agent_card_url
from agent_runtime.application.errors import (
    CHILD_WAITING_HITL_MESSAGE,
    A2ADelegationProtocolError,
    A2ADelegationTransportError,
    AgentConfigurationError,
    ConfigurationUnavailableError,
    DelegationErrorCode,
    DelegationHitlPendingError,
)
from agent_runtime.application.ports import (
    A2ADelegationClient,
    A2ADelegationResult,
    ConfigurationSource,
)
from agent_runtime.domain.a2a import (
    A2ATaskState,
    a2a_state_to_run_status,
    derive_delegation_key,
    normalize_delegation_task,
    validate_delegation_idempotency_key,
)
from agent_runtime.domain.agent_config import (
    DEFAULT_LOCAL_AGENT_CARD_URL_TEMPLATE,
    AgentId,
    InvalidAgentIdError,
    format_local_agent_card_url,
    parse_agent_id,
    profile_data_id,
    validate_agent_card_url_template,
)
from agent_runtime.domain.json import JsonValue
from agent_runtime.domain.runs import RunId, RunStatus


@dataclass(frozen=True, slots=True)
class DelegationTarget:
    """One resolved delegation target: Agent Profile id and reachable Agent Card URL."""

    agent_id: AgentId
    card_url: str


@dataclass(frozen=True, slots=True)
class DelegationError:
    """Typed error payload of one failed delegation Tool result."""

    code: DelegationErrorCode
    message: str
    child_error_code: str | None = None


@dataclass(frozen=True, slots=True)
class DelegationOutcome:
    """Typed result of one delegation call, serializable to the Tool JSON contract."""

    ok: bool
    agent_id: str | None
    child_run_id: RunId | None = None
    status: RunStatus | None = None
    output: dict[str, JsonValue] | None = None
    error: DelegationError | None = None

    @classmethod
    def failure(
        cls,
        *,
        agent_id: str | None,
        code: DelegationErrorCode,
        message: str,
        child_run_id: RunId | None = None,
        status: RunStatus | None = None,
        child_error_code: str | None = None,
    ) -> "DelegationOutcome":
        """Build a failed outcome with a structured error for the model."""
        return cls(
            ok=False,
            agent_id=agent_id,
            child_run_id=child_run_id,
            status=status,
            error=DelegationError(
                code=code,
                message=message,
                child_error_code=child_error_code,
            ),
        )

    @property
    def is_waiting_hitl(self) -> bool:
        """Whether the child paused waiting for human input and the parent must pause."""
        return (
            not self.ok
            and self.error is not None
            and self.error.code is DelegationErrorCode.CHILD_WAITING_HITL
        )

    def hitl_pending_error(self) -> DelegationHitlPendingError | None:
        """Return the pause error for a waiting child outcome, or None for other outcomes."""
        if not self.is_waiting_hitl:
            return None
        if self.error is None or self.child_run_id is None:
            raise ValueError("child_waiting_hitl outcome requires an error and child_run_id")
        if self.agent_id is None or self.status is None:
            raise ValueError("child_waiting_hitl outcome requires agent_id and status")
        return DelegationHitlPendingError(
            agent_id=AgentId(self.agent_id),
            child_run_id=self.child_run_id,
            status=self.status,
            message=self.error.message,
        )

    def audit_details(self, *, target_agent_id: str) -> dict[str, object]:
        """Build the parent ``tool.called`` audit payload from typed outcome fields."""
        details: dict[str, object] = {
            "target_agent_id": target_agent_id,
            "delegation_ok": self.ok,
        }
        if self.child_run_id is not None:
            details["task_id"] = str(self.child_run_id)
            details["child_run_id"] = str(self.child_run_id)
        if self.status is not None:
            details["child_status"] = self.status.value
        if self.error is not None:
            details["error_code"] = self.error.code.value
        return details

    def to_json(self) -> dict[str, JsonValue]:
        """Serialize to the existing structured Tool result JSON contract."""
        result: dict[str, JsonValue] = {"ok": self.ok}
        if self.agent_id is not None:
            result["agent_id"] = self.agent_id
        if self.child_run_id is not None:
            result["task_id"] = str(self.child_run_id)
            result["child_run_id"] = str(self.child_run_id)
        if self.status is not None:
            result["status"] = self.status.value
        if self.output is not None:
            result["output"] = self.output
        if self.error is not None:
            error: dict[str, JsonValue] = {
                "code": self.error.code.value,
                "message": self.error.message,
            }
            if self.error.child_error_code is not None:
                error["child_error_code"] = self.error.child_error_code
            result["error"] = error
        return result


DELEGATION_HITL_MARKER_KEY = "delegation_hitl"


@dataclass(frozen=True, slots=True)
class DelegationHitlMarker:
    """Minimal conversation marker persisted when the parent pauses on a waiting child."""

    agent_id: AgentId
    child_run_id: RunId
    status: RunStatus
    code: DelegationErrorCode
    message: str

    @classmethod
    def from_error(cls, error: DelegationHitlPendingError) -> "DelegationHitlMarker":
        """Capture the typed pause error fields for durable parent conversation storage."""
        return cls(
            agent_id=error.agent_id,
            child_run_id=error.child_run_id,
            status=error.status,
            code=error.code,
            message=error.message,
        )

    def to_json(self) -> dict[str, JsonValue]:
        """Serialize under the stable ``delegation_hitl`` conversation key."""
        return {
            DELEGATION_HITL_MARKER_KEY: {
                "agent_id": str(self.agent_id),
                "child_run_id": str(self.child_run_id),
                "status": self.status.value,
                "code": self.code.value,
                "message": self.message,
            }
        }


class DelegationTargetResolver:
    """Resolves target agents from Nacos Agent Profile configs without hardcoded addresses.

    The presence of ``agent.profile.<agent_id>`` in Nacos Config Center is the registry check.
    External agents declare an absolute ``agent_card_url``; local agents get an Agent Card URL
    formatted from the configured template and A2A port.
    """

    def __init__(
        self,
        source: ConfigurationSource,
        *,
        a2a_port: int = 8001,
        card_url_template: str = DEFAULT_LOCAL_AGENT_CARD_URL_TEMPLATE,
        card_url_builder: Callable[[AgentId], str] | None = None,
    ) -> None:
        self._source = source
        if card_url_builder is None:
            validate_agent_card_url_template(card_url_template)
            self._card_url_builder: Callable[[AgentId], str] = lambda agent_id: (
                format_local_agent_card_url(card_url_template, agent_id=agent_id, a2a_port=a2a_port)
            )
        else:
            self._card_url_builder = card_url_builder

    async def resolve(self, agent_id: AgentId) -> DelegationTarget:
        """Resolve one target Agent Profile into its Agent Card URL."""
        if not await self._source.check_available():
            raise ConfigurationUnavailableError()
        data_id = profile_data_id(agent_id)
        document = await self._source.get_config(data_id)
        if document is None:
            raise AgentConfigurationError(
                "agent_not_found",
                f"Agent Profile config '{data_id}' was not found in Nacos",
            )
        external_url = parse_agent_card_url(document.content, data_id=data_id)
        card_url = external_url or self._card_url_builder(agent_id)
        return DelegationTarget(agent_id=agent_id, card_url=card_url)


class DelegationService:
    """Application service behind the runtime ``delegate_to_agent`` Tool."""

    def __init__(
        self,
        *,
        resolver: DelegationTargetResolver,
        client: A2ADelegationClient,
    ) -> None:
        self._resolver = resolver
        self._client = client

    async def delegate(
        self,
        *,
        parent_run_id: RunId,
        agent_id: str,
        task: str,
        idempotency_key: str | None = None,
    ) -> DelegationOutcome:
        """Delegate a task to one target agent and return a typed Tool outcome."""
        try:
            target_agent = parse_agent_id(agent_id)
        except InvalidAgentIdError as exc:
            return DelegationOutcome.failure(
                agent_id=agent_id,
                code=DelegationErrorCode.INVALID_AGENT_ID,
                message=str(exc),
            )
        try:
            normalized_task = normalize_delegation_task(task)
        except ValueError as exc:
            return DelegationOutcome.failure(
                agent_id=str(target_agent),
                code=DelegationErrorCode.INVALID_TASK,
                message=str(exc),
            )
        if idempotency_key is None:
            return DelegationOutcome.failure(
                agent_id=str(target_agent),
                code=DelegationErrorCode.INVALID_IDEMPOTENCY_KEY,
                message="idempotency_key is required for delegation",
            )
        try:
            caller_key = validate_delegation_idempotency_key(idempotency_key)
        except ValueError as exc:
            return DelegationOutcome.failure(
                agent_id=str(target_agent),
                code=DelegationErrorCode.INVALID_IDEMPOTENCY_KEY,
                message=str(exc),
            )
        try:
            target = await self._resolver.resolve(target_agent)
        except ConfigurationUnavailableError as exc:
            return DelegationOutcome.failure(
                agent_id=str(target_agent),
                code=DelegationErrorCode.NACOS_UNAVAILABLE,
                message=exc.message,
            )
        except AgentConfigurationError as exc:
            return DelegationOutcome.failure(
                agent_id=str(target_agent),
                code=DelegationErrorCode(exc.code),
                message=exc.message,
            )

        key = derive_delegation_key(
            parent_run_id=parent_run_id, agent_id=target_agent, idempotency_key=caller_key
        )
        try:
            result = await self._client.send_message(
                agent_card_url=target.card_url,
                message_id=str(key),
                text=normalized_task,
                metadata={
                    "idempotency_key": str(key),
                    "parent_run_id": str(parent_run_id),
                },
            )
        except A2ADelegationTransportError as exc:
            return DelegationOutcome.failure(
                agent_id=str(target_agent),
                code=DelegationErrorCode.A2A_UNAVAILABLE,
                message=str(exc),
            )
        except A2ADelegationProtocolError as exc:
            return DelegationOutcome.failure(
                agent_id=str(target_agent),
                code=DelegationErrorCode.A2A_PROTOCOL_ERROR,
                message=str(exc),
            )
        return _outcome_from_a2a_result(target_agent, result)


def _outcome_from_a2a_result(
    target_agent: AgentId, delegation_result: A2ADelegationResult
) -> DelegationOutcome:
    status = a2a_state_to_run_status(delegation_result.state)
    child_run_id = RunId(delegation_result.task_id)
    if delegation_result.state is A2ATaskState.COMPLETED:
        if delegation_result.output is None:
            return DelegationOutcome.failure(
                agent_id=str(target_agent),
                code=DelegationErrorCode.INVALID_CHILD_OUTPUT,
                message="Delegated Run completed without a JSON object output artifact",
                child_run_id=child_run_id,
                status=status,
            )
        return DelegationOutcome(
            ok=True,
            agent_id=str(target_agent),
            child_run_id=child_run_id,
            status=status,
            output=delegation_result.output,
        )
    if delegation_result.state is A2ATaskState.FAILED:
        message = (
            delegation_result.error_message
            or delegation_result.error_code
            or "Delegated Run failed"
        )
        return DelegationOutcome.failure(
            agent_id=str(target_agent),
            code=DelegationErrorCode.CHILD_FAILED,
            message=message,
            child_run_id=child_run_id,
            status=status,
            child_error_code=delegation_result.error_code,
        )
    if delegation_result.state is A2ATaskState.INPUT_REQUIRED:
        return DelegationOutcome.failure(
            agent_id=str(target_agent),
            code=DelegationErrorCode.CHILD_WAITING_HITL,
            message=CHILD_WAITING_HITL_MESSAGE,
            child_run_id=child_run_id,
            status=status,
        )
    if delegation_result.state is A2ATaskState.CANCELED:
        return DelegationOutcome.failure(
            agent_id=str(target_agent),
            code=DelegationErrorCode.CHILD_CANCELLED,
            message="Delegated Run was cancelled",
            child_run_id=child_run_id,
            status=status,
        )
    return DelegationOutcome.failure(
        agent_id=str(target_agent),
        code=DelegationErrorCode.CHILD_INCOMPLETE,
        message=f"Delegated Run ended in non-outcome state {delegation_result.state.value}",
        child_run_id=child_run_id,
        status=status,
    )
