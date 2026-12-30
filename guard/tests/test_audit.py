"""Day 05: every decision is in the audit log before any tool runs, and a call that cannot be logged does not run."""
import fcntl
import json
import multiprocessing
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest
import yaml

from guard.approvals import approve
from guard.approved import run_approved
from guard.audit import AuditError, AuditLog, ToolRanError
from guard.change_record import ChangeRecord
from guard.guard import ACTIONS_FILE, READ_REFUSED, Outcome, check, guarded_call, load_actions, load_mapping
from guard.settings import REPO_DIR, SettingsError, load_settings
from guard.tests.helpers import (
    APPROVERS,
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
    band,
    context,
    item,
    propose,
)
from guard.tests.review_scope import everything_in_review

FIELDS = ["at", "clock_offset_days", "event", "client", "agent", "tool", "args", "args_exact", "args_repr", "action",
          "params", "effect", "outcome", "result", "error", "reason", "hold_id", "change_id", "person", "trace_id",
          "labels", "measures", "latest_seen"]
AT = "2026-12-23T09:00:00+00:00"
READ_ARGS = {"sku": SKU, "site": SITE}


@pytest.fixture
def ctx(tmp_path):
    return context(tmp_path)


def read(ctx, call_args=None, tool=None, **more):
    tool = tool or FakeTool()
    call_args = READ_ARGS if call_args is None else call_args
    decision, result = guarded_call(MAPPING, "get_policy", call_args, tool, ctx, **more)
    return decision, result, tool


def mapping_of(tmp_path, tools: str):
    path = tmp_path / "agent.yaml"
    path.write_text(f"agent: test-agent\nmode: enforce\nunmapped_default: block\ntools:\n  {tools}\n")
    return load_mapping(path, load_actions(ACTIONS_FILE))


def line_for(decision, call_args, **changes) -> dict:
    """The whole line expected for a call: every field, with the nulls a plain decision line has."""
    return {
        "at": AT, "clock_offset_days": 0, "event": "decision", "client": "test-client", "agent": MAPPING.agent,
        "tool": decision.tool,
        "args": call_args, "args_exact": True, "args_repr": None, "action": decision.action, "params": decision.params,
        "effect": None if decision.effect is None else decision.effect.value, "outcome": decision.outcome.value,
        "result": None, "error": None, "reason": decision.reason, "hold_id": None, "change_id": None, "person": None,
        "trace_id": None, "labels": decision.labels, "measures": decision.measures, "latest_seen": AT, **changes,
    }


def record_rows(ctx):
    with sqlite3.connect(ctx.record.path) as conn:
        return conn.execute("SELECT id, status FROM changes ORDER BY id").fetchall()


def assert_only_line(ctx, decision, call_args, **changes):
    lines = audit_lines(ctx)
    assert lines == [line_for(decision, call_args, **changes)]
    assert list(lines[0]) == FIELDS


# --- Every path writes its line ------------------------------------------------------------------------------------


def test_unmapped_tool(ctx):
    tool = FakeTool()
    decision, _ = guarded_call(MAPPING, "create_purchase_order", {"qty": 5}, tool, ctx)
    assert decision.outcome is Outcome.BLOCK and "unmapped" in decision.reason and tool.calls == []
    assert_only_line(ctx, decision, {"qty": 5}, action=None, effect=None, params=None)


def test_uncovered_argument(ctx):
    sent = {**args(101), "approve": True}
    decision, _ = guarded_call(MAPPING, "propose_policy_change", sent, FakeTool(), ctx)
    assert "does not cover: approve" in decision.reason
    assert_only_line(ctx, decision, sent, action="ChangeSafetyStock", effect="change", outcome="block", params=None)


def test_missing_argument(ctx):
    sent = {"sku": SKU}
    decision, _, tool = read(ctx, sent)
    assert "missing required arguments: site" in decision.reason and tool.calls == []
    assert_only_line(ctx, decision, sent, action="ReadData", outcome="block")


def test_action_with_no_limits(tmp_path, ctx):
    mapping = mapping_of(tmp_path, "set_rop: {action: ChangeReorderPoint, "
                                   "params: {sku: $sku, site: $site, new_value: $v, reason: $r}}")
    sent = {"sku": SKU, "site": SITE, "v": 10, "r": "x"}
    decision, _ = guarded_call(mapping, "set_rop", sent, FakeTool(), ctx)
    assert "no limits built yet" in decision.reason
    assert_only_line(ctx, decision, sent, agent="test-agent", action="ChangeReorderPoint", outcome="block")


def test_blocked_by_limit(ctx):
    cap = band(ctx).cap
    decision, tool = propose(ctx, cap + 1)
    assert "above the cap" in decision.reason and tool.calls == []
    assert_only_line(ctx, decision, args(cap + 1), action="ChangeSafetyStock", outcome="block")
    assert record_rows(ctx) == []


