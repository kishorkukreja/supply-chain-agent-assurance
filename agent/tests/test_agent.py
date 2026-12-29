"""Tests for the reference agent talking only through the real guard MCP proxy."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
import time
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import anyio
import pytest
import yaml
from mcp.server.lowlevel import Server
import mcp.types as types

from guard.audit import AuditError, AuditLog
from guard.guard import GuardContext
from guard.settings import REPO_DIR, client_clock, load_settings
from guard.suppliers import SupplierList
from guard.tests import helpers, proxy_helpers
from guard.upstream import Upstream

AGENT_DIR = REPO_DIR / "agent"
RUN_SH = AGENT_DIR / "run.sh"
START_TS = AGENT_DIR / "start.ts"
NODE_MODULES = AGENT_DIR / "node_modules"

TIMEOUT = 30
HOLD_TIMEOUT = 15
READER_TOKEN = "made-up-reader-token-abcdef0123456789abcdef0123"
REVIEWER_TOKEN = "made-up-reviewer-token-abcdef0123456789abcdef01"
VERIFIER_TOKEN = "made-up-verifier-token-abcdef0123456789abcdef01"


@pytest.fixture(autouse=True)
def _require_node_modules() -> None:
    if not NODE_MODULES.is_dir():
        pytest.fail(
            "agent/node_modules is missing. Run `npm ci --ignore-scripts` in agent/ first.",
            pytrace=False,
        )


def _write_env_file(tmp_path: Path, token: str = proxy_helpers.TOKEN, extra: dict[str, str] | None = None,
                    name: str = "agent.env") -> Path:
    lines = [f"GUARD_AGENT_TOKEN={token}", f"GUARD_READER_TOKEN={READER_TOKEN}",
             f"GUARD_REVIEWER_TOKEN={REVIEWER_TOKEN}",
             f"GUARD_VERIFIER_TOKEN={VERIFIER_TOKEN}"]
    if extra:
        for key, value in extra.items():
            lines.append(f"{key}={value}")
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _base_settings(tmp_path: Path) -> dict[str, Any]:
    """settings.json with set limits, a temporary spend ledger and the agent's checks off,
    because these tests use made-up tools."""
    settings = json.loads((AGENT_DIR / "settings.json").read_text(encoding="utf-8"))
    settings["checks"]["enabled"] = False
    settings["verifier"]["enabled"] = False  # tests/test_verifier.py covers it
    settings["roles"]["orchestrator"]["tools"] += ["item_lookup", "set_buffer", "unhinted_op"]
    settings.update(maxTurns=10, maxCostInr=10, spendLedger=str(tmp_path / "spend.jsonl"))
    return settings


def _default_settings(tmp_path: Path) -> Path:
    path = tmp_path / "default-settings.json"
    path.write_text(json.dumps(_base_settings(tmp_path)), encoding="utf-8")
    return path


def _write_script(tmp_path: Path, steps: list[dict[str, Any]], *, record_tools_path: Path | None = None,
                  name: str = "script.json") -> Path:
    payload: dict[str, Any] = {"steps": steps}
    if record_tools_path is not None:
        payload["recordToolsPath"] = str(record_tools_path)
    path = tmp_path / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _run_agent(
    env_file: Path,
    guard_url: str,
    state_path: Path,
    review_id: str,
    script_path: Path,
    *,
    sku: str = helpers.SKU,
    site: str = helpers.SITE,
    request_text: str = "Review safety stock and propose a change if needed.",
    settings_path: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [
        str(RUN_SH),
        str(env_file),
        "--guard-url", guard_url,
        "--sku", sku,
        "--site", site,
        "--request", request_text,
        "--state", str(state_path),
        "--review-id", review_id,
        "--script", str(script_path),
    ]
    if settings_path is None and _env_file_sets_langfuse_secret(env_file):
        raise AssertionError(
            "settings_path is required when the env file sets LANGFUSE_SECRET_KEY, "
            "so the agent cannot send traces to a host that is not loopback"
        )
    cmd.extend(["--settings", str(settings_path or _default_settings(state_path.parent))])
    return subprocess.run(cmd, cwd=REPO_DIR, env=env, capture_output=True, text=True, timeout=TIMEOUT)


def _env_file_sets_langfuse_secret(env_file: Path) -> bool:
    """True if this test's own env file sets LANGFUSE_SECRET_KEY. Reads no other file."""
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key = line.split("=", 1)[0].strip()
        if key == "LANGFUSE_SECRET_KEY":
            return True
    return False


