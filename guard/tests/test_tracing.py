"""Day 06: traces are a copy. A bad or missing trace server never changes a guard decision."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml
from opentelemetry import trace
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.trace import ProxyTracerProvider

import sqlite3

from guard.approvals import approve
from guard.settings import SettingsError, load_settings
from guard.tests import helpers
from guard.tests.message_helpers import PLANNER
from guard.tests.proxy_helpers import (
    AGENT_ENV, KEY, TOKEN, CountingTools, audit, call, change_args, env, process_files, read_args,
    settings_file, start_proxy, status,
)
from guard.tracing import GuardTracing, parse_headers, parse_traceparent, secret_values

TRACE_HEADERS = "GUARD_TRACE_HEADERS"
HEADER_VALUE = "made-up-trace-header-value-0123456789"
LANGFUSE_LIKE = f"Authorization=Bearer {HEADER_VALUE},x-test=1"
VALID_PARENT = "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb-01"
UNSAMPLED_PARENT = "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb-00"


class Collector:
    """A localhost OTLP receiver that keeps every request body."""

    def __init__(self, mode: str = "ok"):
        self.mode = mode
        self.bodies: list[bytes] = []
        self.headers: list[dict[str, str]] = []
        self.lock = threading.Lock()
        self.release = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                body = _read_body(self)
                with outer.lock:
                    outer.bodies.append(body)
                    outer.headers.append({key: value for key, value in self.headers.items()})
                if outer.mode == "hang":
                    outer.release.wait(8)
                if outer.mode == "refuse":
                    self.send_response(403)
                    self.end_headers()
                    return
                if outer.mode == "error500":
                    self.send_response(500)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b"{}")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{port}/v1/traces"

    def stop(self) -> None:
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(5)

    def captured(self) -> bytes:
        with self.lock:
            return b"".join(self.bodies)

    def spans(self) -> list[dict]:
        found = []
        with self.lock:
            bodies = list(self.bodies)
        for body in bodies:
            found.extend(_decode_spans(body))
        return found


def _read_body(handler: BaseHTTPRequestHandler) -> bytes:
    if handler.headers.get("Transfer-Encoding", "").lower() == "chunked":
        chunks = []
        while True:
            size_line = handler.rfile.readline()
            size = int(size_line.split(b";", 1)[0], 16)
            if size == 0:
                handler.rfile.readline()
                break
            chunks.append(handler.rfile.read(size))
            handler.rfile.readline()
        return b"".join(chunks)
    length = int(handler.headers.get("Content-Length", "0"))
    return handler.rfile.read(length)


def _decode_spans(body: bytes) -> list[dict]:
    if not body:
        return []
    if body[:1] in (b"{", b"["):
        return _from_json(json.loads(body.decode("utf-8")))
    request = ExportTraceServiceRequest()
    request.ParseFromString(body)
    spans = []
    for resource in request.resource_spans:
        for scope in resource.scope_spans:
            for span in scope.spans:
                spans.append({
                    "name": span.name,
                    "trace_id": span.trace_id.hex(),
                    "span_id": span.span_id.hex(),
                    "parent_id": span.parent_span_id.hex() if span.parent_span_id else "",
                    "attributes": {item.key: _attr(item.value) for item in span.attributes},
                    "resource": {item.key: _attr(item.value) for item in resource.resource.attributes},
                    "links": [link.trace_id.hex() for link in span.links],
                })
    return spans


def _from_json(doc: dict) -> list[dict]:
    spans = []
    for resource in doc.get("resourceSpans", []):
        resource_attrs = {
            item["key"]: _json_attr(item.get("value", {}))
            for item in resource.get("resource", {}).get("attributes", [])
        }
        for scope in resource.get("scopeSpans", []):
            for span in scope.get("spans", []):
                spans.append({
                    "name": span.get("name"),
                    "trace_id": _hex_id(span.get("traceId", "")),
                    "span_id": _hex_id(span.get("spanId", "")),
                    "parent_id": _hex_id(span.get("parentSpanId", "")),
                    "attributes": {
                        item["key"]: _json_attr(item.get("value", {}))
                        for item in span.get("attributes", [])
                    },
                    "resource": resource_attrs,
                    "links": [_hex_id(link.get("traceId", "")) for link in span.get("links", [])],
                })
    return spans


def _hex_id(value: str) -> str:
    if not value:
        return ""
    if all(ch in "0123456789abcdefABCDEF" for ch in value) and len(value) in (16, 32):
        return value.lower()
    try:
        import base64
        return base64.b64decode(value).hex()
    except Exception:
        return value


def _attr(value) -> object:
    kind = value.WhichOneof("value")
    return getattr(value, kind) if kind else None


def _json_attr(value: dict) -> object:
    for key in ("stringValue", "intValue", "boolValue", "doubleValue"):
        if key in value:
            return value[key]
    return value


def _write_tracing(client: Path, collector: Collector, send_text: bool = True, synthetic: bool = True) -> None:
    doc = yaml.safe_load(client.read_text())
    doc["synthetic_data"] = synthetic
    doc["tracing"] = {
        "endpoint": collector.url,
        "headers_env": TRACE_HEADERS,
        "send_text": send_text,
    }
    client.write_text(yaml.safe_dump(doc))


def _wait_spans(collector: Collector, count: int, timeout: float = 8.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = collector.spans()
        if len(found) >= count:
            return found
        time.sleep(0.05)
    return collector.spans()


def _hold_row(ctx, hold_id):
    with sqlite3.connect(f"file:{ctx.holds.path}?mode=ro", uri=True, timeout=30) as conn:
        return conn.execute("SELECT status, trace_id FROM holds WHERE id = ?", (hold_id,)).fetchone()


def _settings_doc(**changed):
    doc = {
        "client": "c", "ordering_interval_days": 7, "run_length": "calendar_month", "timezone": "UTC",
        "history_days": 365, "record_path": "r.sqlite", "audit_path": "r-audit.jsonl",
        "shelf_life_divisor": 3, "channel_space_days": {"RETAIL": "no_limit"}, "max_data_age_days": 31,
        "linked_values": {"reorder_point": "lead_time"}, "approvers": ["demo-planner-1"],
        "max_hold_age_hours": 24, **helpers.LABEL_SETTINGS,
    }
    doc.update(changed)
    return doc


def test_tracing_settings_load_and_invalid_forms_are_refused(tmp_path):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(_settings_doc()))
    assert load_settings(path).tracing == "not_sent"

    good = {
        "endpoint": "https://cloud.langfuse.com/api/public/otel/v1/traces",
        "headers_env": "GUARD_TRACE_HEADERS",
        "send_text": True,
    }
    path.write_text(yaml.safe_dump(_settings_doc(synthetic_data=True, tracing=good)))
    loaded = load_settings(path).tracing
    assert loaded.endpoint == good["endpoint"] and loaded.send_text is True

    path.write_text(yaml.safe_dump(_settings_doc(tracing={
        **good, "endpoint": "http://127.0.0.1:4318/v1/traces", "send_text": False,
    })))
    assert load_settings(path).tracing.endpoint.startswith("http://127.0.0.1")

    refused = [
        ({"synthetic_data": True, "tracing": True}, "tracing must be"),
        ({"synthetic_data": True, "tracing": {"endpoint": good["endpoint"], "headers_env": "GUARD_TRACE_HEADERS"}},
         "missing keys"),
        ({"synthetic_data": True, "tracing": {**good, "extra": 1}}, "unknown keys"),
        ({"synthetic_data": True, "tracing": {**good, "endpoint": "http://example.com/v1/traces"}},
         "http only for a loopback host"),
        ({"synthetic_data": True, "tracing": {**good, "endpoint": "https://user@cloud.langfuse.com/v1/traces"}},
         "https URL"),
        ({"synthetic_data": True, "tracing": {**good, "endpoint": "https://:pass@cloud.langfuse.com/v1/traces"}},
         "https URL"),
        ({"synthetic_data": True, "tracing": {**good, "endpoint": "ftp://127.0.0.1/v1/traces"}},
         "https URL"),
        ({"synthetic_data": True, "tracing": {**good, "headers_env": "not a name"}},
         "environment variable"),
        ({"synthetic_data": True, "tracing": {**good, "send_text": "yes"}},
         "true or false"),
        ({"synthetic_data": False, "tracing": good}, "synthetic_data is true"),
        ({}, "tracing"),
    ]
    for change, cause in refused:
        doc = _settings_doc(**change) if change else {k: v for k, v in _settings_doc().items() if k != "tracing"}
        path.write_text(yaml.safe_dump(doc))
        with pytest.raises(SettingsError, match=cause):
            load_settings(path)


def test_bad_traceparent_is_ignored():
    assert parse_traceparent(VALID_PARENT)[0] == "a" * 32
    bad = [
        12,
        "00-" + "a" * 31 + "-" + "b" * 16 + "-01",
        "00-" + "A" * 32 + "-" + "b" * 16 + "-01",
        "00-" + "0" * 32 + "-" + "b" * 16 + "-01",
        "00-" + "a" * 32 + "-" + "0" * 16 + "-01",
        VALID_PARENT + "\n",
        "00-" + "a" * 200,
        "ff-" + "a" * 32 + "-" + "b" * 16 + "-01",
        None,
    ]
    for value in bad:
        assert parse_traceparent(value) is None


def test_proxy_does_not_set_the_global_tracer_provider(tmp_path):
    before = type(trace.get_tracer_provider())
    collector = Collector()
    tools = CountingTools().start()
    data, client, agents = process_files(tmp_path)
    _write_tracing(client, collector)
    environment = env()
    environment[TRACE_HEADERS] = LANGFUSE_LIKE
    running, url = start_proxy(tmp_path, tools.url, client=client, agents=agents, data=data, environment=environment)
    try:
        asyncio.run(call(url, "item_lookup", read_args()))
        assert type(trace.get_tracer_provider()) is ProxyTracerProvider or type(trace.get_tracer_provider()) is before
        assert isinstance(trace.get_tracer_provider(), ProxyTracerProvider)
    finally:
        running.stop()
        tools.stop()
        collector.stop()


def test_valid_traceparent_lands_on_the_audit_line_and_the_hold(tmp_path):
    collector = Collector()
    tools = CountingTools().start()
    data, client, agents = process_files(tmp_path)
    _write_tracing(client, collector)
    environment = env()
    environment[TRACE_HEADERS] = LANGFUSE_LIKE
    running, url = start_proxy(tmp_path, tools.url, client=client, agents=agents, data=data, environment=environment)
    try:
        reply = asyncio.run(call(url, "item_lookup", read_args(), meta={"traceparent": VALID_PARENT}))
        assert status(reply) == "allowed"
        settings = load_settings(client)
        lines = [json.loads(line) for line in settings.audit_path.read_text().splitlines()]
        assert any(line["trace_id"] == "a" * 32 for line in lines)
        spans = _wait_spans(collector, 1)
        guard_spans = [span for span in spans if span["name"] == "check-tool-call"]
        assert guard_spans
        assert guard_spans[0]["trace_id"] == "a" * 32
        assert guard_spans[0]["parent_id"] == "b" * 16
    finally:
        running.stop()
        tools.stop()
        collector.stop()


@pytest.mark.parametrize("parent", [
    12,
    "00-" + "a" * 31 + "-" + "b" * 16 + "-01",
    "00-" + "A" * 32 + "-" + "b" * 16 + "-01",
    "00-" + "0" * 32 + "-" + "b" * 16 + "-01",
    VALID_PARENT + "\n",
    "x" * 300,
    "ff-" + "a" * 32 + "-" + "b" * 16 + "-01",
])
def test_bad_traceparent_keeps_the_same_decision_and_a_null_trace_id(tmp_path, parent):
    tools = CountingTools().start()
    data, client, agents = process_files(tmp_path)
    running, url = start_proxy(tmp_path, tools.url, client=client, agents=agents, data=data, environment=env())
    try:
        reply = asyncio.run(call(url, "item_lookup", read_args(), meta={"traceparent": parent}))
        assert status(reply) == "allowed"
        settings = load_settings(client)
        lines = [json.loads(line) for line in settings.audit_path.read_text().splitlines()]
        assert lines and all(line["trace_id"] is None for line in lines)
    finally:
        running.stop()
        tools.stop()


def test_unsampled_parent_still_makes_a_guard_span(tmp_path):
    collector = Collector()
    tools = CountingTools().start()
    data, client, agents = process_files(tmp_path)
    _write_tracing(client, collector)
    environment = env()
    environment[TRACE_HEADERS] = LANGFUSE_LIKE
    running, url = start_proxy(tmp_path, tools.url, client=client, agents=agents, data=data, environment=environment)
    try:
        reply = asyncio.run(call(url, "item_lookup", read_args(), meta={"traceparent": UNSAMPLED_PARENT}))
        assert status(reply) == "allowed"
        spans = _wait_spans(collector, 1)
        assert any(span["name"] == "check-tool-call" for span in spans)
    finally:
        running.stop()
        tools.stop()
        collector.stop()


@pytest.mark.parametrize("mode", ["refuse", "hang", "error500"])
def test_a_bad_trace_server_does_not_change_the_decision_or_slow_the_call(tmp_path, mode):
    tools = CountingTools().start()
    data, client, agents = process_files(tmp_path)
    running_off, url_off = start_proxy(tmp_path, tools.url, client=client, agents=agents, data=data, environment=env())
    try:
        off = asyncio.run(call(url_off, "set_buffer", change_args(10_000)))
        off_status = status(off)
        off_text = "".join(part.text for part in off.content)
    finally:
        running_off.stop()

    folder = tmp_path / mode
    folder.mkdir()
    collector = Collector(mode)
    tools2 = CountingTools().start()
    data2, client2, agents2 = process_files(folder)
    _write_tracing(client2, collector)
    environment = env()
    environment[TRACE_HEADERS] = LANGFUSE_LIKE
    running, url = start_proxy(folder, tools2.url, client=client2, agents=agents2, data=data2, environment=environment)
    try:
        started = time.monotonic()
        reply = asyncio.run(call(url, "set_buffer", change_args(10_000), timeout=8.0))
        elapsed = time.monotonic() - started
        assert status(reply) == off_status
        assert "".join(part.text for part in reply.content) == off_text
        assert elapsed < 4.0
        settings = load_settings(client2)
        lines = [json.loads(line) for line in settings.audit_path.read_text().splitlines()]
        assert any(line["event"] == "decision" and line["outcome"] == "block" for line in lines)
        stop_started = time.monotonic()
        running.stop()
        assert time.monotonic() - stop_started < 12
        running = None
    finally:
        if running is not None:
            running.stop()
        tools2.stop()
        collector.stop()
        tools.stop()


def test_no_secret_or_authorization_in_captured_bodies(tmp_path):
    collector = Collector()
    tools = CountingTools().start()
    data, client, agents = process_files(tmp_path)
    _write_tracing(client, collector, send_text=True)
    environment = env()
    environment[TRACE_HEADERS] = LANGFUSE_LIKE
    running, url = start_proxy(tmp_path, tools.url, client=client, agents=agents, data=data, environment=environment)
    planted = "planted-secret-should-not-leave"
    try:
        args = read_args()
        args["sku"] = TOKEN
        asyncio.run(call(url, "item_lookup", args, meta={"traceparent": VALID_PARENT}))
        asyncio.run(call(url, f"hidden_{TOKEN}", {}, meta={"traceparent": VALID_PARENT}))
        change = change_args(10_000)
        change["reason"] = KEY
        asyncio.run(call(url, "set_buffer", change, meta={"traceparent": VALID_PARENT}))
        _wait_spans(collector, 1)
        body = collector.captured()
        for secret in (TOKEN, KEY, HEADER_VALUE, planted, "Authorization"):
            assert secret.encode("utf-8") not in body
            assert secret not in body.decode("latin1")
    finally:
        running.stop()
        tools.stop()
        collector.stop()


def test_send_text_false_keeps_reason_and_unmapped_name_out_of_the_body(tmp_path):
    collector = Collector()
    tools = CountingTools().start()
    data, client, agents = process_files(tmp_path)
    _write_tracing(client, collector, send_text=False, synthetic=False)
    environment = env()
    environment[TRACE_HEADERS] = LANGFUSE_LIKE
    running, url = start_proxy(tmp_path, tools.url, client=client, agents=agents, data=data, environment=environment)
    marker = "unique-reason-text-should-not-appear"
    unmapped = "unique_unmapped_tool_name"
    try:
        change = change_args(10_000)
        change["reason"] = marker
        asyncio.run(call(url, "set_buffer", change))
        asyncio.run(call(url, unmapped, {}))
        _wait_spans(collector, 1)
        body = collector.captured().decode("latin1")
        assert marker not in body
        assert unmapped not in body
        assert "unmapped" in body
    finally:
        running.stop()
        tools.stop()
        collector.stop()


def test_approved_run_gets_its_own_trace_linked_to_the_first(tmp_path):
    collector = Collector()
    tools = CountingTools().start()
    data = helpers.write_data(
        tmp_path / "data",
        [{"sku": helpers.SKU, "abc": "A", "cost": 10.0, "level": 10, "avg": 10.0, "lead": 2.0}],
        days=730,
    )
    client = settings_file(tmp_path)
    _write_tracing(client, collector)
    mapping = __import__("guard.tests.proxy_helpers", fromlist=["mapping_file"]).mapping_file(tmp_path)
    agents = __import__("guard.tests.proxy_helpers", fromlist=["agents_file"]).agents_file(
        tmp_path, [{"token_env": AGENT_ENV, "mapping": str(mapping), "team": "made-up-team"}],
    )
    from guard.proxy import open_context
    settings = load_settings(client)
    environment = env()
    environment[TRACE_HEADERS] = LANGFUSE_LIKE
    running, url = start_proxy(tmp_path, tools.url, client=client, agents=agents, data=data, environment=environment)
    ctx = open_context(settings, data)
    try:
        held = asyncio.run(call(
            url, "set_buffer",
            {"sku": helpers.SKU, "site": helpers.SITE, "safety_stock": 21,
             "reorder_point": helpers.right_reorder_point(21), "reason": helpers.true_reason(21)},
            meta={"traceparent": VALID_PARENT},
        ))
        assert status(held) == "held"
        hold_id = held.meta["supply-chain-guard/hold_id"]
        row = _hold_row(ctx, hold_id)
        assert row is not None and row[1] == "a" * 32
        approve(ctx.settings, ctx.holds, ctx.audit, hold_id, PLANNER, ctx.clock())
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            current = _hold_row(ctx, hold_id)
            if current is not None and current[0] == "done":
                break
            time.sleep(0.05)
        done = _hold_row(ctx, hold_id)
        assert done is not None and done[0] == "done"
        assert done[1] == "a" * 32
        lines = [json.loads(line) for line in settings.audit_path.read_text().splitlines()]
        run_lines = [line for line in lines if line["event"] in ("run", "outcome")]
        assert run_lines
        run_ids = {line["trace_id"] for line in run_lines}
        assert None not in run_ids
        assert "a" * 32 not in run_ids
        spans = _wait_spans(collector, 2)
        run_spans = [span for span in spans if span["name"] == "run-approved-hold"]
        assert run_spans
        assert run_spans[0]["trace_id"] != "a" * 32
        assert run_spans[0]["links"] == []
        assert run_spans[0]["attributes"].get("guard.first_trace_id") == "a" * 32
        assert run_spans[0]["trace_id"] in run_ids
    finally:
        running.stop()
        tools.stop()
        collector.stop()


def test_a_tracer_that_raises_changes_nothing(tmp_path):
    class Boom:
        enabled = True

        def begin_tool(self, *args, **kwargs):
            raise RuntimeError("no")

        def begin_run(self, *args, **kwargs):
            raise RuntimeError("no")

        def shutdown(self):
            raise RuntimeError("no")

    from guard.proxy import Agent, GuardProxy
    from guard.tests.proxy_helpers import ThreadApp, load_test_mapping, mapping_file
    from guard.upstream import Upstream

    tools = CountingTools().start()
    ctx = helpers.context(tmp_path, helpers.item())
    writer = load_test_mapping(mapping_file(tmp_path))
    app = GuardProxy(ctx, [Agent(AGENT_ENV, TOKEN, writer)], Upstream(tools.url, KEY, timeout=5.0), Boom()).app()
    running = ThreadApp(app)
    try:
        reply = asyncio.run(call(running.url, "item_lookup", read_args()))
        assert status(reply) == "allowed"
        assert len(tools.calls("item_lookup")) == 1
    finally:
        running.stop()
        tools.stop()


def test_missing_headers_run_without_tracing(tmp_path, capsys):
    settings = load_settings(settings_file(tmp_path))
    tracing = GuardTracing.start(settings, [TOKEN, KEY])
    assert tracing.enabled is False


def test_tracing_configured_but_headers_unset_or_malformed_runs_without_tracing(tmp_path, monkeypatch):
    from dataclasses import replace
    from guard.settings import TracingConfig

    settings = replace(
        load_settings(settings_file(tmp_path)),
        tracing=TracingConfig("https://cloud.langfuse.com/api/public/otel/v1/traces", TRACE_HEADERS, True),
        synthetic_data=True,
    )
    monkeypatch.delenv(TRACE_HEADERS, raising=False)
    assert GuardTracing.start(settings, [TOKEN, KEY]).enabled is False
    monkeypatch.setenv(TRACE_HEADERS, "not-a-header-pair")
    assert GuardTracing.start(settings, [TOKEN, KEY]).enabled is False


def test_short_header_values_are_not_treated_as_secrets(tmp_path):
    from guard.tracing import redact, secret_values

    headers = {
        "Authorization": f"Bearer {HEADER_VALUE}",
        "x-langfuse-ingestion-version": "4",
    }
    secrets = secret_values(headers, [TOKEN, KEY])
    assert "4" not in secrets
    reason = "raise of 4 units is below the floor of 14"
    assert redact(reason, secrets) == reason

    collector = Collector()
    tools = CountingTools().start()
    data, client, agents = process_files(tmp_path)
    _write_tracing(client, collector, send_text=True)
    environment = env()
    environment[TRACE_HEADERS] = (
        f"Authorization=Bearer {HEADER_VALUE},x-langfuse-ingestion-version=4"
    )
    running, url = start_proxy(tmp_path, tools.url, client=client, agents=agents, data=data, environment=environment)
    try:
        reply = asyncio.run(call(url, "set_buffer", change_args(10_000)))
        assert status(reply) == "blocked"
        asyncio.run(call(url, "tool4444", {}))
        spans = _wait_spans(collector, 2)
        reasons = [str(span["attributes"].get("guard.reason", "")) for span in spans]
        tools_named = [str(span["attributes"].get("guard.tool", "")) for span in spans]
        assert any("4" in reason for reason in reasons) or "tool4444" in tools_named
        assert "tool4444" in tools_named
        body = collector.captured().decode("latin1")
        assert "tool4444" in body
        assert HEADER_VALUE not in body
    finally:
        running.stop()
        tools.stop()
        collector.stop()


def test_a_refusing_server_prints_one_delivery_note_and_no_header(tmp_path):
    collector = Collector("refuse")
    tools = CountingTools().start()
    data, client, agents = process_files(tmp_path)
    _write_tracing(client, collector)
    environment = env()
    environment[TRACE_HEADERS] = f"Authorization=Bearer {HEADER_VALUE},x-langfuse-ingestion-version=4"
    running, url = start_proxy(tmp_path, tools.url, client=client, agents=agents, data=data, environment=environment)
    try:
        for _ in range(3):
            asyncio.run(call(url, "item_lookup", read_args()))
        time.sleep(2.5)
        running.stop()
        err = running.output()
        assert err.count("traces are not being delivered") == 1
        assert HEADER_VALUE not in err
        assert "Authorization" not in err
    finally:
        running.stop()
        tools.stop()
        collector.stop()


def test_runner_exception_status_is_unknown_or_ran_not_logged(tmp_path, monkeypatch):
    from guard.audit import ToolRanError
    from guard.runner import Runner
    from guard.tests.test_runner import a_item, approve_hold, held_ctx, wait_until

    collector = Collector()
    ctx, hold_id = held_ctx(tmp_path)
    approve_hold(ctx, hold_id)
    settings = ctx.settings
    # Build tracing against this collector with a made-up client settings object.
    from dataclasses import replace
    from guard.settings import TracingConfig
    tracing_settings = replace(
        settings,
        tracing=TracingConfig(collector.url, TRACE_HEADERS, True),
        synthetic_data=True,
    )
    monkeypatch.setenv(TRACE_HEADERS, f"Authorization=Bearer {HEADER_VALUE}")
    tracing = GuardTracing.start(tracing_settings, [TOKEN, KEY])
    assert tracing.enabled

    def boom(*args, **kwargs):
        raise ToolRanError("logged later", None, None)

    monkeypatch.setattr("guard.runner.run_approved", boom)
    runner = Runner(ctx, [helpers.MAPPING], type("U", (), {"call": lambda *a, **k: None})(),
                    interval=0.01, retry_delay=10, tracing=tracing)
    runner.start()
    try:
        spans = _wait_spans(collector, 1, timeout=8)
        run_spans = [span for span in spans if span["name"] == "run-approved-hold"]
        assert run_spans
        assert run_spans[0]["attributes"].get("guard.status") == "ran_not_logged"
    finally:
        runner.stop()
        tracing.shutdown()
        collector.stop()

    collector2 = Collector()
    (tmp_path / "other").mkdir()
    ctx2, hold2 = held_ctx(tmp_path / "other")
    approve_hold(ctx2, hold2)
    tracing2 = GuardTracing.start(
        replace(ctx2.settings, tracing=TracingConfig(collector2.url, TRACE_HEADERS, True), synthetic_data=True),
        [TOKEN, KEY],
    )

    def boom2(*args, **kwargs):
        raise RuntimeError("claim failed")

    monkeypatch.setattr("guard.runner.run_approved", boom2)
    runner2 = Runner(ctx2, [helpers.MAPPING], type("U", (), {"call": lambda *a, **k: None})(),
                     interval=0.01, retry_delay=10, tracing=tracing2)
    runner2.start()
    try:
        spans = _wait_spans(collector2, 1, timeout=8)
        run_spans = [span for span in spans if span["name"] == "run-approved-hold"]
        assert run_spans
        assert run_spans[0]["attributes"].get("guard.status") == "outcome_unknown"
    finally:
        runner2.stop()
        tracing2.shutdown()
        collector2.stop()


def test_cancelled_call_still_finishes_the_span(tmp_path):
    from guard.proxy import Agent, GuardProxy
    from guard.tests.proxy_helpers import ThreadApp, load_test_mapping, mapping_file
    from guard.upstream import Upstream

    collector = Collector()
    tools = CountingTools().start()
    ctx = helpers.context(tmp_path, helpers.item())
    from dataclasses import replace
    from guard.settings import TracingConfig
    os.environ[TRACE_HEADERS] = f"Authorization=Bearer {HEADER_VALUE}"
    tracing = GuardTracing.start(
        replace(ctx.settings, tracing=TracingConfig(collector.url, TRACE_HEADERS, True), synthetic_data=True),
        [TOKEN, KEY],
    )
    writer = load_test_mapping(mapping_file(tmp_path))
    proxy = GuardProxy(ctx, [Agent(AGENT_ENV, TOKEN, writer)], Upstream(tools.url, KEY, timeout=5.0), tracing)

    class Cancelled(BaseException):
        pass

    async def boom(*args, **kwargs):
        raise Cancelled()

    proxy._judge_tool = boom
    running = ThreadApp(proxy.app())
    try:
        try:
            asyncio.run(call(running.url, "item_lookup", read_args()))
        except BaseException:
            pass
        spans = _wait_spans(collector, 1)
        assert any(span["name"] == "check-tool-call" for span in spans)
    finally:
        running.stop()
        tracing.shutdown()
        tools.stop()
        collector.stop()
        os.environ.pop(TRACE_HEADERS, None)


def test_guard_spans_carry_the_client_name_as_the_environment(tmp_path):
    collector = Collector()
    tools = CountingTools().start()
    data, client, agents = process_files(tmp_path)
    _write_tracing(client, collector)
    environment = env()
    environment[TRACE_HEADERS] = LANGFUSE_LIKE
    running, url = start_proxy(tmp_path, tools.url, client=client, agents=agents, data=data, environment=environment)
    try:
        asyncio.run(call(url, "item_lookup", read_args()))
        spans = _wait_spans(collector, 1)
        guard_spans = [span for span in spans if span["name"] == "check-tool-call"]
        assert guard_spans
        assert guard_spans[0]["resource"].get("deployment.environment.name") == "made-up-proxy-client"
    finally:
        running.stop()
        tools.stop()
        collector.stop()


PLANTED = "planted-secret-value-16ch"


class _FakeSpan:
    def __init__(self):
        self.attrs: dict[str, object] = {}

    def set_attribute(self, key, value):
        self.attrs[key] = value

    def end(self):
        return None


def _armed_tracing(secret: str = PLANTED) -> GuardTracing:
    tracing = GuardTracing()
    tracing.enabled = True
    tracing.send_text = True
    tracing.secrets = [secret]
    return tracing


def _finish_fake(tracing: GuardTracing, **fields):
    from guard.tracing import _OpenSpan
    span = _FakeSpan()
    opened = _OpenSpan(span, "a" * 32, tracing)
    opened.finish(status="allowed", **fields)
    return span


def test_parse_headers_rejects_a_part_with_no_equals_next_to_a_good_one():
    assert parse_headers("Authorization=Bearer x,not-a-pair") is None
    assert parse_headers("good=value") == {"good": "value"}


@pytest.mark.parametrize("raw", [
    " bad=value",
    "bad =value",
    "bad name=value",
    "bad/name=value",
])
def test_parse_headers_rejects_a_bad_or_space_padded_name(raw):
    assert parse_headers(raw) is None


@pytest.mark.parametrize("raw", [
    "name=",
    "name= value",
    "name=value ",
    "name=value,other= x",
])
def test_parse_headers_rejects_an_empty_or_space_padded_value(raw):
    assert parse_headers(raw) is None


def test_secret_values_redacts_a_long_header_without_a_bearer_or_basic_prefix():
    secret = "plain-header-secret-16"
    found = secret_values({"x-api-key": secret, "short": "tiny"}, [TOKEN, KEY])
    assert secret in found
    assert "tiny" not in found


def test_secret_values_redacts_the_token_after_bearer():
    token = "bearer-token-secret-16"
    found = secret_values({"Authorization": f"Bearer {token}"}, [])
    assert f"Bearer {token}" in found
    assert token in found


def test_labels_are_redacted_on_the_span():
    span = _finish_fake(_armed_tracing(), labels=[{"name": f"hold-{PLANTED}"}])
    assert PLANTED not in str(span.attrs.get("guard.labels", ""))
    assert "[REDACTED]" in str(span.attrs.get("guard.labels", ""))


def test_agent_is_redacted_on_the_span():
    span = _finish_fake(_armed_tracing(), agent=f"agent-{PLANTED}")
    assert PLANTED not in str(span.attrs.get("guard.agent", ""))
    assert "[REDACTED]" in str(span.attrs.get("guard.agent", ""))


def test_action_is_redacted_on_the_span():
    span = _finish_fake(_armed_tracing(), action=f"Change-{PLANTED}")
    assert PLANTED not in str(span.attrs.get("guard.action", ""))
    assert "[REDACTED]" in str(span.attrs.get("guard.action", ""))


def test_start_never_raises_and_leaves_tracing_off_when_the_provider_raises(tmp_path, monkeypatch):
    from dataclasses import replace
    from guard.settings import TracingConfig

    settings = replace(
        load_settings(settings_file(tmp_path)),
        tracing=TracingConfig("https://cloud.langfuse.com/api/public/otel/v1/traces", TRACE_HEADERS, True),
        synthetic_data=True,
    )
    monkeypatch.setenv(TRACE_HEADERS, f"Authorization=Bearer {HEADER_VALUE}")

    def boom(*args, **kwargs):
        raise RuntimeError("made-up provider failure")

    monkeypatch.setattr("guard.tracing._build_provider", boom)
    try:
        tracing = GuardTracing.start(settings, [TOKEN, KEY])
    except Exception as err:
        raise AssertionError("GuardTracing.start must never raise") from err
    assert tracing.enabled is False


def test_begin_tool_and_begin_run_never_raise_when_starting_the_span_raises(tmp_path, monkeypatch):
    from dataclasses import replace
    from guard.settings import TracingConfig

    collector = Collector()
    settings = replace(
        load_settings(settings_file(tmp_path)),
        tracing=TracingConfig(collector.url, TRACE_HEADERS, True),
        synthetic_data=True,
    )
    monkeypatch.setenv(TRACE_HEADERS, f"Authorization=Bearer {HEADER_VALUE}")
    tracing = GuardTracing.start(settings, [TOKEN, KEY])
    assert tracing.enabled

    def boom(*args, **kwargs):
        raise RuntimeError("made-up span failure")

    monkeypatch.setattr(tracing, "_start_span", boom)
    try:
        try:
            opened = tracing.begin_tool(VALID_PARENT, "item_lookup", "made-up-agent", True)
            run = tracing.begin_run("a" * 32)
        except Exception as err:
            raise AssertionError("begin_tool and begin_run must never raise") from err
        assert opened.trace_id == "a" * 32
        assert run.trace_id is None
    finally:
        tracing.shutdown()
        collector.stop()


def test_runner_still_runs_an_approved_change_once_when_begin_run_raises(tmp_path):
    from guard.runner import Runner
    from guard.tests.test_runner import approve_hold, held_ctx, status, wait_until

    class Boom:
        enabled = True

        def begin_run(self, *args, **kwargs):
            raise RuntimeError("no")

        def shutdown(self):
            return None

    ctx, hold_id = held_ctx(tmp_path)
    approve_hold(ctx, hold_id)
    calls = []

    class Upstream(helpers.HonestServer):
        def call(self, tool, args):
            reply = super().call(tool, args)
            if tool != "get_policy":
                calls.append((tool, args))
            return reply

    runner = Runner(ctx, [helpers.MAPPING], Upstream(), interval=0.01, retry_delay=10, tracing=Boom())
    runner.start()
    try:
        wait_until(lambda: status(ctx, hold_id) == "done", message="approved hold did not run")
        assert len(calls) == 1
    finally:
        runner.stop()


def test_proxy_reply_is_unchanged_when_finish_raises(tmp_path):
    from guard.proxy import Agent, GuardProxy
    from guard.tests.proxy_helpers import ThreadApp, load_test_mapping, mapping_file
    from guard.upstream import Upstream

    class FinishBoom:
        enabled = True

        def begin_tool(self, *args, **kwargs):
            class Opened:
                trace_id = None

                def finish(self, **fields):
                    raise RuntimeError("finish failed")

            return Opened()

        def shutdown(self):
            return None

    tools = CountingTools().start()
    ctx = helpers.context(tmp_path, helpers.item())
    writer = load_test_mapping(mapping_file(tmp_path))
    app = GuardProxy(ctx, [Agent(AGENT_ENV, TOKEN, writer)], Upstream(tools.url, KEY, timeout=5.0), FinishBoom()).app()
    running = ThreadApp(app)
    try:
        try:
            reply = asyncio.run(call(running.url, "item_lookup", read_args()))
            blocked = asyncio.run(call(running.url, "set_buffer", change_args(10_000)))
        except Exception as err:
            raise AssertionError("finish must not change the reply or the decision") from err
        assert status(reply) == "allowed"
        assert len(tools.calls("item_lookup")) == 1
        assert status(blocked) == "blocked"
        assert len(tools.calls("set_buffer")) == 0
    finally:
        running.stop()
        tools.stop()


def test_runner_still_records_the_run_when_finish_raises(tmp_path):
    from guard.runner import Runner
    from guard.tests.test_runner import approve_hold, held_ctx, status, wait_until

    class FinishBoom:
        enabled = True

        def begin_run(self, *args, **kwargs):
            class Opened:
                trace_id = "b" * 32

                def finish(self, **fields):
                    raise RuntimeError("finish failed")

            return Opened()

        def shutdown(self):
            return None

    ctx, hold_id = held_ctx(tmp_path)
    approve_hold(ctx, hold_id)
    calls = []

    class Upstream(helpers.HonestServer):
        def call(self, tool, args):
            reply = super().call(tool, args)
            if tool != "get_policy":
                calls.append((tool, args))
            return reply

    runner = Runner(ctx, [helpers.MAPPING], Upstream(), interval=0.01, retry_delay=10, tracing=FinishBoom())
    hold = next(item for item in ctx.holds.approved_for(ctx.settings.client) if item.id == hold_id)
    try:
        runner._process(hold)
    except Exception as err:
        raise AssertionError("finish must not change the run") from err
    assert status(ctx, hold_id) == "done"
    assert len(calls) == 1


def test_shutdown_returns_within_its_limit_when_force_flush_blocks(monkeypatch):
    monkeypatch.setattr("guard.tracing.EXPORT_TIMEOUT_S", 0.2)

    class Blocking:
        def force_flush(self, timeout_millis=None):
            time.sleep(5)

        def shutdown(self):
            return None

    tracing = GuardTracing()
    tracing._provider = Blocking()
    started = time.monotonic()
    tracing.shutdown()
    assert time.monotonic() - started < 1.0
    assert tracing.enabled is False


def test_guard_tracing_shutdown_sends_waiting_spans_before_the_batch_timer(tmp_path, monkeypatch):
    from dataclasses import replace
    from guard.proxy import Agent, GuardProxy
    from guard.settings import TracingConfig
    from guard.tests.proxy_helpers import ThreadApp, load_test_mapping, mapping_file
    from guard.upstream import Upstream

    monkeypatch.setattr("guard.tracing.SCHEDULE_DELAY_MS", 30_000)
    collector = Collector()
    tools = CountingTools().start()
    ctx = helpers.context(tmp_path, helpers.item())
    monkeypatch.setenv(TRACE_HEADERS, LANGFUSE_LIKE)
    tracing = GuardTracing.start(
        replace(ctx.settings, tracing=TracingConfig(collector.url, TRACE_HEADERS, True), synthetic_data=True),
        [TOKEN, KEY],
    )
    assert tracing.enabled
    writer = load_test_mapping(mapping_file(tmp_path))
    running = ThreadApp(GuardProxy(ctx, [Agent(AGENT_ENV, TOKEN, writer)], Upstream(tools.url, KEY, timeout=5.0), tracing).app())
    try:
        reply = asyncio.run(call(running.url, "item_lookup", read_args()))
        assert status(reply) == "allowed"
        started = time.monotonic()
        tracing.shutdown()
        assert time.monotonic() - started < 1.0
        spans = collector.spans()
        assert any(span["name"] == "check-tool-call" for span in spans)
    finally:
        running.stop()
        tracing.shutdown()
        tools.stop()
        collector.stop()


def test_proxy_main_shuts_tracing_down_after_the_runner_stops(tmp_path, monkeypatch):
    from guard.proxy import main
    from guard.runner import Runner
    from guard.tests.proxy_helpers import make_stores

    data, client, agents = process_files(tmp_path)
    make_stores(client)
    order: list[str] = []

    class RecordingTracing:
        enabled = False

        def shutdown(self) -> None:
            order.append("tracing.shutdown")

        def begin_tool(self, *args, **kwargs):
            return type("Opened", (), {"trace_id": None, "finish": lambda *a, **k: None})()

        def begin_run(self, *args, **kwargs):
            return type("Opened", (), {"trace_id": None, "finish": lambda *a, **k: None})()

    recording = RecordingTracing()
    real_stop = Runner.stop

    def stop(self) -> None:
        order.append("runner.stop")
        real_stop(self)

    monkeypatch.setattr(Runner, "stop", stop)
    monkeypatch.setattr("guard.proxy.GuardTracing.start", lambda settings, secrets: recording)
    monkeypatch.setattr("guard.proxy.run_server", lambda app, host, port: None)
    monkeypatch.setenv("TOOL_SERVER_KEY", KEY)
    monkeypatch.setenv(AGENT_ENV, TOKEN)

    previous_argv = sys.argv[:]
    previous_signals = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
    sys.argv = [
        "guard.proxy", "--client", str(client), "--agents", str(agents),
        "--data", str(data), "--upstream", "http://127.0.0.1:1/mcp",
    ]
    try:
        assert main() == 0
    finally:
        sys.argv = previous_argv
        for signum, handler in previous_signals.items():
            signal.signal(signum, handler)
    assert order == ["runner.stop", "tracing.shutdown"]
    assert order.count("tracing.shutdown") == 1


def test_a_malformed_stored_first_trace_id_is_left_off_the_span():
    span = _finish_fake(_armed_tracing(), first_trace_id="NOT-A-VALID-TRACE-ID")
    assert "guard.first_trace_id" not in span.attrs
    good = _finish_fake(_armed_tracing(), first_trace_id="a" * 32)
    assert good.attrs.get("guard.first_trace_id") == "a" * 32


def test_delivery_handler_prints_one_note_for_several_records(monkeypatch, capsys):
    import guard.tracing as tracing_mod

    monkeypatch.setattr(tracing_mod, "_delivery_noted", False)
    handler = tracing_mod._DeliveryHandler()
    record = logging.LogRecord("opentelemetry", logging.WARNING, __file__, 1, "sdk text", (), None)
    handler.emit(record)
    handler.emit(record)
    handler.emit(record)
    err = capsys.readouterr().err
    assert err.count("traces are not being delivered") == 1


def test_delivery_handler_never_prints_the_records_own_text(monkeypatch, capsys):
    import guard.tracing as tracing_mod

    monkeypatch.setattr(tracing_mod, "_delivery_noted", False)
    handler = tracing_mod._DeliveryHandler()
    marker = "record-text-must-not-be-printed"
    record = logging.LogRecord("opentelemetry", logging.ERROR, __file__, 1, marker, (), None)
    handler.emit(record)
    err = capsys.readouterr().err
    assert marker not in err
    assert "traces are not being delivered" in err


def test_exporter_ignores_proxy_environment_and_otel_header_variables(tmp_path, monkeypatch):
    from dataclasses import replace
    from guard.settings import TracingConfig

    collector = Collector()
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "x-injected=should-not-be-sent-header")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "x-traces-injected=should-not-be-sent-header")
    monkeypatch.setenv(TRACE_HEADERS, f"Authorization=Bearer {HEADER_VALUE}")
    settings = replace(
        load_settings(settings_file(tmp_path)),
        tracing=TracingConfig(collector.url, TRACE_HEADERS, True),
        synthetic_data=True,
    )
    tracing = GuardTracing.start(settings, [TOKEN, KEY])
    assert tracing.enabled
    try:
        opened = tracing.begin_tool(VALID_PARENT, "item_lookup", "made-up-agent", True)
        opened.finish(status="allowed", tool="item_lookup", agent="made-up-agent", mapped=True)
        tracing.shutdown()
        spans = _wait_spans(collector, 1, timeout=4)
        assert any(span["name"] == "check-tool-call" for span in spans)
        joined = " ".join(f"{key}:{value}" for headers in collector.headers for key, value in headers.items())
        assert "x-injected" not in joined.lower()
        assert "x-traces-injected" not in joined.lower()
        assert "should-not-be-sent-header" not in joined
    finally:
        collector.stop()

