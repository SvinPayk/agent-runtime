"""Loading and validation of the git-tracked tool registry (`config/tools.yaml`)."""

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent_runtime.domain.tools import PolicyDecision, RiskTier


class ToolPolicyConfig(BaseModel):
    """Registry entry for a single Tool."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    risk_tier: RiskTier
    policy: PolicyDecision


class McpServerConfig(BaseModel):
    """Registry entries grouped by MCP Server id."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    tools: list[ToolPolicyConfig]

    @model_validator(mode="after")
    def _tool_names_are_unique(self) -> "McpServerConfig":
        names = [tool.name for tool in self.tools]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate tool names in server '{self.id}'")
        return self


class ToolsConfig(BaseModel):
    """Whole tool registry; deny-by-default means only listed allowed tools exist."""

    model_config = ConfigDict(extra="forbid")

    servers: list[McpServerConfig]

    @model_validator(mode="after")
    def _server_ids_are_unique(self) -> "ToolsConfig":
        ids = [server.id for server in self.servers]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate server ids in tool registry")
        return self

    def allowed_tool_names(self, server_id: str) -> frozenset[str]:
        """Return tools of a server that may be exposed to the model.

        S1 exposes only explicitly allowed read-only tools; write tools,
        denied tools and tools of unknown servers are hidden.
        """
        for server in self.servers:
            if server.id != server_id:
                continue
            return frozenset(
                tool.name
                for tool in server.tools
                if tool.policy is PolicyDecision.ALLOW and tool.risk_tier is RiskTier.READ_ONLY
            )
        return frozenset()


def load_tools_config(path: Path) -> ToolsConfig:
    """Read and validate the YAML tool registry."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return ToolsConfig.model_validate(raw)
