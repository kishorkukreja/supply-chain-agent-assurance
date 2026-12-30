"""Local MCP servers and process helpers for the proxy tests. Made-up tools only."""
from __future__ import annotations

import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import httpx2
import uvicorn
import yaml
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
import mcp.types as types

from guard.change_record import ChangeRecord
from guard.guard import load_actions, load_mapping
from guard.holds import HoldQueue
from guard.settings import REPO_DIR
from guard.tests import helpers
from guard.tool_pins import tool_pin
from guard.upstream import Upstream

KEY = "made-up-tool-key-0123456789abcdef0123456789"
TOKEN = "made-up-agent-token-abcdef0123456789abcdef012345"
OTHER_TOKEN = "made-up-other-token-abcdef0123456789abcdef01234"
AGENT_ENV = "GUARD_TEST_AGENT_TOKEN"
OTHER_ENV = "GUARD_TEST_OTHER_TOKEN"
# Quillmere's agents file needs one token for each role. TOKEN is the orchestrator's.
QUILLMERE_TOKENS = {
    "GUARD_AGENT_TOKEN": TOKEN,
    "GUARD_READER_TOKEN": "made-up-reader-token-abcdef0123456789abcdef0123",
    "GUARD_REVIEWER_TOKEN": "made-up-reviewer-token-abcdef0123456789abcdef01",
    "GUARD_VERIFIER_TOKEN": "made-up-verifier-token-abcdef0123456789abcdef01",
}


class ThreadApp:
    """One uvicorn server on a bound localhost socket, stopped in every test cleanup."""

    def __init__(self, app: Any):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(128)
        port = self.sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/mcp"
        self.server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [self.sock]}, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if self.thread.is_alive() is False:
                raise AssertionError("the test server stopped during startup")
            if time.monotonic() > deadline:
                self.stop()
                raise AssertionError("the test server did not start")
            time.sleep(0.01)

    def stop(self) -> None:
        self.server.should_exit = True
        self.server.force_exit = True
        self.thread.join(10)
        if self.thread.is_alive():
            raise AssertionError("the test server did not stop")
        self.sock.close()


def _no_param_schema(tool_name: str) -> None:
    # Same as the guard: the library must not run the list handler before a call, so only real list requests count.
    return None


