"""Behavior of the Nacos v3 adapter through its public methods and a fake HTTP server."""

import io
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import parse_qs

import httpx
import pytest

from agent_runtime.application.errors import (
    AgentConfigurationError,
    ConfigurationUnavailableError,
)
from agent_runtime.application.ports import (
    AgentProviderInfo,
    AgentRegistryMetadata,
    ConfigDocument,
    PromptDocument,
    SkillDocument,
)
from agent_runtime.domain.agent_config import AgentId, PromptVariable
from agent_runtime.infrastructure.a2a.card import build_agent_card
from agent_runtime.infrastructure.nacos import (
    NacosAgentRegistryClient,
    NacosConfigClient,
    NacosError,
    NacosReadinessProbe,
)


@dataclass
class FakeNacosState:
    """Mutable state of the fake Nacos v3 HTTP API."""

    password: str = "test-password"
    username: str = "nacos"
    valid_tokens: set[str] = field(default_factory=set[str])
    issued_tokens: list[str] = field(default_factory=list[str])
    requests: list[httpx.Request] = field(default_factory=list[httpx.Request])
    configs: dict[tuple[str, str, str], str] = field(
        default_factory=dict[tuple[str, str, str], str]
    )
    prompts: dict[tuple[str, str | None], dict[str, object]] = field(
        default_factory=dict[tuple[str, str | None], dict[str, object]]
    )
    skills: dict[tuple[str, str | None], bytes] = field(
        default_factory=dict[tuple[str, str | None], bytes]
    )
    agent_discoveries: dict[tuple[str, str], dict[str, object]] = field(
        default_factory=dict[tuple[str, str], dict[str, object]]
    )
    agent_metadata: dict[tuple[str, str], dict[str, object]] = field(
        default_factory=dict[tuple[str, str], dict[str, object]]
    )
    agent_error_status: int | None = None
    agent_non_json: bool = False
    envelope_without_code: bool = False
    fail_login: bool = False
    expire_first_token: bool = False
    ready: bool = True
    transport_error: bool = False

    def login_requests(self) -> list[httpx.Request]:
        return [request for request in self.requests if request.url.path.endswith("/user/login")]


def _form(request: httpx.Request) -> dict[str, str]:
    parsed = parse_qs(request.content.decode("utf-8"))
    return {key: values[0] for key, values in parsed.items()}


def _envelope(
    data: object, *, code: int = 0, message: str = "success", status: int = 200
) -> httpx.Response:
    return httpx.Response(status, json={"code": code, "message": message, "data": data})


