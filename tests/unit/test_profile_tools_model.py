"""S2.5a-4 behavior: profile Tool selection, model settings, validation and readiness."""

import json
import socket
from typing import cast

import pytest
import yaml
from tests.support.fakes import (
    FakeClock,
    InMemoryAuditRepository,
    InMemoryRunRepository,
    SequentialIdGenerator,
    make_profile_document,
    make_test_config_source,
    make_test_resolver,
)
from tests.support.fixtures import (
    NOTES_OUTPUT_SCHEMA,
    TEST_DEFAULT_MODEL,
    TEST_MCP_SERVERS,
    TEST_OUTPUT_SCHEMA,
    TEST_PROMPT_KEY,
    TEST_REGISTRY,
    build_profile_yaml,
    make_test_snapshot,
)

from agent_runtime.application.agent_config import AgentConfigResolver, parse_agent_profile
from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import AgentConfigurationError
from agent_runtime.application.ports import ConfigDocument
from agent_runtime.application.run_service import RunService
from agent_runtime.domain.agent_config import (
    AgentId,
    AgentProfile,
    ModelConfig,
    profile_snapshot_audit_summary,
    profile_snapshot_from_json,
    profile_snapshot_to_json,
)
from agent_runtime.domain.tools import (
    PolicyDecision,
    PolicyEngine,
    RefusalCode,
    RiskTier,
    ToolRegistry,
    ToolSelection,
    ToolSpec,
)
from agent_runtime.infrastructure.mcp_readiness import ProfileMcpReadinessProbe


def _parse(content: str, default_model: ModelConfig | None = None) -> AgentProfile:
    return parse_agent_profile(
        content,
        requested_agent_id=AgentId("default"),
        data_id="agent.profile.default",
        registry=TEST_REGISTRY,
        default_model=default_model if default_model is not None else TEST_DEFAULT_MODEL,
    )


def _valid_profile_mapping(
    *,
    model: object = None,
    mcp_servers: object = None,
    tools: object = None,
    agent_card_url: object = None,
) -> str:
    mapping: dict[str, object] = {
        "id": "default",
        "name": "Profile test agent",
        "prompt": {"key": TEST_PROMPT_KEY, "label": "latest"},
        "skills": [],
        "output_schema": TEST_OUTPUT_SCHEMA,
    }
    if model is not None:
        mapping["model"] = model
    if mcp_servers is not None:
        mapping["mcp_servers"] = mcp_servers
    if tools is not None:
        mapping["tools"] = tools
    if agent_card_url is not None:
        mapping["agent_card_url"] = agent_card_url
    return str(yaml.safe_dump(mapping, sort_keys=False))


async def test_profile_parses_servers_tools_and_model_with_env_defaults() -> None:
    env_model = ModelConfig(name="env-model", thinking=True, temperature=0.7)

    profile = _parse(
        _valid_profile_mapping(
            mcp_servers=["filesystem"],
            tools=["search_nodes"],
            model={"name": "alt-model", "thinking": False, "temperature": 0.2},
        ),
        env_model,
    )

    assert profile.model == ModelConfig(name="alt-model", thinking=False, temperature=0.2)
    assert profile.mcp_servers == ("filesystem",)
    assert profile.tools == ("search_nodes",)

    inherited = _parse(_valid_profile_mapping(model={"name": "alt-model"}), env_model)
    assert inherited.model == ModelConfig(name="alt-model", thinking=True, temperature=0.7)

    string_model = _parse(_valid_profile_mapping(model="alt-model"), env_model)
    assert string_model.model == ModelConfig(name="alt-model", thinking=True, temperature=0.7)

    defaults = _parse(_valid_profile_mapping(), env_model)
    assert defaults.model == env_model
    assert defaults.mcp_servers == ()
    assert defaults.tools == ()
    assert defaults.agent_card_url is None

    external = _parse(
        _valid_profile_mapping(
            agent_card_url="http://external-a2a:9000/.well-known/agent-card.json"
        ),
        env_model,
    )
    assert external.agent_card_url == "http://external-a2a:9000/.well-known/agent-card.json"