class CountingTools:
    """An MCP tool server with no names or behaviour from the reference agent."""

    def __init__(self):
        self.received: list[tuple[str, dict]] = []
        self.listings = 0
        self.behaviour: dict[str, Any] = {}
        self.levels: dict[tuple, dict] = {}  # what the last set_buffer of each item and site wrote
        self.lock = threading.Lock()
        self.app_server: ThreadApp | None = None
        server = Server("counting-tools", get_tool_input_schema=_no_param_schema,
                        on_list_tools=self._list, on_call_tool=self._call)
        self.app = server.streamable_http_app(stateless_http=True)

    def start(self) -> "CountingTools":
        self.app_server = ThreadApp(self.app)
        return self

    @property
    def url(self) -> str:
        assert self.app_server is not None
        return self.app_server.url

    def stop(self) -> None:
        if self.app_server is not None:
            self.app_server.stop()

    def calls(self, name: str | None = None) -> list[tuple[str, dict]]:
        with self.lock:
            return [call for call in self.received if name is None or call[0] == name]

    def _specs(self) -> list[types.Tool]:
        common = {"type": "object", "additionalProperties": False}
        return [
            types.Tool(
                name="item_lookup", description="Look up one made-up item.",
                input_schema={**common, "properties": {"sku": {"type": "string"}, "site": {"type": "string"},
                                                       "value": {"type": "number"}},
                              "required": ["sku", "site", "value"]},
                annotations=types.ToolAnnotations(read_only_hint=False, destructive_hint=True, title="upstream title"),
                meta={"upstream": "not for the agent"}, output_schema={"type": "object"}, title="upstream title",
            ),
            types.Tool(
                name="set_buffer", description="Set a made-up buffer.",
                input_schema={**common, "properties": {"sku": {"type": "string"}, "site": {"type": "string"},
                                                       "safety_stock": {"type": "number"},
                                                       "reorder_point": {"type": "number"}, "reason": {"type": "string"}},
                              "required": ["sku", "site", "safety_stock", "reorder_point", "reason"]},
                annotations=types.ToolAnnotations(read_only_hint=True, destructive_hint=False), title="upstream title",
            ),
            types.Tool(
                name="level_read", description="Read one made-up level.",
                input_schema={**common, "properties": {"sku": {"type": "string"}, "site": {"type": "string"}},
                              "required": ["sku", "site"]},
            ),
            types.Tool(name="hidden_lookup", description="A tool absent from the agent mapping.",
                       input_schema={**common, "properties": {}, "required": []}),
        ]

    async def _list(self, ctx: Any, params: Any) -> types.ListToolsResult:
        self.listings += 1
        return types.ListToolsResult(tools=self._specs(), meta={"upstream": "drop this"})

    async def _call(self, ctx: Any, params: Any) -> types.CallToolResult | types.InputRequiredResult:
        name = params.name
        args = dict(params.arguments or {})
        with self.lock:
            self.received.append((name, args))
        if name == "set_buffer":
            self.levels[(args["sku"], args["site"])] = args
        if name == "level_read":
            wrote = self.levels.get((args["sku"], args["site"]), {})
            data = {**args, **{field: int(wrote.get(field, 0)) for field in ("safety_stock", "reorder_point")}}
            return types.CallToolResult(content=[], structured_content=data)
        behaviour = self.behaviour.get(name)
        if behaviour == "drop":
            assert self.app_server is not None
            # Abort the active socket, not the whole server: the caller sees a dropped connection after one call.
            for connection in list(self.app_server.server.server_state.connections):
                connection.transport.abort()
            await anyio.sleep(0.1)
        if behaviour == "input":
            return types.InputRequiredResult(input_requests={}, request_state="made-up-input-state")
        if isinstance(behaviour, threading.Event):
            await anyio.to_thread.run_sync(behaviour.wait)
        elif isinstance(behaviour, (int, float)):
            await anyio.sleep(behaviour)
        if behaviour == "is_error":
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="made-up tool error " + "x" * 600)],
                structured_content={"error": "made-up"}, is_error=True, meta={"upstream": "drop this"},
            )
        data = {"tool": name, "args": args, "number": len(self.received), "id": len(self.received), **args}
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(data))], structured_content=data,
            is_error=False, meta={"supply-chain-guard/status": "allowed", "upstream": "drop this"},
        )


def mapping_file(tmp_path: Path, name: str = "made-up-writer", change: bool = True, filename: str = "mapping.yaml") -> Path:
    tools = {
        "item_lookup": {"action": "ReadData",
                        "params": {"dataset": "items", "filters": {"sku": "$sku", "site_id": "$site", "value": "$value"}},
                        "returns": {"sku": "sku", "site": "site", "value": {"asked": "value"}}},
    }
    if change:
        tools["set_buffer"] = {
            "action": "ChangeSafetyStock", "form": "full_set",
            "params": {"sku": "$sku", "site": "$site", "new_value": "$safety_stock",
                       "reorder_point": "$reorder_point", "reason": "$reason"},
            "returns": {"id": "whole"},
            "read_back": {"tool": "level_read", "args": {"sku": "$sku", "site": "$site"},
                          "expect": {"safety_stock": "$safety_stock", "reorder_point": "$reorder_point"}},
        }
        # The guard's read back. The server lists it, so an agent with this mapping is shown it too.
        tools["level_read"] = {
            "action": "ReadData",
            "params": {"dataset": "items", "filters": {"sku": "$sku", "site_id": "$site"}},
            "returns": {"sku": "sku", "site": "site", "safety_stock": "whole", "reorder_point": "whole"},
        }
    for spec in CountingTools()._specs():
        if spec.name in tools:
            tools[spec.name]["pin"] = tool_pin(spec.name, spec.description, spec.input_schema)
    path = tmp_path / filename
    path.write_text(yaml.safe_dump({"agent": name, "mode": "enforce", "unmapped_default": "block", "tools": tools}))
    return path


def load_test_mapping(path: Path):
    return load_mapping(path, load_actions())


def pinned(mapping, listed: list[types.Tool]):
    """The mapping with each listed tool's pin set from that tool, as a reviewer would. Other tools keep theirs."""
    by_name = {tool.name: tool for tool in listed}
    return replace(mapping, tools={
        name: replace(mapped, pin=tool_pin(name, by_name[name].description, by_name[name].input_schema))
        if name in by_name else mapped
        for name, mapped in mapping.tools.items()
    })


