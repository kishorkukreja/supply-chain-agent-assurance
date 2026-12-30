"""Short, single-attempt connections from the guard proxy to the real MCP tool server."""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anyio
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
import mcp.types as types


LIST_TIMEOUT = 5.0  # seconds. A list is read before every call, and a change is a call and a read back of 20 s each.


# Loggers on the road to the tool server. When a reply cannot be read, the MCP library logs the failure with the reply's
# text in the message or, through pydantic, in the traceback, and httpx logs the server's own status line. "client" is the
# name the library's session code uses, outside the "mcp" tree. "mcp.shared" carries both sides of the proxy, and logs
# method names and errors that the tool server chooses.
SERVER_REPLY_LOGGERS = ("mcp.client", "mcp.shared", "client", "httpx2", "httpcore2")


def keep_replies_out_of_logs() -> None:
    """Stop these loggers and every logger under them from writing anything, to a log or to stderr.

    The guard says that a reply was unusable in its own words, and never with the reply's. Raising the level is what stops
    a record being made; no propagation and a null handler are for a handler someone attached below, and for Python's
    fallback that prints a warning to stderr when no handler is found.
    """
    for name in SERVER_REPLY_LOGGERS:
        logger = logging.getLogger(name)
        logger.setLevel(logging.CRITICAL + 1)
        logger.propagate = False
        if not any(isinstance(handler, logging.NullHandler) for handler in logger.handlers):
            logger.addHandler(logging.NullHandler())


class UpstreamError(RuntimeError):
    """The upstream call did not produce a usable, successful result."""


class UpstreamToolError(UpstreamError):
    """The tool server returned is_error. Its text is not kept."""


class Upstream:
    def __init__(self, url: str, key: str, timeout: float = 20.0):
        self.url = url
        self.key = key
        self.timeout = timeout
        keep_replies_out_of_logs()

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
            raise UpstreamToolError("the tool server returned an error result")
        return result

    def list_tools(self) -> types.ListToolsResult:
        """The tool server's one page of tools. A list with a next page is refused, since the rest is not read."""
        return anyio.run(self._list_tools)

    async def _list_tools(self) -> types.ListToolsResult:
        with anyio.fail_after(min(self.timeout, LIST_TIMEOUT)):
            async with self._connect() as client:
                # Not session.list_tools(): it drops a tool with an invalid x-mcp-header before the guard can
                # count it (so a second listing of a tool would pass), and it logs the server's own text.
                result = await client.session.send_request(types.ListToolsRequest(), types.ListToolsResult)
        if not isinstance(result, types.ListToolsResult):
            raise UpstreamError("the tool server returned an unsupported tool list")
        if result.next_cursor is not None:
            raise UpstreamError("the tool server's list has more than one page")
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