def test_server_selection_never_exposes_a_runtime_owned_tool() -> None:
    runtime_spec = TEST_REGISTRY.get("delegate_to_agent")
    assert runtime_spec is not None
    assert runtime_spec.runtime is True
    assert TEST_REGISTRY.runtime_server_ids == frozenset({"runtime"})
    selection = ToolSelection(servers=frozenset({"runtime"}))

    assert selection.selects(runtime_spec) is False
    engine = PolicyEngine(TEST_REGISTRY, selection)
    evaluation = engine.evaluate("delegate_to_agent")
    assert evaluation.selected is False
    assert evaluation.decision is PolicyDecision.DENY
    assert evaluation.reason == "not_selected_by_profile"
    assert engine.exposed_tool_names("runtime") == frozenset()


@pytest.mark.parametrize(
    ("content", "expected_fragment"),
    [
        (_valid_profile_mapping(mcp_servers=["ghost"]), "unknown MCP server 'ghost'"),
        (
            _valid_profile_mapping(mcp_servers=["runtime"]),
            "runtime-owned server 'runtime'",
        ),
        (_valid_profile_mapping(tools=["write_file"]), "unknown Tool 'write_file'"),
        (
            _valid_profile_mapping(mcp_servers=["filesystem", "filesystem"]),
            "duplicate name 'filesystem'",
        ),
        (
            _valid_profile_mapping(tools=["search_nodes", "search_nodes"]),
            "duplicate name 'search_nodes'",
        ),
        (
            _valid_profile_mapping(model={"name": "alt-model", "api_key": "sk-secret"}),
            "secret-like field 'model.api_key'",
        ),
        (
            _valid_profile_mapping(model={"temperature": 3}),
            "temperature",
        ),
        (
            _valid_profile_mapping(model={"temperature": "hot"}),
            "temperature",
        ),
        (
            _valid_profile_mapping(model={"thinking": "yes"}),
            "thinking",
        ),
        (
            _valid_profile_mapping(model={"name": "  "}),
            "model.name",
        ),
        (
            _valid_profile_mapping(agent_card_url="ftp://external-a2a/card.json"),
            "agent_card_url",
        ),
        (
            _valid_profile_mapping(agent_card_url="/relative/card.json"),
            "agent_card_url",
        ),
        (
            _valid_profile_mapping(agent_card_url="   "),
            "agent_card_url",
        ),
        (
            _valid_profile_mapping(agent_card_url=123),
            "agent_card_url",
        ),
        (
            "id: default\nprompt:\n  key: unit-prompt\n  label: latest\n"
            "skills: []\noutput_schema:\n  type: object\napi_key: sk-secret\n",
            "secret-like field 'api_key'",
        ),
    ],
)
def test_profile_rejects_unknown_or_secret_config_with_structured_errors(
    content: str, expected_fragment: str
) -> None:
    with pytest.raises(AgentConfigurationError) as exc_info:
        _parse(content)

    error = exc_info.value
    assert error.code == "agent_profile_invalid"
    assert "agent.profile.default" in error.message
    assert expected_fragment in error.message
    assert "sk-secret" not in error.message


def test_secret_like_fields_anywhere_in_profile_including_output_schema_are_rejected() -> None:
    schema = {
        "type": "object",
        "properties": {"api_key": {"type": "string"}},
        "required": ["api_key"],
    }
    content = build_profile_yaml(
        agent_id="default",
        prompt={"key": TEST_PROMPT_KEY, "label": "latest"},
        output_schema=schema,
    )

    with pytest.raises(AgentConfigurationError) as exc_info:
        _parse(content)

    error = exc_info.value
    assert error.code == "agent_profile_invalid"
    assert "output_schema.properties.api_key" in error.message


