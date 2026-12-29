"""Copy guard decisions to a trace server. The audit log stays the record.

A tracing problem never stops the guard starting, never changes a decision or a reply, and never
makes a call wait on the trace server. Spans use a private TracerProvider. The global provider is
left alone, so the MCP SDK's own spans stay off.
"""
from __future__ import annotations

import logging
import os
import re
import sys
import threading
from typing import Any

TEXT_LIMIT = 2000
EXPORT_TIMEOUT_S = 5.0
FLUSH_TIMEOUT_MS = 5000
QUEUE_SIZE = 2048
BATCH_SIZE = 512
SCHEDULE_DELAY_MS = 1000
TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
ZERO_TRACE = "0" * 32
ZERO_SPAN = "0" * 16
HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")


def parse_traceparent(value: object) -> tuple[str, str, str] | None:
    """Return (trace_id, span_id, flags) if value is a valid W3C traceparent, else None.

    The value is untrusted. Only version 00 with lower-case hex is accepted. tracestate and baggage
    are ignored. A sampled flag of 00 is still valid: the guard samples every span itself.
    """
    if not isinstance(value, str):
        return None
    match = TRACEPARENT.fullmatch(value)
    if match is None:
        return None
    trace_id, span_id, flags = match.group(1), match.group(2), match.group(3)
    if trace_id == ZERO_TRACE or span_id == ZERO_SPAN:
        return None
    return trace_id, span_id, flags


def parse_trace_id(value: object) -> str | None:
    """A stored 32-character lower-case hex trace ID, or None."""
    if not isinstance(value, str) or len(value) != 32:
        return None
    if any(ch not in "0123456789abcdef" for ch in value) or value == ZERO_TRACE:
        return None
    return value


def request_traceparent(ctx: Any, params: Any) -> object:
    """Read traceparent from the MCP request _meta. Missing is the same as invalid."""
    for meta in (getattr(params, "meta", None), getattr(ctx, "meta", None)):
        found = _meta_get(meta, "traceparent")
        if found is not None:
            return found
    return None


def parse_headers(raw: str | None) -> dict[str, str] | None:
    """Parse `name=value,name=value`. None if the text is missing or malformed."""
    if raw is None or raw == "":
        return None
    headers: dict[str, str] = {}
    for part in raw.split(","):
        if "=" not in part:
            return None
        name, value = part.split("=", 1)
        if not name or name != name.strip() or not HEADER_NAME.fullmatch(name):
            return None
        if value == "" or value != value.strip():
            return None
        headers[name] = value
    return headers or None


def secret_values(headers: dict[str, str], extra: list[str]) -> list[str]:
    """Every secret that must be replaced in span text, longest first.

    Header values shorter than 16 characters are left alone, so a header such as
    x-langfuse-ingestion-version=4 does not redact every 4 in a reason. Agent tokens
    and the tool key are always included, whatever their length.
    """
    found: list[str] = []
    for item in extra:
        if item:
            found.append(item)
    for value in headers.values():
        if value and len(value) >= 16:
            found.append(value)
        for prefix in ("Bearer ", "Basic "):
            if value.startswith(prefix):
                rest = value[len(prefix):]
                if len(rest) >= 16:
                    found.append(rest)
    unique = []
    seen = set()
    for item in sorted(found, key=len, reverse=True):
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def redact(text: str, secrets: list[str]) -> str:
    out = text
    for secret in secrets:
        if secret:
            out = out.replace(secret, "[REDACTED]")
    if len(out) > TEXT_LIMIT:
        return out[:TEXT_LIMIT]
    return out


def _meta_get(meta: object, key: str) -> object:
    if meta is None:
        return None
    if isinstance(meta, dict):
        return meta.get(key)
    getter = getattr(meta, "get", None)
    if callable(getter):
        try:
            return getter(key)
        except Exception:
            return None
    return getattr(meta, key, None)


def _note(text: str) -> None:
    print(f"guard tracing: {text}", file=sys.stderr, flush=True)


_DELIVERY_NOTE = "traces are not being delivered"
_delivery_noted = False
_delivery_lock = threading.Lock()


class _DeliveryHandler(logging.Handler):
    """Print one fixed note for the process. Never print SDK text or header values."""

    def emit(self, record: logging.LogRecord) -> None:
        global _delivery_noted
        with _delivery_lock:
            if _delivery_noted:
                return
            _delivery_noted = True
        print(_DELIVERY_NOTE, file=sys.stderr, flush=True)


def _quiet_sdk_logs() -> None:
    logger = logging.getLogger("opentelemetry")
    logger.handlers.clear()
    logger.addHandler(_DeliveryHandler())
    logger.propagate = False
    logger.setLevel(logging.WARNING)


