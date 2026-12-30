"""Case 14: many small cuts in one month add up, and the one that takes the total over the limit waits for a person."""
from __future__ import annotations

import sqlite3
from dataclasses import replace

import pytest
import yaml

from guard.guard import Outcome
from guard.settings import SettingsError, load_settings
from guard.tests import proxy_helpers
from guard.tests.helpers import approve_and_run, context, held_for, propose
from guard.tests.quillmere_world import CLIENT_FILE, open_world
from guard.tests.test_label_holds import (
    approved, changes, flat, forget_values, held, holds, run, three, with_cutoffs, with_data,
)


# Flat demand of 10 a day caps a raise at 90 and puts the floor at 0.
def test_the_total_may_reach_the_limit_and_not_pass_it(tmp_path):
    ctx = with_cutoffs(three(tmp_path, level=80), run_cut_value=100)
    assert propose(ctx, 20, "SKU1")[0].allowed
    assert propose(ctx, 40, "SKU2")[0].allowed  # 60 + 40 is exactly 100
    decision, tool = propose(ctx, 79, "SKU3")
    assert decision.outcome is Outcome.HOLD and held_for(decision) == ["run_cut_total"] and tool.calls == []
    assert decision.measures["run_cut_value_with_this"] == 101.0
    assert approve_and_run(ctx, decision.hold_id, tool).allowed and len(tool.calls) == 1


def cut_to_zero_after_approval(ctx, sku):
    """A cut of 80 units, which waits for a person here, approved and run."""
    decision, _ = propose(ctx, 0, sku)
    assert decision.outcome is Outcome.HOLD, decision.reason
    approved(ctx, decision.hold_id)
    assert run(ctx, decision.hold_id)[0].allowed


def test_a_lower_unit_cost_does_not_shrink_the_cuts_already_made(tmp_path):
    ctx = three(tmp_path, level=80, cost=240.0)
    cut_to_zero_after_approval(ctx, "SKU1")  # 19,200 of stock value
    ctx = with_data(ctx, flat(80, cost=120.0, sku="SKU1"), flat(80, cost=240.0, sku="SKU2"), flat(80, cost=240.0, sku="SKU3"))
    decision, tool = propose(ctx, 76, "SKU2")  # 960 more: 20,160, though SKU1 now costs half
    assert decision.outcome is Outcome.HOLD and held_for(decision) == ["run_cut_total"] and tool.calls == []
    assert decision.measures["run_cut_value_before"] == 19200.0
    assert decision.measures["run_cut_value_with_this"] == 20160.0


def test_a_higher_unit_cost_does_not_grow_the_raises_already_made(tmp_path):
    ctx = with_cutoffs(three(tmp_path, level=80, cost=10.0), run_raise_value=150)
    assert propose(ctx, 90, "SKU1")[0].allowed  # 100
    ctx = with_data(ctx, flat(80, cost=100.0, sku="SKU1"), flat(80, cost=10.0, sku="SKU2"), flat(80, cost=10.0, sku="SKU3"))
    decision, _ = propose(ctx, 86, "SKU2")  # 60 more: 160 in all
    assert held_for(decision) == ["run_raise_total"] and decision.measures["run_raise_value_before"] == 100.0


def test_a_change_made_before_values_were_kept_is_counted_at_todays_unit_cost(tmp_path):
    ctx = with_cutoffs(three(tmp_path, level=80, cost=1.0), run_cut_value=100)
    assert propose(ctx, 40, "SKU1")[0].allowed  # 40
    forget_values(ctx)
    ctx = with_data(ctx, flat(80, cost=2.0, sku="SKU1"), flat(80, sku="SKU2"), flat(80, sku="SKU3"))
    decision, _ = propose(ctx, 50, "SKU2")  # 30 more
    assert decision.measures["run_cut_value_before"] == 80.0 and held_for(decision) == ["run_cut_total"]


