"""Can a demand read made while the clock ran ahead count as fresh later? The rule: a read within 24 hours before asking."""
from dataclasses import replace
from datetime import timedelta

import pytest

from guard.guard import Outcome, guarded_call
from guard.tests.helpers import DEC_2026, SITE, Clock, FakeTool, held_for
from guard.tests.test_demand_read_days import RULE
from guard.tests.test_outside_read import HOUR, agent, ctx_of, propose

WRITER = agent("writer", "team-a")


def world(tmp_path, ahead):
    """At DEC_2026 the clock runs `ahead`. The agent reads 28 days of demand, and then the clock is put right."""
    ctx = ctx_of(tmp_path, clock=Clock(DEC_2026 + ahead))
    ctx = replace(ctx, settings=replace(ctx.settings, demand_read=RULE))
    read(ctx)
    ctx.clock.now = DEC_2026
    return ctx


def read(ctx, sku="SKU1"):
    decision, _ = guarded_call(WRITER, "get_demand_history", {"sku": sku, "site": SITE, "days": 28}, FakeTool(), ctx)
    assert decision.allowed


def must_wait(ctx):
    decision, tool = propose(ctx, mapping=WRITER)
    assert decision.outcome is Outcome.HOLD and tool.calls == [], f"RAN WITH NO PERSON: {decision.reason[-120:]}"
    assert "demand_not_read" in held_for(decision)


@pytest.mark.parametrize("ahead, asked", [(20 * HOUR, 40 * HOUR), (timedelta(days=3), timedelta(days=3, minutes=1))])
def test_a_read_older_than_a_day_counts_after_a_quiet_spell(tmp_path, ahead, asked):
    ctx = world(tmp_path, ahead)
    ctx.clock.now = DEC_2026 + asked
    must_wait(ctx)


def test_the_same_with_other_calls_in_the_last_day_only(tmp_path):
    ctx = world(tmp_path, timedelta(days=3))
    ctx.clock.now = DEC_2026 + timedelta(days=2, hours=12)
    read(ctx, "SKU2")
    ctx.clock.now = DEC_2026 + timedelta(days=3, minutes=1)
    must_wait(ctx)


def test_control_a_call_soon_after_the_clock_is_right_stops_the_search(tmp_path):
    ctx = world(tmp_path, timedelta(days=3))
    read(ctx, "SKU2")
    ctx.clock.now = DEC_2026 + timedelta(days=3, minutes=1)
    must_wait(ctx)


def test_control_the_clock_was_right_all_along(tmp_path):
    ctx = world(tmp_path, timedelta(0))
    ctx.clock.now = DEC_2026 + 40 * HOUR
    must_wait(ctx)


def test_control_the_read_does_not_count_while_it_is_still_in_the_future(tmp_path):
    ctx = world(tmp_path, 20 * HOUR)
    ctx.clock.now = DEC_2026 + HOUR
    must_wait(ctx)