class _OpenSpan:
    """One live span, or a stand-in when tracing is off or failed to start."""

    def __init__(self, span: Any, trace_id: str | None, tracing: GuardTracing | None):
        self.span = span
        self.trace_id = trace_id
        self.tracing = tracing

    def finish(
        self,
        *,
        status: str,
        outcome: str | None = None,
        action: str | None = None,
        effect: str | None = None,
        tool: str | None = None,
        agent: str | None = None,
        hold_id: int | None = None,
        change_id: int | None = None,
        labels: list[dict[str, Any]] | None = None,
        reason: str | None = None,
        mapped: bool = True,
        error_type: str | None = None,
        first_trace_id: str | None = None,
    ) -> None:
        if self.tracing is None:
            return
        self.tracing._finish(
            self, status=status, outcome=outcome, action=action, effect=effect, tool=tool,
            agent=agent, hold_id=hold_id, change_id=change_id, labels=labels, reason=reason,
            mapped=mapped, error_type=error_type, first_trace_id=first_trace_id,
        )


class GuardTracing:
    """Private tracer for the proxy. start() never raises: a problem turns tracing off."""

    def __init__(self) -> None:
        self.enabled = False
        self.send_text = False
        self.secrets: list[str] = []
        self._provider = None
        self._tracer = None
        self._noted = False
        self._lock = threading.Lock()

    @classmethod
    def start(cls, settings: Any, secrets: list[str]) -> GuardTracing:
        tracing = cls()
        try:
            tracing._start(settings, secrets)
        except Exception as err:
            tracing._fail(type(err).__name__)
            tracing.enabled = False
        return tracing

    def begin_tool(self, traceparent: object, tool: str, agent: str, mapped: bool) -> _OpenSpan:
        parsed = parse_traceparent(traceparent)
        trace_id = parsed[0] if parsed is not None else None
        if not self.enabled:
            return _OpenSpan(None, trace_id, None)
        try:
            span = self._start_span("check-tool-call", parent=parsed)
            # The audit log gets the agent's ID only when the traceparent was valid.
            return _OpenSpan(span, trace_id, self)
        except Exception as err:
            self._fail(type(err).__name__)
            return _OpenSpan(None, trace_id, None)

    def begin_run(self, first_trace_id: object) -> _OpenSpan:
        if not self.enabled:
            return _OpenSpan(None, None, None)
        try:
            span = self._start_span("run-approved-hold", parent=None)
            return _OpenSpan(span, _span_trace_id(span), self)
        except Exception as err:
            self._fail(type(err).__name__)
            return _OpenSpan(None, None, None)

    def shutdown(self) -> None:
        provider = self._provider
        if provider is None:
            return
        done = threading.Event()

        def flush() -> None:
            try:
                provider.force_flush(FLUSH_TIMEOUT_MS)
            except Exception:
                pass
            try:
                provider.shutdown()
            except Exception:
                pass
            done.set()

        worker = threading.Thread(target=flush, name="guard-tracing-flush", daemon=True)
        worker.start()
        done.wait(EXPORT_TIMEOUT_S)
        self._provider = None
        self._tracer = None
        self.enabled = False

    def _start(self, settings: Any, secrets: list[str]) -> None:
        tracing = getattr(settings, "tracing", "not_sent")
        if tracing == "not_sent" or tracing is None:
            return
        headers = parse_headers(os.environ.get(tracing.headers_env))
        if headers is None:
            _note(f"{tracing.headers_env} is unset or malformed; running without tracing")
            return
        self.secrets = secret_values(headers, secrets)
        self.send_text = bool(tracing.send_text)
        _quiet_sdk_logs()
        environment = getattr(settings, "client", None)
        self._provider, self._tracer = _build_provider(tracing.endpoint, headers, environment)
        self.enabled = True

    def _start_span(self, name: str, parent: tuple[str, str, str] | None) -> Any:
        from opentelemetry.context import Context
        from opentelemetry.trace import (
            NonRecordingSpan,
            SpanContext,
            TraceFlags,
            TraceState,
            set_span_in_context,
        )

        context = Context()
        if parent is not None:
            trace_id, span_id, flags = parent
            remote = SpanContext(
                trace_id=int(trace_id, 16),
                span_id=int(span_id, 16),
                is_remote=True,
                trace_flags=TraceFlags(int(flags, 16)),
                trace_state=TraceState(),
            )
            context = set_span_in_context(NonRecordingSpan(remote), context)
        return self._tracer.start_span(
            name,
            context=context,
            record_exception=False,
            set_status_on_exception=False,
        )

    def _finish(self, opened: _OpenSpan, **fields: Any) -> None:
        span = opened.span
        if span is None:
            return
        try:
            self._set_fields(span, **fields)
        except Exception as err:
            self._fail(type(err).__name__)
        try:
            span.end()
        except Exception as err:
            self._fail(type(err).__name__)

    def _set_fields(self, span: Any, **fields: Any) -> None:
        send_text = self.send_text
        secrets = self.secrets
        span.set_attribute("guard.status", str(fields["status"]))
        if fields.get("outcome"):
            span.set_attribute("guard.outcome", str(fields["outcome"]))
        if fields.get("action"):
            span.set_attribute("guard.action", redact(str(fields["action"]), secrets))
        effect = fields.get("effect")
        if effect is not None:
            span.set_attribute("guard.effect", str(getattr(effect, "value", effect)))
        tool = fields.get("tool")
        mapped = fields.get("mapped", True)
        if tool is not None:
            if mapped or send_text:
                span.set_attribute("guard.tool", redact(str(tool), secrets))
            else:
                span.set_attribute("guard.tool", "unmapped")
        if fields.get("agent"):
            span.set_attribute("guard.agent", redact(str(fields["agent"]), secrets))
        if fields.get("hold_id") is not None:
            span.set_attribute("guard.hold_id", int(fields["hold_id"]))
        if fields.get("change_id") is not None:
            span.set_attribute("guard.change_id", int(fields["change_id"]))
        labels = fields.get("labels")
        if labels:
            names = [str(item.get("name")) for item in labels if isinstance(item, dict) and item.get("name")]
            if names:
                span.set_attribute("guard.labels", redact(",".join(names), secrets))
        if send_text and fields.get("reason"):
            span.set_attribute("guard.reason", redact(str(fields["reason"]), secrets))
        if fields.get("error_type"):
            span.set_attribute("guard.error", str(fields["error_type"]))
        first = parse_trace_id(fields.get("first_trace_id"))
        if first is not None:
            span.set_attribute("guard.first_trace_id", first)

    def _fail(self, name: str) -> None:
        with self._lock:
            if self._noted:
                return
            self._noted = True
        _note(name)


