"""Tool registry contract tests: YAML config pins filesystem reads and memory policy."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_runtime.domain.tools import (
    PolicyDecision,
    PolicyEngine,
    RiskTier,
    ToolRegistry,
    ToolSelection,
    ToolSpec,
    required_server_ids,
)
from agent_runtime.infrastructure.tools_config import ToolsConfig, load_tools_config

REPO_ROOT = Path(__file__).resolve().parents[2]
EXPECTED_FILESYSTEM_TOOLS = {
    "list_directory",
    "directory_tree",
    "search_files",
    "read_text_file",
    "read_multiple_files",
    "get_file_info",
}
EXPECTED_MEMORY_READS = {"search_nodes", "open_nodes", "read_graph"}
EXPECTED_MEMORY_WRITES = {"create_entities", "add_observations"}


def test_repository_registry_declares_filesystem_and_memory_policies() -> None:
    config = load_tools_config(REPO_ROOT / "config" / "tools.yaml")
    engine = PolicyEngine(config.to_registry())

    assert [server.id for server in config.servers] == ["filesystem", "memory", "runtime"]
    assert engine.exposed_tool_names("filesystem") == EXPECTED_FILESYSTEM_TOOLS
    assert engine.exposed_tool_names("memory") == EXPECTED_MEMORY_READS | EXPECTED_MEMORY_WRITES
    assert engine.exposed_tool_names("runtime") == frozenset({"delegate_to_agent", "ask_human"})

    registry = config.to_registry()
    delegate = registry.get("delegate_to_agent")
    assert delegate is not None
    assert delegate.server_id == "runtime"
    assert delegate.runtime is True
    assert delegate.risk_tier is RiskTier.IDEMPOTENT_WRITE
    assert delegate.policy is PolicyDecision.ALLOW
    assert delegate.verifier == "delegate_to_agent"
    ask_human = registry.get("ask_human")
    assert ask_human is not None
    assert ask_human.server_id == "runtime"
    assert ask_human.runtime is True
    assert ask_human.risk_tier is RiskTier.READ_ONLY
    assert ask_human.policy is PolicyDecision.ALLOW
    assert ask_human.verifier is None
    for name in EXPECTED_FILESYSTEM_TOOLS | EXPECTED_MEMORY_READS:
        spec = registry.get(name)
        assert spec is not None
        assert spec.risk_tier is RiskTier.READ_ONLY
        assert spec.policy is PolicyDecision.ALLOW
        assert spec.verifier is None

    for name in EXPECTED_MEMORY_WRITES:
        spec = registry.get(name)
        assert spec is not None
        assert spec.risk_tier is RiskTier.NON_IDEMPOTENT_WRITE
        assert spec.policy is PolicyDecision.REQUIRE_APPROVAL
        assert spec.verifier is not None


def test_runtime_server_ids_follow_explicit_runtime_flag_only() -> None:
    registry = ToolRegistry(
        [
            ToolSpec(
                name="fake_runtime_tool",
                server_id="runtime",
                risk_tier=RiskTier.READ_ONLY,
                policy=PolicyDecision.ALLOW,
            ),
            ToolSpec(
                name="real_runtime_tool",
                server_id="in-process",
                risk_tier=RiskTier.READ_ONLY,
                policy=PolicyDecision.ALLOW,
                runtime=True,
            ),
        ]
    )

    assert registry.runtime_server_ids == frozenset({"in-process"})
    assert required_server_ids(registry, ToolSelection(tools=frozenset({"fake_runtime_tool"}))) == (
        "runtime",
    )
    assert (
        required_server_ids(registry, ToolSelection(tools=frozenset({"real_runtime_tool"}))) == ()
    )


def test_repository_registry_hides_unregistered_filesystem_and_memory_tools() -> None:
    registry = load_tools_config(REPO_ROOT / "config" / "tools.yaml").to_registry()
    engine = PolicyEngine(registry)

    for forbidden in (
        "write_file",
        "append_file",
        "edit_file",
        "delete_file",
        "move_file",
        "create_directory",
        "delete_directory",
        "copy_file",
        "read_file",
        "read_media_file",
        "list_directory_with_sizes",
        "list_allowed_directories",
        "create_relations",
        "delete_entities",
        "delete_observations",
        "delete_relations",
    ):
        assert registry.get(forbidden) is None
        assert engine.evaluate(forbidden).decision is PolicyDecision.DENY
        assert not engine.is_exposed(forbidden)


def test_exposed_tools_include_allow_and_require_approval_but_not_deny_or_human_only() -> None:
    config = ToolsConfig.model_validate(
        {
            "servers": [
                {
                    "id": "filesystem",
                    "tools": [
                        {"name": "read_text_file", "risk_tier": "read_only", "policy": "allow"},
                        {
                            "name": "write_file",
                            "risk_tier": "non_idempotent_write",
                            "policy": "allow",
                            "verify": "read_text_file",
                        },
                        {"name": "delete_file", "risk_tier": "read_only", "policy": "deny"},
                        {"name": "secret_tool", "risk_tier": "human_only", "policy": "human_only"},
                        {
                            "name": "create_entities",
                            "risk_tier": "non_idempotent_write",
                            "policy": "require_approval",
                            "verify": "open_nodes",
                        },
                    ],
                }
            ]
        }
    )
    engine = PolicyEngine(config.to_registry())

    assert engine.exposed_tool_names("filesystem") == frozenset(
        {"read_text_file", "write_file", "create_entities"}
    )
    assert engine.evaluate("delete_file").decision is PolicyDecision.DENY
    assert engine.evaluate("secret_tool").decision is PolicyDecision.HUMAN_ONLY


def test_unknown_server_has_no_exposed_tools() -> None:
    config = load_tools_config(REPO_ROOT / "config" / "tools.yaml")
    engine = PolicyEngine(config.to_registry())

    assert engine.exposed_tool_names("unknown-server") == frozenset()


def test_config_rejects_unknown_risk_tier_or_policy() -> None:
    with pytest.raises(ValidationError):
        ToolsConfig.model_validate(
            {
                "servers": [
                    {
                        "id": "filesystem",
                        "tools": [
                            {"name": "read_text_file", "risk_tier": "readonly", "policy": "allow"}
                        ],
                    }
                ]
            }
        )
    with pytest.raises(ValidationError):
        ToolsConfig.model_validate(
            {
                "servers": [
                    {
                        "id": "filesystem",
                        "tools": [
                            {"name": "read_text_file", "risk_tier": "read_only", "policy": "permit"}
                        ],
                    }
                ]
            }
        )


def test_config_requires_verifier_for_write_tools_and_rejects_it_on_reads() -> None:
    with pytest.raises(ValidationError):
        ToolsConfig.model_validate(
            {
                "servers": [
                    {
                        "id": "memory",
                        "tools": [
                            {
                                "name": "create_entities",
                                "risk_tier": "non_idempotent_write",
                                "policy": "require_approval",
                            }
                        ],
                    }
                ]
            }
        )
    with pytest.raises(ValidationError):
        ToolsConfig.model_validate(
            {
                "servers": [
                    {
                        "id": "memory",
                        "tools": [
                            {
                                "name": "create_entities",
                                "risk_tier": "non_idempotent_write",
                                "policy": "require_approval",
                                "verify": "  ",
                            }
                        ],
                    }
                ]
            }
        )
    with pytest.raises(ValidationError):
        ToolsConfig.model_validate(
            {
                "servers": [
                    {
                        "id": "memory",
                        "tools": [
                            {
                                "name": "read_graph",
                                "risk_tier": "read_only",
                                "policy": "allow",
                                "verify": "open_nodes",
                            }
                        ],
                    }
                ]
            }
        )


def test_config_rejects_duplicate_tool_names_reserved_names_and_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        ToolsConfig.model_validate(
            {
                "servers": [
                    {
                        "id": "filesystem",
                        "tools": [
                            {"name": "read_text_file", "risk_tier": "read_only", "policy": "allow"},
                            {"name": "read_text_file", "risk_tier": "read_only", "policy": "allow"},
                        ],
                    }
                ]
            }
        )
    with pytest.raises(ValidationError):
        ToolsConfig.model_validate(
            {
                "servers": [
                    {
                        "id": "filesystem",
                        "tools": [
                            {"name": "final_result", "risk_tier": "read_only", "policy": "allow"}
                        ],
                    }
                ]
            }
        )
    with pytest.raises(ValidationError):
        ToolsConfig.model_validate(
            {
                "servers": [
                    {
                        "id": "filesystem",
                        "tools": [
                            {
                                "name": "read_text_file",
                                "risk_tier": "read_only",
                                "policy": "allow",
                                "extra": True,
                            }
                        ],
                    }
                ]
            }
        )
    # Tool names are globally unique: two MCP servers cannot publish the same name.
    with pytest.raises(ValidationError):
        ToolsConfig.model_validate(
            {
                "servers": [
                    {
                        "id": "filesystem",
                        "tools": [
                            {"name": "read_text_file", "risk_tier": "read_only", "policy": "allow"}
                        ],
                    },
                    {
                        "id": "memory",
                        "tools": [
                            {"name": "read_text_file", "risk_tier": "read_only", "policy": "allow"}
                        ],
                    },
                ]
            }
        )


def test_s3_test_registry_keeps_production_policy_and_adds_allowed_stub_write() -> None:
    config = load_tools_config(REPO_ROOT / "config" / "tools.s3-test.yaml")
    engine = PolicyEngine(config.to_registry())

    assert [server.id for server in config.servers] == [
        "filesystem",
        "memory",
        "runtime",
        "ledgerstub",
    ]
    stub = engine.evaluate("stub_write")
    assert stub.decision is PolicyDecision.ALLOW
    assert stub.risk_tier is RiskTier.NON_IDEMPOTENT_WRITE
    assert stub.spec is not None
    assert stub.spec.verifier is not None
    assert engine.evaluate("create_entities").decision is PolicyDecision.REQUIRE_APPROVAL
    assert engine.evaluate("add_observations").decision is PolicyDecision.REQUIRE_APPROVAL
    assert engine.evaluate("delegate_to_agent").decision is PolicyDecision.ALLOW


def test_load_tools_config_reports_missing_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_tools_config(tmp_path / "missing.yaml")
