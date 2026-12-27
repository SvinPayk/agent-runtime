"""MCP readiness probes: check configured MCP Servers selected by the container profile."""

import asyncio
from collections.abc import Mapping

from pydantic_ai.mcp import MCPToolset

from agent_runtime.application.agent_config import AgentConfigResolver
from agent_runtime.application.errors import (
    AgentConfigurationError,
    ConfigurationUnavailableError,
)
from agent_runtime.application.ports import DependencyProbe
from agent_runtime.domain.agent_config import AgentId


class McpReadinessProbe:
    """DependencyProbe adapter for one MCP Server over Streamable HTTP."""

    def __init__(self, *, server_id: str, url: str, timeout_s: float) -> None:
        self._server_id = server_id
        self._url = url
        self._timeout_s = timeout_s

    async def check(self) -> bool:
        """Return True when the MCP Server completes a tools/list round trip in time."""
        toolset: MCPToolset[None] = MCPToolset(
            self._url,
            id=f"{self._server_id}-readiness",
            include_instructions=False,
            tool_error_behavior="failed",
            cache_tools=False,
        )
        try:
            async with asyncio.timeout(self._timeout_s):
                async with toolset:
                    tools = await toolset.list_tools()
        # Any transport or protocol failure simply means the dependency is not ready.
        except Exception:
            return False
        return len(tools) > 0


class ProfileMcpReadinessProbe:
    """Probes MCP Servers selected by the container's default Agent Profile.

    When the profile cannot be resolved (for example Nacos is down), falls back to every MCP
    Server with a configured endpoint so an outage in one dependency does not hide the state of
    the others in `/ready`.
    """

    def __init__(
        self,
        *,
        resolver: AgentConfigResolver,
        agent_id: AgentId,
        server_urls: Mapping[str, str],
        timeout_s: float,
    ) -> None:
        self._resolver = resolver
        self._agent_id = agent_id
        self._server_urls = dict(server_urls)
        self._timeout_s = timeout_s

    async def _selected_servers(self) -> tuple[str, ...] | None:
        try:
            return await self._resolver.resolve_required_servers(self._agent_id)
        except ConfigurationUnavailableError:
            return None
        except AgentConfigurationError as exc:
            if exc.code == "agent_profile_not_found":
                return None
            raise

    async def check_servers(self) -> dict[str, bool]:
        """Return one `mcp_<server_id>` readiness result per required/configured MCP Server."""
        try:
            selected = await self._selected_servers()
        except AgentConfigurationError:
            return {"agent_profile": False}
        servers = tuple(self._server_urls) if selected is None else selected
        if not servers:
            return {}

        async def check_one(server_id: str) -> bool:
            url = self._server_urls.get(server_id, "").strip()
            if not url:
                return False
            probe = McpReadinessProbe(server_id=server_id, url=url, timeout_s=self._timeout_s)
            return await probe.check()

        results = await asyncio.gather(*(check_one(server_id) for server_id in servers))
        return {f"mcp_{server_id}": ok for server_id, ok in zip(servers, results, strict=True)}


class RuntimeReadinessProbe:
    """Aggregates database, selected MCP Servers and Nacos into one `/ready` response."""

    def __init__(
        self,
        *,
        database: DependencyProbe,
        nacos: DependencyProbe,
        mcp: ProfileMcpReadinessProbe,
    ) -> None:
        self._database = database
        self._nacos = nacos
        self._mcp = mcp

    async def check(self) -> dict[str, bool]:
        """Return ordered named checks: database, selected MCP Servers, then nacos."""
        database, nacos, mcp_results = await asyncio.gather(
            self._database.check(),
            self._nacos.check(),
            self._mcp.check_servers(),
        )
        results: dict[str, bool] = {"database": database}
        results.update(mcp_results)
        results["nacos"] = nacos
        return results
