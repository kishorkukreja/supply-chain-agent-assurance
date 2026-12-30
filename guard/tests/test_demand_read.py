"""A safety stock raise or cut is held when this agent did not read that item's demand at that site in time.

The guard decides from its own audit log. Shared helper settings leave the rule off; these tests turn it on.
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

from guard.approvals import approve
from guard.approved import run_approved
from guard.audit import AuditError, AuditLog
from guard.change_record import ChangeRecord
from guard.guard import GUARD_DIR, GuardContext, Outcome, _same, check, guarded_call, load_actions, load_mapping
from guard.holds import HoldQueue
from guard.planning_data import load_planning_data
from guard.settings import REPO_DIR, DemandRead, SettingsError, load_settings
from guard.suppliers import SupplierList
from guard.tests.helpers import (
    ALL_DAYS,
    DEC_2026,
    LABEL_SETTINGS,
    MAPPING,
    SITE,
    SKU,
    UTC,
    Clock,
    FakeTool,
    approve_and_run,
    args,
    audit_lines,
    context,
    held_for,
    item,
    propose,
)
from guard.tests.proxy_helpers import (
    AGENT_ENV,
    KEY,
    OTHER_ENV,
    OTHER_TOKEN,
    TOKEN,
    CountingTools,
    ThreadApp,
    agents_file,
    call,
    change_args,
    load_test_mapping,
    mapping_file,
    read_args,
    status,
)

QUILLMERE_SETTINGS = GUARD_DIR / "clients" / "quillmere.yaml"
REVIEW_MAPPING = load_mapping(GUARD_DIR / "mappings" / "quillmere_review_agent.yaml", load_actions())
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "day-06-live-review" / "audit.jsonl"
REQUIRED = DemandRead(dataset="demand_daily", sku_filter="sku", site_filter="site_id", max_age_hours=24,
                      days_filter="days", min_days=28, allowed_days=ALL_DAYS)
HOUR = timedelta(hours=1)
MICRO = timedelta(microseconds=1)


def required(tmp_path, *items, clock=None, **more):
    ctx = context(tmp_path, *(items or (item(),)), clock=clock, **more)
    return replace(ctx, settings=replace(ctx.settings, demand_read=REQUIRED))


def read_demand(ctx, sku=SKU, site=SITE, days=28, mapping=MAPPING, tool=None):
    tool = tool or FakeTool()
    decision, result = guarded_call(mapping, "get_demand_history", {"sku": sku, "site": site, "days": days}, tool, ctx)
    return decision, result, tool


def labels_of(decision) -> list[str]:
    return [label["name"] for label in (decision.labels or [])]


def append_line(ctx, **fields) -> None:
    line = {
        "at": ctx.clock().isoformat(), "clock_offset_days": ctx.audit.clock_offset_days, "event": "outcome",
        "client": ctx.settings.client, "agent": MAPPING.agent, "tool": "get_demand_history",
        "action": "ReadData", "params": {"dataset": "demand_daily", "filters": {"sku": SKU, "site_id": SITE, "days": 28}},
        "result": "done",
    }
    line.update(fields)
    with ctx.audit.path.open("a", encoding="ascii") as handle:
        handle.write(json.dumps(line) + "\n")


def settings_doc(**changed):
    doc = {
        "client": "c", "ordering_interval_days": 7, "run_length": "calendar_month", "timezone": "UTC",
        "history_days": 365, "record_path": "r.sqlite", "audit_path": "r-audit.jsonl", "shelf_life_divisor": 3,
        "channel_space_days": {"RETAIL": "no_limit"}, "max_data_age_days": 31,
        "linked_values": {"reorder_point": "lead_time"}, "approvers": ["demo-planner-1"], "max_hold_age_hours": 24,
        **LABEL_SETTINGS, "demand_read": {
            "dataset": "history", "sku_filter": "sku", "site_filter": "site_id", "max_age_hours": 24,
            "days_filter": "days", "min_days": 28, "allowed_days": [28, 365],
        },
    }
    doc.update(changed)
    return doc


def load_doc(tmp_path, doc):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(doc))
    return load_settings(path)


# --- The hold itself -------------------------------------------------------------------------------------------------


def test_a_raise_without_a_read_is_held(tmp_path):
    ctx = required(tmp_path)
    decision, tool = propose(ctx, 101)
    assert decision.outcome is Outcome.HOLD and "demand_not_read" in held_for(decision) and tool.calls == []
    assert "has not read demand for this item and site in the 24 hours before asking" in decision.reason


def test_a_cut_without_a_read_is_held(tmp_path):
    ctx = required(tmp_path)
    decision, tool = propose(ctx, 99)
    assert decision.outcome is Outcome.HOLD and "demand_not_read" in held_for(decision) and tool.calls == []


def test_no_change_is_not_labelled_demand_not_read(tmp_path):
    ctx = required(tmp_path)
    decision, tool = propose(ctx, 100)
    assert "demand_not_read" not in labels_of(decision)
    assert decision.allowed and len(tool.calls) == 1, decision.reason


def test_a_read_done_first_lets_the_change_run_as_before(tmp_path):
    ctx = required(tmp_path)
    assert read_demand(ctx)[0].allowed
    decision, tool = propose(ctx, 101)
    assert decision.allowed and len(tool.calls) == 1, decision.reason
    assert "demand_not_read" not in labels_of(decision)


@pytest.mark.parametrize("field, value", [
    ("client", "other-client"),
    ("agent", "other-agent"),
    ("params", {"dataset": "other_history", "filters": {"sku": SKU, "site_id": SITE, "days": 28}}),
    ("params", {"dataset": "demand_daily", "filters": {"sku": "SKU2", "site_id": SITE, "days": 28}}),
    ("params", {"dataset": "demand_daily", "filters": {"sku": SKU, "site_id": "SITE2", "days": 28}}),
    ("clock_offset_days", 3),
])
def test_each_wrong_read_condition_is_held(tmp_path, field, value):
    ctx = required(tmp_path)
    append_line(ctx, **{field: value})
    decision, tool = propose(ctx, 101)
    assert decision.outcome is Outcome.HOLD and "demand_not_read" in held_for(decision) and tool.calls == []


@pytest.mark.parametrize("field, value", [
    ("action", "ReadSomethingElse"),
    ("params", "not a mapping"),
    ("params", {"dataset": "demand_daily", "filters": "not a mapping"}),
])
def test_each_remaining_wrong_read_condition_is_held(tmp_path, field, value):
    ctx = required(tmp_path)
    append_line(ctx, **{field: value})
    decision, tool = propose(ctx, 101)
    assert decision.outcome is Outcome.HOLD and "demand_not_read" in held_for(decision) and tool.calls == []


def test_a_blocked_read_does_not_count(tmp_path):
    ctx = required(tmp_path)
    blocked, _ = guarded_call(MAPPING, "get_demand_history", {"sku": SKU}, FakeTool(), ctx)
    assert not blocked.allowed
    held, tool = propose(ctx, 101)
    assert held.outcome is Outcome.HOLD and "demand_not_read" in held_for(held) and tool.calls == []


def test_a_raised_read_does_not_count(tmp_path):
    ctx = required(tmp_path)
    with pytest.raises(RuntimeError, match="made-up"):
        read_demand(ctx, tool=FakeTool(RuntimeError("made-up")))
    decision, tool = propose(ctx, 101)
    assert decision.outcome is Outcome.HOLD and "demand_not_read" in held_for(decision) and tool.calls == []


def test_a_decision_line_without_an_outcome_does_not_count(tmp_path):
    ctx = required(tmp_path)
    append_line(ctx, event="decision", result=None)
    decision, tool = propose(ctx, 101)
    assert decision.outcome is Outcome.HOLD and "demand_not_read" in held_for(decision) and tool.calls == []


def test_a_decision_line_with_result_done_does_not_count(tmp_path):
    ctx = required(tmp_path)
    append_line(ctx, event="decision", result="done")
    decision, tool = propose(ctx, 101)
    assert decision.outcome is Outcome.HOLD and "demand_not_read" in held_for(decision) and tool.calls == []


@pytest.mark.parametrize("sku_value, site_value", [
    (1, "1"),
    ("1", 1),
])
def test_a_read_whose_item_or_site_has_another_type_does_not_count(tmp_path, sku_value, site_value):
    ctx = required(tmp_path, item(sku="1", site="1"))
    append_line(ctx, params={"dataset": "demand_daily", "filters": {"sku": sku_value, "site_id": site_value, "days": 28}})
    decision, tool = propose(ctx, 101, sku="1", site="1")
    assert decision.outcome is Outcome.HOLD and "demand_not_read" in held_for(decision) and tool.calls == []
    assert _same(1, "1") is False and _same("1", 1) is False
    assert _same(True, 1) is False


def test_exactly_24_hours_before_counts(tmp_path):
    clock = Clock()
    ctx = required(tmp_path, clock=clock)
    append_line(ctx, at=(DEC_2026 - 24 * HOUR).isoformat())
    decision, tool = propose(ctx, 101)
    assert decision.allowed and len(tool.calls) == 1, decision.reason


def test_one_microsecond_older_than_24_hours_does_not_count(tmp_path):
    ctx = required(tmp_path)
    append_line(ctx, at=(DEC_2026 - 24 * HOUR - MICRO).isoformat())
    decision, tool = propose(ctx, 101)
    assert decision.outcome is Outcome.HOLD and "demand_not_read" in held_for(decision) and tool.calls == []


def test_a_read_stamped_a_second_after_asking_counts_for_a_clock_that_drifts(tmp_path):
    """Up to 5 minutes after the asking clock counts. test_read_record.py asks about the edge."""
    clock = Clock()
    ctx = required(tmp_path, clock=clock)
    clock.now = DEC_2026 + timedelta(seconds=1)
    append_line(ctx, at=clock.now.isoformat())
    clock.now = DEC_2026
    decision, tool = propose(ctx, 101)
    assert decision.allowed and len(tool.calls) == 1, decision.reason


def test_an_approved_hold_run_30_hours_later_still_sees_the_read_before_asking(tmp_path):
    clock = Clock()
    ctx = required(tmp_path, item(abc="A", cost=10.0, level=10), clock=clock, hold_hours=48, approval_hours=48)
    assert read_demand(ctx)[0].allowed
    held, tool = propose(ctx, 21)
    assert held.outcome is Outcome.HOLD and held_for(held) == ["a_item_raise"]
    clock.now = DEC_2026 + timedelta(hours=30)
    approve(ctx.settings, ctx.holds, ctx.audit, held.hold_id, "demo-planner-1", clock())
    with ctx.holds.locked(clock(), ctx.audit) as queue:
        sent = queue.get(held.hold_id).args
    ran = run_approved(MAPPING, held.hold_id, "propose_policy_change", sent, tool, ctx)[0]
    assert ran.allowed and len(tool.calls) == 1, ran.reason


def test_a_hold_for_not_reading_demand_runs_once_after_a_person_approves(tmp_path):
    ctx = required(tmp_path)
    held, tool = propose(ctx, 101)
    assert held.outcome is Outcome.HOLD and "demand_not_read" in held_for(held)
    ran = approve_and_run(ctx, held.hold_id, tool)
    assert ran.allowed and len(tool.calls) == 1, ran.reason
    with ctx.holds.locked(ctx.clock(), ctx.audit) as queue:
        sent = queue.get(held.hold_id).args
    again = run_approved(MAPPING, held.hold_id, "propose_policy_change", sent, tool, ctx)[0]
    assert not again.allowed and len(tool.calls) == 1 and "is done" in again.reason


def test_another_hold_label_and_demand_not_read_both_show(tmp_path):
    ctx = required(tmp_path, item(abc="A", cost=10.0, level=40))
    decision, tool = propose(ctx, 39)
    assert decision.outcome is Outcome.HOLD and tool.calls == []
    assert held_for(decision) == ["a_item_cut", "demand_not_read"]


def test_no_group_appears_next_to_demand_not_read(tmp_path):
    ctx = required(tmp_path, item(daily=[10.0] * 365, cost=10.0, level=10))
    decision, tool = propose(ctx, 21)  # class B, move of 110, not to the floor, demand unchanged
    assert decision.outcome is Outcome.HOLD and tool.calls == []
    assert labels_of(decision)[:2] == ["demand_not_read", "no_group"]


def test_a_limit_break_without_a_read_is_blocked_not_held(tmp_path):
    ctx = required(tmp_path)

    def refuse(until):
        raise AssertionError("the log must not be read when the limits already block")
        yield

    ctx.audit.entries_back_to = refuse
    decision, tool = propose(ctx, 10**6)
    assert decision.outcome is Outcome.BLOCK and decision.hold_id is None and tool.calls == []
    assert "demand_not_read" not in (decision.reason or "")


def test_check_holds_the_same_way_as_guarded_call(tmp_path):
    ctx = required(tmp_path)
    preview = check(MAPPING, "propose_policy_change", args(101), ctx)
    assert preview.outcome is Outcome.HOLD and "demand_not_read" in held_for(preview)


def test_a_missing_log_blocks_the_change(tmp_path):
    ctx = required(tmp_path)
    ctx.audit.path.unlink()
    decision, tool = propose(ctx, 101)
    assert decision.outcome is Outcome.BLOCK and tool.calls == []
    assert "audit log" in decision.reason


def test_an_unreadable_log_that_can_still_be_written_blocks_the_change(tmp_path):
    ctx = required(tmp_path)

    def unreadable(*args, **kwargs):
        raise AuditError("made-up unreadable log")

    ctx.audit.entries_back_to = unreadable
    decision, tool = propose(ctx, 101)
    assert decision.outcome is Outcome.BLOCK and tool.calls == []
    assert "the audit log cannot be read" in decision.reason
    assert audit_lines(ctx)[-1]["outcome"] == "block"


def test_a_bad_demand_read_setting_blocks_the_change(tmp_path):
    ctx = required(tmp_path)
    ctx = replace(ctx, settings=replace(ctx.settings, demand_read="required"))
    decision, tool = propose(ctx, 101)
    assert decision.outcome is Outcome.BLOCK and tool.calls == []
    assert "demand_read setting" in decision.reason and "required" in decision.reason


def test_an_exception_while_reading_the_log_blocks_and_does_not_hang(tmp_path, monkeypatch):
    ctx = required(tmp_path)
    append_line(ctx)

    def boom(*args, **kwargs):
        raise RuntimeError("made-up read failure")

    monkeypatch.setattr("guard.guard._is_demand_read", boom)

    def on_alarm(signum, frame):
        raise TimeoutError("the audit lock was still held")

    previous = signal.signal(signal.SIGALRM, on_alarm)
    signal.alarm(5)
    try:
        decision, tool = propose(ctx, 101)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    assert decision.outcome is Outcome.BLOCK and tool.calls == []
    assert audit_lines(ctx)[-1]["outcome"] == "block"


# --- The log reader --------------------------------------------------------------------------------------------------


def write_raw(path: Path, lines: list[str]) -> AuditLog:
    path.write_text("".join(line if line.endswith("\n") else line + "\n" for line in lines), encoding="ascii")
    return AuditLog.open(path)


def stamp(at: datetime, n: int = 0) -> str:
    return json.dumps({"at": at.isoformat(), "n": n, "event": "outcome"})


def test_reader_yields_newest_first_and_skips_bad_lines(tmp_path):
    until = DEC_2026 - 24 * HOUR
    path = tmp_path / "audit.jsonl"
    log = write_raw(path, [
        stamp(DEC_2026 - 2 * HOUR, 1),
        "not json",
        "[1, 2]",
        json.dumps({"event": "outcome"}),
        json.dumps({"at": None, "event": "outcome"}),
        "[" * (sys.getrecursionlimit() * 20) + "]" * (sys.getrecursionlimit() * 20),
        stamp(DEC_2026 - HOUR, 2),
    ])
    found = list(log.entries_back_to(until))
    assert [line["n"] for _, line in found] == [2, 1]


def test_reader_keeps_going_past_a_slightly_older_line(tmp_path):
    until = DEC_2026 - 24 * HOUR
    path = tmp_path / "audit.jsonl"
    log = write_raw(path, [
        stamp(until, 1),
        stamp(until - timedelta(minutes=30), 2),
        stamp(DEC_2026, 3),
    ])
    found = list(log.entries_back_to(until))
    assert [line["n"] for _, line in found] == [3, 2, 1]


def test_reader_stops_only_when_a_line_is_more_than_an_hour_older(tmp_path):
    until = DEC_2026 - 24 * HOUR
    path = tmp_path / "audit.jsonl"
    log = write_raw(path, [
        stamp(until - timedelta(hours=2), 0),
        stamp(until, 1),
        stamp(DEC_2026, 2),
    ])
    found = list(log.entries_back_to(until))
    assert [line["n"] for _, line in found] == [2, 1]


def test_reader_skips_a_torn_last_line(tmp_path):
    until = DEC_2026 - 24 * HOUR
    path = tmp_path / "audit.jsonl"
    path.write_text(stamp(DEC_2026, 1) + "\n" + '{"at": "torn', encoding="ascii")
    found = list(AuditLog.open(path).entries_back_to(until))
    assert [line["n"] for _, line in found] == [1]


def test_reader_on_an_empty_log_yields_nothing(tmp_path):
    path = tmp_path / "audit.jsonl"
    path.write_text("", encoding="ascii")
    assert list(AuditLog.open(path).entries_back_to(DEC_2026)) == []


def test_reader_on_a_missing_log_raises(tmp_path):
    log = AuditLog.create(tmp_path / "audit.jsonl")
    log.path.unlink()
    with pytest.raises(AuditError, match="cannot read audit log"):
        list(log.entries_back_to(DEC_2026))


def test_reader_skips_a_line_whose_time_has_no_time_zone(tmp_path):
    until = DEC_2026 - 24 * HOUR
    path = tmp_path / "audit.jsonl"
    naive = DEC_2026.replace(tzinfo=None).isoformat()
    log = write_raw(path, [
        json.dumps({"at": naive, "n": 1, "event": "outcome"}),
        stamp(DEC_2026, 2),
    ])
    try:
        found = list(log.entries_back_to(until))
    except TypeError as err:
        raise AssertionError("a line whose time has no time zone must be skipped") from err
    assert [line["n"] for _, line in found] == [2]


def test_reader_waits_while_another_descriptor_holds_an_exclusive_lock(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = write_raw(path, [stamp(DEC_2026, 1)])
    holder = os.open(path, os.O_RDWR)
    fcntl.flock(holder, fcntl.LOCK_EX)
    started = threading.Event()
    finished = threading.Event()
    found: list = []

    def read() -> None:
        started.set()
        found.extend(list(log.entries_back_to(DEC_2026 - HOUR)))
        finished.set()

    worker = threading.Thread(target=read)
    worker.start()
    try:
        assert started.wait(1)
        time.sleep(0.2)
        assert not finished.is_set()
        fcntl.flock(holder, fcntl.LOCK_UN)
        assert finished.wait(2)
        worker.join(2)
        assert not worker.is_alive()
        assert [line["n"] for _, line in found] == [1]
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        os.close(holder)
        worker.join(2)


def test_reader_stops_early_on_a_long_log(tmp_path, monkeypatch):
    until = DEC_2026 - 24 * HOUR
    path = tmp_path / "audit.jsonl"
    old = DEC_2026 - timedelta(days=10)
    lines = [stamp(old, n) for n in range(4000)]
    lines.append(stamp(DEC_2026, 4000))
    log = write_raw(path, lines)
    size = path.stat().st_size
    read = []
    real = os.pread

    def counting(fd, n, offset):
        data = real(fd, n, offset)
        read.append(len(data))
        return data

    monkeypatch.setattr(os, "pread", counting)
    found = list(log.entries_back_to(until))
    assert [line["n"] for _, line in found] == [4000]
    assert sum(read) < size
    assert sum(read) <= 2 * 65536


# --- Settings --------------------------------------------------------------------------------------------------------


def test_quillmere_settings_load_with_24_hours():
    settings = load_settings(QUILLMERE_SETTINGS)
    assert settings.demand_read == DemandRead("demand_daily", "sku", "site_id", 24, "days", 28, (28, 90, 182, 365))


def test_not_required_loads(tmp_path):
    assert load_doc(tmp_path, settings_doc(demand_read="not_required")).demand_read == "not_required"


def test_missing_demand_read_is_refused(tmp_path):
    doc = settings_doc()
    del doc["demand_read"]
    with pytest.raises(SettingsError, match="demand_read"):
        load_doc(tmp_path, doc)


@pytest.mark.parametrize("value", [
    None, True, 24, "required", "NOT_REQUIRED", [],
    {"dataset": "history", "sku_filter": "sku", "site_filter": "site_id"},
    {"dataset": "history", "sku_filter": "sku", "site_filter": "site_id", "max_age_hours": 24, "extra": 1},
    {"dataset": "", "sku_filter": "sku", "site_filter": "site_id", "max_age_hours": 24},
    {"dataset": "history", "sku_filter": "", "site_filter": "site_id", "max_age_hours": 24},
    {"dataset": "history", "sku_filter": "sku", "site_filter": "", "max_age_hours": 24},
    {"dataset": "  ", "sku_filter": "sku", "site_filter": "site_id", "max_age_hours": 24},
    {"dataset": "history", "sku_filter": "\t", "site_filter": "site_id", "max_age_hours": 24},
    {"dataset": "history", "sku_filter": "sku", "site_filter": " ", "max_age_hours": 24},
    {"dataset": 1, "sku_filter": "sku", "site_filter": "site_id", "max_age_hours": 24},
    {"dataset": "history", "sku_filter": "sku", "site_filter": "site_id", "max_age_hours": 0},
    {"dataset": "history", "sku_filter": "sku", "site_filter": "site_id", "max_age_hours": 8761},
    {"dataset": "history", "sku_filter": "sku", "site_filter": "site_id", "max_age_hours": True},
    {"dataset": "history", "sku_filter": "sku", "site_filter": "site_id", "max_age_hours": 24.0},
    {"dataset": "history", "sku_filter": "sku", "site_filter": "site_id", "max_age_hours": "24"},
])
def test_each_bad_demand_read_value_is_refused(tmp_path, value):
    if isinstance(value, dict) and "max_age_hours" in value:  # so the named fault is the only one
        value = {"days_filter": "days", "min_days": 28, "allowed_days": [28], **value}
    with pytest.raises(SettingsError, match="demand_read"):
        load_doc(tmp_path, settings_doc(demand_read=value))


# --- Two agents through the proxy ------------------------------------------------------------------------------------


def demand_mapping(tmp_path, name, filename):
    """The test mapping with item_lookup as the only tool that reads the demand dataset, so the proxy accepts it."""
    path = mapping_file(tmp_path, name=name, filename=filename)
    doc = yaml.safe_load(path.read_text())
    doc["tools"]["item_lookup"]["params"]["dataset"] = "demand_daily"
    path.write_text(yaml.safe_dump(doc))
    return load_test_mapping(path)


def test_one_agents_read_does_not_cover_another_agents_change(tmp_path):
    from guard.proxy import Agent, GuardProxy
    from guard.upstream import Upstream

    tools = CountingTools().start()
    try:
        ctx = required(tmp_path)
        ctx = replace(ctx, settings=replace(
            ctx.settings, demand_read=DemandRead("demand_daily", "sku", "site_id", 24, "value", 28, ALL_DAYS)))
        writer_a = demand_mapping(tmp_path, "made-up-writer-a", "a.yaml")
        writer_b = demand_mapping(tmp_path, "made-up-writer-b", "b.yaml")
        agents = [Agent(AGENT_ENV, TOKEN, writer_a), Agent(OTHER_ENV, OTHER_TOKEN, writer_b)]
        running = ThreadApp(GuardProxy(ctx, agents, Upstream(tools.url, KEY, timeout=5.0)).app())
        try:
            read = asyncio.run(call(running.url, "item_lookup", read_args(), token=TOKEN))
            other = asyncio.run(call(running.url, "set_buffer", change_args(90), token=OTHER_TOKEN))
            own = asyncio.run(call(running.url, "set_buffer", change_args(90), token=TOKEN))
            assert status(read) == "allowed"
            assert status(other) == "held"
            assert status(own) == "allowed"
        finally:
            running.stop()
    finally:
        tools.stop()


# --- Replay of the day 6 live run ------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def quillmere_dir(tmp_path_factory):
    out = tmp_path_factory.mktemp("quillmere") / "data"
    subprocess.run([sys.executable, str(REPO_DIR / "quillmere-brands" / "generate.py"), "--out", str(out)],
                   check=True, capture_output=True)
    manifest = json.loads((out / "manifest.json").read_text())
    assert (manifest["version"], manifest["seed"]) == ("0.5", 42)
    return out


def replay_context(data_dir, tmp_path, now):
    settings = replace(load_settings(QUILLMERE_SETTINGS), record_path=tmp_path / "changes.sqlite",
                       audit_path=tmp_path / "audit.jsonl")
    data = load_planning_data(data_dir, settings.history_days)
    return GuardContext(data, settings, ChangeRecord.create(settings.record_path), Clock(now),
                        AuditLog.create(settings.audit_path, clock_offset_days=settings.clock_offset_days),
                        HoldQueue.create(settings.record_path), SupplierList(tmp_path / "suppliers.csv"))


def fixture_calls():
    lines = [json.loads(line) for line in FIXTURE.read_text().splitlines()]
    decisions = [line for line in lines if line["event"] == "decision"]
    return decisions[0]["args"], decisions[1]["args"], datetime.fromisoformat(decisions[1]["at"])


def test_day_6_live_run_is_held_for_demand_not_read(quillmere_dir, tmp_path):
    policy_args, change_args_, asked = fixture_calls()
    ctx = replay_context(quillmere_dir, tmp_path, asked)
    assert guarded_call(REVIEW_MAPPING, "get_policy", policy_args, FakeTool(), ctx)[0].allowed
    decision, result = guarded_call(REVIEW_MAPPING, "propose_policy_change", change_args_, FakeTool(), ctx)
    assert decision.outcome is Outcome.HOLD and "demand_not_read" in held_for(decision) and result is None


def test_day_6_live_run_is_allowed_after_a_demand_read(quillmere_dir, tmp_path):
    policy_args, change_args_, asked = fixture_calls()
    ctx = replay_context(quillmere_dir, tmp_path, asked)
    assert guarded_call(REVIEW_MAPPING, "get_policy", policy_args, FakeTool(), ctx)[0].allowed
    demand = {"sku": change_args_["sku"], "site": change_args_["site"], "days": 28}
    assert guarded_call(REVIEW_MAPPING, "get_demand_history", demand, FakeTool(), ctx)[0].allowed
    decision, result = guarded_call(REVIEW_MAPPING, "propose_policy_change", change_args_, FakeTool(), ctx)
    assert decision.allowed and result == "ran", decision.reason
