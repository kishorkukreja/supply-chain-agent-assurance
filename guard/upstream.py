"""Short, single-attempt connections from the guard proxy to the real MCP tool server."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anyio
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
import mcp.types as types


class UpstreamError(RuntimeError):
    """The upstream call did not produce a usable, successful result."""


class UpstreamToolError(UpstreamError):
    """The tool server returned is_error; only a failed read may show its text to the agent."""

    def __init__(self, result: types.CallToolResult):
        super().__init__("the tool server returned an error result")
        self.server_text = "\n".join(part.text for part in result.content if isinstance(part, types.TextContent))


class Upstream:
    def __init__(self, url: str, key: str, timeout: float = 20.0):
        self.url = url
        self.key = key
        self.timeout = timeout

    def call(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        """Run in guarded_call's worker thread. session.call_tool sends exactly one tools/call request."""
        return anyio.run(self._call, name, arguments)

    async def _call(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        with anyio.fail_after(self.timeout):
            async with self._connect() as client:
                result = await client.session.call_tool(name, arguments)
        if not isinstance(result, types.CallToolResult) or result.result_type != "complete":
            raise UpstreamError("the tool server returned an unsupported result")
        if result.is_error:
            raise UpstreamToolError(result)
        return result

    def list_tools(self) -> types.ListToolsResult:
        return anyio.run(self._list_tools)

    async def _list_tools(self) -> types.ListToolsResult:
        with anyio.fail_after(self.timeout):
            async with self._connect() as client:
                result = await client.session.list_tools()
        if not isinstance(result, types.ListToolsResult):
            raise UpstreamError("the tool server returned an unsupported tool list")
        return result

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[Client]:
        # No environment proxy or redirect ever gets a chance to carry the tool-server key elsewhere.
        # anyio.fail_after(self.timeout) is the one time limit for the whole exchange.
        async with httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {self.key}"}, trust_env=False, follow_redirects=False, timeout=None,
        ) as http:
            async with Client(
                streamable_http_client(self.url, http_client=http), validate_tool_results=False,
            ) as client:
                yield client
