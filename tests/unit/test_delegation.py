"""Delegation target resolution, deterministic keys and Tool result shaping."""

import pytest
from tests.support.fakes import (
    FakeConfigSource,
    RecordingA2AClient,
    make_profile_document,
)
from tests.support.fixtures import MINIMAL_OUTPUT_SCHEMA, build_profile_yaml

from agent_runtime.application.delegation import (
    DelegationOutcome,
    DelegationService,
    DelegationTargetResolver,
)
from agent_runtime.application.errors import (
    A2ADelegationProtocolError,
    A2ADelegationTransportError,
    AgentConfigurationError,
    ConfigurationUnavailableError,
    DelegationErrorCode,
)
from agent_runtime.application.ports import A2ADelegationResult
from agent_runtime.domain.a2a import (
    MAX_DELEGATION_TASK_LENGTH,
    A2ATaskState,
    derive_delegation_key,
    normalize_delegation_task,
)
from agent_runtime.domain.agent_config import AgentId
from agent_runtime.domain.runs import RunId, RunStatus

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
    source.configs[f"agent.profile.{agent_id}"] = make_profile_document(
        agent_id, _profile_config(agent_id, agent_card_url=agent_card_url)
    )
    return source


def _service(
    *,
    source: FakeConfigSource | None = None,
    client: RecordingA2AClient,
    a2a_port: int = 8123,
) -> DelegationService:
    resolver = DelegationTargetResolver(source or _source_with_profile(), a2a_port=a2a_port)
    return DelegationService(resolver=resolver, client=client)


def test_derive_delegation_key_is_scoped_by_parent_agent_and_caller_key() -> None:
    first = derive_delegation_key(
        parent_run_id=PARENT_RUN_ID,
        agent_id=AgentId("minimal"),
        idempotency_key="call-1",
    )
    same = derive_delegation_key(
        parent_run_id=PARENT_RUN_ID,
        agent_id=AgentId("minimal"),
        idempotency_key="call-1",
    )
    other_key = derive_delegation_key(
        parent_run_id=PARENT_RUN_ID,
        agent_id=AgentId("minimal"),
        idempotency_key="call-2",
    )
    other_agent = derive_delegation_key(
        parent_run_id=PARENT_RUN_ID,
        agent_id=AgentId("default"),
        idempotency_key="call-1",
    )
    other_parent = derive_delegation_key(
        parent_run_id=RunId("00000000-0000-4000-8000-0000000000bb"),
        agent_id=AgentId("minimal"),
        idempotency_key="call-1",
    )

    assert first == same
    assert first.startswith("delegate-")
    assert len(first) <= 128
    assert len({first, other_key, other_agent, other_parent}) == 4


def test_normalize_delegation_task_preserves_internal_whitespace_and_newlines() -> None:
    raw = "  line one\n\n  indented\tline two  "

    assert normalize_delegation_task(raw) == "line one\n\n  indented\tline two"


@pytest.mark.parametrize(
    ("raw", "fragment"),
    [
        ("   ", "blank"),
        ("\n\t", "blank"),
        ("x" * (MAX_DELEGATION_TASK_LENGTH + 1), "at most"),
    ],
)
def test_normalize_delegation_task_rejects_blank_and_oversized_input(
    raw: str, fragment: str
) -> None:
    with pytest.raises(ValueError, match=fragment):
        normalize_delegation_task(raw)


async def test_resolver_computes_local_internal_card_url_from_agent_id_and_port() -> None:
    resolver = DelegationTargetResolver(_source_with_profile("minimal"), a2a_port=9001)

    target = await resolver.resolve(AgentId("minimal"))

    assert target.agent_id == AgentId("minimal")
    assert target.card_url == "http://agent-minimal:9001/.well-known/agent-card.json"


async def test_resolver_formats_configured_local_card_url_template() -> None:
    resolver = DelegationTargetResolver(
        _source_with_profile("minimal"),
        a2a_port=9002,
        card_url_template="http://{agent_id}.internal:{a2a_port}/.well-known/card.json",
    )

    target = await resolver.resolve(AgentId("minimal"))

    assert target.card_url == "http://minimal.internal:9002/.well-known/card.json"


def test_resolver_rejects_card_url_template_without_agent_id_placeholder() -> None:
    with pytest.raises(ValueError, match="agent_id"):
        DelegationTargetResolver(
            _source_with_profile("minimal"),
            card_url_template="http://fixed-agent:8001/.well-known/agent-card.json",
        )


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