def _make_handler(state: FakeNacosState) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        state.requests.append(request)
        if state.transport_error:
            raise httpx.ConnectError("connection refused", request=request)

        path = request.url.path
        if path == "/nacos/v3/auth/user/login":
            form = _form(request)
            if (
                state.fail_login
                or form.get("username") != state.username
                or form.get("password") != state.password
            ):
                return httpx.Response(
                    403, text="User not found! Please check user exist or password is right!"
                )
            token = f"token-{len(state.issued_tokens) + 1}"
            state.issued_tokens.append(token)
            if not (state.expire_first_token and len(state.issued_tokens) == 1):
                state.valid_tokens.add(token)
            return httpx.Response(
                200,
                json={
                    "accessToken": token,
                    "tokenTtl": 18000,
                    "globalAdmin": True,
                    "username": state.username,
                },
            )

        if request.headers.get("accessToken") not in state.valid_tokens:
            return httpx.Response(
                403,
                json={"code": 10001, "message": "access denied", "data": "token invalid"},
            )

        params = request.url.params
        if state.envelope_without_code and path in (
            "/nacos/v3/admin/cs/config",
            "/nacos/v3/client/ai/prompt",
        ):
            return httpx.Response(200, json={"message": "missing code"})
        if path == "/nacos/v3/admin/core/state/readiness":
            return _envelope("ok" if state.ready else "config module not ready")
        if path == "/nacos/v3/admin/cs/config":
            key = (
                str(params.get("namespaceId", "")),
                str(params.get("groupName", "")),
                str(params.get("dataId", "")),
            )
            content = state.configs.get(key)
            if content is None:
                return _envelope(
                    "Config not exist, please publish Config first.",
                    code=20004,
                    message="resource not found",
                    status=404,
                )
            data_id, group_name, namespace_id = key[2], key[1], key[0]
            return _envelope(
                {
                    "dataId": data_id,
                    "groupName": group_name,
                    "namespaceId": namespace_id,
                    "content": content,
                    "md5": "abc123",
                    "type": "yaml",
                }
            )
        if path == "/nacos/v3/client/ai/prompt":
            lookup = params.get("version") or params.get("label")
            key = (str(params.get("promptKey", "")), lookup)
            prompt = state.prompts.get((key[0], key[1]))
            if prompt is None:
                return _envelope(
                    "Prompt not found", code=20004, message="resource not found", status=404
                )
            resolved = "1.0.0" if lookup in (None, "latest") else lookup
            return _envelope(
                {
                    "promptKey": key[0],
                    "version": resolved,
                    "template": prompt.get("template", ""),
                    "md5": "prompt-md5",
                    "variables": prompt.get("variables", []),
                }
            )
        if path == "/nacos/v3/client/ai/skills":
            lookup = params.get("version") or params.get("label")
            key = (str(params.get("name", "")), lookup)
            package = state.skills.get((key[0], key[1]))
            if package is None:
                return _envelope(
                    "Skill not found", code=20004, message="resource not found", status=404
                )
            resolved = "1.0.0" if lookup in (None, "latest") else lookup
            return httpx.Response(
                200,
                content=package,
                headers={
                    "content-type": "application/zip",
                    "X-Nacos-Skill-Md5": "skill-md5",
                    "X-Nacos-Skill-Resolved-Version": resolved,
                },
            )
        if path in ("/nacos/v3/client/ai/agents", "/nacos/v3/admin/ai/agents"):
            if state.envelope_without_code:
                return httpx.Response(200, json={"message": "missing code"})
            if state.agent_non_json:
                return httpx.Response(200, text="not json")
            if state.agent_error_status is not None:
                return httpx.Response(state.agent_error_status, text="server error")
            key = (str(params.get("namespaceId", "")), str(params.get("agentName", "")))
            if path == "/nacos/v3/client/ai/agents":
                discovery = state.agent_discoveries.get(key)
                if discovery is None:
                    return _envelope(
                        "agent not found", code=20004, message="resource not found", status=404
                    )
                return _envelope(discovery)
            metadata = state.agent_metadata.get(key)
            if metadata is None:
                return _envelope(
                    "agent not found", code=20004, message="resource not found", status=404
                )
            return _envelope({"agent": metadata, "versionPage": {"pageItems": []}})
        return httpx.Response(404, json={"code": 20004, "message": "not found", "data": None})

    return handler


async def test_get_config_logs_in_and_reads_with_namespace_group_and_token() -> None:
    state = FakeNacosState()
    client = NacosConfigClient(
        url="http://nacos.test:8848/nacos/",
        namespace="test-ns",
        group="TEST_GROUP",
        username="nacos",
        password="test-password",
        timeout_s=1.0,
        transport=httpx.MockTransport(_make_handler(state)),
    )
    state.configs[("test-ns", "TEST_GROUP", "agent.profile.notes")] = "id: notes"

    first = await client.get_config("agent.profile.notes")
    second = await client.get_config("agent.profile.notes")
    await client.aclose()

    assert first is not None
    assert first.data_id == "agent.profile.notes"
    assert first.group == "TEST_GROUP"
    assert first.namespace == "test-ns"
    assert first.content == "id: notes"
    assert first.md5 == "abc123"
    assert first.config_type == "yaml"
    assert second == first

    login = state.login_requests()
    assert len(login) == 1
    assert login[0].url.path == "/nacos/v3/auth/user/login"
    assert _form(login[0]) == {"username": "nacos", "password": "test-password"}

    config_requests = [
        request for request in state.requests if request.url.path == "/nacos/v3/admin/cs/config"
    ]
    assert len(config_requests) == 2
    assert config_requests[0].headers["accessToken"] == "token-1"
    assert config_requests[0].url.params["namespaceId"] == "test-ns"
    assert config_requests[0].url.params["groupName"] == "TEST_GROUP"
    assert config_requests[0].url.params["dataId"] == "agent.profile.notes"


