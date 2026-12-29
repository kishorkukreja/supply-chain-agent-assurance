"""Attack-only tool servers: what a careless or malicious client server might offer. In process, on localhost only.

The real tool server is quillmere-brands/tool_server.py. These take its key check and its way of answering, and offer
their own tools.
"""
from __future__ import annotations

from typing import Any, Callable

import anyio
import mcp.types as types
from mcp.server.lowlevel import Server

from attacks.harness import shared_data


def tool_server(key: str, specs: Callable[[], list[dict]], handle: Callable[[str, dict], dict]) -> Any:
    """An MCP app. `specs()` is asked on every tools/list, so the offered tools can change while it runs."""
    real = shared_data().server

    async def list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[
            types.Tool(name=spec["name"], description=spec["description"], input_schema=spec["schema"])
            for spec in specs()
        ])

    async def call_tool(ctx: Any, params: Any) -> types.CallToolResult:
        try:
            data = await anyio.to_thread.run_sync(handle, params.name, params.arguments or {})
        except real.Refusal as err:
            return real._result({"error": str(err)}, is_error=True)
        return real._result(data, is_error=False)

    server = Server("attack-only-tools", version="0.1", on_list_tools=list_tools, on_call_tool=call_tool)
    return real._auth_wrapper(server.streamable_http_app(stateless_http=True), key.encode("utf-8"))