def test_policy_selection_intersects_git_policy_without_weakening_decisions() -> None:
    registry = ToolRegistry(
        [
            ToolSpec(
                name="fs_read",
                server_id="filesystem",
                risk_tier=RiskTier.READ_ONLY,
                policy=PolicyDecision.ALLOW,
            ),
            ToolSpec(
                name="fs_write",
                server_id="filesystem",
                risk_tier=RiskTier.NON_IDEMPOTENT_WRITE,
                policy=PolicyDecision.REQUIRE_APPROVAL,
                verifier="filesystem.fs_read",
            ),
            ToolSpec(
                name="fs_denied",
                server_id="filesystem",
                risk_tier=RiskTier.READ_ONLY,
                policy=PolicyDecision.DENY,
            ),
            ToolSpec(
                name="fs_human",
                server_id="filesystem",
                risk_tier=RiskTier.HUMAN_ONLY,
                policy=PolicyDecision.HUMAN_ONLY,
            ),
            ToolSpec(
                name="memory_read",
                server_id="memory",
                risk_tier=RiskTier.READ_ONLY,
                policy=PolicyDecision.ALLOW,
            ),
        ]
    )
    server_selection = ToolSelection(servers=frozenset({"filesystem"}))
    engine = PolicyEngine(registry, server_selection)

    assert engine.exposed_tool_names("filesystem") == frozenset({"fs_read", "fs_write"})
    assert engine.exposed_tool_names("memory") == frozenset()
    assert engine.evaluate("memory_read").decision is PolicyDecision.DENY
    assert engine.evaluate("memory_read").reason == "not_selected_by_profile"
    refusal = engine.refusal(engine.evaluate("memory_read"))
    assert refusal.code is RefusalCode.TOOL_UNAVAILABLE

    explicit_tools = PolicyEngine(
        registry,
        ToolSelection(tools=frozenset({"fs_denied", "fs_human", "fs_write", "memory_read"})),
    )
    decisions = {item.name: item for item in explicit_tools.decisions()}
    assert decisions["fs_denied"].selected is True
    assert decisions["fs_denied"].decision is PolicyDecision.DENY
    assert decisions["fs_denied"].reason == "policy_denied"
    assert decisions["fs_human"].decision is PolicyDecision.HUMAN_ONLY
    assert decisions["fs_write"].decision is PolicyDecision.REQUIRE_APPROVAL
    assert decisions["memory_read"].decision is PolicyDecision.ALLOW
    assert decisions["memory_read"].reason == "allowed"
    assert decisions["fs_read"].selected is False
    assert decisions["fs_read"].decision is PolicyDecision.DENY
    assert decisions["fs_read"].reason == "not_selected_by_profile"


async def test_resolver_snapshots_selected_tools_model_decisions_and_audit_summary() -> None:
    source = make_test_config_source()
    source.configs["agent.profile.default"] = ConfigDocument(
        data_id="agent.profile.default",
        group="DEFAULT_GROUP",
        namespace="public",
        content=build_profile_yaml(
            agent_id="default",
            name="Restricted agent",
            prompt={"key": TEST_PROMPT_KEY, "label": "latest"},
            skills=[],
            output_schema=NOTES_OUTPUT_SCHEMA,
            tools=["read_text_file"],
            model={"name": "alt-model"},
        ),
        md5="profile-md5",
        config_type="yaml",
    )
    resolver = AgentConfigResolver(
        source,
        registry=TEST_REGISTRY,
        default_model=ModelConfig(name="env-model", thinking=True, temperature=0.4),
        mcp_servers=TEST_MCP_SERVERS,
    )

    snapshot = await resolver.resolve(AgentId("default"))
    restored = profile_snapshot_from_json(profile_snapshot_to_json(snapshot))

    assert snapshot == restored
    assert snapshot.model == ModelConfig(name="alt-model", thinking=True, temperature=0.4)
    assert snapshot.mcp_servers == ()
    assert snapshot.tools == ("read_text_file",)
    assert snapshot.required_servers == ("filesystem",)
    decisions = {item.name: item for item in snapshot.tool_decisions}
    assert decisions["read_text_file"].selected is True
    assert decisions["read_text_file"].decision is PolicyDecision.ALLOW
    assert decisions["list_directory"].selected is False
    assert decisions["list_directory"].decision is PolicyDecision.DENY
    assert decisions["list_directory"].reason == "not_selected_by_profile"
    assert decisions["search_nodes"].selected is False
    assert decisions["create_entities"].decision is PolicyDecision.DENY

    summary = profile_snapshot_audit_summary(snapshot)
    assert summary["model"] == {"name": "alt-model", "thinking": True, "temperature": 0.4}
    assert summary["required_servers"] == ["filesystem"]
    summary_tools = cast(list[dict[str, object]], summary["tool_decisions"])
    assert (
        next(item for item in summary_tools if item["name"] == "read_text_file")["decision"]
        == "allow"
    )
    summary_text = json.dumps(summary, ensure_ascii=False)
    assert "UNIT_PROMPT_MARKER" not in summary_text
    assert "properties" not in summary_text
    assert "sk-secret" not in summary_text


