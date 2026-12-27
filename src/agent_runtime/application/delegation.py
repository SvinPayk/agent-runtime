"""Application delegation service: resolve Nacos Agent Profiles and delegate via A2A."""

from collections.abc import Callable, Mapping

from agent_runtime.application.agent_config import parse_agent_card_url
from agent_runtime.application.errors import (
    A2ADelegationProtocolError,
    A2ADelegationTransportError,
    AgentConfigurationError,
    ConfigurationUnavailableError,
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
)
from agent_runtime.domain.agent_config import (
    AgentId,
    InvalidAgentIdError,
    parse_agent_id,
    profile_data_id,
)
from agent_runtime.domain.json import JsonValue
from agent_runtime.domain.runs import RunId

AGENT_CARD_WELL_KNOWN_PATH = "/.well-known/agent-card.json"


class DelegationTarget:
    """One resolved delegation target: Agent Profile id and reachable Agent Card URL."""

    __slots__ = ("_agent_id", "_card_url")

    def __init__(self, *, agent_id: AgentId, card_url: str) -> None:
        self._agent_id = agent_id
        self._card_url = card_url

    @property
    def agent_id(self) -> AgentId:
        return self._agent_id

    @property
    def card_url(self) -> str:
        return self._card_url

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, DelegationTarget):
            return NotImplemented
        return self._agent_id == other._agent_id and self._card_url == other._card_url

    def __repr__(self) -> str:
        return f"DelegationTarget(agent_id={self._agent_id!r}, card_url={self._card_url!r})"


class DelegationTargetResolver:
    """Resolves target agents from Nacos Agent Profile configs without hardcoded addresses.

    The presence of ``agent.profile.<agent_id>`` in Nacos Config Center is the registry check.
    External agents declare an absolute ``agent_card_url``; local agents get an internal compose
    Agent Card URL computed from the agent id and configured A2A port.
    """

    def __init__(
        self,
        source: ConfigurationSource,
        *,
        a2a_port: int = 8001,
        card_url_builder: Callable[[AgentId], str] | None = None,
    ) -> None:
        self._source = source
        self._a2a_port = a2a_port
        self._card_url_builder = card_url_builder or self._default_card_url

    def _default_card_url(self, agent_id: AgentId) -> str:
        return f"http://agent-{agent_id}:{self._a2a_port}{AGENT_CARD_WELL_KNOWN_PATH}"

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
        self, *, parent_run_id: RunId, agent_id: str, task: str
    ) -> dict[str, JsonValue]:
        """Delegate a task to one target agent and return a structured Tool result."""
        try:
            target_agent = parse_agent_id(agent_id)
        except InvalidAgentIdError as exc:
            return _error_result(
                agent_id=agent_id,
                code="invalid_agent_id",
                message=str(exc),
            )
        try:
            normalized_task = normalize_delegation_task(task)
        except ValueError as exc:
            return _error_result(
                agent_id=str(target_agent),
                code="invalid_task",
                message=str(exc),
            )
        try:
            target = await self._resolver.resolve(target_agent)
        except ConfigurationUnavailableError as exc:
            return _error_result(
                agent_id=str(target_agent), code="nacos_unavailable", message=exc.message
            )
        except AgentConfigurationError as exc:
            return _error_result(agent_id=str(target_agent), code=exc.code, message=exc.message)

        key = derive_delegation_key(
            parent_run_id=parent_run_id, agent_id=target_agent, task=normalized_task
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
            return _error_result(
                agent_id=str(target_agent), code="a2a_unavailable", message=str(exc)
            )
        except A2ADelegationProtocolError as exc:
            return _error_result(
                agent_id=str(target_agent), code="a2a_protocol_error", message=str(exc)
            )
        return _result_json(target_agent, result)


def _error_result(
    *,
    agent_id: str | None,
    code: str,
    message: str,
    task_id: str | None = None,
    status: str | None = None,
    extra_error: Mapping[str, JsonValue] | None = None,
) -> dict[str, JsonValue]:
    error: dict[str, JsonValue] = {"code": code, "message": message}
    if extra_error is not None:
        error.update(extra_error)
    result: dict[str, JsonValue] = {"ok": False, "error": error}
    if agent_id is not None:
        result["agent_id"] = agent_id
    if task_id is not None:
        result["task_id"] = task_id
        result["child_run_id"] = task_id
    if status is not None:
        result["status"] = status
    return result


def _result_json(target_agent: AgentId, result: A2ADelegationResult) -> dict[str, JsonValue]:
    status = a2a_state_to_run_status(result.state).value
    if result.state is A2ATaskState.COMPLETED:
        if result.output is None:
            return _error_result(
                agent_id=str(target_agent),
                code="invalid_child_output",
                message="Delegated Run completed without a JSON object output artifact",
                task_id=result.task_id,
                status=status,
            )
        return {
            "ok": True,
            "agent_id": str(target_agent),
            "task_id": result.task_id,
            "child_run_id": result.task_id,
            "status": status,
            "output": result.output,
        }
    if result.state is A2ATaskState.FAILED:
        message = result.error_message or result.error_code or "Delegated Run failed"
        extra: dict[str, JsonValue] = {}
        if result.error_code is not None:
            extra["child_error_code"] = result.error_code
        return _error_result(
            agent_id=str(target_agent),
            code="child_failed",
            message=message,
            task_id=result.task_id,
            status=status,
            extra_error=extra,
        )
    if result.state is A2ATaskState.INPUT_REQUIRED:
        return _error_result(
            agent_id=str(target_agent),
            code="child_waiting_hitl",
            message="Delegated Run is waiting for human input (approval required).",
            task_id=result.task_id,
            status=status,
        )
    if result.state is A2ATaskState.CANCELED:
        return _error_result(
            agent_id=str(target_agent),
            code="child_cancelled",
            message="Delegated Run was cancelled",
            task_id=result.task_id,
            status=status,
        )
    return _error_result(
        agent_id=str(target_agent),
        code="child_incomplete",
        message=f"Delegated Run ended in non-outcome state {result.state.value}",
        task_id=result.task_id,
        status=status,
    )