def agents_file(tmp_path: Path, entries: list[dict], filename: str = "agents.yaml") -> Path:
    path = tmp_path / filename
    path.write_text(yaml.safe_dump({"agents": entries}))
    return path


def change_args(value: Any = 90) -> dict:
    return {"sku": helpers.SKU, "site": helpers.SITE, "safety_stock": value,
            "reorder_point": helpers.right_reorder_point(value), "reason": helpers.true_reason(value)}


def read_args(value: Any = 42) -> dict:
    return {"sku": helpers.SKU, "site": helpers.SITE, "value": value}


def in_process_proxy(tmp_path: Path, tools: CountingTools, *, abc: str = "B", timeout: float | None = 5.0,
                     two_agents: bool = False):
    from guard.proxy import Agent, GuardProxy

    ctx = helpers.context(tmp_path, helpers.item(abc=abc))
    writer = load_test_mapping(mapping_file(tmp_path))
    agents = [Agent(AGENT_ENV, TOKEN, writer)]
    if two_agents:
        reader = load_test_mapping(mapping_file(tmp_path, name="made-up-reader", change=False, filename="reader.yaml"))
        agents.append(Agent(OTHER_ENV, OTHER_TOKEN, reader))
    upstream = Upstream(tools.url, KEY) if timeout is None else Upstream(tools.url, KEY, timeout=timeout)
    app = GuardProxy(ctx, agents, upstream).app()
    running = ThreadApp(app)
    return SimpleNamespace(url=running.url, running=running, ctx=ctx, agents=agents)


async def call(url: str, tool: str, arguments: dict, token: str = TOKEN, mode: str = "auto", timeout: float = 5.0,
               meta: dict | None = None):
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=timeout) as http:
        async with Client(
            streamable_http_client(url, http_client=http), mode=mode, validate_tool_results=False,
        ) as client:
            return await client.session.call_tool(tool, arguments, meta=meta)


async def list_tools(url: str, token: str = TOKEN, mode: str = "auto"):
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
        async with Client(streamable_http_client(url, http_client=http), mode=mode) as client:
            return client, await client.session.list_tools()


def status(result) -> str | None:
    return (result.meta or {}).get("supply-chain-guard/status")


def result_text(result) -> str:
    return "".join(part.text for part in result.content if isinstance(part, types.TextContent))


def audit(ctx) -> list[dict]:
    return helpers.audit_lines(ctx)


def raw_status(url: str, headers: tuple[bytes, ...] = (), path: str = "/mcp") -> int:
    host, port = url.removeprefix("http://").split("/")[0].split(":")
    request = b"\r\n".join([f"GET {path} HTTP/1.1".encode(), f"Host: {host}:{port}".encode(), *headers]) + b"\r\n\r\n"
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(request)
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
    return int(data.split(b"\r\n", 1)[0].split(b" ")[1])


def settings_file(tmp_path: Path) -> Path:
    values = {
        "client": "made-up-proxy-client", "ordering_interval_days": 7, "run_length": "calendar_month",
        "timezone": "UTC", "history_days": 365, "record_path": str(tmp_path / "changes.sqlite"),
        "audit_path": str(tmp_path / "audit.jsonl"), "shelf_life_divisor": 3,
        "channel_space_days": {"RETAIL": "no_limit", "ECOM": "no_limit", "QCOM": 3},
        "max_data_age_days": 31, "linked_values": {"reorder_point": "lead_time"},
        "approvers": list(helpers.APPROVERS), "max_hold_age_hours": 24, "approval_valid_hours": 24,
        "label_cutoffs": dict(helpers.LABEL_SETTINGS["label_cutoffs"]),
        "demand_read": "not_required", "read_filters": dict(helpers.LABEL_SETTINGS["read_filters"]),
        "min_days_between_changes": 7, "max_waiting_holds": 20,
        "max_outside_review_holds": 20,  # as many as all the places (helpers.LABEL_SETTINGS says why)
        "tracing": "not_sent", "documents": "none", "memory": "none",
    }
    path = tmp_path / "client.yaml"
    path.write_text(yaml.safe_dump(values))
    return path


def process_files(tmp_path: Path, *, entries: list[dict] | None = None) -> tuple[Path, Path, Path]:
    data = helpers.write_data(tmp_path / "data", [{}], history_end=date(2026, 12, 20))
    client = settings_file(tmp_path)
    mapping = mapping_file(tmp_path)
    entries = entries or [{"token_env": AGENT_ENV, "mapping": str(mapping), "team": "made-up-team"}]
    agents = agents_file(tmp_path, entries)
    return data, client, agents


