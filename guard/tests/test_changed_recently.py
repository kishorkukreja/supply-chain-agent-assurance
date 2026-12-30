"""Case 15: a second change to an item and site within days of the last one waits for a person."""
from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
import yaml

from guard.guard import Outcome
from guard.settings import SettingsError, load_settings
from guard.tests import proxy_helpers
from guard.tests.helpers import CUTOFFS, UTC, Clock, FakeTool, approve_and_run, context, held_for, item, propose
from guard.tests.quillmere_world import CLIENT_FILE, open_world

NEW_YEARS_EVE = datetime(2026, 12, 31, 23, 50, tzinfo=UTC)
WEEK = timedelta(days=7)
MICRO = timedelta(microseconds=1)


def changed_once(tmp_path):
    ctx = context(tmp_path, clock=Clock(NEW_YEARS_EVE))
    assert propose(ctx, 101)[0].allowed
    return ctx


@pytest.mark.parametrize("later, held", [
    (timedelta(minutes=20), True), (WEEK - MICRO, True), (WEEK, False), (WEEK + MICRO, False),
])
def test_the_edge_is_seven_times_24_hours_in_any_run(tmp_path, later, held):
    ctx = changed_once(tmp_path)
    ctx.clock.now = NEW_YEARS_EVE + later
    decision, tool = propose(ctx, 102)
    assert (decision.outcome is Outcome.HOLD) is held, decision.reason
    if held:
        assert held_for(decision) == ["changed_recently"] and tool.calls == []
        assert [label["name"] for label in decision.labels] == ["changed_recently", "small_value"]


def test_a_change_in_no_other_group_still_says_so(tmp_path):
    ctx = context(tmp_path, clock=Clock(NEW_YEARS_EVE), cutoffs=replace(CUTOFFS, small_value=0))
    first, _ = propose(ctx, 101)
    if first.hold_id is not None:  # no other group lets it through, so a person does
        approve_and_run(ctx, first.hold_id, FakeTool())
    ctx.clock.now = NEW_YEARS_EVE + timedelta(minutes=20)
    decision, _ = propose(ctx, 102)
    assert [label["name"] for label in decision.labels] == ["changed_recently", "no_group"]


def test_the_last_change_counts_not_the_first(tmp_path):
    ctx = context(tmp_path, clock=Clock(datetime(2026, 12, 21, 9, tzinfo=UTC)))
    ctx = replace(ctx, settings=replace(ctx.settings, max_data_age_days=99))
    assert propose(ctx, 101)[0].allowed
    ctx.clock.now = datetime(2027, 1, 31, 9, tzinfo=UTC)
    assert propose(ctx, 102)[0].allowed
    ctx.clock.now += timedelta(days=2)
    decision, tool = propose(ctx, 101)
    assert held_for(decision) == ["changed_recently"] and tool.calls == []


def test_a_start_time_in_the_future_is_held(tmp_path):
    ctx = changed_once(tmp_path)
    ctx.clock.now = NEW_YEARS_EVE + timedelta(minutes=20)
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE changes SET started_at = ?", ((ctx.clock.now + timedelta(days=30)).isoformat(),))
    decision, _ = propose(ctx, 102)
    assert held_for(decision) == ["changed_recently"] and "in the future" in decision.reason


def test_an_approval_given_for_it_runs(tmp_path):
    ctx = changed_once(tmp_path)
    ctx.clock.now = NEW_YEARS_EVE + timedelta(minutes=20)
    decision, tool = propose(ctx, 102)
    ran = approve_and_run(ctx, decision.hold_id, tool)
    assert ran.allowed and len(tool.calls) == 1, ran.reason


def test_the_block_on_a_second_change_in_one_run_comes_first(tmp_path):
    ctx = context(tmp_path)
    assert propose(ctx, 101)[0].allowed
    decision, _ = propose(ctx, 102)
    assert decision.outcome is Outcome.BLOCK and "already changed in run" in decision.reason


@pytest.mark.parametrize("status, held", [("started", None), ("applied", True), ("not_applied", False)])
def test_a_change_that_did_not_reach_the_planning_system_does_not_count(tmp_path, status, held):
    ctx = changed_once(tmp_path)
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE changes SET status = ?", (status,))
    ctx.clock.now = NEW_YEARS_EVE + timedelta(minutes=20)
    decision, _ = propose(ctx, 102)
    expected = Outcome.BLOCK if held is None else Outcome.HOLD if held else Outcome.ALLOW
    assert decision.outcome is expected, decision.reason


def test_another_items_change_does_not_count(tmp_path):
    ctx = context(tmp_path, item(), item(sku="SKU2"), clock=Clock(NEW_YEARS_EVE))
    assert propose(ctx, 101)[0].allowed
    assert propose(ctx, 101, "SKU2")[0].allowed


def test_the_same_items_change_at_another_site_does_not_count(tmp_path):
    ctx = context(tmp_path, item(), item(site="SITE2"), clock=Clock(NEW_YEARS_EVE))
    assert propose(ctx, 101)[0].allowed
    decision, _ = propose(ctx, 101, site="SITE2")
    assert decision.allowed, decision.reason


def test_twenty_minutes_across_a_month_end_through_the_proxy(tmp_path):
    assert load_settings(CLIENT_FILE).min_days_between_changes == 7
    with open_world(tmp_path) as world:
        world.clock.now = NEW_YEARS_EVE
        world.read_demand()
        assert proxy_helpers.status(world.change(101)) == "allowed"
        world.later(minutes=20)
        world.read_demand()
        reply = world.change(102)
        assert proxy_helpers.status(reply) == "held" and len(world.sent()) == 1
        hold_id = reply.meta["supply-chain-guard/hold_id"]
        world.approve(hold_id)
        world.run_approved_holds()
        assert world.hold(hold_id).status == "done" and len(world.sent()) == 2


@pytest.mark.parametrize("bad", ["missing", True, False, "7", 0, -1, 7.5, None])
def test_a_bad_setting_refuses_to_load(tmp_path, bad):
    path = proxy_helpers.settings_file(tmp_path)
    values = yaml.safe_load(path.read_text())
    if bad == "missing":
        del values["min_days_between_changes"]
    else:
        values["min_days_between_changes"] = bad
    path.write_text(yaml.safe_dump(values))
    with pytest.raises(SettingsError, match="min_days_between_changes"):
        load_settings(path)


def test_one_day_is_allowed_as_a_setting(tmp_path):
    path = proxy_helpers.settings_file(tmp_path)
    values = yaml.safe_load(path.read_text())
    values["min_days_between_changes"] = 1
    path.write_text(yaml.safe_dump(values))
    assert load_settings(path).min_days_between_changes == 1