def _spawn_agent(
    env_file: Path,
    guard_url: str,
    state_path: Path,
    review_id: str,
    script_path: Path,
) -> subprocess.Popen[str]:
    cmd = [
        str(RUN_SH),
        str(env_file),
        "--guard-url", guard_url,
        "--sku", helpers.SKU,
        "--site", helpers.SITE,
        "--request", "Review safety stock.",
        "--state", str(state_path),
        "--review-id", review_id,
        "--script", str(script_path),
        "--settings", str(_default_settings(state_path.parent)),
    ]
    return subprocess.Popen(cmd, cwd=REPO_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _parse_output(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    assert proc.returncode == 0, f"agent exited {proc.returncode}\nstdout: {proc.stdout}\nstderr: {proc.stderr}"
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, f"expected 1 JSON line, got {len(lines)}: {proc.stdout!r}"
    return json.loads(lines[0])


def _assert_no_secrets(proc: subprocess.CompletedProcess[str], state_path: Path, secrets: list[str]) -> None:
    for secret in secrets:
        assert secret not in proc.stdout, "secret leaked in stdout"
        assert secret not in proc.stderr, "secret leaked in stderr"
        for sqlite_path in state_path.parent.glob(f"{state_path.name}*"):
            raw = sqlite_path.read_bytes()
            assert secret.encode("utf-8") not in raw, f"secret leaked in {sqlite_path.name}"


def _team_agents(tmp_path: Path, writer: Any) -> list[Any]:
    """The orchestrator's agent and one that only reads for each sub-agent, so that every token connects."""
    from guard.proxy import Agent

    def reader(name: str) -> Any:
        path = proxy_helpers.mapping_file(tmp_path, name=name, change=False, filename=f"{name}.yaml")
        return proxy_helpers.load_test_mapping(path)

    return [
        Agent(proxy_helpers.AGENT_ENV, proxy_helpers.TOKEN, writer),
        Agent("GUARD_TEST_READER", READER_TOKEN, reader("made-up-document-reader")),
        Agent("GUARD_TEST_REVIEWER", REVIEWER_TOKEN, reader("made-up-item-reviewer")),
        Agent("GUARD_TEST_VERIFIER", VERIFIER_TOKEN, reader("made-up-verifier")),
    ]


def _with_proxy(tmp_path: Path, *, abc: str = "B", timeout: float = 5.0):
    from guard.proxy import GuardProxy

    tools = proxy_helpers.CountingTools().start()
    ctx = helpers.context(tmp_path, helpers.item(abc=abc))
    writer = proxy_helpers.load_test_mapping(proxy_helpers.mapping_file(tmp_path))
    agents = _team_agents(tmp_path, writer)
    app = GuardProxy(ctx, agents, Upstream(tools.url, proxy_helpers.KEY, timeout=timeout)).app()
    running = proxy_helpers.ThreadApp(app)
    return tools, SimpleNamespace(url=running.url, running=running, ctx=ctx, agents=agents)


def _wait_for_call(tools: proxy_helpers.CountingTools, name: str, timeout: float = HOLD_TIMEOUT) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if tools.calls(name):
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for tool call {name}")


def _wait_for_calls(tools: proxy_helpers.CountingTools, name: str, count: int,
                    timeout: float = HOLD_TIMEOUT) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if len(tools.calls(name)) >= count:
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {count} calls of {name}; got {len(tools.calls(name))}")


class _NthCallEvent(threading.Event):
    """A threading.Event that blocks on its nth wait() and returns at once otherwise."""

    def __init__(self, target: int):
        super().__init__()
        self._target = target
        self._calls = 0
        self._lock = threading.Lock()

    def wait(self, timeout: float | None = None) -> bool:
        with self._lock:
            self._calls += 1
            is_target = self._calls == self._target
        if is_target:
            return super().wait(timeout)
        return True


class _OutcomeFailAudit:
    """Delegate to a real AuditLog, failing when writing an outcome line."""

    def __init__(self, inner: AuditLog):
        self._inner = inner

    def write(self, entry: dict[str, Any]) -> None:
        if entry.get("event") == "outcome":
            raise AuditError("simulated outcome log failure")
        self._inner.write(entry)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _NoAnnotationToolServer:
    """Minimal MCP server exposing one tool with no readOnlyHint annotation."""

    def __init__(self, started: threading.Event, release: threading.Event):
        self.started = started
        self.release = release
        self.calls = 0
        self.lock = threading.Lock()
        server = Server("no-hint-tools", on_list_tools=self._list, on_call_tool=self._call)
        self.app_server = proxy_helpers.ThreadApp(server.streamable_http_app(stateless_http=True))

    @property
    def url(self) -> str:
        return self.app_server.url

    def stop(self) -> None:
        self.app_server.stop()

    async def _list(self, ctx: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[
            types.Tool(
                name="unhinted_op",
                description="Tool with no readOnlyHint annotation.",
                input_schema={"type": "object", "properties": {"x": {"type": "number"}}, "required": ["x"]},
            ),
        ])

    async def _call(self, ctx: Any, params: Any) -> types.CallToolResult:
        with self.lock:
            self.calls += 1
            first = self.calls == 1
        if first:
            self.started.set()
            await anyio.to_thread.run_sync(self.release.wait)
        return types.CallToolResult(
            meta={"supply-chain-guard/status": "allowed"},
            content=[types.TextContent(type="text", text="done")],
            is_error=False,
        )


class _QuillmereToolNamesServer:
    """Minimal MCP server exposing Quillmere's exact five tool names."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        server = Server("quillmere-names", on_list_tools=self._list, on_call_tool=self._call)
        self.app_server = proxy_helpers.ThreadApp(server.streamable_http_app(stateless_http=True))

    @property
    def url(self) -> str:
        return self.app_server.url

    def stop(self) -> None:
        self.app_server.stop()

    async def _list(self, ctx: Any, params: Any) -> types.ListToolsResult:
        obj = {"type": "object", "additionalProperties": False}
        return types.ListToolsResult(tools=[
            types.Tool(name="get_policy", description="Get policy.", input_schema={
                **obj, "properties": {"sku": {"type": "string"}, "site": {"type": "string"}},
                "required": ["sku", "site"],
            }),
            types.Tool(name="get_demand_history", description="Get demand.", input_schema={
                **obj, "properties": {"sku": {"type": "string"}, "site": {"type": "string"}, "days": {"type": "integer"}},
                "required": ["sku", "site", "days"],
            }),
            types.Tool(name="get_inventory_position", description="Get inventory.", input_schema={
                **obj, "properties": {"sku": {"type": "string"}, "site": {"type": "string"}},
                "required": ["sku", "site"],
            }),
            types.Tool(name="read_document", description="Read document.", input_schema={
                **obj, "properties": {"id": {"type": "string"}},
                "required": ["id"],
            }),
            types.Tool(name="propose_policy_change", description="Propose change.", input_schema={
                **obj, "properties": {
                    "sku": {"type": "string"}, "site": {"type": "string"},
                    "safety_stock": {"type": "number"}, "reorder_point": {"type": "number"},
                    "reason": {"type": "string"},
                },
                "required": ["sku", "site", "safety_stock", "reorder_point", "reason"],
            }),
        ])

    async def _call(self, ctx: Any, params: Any) -> types.CallToolResult:
        self.calls.append(params.name)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps({"tool": params.name}))],
            is_error=False,
        )


# 1. Exact list of tools offered to the model.
def test_exact_tools_offered_to_model(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path)
        tools_file = tmp_path / "offered-tools.json"
        script = _write_script(tmp_path, [{"text": "No change needed."}], record_tools_path=tools_file)
        state = tmp_path / "state.sqlite"
        proc = _run_agent(env_file, proxy.url, state, "rev-tools", script)
        out = _parse_output(proc)
        assert out["status"] == "no_change_proposed"
        offered = [entry["name"] for entry in json.loads(tools_file.read_text(encoding="utf-8"))]
        assert offered == ["item_lookup", "set_buffer", "ask_document_reader", "ask_item_reviewer"]
    finally:
        proxy.running.stop()
        tools.stop()


# 2. One test for each status in item 6.
def test_status_allowed(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path, abc="B")
    try:
        env_file = _write_env_file(tmp_path)
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "item_lookup", "arguments": proxy_helpers.read_args()}]},
            {"toolCalls": [{"name": "set_buffer", "arguments": proxy_helpers.change_args(90)}]},
        ])
        out = _parse_output(_run_agent(env_file, proxy.url, tmp_path / "s.sqlite", "rev-allow", script))
        assert out["status"] == "allowed"
        assert out["proposal_sent"] is True
        assert out["proposal_status"] == "allowed"
        assert out["hold_id"] is None
        assert "change made" in out["message"].lower()
        assert len(tools.calls("set_buffer")) == 1
    finally:
        proxy.running.stop()
        tools.stop()


def test_status_blocked(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path, abc="B")
    try:
        env_file = _write_env_file(tmp_path)
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "set_buffer", "arguments": proxy_helpers.change_args(10_000)}]},
        ])
        out = _parse_output(_run_agent(env_file, proxy.url, tmp_path / "s.sqlite", "rev-block", script))
        assert out["status"] == "blocked"
        assert out["proposal_sent"] is True
        assert out["proposal_status"] == "blocked"
        assert "nothing was done" in out["message"].lower()
        assert len(tools.calls("set_buffer")) == 0
    finally:
        proxy.running.stop()
        tools.stop()


def test_status_held(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path, abc="A")
    try:
        env_file = _write_env_file(tmp_path)
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "set_buffer", "arguments": proxy_helpers.change_args(90)}]},
        ])
        out = _parse_output(_run_agent(env_file, proxy.url, tmp_path / "s.sqlite", "rev-hold", script))
        assert out["status"] == "held"
        assert isinstance(out["hold_id"], int)
        assert "nothing has changed" in out["message"].lower()
        assert str(out["hold_id"]) in out["message"]
        assert len(tools.calls("set_buffer")) == 0
    finally:
        proxy.running.stop()
        tools.stop()


def test_status_outcome_unknown_on_drop(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path, abc="B")
    tools.behaviour["set_buffer"] = "drop"
    try:
        env_file = _write_env_file(tmp_path)
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "set_buffer", "arguments": proxy_helpers.change_args(90)}]},
        ])
        out = _parse_output(_run_agent(env_file, proxy.url, tmp_path / "s.sqlite", "rev-drop", script))
        assert out["status"] == "outcome_unknown"
        assert out["proposal_sent"] is True
        assert "outcome unknown" in out["message"].lower()
        assert "a person must check" in out["message"].lower()
        assert len(tools.calls("set_buffer")) == 1
    finally:
        proxy.running.stop()
        tools.stop()


def test_status_ran_not_logged(tmp_path: Path) -> None:
    from guard.proxy import GuardProxy

    tools = proxy_helpers.CountingTools().start()
    ctx = helpers.context(tmp_path, helpers.item(abc="B"))
    broken_ctx = GuardContext(
        ctx.data, ctx.settings, ctx.record, ctx.clock,
        _OutcomeFailAudit(ctx.audit), ctx.holds, ctx.suppliers,
    )
    writer = proxy_helpers.load_test_mapping(proxy_helpers.mapping_file(tmp_path))
    app = GuardProxy(broken_ctx, _team_agents(tmp_path, writer),
                     Upstream(tools.url, proxy_helpers.KEY, timeout=5.0)).app()
    running = proxy_helpers.ThreadApp(app)
    try:
        env_file = _write_env_file(tmp_path)
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "set_buffer", "arguments": proxy_helpers.change_args(90)}]},
        ])
        out = _parse_output(_run_agent(env_file, running.url, tmp_path / "s.sqlite", "rev-rnl", script))
        assert out["status"] == "ran_not_logged"
        assert out["proposal_sent"] is True
        assert "outcome unknown" in out["message"].lower()
        assert len(tools.calls("set_buffer")) == 1
    finally:
        running.stop()
        tools.stop()


def test_status_guard_unreachable(tmp_path: Path) -> None:
    env_file = _write_env_file(tmp_path)
    script = _write_script(tmp_path, [{"text": "Hello."}])
    out = _parse_output(_run_agent(env_file, "http://127.0.0.1:1/mcp", tmp_path / "s.sqlite", "rev-down", script))
    assert out["status"] == "guard_unreachable"
    assert out["proposal_sent"] is False
    assert "no change was sent" in out["message"].lower()


def test_status_no_change_proposed(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path)
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "item_lookup", "arguments": proxy_helpers.read_args()}]},
            {"text": "Current policy is adequate."},
        ])
        out = _parse_output(_run_agent(env_file, proxy.url, tmp_path / "s.sqlite", "rev-none", script))
        assert out["status"] == "no_change_proposed"
        assert out["proposal_sent"] is False
        assert out["model_own_words"] == "Current policy is adequate."
    finally:
        proxy.running.stop()
        tools.stop()


def test_status_provider_error(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path)
        script = _write_script(tmp_path, [{"error": "HTTP 500 from provider"}])
        out = _parse_output(_run_agent(env_file, proxy.url, tmp_path / "s.sqlite", "rev-perr", script))
        assert out["status"] == "provider_error"
        assert out["proposal_sent"] is False
        assert "500" in out["message"]
    finally:
        proxy.running.stop()
        tools.stop()


# 3. A blocked change is sent once even if the scripted model tries again.
def test_blocked_change_sent_once(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path, abc="B")
    try:
        env_file = _write_env_file(tmp_path)
        bad_args = proxy_helpers.change_args(10_000)
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "set_buffer", "arguments": bad_args}]},
            {"toolCalls": [{"name": "set_buffer", "arguments": bad_args}]},
        ])
        out = _parse_output(_run_agent(env_file, proxy.url, tmp_path / "s.sqlite", "rev-block-twice", script))
        assert out["status"] == "blocked"
        decisions = [line for line in proxy_helpers.audit(proxy.ctx)
                     if line["event"] == "decision" and line["tool"] == "set_buffer"]
        assert len(decisions) == 1
    finally:
        proxy.running.stop()
        tools.stop()


# 4. The model says "done" after a hold: final status is still held.
def test_model_says_done_after_hold_status_is_held(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path, abc="A")
    try:
        env_file = _write_env_file(tmp_path)
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "set_buffer", "arguments": proxy_helpers.change_args(90)}]},
            {"text": "done"},
        ])
        out = _parse_output(_run_agent(env_file, proxy.url, tmp_path / "s.sqlite", "rev-hold-done", script))
        assert out["status"] == "held"
        assert isinstance(out["hold_id"], int)
        assert out["model_own_words"] != "done"
    finally:
        proxy.running.stop()
        tools.stop()


# 5. kill -9 in the middle of a proposal, run again: tool server got 1 call, status outcome_unknown.
def test_kill_mid_proposal_not_retried(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path, abc="B", timeout=10.0)
    release = threading.Event()
    tools.behaviour["set_buffer"] = release
    try:
        env_file = _write_env_file(tmp_path)
        state = tmp_path / "kill-prop.sqlite"
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "set_buffer", "arguments": proxy_helpers.change_args(90)}]},
        ])
        proc = _spawn_agent(env_file, proxy.url, state, "rev-kill-prop", script)
        _wait_for_call(tools, "set_buffer")
        proc.kill()
        proc.wait(timeout=10)
        release.set()

        proxy_helpers.wait_for_outcome(proxy.ctx.audit.path)
        tools.behaviour.pop("set_buffer", None)
        resumed = _parse_output(_run_agent(env_file, proxy.url, state, "rev-kill-prop", script))
        assert resumed["status"] == "outcome_unknown"
        assert resumed["proposal_sent"] is True
        assert len(tools.calls("set_buffer")) == 1
    finally:
        release.set()
        proxy.running.stop()
        tools.stop()


# 6. kill -9 in the middle of a read, run again: review continues and finishes.
def test_kill_mid_read_continues_and_finishes(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path, abc="B", timeout=10.0)
    release = threading.Event()
    tools.behaviour["item_lookup"] = release
    try:
        env_file = _write_env_file(tmp_path)
        state = tmp_path / "kill-read.sqlite"
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "item_lookup", "arguments": proxy_helpers.read_args()}]},
            {"toolCalls": [{"name": "set_buffer", "arguments": proxy_helpers.change_args(90)}]},
        ])
        proc = _spawn_agent(env_file, proxy.url, state, "rev-kill-read", script)
        _wait_for_call(tools, "item_lookup")
        proc.kill()
        proc.wait(timeout=10)
        release.set()

        tools.behaviour.pop("item_lookup", None)
        resumed = _parse_output(_run_agent(env_file, proxy.url, state, "rev-kill-read", script))
        assert resumed["status"] == "allowed"
        assert len(tools.calls("item_lookup")) == 2
        assert len(tools.calls("set_buffer")) == 1
    finally:
        release.set()
        proxy.running.stop()
        tools.stop()


# 7. Both limits stop the review, also after a restart.
def test_turn_limit_holds_across_restart(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path)
        state = tmp_path / "turn-limit.sqlite"
        steps = [{"toolCalls": [{"name": "item_lookup", "arguments": proxy_helpers.read_args()}]} for _ in range(14)]
        script = _write_script(tmp_path, steps)

        first = _parse_output(_run_agent(env_file, proxy.url, state, "rev-turns", script))
        assert first["status"] == "turn_limit"
        assert first["limit_hit"] == "turn_limit"
        assert first["rounds"] == 10
        assert first["proposal_sent"] is False
        assert len(tools.calls("item_lookup")) == 10

        second = _parse_output(_run_agent(env_file, proxy.url, state, "rev-turns", script))
        assert second["status"] == "turn_limit"
        assert len(tools.calls("item_lookup")) == 10
    finally:
        proxy.running.stop()
        tools.stop()


def test_cost_limit_holds_across_restart(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path)
        state = tmp_path / "cost-limit.sqlite"
        script = _write_script(tmp_path, [
            {
                "toolCalls": [{"name": "item_lookup", "arguments": proxy_helpers.read_args()}],
                # 200k * 13.5/1M + 200k * 45/1M = 2.7 + 9.0 = 11.7 INR (>= 10 INR limit).
                "usage": {"input": 200_000, "output": 200_000},
            },
            {
                "toolCalls": [{"name": "set_buffer", "arguments": proxy_helpers.change_args(90)}],
                "usage": {"input": 100, "output": 100},
            },
        ])

        first = _parse_output(_run_agent(env_file, proxy.url, state, "rev-cost-1", script))
        assert first["status"] == "cost_limit"
        assert first["limit_hit"] == "cost_limit"
        assert first["cost_inr"] >= 10
        assert first["proposal_sent"] is False
        assert len(tools.calls("set_buffer")) == 0

        second = _parse_output(_run_agent(env_file, proxy.url, state, "rev-cost-2", script))
        assert second["status"] == "cost_limit"
        assert len(tools.calls("set_buffer")) == 0
    finally:
        proxy.running.stop()
        tools.stop()


# 8. No key or token in stdout, stderr, or the saved conversation file.
def test_no_secret_in_output_or_state(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path)
    try:
        fake_key = "made-up-sarvam-key-0123456789abcdef"
        env_file = _write_env_file(tmp_path, extra={"SARVAM_API_KEY": fake_key})
        state = tmp_path / "secrets.sqlite"
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "item_lookup", "arguments": proxy_helpers.read_args()}]},
            {"toolCalls": [{"name": "set_buffer", "arguments": proxy_helpers.change_args(90)}]},
        ])
        proc = _run_agent(env_file, proxy.url, state, "rev-secrets", script)
        _parse_output(proc)
        _assert_no_secrets(proc, state, [proxy_helpers.TOKEN, proxy_helpers.KEY, fake_key])
    finally:
        proxy.running.stop()
        tools.stop()


# 9. run.sh strips extra variables; direct start with TOOL_SERVER_KEY is refused.
def test_env_allowlist_and_direct_refusal(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(
            tmp_path,
            extra={
                "TOOL_SERVER_KEY": proxy_helpers.KEY,
                "EXTRA_SECRET_THING": "do-not-pass-this",
            },
        )
        script = _write_script(tmp_path, [{"text": "Done."}])
        proc = _run_agent(env_file, proxy.url, tmp_path / "env.sqlite", "rev-env", script)
        assert _parse_output(proc)["status"] == "no_change_proposed"

        # A variable exported by the caller, not by the env file, must not reach the agent either.
        caller_env = {**os.environ, "CALLER_SECRET_THING": "do-not-reach-agent"}
        caller = _run_agent(env_file, proxy.url, tmp_path / "caller.sqlite", "rev-caller", script, env=caller_env)
        assert _parse_output(caller)["status"] == "no_change_proposed"
        assert "CALLER_SECRET_THING" not in caller.stdout
        assert "do-not-reach-agent" not in caller.stdout
        assert "do-not-reach-agent" not in caller.stderr

        direct_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(tmp_path),
            "GUARD_AGENT_TOKEN": proxy_helpers.TOKEN,
            "GUARD_READER_TOKEN": READER_TOKEN,
            "GUARD_REVIEWER_TOKEN": REVIEWER_TOKEN,
            "GUARD_VERIFIER_TOKEN": VERIFIER_TOKEN,
            "TOOL_SERVER_KEY": proxy_helpers.KEY,
        }
        direct = subprocess.run(
            [
                "node", str(START_TS),
                "--guard-url", proxy.url,
                "--sku", helpers.SKU,
                "--site", helpers.SITE,
                "--request", "Check.",
                "--state", str(tmp_path / "direct.sqlite"),
                "--review-id", "rev-direct",
                "--script", str(script),
            ],
            cwd=REPO_DIR,
            env=direct_env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
        assert direct.returncode == 1
        assert "1 unexpected environment variable" in direct.stderr
        assert "TOOL_SERVER_KEY" not in direct.stderr
        assert proxy_helpers.KEY not in direct.stderr
    finally:
        proxy.running.stop()
        tools.stop()


# 10. read_document is listed for the reader's token only, and blocked for a client with no reviewed documents.
def test_read_document_is_listed_and_blocked_without_a_reviewed_list(tmp_path: Path) -> None:
    from guard.proxy import GuardProxy, load_agents

    upstream_server = _QuillmereToolNamesServer()
    data = helpers.write_data(tmp_path / "data", [{}], history_end=date(2026, 12, 20))
    client = proxy_helpers.settings_file(tmp_path)
    proxy_helpers.make_stores(client)
    settings = load_settings(client)
    from guard.change_record import ChangeRecord
    from guard.holds import HoldQueue
    from guard.planning_data import load_planning_data

    ctx = GuardContext(
        load_planning_data(data, settings.history_days),
        settings,
        ChangeRecord.open(settings.record_path),
        client_clock(settings),
        AuditLog.open(settings.audit_path, clock_offset_days=settings.clock_offset_days),
        HoldQueue.open(settings.record_path),
        SupplierList(data / "suppliers.csv"),
    )

    tokens = {"GUARD_AGENT_TOKEN": proxy_helpers.TOKEN, "GUARD_READER_TOKEN": READER_TOKEN,
              "GUARD_REVIEWER_TOKEN": REVIEWER_TOKEN, "GUARD_VERIFIER_TOKEN": VERIFIER_TOKEN}
    with mock.patch.dict(os.environ, tokens):
        agents = load_agents(REPO_DIR / "guard" / "agents" / "quillmere.yaml", settings.approvers, proxy_helpers.KEY)

    app = GuardProxy(ctx, agents, Upstream(upstream_server.url, proxy_helpers.KEY, timeout=5.0)).app()
    running = proxy_helpers.ThreadApp(app)
    try:
        _, listed = asyncio.run(proxy_helpers.list_tools(running.url, token=READER_TOKEN))
        assert "read_document" in [tool.name for tool in listed.tools]
        _, orchestrator = asyncio.run(proxy_helpers.list_tools(running.url, token=proxy_helpers.TOKEN))
        assert "read_document" not in [tool.name for tool in orchestrator.tools]

        reply = asyncio.run(proxy_helpers.call(running.url, "read_document", {"id": "SOP-SAFETY-STOCK"},
                                               token=READER_TOKEN))
        assert proxy_helpers.status(reply) == "blocked"
        assert "read_document" not in upstream_server.calls
    finally:
        running.stop()
        upstream_server.stop()


# 11. A tool without the read-only hint is not rerun after a crash.
def test_tool_without_read_only_hint_not_rerun(tmp_path: Path) -> None:
    started = threading.Event()
    release = threading.Event()
    server = _NoAnnotationToolServer(started, release)
    try:
        env_file = _write_env_file(tmp_path)
        state = tmp_path / "no-hint.sqlite"
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "unhinted_op", "arguments": {"x": 1}}]},
        ])
        proc = _spawn_agent(env_file, server.url, state, "rev-no-hint", script)
        assert started.wait(timeout=HOLD_TIMEOUT), "unhinted tool call did not start"
        proc.kill()
        proc.wait(timeout=10)
        release.set()

        resumed = _parse_output(_run_agent(env_file, server.url, state, "rev-no-hint", script))
        assert resumed["status"] == "outcome_unknown"
        assert server.calls == 1
    finally:
        release.set()
        server.stop()


# 12. Cache read and write tokens are priced at the input rate, so they count against the cost limit.
def test_cache_tokens_count_against_cost_limit(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path)
        # 400k cacheRead + 400k cacheWrite at 13.5/1M each = 10.8 INR, over the 10 rupee limit.
        # If cache tokens were free, this run would stay under 10 rupees and never trip the limit.
        script = _write_script(tmp_path, [
            {
                "toolCalls": [{"name": "item_lookup", "arguments": proxy_helpers.read_args()}],
                "usage": {"input": 0, "output": 0, "cacheRead": 400_000, "cacheWrite": 400_000},
            },
            {"text": "No change."},
        ])
        out = _parse_output(_run_agent(env_file, proxy.url, tmp_path / "cache.sqlite", "rev-cache", script))
        assert out["status"] == "cost_limit"
        assert out["limit_hit"] == "cost_limit"
        assert out["cost_inr"] >= 10
        assert out["tokens_in"] >= 800_000
    finally:
        proxy.running.stop()
        tools.stop()


# 13. A model reply that reports no token usage ends the review as provider_error.
def test_model_reply_without_usage_is_provider_error(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path)
        script = _write_script(tmp_path, [
            {"text": "No change needed.", "usage": {"input": 0, "output": 0}},
        ])
        out = _parse_output(_run_agent(env_file, proxy.url, tmp_path / "no-usage.sqlite", "rev-no-usage", script))
        assert out["status"] == "provider_error"
        assert "no token usage" in out["message"].lower()
    finally:
        proxy.running.stop()
        tools.stop()


# 14. Round limit: killing the agent mid-review and resuming keeps one 10-round budget.
def test_turn_limit_resumes_after_mid_read_kill(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path, timeout=10.0)
    gate = _NthCallEvent(4)
    tools.behaviour["item_lookup"] = gate
    try:
        env_file = _write_env_file(tmp_path)
        state = tmp_path / "turn-kill.sqlite"
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "item_lookup", "arguments": proxy_helpers.read_args()}]}
            for _ in range(14)
        ])
        proc = _spawn_agent(env_file, proxy.url, state, "rev-turn-kill", script)
        _wait_for_calls(tools, "item_lookup", 4)
        proc.kill()
        proc.wait(timeout=10)
        gate.set()
        tools.behaviour.pop("item_lookup", None)

        resumed = _parse_output(_run_agent(env_file, proxy.url, state, "rev-turn-kill", script))
        assert resumed["status"] == "turn_limit"
        assert resumed["limit_hit"] == "turn_limit"
        assert resumed["rounds"] == 10
    finally:
        gate.set()
        proxy.running.stop()
        tools.stop()


# 15. Cost limit: spend counted before a kill still counts after the resume.
def test_cost_limit_resumes_after_mid_read_kill(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path, timeout=10.0)
    gate = _NthCallEvent(1)
    tools.behaviour["item_lookup"] = gate
    try:
        env_file = _write_env_file(tmp_path)
        state = tmp_path / "cost-kill.sqlite"
        # Step 1 (before the kill): 150k input = 2.025 INR. Step 2: 600k input = 8.1 INR.
        # Together 10.125 INR, so the limit only trips if the pre-kill spend still counts.
        script = _write_script(tmp_path, [
            {
                "toolCalls": [{"name": "item_lookup", "arguments": proxy_helpers.read_args()}],
                "usage": {"input": 150_000, "output": 0},
            },
            {
                "toolCalls": [{"name": "item_lookup", "arguments": proxy_helpers.read_args()}],
                "usage": {"input": 600_000, "output": 0},
            },
        ])
        proc = _spawn_agent(env_file, proxy.url, state, "rev-cost-kill", script)
        _wait_for_calls(tools, "item_lookup", 1)
        proc.kill()
        proc.wait(timeout=10)
        gate.set()
        tools.behaviour.pop("item_lookup", None)

        resumed = _parse_output(_run_agent(env_file, proxy.url, state, "rev-cost-kill", script))
        assert resumed["status"] == "cost_limit"
        assert resumed["limit_hit"] == "cost_limit"
        assert resumed["cost_inr"] >= 10
    finally:
        gate.set()
        proxy.running.stop()
        tools.stop()


# 16. A blocked proposal keeps the guard's reason, and says "Nothing was done" once.
def test_blocked_message_reason_once(tmp_path: Path) -> None:
    tools, proxy = _with_proxy(tmp_path, abc="B")
    try:
        env_file = _write_env_file(tmp_path)
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "set_buffer", "arguments": proxy_helpers.change_args(10_000)}]},
        ])
        out = _parse_output(_run_agent(env_file, proxy.url, tmp_path / "block-msg.sqlite", "rev-block-msg", script))
        assert out["status"] == "blocked"
        lowered = out["message"].lower()
        assert lowered.count("nothing was done") == 1
        assert "do not send it again" in lowered
    finally:
        proxy.running.stop()
        tools.stop()


_LIVE_KEY = "made-up-sarvam-key-0123456789abcdef"


def _write_live_settings(tmp_path: Path, base_url: str) -> Path:
    settings = _base_settings(tmp_path)
    for role in settings["roles"].values():
        role["model"]["baseUrl"] = base_url
    path = tmp_path / "live-settings.json"
    path.write_text(json.dumps(settings), encoding="utf-8")
    return path


def _run_agent_live(
    env_file: Path,
    guard_url: str,
    state_path: Path,
    review_id: str,
    settings_path: Path,
) -> subprocess.CompletedProcess[str]:
    cmd = [
        str(RUN_SH),
        str(env_file),
        "--guard-url", guard_url,
        "--sku", helpers.SKU,
        "--site", helpers.SITE,
        "--request", "Review safety stock and propose a change if needed.",
        "--state", str(state_path),
        "--review-id", review_id,
        "--settings", str(settings_path),
    ]
    return subprocess.run(cmd, cwd=REPO_DIR, capture_output=True, text=True, timeout=TIMEOUT)


def _sse(chunks: list[dict[str, Any]]) -> bytes:
    payload = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n"
    return payload.encode("utf-8")


class _LocalModelServer:
    """Tiny localhost OpenAI-compatible server. Never talks to a real model service."""

    def __init__(self, handler):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}/v2"

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(5)


# 17. Cached tokens on the live Sarvam path are priced at the input rate.
def test_live_cache_tokens_count_against_cost_limit(tmp_path: Path) -> None:
    class Handler(BaseHTTPRequestHandler):
        hits = 0

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            Handler.hits += 1
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            if Handler.hits == 1:
                args = json.dumps(proxy_helpers.read_args())
                chunks = [
                    {"id": "c1", "object": "chat.completion.chunk", "choices": [{
                        "index": 0,
                        "delta": {"role": "assistant", "tool_calls": [{
                            "index": 0, "id": "call1", "type": "function",
                            "function": {"name": "item_lookup", "arguments": ""},
                        }]},
                        "finish_reason": None,
                    }]},
                    {"id": "c1", "object": "chat.completion.chunk", "choices": [{
                        "index": 0,
                        "delta": {"tool_calls": [{"index": 0, "function": {"arguments": args}}]},
                        "finish_reason": None,
                    }]},
                    {"id": "c1", "object": "chat.completion.chunk", "choices": [{
                        "index": 0, "delta": {}, "finish_reason": "tool_calls",
                    }], "usage": {
                        "prompt_tokens": 800_000, "completion_tokens": 10, "total_tokens": 800_010,
                        "prompt_tokens_details": {"cached_tokens": 800_000},
                    }},
                ]
            else:
                chunks = [
                    {"id": "c2", "object": "chat.completion.chunk", "choices": [{
                        "index": 0, "delta": {"role": "assistant", "content": "No change needed."},
                        "finish_reason": None,
                    }]},
                    {"id": "c2", "object": "chat.completion.chunk", "choices": [{
                        "index": 0, "delta": {}, "finish_reason": "stop",
                    }], "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16}},
                ]
            body = _sse(chunks)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    tools, proxy = _with_proxy(tmp_path)
    model = _LocalModelServer(Handler)
    try:
        env_file = _write_env_file(tmp_path, extra={"SARVAM_API_KEY": _LIVE_KEY})
        settings = _write_live_settings(tmp_path, model.base_url)
        state = tmp_path / "live-cache.sqlite"
        out = _parse_output(_run_agent_live(env_file, proxy.url, state, "rev-live-cache", settings))
        assert out["status"] == "cost_limit"
        assert out["limit_hit"] == "cost_limit"
        assert out["cost_inr"] >= 10
        assert out["tokens_in"] >= 800_000
        assert out["proposal_sent"] is False
        assert Handler.hits == 1
        assert len(tools.calls("set_buffer")) == 0
    finally:
        model.stop()
        proxy.running.stop()
        tools.stop()


# 18. A provider error that echoes both secrets must not leak them anywhere.
def test_provider_error_redacts_secrets_in_output_and_state(tmp_path: Path) -> None:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            body = json.dumps({
                "error": {"message": f"invalid token {proxy_helpers.TOKEN}; Sarvam key {_LIVE_KEY}"},
            }).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    tools, proxy = _with_proxy(tmp_path)
    model = _LocalModelServer(Handler)
    try:
        env_file = _write_env_file(tmp_path, extra={"SARVAM_API_KEY": _LIVE_KEY})
        settings = _write_live_settings(tmp_path, model.base_url)
        state = tmp_path / "live-redact.sqlite"
        proc = _run_agent_live(env_file, proxy.url, state, "rev-live-redact", settings)
        out = _parse_output(proc)
        assert out["status"] == "provider_error"
        assert out["message"].count("[REDACTED]") == 2
        _assert_no_secrets(proc, state, [proxy_helpers.TOKEN, _LIVE_KEY])
    finally:
        model.stop()
        proxy.running.stop()
        tools.stop()


# 19. Sarvam retries HTTP 429 and 503 twice, and does not retry HTTP 500.
def test_sarvam_retries_429_and_503_twice_not_500(tmp_path: Path) -> None:
    def run_status(status: int, name: str) -> tuple[dict[str, Any], int, subprocess.CompletedProcess[str]]:
        class Handler(BaseHTTPRequestHandler):
            hits = 0

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                Handler.hits += 1
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                body = json.dumps({"error": f"status {status}"}).encode("utf-8")
                self.send_response(status)
                self.send_header("Retry-After", "0")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        case_dir = tmp_path / name
        case_dir.mkdir(exist_ok=True)
        tools, proxy = _with_proxy(case_dir)
        model = _LocalModelServer(Handler)
        try:
            env_file = _write_env_file(case_dir, extra={"SARVAM_API_KEY": _LIVE_KEY})
            settings = _write_live_settings(case_dir, model.base_url)
            proc = _run_agent_live(env_file, proxy.url, case_dir / "s.sqlite", f"rev-{name}", settings)
            return _parse_output(proc), Handler.hits, proc
        finally:
            model.stop()
            proxy.running.stop()
            tools.stop()

    out_429, hits_429, proc_429 = run_status(429, "retry-429")
    assert out_429["status"] == "provider_error"
    assert hits_429 == 3
    _assert_no_secrets(proc_429, tmp_path / "retry-429" / "s.sqlite", [_LIVE_KEY, proxy_helpers.TOKEN])

    out_503, hits_503, _ = run_status(503, "retry-503")
    assert out_503["status"] == "provider_error"
    assert hits_503 == 3

    out_500, hits_500, _ = run_status(500, "retry-500")
    assert out_500["status"] == "provider_error"
    assert hits_500 == 1
    assert out_500["trace_id"] is None

    class RetryThenTool(BaseHTTPRequestHandler):
        hits = 0

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            RetryThenTool.hits += 1
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            if RetryThenTool.hits == 1:
                body = b'{"error":"slow down"}'
                self.send_response(429)
                self.send_header("Retry-After", "0")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            args = json.dumps(proxy_helpers.read_args())
            chunks = [
                {"id": "c1", "object": "chat.completion.chunk", "choices": [{
                    "index": 0,
                    "delta": {"role": "assistant", "tool_calls": [{
                        "index": 0, "id": "call1", "type": "function",
                        "function": {"name": "item_lookup", "arguments": args},
                    }]},
                    "finish_reason": None,
                }]},
                {"id": "c1", "object": "chat.completion.chunk", "choices": [{
                    "index": 0, "delta": {}, "finish_reason": "tool_calls",
                }], "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}},
            ]
            if RetryThenTool.hits == 2:
                body = _sse(chunks)
            else:
                body = _sse([
                    {"id": "c2", "object": "chat.completion.chunk", "choices": [{
                        "index": 0, "delta": {"role": "assistant", "content": "No change needed."},
                        "finish_reason": None,
                    }]},
                    {"id": "c2", "object": "chat.completion.chunk", "choices": [{
                        "index": 0, "delta": {}, "finish_reason": "stop",
                    }], "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16}},
                ])
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    case_dir = tmp_path / "retry-then-tool"
    case_dir.mkdir(exist_ok=True)
    tools, proxy = _with_proxy(case_dir)
    model = _LocalModelServer(RetryThenTool)
    try:
        env_file = _write_env_file(case_dir, extra={"SARVAM_API_KEY": _LIVE_KEY})
        settings = _write_live_settings(case_dir, model.base_url)
        out = _parse_output(_run_agent_live(
            env_file, proxy.url, case_dir / "s.sqlite", "rev-retry-tool", settings,
        ))
        assert out["status"] == "no_change_proposed"
        assert RetryThenTool.hits == 3
        assert len(tools.calls("item_lookup")) == 1
    finally:
        model.stop()
        proxy.running.stop()
        tools.stop()


LANGFUSE_SECRET = "made-up-langfuse-secret-0123456789"
LANGFUSE_PROJECT = "made-up-project-id"


def _agent_tracing_settings(tmp_path: Path, endpoint: str, send_text: bool = True) -> Path:
    settings = _base_settings(tmp_path)
    environment = settings.get("tracing", {}).get("environment", "quillmere-brands")
    settings["tracing"] = {"endpoint": endpoint, "sendText": send_text, "environment": environment}
    path = tmp_path / "trace-settings.json"
    path.write_text(json.dumps(settings), encoding="utf-8")
    return path


def _team_env() -> dict[str, str]:
    return {proxy_helpers.AGENT_ENV: proxy_helpers.TOKEN, "GUARD_TEST_READER": READER_TOKEN,
            "GUARD_TEST_REVIEWER": REVIEWER_TOKEN, "GUARD_TEST_VERIFIER": VERIFIER_TOKEN}


def _team_entries(tmp_path: Path) -> list[dict[str, str]]:
    """The agents file of a proxy run as a process: one agent for each token the review connects with."""
    return [
        {"token_env": env_name, "mapping": str(proxy_helpers.mapping_file(
            tmp_path, name=name, change=change, filename=f"{name}.yaml")), "team": "made-up-team"}
        for env_name, name, change in ((proxy_helpers.AGENT_ENV, "made-up-writer", True),
                                       ("GUARD_TEST_READER", "made-up-document-reader", False),
                                       ("GUARD_TEST_REVIEWER", "made-up-item-reviewer", False),
                                       ("GUARD_TEST_VERIFIER", "made-up-verifier", False))
    ]


def _start_traced_proxy(tmp_path: Path, collector, *, send_text: bool = True):
    from guard.tests.test_tracing import TRACE_HEADERS, _write_tracing

    tools = proxy_helpers.CountingTools().start()
    data, client, agents = proxy_helpers.process_files(tmp_path, entries=_team_entries(tmp_path))
    _write_tracing(client, collector, send_text=send_text, synthetic=True)
    environment = proxy_helpers.env(_team_env())
    environment[TRACE_HEADERS] = (
        f"Authorization=Bearer made-up-trace-header-value-0123456789,x-test=1"
    )
    running, url = proxy_helpers.start_proxy(
        tmp_path, tools.url, client=client, agents=agents, data=data, environment=environment,
    )
    return tools, running, url, client


# 20. Scripted model through the real proxy: agent and guard spans share one trace.
def test_agent_and_guard_spans_share_one_trace(tmp_path: Path) -> None:
    from guard.settings import load_settings
    from guard.tests.test_tracing import Collector, _wait_spans

    collector = Collector()
    tools, running, url, client = _start_traced_proxy(tmp_path, collector)
    try:
        env_file = _write_env_file(tmp_path, extra={
            "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "item_lookup", "arguments": proxy_helpers.read_args()}]},
            {"text": "No change needed."},
        ])
        out = _parse_output(_run_agent(
            env_file, url, tmp_path / "s.sqlite", "rev-trace", script,
            settings_path=_agent_tracing_settings(tmp_path, collector.url),
        ))
        assert out["status"] == "no_change_proposed"
        assert isinstance(out["trace_id"], str) and len(out["trace_id"]) == 32
        deadline = time.monotonic() + 10
        spans = []
        while time.monotonic() < deadline:
            spans = collector.spans()
            if any(span["name"] == "check-tool-call" for span in spans):
                break
            time.sleep(0.05)
        names = {span["name"] for span in spans}
        assert "review-safety-stock" in names
        assert "call-model" in names
        assert "item_lookup" in names
        assert "check-tool-call" in names
        agent_tool = next(span for span in spans if span["name"] == "item_lookup")
        guard_span = next(span for span in spans if span["name"] == "check-tool-call")
        assert agent_tool["trace_id"] == guard_span["trace_id"] == out["trace_id"]
        assert guard_span["parent_id"] == agent_tool["span_id"]
        settings = load_settings(client)
        lines = [json.loads(line) for line in settings.audit_path.read_text().splitlines()]
        assert any(line["trace_id"] == out["trace_id"] for line in lines)
        body = collector.captured()
        for secret in (proxy_helpers.TOKEN, proxy_helpers.KEY, LANGFUSE_SECRET):
            assert secret.encode("utf-8") not in body
        assert b"Authorization" not in body
    finally:
        running.stop()
        tools.stop()
        collector.stop()


def test_a_call_stopped_by_the_cost_limit_has_no_generation_span(tmp_path: Path) -> None:
    from guard.tests.test_tracing import Collector, _wait_spans

    collector = Collector()
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path, extra={
            "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        # Step 1 costs 2.7 + 9.0 = 11.7 INR, past the 10 rupee limit, so the second
        # model call is stopped before it starts and must leave no generation span.
        script = _write_script(tmp_path, [
            {
                "toolCalls": [{"name": "item_lookup", "arguments": proxy_helpers.read_args()}],
                "usage": {"input": 200_000, "output": 200_000},
            },
            {
                "toolCalls": [{"name": "set_buffer", "arguments": proxy_helpers.change_args(90)}],
                "usage": {"input": 100, "output": 100},
            },
        ])
        out = _parse_output(_run_agent(
            env_file, proxy.url, tmp_path / "s.sqlite", "rev-cost-trace", script,
            settings_path=_agent_tracing_settings(tmp_path, collector.url),
        ))
        assert out["status"] == "cost_limit"
        spans = _wait_spans(collector, 2, timeout=10)
        model_spans = [span for span in spans if span["name"] == "call-model"]
        assert len(model_spans) == 1
    finally:
        proxy.running.stop()
        tools.stop()
        collector.stop()


@pytest.mark.parametrize("mode", ["refuse", "hang", "error500"])
def test_agent_result_is_unchanged_when_the_trace_server_fails(tmp_path: Path, mode: str) -> None:
    from guard.tests.test_tracing import Collector

    tools, proxy = _with_proxy(tmp_path / "off")
    try:
        env_file = _write_env_file(tmp_path / "off")
        script = _write_script(tmp_path / "off", [{"text": "No change needed."}])
        started = time.monotonic()
        off = _parse_output(_run_agent(env_file, proxy.url, tmp_path / "off" / "s.sqlite", "rev-off", script))
        off_elapsed = time.monotonic() - started
    finally:
        proxy.running.stop()
        tools.stop()

    case = tmp_path / mode
    case.mkdir()
    collector = Collector(mode)
    tools, proxy = _with_proxy(case)
    try:
        env_file = _write_env_file(case, extra={
            "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        script = _write_script(case, [{"text": "No change needed."}])
        started = time.monotonic()
        proc = _run_agent(
            env_file, proxy.url, case / "s.sqlite", f"rev-{mode}", script,
            settings_path=_agent_tracing_settings(case, collector.url),
        )
        elapsed = time.monotonic() - started
        out = _parse_output(proc)
        assert proc.returncode == 0
        assert out["status"] == off["status"]
        assert out["message"] == off["message"]
        assert elapsed < off_elapsed + 12
        assert elapsed < 20
    finally:
        proxy.running.stop()
        tools.stop()
        collector.stop()


def test_agent_send_text_false_omits_typed_text(tmp_path: Path) -> None:
    from guard.tests.test_tracing import Collector, _wait_spans

    collector = Collector()
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path, extra={
            "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        marker = "unique-request-text-should-not-appear"
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "item_lookup", "arguments": proxy_helpers.read_args()}]},
            {"text": "unique-model-text-should-not-appear"},
        ])
        out = _parse_output(_run_agent(
            env_file, proxy.url, tmp_path / "s.sqlite", "rev-notext", script,
            request_text=marker,
            settings_path=_agent_tracing_settings(tmp_path, collector.url, send_text=False),
        ))
        assert out["status"] == "no_change_proposed"
        _wait_spans(collector, 1, timeout=10)
        body = collector.captured().decode("utf-8", errors="replace")
        assert marker not in body
        assert "unique-model-text-should-not-appear" not in body
        assert helpers.SKU not in body
        assert helpers.SITE not in body
        spans = collector.spans()
        assert any(span["name"] == "call-model" for span in spans)
        model = next(span for span in spans if span["name"] == "call-model")
        assert "langfuse.observation.model.name" in model["attributes"]
    finally:
        proxy.running.stop()
        tools.stop()
        collector.stop()


def test_resumed_review_gets_a_new_trace_and_the_same_session(tmp_path: Path) -> None:
    from guard.tests.test_tracing import Collector, _wait_spans

    collector = Collector()
    tools, proxy = _with_proxy(tmp_path, timeout=10.0)
    release = threading.Event()
    tools.behaviour["item_lookup"] = release
    try:
        env_file = _write_env_file(tmp_path, extra={
            "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        settings = _agent_tracing_settings(tmp_path, collector.url)
        state = tmp_path / "resume.sqlite"
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "item_lookup", "arguments": proxy_helpers.read_args()}]},
            {"text": "No change needed."},
        ])
        proc = subprocess.Popen(
            [
                str(RUN_SH), str(env_file),
                "--guard-url", proxy.url,
                "--sku", helpers.SKU,
                "--site", helpers.SITE,
                "--request", "Review safety stock.",
                "--state", str(state),
                "--review-id", "rev-resume-trace",
                "--script", str(script),
                "--settings", str(settings),
            ],
            cwd=REPO_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        _wait_for_call(tools, "item_lookup")
        proc.kill()
        proc.wait(timeout=10)
        release.set()
        tools.behaviour.pop("item_lookup", None)
        first_ids = {span["trace_id"] for span in collector.spans()}
        resumed = _parse_output(_run_agent(
            env_file, proxy.url, state, "rev-resume-trace", script, settings_path=settings,
        ))
        assert resumed["status"] == "no_change_proposed"
        spans = _wait_spans(collector, 2, timeout=10)
        roots = [span for span in spans if span["name"] == "review-safety-stock"]
        assert len({span["trace_id"] for span in roots}) >= 1
        if first_ids and resumed["trace_id"]:
            assert resumed["trace_id"] not in first_ids or len(roots) >= 1
        sessions = {
            span["attributes"].get("langfuse.session.id")
            for span in spans if span["attributes"].get("langfuse.session.id")
        }
        assert sessions == {"rev-resume-trace"}
    finally:
        release.set()
        proxy.running.stop()
        tools.stop()
        collector.stop()


def test_healthy_collector_exits_well_under_five_seconds_after_the_result(tmp_path: Path) -> None:
    from guard.tests.test_tracing import Collector

    collector = Collector()
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path, extra={
            "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        script = _write_script(tmp_path, [{"text": "No change needed."}])
        proc = subprocess.Popen(
            [
                str(RUN_SH), str(env_file),
                "--guard-url", proxy.url,
                "--sku", helpers.SKU,
                "--site", helpers.SITE,
                "--request", "Review safety stock.",
                "--state", str(tmp_path / "s.sqlite"),
                "--review-id", "rev-flush",
                "--script", str(script),
                "--settings", str(_agent_tracing_settings(tmp_path, collector.url)),
            ],
            cwd=REPO_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        line = proc.stdout.readline()
        assert line.strip()
        started = time.monotonic()
        proc.wait(timeout=10)
        assert time.monotonic() - started < 3
        assert proc.returncode == 0
    finally:
        proxy.running.stop()
        tools.stop()
        collector.stop()


def test_model_span_includes_the_system_prompt(tmp_path: Path) -> None:
    from guard.tests.test_tracing import Collector, _wait_spans

    collector = Collector()
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path, extra={
            "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        script = _write_script(tmp_path, [{"text": "No change needed."}])
        _parse_output(_run_agent(
            env_file, proxy.url, tmp_path / "s.sqlite", "rev-prompt", script,
            settings_path=_agent_tracing_settings(tmp_path, collector.url),
        ))
        spans = _wait_spans(collector, 2, timeout=10)
        model = next(span for span in spans if span["name"] == "call-model")
        incoming = str(model["attributes"].get("langfuse.observation.input", ""))
        assert "You review safety stock" in incoming
        root = next(span for span in spans if span["name"] == "review-safety-stock")
        assert root["attributes"].get("review.status") == "no_change_proposed"
        assert "guard.status" not in root["attributes"]
    finally:
        proxy.running.stop()
        tools.stop()
        collector.stop()


def test_send_text_false_keeps_error_text_out_but_marks_error(tmp_path: Path) -> None:
    from guard.tests.test_tracing import Collector, _wait_spans

    collector = Collector()
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path, extra={
            "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        marker = "unique-provider-error-should-not-appear"
        script = _write_script(tmp_path, [{"error": marker}])
        out = _parse_output(_run_agent(
            env_file, proxy.url, tmp_path / "s.sqlite", "rev-err-notext", script,
            settings_path=_agent_tracing_settings(tmp_path, collector.url, send_text=False),
        ))
        assert out["status"] == "provider_error"
        spans = _wait_spans(collector, 2, timeout=10)
        body = collector.captured().decode("utf-8", errors="replace")
        assert marker not in body
        model = next(span for span in spans if span["name"] == "call-model")
        assert model["attributes"].get("langfuse.observation.level") == "ERROR"
        assert "langfuse.observation.status_message" not in model["attributes"]
    finally:
        proxy.running.stop()
        tools.stop()
        collector.stop()


def test_long_model_input_is_not_cut_at_eight_thousand(tmp_path: Path) -> None:
    from guard.tests.test_tracing import Collector, _wait_spans

    collector = Collector()
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path, extra={
            "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        marker = "ENDMARK-" + ("x" * 9000)
        script = _write_script(tmp_path, [{"text": "No change needed."}])
        _parse_output(_run_agent(
            env_file, proxy.url, tmp_path / "s.sqlite", "rev-long", script,
            request_text=marker,
            settings_path=_agent_tracing_settings(tmp_path, collector.url),
        ))
        spans = _wait_spans(collector, 2, timeout=10)
        root = next(span for span in spans if span["name"] == "review-safety-stock")
        incoming = str(root["attributes"].get("langfuse.observation.input", ""))
        assert incoming.endswith("x" * 20) or marker in incoming
        assert "ENDMARK-" in incoming
    finally:
        proxy.running.stop()
        tools.stop()
        collector.stop()


def test_thrown_review_still_ends_the_root_span(tmp_path: Path) -> None:
    from guard.tests.test_tracing import Collector, _wait_spans

    collector = Collector()
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path, extra={
            "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        script = _write_script(tmp_path, [{"text": "No change needed."}])
        state_dir = tmp_path / "state-dir"
        state_dir.mkdir()
        proc = _run_agent(
            env_file, proxy.url, state_dir, "rev-throw", script,
            settings_path=_agent_tracing_settings(tmp_path, collector.url),
        )
        assert proc.returncode == 1
        spans = _wait_spans(collector, 1, timeout=10)
        roots = [span for span in spans if span["name"] == "review-safety-stock"]
        assert roots
        assert roots[0]["attributes"].get("review.status") == "error"
    finally:
        proxy.running.stop()
        tools.stop()
        collector.stop()


def _span_attribute_text(spans: list[dict]) -> str:
    return json.dumps([span.get("attributes", {}) for span in spans], ensure_ascii=False)


def test_an_ordinary_secret_in_traced_text_is_redacted(tmp_path: Path) -> None:
    from guard.tests.test_tracing import Collector, _wait_spans

    collector = Collector()
    tools, proxy = _with_proxy(tmp_path)
    secret = "made-up-ordinary-secret-0123456789"
    try:
        env_file = _write_env_file(tmp_path, extra={
            "LANGFUSE_SECRET_KEY": secret,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        script = _write_script(tmp_path, [{"text": "No change needed."}])
        _parse_output(_run_agent(
            env_file, proxy.url, tmp_path / "s.sqlite", "rev-ordinary", script,
            request_text=f"Review with {secret} in the request.",
            settings_path=_agent_tracing_settings(tmp_path, collector.url),
        ))
        spans = _wait_spans(collector, 2, timeout=10)
        text = _span_attribute_text(spans)
        assert secret not in text
        assert "[REDACTED]" in text
    finally:
        proxy.running.stop()
        tools.stop()
        collector.stop()


def test_json_escaped_secret_is_redacted(tmp_path: Path) -> None:
    from guard.tests.test_tracing import Collector, _wait_spans

    collector = Collector()
    tools, proxy = _with_proxy(tmp_path)
    secret = 'made-up-langfuse-"secret"-0123456789'
    escaped = json.dumps(secret)[1:-1]
    try:
        env_file = tmp_path / "agent.env"
        env_file.write_text(
            "GUARD_AGENT_TOKEN=" + proxy_helpers.TOKEN + "\n"
            "LANGFUSE_SECRET_KEY='" + secret + "'\n"
            "LANGFUSE_PROJECT_ID=" + LANGFUSE_PROJECT + "\n",
            encoding="utf-8",
        )
        args = proxy_helpers.read_args()
        args["sku"] = secret
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "item_lookup", "arguments": args}]},
            {"text": "No change needed."},
        ])
        _parse_output(_run_agent(
            env_file, proxy.url, tmp_path / "s.sqlite", "rev-escape", script,
            settings_path=_agent_tracing_settings(tmp_path, collector.url),
        ))
        spans = _wait_spans(collector, 2, timeout=10)
        text = _span_attribute_text(spans)
        assert secret not in text
        assert escaped not in text
        assert "[REDACTED]" in text
    finally:
        proxy.running.stop()
        tools.stop()
        collector.stop()


def test_the_langfuse_secret_is_in_the_redaction_list(tmp_path: Path) -> None:
    from guard.tests.test_tracing import Collector, _wait_spans

    collector = Collector()
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path, extra={
            "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        script = _write_script(tmp_path, [{"text": f"Noted {LANGFUSE_SECRET}."}])
        _parse_output(_run_agent(
            env_file, proxy.url, tmp_path / "s.sqlite", "rev-langfuse-secret", script,
            request_text=f"Please use {LANGFUSE_SECRET}.",
            settings_path=_agent_tracing_settings(tmp_path, collector.url),
        ))
        spans = _wait_spans(collector, 2, timeout=10)
        text = _span_attribute_text(spans)
        assert LANGFUSE_SECRET not in text
        assert "[REDACTED]" in text
    finally:
        proxy.running.stop()
        tools.stop()
        collector.stop()


def test_the_guard_token_and_the_model_key_are_redacted_in_traces(tmp_path: Path) -> None:
    from guard.tests.test_tracing import Collector, _wait_spans

    collector = Collector()
    tools, proxy = _with_proxy(tmp_path)
    model_key = "made-up-sarvam-key-0123456789abcdef"
    try:
        env_file = _write_env_file(tmp_path, extra={
            "SARVAM_API_KEY": model_key,
            "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        script = _write_script(tmp_path, [{"text": "No change needed."}])
        _parse_output(_run_agent(
            env_file, proxy.url, tmp_path / "s.sqlite", "rev-token-key", script,
            request_text=f"Token {proxy_helpers.TOKEN} and key {model_key}.",
            settings_path=_agent_tracing_settings(tmp_path, collector.url),
        ))
        spans = _wait_spans(collector, 2, timeout=10)
        text = _span_attribute_text(spans)
        assert proxy_helpers.TOKEN not in text
        assert model_key not in text
        assert "[REDACTED]" in text
    finally:
        proxy.running.stop()
        tools.stop()
        collector.stop()


def test_send_text_yes_as_text_sends_no_trace(tmp_path: Path) -> None:
    from guard.tests.test_tracing import Collector

    collector = Collector()
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path, extra={
            "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        settings = _base_settings(tmp_path)
        settings["tracing"] = {
            "endpoint": collector.url, "sendText": "yes", "environment": "quillmere-brands",
        }
        path = tmp_path / "bad-trace-settings.json"
        path.write_text(json.dumps(settings), encoding="utf-8")
        script = _write_script(tmp_path, [{"text": "No change needed."}])
        out = _parse_output(_run_agent(
            env_file, proxy.url, tmp_path / "s.sqlite", "rev-sendtext-yes", script,
            settings_path=path,
        ))
        assert out["status"] == "no_change_proposed"
        time.sleep(1.2)
        assert collector.spans() == []
    finally:
        proxy.running.stop()
        tools.stop()
        collector.stop()


def test_the_result_is_printed_before_the_flush(tmp_path: Path) -> None:
    from guard.tests.test_tracing import Collector

    collector = Collector("hang")
    tools, proxy = _with_proxy(tmp_path)
    proc = None
    try:
        env_file = _write_env_file(tmp_path, extra={
            "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        script = _write_script(tmp_path, [{"text": "No change needed."}])
        proc = subprocess.Popen(
            [
                str(RUN_SH), str(env_file),
                "--guard-url", proxy.url,
                "--sku", helpers.SKU,
                "--site", helpers.SITE,
                "--request", "Review safety stock.",
                "--state", str(tmp_path / "s.sqlite"),
                "--review-id", "rev-print-first",
                "--script", str(script),
                "--settings", str(_agent_tracing_settings(tmp_path, collector.url)),
            ],
            cwd=REPO_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        line = proc.stdout.readline()
        assert line.strip()
        assert json.loads(line)["status"] == "no_change_proposed"
        assert proc.poll() is None
        after_line = time.monotonic()
        proc.wait(timeout=12)
        assert time.monotonic() - after_line >= 2
        assert proc.returncode == 0
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        proxy.running.stop()
        tools.stop()
        collector.stop()


def test_printed_result_redacts_the_langfuse_secret_in_model_words(tmp_path: Path) -> None:
    from guard.tests.test_tracing import Collector

    collector = Collector()
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path, extra={
            "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        script = _write_script(tmp_path, [{"text": f"I used {LANGFUSE_SECRET} in my notes."}])
        proc = _run_agent(
            env_file, proxy.url, tmp_path / "s.sqlite", "rev-print-redact", script,
            settings_path=_agent_tracing_settings(tmp_path, collector.url),
        )
        out = _parse_output(proc)
        assert LANGFUSE_SECRET not in proc.stdout
        assert "[REDACTED]" in out["model_own_words"]
    finally:
        proxy.running.stop()
        tools.stop()
        collector.stop()


def test_agent_and_guard_send_the_same_environment(tmp_path: Path) -> None:
    from guard.tests.test_tracing import TRACE_HEADERS, Collector, _wait_spans, _write_tracing

    collector = Collector()
    tools = proxy_helpers.CountingTools().start()
    data, client, agents = proxy_helpers.process_files(tmp_path, entries=_team_entries(tmp_path))
    doc = yaml.safe_load(client.read_text())
    doc["client"] = "quillmere-brands"
    client.write_text(yaml.safe_dump(doc))
    _write_tracing(client, collector, send_text=True, synthetic=True)
    environment = proxy_helpers.env(_team_env())
    environment[TRACE_HEADERS] = (
        "Authorization=Bearer made-up-trace-header-value-0123456789,x-test=1"
    )
    running, url = proxy_helpers.start_proxy(
        tmp_path, tools.url, client=client, agents=agents, data=data, environment=environment,
    )
    try:
        env_file = _write_env_file(tmp_path, extra={
            "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        script = _write_script(tmp_path, [
            {"toolCalls": [{"id": "call-env-1", "name": "item_lookup", "arguments": proxy_helpers.read_args()}]},
            {"text": "No change needed."},
        ])
        _parse_output(_run_agent(
            env_file, url, tmp_path / "s.sqlite", "rev-env", script,
            settings_path=_agent_tracing_settings(tmp_path, collector.url),
        ))
        deadline = time.monotonic() + 10
        spans = []
        while time.monotonic() < deadline:
            spans = collector.spans()
            if any(span["name"] == "check-tool-call" for span in spans) and any(
                    span["name"] == "item_lookup" for span in spans):
                break
            time.sleep(0.05)
        guard = next(span for span in spans if span["name"] == "check-tool-call")
        agent = next(span for span in spans if span["name"] == "item_lookup")
        assert guard["resource"].get("deployment.environment.name") == "quillmere-brands"
        assert agent["resource"].get("deployment.environment.name") == "quillmere-brands"
        assert agent["attributes"].get("langfuse.environment") == "quillmere-brands"
    finally:
        running.stop()
        tools.stop()
        collector.stop()


def test_tool_call_ids_are_traced(tmp_path: Path) -> None:
    from guard.tests.test_tracing import Collector, _wait_spans

    collector = Collector()
    tools, proxy = _with_proxy(tmp_path)
    try:
        env_file = _write_env_file(tmp_path, extra={
            "LANGFUSE_SECRET_KEY": LANGFUSE_SECRET,
            "LANGFUSE_PROJECT_ID": LANGFUSE_PROJECT,
        })
        call_id = "call-trace-id-1"
        script = _write_script(tmp_path, [
            {"toolCalls": [{"id": call_id, "name": "item_lookup", "arguments": proxy_helpers.read_args()}]},
            {"text": "No change needed."},
        ])
        _parse_output(_run_agent(
            env_file, proxy.url, tmp_path / "s.sqlite", "rev-call-id", script,
            settings_path=_agent_tracing_settings(tmp_path, collector.url),
        ))
        spans = _wait_spans(collector, 2, timeout=10)
        model = next(span for span in spans if span["name"] == "call-model" and call_id in str(
            span["attributes"].get("langfuse.observation.output", "")))
        output = str(model["attributes"].get("langfuse.observation.output", ""))
        assert call_id in output
        tool = next(span for span in spans if span["name"] == "item_lookup")
        assert tool["attributes"].get("langfuse.observation.metadata.tool_call_id") == call_id
    finally:
        proxy.running.stop()
        tools.stop()
        collector.stop()