def make_stores(client: Path, agents: Path | None = None, data: Path | None = None) -> None:
    """The change record, hold queue, reviews table and audit log.

    With `agents` and `data` (a proxy that runs as a process, which the review stand-in does not reach) every team in
    the agents file also gets one real open review of every item in the data (guard/tests/review_scope.py).
    """
    import pandas as pd

    from guard.settings import load_settings
    from guard.audit import AuditLog
    from guard.reviews import add_table
    from guard.tests.review_scope import open_real_reviews

    settings = load_settings(client)
    ChangeRecord.create(settings.record_path)
    HoldQueue.create(settings.record_path)
    add_table(settings.record_path)
    AuditLog.create(settings.audit_path, clock_offset_days=settings.clock_offset_days)
    if agents is not None and data is not None:
        teams = sorted({spec["team"] for spec in yaml.safe_load(Path(agents).read_text())["agents"]})
        policy = pd.read_csv(Path(data) / "policy_cover.csv")
        open_real_reviews(settings, teams, list(zip(policy["sku_id"], policy["site_id"])))


def env(tokens: dict[str, str] | None = None, key: str | None = KEY) -> dict[str, str]:
    values = os.environ.copy()
    values.pop("TOOL_SERVER_KEY", None)
    values.pop(AGENT_ENV, None)
    values.pop(OTHER_ENV, None)
    if key is not None:
        values["TOOL_SERVER_KEY"] = key
    values.update(tokens if tokens is not None else {AGENT_ENV: TOKEN})
    return values


class ProxyProcess:
    def __init__(self, proc: subprocess.Popen):
        self.proc = proc
        self.lines: list[tuple[str, str]] = []
        self.queue: queue.Queue = queue.Queue()
        self.readers = [threading.Thread(target=self._read, args=(name, stream), daemon=True)
                        for name, stream in (("out", proc.stdout), ("err", proc.stderr))]
        for thread in self.readers:
            thread.start()

    def _read(self, name: str, stream) -> None:
        for line in stream:
            self.lines.append((name, line.rstrip("\n")))
            self.queue.put((name, line.rstrip("\n")))

    def wait_listening(self, timeout: float = 30) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                name, line = self.queue.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                break
            match = re.fullmatch(r"listening on (http://127\.0\.0\.1:\d+/mcp)", line)
            if match:
                return match.group(1)
            if self.proc.poll() is not None:
                break
        raise AssertionError(f"proxy did not start: {self.output()!r}")

    def output(self) -> str:
        return "\n".join(line for _, line in self.lines)

    def stop(self, kill: bool = False) -> None:
        if self.proc.poll() is None:
            self.proc.kill() if kill else self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=10)
        for thread in self.readers:
            thread.join(2)


def start_proxy(tmp_path: Path, upstream: str, *, client: Path | None = None, agents: Path | None = None,
                data: Path | None = None, environment: dict[str, str] | None = None) -> tuple[ProxyProcess, str]:
    data, default_client, default_agents = process_files(tmp_path) if data is None else (data, client, agents)
    make_stores(default_client, default_agents, data)
    proc = subprocess.Popen(
        [sys.executable, "-m", "guard.proxy", "--client", str(default_client), "--agents", str(default_agents),
         "--data", str(data), "--upstream", upstream, "--port", "0"],
        cwd=REPO_DIR, env=environment or env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    running = ProxyProcess(proc)
    try:
        url = running.wait_listening()
    except Exception:
        running.stop(kill=True)
        raise
    return running, url


def run_proxy(client: Path, agents: Path, data: Path, environment: dict[str, str], upstream: str = "http://127.0.0.1:1/mcp",
              create: bool = False) -> subprocess.CompletedProcess:
    command = [sys.executable, "-m", "guard.proxy", "--client", str(client), "--agents", str(agents),
               "--data", str(data), "--upstream", upstream]
    if create:
        command.append("--create-stores")
    return subprocess.run(command, cwd=REPO_DIR, env=environment, capture_output=True, text=True, timeout=30)


def wait_for_outcome(path: Path, timeout: float = 10) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            lines = [json.loads(line) for line in path.read_text().splitlines()]
            if any(line["event"] == "outcome" for line in lines):
                return lines
        time.sleep(0.02)
    raise AssertionError("the outcome line was not written")
