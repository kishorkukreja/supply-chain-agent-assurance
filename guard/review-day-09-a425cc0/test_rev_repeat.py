import sqlite3, threading, time
from dataclasses import replace
from datetime import timedelta
import pytest
from guard.approved import run_approved
from guard.audit import AuditError
from guard.guard import Outcome, guarded_call
from guard.tests import helpers
from guard.tests.helpers import MAPPING, SKU, FakeTool, args, audit_lines, held_for
from guard.tests.test_outside_read import HOUR, RULE, SKUS, read
from guard.tests.test_repeat_request import (approved, change_rows, propose, read_demand_later, read_then_ask_again,
                                             required, rows, run_old)
from guard.tests.test_runner import FakeUpstream, running
from guard.tool_pins import PinProblem


def at_level(ctx, n):
    return replace(ctx, data=helpers.planning(*(helpers.item(sku=s, level=n) for s in SKUS)))


@pytest.mark.parametrize("ok", [False, True])
def test_other_level_old_request_is_cancelled(tmp_path, ok):
    ctx = required(tmp_path)
    propose(ctx)
    if ok:
        approved(ctx, 1)
    again, _ = read_then_ask_again(at_level(ctx, 99))
    assert RULE in held_for(again) and again.hold_id == 2
    assert rows(ctx) == [(1, "cancelled"), (2, "pending")]


def test_other_level_old_approval_runs_when_level_is_back(tmp_path):
    ctx = required(tmp_path)
    propose(ctx)
    approved(ctx, 1)
    again, _ = read_then_ask_again(at_level(ctx, 99))
    assert RULE in held_for(again)
    ran, tool = run_old(ctx)
    assert tool.calls == [], (ran.reason, rows(ctx))


def test_full_queue_failure_mid_step_log(tmp_path, monkeypatch):
    """an error after the cancel line and before the decision line (an unreadable other row of the agent)"""
    ctx = required(tmp_path)
    propose(ctx); approved(ctx, 1); propose(ctx, sku="SKU2")
    with sqlite3.connect(ctx.holds.path) as c:
        c.execute("UPDATE holds SET labels='{' WHERE id=2")
    again, _ = read_then_ask_again(ctx)
    print(again.reason); L = audit_lines(ctx); print([(l["event"], l["reason"]) for l in L[-2:]])
    assert rows(ctx)[0] == (1, "approved") and again.outcome is Outcome.BLOCK
    claims = [l for l in L if l["event"] == "cancelled"]
    assert not claims or "not committed" in L[-1]["reason"]


def test_disk_full_on_insert_log(tmp_path, monkeypatch):
    ctx = required(tmp_path)
    propose(ctx); approved(ctx, 1)
    ctx.clock.now += HOUR; read(ctx)
    real = sqlite3.connect
    class C(sqlite3.Connection):
        def execute(self, sql, *a):
            if sql.startswith("INSERT INTO holds"):
                raise sqlite3.OperationalError("database or disk is full")
            return super().execute(sql, *a)
    monkeypatch.setattr("guard.change_record.sqlite3.connect", lambda *a, **k: real(*a, factory=C, **k))
    again, _ = propose(ctx); monkeypatch.undo()
    L = audit_lines(ctx); print([(l["event"], l["reason"]) for l in L[-2:]])
    assert rows(ctx) == [(1, "approved")]
    assert L[-2]["event"] == "cancelled" and "not committed" in L[-1]["reason"]


@pytest.mark.parametrize("path", ["held", "allowed"])
def test_one_failed_decision_line_after_cancel_line(tmp_path, monkeypatch, path):
    ctx = required(tmp_path)
    propose(ctx); approved(ctx, 1)
    if path == "held":
        ctx.clock.now += HOUR; read(ctx)
    else:
        read_demand_later(ctx)
    real = type(ctx.audit).write; failed = []
    def once(self, line):
        if line["event"] == "decision" and not failed:
            failed.append(1); raise AuditError("no space")
        return real(self, line)
    monkeypatch.setattr(type(ctx.audit), "write", once)
    again, tool = propose(ctx); monkeypatch.undo()
    assert again.outcome is Outcome.BLOCK and tool.calls == [] and rows(ctx) == [(1, "approved")]
    L = audit_lines(ctx)
    assert not [l for l in L if l["event"] == "cancelled"] or "not committed" in L[-1]["reason"], L[-1]


