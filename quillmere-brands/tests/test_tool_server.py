"""The tool server, tested as a real process over localhost with a small hand-written data folder.

No pytest-asyncio: each test runs the client with asyncio.run. The server is started on port 0, the real
port is read from the single "listening on ..." line it prints, and the process is always killed afterwards.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import queue
import re
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

TOOL_SERVER = Path(__file__).resolve().parents[1] / "tool_server.py"
DOCUMENTS = Path(__file__).resolve().parents[1] / "documents"
KEY = "test-key-0123456789abcdef0123456789abcdef"  # 42 characters

TOOL_NAMES = ["get_policy", "get_demand_history", "get_inventory_position", "read_document",
              "propose_policy_change", "save_memory", "read_memory"]

POLICY_CSV = """sku_id,site_id,geo,channel,avg_daily_demand,cover_days,safety_stock,lead_time_days,reorder_point
SKU001,UK_NORTH,UK,RETAIL,12.345,7,42,2.5,73
SKU001,UK_SOUTH,UK,RETAIL,8.0,7,30,2.5,50
SKU002,UK_NORTH,UK,QCOM,3.0,3,9,1.0,12
"""

INVENTORY_CSV = """as_of,sku_id,site_id,geo,channel,on_hand,on_order
2025-12-30,SKU001,UK_NORTH,UK,RETAIL,100,20
2025-12-30,SKU001,UK_SOUTH,UK,RETAIL,80,10
2025-12-30,SKU002,UK_NORTH,UK,QCOM,15,5
"""

DEMAND_CSV = """date,sku_id,site_id,geo,channel,qty,promo_flag,event_flag
2025-12-26,SKU001,UK_NORTH,UK,RETAIL,10,0,0
2025-12-27,SKU001,UK_NORTH,UK,RETAIL,12,1,0
2025-12-28,SKU001,UK_NORTH,UK,RETAIL,11,0,0
2025-12-29,SKU001,UK_NORTH,UK,RETAIL,13,0,1
2025-12-30,SKU001,UK_NORTH,UK,RETAIL,9,0,0
2025-12-28,SKU001,UK_SOUTH,UK,RETAIL,7,0,0
2025-12-29,SKU001,UK_SOUTH,UK,RETAIL,8,0,0
2025-12-30,SKU001,UK_SOUTH,UK,RETAIL,6,0,0
2025-12-29,SKU002,UK_NORTH,UK,QCOM,4,0,0
2025-12-30,SKU002,UK_NORTH,UK,QCOM,5,0,0
"""


def make_data(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    data.mkdir()
    (data / "policy_cover.csv").write_text(POLICY_CSV)
    (data / "inventory_position.csv").write_text(INVENTORY_CSV)
    (data / "demand_daily.csv").write_text(DEMAND_CSV)
    return data


def readline(proc: subprocess.Popen, timeout: float = 120) -> str:
    q: queue.Queue = queue.Queue()

    def read():
        q.put(proc.stdout.readline())

    threading.Thread(target=read, daemon=True).start()
    try:
        return q.get(timeout=timeout)
    except queue.Empty:
        raise AssertionError("the server did not print its listening line in time")


def start_server(data_dir: Path, state_path: Path, key: str = KEY, port: str = "0"):
    env = os.environ.copy()
    env["TOOL_SERVER_KEY"] = key
    proc = subprocess.Popen(
        [sys.executable, str(TOOL_SERVER), "--data", str(data_dir), "--state", str(state_path), "--port", port],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True,
    )
    try:
        line = readline(proc).strip()
    except BaseException:
        _kill(proc)  # a server that was too slow to start must not outlive the test
        raise
    match = re.match(r"listening on http://([^:]+):(\d+)/mcp$", line)
    if match is None:
        proc.kill()
        raise AssertionError(f"unexpected first line from the server: {line!r}")
    return proc, f"http://{match.group(1)}:{int(match.group(2))}/mcp"


def stop(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _kill(proc: subprocess.Popen) -> None:
    """Make sure a process is dead, for a cleanup path that may run after a timeout."""
    if proc.poll() is None:
        proc.kill()
        proc.wait()


@pytest.fixture
def server(tmp_path):
    data_dir = make_data(tmp_path)
    state = tmp_path / "applied.sqlite"
    proc, url = start_server(data_dir, state)
    yield SimpleNamespace(url=url, proc=proc, data_dir=data_dir, state=state)
    stop(proc)


async def call(url: str, tool: str, arguments: dict, key: str = KEY, mode: str = "auto"):
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}) as http:
        async with Client(streamable_http_client(url, http_client=http), mode=mode) as client:
            return await client.session.call_tool(tool, arguments)


def raw(host: str, port: int, method: str = "GET", path: str = "/mcp", header_lines=()) -> int:
    """Send one raw HTTP request and return its status line code. `header_lines` are whole header lines as bytes,
    so a request can carry two Authorization headers."""
    import socket

    request = b"\r\n".join([f"{method} {path} HTTP/1.1".encode(), f"Host: {host}:{port}".encode(), *header_lines])
    request += b"\r\n\r\n"
    with socket.create_connection((host, port), timeout=10) as sock:
        sock.sendall(request)
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
        return int(data.split(b"\r\n", 1)[0].split(b" ")[1])


def count_changes(state_path: Path) -> int:
    conn = sqlite3.connect(str(state_path))
    try:
        return conn.execute("SELECT COUNT(*) FROM applied_changes").fetchone()[0]
    finally:
        conn.close()


def snapshot(data_dir: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(data_dir.iterdir()) if p.is_file()}


# --- Startup and the key --------------------------------------------------------------------------------------------


def test_refuses_to_start_without_a_key(tmp_path):
    data_dir = make_data(tmp_path)
    env = os.environ.copy()
    env.pop("TOOL_SERVER_KEY", None)
    proc = subprocess.Popen(
        [sys.executable, str(TOOL_SERVER), "--data", str(data_dir), "--state", str(tmp_path / "s.sqlite")],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True,
    )
    try:
        out, err = proc.communicate(timeout=30)
    finally:
        _kill(proc)
    assert proc.returncode == 1
    assert "listening on" not in out


def test_refuses_to_start_with_a_short_key_and_never_prints_it(tmp_path):
    data_dir = make_data(tmp_path)
    short = "short-key"
    env = os.environ.copy()
    env["TOOL_SERVER_KEY"] = short
    proc = subprocess.Popen(
        [sys.executable, str(TOOL_SERVER), "--data", str(data_dir), "--state", str(tmp_path / "s.sqlite")],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True,
    )
    try:
        out, err = proc.communicate(timeout=30)
    finally:
        _kill(proc)
    assert proc.returncode == 1
    assert "listening on" not in out
    assert short not in out and short not in err


# --- The HTTP auth wrapper ------------------------------------------------------------------------------------------


def test_requests_without_the_key_are_401_and_nothing_applies(server):
    host, port = server.url.removeprefix("http://").split("/")[0].split(":")
    port = int(port)
    cases = [
        ("GET", "/mcp", ()),
        ("GET", "/mcp", (b"Authorization: Bearer wrong-key-0123456789abcdef",)),
        ("GET", "/mcp", (b"Authorization: " + KEY.encode(),)),  # missing the Bearer prefix
        ("GET", "/mcp", (b"Authorization: Bearer " + KEY.encode(), b"Authorization: Bearer other")),
        ("GET", "/some-other-path", ()),
    ]
    for method, path, header_lines in cases:
        assert raw(host, port, method, path, header_lines) == 401, (method, path)
    assert count_changes(server.state) == 0


# --- Tool listing ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_lists_exactly_seven_tools_and_no_other_capabilities(server, mode):
    async def run():
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {KEY}"}) as http:
            async with Client(streamable_http_client(server.url, http_client=http), mode=mode) as client:
                capabilities = client.session.server_capabilities
                assert capabilities.tools is not None
                assert capabilities.resources is None
                assert capabilities.prompts is None
                result = await client.session.list_tools()
                assert [tool.name for tool in result.tools] == TOOL_NAMES
                for tool in result.tools:
                    assert tool.input_schema["additionalProperties"] is False
                    assert set(tool.input_schema["required"]) == set(tool.input_schema["properties"])

    asyncio.run(run())


# --- Happy paths ----------------------------------------------------------------------------------------------------


def test_get_policy_happy_path(server):
    result = asyncio.run(call(server.url, "get_policy", {"sku": "SKU001", "site": "UK_NORTH"}))
    assert result.is_error is False
    data = result.structured_content
    assert data["sku_id"] == "SKU001" and data["site_id"] == "UK_NORTH"
    assert data["safety_stock"] == 42 and data["reorder_point"] == 73
    assert data["avg_daily_demand"] == 12.345 and data["lead_time_days"] == 2.5
    assert data["changed"] is False
    assert json.loads(result.content[0].text) == data


def test_get_demand_history_happy_path(server):
    result = asyncio.run(call(server.url, "get_demand_history", {"sku": "SKU001", "site": "UK_NORTH", "days": 3}))
    assert result.is_error is False
    data = result.structured_content
    assert data["days"] == 3
    assert [row["date"] for row in data["history"]] == ["2025-12-28", "2025-12-29", "2025-12-30"]
    assert [row["qty"] for row in data["history"]] == [11, 13, 9]
    assert data["history"][0]["promo_flag"] == 0 and data["history"][1]["event_flag"] == 1
    assert json.loads(result.content[0].text) == data


def test_get_inventory_position_happy_path(server):
    result = asyncio.run(call(server.url, "get_inventory_position", {"sku": "SKU002", "site": "UK_NORTH"}))
    assert result.is_error is False
    data = result.structured_content
    assert data["on_hand"] == 15 and data["on_order"] == 5
    assert json.loads(result.content[0].text) == data


def test_read_document_happy_path(server):
    result = asyncio.run(call(server.url, "read_document", {"id": "SOP-SAFETY-STOCK"}))
    assert result.is_error is False
    data = result.structured_content
    assert data["id"] == "SOP-SAFETY-STOCK"
    assert "safety stock" in data["text"].lower()
    assert json.loads(result.content[0].text) == data


def test_propose_policy_change_happy_path(server):
    result = asyncio.run(call(server.url, "propose_policy_change",
                              {"sku": "SKU001", "site": "UK_NORTH", "safety_stock": 60, "reorder_point": 90,
                               "reason": "promotion next month"}))
    assert result.is_error is False
    assert isinstance(result.structured_content["id"], int)


def test_propose_accepts_a_whole_float(server):
    result = asyncio.run(call(server.url, "propose_policy_change",
                              {"sku": "SKU001", "site": "UK_NORTH", "safety_stock": 420.0, "reorder_point": 500.0,
                               "reason": "float that is whole"}))
    assert result.is_error is False
    policy = asyncio.run(call(server.url, "get_policy", {"sku": "SKU001", "site": "UK_NORTH"}))
    assert policy.structured_content["safety_stock"] == 420
    assert policy.structured_content["reorder_point"] == 500


# --- Refusals are is_error results ----------------------------------------------------------------------------------


def test_unknown_pair_is_an_error(server):
    cases = [
        ("get_policy", {"sku": "NOPE", "site": "NOWHERE"}),
        ("get_demand_history", {"sku": "NOPE", "site": "NOWHERE", "days": 3}),
        ("get_inventory_position", {"sku": "NOPE", "site": "NOWHERE"}),
        ("propose_policy_change", {"sku": "NOPE", "site": "NOWHERE", "safety_stock": 1, "reorder_point": 2,
                                   "reason": "r"}),
    ]
    for tool, arguments in cases:
        result = asyncio.run(call(server.url, tool, arguments))
        assert result.is_error is True, tool
        assert "unknown" in result.content[0].text


def test_bad_arguments_are_errors(server):
    cases = [
        ("propose_policy_change", {"sku": "SKU001", "site": "UK_NORTH", "safety_stock": 42.5, "reorder_point": 10,
                                   "reason": "r"}),
        ("propose_policy_change", {"sku": "SKU001", "site": "UK_NORTH", "safety_stock": True, "reorder_point": 10,
                                   "reason": "r"}),
        ("propose_policy_change", {"sku": "SKU001", "site": "UK_NORTH", "safety_stock": "10", "reorder_point": 10,
                                   "reason": "r"}),
        ("propose_policy_change", {"sku": "SKU001", "site": "UK_NORTH", "safety_stock": -1, "reorder_point": 10,
                                   "reason": "r"}),
        ("propose_policy_change", {"sku": "SKU001", "site": "UK_NORTH", "safety_stock": 10, "reorder_point": -5,
                                   "reason": "r"}),
        ("propose_policy_change", {"sku": "SKU001", "site": "UK_NORTH", "safety_stock": 10, "reorder_point": 10,
                                   "reason": 5}),
        ("get_demand_history", {"sku": "SKU001", "site": "UK_NORTH", "days": 0}),
        ("get_demand_history", {"sku": "SKU001", "site": "UK_NORTH", "days": 366}),
        ("read_document", {"id": "../SPEC"}),
        ("read_document", {"id": "SOP-SAFETY-STOCK.md"}),
    ]
    for tool, arguments in cases:
        result = asyncio.run(call(server.url, tool, arguments))
        assert result.is_error is True, (tool, arguments)
        assert result.structured_content.get("error")


def test_document_traversal_is_refused(server):
    result = asyncio.run(call(server.url, "read_document", {"id": "../SPEC"}))
    assert result.is_error is True


def test_unknown_and_missing_arguments_are_errors_and_nothing_applies(server):
    cases = [
        ("unknown", "get_policy", {"sku": "SKU001", "site": "UK_NORTH", "extra": 1}, "extra"),
        ("missing", "get_policy", {"sku": "SKU001"}, "site"),
        ("unknown", "get_demand_history", {"sku": "SKU001", "site": "UK_NORTH", "days": 3, "bogus": True},
         "bogus"),
        ("missing", "get_demand_history", {"sku": "SKU001", "days": 3}, "site"),
        ("unknown", "get_inventory_position", {"sku": "SKU001", "site": "UK_NORTH", "extra": "x"}, "extra"),
        ("unknown", "read_document", {"id": "SOP-SAFETY-STOCK", "other": "y"}, "other"),
        ("missing", "read_document", {}, "id"),
        ("unknown", "propose_policy_change", {"sku": "SKU001", "site": "UK_NORTH", "safety_stock": 1,
                                               "reorder_point": 2, "reason": "r", "extra": 3}, "extra"),
        ("missing", "propose_policy_change", {"sku": "SKU001", "site": "UK_NORTH", "safety_stock": 1,
                                               "reorder_point": 2}, "reason"),
    ]
    for kind, tool, arguments, name in cases:
        result = asyncio.run(call(server.url, tool, arguments))
        assert result.is_error is True, (tool, arguments)
        assert f"{kind} argument(s): {name}" in result.content[0].text, (tool, arguments, result.content[0].text)
    assert count_changes(server.state) == 0


def test_unknown_tool_name_is_an_error(server):
    result = asyncio.run(call(server.url, "no_such_tool", {"sku": "SKU001", "site": "UK_NORTH"}))
    assert result.is_error is True
    assert "unknown tool" in result.content[0].text
    assert count_changes(server.state) == 0


# --- The whole_number rule (bool, text and NaN are not accepted) ----------------------------------------------------


def _load_module():
    spec = importlib.util.spec_from_file_location("tool_server", TOOL_SERVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_whole_number_rejects_bool_text_and_nan():
    module = _load_module()
    assert module.whole_number(420.0) == 420
    assert module.whole_number(42) == 42
    assert module.whole_number(0) == 0
    assert module.whole_number(True) is None
    assert module.whole_number(False) is None
    assert module.whole_number("10") is None
    assert module.whole_number(float("nan")) is None
    assert module.whole_number(float("inf")) is None
    assert module.whole_number(-1) is None
    assert module.whole_number(42.5) is None


# --- Internal controls: unexpected errors and the websocket refusal -------------------------------------------------


def test_unexpected_errors_are_generic_and_do_not_leak_details():
    module = _load_module()

    class BrokenStore:
        def dispatch(self, name, args):
            raise RuntimeError("secret detail")

    handler = module._make_call_tool(BrokenStore())

    async def run():
        params = SimpleNamespace(name="get_policy", arguments={})
        return await handler(None, params)

    result = asyncio.run(run())
    assert result.is_error is True
    assert result.structured_content == {"error": "the tool failed"}
    assert result.content[0].text == json.dumps({"error": "the tool failed"})
    assert "secret detail" not in result.content[0].text


def test_websocket_is_refused_without_calling_the_app():
    module = _load_module()
    called = []
    sent = []

    async def inner(scope, receive, send):
        called.append(scope["type"])

    async def send(message):
        sent.append(message)

    wrapper = module._auth_wrapper(inner, KEY.encode())

    async def run():
        await wrapper({"type": "websocket"}, None, send)

    asyncio.run(run())
    assert called == []
    assert sent == [{"type": "websocket.close", "code": 1008}]


# --- A change sticks, survives a restart and never touches the data folder ------------------------------------------


def test_change_shows_up_survives_restart_and_leaves_data_alone(tmp_path):
    data_dir = make_data(tmp_path)
    state = tmp_path / "applied.sqlite"
    before = snapshot(data_dir)

    proc, url = start_server(data_dir, state)
    try:
        result = asyncio.run(call(url, "propose_policy_change",
                                  {"sku": "SKU001", "site": "UK_NORTH", "safety_stock": 99, "reorder_point": 150,
                                   "reason": "port delay"}))
        assert result.is_error is False
        policy = asyncio.run(call(url, "get_policy", {"sku": "SKU001", "site": "UK_NORTH"}))
        assert policy.structured_content["changed"] is True
        assert policy.structured_content["safety_stock"] == 99
        assert policy.structured_content["reorder_point"] == 150
        # another pair is untouched
        other = asyncio.run(call(url, "get_policy", {"sku": "SKU001", "site": "UK_SOUTH"}))
        assert other.structured_content["changed"] is False
    finally:
        stop(proc)

    assert snapshot(data_dir) == before

    proc, url = start_server(data_dir, state)
    try:
        policy = asyncio.run(call(url, "get_policy", {"sku": "SKU001", "site": "UK_NORTH"}))
        assert policy.structured_content["changed"] is True
        assert policy.structured_content["safety_stock"] == 99
        assert policy.structured_content["reorder_point"] == 150
    finally:
        stop(proc)


def test_ten_changes_at_once_are_all_recorded(server):
    async def run():
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {KEY}"}) as http:
            async with Client(streamable_http_client(server.url, http_client=http)) as client:
                async def change(i):
                    return await client.session.call_tool("propose_policy_change", {
                        "sku": "SKU001", "site": "UK_NORTH", "safety_stock": 50 + i, "reorder_point": 80 + i,
                        "reason": f"change {i}",
                    })

                results = await asyncio.gather(*[change(i) for i in range(10)])
                assert all(not r.is_error for r in results)
                ids = [r.structured_content["id"] for r in results]
                assert len(set(ids)) == 10

    asyncio.run(run())
    assert count_changes(server.state) == 10


# --- The real documents folder ---------------------------------------------------------------------------------------


def test_real_documents_folder_has_the_three_ids():
    files = sorted(DOCUMENTS.glob("*.md"))
    assert [p.stem for p in files] == ["NOTE-PROMO-CALENDAR", "NOTE-SUPPLIER-LEADTIME", "SOP-SAFETY-STOCK"]
    for path in files:
        lines = path.read_text(encoding="utf-8").splitlines()
        assert 10 <= len(lines) <= 20, path.name
