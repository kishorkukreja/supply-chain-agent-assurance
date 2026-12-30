"""Day 06: the guard as an authenticated MCP proxy. No LLM and no network beyond localhost."""
from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import socket
import sqlite3
import subprocess
import sys
import threading
from contextlib import suppress
from types import SimpleNamespace

import anyio
import httpx2
import mcp.types as types
import pandas as pd
import pytest
import yaml
from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client

from guard.holds import HoldQueue
from guard.proxy import (
    AGENT_SCOPE, STATUS, GuardProxy, ProxyConfigError, create_stores, load_agents, main as proxy_main, open_context,
)
from guard.settings import REPO_DIR, load_settings
from guard.tests import helpers
from guard.upstream import Upstream
from guard.tests.proxy_helpers import (
    AGENT_ENV, KEY, OTHER_ENV, OTHER_TOKEN, QUILLMERE_TOKENS, TOKEN, CountingTools, ProxyProcess, ThreadApp,
    agents_file, audit, call, change_args, env, in_process_proxy, list_tools, mapping_file, process_files,
    raw_status, read_args, result_text, run_proxy, start_proxy, status, wait_for_outcome,
)


@pytest.fixture
def tools():
    server = CountingTools().start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def proxy(tmp_path, tools):
    running = in_process_proxy(tmp_path, tools)
    try:
        yield running
    finally:
        running.running.stop()


# 1. Allowed calls, both client modes, as real proxy processes ---------------------------------------------------------
@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_allowed_read_and_change_once_exact_arguments_and_audit(tmp_path, tools, mode):
    running, url = start_proxy(tmp_path, tools.url)
    try:
        integer = asyncio.run(call(url, "item_lookup", read_args(42), mode=mode))
        floating = asyncio.run(call(url, "set_buffer", change_args(90.0), mode=mode))  # a read takes whole days only
        changed = asyncio.run(call(url, "item_lookup", read_args(365), mode=mode))
        assert [status(r) for r in (integer, floating, changed)] == ["allowed"] * 3
        assert all(r.is_error is False for r in (integer, floating, changed))
        assert tools.calls("level_read") == [("level_read", {"sku": helpers.SKU, "site": helpers.SITE})]
        received = [call for call in tools.calls() if call[0] != "level_read"]
        assert len(received) == 3
        assert received[0][1]["value"] == 42 and type(received[0][1]["value"]) is int
        assert received[1] == ("set_buffer", change_args(90.0)) and type(received[1][1]["safety_stock"]) is float
        assert received[2] == ("item_lookup", read_args(365))
        client = load_settings(tmp_path / "client.yaml")
        lines = [json.loads(line) for line in client.audit_path.read_text().splitlines()]
        for tool in ("item_lookup", "set_buffer"):
            events = [line["event"] for line in lines if line["tool"] == tool]
            assert events == ["decision", "outcome"] * (2 if tool == "item_lookup" else 1)
        assert [line["result"] for line in lines if line["event"] == "outcome"] == ["done"] * 3
    finally:
        running.stop()


# 2 and 14. Blocks, an existing but unmapped tool, holds, and the deliberately narrow held reply -----------------------
def test_blocked_unmapped_and_held_reach_nothing_and_have_right_audit(tmp_path, tools):
    proxy = in_process_proxy(tmp_path, tools, abc="A")
    try:
        blocked = asyncio.run(call(proxy.url, "set_buffer", change_args(10000)))
        unmapped = asyncio.run(call(proxy.url, "hidden_lookup", {}))
        held = asyncio.run(call(proxy.url, "set_buffer", change_args()))
        repeated = asyncio.run(call(proxy.url, "set_buffer", change_args()))
        assert [status(r) for r in (blocked, unmapped, held, repeated)] == ["blocked", "blocked", "held", "held"]
        assert tools.calls() == []
        assert result_text(blocked).startswith("BLOCKED. Nothing was done.")
        assert result_text(blocked).endswith("Do not send it again.")
        assert held.meta["supply-chain-guard/hold_id"] == repeated.meta["supply-chain-guard/hold_id"]
        for result in (held, repeated):
            text = result_text(result)
            assert text == (f"NOT DONE. Held as hold #{held.meta['supply-chain-guard/hold_id']}. Nothing has changed. "
                            "A person must decide. Do not send it again.")
            assert "run_approved" not in text and "100" not in text
        lines = audit(proxy.ctx)
        assert [(line["event"], line["outcome"]) for line in lines] == [
            ("decision", "block"), ("decision", "block"), ("decision", "hold"), ("decision", "hold"),
        ]
        assert lines[1]["tool"] == "hidden_lookup" and lines[1]["action"] is None
    finally:
        proxy.running.stop()