async def test_delegate_calls_target_over_a2a_with_explicit_idempotency_key_and_parent() -> None:
    client = RecordingA2AClient(
        result=A2ADelegationResult(
            task_id="00000000-0000-4000-8000-0000000000cc",
            state=A2ATaskState.COMPLETED,
            output={"answer": "MINIMAL_OUTPUT: child result", "confidence": 0.9},
        )
    )
    service = _service(client=client)

    result = await service.delegate(
        parent_run_id=PARENT_RUN_ID,
        agent_id="minimal",
        task="  Answer   this  ",
        idempotency_key="call-1",
    )
    repeated = await service.delegate(
        parent_run_id=PARENT_RUN_ID,
        agent_id="minimal",
        task="Answer   this",
        idempotency_key="call-1",
    )

    key = derive_delegation_key(
        parent_run_id=PARENT_RUN_ID, agent_id=AgentId("minimal"), idempotency_key="call-1"
    )
    assert isinstance(result, DelegationOutcome)
    assert result.ok is True
    assert result.agent_id == "minimal"
    assert result.child_run_id == "00000000-0000-4000-8000-0000000000cc"
    assert result.status is RunStatus.COMPLETED
    assert result.output == {"answer": "MINIMAL_OUTPUT: child result", "confidence": 0.9}
    assert result.error is None
    assert result.hitl_pending_error() is None
    assert result.to_json() == {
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
    assert call["text"] == "Answer   this"
    assert call["metadata"] == {
        "idempotency_key": key,
        "parent_run_id": str(PARENT_RUN_ID),
    }


async def test_delegate_different_keys_for_same_task_produce_distinct_a2a_messages() -> None:
    client = RecordingA2AClient(
        result=A2ADelegationResult(
            task_id="child-task-1",
            state=A2ATaskState.COMPLETED,
            output={"answer": "done"},
        )
    )
    service = _service(client=client)

    await service.delegate(
        parent_run_id=PARENT_RUN_ID,
        agent_id="minimal",
        task="Same task",
        idempotency_key="call-1",
    )
    await service.delegate(
        parent_run_id=PARENT_RUN_ID,
        agent_id="minimal",
        task="Same task",
        idempotency_key="call-2",
    )
    await service.delegate(
        parent_run_id=PARENT_RUN_ID,
        agent_id="minimal",
        task="Same task",
        idempotency_key="call-1",
    )

    assert len(client.calls) == 3
    assert client.calls[0]["text"] == client.calls[1]["text"] == "Same task"
    assert client.calls[0]["message_id"] != client.calls[1]["message_id"]
    assert client.calls[2]["message_id"] == client.calls[0]["message_id"]


@pytest.mark.parametrize(
    "idempotency_key",
    [None, "", "   ", "bad/key", "x" * 129],
)
async def test_delegate_requires_a_valid_explicit_idempotency_key(
    idempotency_key: str | None,
) -> None:
    client = RecordingA2AClient()
    service = _service(client=client)

    result = await service.delegate(
        parent_run_id=PARENT_RUN_ID,
        agent_id="minimal",
        task="Do work",
        idempotency_key=idempotency_key,
    )

    assert result.ok is False
    assert result.agent_id == "minimal"
    assert result.error is not None
    assert result.error.code is DelegationErrorCode.INVALID_IDEMPOTENCY_KEY
    assert client.calls == []


async def test_delegate_returns_structured_error_for_unknown_agent_without_a2a_call() -> None:
    client = RecordingA2AClient()
    service = _service(client=client)

    result = await service.delegate(
        parent_run_id=PARENT_RUN_ID,
        agent_id="ghost",
        task="Do work",
        idempotency_key="call-1",
    )

    assert result.ok is False
    assert result.error is not None
    assert result.error.code is DelegationErrorCode.AGENT_NOT_FOUND
    assert "agent.profile.ghost" in result.error.message
    assert result.agent_id == "ghost"
    assert client.calls == []


@pytest.mark.parametrize(
    ("agent_id", "task", "expected_code"),
    [
        ("Bad/Id", "Do work", DelegationErrorCode.INVALID_AGENT_ID),
        ("minimal", "   ", DelegationErrorCode.INVALID_TASK),
    ],
)
async def test_delegate_rejects_invalid_arguments_as_structured_tool_errors(
    agent_id: str, task: str, expected_code: DelegationErrorCode
) -> None:
    client = RecordingA2AClient()
    service = _service(client=client)

    result = await service.delegate(
        parent_run_id=PARENT_RUN_ID,
        agent_id=agent_id,
        task=task,
        idempotency_key="call-1",
    )

    assert result.ok is False
    assert result.error is not None
    assert result.error.code is expected_code
    assert client.calls == []


@pytest.mark.parametrize(
    ("client_error", "expected_code"),
    [
        (
            A2ADelegationTransportError("connection refused"),
            DelegationErrorCode.A2A_UNAVAILABLE,
        ),
        (
            A2ADelegationProtocolError("invalid JSON-RPC response"),
            DelegationErrorCode.A2A_PROTOCOL_ERROR,
        ),
    ],
)
async def test_delegate_maps_a2a_client_failures_to_structured_tool_errors(
    client_error: Exception, expected_code: DelegationErrorCode
) -> None:
    service = _service(client=RecordingA2AClient(error=client_error))

    result = await service.delegate(
        parent_run_id=PARENT_RUN_ID,
        agent_id="minimal",
        task="Work",
        idempotency_key="call-1",
    )

    assert result.ok is False
    assert result.agent_id == "minimal"
    assert result.error is not None
    assert result.error.code is expected_code
    assert result.error.message


@pytest.mark.parametrize(
    ("state", "error_code", "error_message", "expected_code", "expected_status"),
    [
        (
            A2ATaskState.FAILED,
            "invalid_output",
            "Model output was invalid",
            DelegationErrorCode.CHILD_FAILED,
            RunStatus.FAILED,
        ),
        (
            A2ATaskState.INPUT_REQUIRED,
            None,
            None,
            DelegationErrorCode.CHILD_WAITING_HITL,
            RunStatus.WAITING_HITL,
        ),
        (
            A2ATaskState.CANCELED,
            None,
            None,
            DelegationErrorCode.CHILD_CANCELLED,
            RunStatus.CANCELLED,
        ),
    ],
)
async def test_delegate_returns_structured_errors_for_non_completed_child_states(
    state: A2ATaskState,
    error_code: str | None,
    error_message: str | None,
    expected_code: DelegationErrorCode,
    expected_status: RunStatus,
) -> None:
    client = RecordingA2AClient(
        result=A2ADelegationResult(
            task_id="child-task-1",
            state=state,
            output=None,
            error_code=error_code,
            error_message=error_message,
        )
    )
    service = _service(client=client)

    result = await service.delegate(
        parent_run_id=PARENT_RUN_ID,
        agent_id="minimal",
        task="Work",
        idempotency_key="call-1",
    )

    assert result.ok is False
    assert result.agent_id == "minimal"
    assert result.child_run_id == "child-task-1"
    assert result.status is expected_status
    assert result.error is not None
    assert result.error.code is expected_code
    assert result.error.message
    if expected_code is DelegationErrorCode.CHILD_FAILED:
        assert result.error.child_error_code == error_code
        assert result.to_json()["error"] == {
            "code": "child_failed",
            "message": "Model output was invalid",
            "child_error_code": "invalid_output",
        }


async def test_repeated_input_required_delegation_with_same_key_reports_same_waiting_child() -> (
    None
):
    client = RecordingA2AClient(
        result=A2ADelegationResult(
            task_id="child-waiting-1", state=A2ATaskState.INPUT_REQUIRED, output=None
        )
    )
    service = _service(client=client)

    first = await service.delegate(
        parent_run_id=PARENT_RUN_ID,
        agent_id="minimal",
        task="Write something",
        idempotency_key="call-1",
    )
    replay = await service.delegate(
        parent_run_id=PARENT_RUN_ID,
        agent_id="minimal",
        task="Write something",
        idempotency_key="call-1",
    )

    expected = {
        "ok": False,
        "agent_id": "minimal",
        "task_id": "child-waiting-1",
        "child_run_id": "child-waiting-1",
        "status": "waiting_hitl",
        "error": {
            "code": "child_waiting_hitl",
            "message": "Delegated Run is waiting for human input (approval required).",
        },
    }
    assert first == replay
    assert first.ok is False
    assert first.child_run_id == "child-waiting-1"
    assert first.status is RunStatus.WAITING_HITL
    assert first.error is not None
    assert first.error.code is DelegationErrorCode.CHILD_WAITING_HITL
    assert first.to_json() == replay.to_json() == expected
    pending = first.hitl_pending_error()
    assert pending is not None
    assert pending.agent_id == "minimal"
    assert pending.child_run_id == "child-waiting-1"
    assert pending.status is RunStatus.WAITING_HITL
    assert pending.code is DelegationErrorCode.CHILD_WAITING_HITL
    assert pending.message == "Delegated Run is waiting for human input (approval required)."
    assert len(client.calls) == 2
    assert client.calls[0]["message_id"] == client.calls[1]["message_id"]
    metadata = client.calls[0]["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["idempotency_key"] == client.calls[0]["message_id"]


async def test_delegate_rejects_completed_child_without_output() -> None:
    service = _service(
        client=RecordingA2AClient(
            result=A2ADelegationResult(
                task_id="child-task-1", state=A2ATaskState.COMPLETED, output=None
            )
        )
    )

    result = await service.delegate(
        parent_run_id=PARENT_RUN_ID,
        agent_id="minimal",
        task="Work",
        idempotency_key="call-1",
    )

    assert result.ok is False
    assert result.status is RunStatus.COMPLETED
    assert result.error is not None
    assert result.error.code is DelegationErrorCode.INVALID_CHILD_OUTPUT
