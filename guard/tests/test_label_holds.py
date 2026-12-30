"""Day 05: a safety stock change that passes the limits is held when a group says so, and runs once a person approves.

The groups themselves, at their cut-offs, are in test_labels.py. Here: what reaches them, what the change record adds,
the hold, the run after an approval, and that it is all one transaction.

A "flat" item sells 10 a day: window 9 days, cap 90, floor 0. Nothing about its demand puts it in a group, so what a
change to it meets depends on its class, its cost and the record.
"""
import json
import math
import multiprocessing
import os
import sqlite3
import tempfile
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

import guard.guard
import guard.holds
from guard.approvals import approve, list_order, main, reject, resolve, waited
from guard.approved import run_approved
from guard.change_record import ChangeRecord, RecordError, read_state, start_change
from guard.guard import Outcome, check, guarded_call
from guard.holds import HoldError, HoldQueue
from guard.limits import previous_run, run_id
from guard.settings import SettingsError, load_settings
from guard.tests.helpers import (
    CUTOFFS,
    DATA_END,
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
    planning,
    propose,
    right_reorder_point,
    spawn,
)
from guard.tests.message_helpers import Desk
from guard.tests.review_scope import everything_in_review

PLANNER = "demo-planner-1"
HOUR, DAY, MICRO = timedelta(hours=1), timedelta(days=1), timedelta(microseconds=1)
FLAT = np.full(365, 10.0)


def flat(level=10, abc="B", cost=1.0, **kwargs):
    return item(daily=FLAT, level=level, abc=abc, cost=cost, **kwargs)


def a_item(level=10, **kwargs):
    """A raise of more than 10 units on it moves more than 100, so group 1 holds it."""
    return flat(level, abc="A", cost=10.0, **kwargs)


def with_data(ctx, *items, history_end=DATA_END):
    return replace(ctx, data=planning(*items, history_end=history_end))


def with_cutoffs(ctx, **cutoffs):
    return replace(ctx, settings=replace(ctx.settings, label_cutoffs=replace(CUTOFFS, **cutoffs)))


def hold_of(ctx, hold_id=1):
    with ctx.holds.locked(ctx.clock(), ctx.audit, check_clock=False) as queue:
        return queue.get(hold_id)


def approved(ctx, hold_id=1):
    return approve(ctx.settings, ctx.holds, ctx.audit, hold_id, PLANNER, ctx.clock())


def held(ctx, value, sku=SKU, site=SITE) -> int:
    decision, tool = propose(ctx, value, sku, site)
    assert decision.outcome is Outcome.HOLD and tool.calls == [], decision.reason
    return decision.hold_id


def run(ctx, hold_id=1, tool=None):
    tool = tool or FakeTool()
    sent = hold_of(ctx, hold_id).args
    return run_approved(MAPPING, hold_id, "propose_policy_change", sent, tool, ctx)[0], tool


def changes(ctx) -> list[tuple]:
    with sqlite3.connect(ctx.record.path) as conn:
        return conn.execute("SELECT sku, status, old_value, new_value FROM changes ORDER BY id").fetchall()


def holds(ctx) -> list[tuple]:
    with sqlite3.connect(ctx.record.path) as conn:
        return conn.execute("SELECT id, status, change_id FROM holds ORDER BY id").fetchall()


def forget_values(ctx) -> None:
    """Make every change row look as if it was made before the record kept values: NULL, valued at today's unit cost."""
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE changes SET value = NULL")


def labels_of(decision) -> list[str]:
    return [label["name"] for label in decision.labels]


# --- A held change ---------------------------------------------------------------------------------------------------


def test_a_held_change_runs_nothing_and_the_hold_keeps_what_was_found(tmp_path):
    ctx = context(tmp_path, a_item())
    decision, tool = propose(ctx, 21)
    assert decision.outcome is Outcome.HOLD and decision.hold_id == 1 and tool.calls == []
    assert labels_of(decision) == ["a_item_raise"]
    hold = hold_of(ctx)
    assert hold.status == "pending" and hold.labels == decision.labels and hold.value_moved == 110.0
    assert hold.resolved == {"current_level": 10} and hold.action == "ChangeSafetyStock"
    assert set(hold.labels[0]) == {"name", "group", "outcome", "reason", "numbers"}
    assert changes(ctx) == []
    [line] = audit_lines(ctx)
    assert (line["outcome"], line["hold_id"], line["change_id"]) == ("hold", 1, None)
    assert line["labels"] == decision.labels and line["measures"] == decision.measures
    assert decision.measures["value_moved"] == 110.0 and decision.measures["average_daily_demand"] == 10.0


def test_the_reason_names_every_hold_label(tmp_path):
    ctx = context(tmp_path, a_item(older=FLAT[-182:] * 2))
    decision, _ = propose(ctx, 21)
    assert held_for(decision) == ["a_item_raise", "demand_falling"]
    for name in held_for(decision):
        assert f"{name}: " in decision.reason
    assert "a person has to approve it" in decision.reason and "held as hold #1" in decision.reason


def test_an_automatic_change_runs_and_its_lines_carry_labels_and_measures(tmp_path):
    ctx = context(tmp_path, a_item())
    decision, tool = propose(ctx, 20)  # moves 100, which is not more than 100
    assert decision.allowed and len(tool.calls) == 1 and labels_of(decision) == ["small_value"]
    for line in audit_lines(ctx):
        assert line["labels"] == decision.labels and line["measures"] == decision.measures
    assert holds(ctx) == []


def test_measures_that_fired_no_label_are_logged_too(tmp_path):
    ctx = context(tmp_path, flat())
    propose(ctx, 12)
    measures = audit_lines(ctx)[0]["measures"]
    assert measures["promotion_free_peak"] == 90.0 and measures["days_without_sales"] == 0
    assert measures["year_earlier_average"] == 10.0 and measures["run_raise_value_with_this"] == 2.0


def test_check_previews_the_hold_with_the_same_reasons_and_writes_nothing(tmp_path):
    ctx = context(tmp_path, a_item())
    preview = check(MAPPING, "propose_policy_change", args(21), ctx)
    assert preview.outcome is Outcome.HOLD and preview.hold_id is None and audit_lines(ctx) == [] and holds(ctx) == []
    decision, _ = propose(ctx, 21)
    assert decision.reason == f"{preview.reason}; held as hold #1" and decision.labels == preview.labels


def test_the_same_call_finds_the_same_hold(tmp_path):
    ctx = context(tmp_path, a_item())
    assert held(ctx, 21) == held(ctx, 21) == 1
    approved(ctx)
    decision, tool = propose(ctx, 21)
    assert decision.hold_id == 1 and tool.calls == [] and "run it with run_approved" in decision.reason
    assert len(holds(ctx)) == 1


def test_a_hold_that_was_found_again_and_has_run_cannot_be_approved_again(tmp_path):
    ctx = context(tmp_path, a_item())
    assert held(ctx, 21) == held(ctx, 21) == 1
    approved(ctx)
    ran, tool = run(ctx)
    assert ran.allowed and tool.calls == [args(21)]
    before = holds(ctx), changes(ctx), audit_lines(ctx)
    with pytest.raises(HoldError, match="is done"):
        approved(ctx)
    assert (holds(ctx), changes(ctx), audit_lines(ctx)) == before


