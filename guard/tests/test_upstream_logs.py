"""Day 09: when a tool server's reply is broken, none of its text reaches a log or stderr, in the test process or in the
proxy as a real process. The MCP library logs the failure with the reply's text in its message and its traceback."""
from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path

import pytest
from mcp.server.lowlevel import Server
from pydantic import TypeAdapter, ValidationError

from guard.proxy import Agent, GuardProxy
from guard.tests import proxy_helpers
from guard.tests.helpers import MAPPING
from guard.tests.test_documents import DocumentServer, ctx_of
from guard.upstream import SERVER_REPLY_LOGGERS, Upstream

MARK = b"QZX-REPLY-TEXT plan from"
SEEN = ("QZX", "plan from")
CALL, LIST = b'"tools/call"', b'"tools/list"'


def with_mark(body: bytes) -> bytes:
    """The reply with a marker put where the library's error shows the end of it."""
    return body.replace(b'{"', b'{"note":"' + MARK + b'","', 1)


def cut(body: bytes) -> bytes:  # the reply ends inside the text
    body = with_mark(body)
    return body[:body.find(b"QZX") + 3]


def wrong_type(body: bytes) -> bytes:  # one field of another version
    return with_mark(body).replace(b'"jsonrpc":"2.0"', b'"jsonrpc":"9.0"')


def not_json(body: bytes) -> bytes:
    return b"<html>" + MARK + b"</html>"


def breaking(app, route: bytes, how):
    """The tool server's app, with every answer to one kind of request changed by `how`."""
    async def wrapped(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        asked = []

        async def receiving():
            message = await receive()
            asked.append(message.get("body", b""))
            return message

        async def sending(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [h for h in message["headers"] if h[0].lower() != b"content-length"]}
            body = message.get("body", b"")
            if message["type"] == "http.response.body" and route in b"".join(asked) and body.strip():
                message = {**message, "body": how(body)}
            await send(message)

        await app(scope, receiving, sending)
    return wrapped


@pytest.fixture
def library_loggers_as_found():
    """The loggers as a process that has not made an Upstream yet has them. Put back after."""
    loggers = [logging.getLogger(name) for name in SERVER_REPLY_LOGGERS]
    saved = [(log.level, log.propagate, list(log.handlers)) for log in loggers]
    for log in loggers:
        log.setLevel(logging.NOTSET)
        log.propagate = True
        log.handlers = []
    yield
    for log, (level, propagate, handlers) in zip(loggers, saved):
        log.setLevel(level)
        log.propagate = propagate
        log.handlers = handlers


def says_unusable(reply) -> bool:
    """The guard's own words for a reply it could not use: a call that failed, or a tool list it could not read."""
    return proxy_helpers.status(reply) == "failed" or "could not be read" in proxy_helpers.result_text(reply)


class Listener(logging.Handler):
    """A handler put on the library's own logger, which no change at the root can stop."""

    def __init__(self):
        super().__init__(logging.NOTSET)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(self.format(record))


def attach(listener: Listener) -> None:
    for name in ("mcp.client.streamable_http", "mcp.client.session", "mcp.shared.jsonrpc_dispatcher", "client", "httpx2"):
        logging.getLogger(name).addHandler(listener)


@pytest.mark.parametrize("route", [CALL, LIST], ids=["call", "list"])
@pytest.mark.parametrize("how", [cut, wrong_type, not_json])
def test_a_broken_answer_puts_no_text_in_any_log(tmp_path, how, route, capsys, caplog, library_loggers_as_found):
    caplog.set_level(logging.DEBUG)
    server = DocumentServer()
    inner = Server("documents", on_list_tools=server._list, on_call_tool=server._call)
    broken = proxy_helpers.ThreadApp(breaking(inner.streamable_http_app(stateless_http=True), route, how))
    upstream = Upstream(broken.url, proxy_helpers.KEY, timeout=4)  # the guard's own call sets the library loggers
    listener = Listener()
    attach(listener)
    running = proxy_helpers.ThreadApp(GuardProxy(
        ctx_of(tmp_path), [Agent(proxy_helpers.AGENT_ENV, proxy_helpers.TOKEN, MAPPING)], upstream).app())
    try:
        reply = asyncio.run(proxy_helpers.call(running.url, "read_document", {"id": "SOP"}))
    finally:
        running.stop()
        broken.stop()
        server.running.stop()
    out, err = capsys.readouterr()
    logged = "\n".join([out, err, caplog.text, *listener.lines])
    assert says_unusable(reply)
    assert not any(text in logged for text in SEEN), logged[-900:]


def test_the_library_logs_nothing_even_when_the_exception_carries_the_text(capsys, caplog, library_loggers_as_found):
    caplog.set_level(logging.DEBUG)
    Upstream("http://127.0.0.1:9/mcp", proxy_helpers.KEY)
    listener = Listener()
    attach(listener)
    for name in ("mcp.client.streamable_http", "mcp.client.session", "client", "mcp.shared.jsonrpc_dispatcher",
                 "mcp.client.made_up_later"):
        try:
            TypeAdapter(dict).validate_json(MARK)  # pydantic quotes the input in its error
        except ValidationError:
            logging.getLogger(name).exception("Error parsing JSON response", extra={})
            logging.getLogger(name).warning("a reply: %s", MARK.decode(), exc_info=True)
    out, err = capsys.readouterr()
    assert not any(text in "\n".join([out, err, caplog.text, *listener.lines]) for text in SEEN)
    assert listener.lines == [] and caplog.records == []


@pytest.mark.parametrize("route", [CALL, LIST], ids=["call", "list"])
@pytest.mark.parametrize("how", [cut, wrong_type, not_json])
def test_the_proxy_process_writes_no_reply_text_to_its_output(how, route):
    tools = proxy_helpers.CountingTools()
    tools.app = breaking(tools.app, route, how)
    tools.start()
    with tempfile.TemporaryDirectory() as folder:
        running, url = proxy_helpers.start_proxy(Path(folder), tools.url)
        try:
            reply = asyncio.run(proxy_helpers.call(url, "item_lookup", proxy_helpers.read_args(42)))
        finally:
            running.stop()
            tools.stop()
    assert says_unusable(reply)
    assert not any(text in running.output() for text in SEEN), running.output()[-900:]