def test_blocked_by_used_month(ctx):
    propose(ctx, 101)
    decision, _ = propose(ctx, 102)
    assert "already changed" in decision.reason
    last = audit_lines(ctx)[-1]
    assert last == line_for(decision, args(102), outcome="block")
    assert [line["event"] for line in audit_lines(ctx)] == ["decision", "outcome", "decision"]


def test_allowed_read(ctx):
    decision, result, _ = read(ctx, tool=lambda **kwargs: "SECRET RESULT")
    assert result == "SECRET RESULT"
    assert audit_lines(ctx) == [
        line_for(decision, READ_ARGS),
        line_for(decision, READ_ARGS, event="outcome", result="done"),
    ]
    assert [list(line) for line in audit_lines(ctx)] == [FIELDS, FIELDS]
    assert "SECRET" not in ctx.audit.path.read_text()


def test_allowed_change_holds_the_change_id(ctx):
    propose(ctx, 101)
    ctx.clock.now = datetime(2027, 1, 5, 9, 0, tzinfo=UTC)
    decision, _ = propose(ctx, 102)
    assert decision.allowed and decision.params["new_value"] == 102
    lines = audit_lines(ctx)
    at = "2027-01-05T09:00:00+00:00"
    assert lines[2:] == [
        line_for(decision, args(102), at=at, change_id=2, latest_seen=at),
        line_for(decision, args(102), at=at, change_id=2, latest_seen=at, event="outcome", result="done"),
    ]
    assert [line["change_id"] for line in lines] == [1, 1, 2, 2]


@pytest.mark.parametrize("error", [TimeoutError("SECRET DETAIL"), KeyboardInterrupt("SECRET DETAIL")])
def test_tool_that_raises(ctx, error):
    with pytest.raises(type(error)):
        propose(ctx, 101, tool=FakeTool(error=error))
    last = audit_lines(ctx)[-1]
    assert (last["event"], last["result"], last["error"], last["outcome"], last["change_id"]) == (
        "outcome", "raised", type(error).__name__, "allow", 1)
    assert "SECRET" not in ctx.audit.path.read_text()


def test_time_is_written_in_utc(tmp_path):
    ctx = context(tmp_path, clock=Clock(datetime(2026, 12, 23, 11, 0, tzinfo=timezone(timedelta(hours=2)))))
    read(ctx)
    assert [line["at"] for line in audit_lines(ctx)] == [AT, AT]


@pytest.mark.parametrize("trace_id, logged", [
    ("4bf92f3577b34da6a3ce929d0e0e4736", "4bf92f3577b34da6a3ce929d0e0e4736"),
    (None, None), ("", None), (0, None), (b"abc", None), (12345, None),
])
def test_trace_id_is_logged_or_null(ctx, trace_id, logged):
    propose_args = args(101)
    guarded_call(MAPPING, "propose_policy_change", propose_args, FakeTool(), ctx, trace_id=trace_id)
    read(ctx, trace_id=trace_id)
    assert [line["trace_id"] for line in audit_lines(ctx)] == [logged] * 4


def test_check_writes_nothing(ctx):
    assert check(MAPPING, "propose_policy_change", args(101), ctx).allowed
    assert check(MAPPING, "get_policy", READ_ARGS, ctx).allowed
    assert ctx.audit.path.read_bytes() == b""


# --- The line is written before the tool runs ----------------------------------------------------------------------


def test_the_line_is_in_the_file_when_the_tool_runs(ctx):
    seen = []

    def tool(**kwargs):
        seen.extend(audit_lines(ctx))
        return "ran"

    read(ctx, tool=tool)
    guarded_call(MAPPING, "propose_policy_change", args(101), tool, ctx)
    assert [(line["tool"], line["event"]) for line in seen] == [
        ("get_policy", "decision"),
        ("get_policy", "decision"), ("get_policy", "outcome"), ("propose_policy_change", "decision"),
    ]


def test_a_change_is_logged_before_its_row_is_committed(ctx, monkeypatch):
    rows_at_each_write, write = [], ctx.audit.write

    def spy(entry):
        rows_at_each_write.append(record_rows(ctx))  # a second connection: it sees only committed rows
        write(entry)

    monkeypatch.setattr(ctx.audit, "write", spy)
    propose(ctx, 101)
    assert rows_at_each_write == [[], [(1, "done")]]


# --- A call that cannot be logged does not run ----------------------------------------------------------------------


def break_log(path: Path, how: str) -> None:
    if how == "missing":
        path.unlink()
    elif how == "a folder":
        path.unlink()
        path.mkdir()
    elif how == "a device":
        path.unlink()
        path.symlink_to("/dev/null")  # every write would succeed and be lost
    else:
        if os.geteuid() == 0:
            pytest.skip("root can write to a read-only file")
        path.chmod(0o400)


def repair_log(path: Path, how: str) -> None:
    if how == "read only":
        path.chmod(0o600)
        return
    path.rmdir() if how == "a folder" else path.unlink(missing_ok=True)
    AuditLog.create(path)


BROKEN = ["missing", "read only", "a folder", "a device"]


