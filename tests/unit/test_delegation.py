"""Delegation target resolution, deterministic keys and Tool result shaping."""

from collections.abc import Mapping

import pytest
from tests.support.fakes import FakeConfigSource
from tests.support.fixtures import MINIMAL_OUTPUT_SCHEMA, build_profile_yaml

from agent_runtime.application.delegation import DelegationService, DelegationTargetResolver
from agent_runtime.application.errors import (
    A2ADelegationProtocolError,
    A2ADelegationTransportError,
    AgentConfigurationError,
    ConfigurationUnavailableError,
)
from agent_runtime.application.ports import A2ADelegationResult
from agent_runtime.domain.a2a import A2ATaskState, derive_delegation_key
from agent_runtime.domain.agent_config import AgentId
from agent_runtime.domain.runs import RunId

PARENT_RUN_ID = RunId("00000000-0000-4000-8000-0000000000aa")


def _profile_config(agent_id: str, *, agent_card_url: str | None = None) -> str:
    return build_profile_yaml(
        agent_id=agent_id,
        prompt={"key": "minimal-base", "label": "latest"},
        output_schema=MINIMAL_OUTPUT_SCHEMA,
        agent_card_url=agent_card_url,
    )


def _source_with_profile(
    agent_id: str = "minimal", *, agent_card_url: str | None = None
) -> FakeConfigSource:
    source = FakeConfigSource()
    from agent_runtime.application.ports import ConfigDocument

    source.configs[f"agent.profile.{agent_id}"] = ConfigDocument(
        data_id=f"agent.profile.{agent_id}",
        group="DEFAULT_GROUP",
        namespace="public",
        content=_profile_config(agent_id, agent_card_url=agent_card_url),
        config_type="yaml",
    )
    return source


class FakeA2AClient:
    def __init__(
        self,
        *,
        result: A2ADelegationResult | None = None,
        error: Exception | None = None,
    ) -> None:
        self.result = result
        self.error = error
        self.calls: list[dict[str, object]] = []

    async def send_message(
        self,
        *,
        agent_card_url: str,
        message_id: str,
        text: str,
        metadata: Mapping[str, str],
    ) -> A2ADelegationResult:
        self.calls.append(
            {
                "agent_card_url": agent_card_url,
                "message_id": message_id,
                "text": text,
                "metadata": dict(metadata),
            }
        )
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


def _service(
    *,
    source: FakeConfigSource | None = None,
    client: FakeA2AClient,
    a2a_port: int = 8123,
) -> DelegationService:
    resolver = DelegationTargetResolver(source or _source_with_profile(), a2a_port=a2a_port)
    return DelegationService(resolver=resolver, client=client)


def test_derive_delegation_key_is_deterministic_after_task_normalization() -> None:
    first = derive_delegation_key(
        parent_run_id=PARENT_RUN_ID, agent_id=AgentId("minimal"), task="  Answer   this  "
    )
    same = derive_delegation_key(
        parent_run_id=PARENT_RUN_ID, agent_id=AgentId("minimal"), task="Answer this"
    )
    other_task = derive_delegation_key(
        parent_run_id=PARENT_RUN_ID, agent_id=AgentId("minimal"), task="Answer that"
    )
    other_agent = derive_delegation_key(
        parent_run_id=PARENT_RUN_ID, agent_id=AgentId("default"), task="Answer this"
    )
    other_parent = derive_delegation_key(
        parent_run_id=RunId("00000000-0000-4000-8000-0000000000bb"),
        agent_id=AgentId("minimal"),
        task="Answer this",
    )

    assert first == same
    assert first.startswith("delegate-")
    assert len(first) <= 128
    assert len({first, other_task, other_agent, other_parent}) == 4


async def test_resolver_computes_local_internal_card_url_from_agent_id_and_port() -> None:
    resolver = DelegationTargetResolver(_source_with_profile("minimal"), a2a_port=9001)

    target = await resolver.resolve(AgentId("minimal"))

    assert target.agent_id == AgentId("minimal")
    assert target.card_url == "http://agent-minimal:9001/.well-known/agent-card.json"