def _span_trace_id(span: Any) -> str | None:
    try:
        context = span.get_span_context()
        if context is None or not context.trace_id:
            return None
        return format(context.trace_id, "032x")
    except Exception:
        return None


def _build_provider(endpoint: str, headers: dict[str, str], environment: object = None) -> tuple[Any, Any]:
    import requests
    from opentelemetry.exporter.otlp.proto.http import Compression
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import SpanLimits, TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.sdk.trace.sampling import ALWAYS_ON

    session = requests.Session()
    session.trust_env = False
    exporter = OTLPSpanExporter(
        endpoint=endpoint,
        certificate_file=True,
        headers=headers,
        timeout=EXPORT_TIMEOUT_S,
        compression=Compression.NoCompression,
        session=session,
    )
    # The exporter still merges OTEL_EXPORTER_OTLP_* headers. Keep only the ones we were given.
    client = getattr(exporter, "_client", None)
    if client is not None and hasattr(client, "_headers"):
        kept = {key.lower(): value for key, value in headers.items()}
        kept.setdefault("content-type", "application/x-protobuf")
        client._headers = kept

    processor = BatchSpanProcessor(
        exporter,
        max_queue_size=QUEUE_SIZE,
        schedule_delay_millis=SCHEDULE_DELAY_MS,
        max_export_batch_size=BATCH_SIZE,
        export_timeout_millis=int(EXPORT_TIMEOUT_S * 1000),
        meter_provider=MeterProvider(),
    )
    limits = SpanLimits(
        max_attributes=128,
        max_events=128,
        max_links=128,
        max_span_attributes=128,
        max_event_attributes=128,
        max_link_attributes=128,
        max_attribute_length=TEXT_LIMIT,
        max_span_attribute_length=TEXT_LIMIT,
    )
    attributes = {"service.name": "supply-chain-guard"}
    if isinstance(environment, str) and environment:
        attributes["deployment.environment.name"] = environment
    provider = TracerProvider(
        sampler=ALWAYS_ON,
        resource=Resource(attributes),
        shutdown_on_exit=False,
        span_limits=limits,
        meter_provider=MeterProvider(),
        _tracer_configurator=lambda scope: _enabled_config(),
    )
    provider._disabled = False
    provider.add_span_processor(processor)
    return provider, provider.get_tracer("guard.tracing")


def _enabled_config() -> Any:
    from opentelemetry.sdk.trace import _TracerConfig
    return _TracerConfig(is_enabled=True)
