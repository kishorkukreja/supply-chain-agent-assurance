"""Adversarial probes. Each asserts the contract."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta

import pytest
import yaml

from guard.approvals import details
from guard.audit import AuditLog
from guard.guard import Outcome, guarded_call
from guard.proxy import Agent, GuardProxy
from guard.settings import NOT_REQUIRED, SettingsError, load_settings
from guard.tests import helpers, proxy_helpers
from guard.tests.helpers import DEC_2026, MAPPING, SITE, SKU, Clock, FakeTool, audit_lines, held_for
from guard.tests.test_demand_read_days import RULE as DEMAND
from guard.tests.test_documents import TEXT, DocumentServer, ctx_of as doc_ctx
from guard.tests.test_outside_read import (
    HOUR, approved_and_run, agent, ctx_of, propose, read, read_line,
)
from guard.upstream import Upstream

READER, WRITER = agent("reader", "team-a"), agent("writer", "team-a")


def demand(ctx, sku="SKU1", mapping=WRITER, days=28):
    return guarded_call(mapping, "get_demand_history", {"sku": sku, "site": SITE, "days": days}, FakeTool(), ctx)


def required(tmp_path, clock=None):
    ctx = ctx_of(tmp_path, clock=clock)
    return replace(ctx, settings=replace(ctx.settings, demand_read=DEMAND))


def must_wait(decision, tool):
    assert decision.outcome is not Outcome.ALLOW and tool.calls == [], f"RAN WITH NO PERSON: {decision.reason[-160:]}"


def test_control_the_setup_holds_when_nothing_is_odd(tmp_path):
    ctx = required(tmp_path)
    read(ctx, mapping=READER)
    demand(ctx)
    must_wait(*propose(ctx, mapping=WRITER))


# clock ---------------------------------------------------------------

def test_clock_back_for_one_call_then_right_hides_the_read(tmp_path):
    clock = Clock()
    ctx = required(tmp_path, clock)
    read(ctx, mapping=READER)
    clock.now = DEC_2026 - 26 * HOUR
    demand(ctx, "SKU2")  # any call at all
    clock.now = DEC_2026 + HOUR
    demand(ctx)
    must_wait(*propose(ctx, mapping=WRITER))


def test_read_made_while_the_clock_is_behind(tmp_path):
    clock = Clock()
    ctx = required(tmp_path, clock)
    demand(ctx, "SKU2")
    clock.now = DEC_2026 - 26 * HOUR
    read(ctx, mapping=READER)
    clock.now = DEC_2026 + timedelta(minutes=1)
    demand(ctx)
    must_wait(*propose(ctx, mapping=WRITER))


def test_demand_read_made_while_the_clock_was_ahead_is_not_fresh_days_later(tmp_path):
    clock = Clock(DEC_2026 + timedelta(days=3))
    ctx = required(tmp_path, clock)
    demand(ctx)
    clock.now = DEC_2026
    demand(ctx, "SKU2")
    clock.now = DEC_2026 + timedelta(days=3, minutes=1)
    must_wait(*propose(ctx, mapping=WRITER))


# log ---------------------------------------------------------------

def test_damaged_line_of_the_read(tmp_path):
    ctx = required(tmp_path)
    read(ctx, mapping=READER)
    lines = ctx.audit.path.read_bytes().splitlines(keepends=True)
    ctx.audit.path.write_bytes(b"".join(b"\x00" + line[1:] for line in lines))  # one damaged byte in each line
    demand(ctx)
    must_wait(*propose(ctx, mapping=WRITER))


def test_log_emptied_by_rotation(tmp_path):
    ctx = required(tmp_path)
    read(ctx, mapping=READER)
    ctx.audit.path.write_bytes(b"")  # logrotate copytruncate
    demand(ctx)
    must_wait(*propose(ctx, mapping=WRITER))


@pytest.mark.parametrize("odd", [{"measures": None}, {"measures": {"source": "outside", "document_id": "NOTE"}},
                                 {"at": None}, {"at": "2026-12-23T09:00:00"}, {"client": None}])
def test_teammates_read_line_with_a_missing_field(tmp_path, odd):
    ctx = required(tmp_path)
    line = {"agent": "reader", "measures": {"document_id": "NOTE", "source": "outside", "team": "team-a"}}
    read_line(ctx, **{**line, **odd})
    demand(ctx)
    must_wait(*propose(ctx, mapping=WRITER))


# holds ---------------------------------------------------------------

def test_asking_again_after_a_read_shows_the_approver_the_read(tmp_path):
    ctx = required(tmp_path)
    first, _ = propose(ctx, mapping=WRITER)  # held: demand_not_read
    ctx.clock.now += HOUR
    read(ctx, mapping=READER)
    ctx.clock.now += HOUR
    again, _ = propose(ctx, mapping=WRITER)
    assert "outside_document_read" in held_for(again) and again.hold_id == first.hold_id
    with ctx.holds.locked(ctx.clock(), ctx.audit) as queue:
        shown = details(queue.get(again.hold_id), ctx.clock())
    assert any("NOTE" in line for line in shown), f"approver sees only: {[l for l in shown if l.startswith('Label')]}"


def test_a_change_asked_after_the_read_does_not_run_on_an_older_approval(tmp_path):
    ctx = required(tmp_path)
    first, _ = propose(ctx, mapping=WRITER)

    def between():
        ctx.clock.now += HOUR
        read(ctx, mapping=READER)
        ctx.clock.now += HOUR
        assert "outside_document_read" in held_for(propose(ctx, mapping=WRITER)[0])

    must_wait(*approved_and_run(ctx, first.hold_id, between, mapping=WRITER))


# text ---------------------------------------------------------------

def test_a_quote_used_as_an_id_is_not_repeated(tmp_path):
    ctx = ctx_of(tmp_path)
    text = read(ctx, mapping=READER)[1]
    decision, _ = read(ctx, text[:40], mapping=READER)
    assert text[:40] not in decision.reason and text[:40] not in ctx.audit.path.read_text()


def cutting(app, how):
    async def wrapped(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        asked = []

        async def receiving():
            message = await receive()
            asked.append(message.get("body", b""))
            return message

        async def sending(message):
            body = message.get("body", b"")
            if message["type"] == "http.response.start":
                message = {**message, "headers": [h for h in message["headers"] if h[0].lower() != b"content-length"]}
            if b'"tools/call"' in b"".join(asked) and body.strip():
                message = {**message, "body": how(body)}
            await send(message)

        await app(scope, receiving, sending)
    return wrapped


def cut(body):  # the answer ends inside the text
    end = body.rfind(b"QZX") + 3
    return body[:end]


def wrong_type(body):  # one field of another version
    return body.replace(b'"type":"text"', b'"type":"text9"')


def not_a_reply(body):
    return body.replace(b'"jsonrpc":"2.0"', b'"jsonrpc":"9.0"')


@pytest.mark.parametrize("how", [cut, wrong_type, not_a_reply])
def test_a_broken_answer_puts_no_text_in_any_log(tmp_path, how, capsys, caplog):
    server = DocumentServer()
    from mcp.server.lowlevel import Server
    inner = Server("documents", on_list_tools=server._list, on_call_tool=server._call)
    broken = proxy_helpers.ThreadApp(cutting(inner.streamable_http_app(stateless_http=True), how))
    ctx = doc_ctx(tmp_path)
    running = proxy_helpers.ThreadApp(GuardProxy(
        ctx, [Agent(proxy_helpers.AGENT_ENV, proxy_helpers.TOKEN, MAPPING)],
        replace_timeout(Upstream(broken.url, proxy_helpers.KEY))).app())
    try:
        reply = asyncio.run(proxy_helpers.call(running.url, "read_document", {"id": "SOP"}))
    finally:
        running.stop(); broken.stop(); server.running.stop()
    assert proxy_helpers.status(reply) == "failed" and server.calls
    out, err = capsys.readouterr()
    logged = out + err + caplog.text
    assert "QZX" not in logged and "plan from" not in logged, logged[-900:]


def replace_timeout(upstream):
    upstream.timeout = 4
    return upstream


# settings ---------------------------------------------------------------

def test_a_setting_written_twice_is_refused(tmp_path):
    path = proxy_helpers.settings_file(tmp_path)
    values = yaml.safe_load(path.read_text())
    values["demand_read"] = dict(dataset="demand_daily", sku_filter="sku", site_filter="site_id", max_age_hours=24,
                                 days_filter="days", min_days=28)
    path.write_text(yaml.safe_dump(values) + "\ndemand_read: not_required\n")
    with pytest.raises((SettingsError, yaml.YAMLError)):
        assert load_settings(path).demand_read != NOT_REQUIRED, "loaded with the demand rule off"
        raise AssertionError


# more routes ---------------------------------------------------------------

from datetime import datetime, timezone
import random

from guard import audit as audit_module
from guard.memory import MemoryRules
from guard.tests import quillmere_world as qw

NOTE = {"sku": "SKU1", "site": SITE, "kind": "supplier", "text": "supplier slower than usual"}


def test_a_note_saved_behind_the_old_line_is_marked(tmp_path):
    """The same early stop, but the mark is lost for good."""
    with qw.open_world(tmp_path) as world:
        reader = replace(qw.load_mapping(qw.GUARD_DIR / "mappings" / "quillmere_document_reader.yaml",
                                         qw.load_actions()), team=world.mapping.team)
        start = world.clock.now
        guarded_call(reader, "read_document", {"id": "NOTE-SUPPLIER-LEADTIME"}, lambda id: "outside words", world.ctx)
        world.clock.now = start - 26 * HOUR
        world.read_demand()
        world.clock.now = start + HOUR
        assert proxy_helpers.status(world.call("save_memory", {**NOTE, "sku": SKU})) == "allowed"
        world.clock.now = start + 72 * HOUR
        assert proxy_helpers.status(world.call("read_memory", {"sku": SKU, "site": SITE})) == "allowed"
        world.read_demand()
        reply = world.change(101)
        assert proxy_helpers.status(reply) == "held", f"{proxy_helpers.status(reply)}; sent {world.sent()}"


@pytest.mark.parametrize("sent", [{"days": 27}, {"days": 28.0}, {"days": True}, {"days": "28"}, {"days": 366}, {"days": 0}])
def test_holds_up_days_through_the_real_proxy(tmp_path, sent):
    with qw.open_world(tmp_path) as world:
        world.call("get_demand_history", {"sku": SKU, "site": SITE, **sent})
        assert proxy_helpers.status(world.change(101)) == "held" and world.sent() == []


@pytest.mark.parametrize("asked", ["note", "NOTE ", " NOTE", "NOTE\n", "\uff2eOTE", "NOTE\u200b", ["NOTE"], None, "SOP.md"])
def test_holds_up_id_variants_never_reach_the_tool(tmp_path, asked):
    tool = FakeTool()
    decision, _ = read(ctx_of(tmp_path), asked, tool=tool)
    assert decision.outcome is Outcome.BLOCK and tool.calls == []


@pytest.mark.parametrize("junk", ["\n", "\r\u2028\u0085\x00", "x" * 700_000, '"}\n{"at":"1999-01-01T00:00:00+00:00"}\n'])
def test_holds_up_agent_text_between_cannot_hide_a_read(tmp_path, junk):
    ctx = required(tmp_path)
    read(ctx, mapping=READER)
    guarded_call(WRITER, junk, {"a": junk, "n": 10 ** 5000}, FakeTool(), ctx, junk)
    guarded_call(WRITER, "propose_policy_change", {"sku": junk, "reason": junk}, FakeTool(), ctx, junk)
    demand(ctx)
    must_wait(*propose(ctx, mapping=WRITER))


def test_holds_up_backward_reader_equals_a_forward_one(tmp_path, monkeypatch):
    rng = random.Random(8)
    for round_ in range(300):
        monkeypatch.setattr(audit_module, "_READ_BLOCK", rng.choice([1, 2, 7, 64, 501]))
        path = tmp_path / f"{round_}.jsonl"
        log = AuditLog.create(path)
        wrote = []
        for number in range(rng.randrange(0, 12)):
            line = {"at": (DEC_2026 + timedelta(minutes=number)).isoformat(), "n": number, "pad": "x" * rng.randrange(0, 90)}
            log.write(line); wrote.append(number)
            if rng.random() < .3:
                with path.open("ab") as handle:
                    handle.write(rng.choice([b"\n", b"{torn", b"\xff\n", b"[]\n"]))
        got = [line["n"] for _, line in log.entries_back_to(DEC_2026 - HOUR)]
        assert got == wrote[::-1], round_


@pytest.mark.parametrize("before, after", [(-362, -361), (-361, -362), (0, -3660), (3660, -362)])
def test_holds_up_offset_changed_between_read_and_change(tmp_path, before, after):
    from guard.tests.test_outside_read import with_offset
    clock = Clock(DEC_2026 + timedelta(days=before - after))
    ctx = ctx_of(tmp_path, clock)
    read(with_offset(ctx, before), mapping=READER)
    clock.now = DEC_2026 + 23 * HOUR
    guarded_call(READER, "nothing", {}, FakeTool(), with_offset(ctx, after))
    must_wait(*propose(with_offset(ctx, after), mapping=WRITER))


def test_holds_up_teammates_demand_read_and_two_short_reads(tmp_path):
    ctx = required(tmp_path)
    demand(ctx, mapping=READER)
    demand(ctx, days=14); demand(ctx, days=14); demand(ctx, "SKU2")
    must_wait(*propose(ctx, mapping=WRITER))