async def test_resolver_allows_an_injectable_local_card_url_builder() -> None:
    resolver = DelegationTargetResolver(
        _source_with_profile("minimal"),
        card_url_builder=lambda agent_id: f"http://local.test/{agent_id}/card.json",
    )

    target = await resolver.resolve(AgentId("minimal"))

    assert target.card_url == "http://local.test/minimal/card.json"


async def test_resolver_uses_external_agent_card_url_from_profile() -> None:
    source = _source_with_profile(
        "external",
        agent_card_url="http://external-a2a:9000/.well-known/agent-card.json",
    )
    resolver = DelegationTargetResolver(source, a2a_port=9001)

    target = await resolver.resolve(AgentId("external"))

    assert target.card_url == "http://external-a2a:9000/.well-known/agent-card.json"


async def test_resolver_reports_unknown_agent_as_agent_not_found() -> None:
    resolver = DelegationTargetResolver(FakeConfigSource(), a2a_port=9001)

    with pytest.raises(AgentConfigurationError) as exc_info:
        await resolver.resolve(AgentId("ghost"))

    assert exc_info.value.code == "agent_not_found"
    assert "agent.profile.ghost" in exc_info.value.message


@pytest.mark.parametrize(
    ("content", "fragment"),
    [
        ("id: broken\nprompt: [\n", "not valid YAML"),
        ("- not\n- a mapping\n", "mapping"),
        ("id: bad\nagent_card_url: ftp://external/card.json\n", "agent_card_url"),
        ("id: bad\nagent_card_url: /relative/card.json\n", "agent_card_url"),
        ("id: bad\nagent_card_url: 123\n", "agent_card_url"),
    ],
)
async def test_resolver_reports_invalid_profile_config_as_agent_config_invalid(
    content: str, fragment: str
) -> None:
    from agent_runtime.application.ports import ConfigDocument

    source = FakeConfigSource()
    source.configs["agent.profile.bad"] = ConfigDocument(
        data_id="agent.profile.bad",
        group="DEFAULT_GROUP",
        namespace="public",
        content=content,
        config_type="yaml",
    )
    resolver = DelegationTargetResolver(source)

    with pytest.raises(AgentConfigurationError) as exc_info:
        await resolver.resolve(AgentId("bad"))

    assert exc_info.value.code == "agent_config_invalid"
    assert fragment in exc_info.value.message


async def test_resolver_reports_unavailable_nacos() -> None:
    source = _source_with_profile()
    source.available = False
    resolver = DelegationTargetResolver(source)

    with pytest.raises(ConfigurationUnavailableError):
        await resolver.resolve(AgentId("minimal"))


async def test_delegate_calls_target_over_a2a_with_deterministic_idempotency_and_parent() -> None:
    client = FakeA2AClient(
        result=A2ADelegationResult(
            task_id="00000000-0000-4000-8000-0000000000cc",
            state=A2ATaskState.COMPLETED,
            output={"answer": "MINIMAL_OUTPUT: child result", "confidence": 0.9},
        )
    )
    service = _service(client=client)

    result = await service.delegate(
        parent_run_id=PARENT_RUN_ID, agent_id="minimal", task="  Answer   this  "
    )
    repeated = await service.delegate(
        parent_run_id=PARENT_RUN_ID, agent_id="minimal", task="Answer this"
    )

    key = derive_delegation_key(
        parent_run_id=PARENT_RUN_ID, agent_id=AgentId("minimal"), task="Answer this"
    )
    assert result == {
        "ok": True,
        "agent_id": "minimal",
        "task_id": "00000000-0000-4000-8000-0000000000cc",
        "child_run_id": "00000000-0000-4000-8000-0000000000cc",
        "status": "completed",
        "output": {"answer": "MINIMAL_OUTPUT: child result", "confidence": 0.9},
    }
    assert repeated == result
    assert len(client.calls) == 2
    assert client.calls[0] == client.calls[1]
    call = client.calls[0]
    assert call["agent_card_url"] == "http://agent-minimal:8123/.well-known/agent-card.json"
    assert call["message_id"] == key
    assert call["text"] == "Answer this"
    assert call["metadata"] == {
        "idempotency_key": key,
        "parent_run_id": str(PARENT_RUN_ID),
    }