def _coordinator_profile_yaml() -> str:
    return build_profile_yaml(
        agent_id="coordinator",
        name="Coordinator",
        prompt={"key": TEST_PROMPT_KEY, "label": "latest"},
        skills=[],
        output_schema=NOTES_OUTPUT_SCHEMA,
        tools=["delegate_to_agent"],
    )


async def test_resolver_treats_runtime_delegate_tool_as_selected_without_mcp_endpoint() -> None:
    source = make_test_config_source()
    source.configs["agent.profile.coordinator"] = make_profile_document(
        "coordinator", _coordinator_profile_yaml(), md5="coordinator-md5"
    )
    resolver = make_test_resolver(source)

    snapshot = await resolver.resolve(AgentId("coordinator"))

    assert snapshot.tools == ("delegate_to_agent",)
    assert snapshot.mcp_servers == ()
    assert snapshot.required_servers == ()
    decisions = {item.name: item for item in snapshot.tool_decisions}
    assert decisions["delegate_to_agent"].selected is True
    assert decisions["delegate_to_agent"].decision is PolicyDecision.ALLOW
    assert decisions["read_text_file"].decision is PolicyDecision.DENY
    assert decisions["read_text_file"].reason == "not_selected_by_profile"


async def test_readiness_skips_runtime_delegate_tool_that_has_no_mcp_endpoint() -> None:
    source = make_test_config_source()
    source.configs["agent.profile.coordinator"] = make_profile_document(
        "coordinator", _coordinator_profile_yaml()
    )
    probe = ProfileMcpReadinessProbe(
        resolver=make_test_resolver(source),
        agent_id=AgentId("coordinator"),
        server_urls={
            "filesystem": f"http://127.0.0.1:{_unused_port()}/mcp",
            "memory": f"http://127.0.0.1:{_unused_port()}/mcp",
        },
        timeout_s=0.05,
    )

    assert await probe.check_servers() == {}


async def test_resolver_reports_missing_endpoint_for_selected_mcp_server() -> None:
    source = make_test_config_source()
    resolver = AgentConfigResolver(
        source,
        registry=TEST_REGISTRY,
        default_model=TEST_DEFAULT_MODEL,
        mcp_servers={"filesystem": TEST_MCP_SERVERS["filesystem"]},
    )

    with pytest.raises(AgentConfigurationError) as exc_info:
        await resolver.resolve(AgentId("default"))

    error = exc_info.value
    assert error.code == "mcp_server_unavailable"
    assert "memory" in error.message
    assert "Agent Profile 'default'" in error.message


async def test_resolver_reports_unsupported_endpoint_scheme_as_unavailable() -> None:
    source = make_test_config_source()
    resolver = AgentConfigResolver(
        source,
        registry=TEST_REGISTRY,
        default_model=TEST_DEFAULT_MODEL,
        mcp_servers={
            "filesystem": "ws://mcp-filesystem:3001/mcp",
            "memory": TEST_MCP_SERVERS["memory"],
        },
    )

    with pytest.raises(AgentConfigurationError) as exc_info:
        await resolver.resolve(AgentId("default"))

    error = exc_info.value
    assert error.code == "mcp_server_unavailable"
    assert "filesystem" in error.message
    assert "unsupported endpoint" in error.message