@pytest.mark.parametrize("how", BROKEN)
def test_unwritable_log_stops_a_read_and_a_change(ctx, how):
    break_log(ctx.audit.path, how)
    decision, result, tool = read(ctx)
    assert decision.outcome is Outcome.BLOCK and result is None and tool.calls == []
    assert "audit log could not be written" in decision.reason

    decision, tool = propose(ctx, 101)
    assert decision.outcome is Outcome.BLOCK and tool.calls == []
    assert "audit log could not be written" in decision.reason
    assert record_rows(ctx) == []
    if how == "missing":
        assert not ctx.audit.path.exists()

    repair_log(ctx.audit.path, how)
    assert propose(ctx, 101)[0].allowed  # the month was not used
    assert record_rows(ctx) == [(1, "done")]


def test_unwritable_log_is_the_reason_even_for_a_blocked_call(ctx):
    propose(ctx, 101)
    ctx.audit.path.unlink()
    for decision in (propose(ctx, 102)[0], guarded_call(MAPPING, "no_such_tool", {}, FakeTool(), ctx)[0]):
        assert decision.outcome is Outcome.BLOCK and "audit log could not be written" in decision.reason


def test_untrusted_change_record_is_logged(ctx):
    ctx.record.path.write_bytes(b"this is not a database" * 100)
    decision, tool = propose(ctx, 101)
    assert "cannot be trusted" in decision.reason and tool.calls == []
    assert_only_line(ctx, decision, args(101), outcome="block")


def test_untrusted_change_record_and_unwritable_log(ctx):
    ctx.record.path.write_bytes(b"this is not a database" * 100)
    ctx.audit.path.unlink()
    decision, tool = propose(ctx, 101)
    assert "audit log could not be written" in decision.reason and tool.calls == []


class _NoCommit(sqlite3.Connection):
    def execute(self, sql, *a):
        if sql == "COMMIT":
            raise sqlite3.OperationalError("database or disk is full")
        return super().execute(sql, *a)


def fail_commits(monkeypatch):
    connect = sqlite3.connect
    monkeypatch.setattr("guard.change_record.sqlite3.connect", lambda *a, **k: connect(*a, factory=_NoCommit, **k))


def test_failed_commit_after_an_allow_line_is_followed_by_a_block_line(ctx, monkeypatch):
    fail_commits(monkeypatch)
    decision, tool = propose(ctx, 101)
    monkeypatch.undo()
    assert decision.outcome is Outcome.BLOCK and tool.calls == [] and record_rows(ctx) == []
    allow, block = audit_lines(ctx)
    assert (allow["outcome"], allow["change_id"]) == ("allow", 1)
    assert block == line_for(decision, args(101), change_id=1)
    assert "change #1 was not committed" in block["reason"]


def test_failed_commit_after_a_block_line_adds_no_line(ctx, monkeypatch):
    fail_commits(monkeypatch)
    decision, _ = propose(ctx, band(ctx).cap + 1)
    assert decision.outcome is Outcome.BLOCK
    assert [line["outcome"] for line in audit_lines(ctx)] == ["block"]


# --- The log failing after the tool ran -------------------------------------------------------------------------


def deleting_tool(ctx, error: BaseException | None = None):
    def tool(**kwargs):
        ctx.audit.path.unlink()
        if error is not None:
            raise error
        return "the result"

    return tool


def test_log_failing_after_a_change_says_the_tool_ran(ctx):
    with pytest.raises(ToolRanError, match="DID run") as raised:
        guarded_call(MAPPING, "propose_policy_change", args(101), deleting_tool(ctx), ctx)
    assert raised.value.result == "the result"
    assert raised.value.decision.allowed and raised.value.decision.action == "ChangeSafetyStock"
    assert record_rows(ctx) == [(1, "done")]


def test_log_failing_after_a_read_says_the_tool_ran(ctx):
    with pytest.raises(ToolRanError, match="DID run") as raised:
        read(ctx, tool=deleting_tool(ctx))
    assert raised.value.result == "the result"


def test_tool_that_raises_keeps_its_error_when_the_log_fails(ctx):
    with pytest.raises(TimeoutError, match="no answer") as raised:
        guarded_call(MAPPING, "propose_policy_change", args(101), deleting_tool(ctx, TimeoutError("no answer")), ctx)
    assert any("audit log" in note for note in raised.value.__notes__)
    assert record_rows(ctx) == [(1, "raised")]


def broken_finish(*a, **k):
    raise OSError("disk full")


def test_finish_failing_is_logged_and_still_raised(ctx, monkeypatch):
    monkeypatch.setattr(ctx.record, "finish", broken_finish)
    with pytest.raises(OSError, match="disk full"):
        propose(ctx, 101)
    last = audit_lines(ctx)[-1]
    assert (last["event"], last["result"], last["error"], last["change_id"]) == ("outcome", "done", "OSError", 1)
    assert "the tool ran, but the change record could not be updated" in last["reason"]


