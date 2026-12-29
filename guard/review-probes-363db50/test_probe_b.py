"""Adversarial probes, reviewer B. test_break_* assert the contract and are expected to fail; test_ok_* should pass."""
import sqlite3, threading
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from guard.approved import run_approved
from guard.audit import AuditLog
from guard.guard import Outcome
from guard.holds import HoldQueue
from guard.tests import proxy_helpers
from guard.tests.helpers import MAPPING, UTC, Clock, FakeTool, context, held_for, propose
from guard.tests.quillmere_world import open_world
from guard.tests.test_label_holds import approved, changes, flat, hold_of, held, holds, run, with_cutoffs, with_data

SK = [f"SKU{n}" for n in range(1, 8)]


def fleet(tmp_path, cost, level=80, **kw):
    return context(tmp_path, *(flat(level, cost=cost, sku=s) for s in SK), **kw)


def big_cut(ctx, sku="SKU1"):
    """19,200 of stock value, approved by a person, at Quillmere's real cut-offs."""
    i = held(ctx, 0, sku); approved(ctx, i); assert run(ctx, i)[0].allowed


def seen_total(ctx, hold_id):
    return next(l["numbers"]["run_cut_value_with_this"] for l in hold_of(ctx, hold_id).labels if l["name"] == "run_cut_total")


# F1
def test_break_approval_runs_at_a_total_nobody_saw(tmp_path):
    ctx = fleet(tmp_path, 250.0)
    first = held(ctx, 0, "SKU1"); approved(ctx, first); assert run(ctx, first)[0].allowed  # 20,000
    ids = [held(ctx, 0, s) for s in SK[1:]]
    seen = {seen_total(ctx, i) for i in ids}
    assert seen == {40000.0}
    for i in ids:
        approved(ctx, i)
    ran = [run(ctx, i)[0] for i in ids]
    over = [d.measures["run_cut_value_with_this"] for d in ran if d.allowed and d.measures["run_cut_value_with_this"] > 40000]
    assert over == [], f"every approver saw a total of 40000.0; cuts ran at totals {over}"


# F2
def test_break_approval_runs_at_a_value_nobody_saw_after_a_refresh(tmp_path):
    ctx = fleet(tmp_path, 20.0)
    i = held(ctx, 0); approved(ctx, i)
    assert hold_of(ctx, i).value_moved == 1600.0
    ctx = with_data(ctx, *(flat(80, cost=249.0, sku=s) for s in SK))
    decision, tool = run(ctx, i)
    assert tool.calls == [], f"approved at 1600.0, ran at {decision.measures['value_moved']}"


# F3
def test_break_a_lower_unit_cost_shrinks_cuts_already_made(tmp_path):
    ctx = fleet(tmp_path, 240.0)
    big_cut(ctx)
    ctx = with_data(ctx, *(flat(80, cost=120.0 if s == "SKU1" else 240.0, sku=s) for s in SK))
    decision, tool = propose(ctx, 76, "SKU2")  # 960: 20,160 at the costs in force when each ran
    assert decision.outcome is Outcome.HOLD, (f"19200 was cut, then 960 more ran: guard counts "
                                              f"{decision.measures['run_cut_value_with_this']}")


# F4
def shifted(ctx, real_now, offset):
    s = replace(ctx.settings, synthetic_data=True, clock_offset_days=offset)
    return replace(ctx, settings=s, clock=Clock(real_now + timedelta(days=offset)),
                   audit=AuditLog.open(s.audit_path, clock_offset_days=offset))


def test_break_editing_the_clock_offset_ends_the_seven_days(tmp_path):
    real = datetime(2027, 12, 24, 9, tzinfo=UTC)
    base = fleet(tmp_path, 1.0)
    ctx = shifted(base, real, -362)  # the guard reads 27 December 2026
    assert propose(ctx, 70)[0].allowed
    ctx = shifted(base, real + timedelta(minutes=5), -355)  # 3 January 2027
    decision, tool = propose(ctx, 60)
    assert decision.outcome is Outcome.HOLD, f"5 real minutes after the last change: {decision.outcome.value}"


def test_break_editing_the_clock_offset_restarts_the_total(tmp_path):
    real = datetime(2027, 12, 24, 9, tzinfo=UTC)
    base = fleet(tmp_path, 240.0)
    big_cut(shifted(base, real, -362))
    d, tool = propose(shifted(base, real + timedelta(minutes=5), -355), 76, "SKU2")
    assert d.outcome is Outcome.HOLD, f"20160 cut in 5 real minutes; counted {d.measures['run_cut_value_with_this']}"


# F5
def test_break_an_identical_call_runs_past_its_own_waiting_request(tmp_path):
    items = [{"sku": s} for s in SK[:3]]
    with open_world(tmp_path, items=items, max_waiting_holds=2) as w:
        ids = []
        for s in SK[:2]:
            r = w.change(101, sku=s)  # demand not read yet
            assert proxy_helpers.status(r) == "held"
            ids.append(r.meta["supply-chain-guard/hold_id"])
            w.read_demand(sku=s)
        again = [proxy_helpers.status(w.change(101, sku=s)) for s in SK[:2]]
        third = proxy_helpers.status(w.change(101, sku="SKU3"))
        assert (again, len(w.sent()), third) == (["held", "held"], 0, "blocked"), (
            f"identical calls: {again}, sent {len(w.sent())}; requests {[w.hold(i).status for i in ids]}; next request: {third}")