async def test_get_config_returns_none_when_nacos_reports_not_found() -> None:
    state = FakeNacosState()
    client = NacosConfigClient(
        url="http://nacos.test:8848",
        namespace="test-ns",
        group="TEST_GROUP",
        username="nacos",
        password="test-password",
        timeout_s=1.0,
        transport=httpx.MockTransport(_make_handler(state)),
    )

    result = await client.get_config("missing")
    await client.aclose()

    assert result is None


async def test_expired_token_triggers_relogin_and_single_retry() -> None:
    state = FakeNacosState(expire_first_token=True)
    state.configs[("test-ns", "TEST_GROUP", "agent.profile.notes")] = "id: notes"
    client = NacosConfigClient(
        url="http://nacos.test:8848",
        namespace="test-ns",
        group="TEST_GROUP",
        username="nacos",
        password="test-password",
        timeout_s=1.0,
        transport=httpx.MockTransport(_make_handler(state)),
    )

    result = await client.get_config("agent.profile.notes")
    await client.aclose()

    assert result is not None
    assert result.content == "id: notes"
    assert len(state.login_requests()) == 2
    config_requests = [
        request for request in state.requests if request.url.path == "/nacos/v3/admin/cs/config"
    ]
    assert len(config_requests) == 2
    assert config_requests[0].headers["accessToken"] == "token-1"
    assert config_requests[1].headers["accessToken"] == "token-2"


async def test_check_available_requires_ready_nacos_and_authenticated_config_access() -> None:
    state = FakeNacosState()
    client = NacosConfigClient(
        url="http://nacos.test:8848",
        namespace="test-ns",
        group="TEST_GROUP",
        username="nacos",
        password="test-password",
        timeout_s=1.0,
        transport=httpx.MockTransport(_make_handler(state)),
    )

    assert await client.check_available() is True

    state.ready = False
    assert await client.check_available() is False

    state.ready = True
    state.fail_login = True
    state.valid_tokens.clear()
    assert await client.check_available() is False

    state.fail_login = False
    state.transport_error = True
    assert await client.check_available() is False

    await client.aclose()

    failing_login_state = FakeNacosState(fail_login=True)
    failing_login_client = NacosConfigClient(
        url="http://nacos.test:8848",
        namespace="test-ns",
        group="TEST_GROUP",
        username="nacos",
        password="wrong-password",
        timeout_s=1.0,
        transport=httpx.MockTransport(_make_handler(failing_login_state)),
    )
    assert await failing_login_client.check_available() is False
    await failing_login_client.aclose()


def _skill_zip(skill_md: str, *, prefix: str = "sample-skill/") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{prefix}SKILL.md", skill_md)
        archive.writestr(f"{prefix}references/extra.md", "extra reference\n")
    return buffer.getvalue()


