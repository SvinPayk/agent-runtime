"""MCP readiness probe: verifies the Streamable HTTP MCP Server answers tools/list."""

import asyncio

from pydantic_ai.mcp import MCPToolset


class McpReadinessProbe:
    """DependencyProbe adapter for an MCP Server over Streamable HTTP."""

    def __init__(self, url: str, timeout_s: float) -> None:
        self._url = url
        self._timeout_s = timeout_s

    async def check(self) -> bool:
        """Return True when the MCP Server completes a tools/list round trip in time."""
        toolset: MCPToolset[None] = MCPToolset(
            self._url,
            id="filesystem-readiness",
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