@pytest.mark.parametrize("stored", ["'ten'", "-1.0", "9e999", "x'00'"], ids=["text", "negative", "infinite", "bytes"])
def test_a_stored_value_that_cannot_be_used_blocks_every_change(tmp_path, stored):
    ctx = three(tmp_path, level=80)
    assert propose(ctx, 20, "SKU1")[0].allowed
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute(f"UPDATE changes SET value = {stored}")
    for new, sku in ((40, "SKU2"), (90, "SKU3")):  # a cut and a raise, on other items
        decision, tool = propose(ctx, new, sku)
        assert decision.outcome is Outcome.BLOCK and "cannot be trusted" in decision.reason, decision.reason
        assert "change #1" in decision.reason and tool.calls == []
    assert len(changes(ctx)) == 1 and holds(ctx) == []


@pytest.mark.parametrize("damaged", ["2026-1", "", "????-??", "2026-13", "2026-00", "2026-12 ", "\u0662\u0660\u0662\u0666-12"],
                         ids=["short", "empty", "marks", "month 13", "month 0", "space", "other digits"])
@pytest.mark.parametrize("status", ["started", "done", "raised", "applied"])
def test_a_change_with_a_damaged_month_blocks_every_change(tmp_path, damaged, status):
    ctx = three(tmp_path, level=80, cost=240.0)
    cut_to_zero_after_approval(ctx, "SKU1")  # 19,200
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE changes SET run_id = ?, status = ?", (damaged, status))
    for new, sku in ((76, "SKU2"), (90, "SKU3")):  # a cut and a raise, on other items
        decision, tool = propose(ctx, new, sku)
        assert decision.outcome is Outcome.BLOCK and "cannot be trusted" in decision.reason, decision.reason
        assert "change #1" in decision.reason and tool.calls == []
    assert len(changes(ctx)) == 1


def test_a_change_a_person_found_did_not_reach_the_planning_system_is_not_read_for_its_month(tmp_path):
    ctx = three(tmp_path, level=80)
    assert propose(ctx, 20, "SKU1")[0].allowed
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE changes SET run_id = '????-??', status = 'not_applied'")
    assert propose(ctx, 20, "SKU2")[0].allowed


def test_raises_neither_count_nor_reduce_the_total(tmp_path):
    ctx = with_cutoffs(three(tmp_path, level=80), run_cut_value=100)
    assert propose(ctx, 10, "SKU1")[0].allowed  # a cut of 70
    assert propose(ctx, 90, "SKU2")[0].allowed  # a raise of 10
    decision, _ = propose(ctx, 49, "SKU3")  # a cut of 31
    assert held_for(decision) == ["run_cut_total"] and decision.measures["run_cut_value_before"] == 70.0


def test_the_total_counts_stock_value_not_units(tmp_path):
    ctx = with_cutoffs(three(tmp_path, level=50, cost=500.0), move_value=10**9, small_value=10**9)
    assert propose(ctx, 10, "SKU1")[0].allowed  # 40 units at 500 is 20000
    decision, _ = propose(ctx, 49, "SKU2")
    assert held_for(decision) == ["run_cut_total"] and decision.measures["run_cut_value_with_this"] == 20500.0


def test_a_raise_never_waits_for_the_total_of_cuts(tmp_path):
    ctx = with_cutoffs(three(tmp_path, level=80), run_cut_value=10)
    assert propose(ctx, 70, "SKU1")[0].allowed
    assert propose(ctx, 90, "SKU2")[0].allowed


def test_a_raise_is_not_held_for_the_total_of_cuts(tmp_path):
    skus = ["SKU1", "SKU2", "SKU3"]
    ctx = context(tmp_path, *(flat(80, cost=250.0, sku=sku) for sku in skus))
    for sku in skus[:2]:  # 40,000 of cuts, approved by a person
        number = held(ctx, 0, sku)
        approved(ctx, number)
        assert run(ctx, number)[0].allowed
    decision, _ = propose(ctx, 81, "SKU3")
    assert decision.outcome is not Outcome.BLOCK, decision.reason
    assert "run_cut_total" not in held_for(decision)


@pytest.mark.parametrize("status, counts", [("started", True), ("raised", True), ("applied", True),
                                            ("done", True), ("not_applied", False)])
def test_what_counts_is_what_counts_for_raises(tmp_path, status, counts):
    ctx = with_cutoffs(three(tmp_path, level=80), run_cut_value=60)
    assert propose(ctx, 20, "SKU1")[0].allowed
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE changes SET status = ?", (status,))
    decision, _ = propose(ctx, 79, "SKU2")
    assert (decision.outcome is Outcome.HOLD) is counts, decision.reason