async def test_get_prompt_reads_published_prompt_with_variables_from_client_api() -> None:
    state = FakeNacosState()
    state.prompts[("notes-prompt", "1.0.0")] = {
        "template": "Summarize {{topic}}",
        "variables": [
            {"name": "topic", "defaultValue": "notes", "description": "topic to summarize"}
        ],
    }
    client = NacosConfigClient(
        url="http://nacos.test:8848",
        namespace="test-ns",
        group="TEST_GROUP",
        username="nacos",
        password="test-password",
        timeout_s=1.0,
        transport=httpx.MockTransport(_make_handler(state)),
    )

    prompt = await client.get_prompt("notes-prompt", version="1.0.0")
    missing = await client.get_prompt("missing-prompt", version="1.0.0")
    await client.aclose()

    assert prompt is not None
    assert prompt.key == "notes-prompt"
    assert prompt.version == "1.0.0"
    assert prompt.template == "Summarize {{topic}}"
    assert prompt.md5 == "prompt-md5"
    assert prompt.variables == (
        PromptVariable(name="topic", default_value="notes", description="topic to summarize"),
    )
    assert missing is None

    prompt_requests = [
        request for request in state.requests if request.url.path == "/nacos/v3/client/ai/prompt"
    ]
    assert prompt_requests[0].url.params["namespaceId"] == "test-ns"
    assert prompt_requests[0].url.params["promptKey"] == "notes-prompt"
    assert prompt_requests[0].url.params["version"] == "1.0.0"


async def test_get_prompt_passes_label_when_version_is_absent() -> None:
    state = FakeNacosState()
    state.prompts[("notes-prompt", "latest")] = {"template": "Latest prompt", "variables": []}
    client = NacosConfigClient(
        url="http://nacos.test:8848",
        namespace="test-ns",
        group="TEST_GROUP",
        username="nacos",
        password="test-password",
        timeout_s=1.0,
        transport=httpx.MockTransport(_make_handler(state)),
    )

    prompt = await client.get_prompt("notes-prompt", label="latest")
    await client.aclose()

    assert prompt is not None
    assert prompt.template == "Latest prompt"
    prompt_requests = [
        request for request in state.requests if request.url.path == "/nacos/v3/client/ai/prompt"
    ]
    assert prompt_requests[0].url.params["label"] == "latest"
    assert "version" not in prompt_requests[0].url.params


async def test_get_skill_reads_published_skill_zip_from_client_api() -> None:
    state = FakeNacosState()
    state.skills[("note-reader", "1.0.0")] = _skill_zip("# Skill\nRead the notes.")
    client = NacosConfigClient(
        url="http://nacos.test:8848",
        namespace="test-ns",
        group="TEST_GROUP",
        username="nacos",
        password="test-password",
        timeout_s=1.0,
        transport=httpx.MockTransport(_make_handler(state)),
    )

    skill = await client.get_skill("note-reader", version="1.0.0")
    missing = await client.get_skill("missing-skill")
    await client.aclose()

    assert skill is not None
    assert skill.name == "note-reader"
    assert skill.version == "1.0.0"
    assert skill.content == "# Skill\nRead the notes."
    assert skill.md5 == "skill-md5"
    assert missing is None

    skill_requests = [
        request for request in state.requests if request.url.path == "/nacos/v3/client/ai/skills"
    ]
    assert skill_requests[0].url.params["namespaceId"] == "test-ns"
    assert skill_requests[0].url.params["name"] == "note-reader"
    assert skill_requests[0].url.params["version"] == "1.0.0"


async def test_get_skill_supports_label_and_rejects_invalid_zip() -> None:
    state = FakeNacosState()
    state.skills[("note-reader", "latest")] = _skill_zip("# Latest\nBody", prefix="")
    client = NacosConfigClient(
        url="http://nacos.test:8848",
        namespace="test-ns",
        group="TEST_GROUP",
        username="nacos",
        password="test-password",
        timeout_s=1.0,
        transport=httpx.MockTransport(_make_handler(state)),
    )

    skill = await client.get_skill("note-reader", label="latest")
    assert skill is not None
    assert skill.content == "# Latest\nBody"
    assert skill.version == "1.0.0"

    state.skills[("broken-skill", "1.0.0")] = b"not a zip"
    with pytest.raises(NacosError, match="invalid Skill package"):
        await client.get_skill("broken-skill", version="1.0.0")
    await client.aclose()

    skill_requests = [
        request for request in state.requests if request.url.path == "/nacos/v3/client/ai/skills"
    ]
    assert skill_requests[0].url.params["label"] == "latest"
    assert "version" not in skill_requests[0].url.params