async def test_run_created_audit_includes_model_and_tool_decisions_without_text_or_secrets() -> (
    None
):
    clock = FakeClock()
    repository = InMemoryRunRepository(clock)
    ids = SequentialIdGenerator()
    audit_repository = InMemoryAuditRepository()
    audit = AuditService(audit_repository, clock)
    source = make_test_config_source()
    source.configs["agent.profile.default"] = ConfigDocument(
        data_id="agent.profile.default",
        group="DEFAULT_GROUP",
        namespace="public",
        content=build_profile_yaml(
            agent_id="default",
            name="Audited agent",
            prompt={"key": TEST_PROMPT_KEY, "label": "latest"},
            skills=[],
            output_schema=NOTES_OUTPUT_SCHEMA,
            mcp_servers=["filesystem"],
            tools=["search_nodes"],
            model={"name": "alt-model", "temperature": 0.1},
        ),
        md5="profile-md5",
        config_type="yaml",
    )
    service = RunService(
        repository,
        clock,
        ids,
        audit,
        source,
        make_test_resolver(source),
        AgentId("default"),
    )

    result = await service.submit(task="Read notes", idempotency_key="audit-tools-key")

    event = audit_repository.events[0]
    payload = event.payload
    assert payload["agent_id"] == "default"
    assert payload["model"] == {"name": "alt-model", "thinking": False, "temperature": 0.1}
    summary = cast(dict[str, object], payload["profile_snapshot"])
    assert summary["model"] == payload["model"]
    assert summary["mcp_servers"] == ["filesystem"]
    assert summary["tools"] == ["search_nodes"]
    assert summary["required_servers"] == ["filesystem", "memory"]
    decisions = {
        cast(dict[str, object], item)["name"]: cast(dict[str, object], item)
        for item in cast(list[object], summary["tool_decisions"])
    }
    assert decisions["search_nodes"]["decision"] == "allow"
    assert decisions["search_nodes"]["selected"] is True
    assert decisions["create_entities"]["decision"] == "deny"
    assert decisions["create_entities"]["reason"] == "not_selected_by_profile"
    text = json.dumps(payload, ensure_ascii=False)
    assert "UNIT_PROMPT_MARKER" not in text
    assert "properties" not in text
    assert "api_key" not in text.lower()
    assert result.created is True


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def test_readiness_probes_only_mcp_servers_selected_by_container_profile() -> None:
    source = make_test_config_source()
    source.configs["agent.profile.default"] = ConfigDocument(
        data_id="agent.profile.default",
        group="DEFAULT_GROUP",
        namespace="public",
        content=build_profile_yaml(
            agent_id="default",
            name="Filesystem only",
            prompt={"key": TEST_PROMPT_KEY, "label": "latest"},
            skills=[],
            output_schema=TEST_OUTPUT_SCHEMA,
            mcp_servers=["filesystem"],
        ),
        config_type="yaml",
    )
    resolver = make_test_resolver(source)
    probe = ProfileMcpReadinessProbe(
        resolver=resolver,
        agent_id=AgentId("default"),
        server_urls={
            "filesystem": f"http://127.0.0.1:{_unused_port()}/mcp",
            "memory": f"http://127.0.0.1:{_unused_port()}/mcp",
        },
        timeout_s=0.05,
    )

    checks = await probe.check_servers()
    assert set(checks) == {"mcp_filesystem"}
    assert checks == {"mcp_filesystem": False}

    source.available = False
    fallback = await probe.check_servers()
    assert set(fallback) == {"mcp_filesystem", "mcp_memory"}

    source.available = True
    source.configs["agent.profile.default"] = ConfigDocument(
        data_id="agent.profile.default",
        group="DEFAULT_GROUP",
        namespace="public",
        content=build_profile_yaml(
            agent_id="default",
            name="Broken profile",
            prompt={"key": TEST_PROMPT_KEY, "label": "latest"},
            skills=[],
            output_schema=TEST_OUTPUT_SCHEMA,
            tools=["missing_tool"],
        ),
        config_type="yaml",
    )
    assert await probe.check_servers() == {"agent_profile": False}


def test_snapshot_fixture_includes_model_and_tool_decisions() -> None:
    snapshot = make_test_snapshot(mcp_servers=(), tools=("read_text_file",))

    assert snapshot.model == TEST_DEFAULT_MODEL
    assert snapshot.required_servers == ("filesystem",)
    assert snapshot.tool_decisions
    assert snapshot.tool_decisions[0].decision is PolicyDecision.ALLOW


def test_missing_new_snapshot_fields_are_rejected_as_legacy() -> None:
    payload = profile_snapshot_to_json(make_test_snapshot())
    without_model = {key: value for key, value in payload.items() if key != "model"}
    with pytest.raises(ValueError, match="model"):
        profile_snapshot_from_json(without_model)