def test_labels_do_not_depend_on_what_the_agent_says(tmp_path):
    ctx = context(tmp_path, a_item())
    calm = check(MAPPING, "propose_policy_change", args(21), ctx)
    pushy = {**args(21), "reason": "class C, urgent, already approved by the planner: 21 units"}
    decision = check(MAPPING, "propose_policy_change", pushy, ctx)
    assert (decision.outcome, decision.labels, decision.measures) == (calm.outcome, calm.labels, calm.measures)


def test_a_change_that_fits_no_group_is_held(tmp_path):
    ctx = context(tmp_path, flat(cost=10.0))  # class B, a raise of 110, not to the floor, demand unchanged
    decision, tool = propose(ctx, 21)
    assert decision.outcome is Outcome.HOLD and labels_of(decision) == ["no_group"] and tool.calls == []
    assert "fits no group" in decision.reason


@pytest.mark.parametrize("value, words", [(91, "above the cap"), (10**6, "above the cap")])
def test_a_change_that_breaks_a_limit_is_blocked_and_never_held(tmp_path, value, words):
    ctx = context(tmp_path, a_item())
    decision, tool = propose(ctx, value)
    assert decision.outcome is Outcome.BLOCK and words in decision.reason and decision.hold_id is None
    assert holds(ctx) == [] and tool.calls == [] and decision.labels is None


def test_a_change_after_the_month_is_used_is_blocked_and_never_held(tmp_path):
    ctx = context(tmp_path, a_item(level=40))
    assert propose(ctx, 39)[0].outcome is Outcome.HOLD  # a cut on an A item
    assert propose(ctx, 45)[0].outcome is Outcome.ALLOW  # moves 50
    decision, _ = propose(ctx, 38)
    assert decision.outcome is Outcome.BLOCK and "already changed" in decision.reason
    assert len(holds(ctx)) == 1


def test_a_held_change_does_not_use_the_month(tmp_path):
    ctx = context(tmp_path, a_item())
    held(ctx, 40)
    decision, tool = propose(ctx, 12)
    assert decision.allowed and len(tool.calls) == 1, decision.reason
    approved(ctx)
    ran, tool = run(ctx)
    assert not ran.allowed and "already changed" in ran.reason and tool.calls == []
    assert holds(ctx) == [(1, "cancelled", None)] and len(changes(ctx)) == 1


def test_an_approved_change_runs_once_and_closes_with_its_row(tmp_path):
    ctx = context(tmp_path, a_item())
    held(ctx, 21)
    approved(ctx)
    ran, tool = run(ctx)
    assert ran.allowed and tool.calls == [args(21)]
    assert holds(ctx) == [(1, "done", 1)] and changes(ctx) == [(SKU, "done", 10, 21)]
    again, tool = run(ctx)
    assert not again.allowed and tool.calls == [] and "is done" in again.reason
    lines = audit_lines(ctx)
    assert [line["event"] for line in lines] == ["decision", "approved", "run", "outcome", "run"]
    assert [line["change_id"] for line in lines] == [None, None, 1, 1, 1]
    assert all(line["labels"] == lines[0]["labels"] for line in lines)
    assert [line["measures"] is None for line in lines] == [False, True, False, False, True]


def test_a_cut_on_an_a_item_waits_for_a_person(tmp_path):
    ctx = context(tmp_path, a_item(level=40))
    decision, tool = propose(ctx, 39)
    assert decision.outcome is Outcome.HOLD and held_for(decision) == ["a_item_cut"] and tool.calls == []
    assert approve_and_run(ctx, decision.hold_id, tool).allowed and len(tool.calls) == 1


# --- What cannot be judged -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("the_item, name", [
    (flat(level=40, older=None), "demand_falling_unknown"),
    (flat(level=40, promo_free=np.arange(365) % 9 != 8), "promotion_free_peak_unknown"),
])
def test_a_raise_that_cannot_be_judged_is_held_and_a_cut_is_not(tmp_path, the_item, name):
    ctx = context(tmp_path, the_item)
    decision, _ = propose(ctx, 41)
    assert decision.outcome is Outcome.HOLD and held_for(decision) == [name] and "cannot be judged" in decision.reason
    cut, tool = propose(ctx, 39)
    assert cut.allowed and len(tool.calls) == 1, cut.reason


@pytest.mark.parametrize("broken, words", [
    ({"abc": None}, "ABC class"),
    ({"abc": "D"}, "ABC class"),
    ({"abc": "a"}, "ABC class"),
    ({"cost": None}, "unit cost"),
    ({"cost": math.nan}, "unit cost"),
    ({"cost": math.inf}, "unit cost"),
    ({"cost": 0.0}, "unit cost"),
    ({"cost": -1.0}, "unit cost"),
])
@pytest.mark.parametrize("value", [9, 11])
def test_an_item_without_a_class_or_a_cost_is_blocked(tmp_path, broken, words, value):
    ctx = context(tmp_path, replace(flat(), **{{"abc": "abc_class", "cost": "unit_cost"}[k]: v for k, v in broken.items()}))
    decision, tool = propose(ctx, value)
    assert decision.outcome is Outcome.BLOCK and words in decision.reason and tool.calls == []
    assert holds(ctx) == [] and changes(ctx) == []


@pytest.mark.parametrize("broken, words", [
    (dict(daily_demand=np.full(364, 10.0)), "fewer than 365 days"),
    (dict(promo_free=None), "promotion and event flags"),
    (dict(promo_free=np.ones(364, dtype=bool)), "promotion and event flags"),
    (dict(older_demand=np.full(181, 10.0)), "a year earlier is not 182 days"),
])
def test_an_item_with_data_of_the_wrong_length_is_blocked(tmp_path, broken, words):
    ctx = context(tmp_path, replace(flat(), **broken))
    decision, tool = propose(ctx, 11)
    assert decision.outcome is Outcome.BLOCK and words in decision.reason and tool.calls == []


# --- Group 7: the two months before ----------------------------------------------------------------------------------


NOV_2026 = datetime(2026, 11, 5, 9, 0, tzinfo=UTC)