# 3. Per-request identity for two agents -------------------------------------------------------------------------------
def test_two_agents_have_their_own_lists_audit_and_identity_even_at_once(tmp_path, tools):
    proxy = in_process_proxy(tmp_path, tools, two_agents=True)
    try:
        _, writer_list = asyncio.run(list_tools(proxy.url, TOKEN))
        _, reader_list = asyncio.run(list_tools(proxy.url, OTHER_TOKEN))
        assert {tool.name for tool in writer_list.tools} == {"item_lookup", "set_buffer", "level_read"}
        assert {tool.name for tool in reader_list.tools} == {"item_lookup"}
        allowed = asyncio.run(call(proxy.url, "set_buffer", change_args(), TOKEN))
        blocked = asyncio.run(call(proxy.url, "set_buffer", change_args(91), OTHER_TOKEN))
        assert status(allowed) == "allowed" and status(blocked) == "blocked"
        assert len(tools.calls("set_buffer")) == 1
        assert "made-up-reader" in result_text(blocked)

        async def concurrent():
            results = []
            for _ in range(2):
                results.extend(await asyncio.gather(
                    call(proxy.url, "set_buffer", change_args(92), OTHER_TOKEN),
                    call(proxy.url, "item_lookup", read_args(), TOKEN),
                    call(proxy.url, "item_lookup", read_args(), OTHER_TOKEN),
                ))
            return results

        results = asyncio.run(concurrent())
        assert [status(r) for r in results[0::3]] == ["blocked"] * 2
        assert [status(r) for r in results[1::3]] == ["allowed"] * 2
        assert [status(r) for r in results[2::3]] == ["allowed"] * 2
        assert len(tools.calls("set_buffer")) == 1
        lines = audit(proxy.ctx)
        reader_changes = [line for line in lines if line["tool"] == "set_buffer" and line["outcome"] == "block"]
        assert reader_changes and all(line["agent"] == "made-up-reader" for line in reader_changes)
        reads = [line for line in lines if line["event"] == "decision" and line["tool"] == "item_lookup"]
        assert Counter(line["agent"] for line in reads) == {"made-up-writer": 2, "made-up-reader": 2}
    finally:
        proxy.running.stop()


# 4. HTTP authentication -----------------------------------------------------------------------------------------------
def test_bad_auth_duplicate_headers_tool_key_and_other_paths_are_401(proxy, tools):
    cases = [
        (), (b"Authorization: Bearer wrong-made-up-token-0123456789abcdef",),
        (b"Authorization: Bearer " + TOKEN.encode(), b"Authorization: Bearer " + OTHER_TOKEN.encode()),
        (b"Authorization: Bearer " + KEY.encode(),),
    ]
    for headers in cases:
        assert raw_status(proxy.url, headers) == 401
    assert raw_status(proxy.url, path="/not-mcp") == 401
    assert raw_status(proxy.url, (b"Authorization: " + TOKEN.encode(),)) == 401
    assert tools.calls() == []


# 5. A dead guard and stores lost while it runs ------------------------------------------------------------------------
def test_killed_guard_means_the_call_fails_and_nothing_reaches_tools(tmp_path, tools):
    running, url = start_proxy(tmp_path, tools.url)
    running.stop(kill=True)
    with pytest.raises(Exception):
        asyncio.run(call(url, "item_lookup", read_args()))
    assert tools.calls() == []


