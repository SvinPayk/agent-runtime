"""Loading and validation of the git-tracked tool registry (`config/tools.yaml`)."""

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent_runtime.domain.tools import (
    RESERVED_TOOL_NAMES,
    WRITE_RISK_TIERS,
    PolicyDecision,
    PolicyEngine,
    RiskTier,
    ToolRegistry,
    ToolSpec,
)


class ToolPolicyConfig(BaseModel):
    """Registry entry for a single Tool."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    risk_tier: RiskTier
    policy: PolicyDecision
    verify: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _validate_verifier_and_name(self) -> "ToolPolicyConfig":
        if self.name in RESERVED_TOOL_NAMES:
            raise ValueError(f"tool name '{self.name}' is reserved for the runtime")
        if self.name != self.name.strip():
            raise ValueError("tool name must not have surrounding whitespace")
        if self.risk_tier in WRITE_RISK_TIERS:
            if self.verify is None or not self.verify.strip():
                raise ValueError(
                    f"write tool '{self.name}' must declare a non-blank 'verify' verifier"
                )
        elif self.verify is not None:
            raise ValueError(f"verifier is only allowed for write tools, not '{self.name}'")
        return self


class McpServerConfig(BaseModel):
    """Registry entries grouped by Server id (MCP or runtime-owned)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    runtime: bool = False
    tools: list[ToolPolicyConfig]

    @model_validator(mode="after")
    def _tool_names_are_unique(self) -> "McpServerConfig":
        names = [tool.name for tool in self.tools]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate tool names in server '{self.id}'")
        return self


class ToolsConfig(BaseModel):
    """Whole tool registry; deny-by-default means only listed tools are known."""

    model_config = ConfigDict(extra="forbid")

    servers: list[McpServerConfig]

    @model_validator(mode="after")
    def _server_ids_and_tool_names_are_unique(self) -> "ToolsConfig":
        ids = [server.id for server in self.servers]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate server ids in tool registry")
        names = [tool.name for server in self.servers for tool in server.tools]
        if len(names) != len(set(names)):
            raise ValueError("duplicate tool names across servers in tool registry")
        return self

    def to_registry(self) -> ToolRegistry:
        """Convert the validated boundary config into the domain ToolRegistry."""
        return ToolRegistry(
            ToolSpec(
                name=tool.name,
                server_id=server.id,
                risk_tier=tool.risk_tier,
                policy=tool.policy,
                verifier=tool.verify,
                runtime=server.runtime,
            )
            for server in self.servers
            for tool in server.tools
        )

    def policy_engine(self) -> PolicyEngine:
        """Build the pure policy engine over this registry."""
        return PolicyEngine(self.to_registry())


def load_tools_config(path: Path) -> ToolsConfig:
    """Read and validate the YAML tool registry."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return ToolsConfig.model_validate(raw)
