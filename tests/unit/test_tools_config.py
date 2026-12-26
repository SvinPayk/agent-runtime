"""Tool registry contract tests: YAML config pins the read-only filesystem allowlist."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_runtime.domain.tools import PolicyDecision, RiskTier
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


def test_repository_registry_allowlists_only_read_filesystem_tools() -> None:
    config = load_tools_config(REPO_ROOT / "config" / "tools.yaml")

    assert [server.id for server in config.servers] == ["filesystem"]
    assert config.allowed_tool_names("filesystem") == EXPECTED_FILESYSTEM_TOOLS
    for tool in config.servers[0].tools:
        assert tool.risk_tier is RiskTier.READ_ONLY
        assert tool.policy is PolicyDecision.ALLOW


def test_repository_registry_exposes_no_write_or_unknown_tools() -> None:
    config = load_tools_config(REPO_ROOT / "config" / "tools.yaml")

    allowed = config.allowed_tool_names("filesystem")
    for forbidden in (
        "write_file",
        "append_file",
        "edit_file",
        "delete_file",
        "move_file",
        "create_directory",
        "read_file",
        "read_media_file",
        "list_directory_with_sizes",
        "list_allowed_directories",
    ):
        assert forbidden not in allowed


def test_allowed_tool_names_is_deny_by_default() -> None:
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
                        },
                        {"name": "delete_file", "risk_tier": "read_only", "policy": "deny"},
                        {"name": "secret_tool", "risk_tier": "human_only", "policy": "human_only"},
                        {
                            "name": "create_entities",
                            "risk_tier": "non_idempotent_write",
                            "policy": "require_approval",
                        },
                    ],
                }
            ]
        }
    )

    assert config.allowed_tool_names("filesystem") == frozenset({"read_text_file"})


def test_unknown_server_has_no_allowed_tools() -> None:
    config = load_tools_config(REPO_ROOT / "config" / "tools.yaml")

    assert config.allowed_tool_names("mcp-memory") == frozenset()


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


def test_config_rejects_duplicate_tool_names_and_unknown_fields() -> None:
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


def test_load_tools_config_reports_missing_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_tools_config(tmp_path / "missing.yaml")
