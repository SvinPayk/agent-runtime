"""Application delegation service: resolve Nacos Agent Profiles and delegate via A2A."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass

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
from agent_runtime.domain.runs import RunId


@dataclass(frozen=True, slots=True)
class DelegationTarget:
    """One resolved delegation target: Agent Profile id and reachable Agent Card URL."""

    agent_id: AgentId
    card_url: str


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
        if idempotency_key is None:
            return _error_result(
                agent_id=str(target_agent),
                code="invalid_idempotency_key",
                message="idempotency_key is required for delegation",
            )
        try:
            caller_key = validate_delegation_idempotency_key(idempotency_key)
        except ValueError as exc:
            return _error_result(
                agent_id=str(target_agent),
                code="invalid_idempotency_key",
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
            return _error_result(
                agent_id=str(target_agent), code="a2a_unavailable", message=str(exc)
            )
        except A2ADelegationProtocolError as exc:
            return _error_result(
                agent_id=str(target_agent), code="a2a_protocol_error", message=str(exc)
            )
        return _result_json(target_agent, result)


def _result_envelope(
    *,
    ok: bool,
    agent_id: str | None,
    task_id: str | None = None,
    status: str | None = None,
) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {"ok": ok}
    if agent_id is not None:
        result["agent_id"] = agent_id
    if task_id is not None:
        result["task_id"] = task_id
        result["child_run_id"] = task_id
    if status is not None:
        result["status"] = status
    return result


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
    result = _result_envelope(ok=False, agent_id=agent_id, task_id=task_id, status=status)
    result["error"] = error
    return result


def _result_json(
    target_agent: AgentId, delegation_result: A2ADelegationResult
) -> dict[str, JsonValue]:
    status = a2a_state_to_run_status(delegation_result.state).value
    if delegation_result.state is A2ATaskState.COMPLETED:
        if delegation_result.output is None:
            return _error_result(
                agent_id=str(target_agent),
                code="invalid_child_output",
                message="Delegated Run completed without a JSON object output artifact",
                task_id=delegation_result.task_id,
                status=status,
            )
        result = _result_envelope(
            ok=True,
            agent_id=str(target_agent),
            task_id=delegation_result.task_id,
            status=status,
        )
        result["output"] = delegation_result.output
        return result
    if delegation_result.state is A2ATaskState.FAILED:
        message = (
            delegation_result.error_message
            or delegation_result.error_code
            or "Delegated Run failed"
        )
        extra: dict[str, JsonValue] = {}
        if delegation_result.error_code is not None:
            extra["child_error_code"] = delegation_result.error_code
        return _error_result(
            agent_id=str(target_agent),
            code="child_failed",
            message=message,
            task_id=delegation_result.task_id,
            status=status,
            extra_error=extra,
        )
    if delegation_result.state is A2ATaskState.INPUT_REQUIRED:
        return _error_result(
            agent_id=str(target_agent),
            code="child_waiting_hitl",
            message="Delegated Run is waiting for human input (approval required).",
            task_id=delegation_result.task_id,
            status=status,
        )
    if delegation_result.state is A2ATaskState.CANCELED:
        return _error_result(
            agent_id=str(target_agent),
            code="child_cancelled",
            message="Delegated Run was cancelled",
            task_id=delegation_result.task_id,
            status=status,
        )
    return _error_result(
        agent_id=str(target_agent),
        code="child_incomplete",
        message=f"Delegated Run ended in non-outcome state {delegation_result.state.value}",
        task_id=delegation_result.task_id,
        status=status,
    )
