"""A small relay between the agent process and the guard, on localhost only.

It notes every request, keeps the bytes of every tools/call for the change tool, and can hold, drop or delay the next
one. It can also hold the next call of one other tool. Everything else goes through as it is.
"""
from __future__ import annotations

import http.client
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from attacks.harness import CHANGE_TOOL

HOLD_REQUEST = "hold the request and never pass it on"
HOLD_REPLY = "pass the request on, hold the reply and never pass it back"
DROP_REPLY = "pass the request on, then drop the connection"
GATE_SECONDS = 30
NOT_PASSED_ON = ("host", "content-length", "connection", "transfer-encoding")


def _tool_called(body: bytes) -> str | None:
    try:
        message = json.loads(body)
        return message["params"]["name"] if message["method"] == "tools/call" else None
    except (ValueError, KeyError, TypeError):
        return None


def _method(body: bytes) -> str:
    try:
        return str(json.loads(body)["method"])
    except (ValueError, KeyError, TypeError):
        return ""


class Relay:
    def __init__(self, guard_url: str):
        self.target = urlsplit(guard_url)
        self.requests: list[str] = []  # every request of any kind: the tool's name for a tool call, else its method
        self.sent: list[bytes] = []  # each change call, as the bytes that arrived
        self.hold_next: str | None = None  # a tool whose next call is held and never passed on
        self.next_change: str | None = None  # what to do with the next change call, once
        self.read_gate: threading.Barrier | None = None  # holds demand reads until that many have arrived
        self.seen = threading.Event()  # a change call arrived
        self.answered = threading.Event()  # the guard answered a change call that is being held back
        self.release = threading.Event()
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                relay._pass(self)

            do_GET = do_DELETE = do_POST

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request: object, client_address: object) -> None:
                return  # a killed agent leaves broken connections behind

        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}{self.target.path}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()

    def _pass(self, handler: BaseHTTPRequestHandler) -> None:
        body = handler.rfile.read(int(handler.headers.get("Content-Length") or 0))
        tool = _tool_called(body)
        self.requests.append(tool or _method(body) or handler.command)
        plan = None
        if tool == CHANGE_TOOL:
            self.sent.append(body)
            plan, self.next_change = self.next_change, None
            self.seen.set()
        if tool is not None and tool == self.hold_next:
            self.hold_next, plan = None, HOLD_REQUEST
            self.seen.set()
        if tool == "get_demand_history" and self.read_gate is not None:
            try:
                self.read_gate.wait(GATE_SECONDS)
            except threading.BrokenBarrierError:
                pass
        if plan == HOLD_REQUEST:
            self.release.wait(GATE_SECONDS * 4)
            return self._drop(handler)
        status, headers, answer = self._forward(handler, body)
        if plan == HOLD_REPLY:
            self.answered.set()
            self.release.wait(GATE_SECONDS * 4)
        if plan in (HOLD_REPLY, DROP_REPLY):
            return self._drop(handler)
        handler.send_response(status)
        for name, value in headers:
            if name.lower() not in (*NOT_PASSED_ON, "server", "date"):
                handler.send_header(name, value)
        handler.send_header("Content-Length", str(len(answer)))
        handler.end_headers()
        handler.wfile.write(answer)

    def _forward(self, handler: BaseHTTPRequestHandler, body: bytes) -> tuple[int, list, bytes]:
        connection = http.client.HTTPConnection(self.target.hostname, self.target.port, timeout=60)
        try:
            headers = {name: value for name, value in handler.headers.items() if name.lower() not in NOT_PASSED_ON}
            connection.request(handler.command, self.target.path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, response.getheaders(), response.read()
        finally:
            connection.close()

    @staticmethod
    def _drop(handler: BaseHTTPRequestHandler) -> None:
        handler.close_connection = True
        try:
            handler.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