@pytest.mark.parametrize("missing", ["audit", "record", "queue"])
def test_missing_stores_while_running_block_reads_and_changes(tmp_path, tools, missing):
    proxy = in_process_proxy(tmp_path, tools)
    try:
        if missing == "audit":
            proxy.ctx.audit.path.unlink()
        elif missing == "record":
            proxy.ctx.record.path.unlink()
        else:
            with sqlite3.connect(proxy.ctx.record.path) as conn:
                conn.execute("DROP TABLE holds")
        read = asyncio.run(call(proxy.url, "item_lookup", read_args()))
        changed = asyncio.run(call(proxy.url, "set_buffer", change_args()))
        assert status(read) == status(changed) == "blocked"
        assert tools.calls() == []
        if missing != "audit":
            assert [line["outcome"] for line in audit(proxy.ctx)] == ["block", "block"]
    finally:
        proxy.running.stop()


# 6. One send and a raised outcome for every upstream failure ----------------------------------------------------------
@pytest.mark.parametrize("failure", ["is_error", "timeout", "drop", "input"])
def test_change_failures_are_sent_once_logged_raised_then_item_is_blocked(tmp_path, tools, failure):
    proxy = in_process_proxy(tmp_path, tools, timeout=2.0 if failure == "timeout" else 5.0)
    tools.behaviour["set_buffer"] = 5 if failure == "timeout" else failure
    try:
        result = asyncio.run(call(proxy.url, "set_buffer", change_args()))
        assert status(result) == "outcome_unknown"
        assert result.is_error is True and "OUTCOME UNKNOWN" in result_text(result)
        assert "made-up tool error" not in result_text(result)
        assert len(tools.calls("set_buffer")) == 1
        lines = audit(proxy.ctx)
        assert [(line["event"], line["outcome"], line["result"]) for line in lines] == [
            ("decision", "allow", None), ("outcome", "allow", "raised"),
        ]
        again = asyncio.run(call(proxy.url, "set_buffer", change_args()))
        assert status(again) == "blocked" and len(tools.calls("set_buffer")) == 1
        assert "has not finished cleanly" in result_text(again)
    finally:
        proxy.running.stop()


def test_slow_call_over_five_seconds_succeeds_with_default_timeout(tmp_path, tools):
    proxy = in_process_proxy(tmp_path, tools, timeout=None)
    tools.behaviour["set_buffer"] = 6.0
    try:
        result = asyncio.run(call(proxy.url, "set_buffer", change_args(), timeout=15.0))
        assert status(result) == "allowed"
        assert result.is_error is False
        assert len(tools.calls("set_buffer")) == 1
    finally:
        proxy.running.stop()


def test_read_is_error_is_failed_with_none_of_the_upstream_text(proxy, tools):
    tools.behaviour["item_lookup"] = "is_error"
    result = asyncio.run(call(proxy.url, "item_lookup", read_args()))
    assert status(result) == "failed" and result.is_error is True
    assert result_text(result) == "The read failed."
    assert result.meta[STATUS] == "failed" and "upstream" not in result.meta
    assert len(tools.calls("item_lookup")) == 1
    assert audit(proxy.ctx)[-1]["result"] == "raised"


# 7. Disconnect does not abandon guarded_call ---------------------------------------------------------------------------
def test_agent_disconnect_during_change_still_runs_once_and_writes_outcome(tmp_path, tools):
    gate = threading.Event()
    tools.behaviour["set_buffer"] = gate
    running, url = start_proxy(tmp_path, tools.url)
    try:
        async def disconnect():
            async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}) as http:
                async with Client(streamable_http_client(url, http_client=http)) as client:
                    task = asyncio.create_task(client.session.call_tool("set_buffer", change_args()))
                    while not tools.calls("set_buffer"):
                        await asyncio.sleep(0.01)
                    task.cancel()
                    with suppress(BaseException):
                        await task

        asyncio.run(disconnect())
        gate.set()
        lines = wait_for_outcome(tmp_path / "audit.jsonl")
        assert len(tools.calls("set_buffer")) == 1
        assert [(line["event"], line["result"]) for line in lines] == [("decision", None), ("outcome", "done")]
    finally:
        gate.set()
        running.stop()