async def test_delegate_returns_structured_error_for_unknown_agent_without_a2a_call() -> None:
    client = FakeA2AClient()
    service = _service(client=client)

    result = await service.delegate(parent_run_id=PARENT_RUN_ID, agent_id="ghost", task="Do work")

    assert result["ok"] is False
    error = result["error"]
    assert isinstance(error, dict)
    assert error["code"] == "agent_not_found"
    assert "agent.profile.ghost" in str(error["message"])
    assert result["agent_id"] == "ghost"
    assert client.calls == []


@pytest.mark.parametrize(
    ("agent_id", "task", "expected_code"),
    [
        ("Bad/Id", "Do work", "invalid_agent_id"),
        ("minimal", "   ", "invalid_task"),
    ],
)
async def test_delegate_rejects_invalid_arguments_as_structured_tool_errors(
    agent_id: str, task: str, expected_code: str
) -> None:
    client = FakeA2AClient()
    service = _service(client=client)

    result = await service.delegate(parent_run_id=PARENT_RUN_ID, agent_id=agent_id, task=task)

    assert result["ok"] is False
    error = result["error"]
    assert isinstance(error, dict)
    assert error["code"] == expected_code
    assert client.calls == []


@pytest.mark.parametrize(
    ("client_error", "expected_code"),
    [
        (A2ADelegationTransportError("connection refused"), "a2a_unavailable"),
        (A2ADelegationProtocolError("invalid JSON-RPC response"), "a2a_protocol_error"),
    ],
)
async def test_delegate_maps_a2a_client_failures_to_structured_tool_errors(
    client_error: Exception, expected_code: str
) -> None:
    service = _service(client=FakeA2AClient(error=client_error))

    result = await service.delegate(parent_run_id=PARENT_RUN_ID, agent_id="minimal", task="Work")

    assert result["ok"] is False
    assert result["agent_id"] == "minimal"
    error = result["error"]
    assert isinstance(error, dict)
    assert error["code"] == expected_code
    assert error["message"]


@pytest.mark.parametrize(
    ("state", "error_code", "error_message", "expected_code", "expected_status", "extra_error"),
    [
        (
            A2ATaskState.FAILED,
            "invalid_output",
            "Model output was invalid",
            "child_failed",
            "failed",
            "child_error_code",
        ),
        (
            A2ATaskState.INPUT_REQUIRED,
            None,
            None,
            "child_waiting_hitl",
            "waiting_hitl",
            None,
        ),
        (A2ATaskState.CANCELED, None, None, "child_cancelled", "cancelled", None),
    ],
)
async def test_delegate_returns_structured_errors_for_non_completed_child_states(
    state: A2ATaskState,
    error_code: str | None,
    error_message: str | None,
    expected_code: str,
    expected_status: str,
    extra_error: str | None,
) -> None:
    client = FakeA2AClient(
        result=A2ADelegationResult(
            task_id="child-task-1",
            state=state,
            output=None,
            error_code=error_code,
            error_message=error_message,
        )
    )
    service = _service(client=client)

    result = await service.delegate(parent_run_id=PARENT_RUN_ID, agent_id="minimal", task="Work")

    assert result["ok"] is False
    assert result["agent_id"] == "minimal"
    assert result["child_run_id"] == "child-task-1"
    assert result["status"] == expected_status
    error = result["error"]
    assert isinstance(error, dict)
    assert error["code"] == expected_code
    assert error["message"]
    if extra_error is not None:
        assert error[extra_error] == error_code


async def test_delegate_rejects_completed_child_without_output() -> None:
    service = _service(
        client=FakeA2AClient(
            result=A2ADelegationResult(
                task_id="child-task-1", state=A2ATaskState.COMPLETED, output=None
            )
        )
    )

    result = await service.delegate(parent_run_id=PARENT_RUN_ID, agent_id="minimal", task="Work")

    assert result["ok"] is False
    error = result["error"]
    assert isinstance(error, dict)
    assert error["code"] == "invalid_child_output"