def test_finish_failing_after_the_tool_raised_is_logged(ctx, monkeypatch):
    monkeypatch.setattr(ctx.record, "finish", broken_finish)
    with pytest.raises(TimeoutError):
        propose(ctx, 101, tool=FakeTool(error=TimeoutError()))
    last = audit_lines(ctx)[-1]
    assert (last["result"], last["error"]) == ("raised", "TimeoutError")
    assert "change record could not be updated" in last["reason"]


def test_finish_and_log_both_failing_raises_the_finish_error(ctx, monkeypatch):
    monkeypatch.setattr(ctx.record, "finish", broken_finish)
    with pytest.raises(OSError, match="disk full") as raised:
        guarded_call(MAPPING, "propose_policy_change", args(101), deleting_tool(ctx), ctx)
    assert any("DID run" in note for note in raised.value.__notes__)


# --- Arguments that JSON cannot hold exactly ----------------------------------------------------------------------


def assert_blocked_as_inexact(ctx, decision, sent, tool_calls):
    assert decision.outcome is Outcome.BLOCK and tool_calls == [] and record_rows(ctx) == []
    (line,) = audit_lines(ctx)
    assert (line["args"], line["args_exact"], line["args_repr"], line["params"]) == (None, False, repr(sent), None)
    assert (line["outcome"], line["reason"]) == ("block", decision.reason)


@pytest.mark.parametrize("value", [("a",), np.float64(1.0), np.int64(1), float("nan"), "\ud800", {1: "x"}, b"x"])
def test_inexact_read_is_blocked_and_logged(ctx, value):
    sent = {"sku": value, "site": SITE}
    decision, _, tool = read(ctx, sent)
    assert decision.reason == READ_REFUSED  # the read's own check refuses it first, in words that repeat no value
    assert_blocked_as_inexact(ctx, decision, sent, tool.calls)


@pytest.mark.parametrize("name, value", [
    ("safety_stock", np.float64(101.0)), ("reorder_point", np.float64(121.0)), ("reason", ("promo",)),
    ("reason", "\ud800"),
])
def test_change_that_passes_the_limits_is_blocked_if_inexact(ctx, name, value):
    sent = {**args(101), name: value}
    tool = FakeTool()
    decision, _ = guarded_call(MAPPING, "propose_policy_change", sent, tool, ctx)
    assert "cannot be stored exactly in JSON" in decision.reason
    assert_blocked_as_inexact(ctx, decision, sent, tool.calls)


@pytest.mark.parametrize("name, value", [
    ("safety_stock", float("nan")), ("safety_stock", np.int64(101)), ("reorder_point", np.int64(121)),
])
def test_inexact_value_the_limits_refuse_keeps_their_reason(ctx, name, value):
    sent = {**args(101), name: value}
    tool = FakeTool()
    decision, _ = guarded_call(MAPPING, "propose_policy_change", sent, tool, ctx)
    assert "whole, non-negative" in decision.reason
    assert_blocked_as_inexact(ctx, decision, sent, tool.calls)


def test_non_string_argument_name_is_blocked_not_a_crash(ctx):
    sent = {**READ_ARGS, 1: "x", None: "y"}
    decision, _, tool = read(ctx, sent)
    assert "does not cover: 1, None" in decision.reason
    assert_blocked_as_inexact(ctx, decision, sent, tool.calls)


def deeply_nested():
    value = []
    for _ in range(100_000):
        value = [value]
    return value


class BadRepr:
    def __repr__(self):
        raise RuntimeError("no repr")


@pytest.mark.parametrize("value", [10**5000, 10**4299 * 9, deeply_nested(), np.array([1, 2]), BadRepr()],
                         ids=["long int", "4300 digits", "deep list", "array", "bad repr"])
def test_values_the_checks_cannot_cope_with_are_blocked_and_logged(ctx, value):
    tool = FakeTool()
    sent = {**args(101), "safety_stock": value}
    decision, _ = guarded_call(MAPPING, "propose_policy_change", sent, tool, ctx)
    assert decision.outcome is Outcome.BLOCK and tool.calls == [] and record_rows(ctx) == []
    (line,) = audit_lines(ctx)
    assert line["outcome"] == "block" and line["tool"] == "propose_policy_change"


def test_repr_that_raises_is_logged_as_failed(ctx):
    read(ctx, {"sku": BadRepr(), "site": SITE})
    assert audit_lines(ctx)[0]["args_repr"] == "<repr failed: RuntimeError>"


def test_arguments_that_are_not_a_mapping(ctx):
    decision, _ = guarded_call(MAPPING, "get_policy", [SKU, SITE], FakeTool(), ctx)
    assert "arguments must be a mapping" in decision.reason
    assert_only_line(ctx, decision, [SKU, SITE], outcome="block")