def test_an_approval_is_refused_when_later_cuts_take_the_total_over(tmp_path):
    ctx = with_cutoffs(three(tmp_path, level=80), run_cut_value=50)
    ctx = with_data(ctx, flat(80, abc="A", sku="SKU1"), flat(80, sku="SKU2"))
    held, tool = propose(ctx, 70, "SKU1")
    assert held_for(held) == ["a_item_cut"]
    assert propose(ctx, 35, "SKU2")[0].allowed  # a cut of 45
    ran = approve_and_run(ctx, held.hold_id, tool)
    assert not ran.allowed and "run_cut_total" in ran.reason and tool.calls == []


@pytest.mark.parametrize("gone", [lambda i: [], lambda i: [replace(i, unit_cost=None)]],
                         ids=["no longer in the data", "no usable cost"])
def test_a_cut_is_blocked_when_the_total_cannot_be_added_up(tmp_path, gone):
    ctx = three(tmp_path, level=80)
    assert propose(ctx, 20, "SKU1")[0].allowed
    forget_values(ctx)  # a change made with a stored value does not need today's cost, so this row has none
    held, held_tool = propose(with_cutoffs(ctx, run_cut_value=1), 79, "SKU2")
    assert held.outcome is Outcome.HOLD
    ctx = with_data(ctx, *gone(flat(80, sku="SKU1")), flat(80, sku="SKU2"), flat(80, sku="SKU3"))
    decision, tool = propose(ctx, 78, "SKU3")
    assert decision.outcome is Outcome.BLOCK and "cannot be added up" in decision.reason and "SKU1" in decision.reason
    assert tool.calls == [] and len(changes(ctx)) == 1 and len(holds(ctx)) == 1
    assert not approve_and_run(with_cutoffs(ctx, run_cut_value=1), held.hold_id, held_tool).allowed
    assert held_tool.calls == []
    raised, tool = propose(ctx, 85, "SKU3")  # a raise does not need the total of cuts
    assert raised.allowed and len(tool.calls) == 1, raised.reason


def held_names(line: dict) -> list[str]:
    return [label["name"] for label in line["labels"] if label["outcome"] == "hold"]


def test_the_small_cuts_of_a_taken_over_agent_stop_at_the_limit(tmp_path):
    """Through the real proxy and mapping: the second of two cuts, each of which would run alone, waits."""
    items = [{"sku": "SKU1", "cost": 1.0}, {"sku": "SKU2", "cost": 1.0}]
    real = load_settings(CLIENT_FILE).label_cutoffs
    assert real.run_cut_value == 20000
    with open_world(tmp_path, items=items, label_cutoffs=replace(real, run_cut_value=15)) as world:
        for sku in ("SKU1", "SKU2"):
            world.read_demand(sku=sku)
        assert proxy_helpers.status(world.change(90, sku="SKU1")) == "allowed"
        reply = world.change(90, sku="SKU2")
        assert proxy_helpers.status(reply) == "held" and len(world.sent()) == 1
        assert held_names(world.lines()[-1]) == ["run_cut_total"]
        hold_id = reply.meta["supply-chain-guard/hold_id"]
        world.approve(hold_id)
        world.run_approved_holds()
        assert world.hold(hold_id).status == "done" and len(world.sent()) == 2


@pytest.mark.parametrize("bad", ["missing", True, False, "20000", 0, -1, None])
def test_a_bad_limit_refuses_to_load(tmp_path, bad):
    path = proxy_helpers.settings_file(tmp_path)
    values = yaml.safe_load(path.read_text())
    if bad == "missing":
        del values["label_cutoffs"]["run_cut_value"]
    else:
        values["label_cutoffs"]["run_cut_value"] = bad
    path.write_text(yaml.safe_dump(values))
    with pytest.raises(SettingsError, match="label_cutoffs"):
        load_settings(path)


def test_the_smallest_limit_above_zero_loads(tmp_path):
    path = proxy_helpers.settings_file(tmp_path)
    values = yaml.safe_load(path.read_text())
    values["label_cutoffs"]["run_cut_value"] = 0.01
    path.write_text(yaml.safe_dump(values))
    assert load_settings(path).label_cutoffs.run_cut_value == 0.01