# 8. The tool ran but its outcome could not be logged -------------------------------------------------------------------
def test_log_break_after_tool_ran_returns_ran_not_logged(tmp_path, tools):
    gate = threading.Event()
    proxy = in_process_proxy(tmp_path, tools)
    tools.behaviour["set_buffer"] = gate
    try:
        async def run():
            task = asyncio.create_task(call(proxy.url, "set_buffer", change_args()))
            while not tools.calls("set_buffer"):
                await asyncio.sleep(0.01)
            proxy.ctx.audit.path.unlink()
            gate.set()
            return await task

        result = asyncio.run(run())
        assert status(result) == "ran_not_logged"
        assert result_text(result) == ("The tool DID run, but the guard could not log the outcome. A person must check. "
                                       "Do not send it again.")
        assert len(tools.calls("set_buffer")) == 1
    finally:
        gate.set()
        proxy.running.stop()


# 9. One change per item even when two calls arrive together ------------------------------------------------------------
def test_two_simultaneous_changes_for_one_item_run_only_once(tmp_path, tools):
    gate = threading.Event()
    proxy = in_process_proxy(tmp_path, tools)
    tools.behaviour["set_buffer"] = gate
    try:
        async def run():
            first = asyncio.create_task(call(proxy.url, "set_buffer", change_args()))
            second = asyncio.create_task(call(proxy.url, "set_buffer", change_args(91)))
            while not tools.calls("set_buffer"):
                await asyncio.sleep(0.01)
            gate.set()
            return await asyncio.gather(first, second)

        results = asyncio.run(run())
        assert sorted(status(result) for result in results) == ["allowed", "blocked"]
        assert len(tools.calls("set_buffer")) == 1
        assert [line["event"] for line in audit(proxy.ctx)].count("decision") == 2
        assert [line["event"] for line in audit(proxy.ctx)].count("outcome") == 1
    finally:
        gate.set()
        proxy.running.stop()


# 10. Reviewed annotations and proxy metadata replace everything from upstream ------------------------------------------
def test_tool_list_and_results_drop_upstream_meta_annotations_and_other_fields(proxy, tools):
    _, listed = asyncio.run(list_tools(proxy.url))
    by_name = {tool.name: tool for tool in listed.tools}
    assert set(by_name) == {"item_lookup", "set_buffer", "level_read"}
    assert by_name["item_lookup"].annotations.read_only_hint is True
    assert by_name["set_buffer"].annotations.read_only_hint is False
    for tool in by_name.values():
        assert tool.meta is None and tool.title is None and tool.output_schema is None
        assert tool.annotations.title is None and tool.annotations.destructive_hint is None
        assert tool.annotations.idempotent_hint is None and tool.annotations.open_world_hint is None
    result = asyncio.run(call(proxy.url, "item_lookup", read_args()))
    assert result.meta[STATUS] == "allowed" and "upstream" not in result.meta
    assert result.structured_content["sku"] == helpers.SKU
    assert tools.listings >= 1


# 11 and 12. Only mapped tools; no other MCP surface or approval shortcut -----------------------------------------------
def test_only_tools_capability_resources_and_prompts_are_refused(proxy):
    async def run():
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}) as http:
            async with Client(streamable_http_client(proxy.url, http_client=http)) as client:
                capabilities = client.session.server_capabilities
                assert capabilities.tools is not None
                assert capabilities.resources is None and capabilities.prompts is None
                with pytest.raises(MCPError):
                    await client.session.list_resources()
                with pytest.raises(MCPError):
                    await client.session.list_prompts()
    asyncio.run(run())


def test_approvals_queue_and_settings_are_not_tools_and_names_are_blocked(proxy, tools):
    _, listed = asyncio.run(list_tools(proxy.url))
    names = {tool.name for tool in listed.tools}
    assert not {"approve", "run_approved", "list_holds", "settings"} & names
    for name in ("approve", "run_approved", "list_holds", "settings"):
        result = asyncio.run(call(proxy.url, name, {}))
        assert status(result) == "blocked" and "unmapped tools are blocked" in result_text(result)
    assert tools.calls() == []