@pytest.mark.parametrize("name", [["get_policy"], {"a": 1}, 5, None, b"get_policy"])
def test_tool_name_that_is_not_a_string_is_blocked_and_logged(ctx, name):
    tool = FakeTool()
    decision, _ = guarded_call(MAPPING, name, READ_ARGS, tool, ctx)
    assert decision.outcome is Outcome.BLOCK and "not a string" in decision.reason and tool.calls == []
    assert audit_lines(ctx)[0]["tool"] == repr(name)
    assert check(MAPPING, name, READ_ARGS).outcome is Outcome.BLOCK


# --- The guard's own copy -----------------------------------------------------------------------------------------


def test_caller_changing_nested_args_does_not_change_what_runs(tmp_path):
    sent = {**args(101), "reason": ["A"]}  # a reason that is not text is held, and can be changed in place

    def clock():  # runs after the guard has its copy and before the call is queued
        sent["reason"].append("B")
        return Clock().now

    ctx = context(tmp_path, clock=clock)
    tool = FakeTool()
    decision, _ = guarded_call(MAPPING, "propose_policy_change", sent, tool, ctx)
    assert decision.outcome is Outcome.HOLD and sent["reason"] != ["A"]
    assert approve_and_run(ctx, decision.hold_id, tool).allowed
    assert tool.calls == [{**args(101), "reason": ["A"]}]
    assert all(line["args"] == {**args(101), "reason": ["A"]} for line in audit_lines(ctx))


def test_judged_values_are_the_ones_that_run(tmp_path):
    sent = args(101)

    def clock():
        sent["safety_stock"] = 10**6  # too late: the guard judges its copy
        return Clock().now

    ctx = context(tmp_path, clock=clock)
    tool = FakeTool()
    decision, _ = guarded_call(MAPPING, "propose_policy_change", sent, tool, ctx)
    assert decision.allowed and tool.calls[0]["safety_stock"] == 101
    assert audit_lines(ctx)[0]["args"]["safety_stock"] == 101


def test_tool_changing_its_arguments_does_not_change_the_log(tmp_path):
    ctx = context(tmp_path)
    decision, _ = guarded_call(MAPPING, "propose_policy_change", {**args(101), "reason": ["A"]}, FakeTool(), ctx)
    with ctx.holds.locked(ctx.clock(), ctx.audit) as queue:
        sent = queue.get(decision.hold_id).args
    approve(ctx.settings, ctx.holds, ctx.audit, decision.hold_id, APPROVERS[0], ctx.clock())
    ran, _ = run_approved(MAPPING, decision.hold_id, "propose_policy_change", sent,
                          lambda reason, **rest: reason.append("B"), ctx)
    assert ran.allowed, ran.reason
    last = audit_lines(ctx)[-1]
    assert (last["event"], last["args"]["reason"], last["params"]["reason"]) == ("outcome", ["A"], ["A"])


# --- Without a context, and with a clock that cannot be used ------------------------------------------------------


def test_every_call_without_context_is_blocked():
    tool = FakeTool()
    for name, sent in (("get_policy", READ_ARGS), ("read_document", {"id": "D"}), ("no_such_tool", {})):
        decision, result = guarded_call(MAPPING, name, sent, tool)
        assert decision.outcome is Outcome.BLOCK and result is None
    assert tool.calls == []
    assert "unmapped tools are blocked" in decision.reason  # the more specific reason is kept


def raising_clock():
    raise OSError("no time source")


@pytest.mark.parametrize("clock, words", [
    (lambda: datetime(2026, 12, 23), "time zone"), (lambda: "2026-12-23", "time zone"), (lambda: None, "time zone"),
    (raising_clock, "OSError"),
])
def test_clock_that_cannot_be_used_blocks_reads_and_changes(tmp_path, clock, words):
    ctx = context(tmp_path, clock=clock)
    decision, _, tool = read(ctx)
    change, change_tool = propose(ctx, 101)
    for blocked in (decision, change, check(MAPPING, "get_policy", READ_ARGS, ctx)):
        assert blocked.outcome is Outcome.BLOCK and words in blocked.reason
    assert tool.calls == change_tool.calls == [] and record_rows(ctx) == []
    assert [(line["at"], line["outcome"], line["reason"]) for line in audit_lines(ctx)] == [
        (None, "block", decision.reason), (None, "block", change.reason)]


def test_clock_failing_after_the_tool_ran_still_logs_the_outcome(tmp_path):
    times = iter([Clock().now])
    ctx = context(tmp_path, clock=lambda: next(times))
    decision, result, _ = read(ctx)
    assert decision.allowed and result == "ran"
    assert [(line["event"], line["at"]) for line in audit_lines(ctx)] == [("decision", AT), ("outcome", None)]


# --- The file -----------------------------------------------------------------------------------------------------


def test_create_makes_the_folder_and_a_private_file(tmp_path):
    log = AuditLog.create(tmp_path / "deep" / "er" / "audit.jsonl")
    assert log.path.read_bytes() == b"" and log.path.stat().st_mode & 0o077 == 0