# F6
@pytest.mark.parametrize("bad", ["2026-1", "", "????-??"])
def test_break_a_damaged_run_is_left_out_of_the_total(tmp_path, bad):
    ctx = fleet(tmp_path, 240.0)
    big_cut(ctx)
    with sqlite3.connect(ctx.record.path) as c:
        c.execute("UPDATE changes SET run_id = ?", (bad,))
    d, _ = propose(ctx, 76, "SKU2")
    assert d.outcome is not Outcome.ALLOW, f"ran; total counted {d.measures['run_cut_value_with_this']}"


# --- held up
def test_ok_parallel_cuts_cannot_pass_the_total(tmp_path):
    ctx = with_cutoffs(fleet(tmp_path, 1.0), run_cut_value=150)
    start, out = threading.Barrier(7), []
    def go(s):
        start.wait(); out.append(propose(ctx, 20, s)[0].outcome)
    ts = [threading.Thread(target=go, args=(s,)) for s in SK]
    [t.start() for t in ts]; [t.join(60) for t in ts]
    assert out.count(Outcome.ALLOW) == 2 and out.count(Outcome.HOLD) == 5


def test_ok_parallel_runs_of_one_approval(tmp_path):
    ctx = fleet(tmp_path, 20.0); i = held(ctx, 0); approved(ctx, i); tool = FakeTool()
    sent, start = hold_of(ctx, i).args, threading.Barrier(5)
    def go():
        start.wait(); run_approved(MAPPING, i, "propose_policy_change", sent, tool, ctx)
    ts = [threading.Thread(target=go) for _ in range(5)]
    [t.start() for t in ts]; [t.join(60) for t in ts]
    assert len(tool.calls) == 1


def test_ok_new_total_label_after_approval_cancels(tmp_path):
    ctx = fleet(tmp_path, 125.0)
    ids = [held(ctx, 0, s) for s in SK[:3]]  # 10,000 each, none shows run_cut_total
    [approved(ctx, i) for i in ids]
    assert [run(ctx, i)[0].allowed for i in ids] == [True, True, False]


def test_ok_raised_change_resolved_late_counts_for_both(tmp_path):
    ctx = with_cutoffs(fleet(tmp_path, 240.0, clock=Clock(datetime(2026, 12, 30, 9, tzinfo=UTC))), move_value=10**9)
    with pytest.raises(OSError):
        propose(ctx, 0, "SKU1", tool=FakeTool(OSError()))
    assert held_for(propose(ctx, 0, "SKU2")[0]) == ["run_cut_total"]
    ctx.clock.now += timedelta(days=4)
    assert propose(ctx, 5, "SKU1")[0].outcome is Outcome.BLOCK
    ctx.record.resolve(1, True, "checked", ctx.clock())
    assert "changed_recently" in held_for(propose(ctx, 5, "SKU1")[0])


def test_ok_clock_read_before_the_month_end_and_judged_after(tmp_path):
    late = datetime(2027, 1, 1, 0, 0, 1, tzinfo=UTC)
    ctx = fleet(tmp_path, 1.0, clock=Clock(late))
    assert propose(ctx, 70)[0].allowed
    ctx.clock.now = late - timedelta(seconds=2)  # a call that read the clock first and waited for the lock
    assert held_for(propose(ctx, 60)[0]) == ["changed_recently"]


@pytest.mark.parametrize("sql", ["DELETE FROM meta", "DROP TABLE holds", "DROP TABLE changes",
    "UPDATE changes SET started_at='x'", "UPDATE changes SET started_at='2026-12-23T09:00:00'",
    "UPDATE changes SET new_value='a'", "UPDATE changes SET old_value=-1"])
def test_ok_damage_blocks(tmp_path, sql):
    ctx = fleet(tmp_path, 1.0); assert propose(ctx, 70)[0].allowed
    ctx.clock.now += timedelta(days=9)
    with sqlite3.connect(ctx.record.path) as c:
        c.execute(sql)
    d, tool = propose(ctx, 60)
    assert d.outcome is Outcome.BLOCK and tool.calls == []


def test_ok_missing_file_blocks_and_is_not_recreated(tmp_path):
    ctx = fleet(tmp_path, 1.0); ctx.record.path.unlink()
    d, tool = propose(ctx, 70)
    assert d.outcome is Outcome.BLOCK and tool.calls == [] and not ctx.record.path.exists()


def test_ok_outside_level_change_and_second_hold_same_item(tmp_path):
    ctx = fleet(tmp_path, 20.0)
    a, b = held(ctx, 0), held(ctx, 5)
    approved(ctx, a); approved(ctx, b)
    assert run(ctx, a)[0].allowed and not run(ctx, b)[0].allowed


def test_ok_control_the_same_second_cut_waits_without_the_fault(tmp_path):
    ctx = fleet(tmp_path, 240.0); big_cut(ctx)
    assert held_for(propose(ctx, 76, "SKU2")[0]) == ["run_cut_total"]