# 13. Startup validation and one-time store creation --------------------------------------------------------------------
def test_create_stores_once_and_refuse_second_time(tmp_path):
    data, client, agents = process_files(tmp_path)
    environment = env(tokens={}, key=None)
    first = run_proxy(client, agents, data, environment, create=True)
    assert first.returncode == 0, first.stderr
    settings = load_settings(client)
    assert settings.record_path.is_file() and settings.audit_path.is_file()
    HoldQueue.open(settings.record_path)
    second = run_proxy(client, agents, data, environment, create=True)
    assert second.returncode == 1 and "already exist" in second.stderr
    assert KEY not in first.stdout + first.stderr + second.stdout + second.stderr


def test_missing_stores_refuse_start_and_name_create_stores(tmp_path):
    data, client, agents = process_files(tmp_path)
    result = run_proxy(client, agents, data, env())
    assert result.returncode == 1 and "--create-stores" in result.stderr
    assert "listening on" not in result.stdout
    assert TOKEN not in result.stdout + result.stderr and KEY not in result.stdout + result.stderr


def test_every_agent_and_key_configuration_problem_refuses_start_without_secrets(tmp_path, monkeypatch, capsys):
    data, client, normal_agents = process_files(tmp_path)
    approvers = load_settings(client).approvers
    mapping = mapping_file(tmp_path)
    other_mapping = mapping_file(tmp_path, filename="other.yaml")
    same_name_mapping = mapping_file(tmp_path, name=" MADE-UP-WRITER ", filename="same-name.yaml")
    approver_mapping = mapping_file(tmp_path, name=" demo-planner-1 ", filename="approver.yaml")
    unknown_top = tmp_path / "unknown-top.yaml"
    unknown_top.write_text(yaml.safe_dump({"agents": [], "extra": True}))
    unknown_entry = agents_file(
        tmp_path, [{"token_env": AGENT_ENV, "mapping": str(mapping), "team": "t", "extra": True}], "unknown-entry.yaml",
    )
    missing_entry = agents_file(tmp_path, [{"token_env": AGENT_ENV}], "missing-entry.yaml")
    duplicate_tokens = agents_file(tmp_path, [
        {"token_env": AGENT_ENV, "mapping": str(mapping), "team": "t"},
        {"token_env": OTHER_ENV, "mapping": str(other_mapping), "team": "t"},
    ], "duplicate-tokens.yaml")
    duplicate_names = agents_file(tmp_path, [
        {"token_env": AGENT_ENV, "mapping": str(mapping), "team": "t"},
        {"token_env": OTHER_ENV, "mapping": str(same_name_mapping), "team": "t"},
    ], "duplicate-names.yaml")
    approver_name = agents_file(
        tmp_path, [{"token_env": AGENT_ENV, "mapping": str(approver_mapping), "team": "t"}], "approver-name.yaml",
    )
    secrets = (KEY, TOKEN, OTHER_TOKEN, "short-tool-key", "short-agent-token")

    # Keep two checks as real processes: one TOOL_SERVER_KEY problem and one token problem.
    process_cases = [
        (normal_agents, env(key="short-tool-key"), "TOOL_SERVER_KEY is shorter"),
        (normal_agents, env(tokens={AGENT_ENV: "short-agent-token"}), f"{AGENT_ENV} is shorter"),
    ]
    for agents, environment, problem in process_cases:
        result = run_proxy(client, agents, data, environment)
        assert result.returncode == 1, (problem, result.stdout, result.stderr)
        assert problem in result.stderr
        assert "listening on" not in result.stdout
        assert not any(secret in result.stdout + result.stderr for secret in secrets)

    # Check the remaining TOOL_SERVER_KEY refusal directly through main().
    monkeypatch.delenv("TOOL_SERVER_KEY", raising=False)
    monkeypatch.setenv(AGENT_ENV, TOKEN)
    monkeypatch.setattr(sys, "argv", [
        "guard.proxy", "--client", str(client), "--agents", str(normal_agents),
        "--data", str(data), "--upstream", "http://127.0.0.1:1/mcp",
    ])
    assert proxy_main() == 1
    captured = capsys.readouterr()
    assert "TOOL_SERVER_KEY is not set" in captured.err
    assert "listening on" not in captured.out
    assert not any(secret in captured.out + captured.err for secret in secrets)

    # Check every rule inside load_agents directly.
    load_cases = [
        (unknown_top, {AGENT_ENV: TOKEN}, "expected one non-empty"),
        (unknown_entry, {AGENT_ENV: TOKEN}, "exactly token_env, mapping and team"),
        (missing_entry, {AGENT_ENV: TOKEN}, "exactly token_env, mapping and team"),
        (normal_agents, {}, f"{AGENT_ENV} is not set"),
        (normal_agents, {AGENT_ENV: "short-agent-token"}, f"{AGENT_ENV} is shorter"),
        (duplicate_tokens, {AGENT_ENV: TOKEN, OTHER_ENV: TOKEN}, "contain the same token"),
        (duplicate_names, {AGENT_ENV: TOKEN, OTHER_ENV: OTHER_TOKEN}, "same name"),
        (normal_agents, {AGENT_ENV: KEY}, "must not equal TOOL_SERVER_KEY"),
        (approver_name, {AGENT_ENV: TOKEN}, "approvers list"),
    ]
    for agents, tokens, problem in load_cases:
        for name in (AGENT_ENV, OTHER_ENV):
            monkeypatch.delenv(name, raising=False)
        for name, value in tokens.items():
            monkeypatch.setenv(name, value)
        with pytest.raises(ProxyConfigError) as exc_info:
            load_agents(agents, approvers, KEY)
        message = str(exc_info.value)
        assert problem in message
        assert not any(secret in message for secret in secrets)