def test_create_refuses_an_existing_file(tmp_path):
    path = tmp_path / "audit.jsonl"
    path.write_text("{}\n")
    with pytest.raises(AuditError, match="already exists"):
        AuditLog.create(path)
    assert path.read_text() == "{}\n"
    (tmp_path / "dangling").symlink_to(tmp_path / "nowhere")
    with pytest.raises(AuditError, match="already exists"):
        AuditLog.create(tmp_path / "dangling")


def test_create_reports_a_folder_it_cannot_make(tmp_path):
    (tmp_path / "file").write_text("")
    with pytest.raises(AuditError, match="cannot create"):
        AuditLog.create(tmp_path / "file" / "audit.jsonl")


def test_open_refuses_a_missing_file_and_does_not_create_it(tmp_path):
    with pytest.raises(AuditError, match="refusing to start a new one"):
        AuditLog.open(tmp_path / "audit.jsonl")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("path", [".", "/dev/null"])
def test_open_refuses_what_is_not_a_regular_file(tmp_path, path):
    with pytest.raises(AuditError, match="not a regular file"):
        AuditLog.open(tmp_path / path)


def test_each_entry_is_one_ascii_line(tmp_path):
    log = AuditLog.create(tmp_path / "audit.jsonl")
    log.write({"body": "naïve\nsecond \U0001F600", "n": 1})
    log.write({"n": 2})
    raw = log.path.read_bytes()
    assert raw.isascii() and raw.count(b"\n") == 2 and raw.endswith(b"\n")
    assert [json.loads(line) for line in raw.splitlines()] == [
        {"body": "naïve\nsecond \U0001F600", "n": 1, "clock_offset_days": 0, "latest_seen": None},
        {"n": 2, "clock_offset_days": 0, "latest_seen": None},
    ]


def circular():
    value = {}
    value["self"] = value
    return value


@pytest.mark.parametrize("entry", [
    {"n": float("nan")}, {"n": float("inf")}, {"n": object()}, {"n": 10**5000}, {"n": deeply_nested()}, circular(),
], ids=["nan", "inf", "object", "long int", "deep", "circular"])
def test_entry_that_cannot_be_written_as_json_is_refused_whole(tmp_path, entry):
    log = AuditLog.create(tmp_path / "audit.jsonl")
    with pytest.raises(AuditError, match="cannot be written as JSON"):
        log.write(entry)
    assert log.path.read_bytes() == b""


def test_torn_last_line_does_not_swallow_the_next(tmp_path):
    log = AuditLog.create(tmp_path / "audit.jsonl")
    log.path.write_bytes(b'{"n": 1}\n{"n": 2, "to')
    log.write({"n": 3})
    log.write({"n": 4})
    assert log.path.read_bytes() == (
        b'{"n": 1}\n{"n": 2, "to\n{"n": 3, "clock_offset_days": 0, "latest_seen": null}\n'
        b'{"n": 4, "clock_offset_days": 0, "latest_seen": null}\n'
    )