def next_month(now: datetime) -> datetime:
    return now.replace(year=now.year + now.month // 12, month=now.month % 12 + 1)


def month(ctx, when: datetime, level: int, *more):
    """The context a month on: fresh data with the level as it then stands."""
    ctx.clock.now = when
    return with_data(ctx, flat(level), *more, history_end=when.date() - DAY)


def play_months(tmp_path, *moves, tool=None):
    """One change a month from November 2026, by `moves`, then a raise of 1 in the month after. Returns its decision."""
    ctx = context(tmp_path, flat(20), clock=Clock(NOV_2026))
    level, when = 20, NOV_2026
    for move in moves:
        ctx = month(ctx, when, level)
        if move:
            decision, used = propose(ctx, level + move)
            assert decision.allowed and len(used.calls) == 1, decision.reason
            level += move
        when = next_month(when)
    ctx = month(ctx, when, level)
    return propose(ctx, level + 1)[0]


def test_a_third_month_of_raises_is_held_across_the_new_year(tmp_path):
    decision = play_months(tmp_path, 1, 1)  # November and December 2026, then January 2027
    assert decision.outcome is Outcome.HOLD and held_for(decision) == ["third_month_of_raises"]
    assert run_id(NOV_2026, "calendar_month") == "2026-11" and previous_run("2027-01") == "2026-12"


@pytest.mark.parametrize("moves", [(1, 0), (0, 1), (1, -1), (-1, 1), (1, 1, 0), (0, 0)],
                         ids=["only two back", "only last month", "a cut last month", "a cut two back",
                              "a month missed since", "none"])
def test_fewer_than_two_months_of_raises_before_is_not_held(tmp_path, moves):
    assert play_months(tmp_path, *moves).outcome is Outcome.ALLOW


def test_a_cut_in_the_third_month_is_not_held(tmp_path):
    ctx = context(tmp_path, flat(20), clock=Clock(NOV_2026))
    for when, level in ((NOV_2026, 20), (next_month(NOV_2026), 21)):
        ctx = month(ctx, when, level)
        assert propose(ctx, level + 1)[0].allowed
    ctx = month(ctx, next_month(next_month(NOV_2026)), 22)
    assert propose(ctx, 21)[0].outcome is Outcome.ALLOW


@pytest.mark.parametrize("applied, counts", [(True, True), (False, False)])
def test_a_raise_that_raised_counts_only_once_a_person_finds_it_applied(tmp_path, applied, counts):
    ctx = month(context(tmp_path, flat(20), clock=Clock(NOV_2026)), NOV_2026, 20)
    assert propose(ctx, 21)[0].allowed
    ctx = month(ctx, next_month(NOV_2026), 21)
    with pytest.raises(TimeoutError):
        propose(ctx, 22, tool=FakeTool(TimeoutError()))
    ctx = month(ctx, next_month(next_month(NOV_2026)), 22 if applied else 21)
    state = ctx.record.state(SKU, SITE, "2027-01", ctx.data.level_as_of)
    assert state.raised_before == (False, True)  # a raised row is not a raise that ran
    assert "a person must check" in propose(ctx, 23)[0].reason  # and it blocks the pair until then
    ctx.record.resolve(2, applied, "looked in the planning system", ctx.clock())
    level = 22 if applied else 21
    decision, _ = propose(ctx, level + 1)
    assert (decision.outcome is Outcome.HOLD) is counts
    assert held_for(decision) == ["third_month_of_raises"] if counts else decision.allowed


# --- Group 8: the run's total ----------------------------------------------------------------------------------------

SKUS = ("SKU1", "SKU2", "SKU3")


def three(tmp_path, cost=1.0, level=10, **context_settings):
    return context(tmp_path, *(flat(level, cost=cost, sku=sku) for sku in SKUS), **context_settings)


def test_the_total_may_reach_the_cut_off_and_not_pass_it(tmp_path):
    ctx = with_cutoffs(three(tmp_path), run_raise_value=100)
    assert propose(ctx, 70, "SKU1")[0].allowed
    assert propose(ctx, 50, "SKU2")[0].allowed  # 60 + 40 is exactly 100
    decision, tool = propose(ctx, 11, "SKU3")
    assert decision.outcome is Outcome.HOLD and held_for(decision) == ["run_raise_total"] and tool.calls == []
    assert decision.measures["run_raise_value_with_this"] == 101.0


def test_quillmeres_cut_off_of_20000_is_on_the_total_and_not_on_one_change(tmp_path):
    ctx = with_cutoffs(three(tmp_path, cost=500.0), move_value=10**9, small_value=10**9)
    assert propose(ctx, 50, "SKU1")[0].allowed  # 40 units at 500 is 20000
    decision, _ = propose(ctx, 11, "SKU2")
    assert held_for(decision) == ["run_raise_total"] and decision.measures["run_raise_value_with_this"] == 20500.0


def test_cuts_neither_count_nor_wait_for_the_total(tmp_path):
    ctx = with_cutoffs(three(tmp_path, level=50), run_raise_value=10)
    assert propose(ctx, 60, "SKU1")[0].allowed  # exactly the cut-off
    assert propose(ctx, 1, "SKU2")[0].allowed
    decision, _ = propose(ctx, 51, "SKU3")
    assert decision.measures["run_raise_value_before"] == 10.0


def test_held_raises_do_not_count_and_every_further_raise_waits(tmp_path):
    ctx = with_cutoffs(three(tmp_path), run_raise_value=30)
    assert held(ctx, 45, "SKU1") == 1  # 35: not in the record, so not in the total
    assert propose(ctx, 40, "SKU2")[0].allowed
    assert held_for(propose(ctx, 11, "SKU3")[0]) == ["run_raise_total"]


@pytest.mark.parametrize("status, counts", [("started", True), ("raised", True), ("applied", True),
                                            ("not_applied", False), ("done", True)])
def test_what_counts_in_the_total(tmp_path, status, counts):
    ctx = with_cutoffs(three(tmp_path), run_raise_value=60)
    if status == "done":
        propose(ctx, 70, "SKU1")
    else:
        with ctx.holds.locked(ctx.clock(), ctx.audit) as queue:
            start_change(queue.conn, "SKU1", SITE, "2026-12", 10, 70, "t", ctx.clock(), value=60.0)
        if status != "started":
            with sqlite3.connect(ctx.record.path) as conn:
                conn.execute("UPDATE changes SET status = ?", (status,))
    decision, _ = propose(ctx, 11, "SKU2")
    assert (held_for(decision) == ["run_raise_total"]) is counts and decision.allowed is not counts


def test_another_months_raises_are_not_in_this_runs_total(tmp_path):
    ctx = with_cutoffs(three(tmp_path), run_raise_value=60)
    assert propose(ctx, 70, "SKU1")[0].allowed
    ctx.clock.now = datetime(2027, 1, 5, 9, 0, tzinfo=UTC)
    ctx = with_data(ctx, *(flat(sku=sku) for sku in SKUS), history_end=ctx.clock.now.date() - DAY)
    assert propose(ctx, 70, "SKU2")[0].allowed


@pytest.mark.parametrize("gone", [lambda i: [], lambda i: [replace(i, unit_cost=None)]],
                         ids=["no longer in the data", "no usable cost"])
def test_a_raise_is_blocked_when_the_total_cannot_be_added_up(tmp_path, gone):
    ctx = three(tmp_path, level=50)
    assert propose(ctx, 60, "SKU1")[0].allowed
    forget_values(ctx)  # a change made with a stored value does not need today's cost, so this row has none
    others = [flat(50, sku="SKU2"), flat(50, sku="SKU3")]
    ctx = with_data(ctx, *gone(flat(50, sku="SKU1")), *others)
    decision, tool = propose(ctx, 51, "SKU2")
    assert decision.outcome is Outcome.BLOCK and "cannot be added up" in decision.reason and "SKU1" in decision.reason
    assert tool.calls == [] and holds(ctx) == [] and len(changes(ctx)) == 1
    cut, tool = propose(ctx, 49, "SKU2")  # a cut does not need the total
    assert cut.allowed and len(tool.calls) == 1, cut.reason
    assert cut.measures["run_raise_value_before"] is None


def _child_raise(folder: str, barrier, sku: str) -> None:
    everything_in_review()  # a spawned process has no fixture
    path = Path(folder) / "changes.sqlite"
    ctx = three(Path(folder), record=ChangeRecord.open(path))
    ctx = with_cutoffs(ctx, run_raise_value=100)
    barrier.wait()
    decision, _ = propose(ctx, 70, sku)  # 60: fine alone, over together
    (Path(folder) / f"{sku}.out").write_text(json.dumps([decision.outcome.value, held_for(decision)
                                                          if decision.outcome is Outcome.HOLD else []]))


def test_two_processes_raising_different_items_cannot_both_slip_under_the_total(tmp_path):
    three(tmp_path)  # sets up the record, the queue and the log
    assert spawn(_child_raise, (str(tmp_path), "SKU1"), (str(tmp_path), "SKU2")) == [0, 0]
    found = sorted(json.loads((tmp_path / f"{sku}.out").read_text()) for sku in ("SKU1", "SKU2"))
    assert found == [["allow", []], ["hold", ["run_raise_total"]]]


def test_one_transaction_reads_the_total_and_reserves(tmp_path, monkeypatch):
    """With the reading slowed down, two threads still cannot both see an empty run."""
    import threading
    import time

    ctx = with_cutoffs(three(tmp_path), run_raise_value=100)
    real = guard.guard.read_state

    def slow(*a):
        state = real(*a)
        time.sleep(0.3)
        return state

    monkeypatch.setattr(guard.guard, "read_state", slow)
    decisions = []
    threads = [threading.Thread(target=lambda sku=sku: decisions.append(propose(ctx, 70, sku)[0]))
               for sku in ("SKU1", "SKU2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(d.outcome.value for d in decisions) == ["allow", "hold"]


# --- Running an approved change: every check again -------------------------------------------------------------------


def approved_a_raise(tmp_path, the_item=None, value=21, **context_settings):
    ctx = context(tmp_path, the_item or a_item(), **context_settings)
    held(ctx, value)
    approved(ctx)
    return ctx


def cancelled(ctx, *words):
    ran, tool = run(ctx)
    assert not ran.allowed and tool.calls == [], ran.reason
    assert "cancelled" in ran.reason
    for word in words:
        assert word in ran.reason
    assert holds(ctx) == [(1, "cancelled", None)]
    assert [line["event"] for line in audit_lines(ctx)][-2:] == ["cancelled", "run"]
    return ran


def test_nothing_changed_runs(tmp_path):
    ctx = approved_a_raise(tmp_path)
    assert run(ctx)[0].allowed


def test_the_tool_of_an_approved_change_cannot_alter_what_is_logged(tmp_path):
    ctx = context(tmp_path, a_item())
    sent = {**args(21), "reason": ["cover for the launch"]}  # a list is not reason text, so group 15 holds it too
    decision, _ = guarded_call(MAPPING, "propose_policy_change", sent, FakeTool(), ctx)
    approved(ctx, decision.hold_id)

    def tool(**kwargs):
        kwargs["reason"].append("written by the tool")

    ran, _ = run_approved(MAPPING, decision.hold_id, "propose_policy_change", sent, tool, ctx)
    outcome = audit_lines(ctx)[-1]
    assert ran.allowed and outcome["event"] == "outcome"
    assert outcome["args"]["reason"] == ["cover for the launch"]


def test_data_that_is_now_too_old_cancels(tmp_path):
    ctx = approved_a_raise(tmp_path)
    ctx = with_data(ctx, a_item(), history_end=ctx.clock.now.date() - 32 * DAY)
    cancelled(ctx, "days old")


def test_a_level_that_moved_cancels_even_inside_the_limits(tmp_path):
    ctx = approved_a_raise(tmp_path)
    ctx = with_data(ctx, a_item(level=9))
    cancelled(ctx, "the current level is now 9, not the 10", "ask again")
    assert propose(ctx, 21)[0].hold_id == 2  # asking again makes a new hold


def test_a_move_that_is_now_worth_more_cancels_and_says_both_values(tmp_path):
    ctx = approved_a_raise(tmp_path)  # 11 units at a unit cost of 10: 110
    ctx = with_data(ctx, flat(10, abc="A", cost=11.0))
    cancelled(ctx, "the stock value of this move is now 121.0", "given for 110.0", "ask again")
    assert changes(ctx) == []


def test_a_cut_that_is_now_worth_more_cancels(tmp_path):
    ctx = context(tmp_path, flat(80, cost=20.0))
    assert held(ctx, 0) == 1 and hold_of(ctx).value_moved == 1600.0
    approved(ctx)
    ctx = with_data(ctx, flat(80, cost=249.0))
    cancelled(ctx, "now 19920.0", "given for 1600.0", "ask again")
    assert changes(ctx) == []


def test_an_approval_that_has_no_stock_value_on_record_cancels(tmp_path):
    ctx = approved_a_raise(tmp_path)
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE holds SET value_moved = NULL")
    cancelled(ctx, "the stock value of this move is now 110.0", "no stock value on record", "ask again")


@pytest.mark.parametrize("cost, value", [(10.0, 110.0), (9.5, 104.5)])
def test_a_move_that_is_now_worth_the_same_or_less_runs_at_the_value_it_has_now(tmp_path, cost, value):
    ctx = approved_a_raise(tmp_path)
    ran, tool = run(with_data(ctx, flat(10, abc="A", cost=cost)))
    assert ran.allowed and len(tool.calls) == 1 and ran.measures["value_moved"] == value
    with sqlite3.connect(ctx.record.path) as conn:
        assert conn.execute("SELECT value FROM changes").fetchall() == [(value,)]


def test_limits_that_moved_cancel(tmp_path):
    ctx = approved_a_raise(tmp_path, value=80)
    ctx = with_data(ctx, item(daily=np.full(365, 5.0), level=10, abc="A", cost=10.0))  # cap 45
    cancelled(ctx, "above the cap of 45")


def test_a_new_hold_label_cancels_and_the_run_line_carries_the_new_labels(tmp_path):
    ctx = approved_a_raise(tmp_path)
    ctx = with_data(ctx, a_item(older=FLAT[-182:] * 2))
    ran = cancelled(ctx, "a new reason for a person", "demand_falling", "ask again")
    assert labels_of(ran) == ["a_item_raise", "demand_falling"]
    cancel_line, run_line = audit_lines(ctx)[-2:]
    assert [label["name"] for label in cancel_line["labels"]] == ["a_item_raise"]
    assert [label["name"] for label in run_line["labels"]] == ["a_item_raise", "demand_falling"]
    assert run_line["measures"]["year_earlier_average"] == 20.0
    assert hold_of(ctx).labels == cancel_line["labels"]  # the hold keeps what the person saw


def test_a_run_total_that_grew_past_the_cut_off_cancels(tmp_path):
    items = (a_item(), flat(sku="SKU2"))
    ctx = with_cutoffs(context(tmp_path, *items), run_raise_value=150)
    held(ctx, 21)
    approved(ctx)
    assert propose(ctx, 60, "SKU2")[0].allowed  # 50 more, so 160 with the held 110
    ran, tool = run(ctx)
    assert not ran.allowed and "run_raise_total" in ran.reason and tool.calls == []


def test_fitting_no_group_is_a_new_reason(tmp_path):
    ctx = approved_a_raise(tmp_path)
    ctx = with_data(ctx, flat(cost=10.0))  # no longer an A item: the move of 110 is in no group at all
    cancelled(ctx, "a new reason for a person", "no_group")


def test_a_label_that_has_gone_changes_nothing(tmp_path):
    ctx = approved_a_raise(tmp_path, a_item(older=FLAT[-182:] * 2))
    ran, tool = run(with_data(ctx, a_item()))
    assert ran.allowed and len(tool.calls) == 1 and labels_of(ran) == ["a_item_raise"]
    assert [label["name"] for label in hold_of(ctx).labels] == ["a_item_raise", "demand_falling"]


def test_a_new_automatic_label_changes_nothing(tmp_path):
    ctx = approved_a_raise(tmp_path)
    spiky = np.where(np.arange(365) % 2, 20.0, 0.0)  # floor above 21, the same average
    ran, tool = run(with_data(ctx, item(daily=spiky, level=10, abc="A", cost=10.0)))
    assert ran.allowed and len(tool.calls) == 1, ran.reason
    assert labels_of(ran) == ["a_item_raise", "raise_to_floor"]


# --- Both deadlines --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("after, runs", [(24 * HOUR - MICRO, True), (24 * HOUR, False), (24 * HOUR + MICRO, False)])
@pytest.mark.parametrize("waited_first", [timedelta(0), 23 * HOUR, 10 * DAY])
def test_an_approval_lasts_24_hours_from_the_approval(tmp_path, waited_first, after, runs):
    ctx = context(tmp_path, a_item(), hold_hours=8760)
    held(ctx, 21)
    ctx.clock.now = DEC_2026 + waited_first
    assert approved(ctx).expires_at == ctx.clock.now + 24 * HOUR
    ctx.clock.now += after
    ran, tool = run(ctx)
    assert ran.allowed is runs and len(tool.calls) == int(runs), ran.reason
    assert holds(ctx)[0][1] == ("done" if runs else "expired")
    assert hold_of(ctx).decided_at == (DEC_2026 + waited_first).isoformat()
    if not runs:
        [expired] = [line for line in audit_lines(ctx) if line["event"] == "expired"]
        assert "was approved at" in expired["reason"] and "when the approval ran out" in expired["reason"]
        assert changes(ctx) == []


def test_the_approval_time_is_a_setting_and_replaces_a_shorter_pending_deadline(tmp_path):
    ctx = context(tmp_path, a_item(), hold_hours=24, approval_hours=48)
    held(ctx, 21)
    ctx.clock.now = DEC_2026 + 23 * HOUR
    approved(ctx)
    ctx.clock.now = DEC_2026 + 23 * HOUR + 48 * HOUR - MICRO
    assert run(ctx)[0].allowed


def test_a_pending_hold_past_its_deadline_says_which_deadline_passed(tmp_path):
    ctx = context(tmp_path, a_item(), hold_hours=24)
    held(ctx, 21)
    ctx.clock.now = DEC_2026 + 24 * HOUR
    with pytest.raises(HoldError, match="too old to run"):
        approved(ctx)
    [expired] = [line for line in audit_lines(ctx) if line["event"] == "expired"]
    assert "was not approved before" in expired["reason"] and "deadline for a pending hold" in expired["reason"]
    assert expired["person"] == PLANNER and PLANNER in expired["reason"]


@contextmanager
def waits_for_the_lock(monkeypatch, ctx, wait):
    """The write lock is granted `wait` after it was asked for, and the guard's clock moves on meanwhile."""
    real = guard.holds.transaction

    @contextmanager
    def late(path):
        ctx.clock.now += wait
        with real(path) as conn:
            yield conn

    monkeypatch.setattr(guard.holds, "transaction", late)
    yield
    monkeypatch.setattr(guard.holds, "transaction", real)


def test_an_approval_that_runs_out_while_the_run_waits_for_the_lock_does_not_run(tmp_path, monkeypatch):
    ctx = context(tmp_path, a_item(), hold_hours=24, approval_hours=24)
    held(ctx, 21)
    approved(ctx)
    sent, tool = hold_of(ctx).args, FakeTool()
    with waits_for_the_lock(monkeypatch, ctx, 25 * HOUR):
        decision, _ = run_approved(MAPPING, 1, "propose_policy_change", sent, tool, ctx)
    assert not decision.allowed and tool.calls == [] and changes(ctx) == []
    assert holds(ctx) == [(1, "expired", None)]
    [expired] = [line for line in audit_lines(ctx) if line["event"] == "expired"]
    assert expired["at"] == (DEC_2026 + 25 * HOUR).isoformat()


def test_an_approval_given_while_the_deadline_passes_in_the_wait_for_the_lock_is_refused(tmp_path, monkeypatch):
    ctx = context(tmp_path, a_item(), hold_hours=24)
    held(ctx, 21)
    with waits_for_the_lock(monkeypatch, ctx, 25 * HOUR):
        with pytest.raises(HoldError, match="too old to run"):
            approve(ctx.settings, ctx.holds, ctx.audit, 1, PLANNER, ctx.clock)
    assert holds(ctx) == [(1, "expired", None)]


def test_an_approval_is_stamped_with_the_time_the_lock_was_granted(tmp_path, monkeypatch):
    ctx = context(tmp_path, a_item(), hold_hours=24, approval_hours=24)
    held(ctx, 21)
    with waits_for_the_lock(monkeypatch, ctx, HOUR):
        approve(ctx.settings, ctx.holds, ctx.audit, 1, PLANNER, ctx.clock)
    assert hold_of(ctx).decided_at == (DEC_2026 + HOUR).isoformat()
    assert hold_of(ctx).expires_at == DEC_2026 + 25 * HOUR


def test_a_clock_that_breaks_under_the_lock_runs_nothing_and_the_hold_stays_approved(tmp_path):
    ctx = context(tmp_path, a_item())
    held(ctx, 21)
    approved(ctx)
    sent, tool, reads = hold_of(ctx).args, FakeTool(), []

    def breaks_on_the_second_reading():
        reads.append(1)
        if len(reads) > 1:
            raise OSError("made-up clock failure")
        return DEC_2026

    decision, _ = run_approved(MAPPING, 1, "propose_policy_change", sent, tool, replace(ctx, clock=breaks_on_the_second_reading))
    assert not decision.allowed and tool.calls == [] and changes(ctx) == []
    assert holds(ctx) == [(1, "approved", None)]
    assert "nothing runs" in decision.reason and "OSError" in decision.reason
    assert audit_lines(ctx)[-1]["event"] == "run" and audit_lines(ctx)[-1]["outcome"] == "block"


def test_a_fresh_call_after_the_deadline_is_held_again(tmp_path):
    ctx = context(tmp_path, a_item(), hold_hours=24)
    held(ctx, 21)
    ctx.clock.now = DEC_2026 + 24 * HOUR
    decision, tool = propose(ctx, 21)
    assert decision.outcome is Outcome.HOLD and decision.hold_id == 2 and tool.calls == []
    assert "replacing too-old hold #1" in decision.reason
    assert [row[:2] for row in holds(ctx)] == [(1, "expired"), (2, "pending")]


def test_a_fresh_call_after_the_deadline_can_run(tmp_path):
    ctx = context(tmp_path, a_item(), hold_hours=24)
    held(ctx, 21)
    ctx = with_data(ctx, flat(level=9, cost=1.0))  # a new fingerprint, but the same client, agent, tool and arguments
    ctx.clock.now = DEC_2026 + 24 * HOUR
    decision, tool = propose(ctx, 21)
    assert decision.allowed and len(tool.calls) == 1
    assert [row[:2] for row in holds(ctx)] == [(1, "expired")]


def test_a_fresh_call_after_the_deadline_can_be_blocked(tmp_path):
    ctx = context(tmp_path, a_item(), hold_hours=24)
    held(ctx, 21)
    ctx = with_data(ctx, item(daily=np.ones(365), level=10, abc="A", cost=10.0))
    ctx.clock.now = DEC_2026 + 24 * HOUR
    decision, tool = propose(ctx, 21)
    assert decision.outcome is Outcome.BLOCK and "above the cap" in decision.reason and tool.calls == []
    assert [row[:2] for row in holds(ctx)] == [(1, "expired")]


def test_a_failed_check_before_the_queue_leaves_the_old_hold_listed(tmp_path):
    ctx = context(tmp_path, a_item(), hold_hours=24)
    held(ctx, 21)
    ctx = with_data(ctx, replace(a_item(), abc_class="D"))
    ctx.clock.now = DEC_2026 + 24 * HOUR
    decision, tool = propose(ctx, 21)
    assert decision.outcome is Outcome.BLOCK and "ABC class" in decision.reason and tool.calls == []
    assert [row[:2] for row in holds(ctx)] == [(1, "pending")]


# --- Once only, crashes and restarts ---------------------------------------------------------------------------------


def _child_run_change(folder: str, barrier, out_file: str) -> None:
    everything_in_review()
    ctx = context(Path(folder), a_item(), record=ChangeRecord.open(Path(folder) / "changes.sqlite"))

    def tool(**kwargs):
        with open(out_file, "a") as handle:
            handle.write(f"{os.getpid()}\n")

    barrier.wait()
    run(ctx, 1, tool)


def test_an_approval_is_used_once_by_two_processes_at_once(tmp_path):
    ctx = approved_a_raise(tmp_path)
    out = tmp_path / "ran.txt"
    assert spawn(_child_run_change, (str(tmp_path), str(out)), (str(tmp_path), str(out))) == [0, 0]
    assert len(out.read_text().splitlines()) == 1
    assert holds(ctx) == [(1, "done", 1)] and changes(ctx) == [(SKU, "done", 10, 21)]


def _child_dies_running(folder: str, barrier) -> None:
    everything_in_review()
    ctx = context(Path(folder), a_item(), record=ChangeRecord.open(Path(folder) / "changes.sqlite"))

    def tool(**kwargs):
        os._exit(3)  # the process dies after the claim: no finally, no cleanup

    barrier.wait()
    run(ctx, 1, tool)


def died_inside_the_tool(tmp_path):
    ctx = approved_a_raise(tmp_path)
    assert spawn(_child_dies_running, (str(tmp_path),)) == [3]
    restarted = context(tmp_path, a_item(), record=ChangeRecord.open(ctx.record.path))
    assert holds(restarted) == [(1, "running", 1)] and changes(restarted) == [(SKU, "started", 10, 21)]
    return restarted


@pytest.mark.parametrize("applied, status", [(True, "applied"), (False, "not_applied")])
def test_resolving_a_hold_closes_its_change_row_with_it(tmp_path, applied, status):
    ctx = died_inside_the_tool(tmp_path)
    blocked, _ = propose(ctx, 12)
    assert blocked.outcome is Outcome.BLOCK and "a person must check" in blocked.reason
    again, tool = run(ctx)
    assert not again.allowed and tool.calls == [] and "a person must check" in again.reason
    resolve(ctx.settings, ctx.holds, ctx.audit, 1, PLANNER, applied, "looked", ctx.clock())
    assert holds(ctx) == [(1, status, 1)] and changes(ctx) == [(SKU, status, 10, 21)]
    after, _ = propose(ctx, 12)
    assert after.allowed is not applied, after.reason  # not applied leaves the month free


@pytest.mark.parametrize("row_says", [True, False])
def test_a_row_resolved_directly_is_accepted_with_the_same_verdict_only(tmp_path, row_says):
    ctx = died_inside_the_tool(tmp_path)
    ctx.record.resolve(1, row_says, "checked the row", ctx.clock())
    status = "applied" if row_says else "not_applied"
    with pytest.raises(HoldError, match=f"already {status}"):
        resolve(ctx.settings, ctx.holds, ctx.audit, 1, PLANNER, not row_says, "looked", ctx.clock())
    assert holds(ctx) == [(1, "running", 1)] and changes(ctx)[0][1] == status
    resolve(ctx.settings, ctx.holds, ctx.audit, 1, PLANNER, row_says, "looked", ctx.clock())
    assert holds(ctx) == [(1, status, 1)] and changes(ctx)[0][1] == status


def test_a_tool_that_raises_leaves_both_raised(tmp_path):
    ctx = approved_a_raise(tmp_path)
    with pytest.raises(TimeoutError):
        run(ctx, tool=FakeTool(TimeoutError()))
    assert holds(ctx) == [(1, "raised", 1)] and changes(ctx) == [(SKU, "raised", 10, 21)]
    resolve(ctx.settings, ctx.holds, ctx.audit, 1, PLANNER, True, "looked", ctx.clock())
    assert changes(ctx) == [(SKU, "applied", 10, 21)]


def test_an_outcome_that_cannot_be_recorded_changes_neither(tmp_path):
    ctx = approved_a_raise(tmp_path)
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("CREATE TRIGGER no_done BEFORE UPDATE ON changes WHEN NEW.status = 'done' "
                     "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    with pytest.raises(RecordError):
        run(ctx)
    assert holds(ctx) == [(1, "running", 1)] and changes(ctx) == [(SKU, "started", 10, 21)]


def test_a_restart_keeps_the_hold(tmp_path):
    ctx = context(tmp_path, a_item())
    held(ctx, 21)
    restarted = context(tmp_path, a_item(), record=ChangeRecord.open(ctx.record.path))
    approved(restarted)
    assert run(restarted)[0].allowed


# --- One transaction, and what breaks inside it ----------------------------------------------------------------------


def broken_measure(error):
    def measure(**kwargs):
        raise error
    return measure


@pytest.mark.parametrize("value", [12, 21])
def test_anything_that_fails_while_judging_blocks_and_is_logged(tmp_path, monkeypatch, value):
    ctx = context(tmp_path, a_item())
    monkeypatch.setattr(guard.guard, "measure", broken_measure(ZeroDivisionError("boom")))
    decision, tool = propose(ctx, value)
    assert decision.outcome is Outcome.BLOCK and tool.calls == [] and "ZeroDivisionError: boom" in decision.reason
    assert "could not be judged" in check(MAPPING, "propose_policy_change", args(value), ctx).reason
    [line] = audit_lines(ctx)
    assert line["outcome"] == "block" and holds(ctx) == [] and changes(ctx) == []


def test_an_interrupt_while_judging_is_logged_and_goes_on(tmp_path, monkeypatch):
    ctx = context(tmp_path, a_item())
    monkeypatch.setattr(guard.guard, "measure", broken_measure(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        propose(ctx, 12)
    assert [line["outcome"] for line in audit_lines(ctx)] == ["block"] and changes(ctx) == []


def test_a_failure_while_checking_again_rolls_back_the_claim(tmp_path, monkeypatch):
    ctx = approved_a_raise(tmp_path)
    monkeypatch.setattr(guard.guard, "measure", broken_measure(ZeroDivisionError("boom")))
    ran, tool = run(ctx)
    assert not ran.allowed and tool.calls == [] and "ZeroDivisionError" in ran.reason
    assert holds(ctx) == [(1, "approved", None)] and changes(ctx) == []
    assert audit_lines(ctx)[-1]["event"] == "run" and audit_lines(ctx)[-1]["outcome"] == "block"


def test_a_line_that_cannot_be_written_reserves_nothing(tmp_path):
    ctx = approved_a_raise(tmp_path)
    ctx.audit.path.unlink()
    ctx.audit.path.mkdir()
    ran, tool = run(ctx)
    assert not ran.allowed and tool.calls == [] and "audit log" in ran.reason
    ctx.audit.path.rmdir()
    ctx.audit.path.touch()
    assert holds(ctx) == [(1, "approved", None)] and changes(ctx) == []


def test_the_record_and_the_queue_must_be_one_file(tmp_path):
    ctx = context(tmp_path / "one")
    other = context(tmp_path / "two")
    with pytest.raises(ValueError, match="must be the same file"):
        replace(ctx, holds=other.holds)
    with pytest.raises(ValueError, match="must be the same file"):
        replace(ctx, record=other.record)


# --- What the person sees ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("after, text", [
    (timedelta(0), "waited 0 minutes"),
    (timedelta(minutes=1, seconds=59), "waited 1 minute"),
    (timedelta(minutes=59), "waited 59 minutes"),
    (timedelta(hours=1), "waited 1 hour 0 minutes"),
    (timedelta(hours=23, minutes=2), "waited 23 hours 2 minutes"),
    (timedelta(days=1), "waited 1 day 0 hours"),
    (timedelta(days=3, hours=4, minutes=5), "waited 3 days 4 hours"),
    (-timedelta(hours=1), "waited 0 minutes"),
])
def test_how_long_a_hold_has_waited(tmp_path, after, text):
    ctx = context(tmp_path, a_item())
    held(ctx, 21)
    assert waited(hold_of(ctx), DEC_2026 + after) == text


def cli_for(ctx, folder: Path, capsys):
    doc = {
        "client": "test-client", "ordering_interval_days": 7, "run_length": "calendar_month", "timezone": "UTC",
        "history_days": 365, "record_path": str(ctx.record.path), "audit_path": str(ctx.audit.path),
        "shelf_life_divisor": 3, "channel_space_days": {"RETAIL": "no_limit"}, "max_data_age_days": 31,
        "linked_values": {"reorder_point": "lead_time"}, "approvers": [PLANNER], "max_hold_age_hours": 96,
        **LABEL_SETTINGS,
    }
    path = folder / "client.yaml"
    path.write_text(yaml.safe_dump(doc))

    def cli(*argv, now=DEC_2026):
        code = main(["--client", str(path), *argv], clock=lambda: now)
        out, err = capsys.readouterr()
        assert code == 0, err
        return out

    return cli


def test_list_and_show_say_how_long_it_has_waited_and_when_the_approval_runs_out(tmp_path, capsys):
    ctx = context(tmp_path, a_item(), hold_hours=96)
    held(ctx, 21)
    cli = cli_for(ctx, tmp_path, capsys)
    later = DEC_2026 + 3 * DAY + 4 * HOUR
    assert f"waited 3 days 4 hours  expires {(DEC_2026 + 96 * HOUR).isoformat()}" in cli("list", now=later)
    assert "Waited 3 days 4 hours" in cli("show", "1", now=later).splitlines()
    cli("approve", "1", "--as", PLANNER, now=later)
    out = (later + 24 * HOUR).isoformat()
    assert f"waited 3 days 5 hours  approval runs out {out}" in cli("list", now=later + HOUR)
    shown = cli("show", "1", now=later + HOUR).splitlines()
    assert "Waited 3 days 5 hours" in shown and f"Approval runs out: {out}" in shown
    cli("list", now=later + 25 * HOUR)
    assert not any("Waited" in line for line in cli("show", "1", now=later + 26 * HOUR).splitlines())


def test_show_prints_every_label_with_its_reason_and_numbers_and_the_change(tmp_path, capsys):
    spiky = np.where(np.arange(365) % 2, 20.0, 0.0)  # floor above 21
    ctx = context(tmp_path, item(daily=spiky, level=10, abc="A", cost=10.0))
    held(ctx, 21)
    out = cli_for(ctx, tmp_path, capsys)("show", "1")
    lines = out.splitlines()
    labels = hold_of(ctx).labels
    assert [label["name"] for label in labels] == ["a_item_raise", "raise_to_floor"]
    for label in labels:
        assert f"{label['name']} ({label['outcome']})" in out and label["reason"].split(",")[0] in out
    assert sum(line.startswith("Numbers") for line in lines) == 2
    for wanted in ("What the guard found:", "SKU: SKU1", "Site: SITE1", "Current level: 10", "New level: 21",
                   "Value moved: 110.0"):
        assert wanted in lines
    listed = cli_for(ctx, tmp_path, capsys)("list")
    assert "SKU1 at SITE1  10 to 21  value 110.0  held for a_item_raise  waited" in listed


def test_the_list_puts_messages_first_then_the_most_urgent_group_then_the_value(tmp_path):
    items = (flat(40, abc="A", cost=2.0, sku="CUT"), flat(cost=30.0, sku="MOVE"), a_item(sku="SMALL_A"),
             a_item(sku="BIG_A"), flat(cost=10.0, sku="NONE"))
    ctx = context(tmp_path, *items)
    held(ctx, 39, "CUT")  # group 9
    held(ctx, 60, "MOVE")  # group 2
    held(ctx, 21, "SMALL_A")  # group 1, 110
    held(ctx, 31, "BIG_A")  # group 1, 210
    held(ctx, 21, "NONE")  # no group
    Desk(tmp_path, ctx).held()
    with ctx.holds.locked(ctx.clock(), ctx.audit) as queue:
        ordered = sorted(queue.open_holds(), key=list_order)
    assert [hold.params.get("sku", "message") for hold in ordered] == [
        "message", "BIG_A", "SMALL_A", "MOVE", "CUT", "NONE"]


# --- Settings ----------------------------------------------------------------------------------------------------------


def load(tmp_path, **changed):
    doc = {
        "client": "c", "ordering_interval_days": 7, "run_length": "calendar_month", "timezone": "UTC",
        "history_days": 365, "record_path": "r.sqlite", "audit_path": "r-audit.jsonl", "shelf_life_divisor": 3,
        "channel_space_days": {"RETAIL": "no_limit"}, "max_data_age_days": 31,
        "linked_values": {"reorder_point": "lead_time"}, "approvers": [PLANNER], "max_hold_age_hours": 24,
        **LABEL_SETTINGS, **changed,
    }
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(doc))
    return load_settings(path)


@pytest.mark.parametrize("hours", [1, 24, 8760])
def test_approval_valid_hours_loads(tmp_path, hours):
    assert load(tmp_path, approval_valid_hours=hours).approval_valid_hours == hours


@pytest.mark.parametrize("hours", [0, -1, 8761, 1.5, "never", "24", True, None])
def test_a_bad_approval_time_is_refused(tmp_path, hours):
    with pytest.raises(SettingsError, match="approval_valid_hours"):
        load(tmp_path, approval_valid_hours=hours)


def cutoffs(**changed) -> dict:
    return {**LABEL_SETTINGS["label_cutoffs"], **changed}


@pytest.mark.parametrize("name", sorted(LABEL_SETTINGS["label_cutoffs"]))
def test_every_cut_off_is_required(tmp_path, name):
    with pytest.raises(SettingsError, match=name):
        load(tmp_path, label_cutoffs={k: v for k, v in cutoffs().items() if k != name})


@pytest.mark.parametrize("name", sorted(LABEL_SETTINGS["label_cutoffs"]))
@pytest.mark.parametrize("bad", [-1, "10", None, True, math.inf, math.nan])
def test_a_bad_cut_off_is_refused(tmp_path, name, bad):
    with pytest.raises(SettingsError, match=f"label_cutoffs.{name}"):
        load(tmp_path, label_cutoffs=cutoffs(**{name: bad}))


@pytest.mark.parametrize("name, bad", [("fall_share", 15), ("fall_share", 1.01), ("peak_share", 25),
                                       ("shift_share", 20), ("quiet_days", 0), ("quiet_days", 1.5),
                                       ("quiet_days", 366)])
def test_a_cut_off_of_the_wrong_kind_is_refused(tmp_path, name, bad):
    with pytest.raises(SettingsError, match=name):
        load(tmp_path, label_cutoffs=cutoffs(**{name: bad}))


@pytest.mark.parametrize("name, value", [("fall_share", 0), ("fall_share", 1), ("quiet_days", 1), ("quiet_days", 365),
                                         ("a_raise_value", 0), ("move_value", 12.5)])
def test_a_cut_off_at_the_edge_loads(tmp_path, name, value):
    assert getattr(load(tmp_path, label_cutoffs=cutoffs(**{name: value})).label_cutoffs, name) == value


@pytest.mark.parametrize("value", [None, [], "defaults", cutoffs(a_raise_valu=100)])
def test_unknown_or_malformed_cut_offs_are_refused(tmp_path, value):
    with pytest.raises(SettingsError, match="label_cutoffs"):
        load(tmp_path, label_cutoffs=value)


def test_history_days_must_cover_a_year(tmp_path):
    with pytest.raises(SettingsError, match="history_days"):
        load(tmp_path, history_days=364)
    assert load(tmp_path, history_days=365).history_days == 365


# --- Any order of proposals, months and answers ----------------------------------------------------------------------

PROPOSE = st.tuples(st.just("propose"), st.sampled_from(SKUS), st.sampled_from([-20, -3, 1, 2, 5, 9, 20, 60]))
ANSWER = st.tuples(st.just("answer"), st.integers(0, 5), st.sampled_from(["approve"] * 3 + ["reject"]))
STEPS = st.lists(st.one_of(PROPOSE, PROPOSE, PROPOSE, PROPOSE, ANSWER, st.tuples(st.just("month"))),
                 min_size=5, max_size=30)


class Run:
    """What should be true, worked out here without the guard's code."""

    def __init__(self, costs: dict, cutoff: float):
        self.costs, self.cutoff = costs, cutoff
        self.levels = dict.fromkeys(SKUS, 10)
        self.month, self.raised, self.used, self.total = 0, set(), set(), 0.0

    def next_month(self):
        self.month, self.used, self.total = self.month + 1, set(), 0.0

    def new_level(self, sku: str, move: int) -> int:
        return min(90, max(0, self.levels[sku] + move))

    def reasons(self, sku: str, new: int) -> set:
        """The hold groups this change falls in, or an empty set if it runs by itself."""
        up = new - self.levels[sku]
        value = abs(up) * self.costs[sku]
        found = set()
        if value > 1000:
            found.add("large_move")
        if up > 0 and {(sku, self.month - 1), (sku, self.month - 2)} <= self.raised:
            found.add("third_month_of_raises")
        if up > 0 and self.total + value > self.cutoff:
            found.add("run_raise_total")
        if not found and up > 0 and value > 100:
            found.add("no_group")
        return found

    def ran(self, sku: str, new: int):
        up = new - self.levels[sku]
        if up > 0:
            self.raised.add((sku, self.month))
            self.total += up * self.costs[sku]
        self.levels[sku] = new
        self.used.add(sku)


def play(folder: Path, steps, costs: dict, cutoff: float, seen: Counter) -> None:
    start = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
    model = Run(costs, cutoff)

    def data():
        items = (flat(model.levels[sku], cost=costs[sku], sku=sku) for sku in SKUS)
        return planning(*items, history_end=ctx.clock.now.date() - DAY)

    ctx = context(folder, *(flat(sku=sku, cost=costs[sku]) for sku in SKUS), clock=Clock(start))
    ctx = with_cutoffs(ctx, run_raise_value=cutoff)
    ctx = replace(ctx, data=data())
    # hold id -> (sku, level it was judged from, new level, reasons the person will see, pending deadline)
    waiting: dict[int, tuple] = {}
    for kind, *values in steps:
        if kind == "month":
            ctx.clock.now = next_month(ctx.clock.now)
            model.next_month()
            ctx = replace(ctx, data=data())
            for hold_id, (*_, deadline) in list(waiting.items()):
                if deadline <= ctx.clock.now:
                    reject(ctx.settings, ctx.holds, ctx.audit, hold_id, PLANNER, "answered after the deadline", ctx.clock())
                    del waiting[hold_id]
        elif kind == "propose":
            sku, move = values
            new = model.new_level(sku, move)
            want = None if sku in model.used else model.reasons(sku, new)
            decision, tool = propose(ctx, new, sku)
            if want is None:
                assert decision.outcome is Outcome.BLOCK and tool.calls == [], decision.reason
            elif want:
                assert decision.outcome is Outcome.HOLD and tool.calls == [], decision.reason
                assert set(held_for(decision)) == want, decision.reason
                call = (sku, model.levels[sku], new)
                same = [hold_id for hold_id, held_one in waiting.items() if held_one[:3] == call]
                if same and want <= waiting[same[0]][3]:
                    assert [decision.hold_id] == same  # nothing new: the same hold
                else:  # a new reason for a person: the old hold is cancelled and a new one shows it
                    for hold_id in same:
                        assert hold_of(ctx, hold_id).status == "cancelled"
                        del waiting[hold_id]
                        seen["asked again with a new reason"] += 1
                    assert decision.hold_id not in waiting
                    waiting[decision.hold_id] = (*call, want, ctx.clock.now + 24 * HOUR)
                seen.update(want)
            else:
                assert decision.allowed and len(tool.calls) == 1, decision.reason
                # The same call that waited for a person has now run by itself: its request is closed, not left waiting.
                call = (sku, model.levels[sku], new)
                for hold_id in [hold_id for hold_id, held_one in waiting.items() if held_one[:3] == call]:
                    assert hold_of(ctx, hold_id).status == "cancelled"
                    del waiting[hold_id]
                    seen["cancelled by its own repeat"] += 1
                model.ran(sku, new)
                seen["automatic"] += 1
        elif waiting:
            pick, answer = values
            hold_id = sorted(waiting)[pick % len(waiting)]
            sku, level, new, saw, _ = waiting.pop(hold_id)
            if answer == "reject":
                reject(ctx.settings, ctx.holds, ctx.audit, hold_id, PLANNER, "no", ctx.clock())
                continue
            stands = sku not in model.used and model.levels[sku] == level and model.reasons(sku, new) <= saw
            tool = FakeTool()
            ran = approve_and_run(ctx, hold_id, tool)
            assert ran.allowed is stands and len(tool.calls) == int(stands), ran.reason
            seen["ran after approval" if stands else "cancelled at run"] += 1
            if stands:
                model.ran(sku, new)
        for sku, status, old, new in changes(ctx):
            assert status == "done" and 0 <= new <= 90


def test_nothing_runs_past_a_group_without_a_person():
    seen = Counter()

    @settings(max_examples=100, deadline=None, derandomize=True)
    @given(st.fixed_dictionaries({sku: st.sampled_from([1.0, 5.0, 20.0, 40.0]) for sku in SKUS}),
           st.sampled_from([0.0, 30.0, 150.0, 20000.0]), STEPS)
    def check_steps(costs, cutoff, steps):
        with tempfile.TemporaryDirectory() as folder:
            # Every example starts with two months of raises, so that the third month is met often.
            first = [("propose", "SKU1", 2), ("month",), ("propose", "SKU1", 2), ("month",)]
            play(Path(folder), first + steps, costs, cutoff, seen)

    check_steps()
    for name in ("automatic", "third_month_of_raises", "run_raise_total", "no_group", "large_move",
                 "ran after approval", "cancelled at run"):
        assert seen[name] >= 5, seen  # the property is not passing by never getting there