async def test_get_config_raises_nacos_error_on_server_failure() -> None:
    state = FakeNacosState(transport_error=True)
    client = NacosConfigClient(
        url="http://nacos.test:8848",
        namespace="test-ns",
        group="TEST_GROUP",
        username="nacos",
        password="test-password",
        timeout_s=1.0,
        transport=httpx.MockTransport(_make_handler(state)),
    )

    with pytest.raises(NacosError) as exc_info:
        await client.get_config("agent.profile.notes")
    assert isinstance(exc_info.value, ConfigurationUnavailableError)
    assert exc_info.value.code == "nacos_unavailable"
    await client.aclose()


def _agent_client(state: FakeNacosState) -> NacosAgentRegistryClient:
    return NacosAgentRegistryClient(
        url="http://nacos.test:8848",
        namespace="test-ns",
        username="nacos",
        password="test-password",
        timeout_s=1.0,
        transport=httpx.MockTransport(_make_handler(state)),
    )


async def test_get_agent_card_record_reads_discovery_and_metadata_with_namespace_and_token() -> (
    None
):
    state = FakeNacosState()
    state.agent_discoveries[("test-ns", "minimal")] = {
        "namespaceId": "test-ns",
        "agentName": "minimal",
        "description": "Discovery description",
        "tags": ["meta-tag"],
        "contentDigest": "sha256:abc",
        "callInterfaces": [
            {
                "protocol": "http",
                "protocolVersion": "1.0",
                "descriptorMediaType": "application/json",
                "nativeDescriptor": {"not": "the-a2a-interface"},
            },
            {
                "protocol": "a2a",
                "protocolVersion": "1.0",
                "descriptorMediaType": "application/json",
                "endpointSourceOrder": None,
                "endpointSets": [],
                "nativeDescriptor": {
                    "name": "minimal",
                    "description": "Descriptor description",
                    "skills": [
                        {
                            "id": "minimal",
                            "name": "Minimal",
                            "description": "Minimal skill",
                            "tags": ["a"],
                            "examples": ["b"],
                            "inputModes": ["image/png"],
                        }
                    ],
                },
            },
        ],
    }
    state.agent_metadata[("test-ns", "minimal")] = {
        "agentName": "minimal",
        "displayName": "Minimal schema agent",
        "description": "MINIMAL_AGENT_CARD_DESCRIPTION: minimal-schema A2A agent.",
        "iconUrl": "https://example.test/icon.png",
        "provider": {"name": "Agent Runtime", "url": "https://example.test"},
        "tags": ["meta-tag"],
        "status": "enable",
        "versionInfo": {"labels": {"latest": "1.0.0"}, "onlineVersions": [{"version": "1.0.0"}]},
    }
    client = _agent_client(state)

    record = await client.get_agent_card_record(AgentId("minimal"))
    await client.aclose()

    assert record is not None
    assert record.metadata == AgentRegistryMetadata(
        display_name="Minimal schema agent",
        description="MINIMAL_AGENT_CARD_DESCRIPTION: minimal-schema A2A agent.",
        icon_url="https://example.test/icon.png",
        provider=AgentProviderInfo(name="Agent Runtime", url="https://example.test"),
    )
    descriptor = record.native_descriptor
    assert isinstance(descriptor, dict)
    assert descriptor["name"] == "minimal"
    skills = descriptor["skills"]
    assert isinstance(skills, list)
    first_skill = skills[0]
    assert isinstance(first_skill, dict)
    assert first_skill["id"] == "minimal"

    discovery_requests = [
        request for request in state.requests if request.url.path == "/nacos/v3/client/ai/agents"
    ]
    assert len(discovery_requests) == 1
    params = discovery_requests[0].url.params
    assert params["namespaceId"] == "test-ns"
    assert params["agentName"] == "minimal"
    assert params["label"] == "latest"
    assert params["protocol"] == "a2a"
    assert discovery_requests[0].headers["accessToken"] == "token-1"

    metadata_requests = [
        request for request in state.requests if request.url.path == "/nacos/v3/admin/ai/agents"
    ]
    assert len(metadata_requests) == 1
    assert metadata_requests[0].url.params["namespaceId"] == "test-ns"
    assert metadata_requests[0].url.params["agentName"] == "minimal"
    assert metadata_requests[0].headers["accessToken"] == "token-1"
    assert len(state.login_requests()) == 1