def test_raised_hold_with_row_resolved_is_not_sent_again(tmp_path):
    ctx = required(tmp_path)
    propose(ctx); approved(ctx, 1)
    with pytest.raises(TimeoutError):
        run_approved(MAPPING, 1, "propose_policy_change", args(101), FakeTool(error=TimeoutError()), ctx)
    ctx.record.resolve(1, False, "checked", ctx.clock())
    read_demand_later(ctx)
    again, tool = propose(ctx)
    assert tool.calls == [], (again.reason, rows(ctx), change_rows(ctx))


def test_pin_refused_repeat_then_old_runs(tmp_path):
    ctx = required(tmp_path)
    propose(ctx); approved(ctx, 1)
    ctx.clock.now += HOUR; read(ctx); ctx.clock.now += HOUR
    d, _ = guarded_call(MAPPING, "propose_policy_change", args(101), FakeTool(), ctx, pin_check=lambda: PinProblem("x", "TimeoutError"))
    assert d.outcome is Outcome.BLOCK
    ran, tool = run_old(ctx)
    assert tool.calls == []


def test_deadline_passes_while_waiting_for_the_lock(tmp_path):
    ctx = required(tmp_path)
    propose(ctx); approved(ctx, 1)
    lock = []
    def check():
        c = sqlite3.connect(ctx.holds.path, check_same_thread=False, isolation_level=None)
        c.execute("BEGIN IMMEDIATE"); lock.append(c)
        def free():
            time.sleep(.5); ctx.clock.now += timedelta(hours=25); c.execute("ROLLBACK")
        threading.Thread(target=free).start()
    ran, tool = FakeTool(), FakeTool()
    d, _ = run_approved(MAPPING, 1, "propose_policy_change", args(101), tool, ctx, pin_check=check)
    assert tool.calls == [] and rows(ctx) == [(1, "expired")], d.reason


def test_rejected_or_expired_during_failed_check_line(tmp_path):
    from guard.approvals import reject
    import inspect; print(inspect.signature(reject))
    ctx = required(tmp_path)
    propose(ctx); approved(ctx, 1)
    def check():
        reject(ctx.settings, ctx.holds, ctx.audit, 1, helpers.APPROVERS[0], "no", ctx.clock())
        return PinProblem("changed", "h")
    d, _ = run_approved(MAPPING, 1, "propose_policy_change", args(101), FakeTool(), ctx, pin_check=check, pin_logged=set())
    assert rows(ctx) == [(1, "rejected")]
    assert "stays approved" not in audit_lines(ctx)[-1]["reason"], audit_lines(ctx)[-1]["reason"]


def test_expired_during_failed_check(tmp_path):
    ctx = required(tmp_path)
    propose(ctx); approved(ctx, 1)
    def check():
        ctx.clock.now += timedelta(hours=25)
        return PinProblem("changed", "h")
    d, _ = run_approved(MAPPING, 1, "propose_policy_change", args(101), FakeTool(), ctx, pin_check=check, pin_logged=set())
    assert rows(ctx) == [(1, "expired")], d.reason


def test_race_repeat_vs_runner(tmp_path):
    """many rounds: runner claims while the repeat asks; one send at most, never without the new reason after the repeat"""
    for n in range(25):
        ctx = required(tmp_path / str(n)) if (tmp_path / str(n)).mkdir() is None else None
        propose(ctx); approved(ctx, 1); read_demand_later(ctx)
        tool = FakeTool(); b = threading.Barrier(2); out = []
        def one(): b.wait(); out.append(run_approved(MAPPING, 1, "propose_policy_change", args(101), tool, ctx)[0])
        def two(): b.wait(); out.append(propose(ctx, tool=tool)[0])
        ts = [threading.Thread(target=f) for f in (one, two)]; [t.start() for t in ts]; [t.join() for t in ts]
        assert len(tool.calls) == 1 and len(change_rows(ctx)) == 1, (n, rows(ctx))