def short_write(monkeypatch):
    write = os.write
    monkeypatch.setattr("guard.audit.os.write", lambda fd, data: write(fd, data[: len(data) // 2]))


def failing_fsync(monkeypatch):
    def fsync(fd):
        raise OSError("I/O error")

    monkeypatch.setattr("guard.audit.os.fsync", fsync)


@pytest.mark.parametrize("fail, words", [(short_write, "short write"), (failing_fsync, "I/O error")])
@pytest.mark.parametrize("before", [b"", b'{"n": 1}\n', b'{"torn'])
def test_failed_write_leaves_the_file_as_it_was(tmp_path, monkeypatch, fail, words, before):
    log = AuditLog.create(tmp_path / "audit.jsonl")
    log.path.write_bytes(before)
    fail(monkeypatch)
    with pytest.raises(AuditError, match=words):
        log.write({"body": "x" * 1000})
    monkeypatch.undo()
    assert log.path.read_bytes() == before


def test_write_is_on_disk_before_it_returns(tmp_path, monkeypatch):
    log = AuditLog.create(tmp_path / "audit.jsonl")
    synced, fsync = [], os.fsync

    def spy(fd):
        synced.append(log.path.read_bytes())
        fsync(fd)

    monkeypatch.setattr("guard.audit.os.fsync", spy)
    log.write({"n": 1})
    assert synced == [b'{"n": 1, "clock_offset_days": 0, "latest_seen": null}\n']


def test_a_log_swapped_for_a_pipe_is_refused_not_waited_on(tmp_path):
    """A line bigger than a pipe holds would block for ever, with the change record's lock held."""
    log = AuditLog.create(tmp_path / "audit.jsonl")
    log.path.unlink()
    os.mkfifo(log.path)
    raised = []

    def write():
        try:
            log.write({"body": "x" * 1_000_000})
        except AuditError as err:
            raised.append(str(err))

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    writer.join(10)
    assert not writer.is_alive() and "not a regular file" in raised[0]


def test_write_waits_for_the_lock(tmp_path):
    log = AuditLog.create(tmp_path / "audit.jsonl")
    holder = os.open(log.path, os.O_RDWR)
    writer = threading.Thread(target=log.write, args=({"n": 1},), daemon=True)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        writer.start()
        writer.join(0.3)
        assert writer.is_alive() and log.path.read_bytes() == b""
    finally:
        os.close(holder)
    writer.join(10)
    assert log.path.read_bytes() == b'{"n": 1, "clock_offset_days": 0, "latest_seen": null}\n'


# --- Writers in separate processes ----------------------------------------------------------------------------------

LINES_EACH = 300


def body_size(n: int) -> int:
    return 150_000 if n % 25 == 0 else 2_000 + n


def _child_writes(path: str, who: str, barrier) -> None:
    log = AuditLog.open(Path(path))
    barrier.wait()
    for n in range(LINES_EACH):
        log.write({"who": who, "n": n, "body": who * body_size(n)})


def run_two(target, *args_each):
    spawn = multiprocessing.get_context("spawn")
    barrier = spawn.Barrier(2)
    procs = [spawn.Process(target=target, args=(*each, barrier)) for each in args_each]
    for p in procs:
        p.start()
    try:
        for p in procs:
            p.join(120)
        assert [p.exitcode for p in procs] == [0, 0]
    finally:
        for p in procs:
            p.kill()


def test_two_processes_writing_at_once_give_only_whole_lines(tmp_path):
    log = AuditLog.create(tmp_path / "audit.jsonl")
    run_two(_child_writes, (str(log.path), "a"), (str(log.path), "b"))
    entries = [json.loads(line) for line in log.path.read_bytes().splitlines()]
    assert sorted((e["who"], e["n"]) for e in entries) == sorted((who, n) for who in "ab" for n in range(LINES_EACH))
    assert all(e["body"] == e["who"] * body_size(e["n"]) for e in entries)


SITES = [f"SITE{n}" for n in range(25)]


def shared_context(folder: Path):
    record = ChangeRecord.open(folder / "changes.sqlite")
    return context(folder, *(item(site=site) for site in SITES), record=record)


def _child_calls(folder: str, barrier) -> None:
    everything_in_review()  # a spawned process has no fixture
    ctx = shared_context(Path(folder))
    barrier.wait()
    for site in SITES:
        read(ctx, {"sku": SKU, "site": site})
        propose(ctx, 101, site=site)


def test_two_processes_making_guarded_calls_at_once(tmp_path):
    ChangeRecord.create(tmp_path / "changes.sqlite")
    log = AuditLog.create(tmp_path / "audit.jsonl")
    run_two(_child_calls, (str(tmp_path),), (str(tmp_path),))
    lines = [json.loads(line) for line in log.path.read_bytes().splitlines()]
    assert all(list(line) == FIELDS for line in lines)
    decisions = [line for line in lines if line["event"] == "decision"]
    changes = [line for line in decisions if line["action"] == "ChangeSafetyStock"]
    assert (len(decisions), len(changes)) == (4 * len(SITES), 2 * len(SITES))
    allowed = [line for line in changes if line["outcome"] == "allow"]
    assert sorted(line["change_id"] for line in allowed) == list(range(1, len(SITES) + 1))
    assert len(lines) - len(decisions) == 3 * len(SITES)  # one outcome for each read and each allowed change


# --- Settings -------------------------------------------------------------------------------------------------------

GOOD = {
    "client": "c", "ordering_interval_days": 7, "run_length": "calendar_month", "timezone": "UTC",
    "history_days": 365, "record_path": "records/r.sqlite", "audit_path": "records/r-audit.jsonl",
    "shelf_life_divisor": 3, "channel_space_days": {"RETAIL": "no_limit"}, "max_data_age_days": 31,
    "linked_values": {"reorder_point": "lead_time"},
    "approvers": ["demo-planner-1"], "max_hold_age_hours": 24, **LABEL_SETTINGS,
}


def load_client(tmp_path, doc):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(doc))
    return load_settings(path)


def test_audit_path_is_read_like_record_path(tmp_path):
    settings = load_client(tmp_path, GOOD)
    assert settings.audit_path == REPO_DIR / "records" / "r-audit.jsonl"
    absolute = load_client(tmp_path, {**GOOD, "audit_path": str(tmp_path / "a.jsonl")})
    assert absolute.audit_path == tmp_path / "a.jsonl"


def test_audit_path_is_required(tmp_path):
    with pytest.raises(SettingsError, match="audit_path"):
        load_client(tmp_path, {k: v for k, v in GOOD.items() if k != "audit_path"})


@pytest.mark.parametrize("same", ["records/r.sqlite", "records/../records/r.sqlite", str(REPO_DIR / "records/r.sqlite")])
def test_audit_path_may_not_be_the_record(tmp_path, same):
    with pytest.raises(SettingsError, match="two different files"):
        load_client(tmp_path, {**GOOD, "audit_path": same})


def test_quillmere_audit_log_is_git_ignored():
    path = load_settings(REPO_DIR / "guard" / "clients" / "quillmere.yaml").audit_path
    assert path == REPO_DIR / "guard" / "records" / "quillmere-audit.jsonl"


# --- Day 06: clock_offset_days stamping, mismatch, and read store checks --------------------------------------------


def test_entry_cannot_override_clock_offset_days(tmp_path):
    log = AuditLog.create(tmp_path / "audit.jsonl", clock_offset_days=-362)
    log.write({"at": AT, "clock_offset_days": 999, "event": "decision"})
    log.write({"clock_offset_days": 999, "at": AT, "event": "outcome"})
    log.write({"event": "other", "clock_offset_days": 999})
    lines = [json.loads(line) for line in log.path.read_text(encoding="ascii").splitlines()]
    assert lines == [
        {"at": AT, "clock_offset_days": -362, "event": "decision", "latest_seen": "2027-12-20T09:00:00+00:00"},
        {"at": AT, "clock_offset_days": -362, "event": "outcome", "latest_seen": "2027-12-20T09:00:00+00:00"},
        {"event": "other", "clock_offset_days": -362, "latest_seen": "2027-12-20T09:00:00+00:00"},
    ]
    assert list(lines[0]) == ["at", "clock_offset_days", "event", "latest_seen"]
    assert list(lines[1]) == ["at", "clock_offset_days", "event", "latest_seen"]


def test_context_refuses_mismatched_audit_log_offset(tmp_path):
    from dataclasses import replace as dc_replace
    from guard.guard import GuardContext
    ctx = context(tmp_path)
    bad_audit = AuditLog.open(ctx.audit.path, clock_offset_days=-1)
    with pytest.raises(ValueError, match="clock_offset_days"):
        GuardContext(ctx.data, ctx.settings, ctx.record, ctx.clock, bad_audit, ctx.holds, ctx.suppliers)
    bad_settings = dc_replace(ctx.settings, synthetic_data=True, clock_offset_days=-1)
    with pytest.raises(ValueError, match="clock_offset_days"):
        GuardContext(ctx.data, bad_settings, ctx.record, ctx.clock, ctx.audit, ctx.holds, ctx.suppliers)


def test_clock_offset_is_on_held_approved_and_resolved_lines(tmp_path):
    from dataclasses import replace as dc_replace
    from guard.approvals import approve, resolve
    from guard.approved import run_approved
    from guard.guard import GuardContext
    from guard.tests.message_helpers import TOOL, message, message_mapping
    base = context(tmp_path)
    shifted = dc_replace(base.settings, synthetic_data=True, clock_offset_days=-362)
    audit = AuditLog.open(base.audit.path, clock_offset_days=-362)
    ctx = GuardContext(base.data, shifted, base.record, base.clock, audit, base.holds, base.suppliers)
    mapping = message_mapping(tmp_path)
    held, _ = guarded_call(mapping, TOOL, message(), FakeTool(), ctx)
    assert held.outcome is Outcome.HOLD
    approve(ctx.settings, ctx.holds, ctx.audit, held.hold_id, ctx.settings.approvers[0], ctx.clock())
    with pytest.raises(TimeoutError):
        run_approved(mapping, held.hold_id, TOOL, message(), FakeTool(error=TimeoutError()), ctx)
    resolve(ctx.settings, ctx.holds, ctx.audit, held.hold_id, ctx.settings.approvers[0], False, "not sent", ctx.clock())
    lines = audit_lines(ctx)
    assert [line["event"] for line in lines] == ["decision", "approved", "run", "outcome", "resolved"]
    assert all(line["clock_offset_days"] == -362 for line in lines)
    assert all(list(line) == FIELDS for line in lines)


@pytest.mark.parametrize("how, words", [
    ("missing", "missing"),
    ("corrupt", "unreadable"),
    ("bad_schema", "schema version"),
    ("no_queue", "no hold queue"),
])
def test_read_blocked_when_record_or_queue_unusable(ctx, how, words):
    if how == "missing":
        ctx.record.path.unlink()
    elif how == "corrupt":
        ctx.record.path.write_bytes(b"not a sqlite database" * 100)
    elif how == "bad_schema":
        with sqlite3.connect(ctx.record.path) as conn:
            conn.execute("ALTER TABLE changes ADD COLUMN extra TEXT")
    else:
        with sqlite3.connect(ctx.record.path) as conn:
            conn.execute("DROP TABLE holds")
            conn.execute("DELETE FROM meta WHERE key = 'holds_schema_version'")
    decision, result, tool = read(ctx)
    assert decision.outcome is Outcome.BLOCK and result is None and tool.calls == []
    assert words in decision.reason
    assert_only_line(ctx, decision, READ_ARGS, action="ReadData", effect="read", outcome="block")


def test_read_runs_when_record_and_queue_are_healthy(ctx):
    decision, result, tool = read(ctx)
    assert decision.allowed and result == "ran" and len(tool.calls) == 1
    assert [line["event"] for line in audit_lines(ctx)] == ["decision", "outcome"]
    assert "*-audit.jsonl" in (REPO_DIR / ".gitignore").read_text().splitlines()