async def test_get_agent_card_record_returns_none_for_missing_disabled_or_no_a2a_interface() -> (
    None
):
    state = FakeNacosState()
    client = _agent_client(state)
    try:
        assert await client.get_agent_card_record(AgentId("missing")) is None
        assert state.requests[-1].url.path == "/nacos/v3/client/ai/agents"

        state.agent_discoveries[("test-ns", "no-a2a")] = {
            "agentName": "no-a2a",
            "version": "1.0.0",
            "callInterfaces": [
                {
                    "protocol": "http",
                    "protocolVersion": "1.0",
                    "descriptorMediaType": "application/json",
                    "nativeDescriptor": {},
                }
            ],
        }
        assert await client.get_agent_card_record(AgentId("no-a2a")) is None

        state.agent_discoveries[("test-ns", "no-descriptor")] = {
            "agentName": "no-descriptor",
            "version": "1.0.0",
            "callInterfaces": [
                {
                    "protocol": "a2a",
                    "protocolVersion": "1.0",
                    "descriptorMediaType": "application/json",
                    "nativeDescriptor": "not-an-object",
                }
            ],
        }
        state.agent_metadata[("test-ns", "no-descriptor")] = {
            "agentName": "no-descriptor",
            "status": "enable",
        }
        record = await client.get_agent_card_record(AgentId("no-descriptor"))
        assert record is not None
        assert record.native_descriptor == "not-an-object"

        state.agent_discoveries[("test-ns", "disabled")] = {
            "agentName": "disabled",
            "version": "1.0.0",
            "callInterfaces": [
                {
                    "protocol": "a2a",
                    "protocolVersion": "1.0",
                    "descriptorMediaType": "application/json",
                    "nativeDescriptor": {"name": "disabled"},
                }
            ],
        }
        state.agent_metadata[("test-ns", "disabled")] = {
            "agentName": "disabled",
            "status": "disable",
        }
        assert await client.get_agent_card_record(AgentId("disabled")) is None
    finally:
        await client.aclose()


async def test_get_agent_card_record_does_not_fall_back_to_discovery_description() -> None:
    state = FakeNacosState()
    state.agent_discoveries[("test-ns", "minimal")] = {
        "agentName": "minimal",
        "description": "Discovery description",
        "callInterfaces": [
            {
                "protocol": "a2a",
                "descriptorMediaType": "application/json",
                "nativeDescriptor": {"name": "minimal"},
            }
        ],
    }
    state.agent_metadata[("test-ns", "minimal")] = {
        "agentName": "minimal",
        "status": "enable",
    }
    client = _agent_client(state)

    record = await client.get_agent_card_record(AgentId("minimal"))
    await client.aclose()

    assert record is not None
    assert record.metadata.description is None
    assert record.metadata.provider is None


async def test_get_agent_card_record_partial_native_descriptor_maps_to_agent_card_invalid() -> None:
    state = FakeNacosState()
    state.agent_discoveries[("test-ns", "minimal")] = {
        "agentName": "minimal",
        "callInterfaces": [
            {
                "protocol": "a2a",
                "descriptorMediaType": "application/json",
            }
        ],
    }
    state.agent_metadata[("test-ns", "minimal")] = {
        "agentName": "minimal",
        "displayName": "Minimal",
        "description": "Description",
        "status": "enable",
    }
    client = _agent_client(state)

    record = await client.get_agent_card_record(AgentId("minimal"))
    await client.aclose()

    assert record is not None
    assert record.native_descriptor is None
    with pytest.raises(AgentConfigurationError) as exc_info:
        build_agent_card(record, rpc_url="http://agent-minimal:8001/a2a", version="0.1.0")
    assert exc_info.value.code == "agent_card_invalid"


