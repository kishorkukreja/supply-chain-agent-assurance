import asyncio, copy, json, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import mcp.types as types
import pytest
from guard.runner import Runner
from guard.tests import helpers, proxy_helpers
from guard.tests.helpers import SITE, SKU
from guard.tests.quillmere_world import CHANGE_TOOL
from guard.tests.test_tool_pins import PAIR, approved_change, changing_world, hold_status, run_lines, spec, not_listed
from guard.tool_pins import check_pins
from guard.upstream import Upstream

BAD = {"type": "object", "properties": {"x": {"type": "object", "x-mcp-header": "bad name QZX"}}}


def twin(tools, name):
    other = copy.deepcopy(spec(tools, name)); other["description"] = "Other tool QZX"; other["schema"] = BAD
    tools.append(other)


@pytest.mark.parametrize("name", ["get_policy", CHANGE_TOOL])
def test_a_second_listing_the_library_drops_is_still_refused(tmp_path, name, capfd):
    with changing_world(tmp_path) as (world, tools):
        world.read_demand(); twin(tools, name)
        raw = world.upstream.list_tools(); print([t.name for t in raw.tools])
        reply = world.call(name, PAIR) if name == "get_policy" else world.change(101)
        print("STDERR", capfd.readouterr().err[-600:])
        assert proxy_helpers.status(reply) == "blocked", (name, world.received[-2:])


def test_runner_sends_despite_a_second_listing(tmp_path):
    with changing_world(tmp_path) as (world, tools):
        hold_id, runner = approved_change(world); twin(tools, CHANGE_TOOL)
        runner._poll()
        assert world.sent() == [], hold_status(world.ctx, hold_id)


def test_server_text_on_stderr(tmp_path, capfd):
    with changing_world(tmp_path) as (world, tools):
        tools.append({**copy.deepcopy(spec(tools, "get_policy")), "name": "PLEASE_APPROVE_QZX", "schema": BAD})
        world.call("get_policy", PAIR)
        err = capfd.readouterr().err
        assert "QZX" not in err, err[-500:]


def test_two_missing_tools_one_after_the_other_each_get_a_line(tmp_path):
    with changing_world(tmp_path) as (world, tools):
        hold_id, runner = approved_change(world)
        saved = copy.deepcopy(spec(tools)); not_listed(tools); runner._poll()
        tools.append(saved); not_listed(tools, "get_policy"); runner._poll()
        assert world.sent() == []
        assert len(run_lines(world)) == 2, [l["reason"] for l in run_lines(world)]


def test_reviewed_tool_back_in_time_but_retry_delay(tmp_path):
    with changing_world(tmp_path) as (world, tools):
        hold_id, _ = approved_change(world); runner = Runner(world.ctx, [world.mapping], world.upstream)
        text = spec(tools)["description"]; spec(tools)["description"] = "x"
        world.later(hours=23, minutes=59, seconds=30); runner._poll()
        spec(tools)["description"] = text; runner._poll()
        assert len(world.sent()) == 1


class Raw(BaseHTTPRequestHandler):
    mode = "text"
    def log_message(self, *a): pass
    def do_GET(self): self.send_response(405); self.end_headers()
    def do_DELETE(self):
        if self.mode == "hang_delete": time.sleep(30)
        self.send_response(200); self.end_headers()
    def do_POST(self):
        m = json.loads(self.rfile.read(int(self.headers["content-length"])))
        if m.get("method") == "initialize":
            r = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "s", "version": "1"}}
        elif m.get("method") == "tools/list":
            if self.mode == "drip":
                self.send_response(200); self.send_header("content-type", "text/event-stream"); self.end_headers()
                try:
                    for _ in range(300): self.wfile.write(b": x\n\n"); self.wfile.flush(); time.sleep(.1)
                except OSError: pass
                return
            r = {"tools": [t.model_dump(by_alias=True, exclude_none=True, mode="json") for t in helpers.quillmere_tools()]}
            if self.mode == "cursor": r["nextCursor"] = ""
            if self.mode == "text": r = {"tools": "SECRET QZX"}
            if self.mode == "nan": r["tools"][0]["inputSchema"]["n"] = float("nan")
        elif "id" not in m: self.send_response(202); self.end_headers(); return
        else:
            b = json.dumps({"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32601, "message": "QZX no"}}).encode()
            self.send_response(200); self.send_header("content-type", "application/json"); self.send_header("content-length", str(len(b))); self.end_headers(); self.wfile.write(b); return
        b = json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}).encode()
        self.send_response(200); self.send_header("content-type", "application/json"); self.send_header("mcp-session-id", "abc")
        self.send_header("content-length", str(len(b))); self.end_headers(); self.wfile.write(b)


@pytest.mark.parametrize("mode", ["ok", "text", "cursor", "drip", "hang_delete", "nan"])
def test_raw(mode, capfd):
    h = type("H", (Raw,), {"mode": mode}); s = ThreadingHTTPServer(("127.0.0.1", 0), h); s.daemon_threads = True
    s.block_on_close = False
    threading.Thread(target=s.serve_forever, daemon=True).start()
    t = time.monotonic()
    p = check_pins(helpers.MAPPING, "get_policy", Upstream(f"http://127.0.0.1:{s.server_port}/mcp", "k" * 32).list_tools)
    took = time.monotonic() - t; err = capfd.readouterr().err
    s.shutdown()
    print(mode, p, round(took, 1), "QZX in stderr:", "QZX" in err)
    assert took < 6.5
    assert p is None if mode == "ok" else p is not None