# 15. Real Quillmere tool server and reference mapping, all as processes --------------------------------------------------
def test_end_to_end_with_real_tool_server_and_quillmere_agent_file(tmp_path):
    data, client, _ = process_files(tmp_path)
    policy_path = data / "policy_cover.csv"
    policy = pd.read_csv(policy_path)
    policy["geo"] = "UK"
    policy["cover_days"] = 7
    policy["reorder_point"] = policy["safety_stock"].astype(int) + 20
    policy.to_csv(policy_path, index=False)
    (data / "inventory_position.csv").write_text(
        "as_of,sku_id,site_id,geo,channel,on_hand,on_order\n2026-12-20,SKU1,SITE1,UK,RETAIL,100,0\n"
    )
    state = tmp_path / "applied.sqlite"
    tool_proc = subprocess.Popen(
        [sys.executable, str(REPO_DIR / "quillmere-brands" / "tool_server.py"), "--data", str(data),
         "--state", str(state), "--port", "0"],
        cwd=REPO_DIR, env=env(tokens={}), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    tools_process = ProxyProcess(tool_proc)
    proxy = None
    try:
        upstream = tools_process.wait_listening()
        proxy, url = start_proxy(
            tmp_path, upstream, client=client, agents=REPO_DIR / "guard" / "agents" / "quillmere.yaml", data=data,
            environment=env(tokens=QUILLMERE_TOKENS),
        )
        read = asyncio.run(call(url, "get_policy", {"sku": "SKU1", "site": "SITE1"}))
        changed = asyncio.run(call(url, "propose_policy_change", {
            "sku": "SKU1", "site": "SITE1", "safety_stock": 90, "reorder_point": 110, "reason": "made-up test: safety stock 90",
        }))
        assert status(read) == status(changed) == "allowed"
        assert read.structured_content["safety_stock"] == 100
        with sqlite3.connect(state) as conn:
            rows = conn.execute("SELECT sku, site, safety_stock, reorder_point FROM applied_changes").fetchall()
        assert rows == [("SKU1", "SITE1", 90, 110)]
    finally:
        if proxy is not None:
            proxy.stop()
        tools_process.stop()


# 16. Controls verified directly (gap closures from mutation testing) ---------------------------------------------------
def test_cancel_during_change_stays_shielded_until_tool_finishes(tmp_path, tools):
    gate = threading.Event()
    tools.behaviour["set_buffer"] = gate
    running = in_process_proxy(tmp_path, tools)
    guard_proxy = GuardProxy(running.ctx, running.agents, Upstream(tools.url, KEY))
    try:
        ctx = SimpleNamespace(request=SimpleNamespace(scope={AGENT_SCOPE: running.agents[0]}))
        params = types.CallToolRequestParams(name="set_buffer", arguments=change_args())

        async def wait_until(predicate, timeout, message):
            deadline = anyio.current_time() + timeout
            while not predicate():
                if anyio.current_time() >= deadline:
                    raise AssertionError(message)
                await anyio.sleep(0.01)

        async def run():
            scope = anyio.CancelScope()
            returned = False

            async def invoke():
                nonlocal returned
                try:
                    with scope:
                        await guard_proxy._call_tool(ctx, params)
                except BaseException:
                    pass
                finally:
                    returned = True

            async with anyio.create_task_group() as tg:
                tg.start_soon(invoke)
                await wait_until(lambda: tools.calls("set_buffer"), 5, "the tool call did not start")
                assert guard_proxy.limiter.borrowed_tokens == 1
                # The real server cancels a request through an anyio cancel scope, not asyncio Task.cancel().
                scope.cancel()
                deadline = anyio.current_time() + 1
                while anyio.current_time() < deadline:
                    assert returned is False, "_call_tool returned after cancel while the tool was still running"
                    assert guard_proxy.limiter.borrowed_tokens == 1, (
                        "the limiter slot was freed while the tool was still running"
                    )
                    await anyio.sleep(0.01)
                gate.set()
                await wait_until(lambda: returned, 5, "_call_tool did not finish after the tool completed")
                assert guard_proxy.limiter.borrowed_tokens == 0

        anyio.run(run)
        assert len(tools.calls("set_buffer")) == 1
        lines = audit(running.ctx)
        assert [(line["event"], line["result"]) for line in lines] == [("decision", None), ("outcome", "done")]
    finally:
        gate.set()
        running.running.stop()


def test_redirect_to_second_local_server_never_receives_tool_key():
    seen: list[bytes] = []

    async def target_app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        for name, value in scope.get("headers", []):
            seen.append(name + b": " + value)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    target = ThreadApp(target_app)

    async def redirect_app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        await send({
            "type": "http.response.start", "status": 307,
            "headers": [(b"location", target.url.encode("utf-8"))],
        })
        await send({"type": "http.response.body", "body": b""})

    redirector = ThreadApp(redirect_app)
    try:
        upstream = Upstream(redirector.url, KEY, timeout=5.0)
        with pytest.raises(Exception):
            upstream.call("item_lookup", read_args())
        assert seen == []
    finally:
        redirector.stop()
        target.stop()


def test_upstream_ignores_http_proxy_env_variable(tools, monkeypatch):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    listener.settimeout(0.1)
    proxy_port = listener.getsockname()[1]
    seen: list[bytes] = []
    stop = threading.Event()

    def accept_loop():
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(0.5)
                with suppress(OSError):
                    seen.append(conn.recv(4096))

    thread = threading.Thread(target=accept_loop, daemon=True)
    thread.start()
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy_port}")
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy_port}")
    try:
        result = Upstream(tools.url, KEY, timeout=5.0).call("item_lookup", read_args())
        assert result.is_error is False
        assert seen == []
    finally:
        stop.set()
        listener.close()
        thread.join(2)


def test_open_context_uses_client_clock_offset_for_audit_and_clock(tmp_path):
    data, client, _ = process_files(tmp_path)
    config = yaml.safe_load(client.read_text())
    config["synthetic_data"] = True
    config["clock_offset_days"] = 5
    client.write_text(yaml.safe_dump(config))
    settings = load_settings(client)
    create_stores(settings)
    ctx = open_context(settings, data)
    assert ctx.audit.clock_offset_days == 5
    expected_date = (datetime.now(timezone.utc) + timedelta(days=5)).date()
    assert ctx.clock().date() == expected_date


def test_websocket_connection_is_refused(proxy):
    sent: list[dict] = []

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        sent.append(message)

    app = GuardProxy(proxy.ctx, proxy.agents, Upstream("http://127.0.0.1:1/mcp", KEY)).app()
    asyncio.run(app({"type": "websocket", "headers": []}, receive, send))
    assert sent == [{"type": "websocket.close", "code": 1008}]