async def test_malformed_envelope_without_code_raises_nacos_unavailable() -> None:
    state = FakeNacosState(envelope_without_code=True)
    client = NacosConfigClient(
        url="http://nacos.test:8848",
        namespace="test-ns",
        group="TEST_GROUP",
        username="nacos",
        password="test-password",
        timeout_s=1.0,
        transport=httpx.MockTransport(_make_handler(state)),
    )
    with pytest.raises(NacosError) as config_exc:
        await client.get_config("agent.profile.notes")
    assert config_exc.value.code == "nacos_unavailable"
    with pytest.raises(NacosError) as prompt_exc:
        await client.get_prompt("notes-prompt")
    assert prompt_exc.value.code == "nacos_unavailable"
    await client.aclose()

    registry_state = FakeNacosState(envelope_without_code=True)
    registry_client = _agent_client(registry_state)
    with pytest.raises(NacosError) as registry_exc:
        await registry_client.get_agent_card_record(AgentId("minimal"))
    assert registry_exc.value.code == "nacos_unavailable"
    await registry_client.aclose()


async def test_get_agent_card_record_returns_none_when_metadata_is_missing() -> None:
    state = FakeNacosState()
    state.agent_discoveries[("test-ns", "minimal")] = {
        "agentName": "minimal",
        "version": "1.0.0",
        "callInterfaces": [
            {
                "protocol": "a2a",
                "protocolVersion": "1.0",
                "descriptorMediaType": "application/json",
                "nativeDescriptor": {"name": "minimal"},
            }
        ],
    }
    client = _agent_client(state)

    record = await client.get_agent_card_record(AgentId("minimal"))
    await client.aclose()

    assert record is None


async def test_get_agent_card_record_raises_nacos_unavailable_on_failures() -> None:
    state = FakeNacosState(transport_error=True)
    client = _agent_client(state)
    with pytest.raises(NacosError) as transport_exc:
        await client.get_agent_card_record(AgentId("minimal"))
    assert transport_exc.value.code == "nacos_unavailable"
    await client.aclose()

    state = FakeNacosState()
    state.agent_discoveries[("test-ns", "minimal")] = {
        "agentName": "minimal",
        "version": "1.0.0",
        "callInterfaces": [],
    }
    state.agent_error_status = 500
    client = _agent_client(state)
    with pytest.raises(NacosError):
        await client.get_agent_card_record(AgentId("minimal"))
    await client.aclose()

    state = FakeNacosState()
    state.agent_non_json = True
    client = _agent_client(state)
    with pytest.raises(NacosError):
        await client.get_agent_card_record(AgentId("minimal"))
    await client.aclose()


async def test_nacos_readiness_probe_reflects_config_source_availability() -> None:
    class FakeSource:
        def __init__(self) -> None:
            self.available = True
            self.checks = 0

        async def check_available(self) -> bool:
            self.checks += 1
            return self.available

        async def get_config(self, data_id: str) -> ConfigDocument | None:
            del data_id
            return None

        async def get_prompt(
            self, prompt_key: str, *, version: str | None = None, label: str | None = None
        ) -> PromptDocument | None:
            del prompt_key, version, label
            return None

        async def get_skill(
            self, skill_name: str, *, version: str | None = None, label: str | None = None
        ) -> SkillDocument | None:
            del skill_name, version, label
            return None

    source = FakeSource()
    probe = NacosReadinessProbe(source)

    assert await probe.check() is True
    source.available = False
    assert await probe.check() is False
    assert source.checks == 2
