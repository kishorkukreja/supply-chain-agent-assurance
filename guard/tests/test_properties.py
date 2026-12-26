"""Property test (days 02 and 03): for any demand history, shelf life, space limit and sequence of proposals
across several months, the level never moves past the raise limit or the floor, no SKU and site changes twice
in one run, and data older than the limit blocks. No allowed set has a reorder point that does not match its safety
stock, and a matching set inside the limits passes. Every call leaves audit lines that agree with its verdict."""
import math
import tempfile
from dataclasses import replace
from datetime import datetime, timedelta
from statistics import NormalDist
from pathlib import Path

import numpy as np
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from guard.guard import item_band
from guard.limits import run_id
from guard.tests.helpers import UTC, Clock, FakeTool, audit_lines, context, item, planning, propose

START = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
INVALID = st.sampled_from([None, "", "420", True, float("nan"), float("inf"), 12.5, -1])


def next_month(now: datetime) -> datetime:
    return now.replace(year=now.year + now.month // 12, month=now.month % 12 + 1)


@st.composite
def histories(draw):
    seed = draw(st.integers(0, 2**32 - 1))
    mean = draw(st.sampled_from([0.0, 0.3, 2.0, 10.0, 60.0]))
    zero_share = draw(st.sampled_from([0.0, 0.5, 0.95]))
    rng = np.random.default_rng(seed)
    daily = rng.poisson(mean, 365).astype(float)
    daily[rng.random(365) < zero_share] = 0
    if draw(st.booleans()):
        daily = daily * 0.5  # fractional demand
    return daily


def expected_limits(daily, lead, target, interval, shelf_life, space_days):
    """(raise limit, floor, cap), worked out here without the guard's code."""
    window = math.ceil(round(lead + interval, 9))
    cap = max(1, math.floor(round(max(sum(daily[i:i + window]) for i in range(len(daily) - window + 1)), 9)))
    mean = sum(daily) / len(daily)
    sd = math.sqrt(sum((q - mean) ** 2 for q in daily) / (len(daily) - 1))
    floor = max(0, math.ceil(round(NormalDist().inv_cdf(target) * sd * math.sqrt(window), 9)))
    covers = [max(1, shelf_life // 3)] + ([] if space_days is None else [space_days])
    tightest = min(max(1, math.floor(round(mean * days, 9))) for days in covers)
    return min(cap, max(floor, tightest)), floor, cap


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    daily=histories(),
    lead=st.integers(0, 60).map(lambda tenths: tenths / 10),
    target=st.sampled_from([0.5, 0.9, 0.95, 0.98, 0.999]),
    interval=st.sampled_from([1, 7]),
    shelf_life=st.sampled_from([1, 2, 3, 5, 10, 30, 365, 1095]),
    space_days=st.one_of(st.none(), st.integers(1, 30)),
    avg=st.integers(0, 100_000).map(lambda thousandths: thousandths / 1000),  # the client's planning average
    data=st.data(),
)
def test_no_sequence_of_proposals_breaks_the_band(daily, lead, target, interval, shelf_life, space_days, avg, data):
    limit, floor, cap = expected_limits(daily.tolist(), lead, target, interval, shelf_life, space_days)
    start_level = data.draw(st.integers(0, 3 * cap + 5), label="starting level")
    changes: list[tuple] = []  # (date the change ran, new level)

    def refreshed(now):
        """The data as the guard would load it: each date 0 to 33 days old, with the true level on that date."""
        history_end = now.date() - timedelta(days=data.draw(st.integers(0, 33), label="demand age"))
        level_as_of = now.date() - timedelta(days=data.draw(st.integers(0, 33), label="level age"))
        level_then = next((value for day, value in reversed(changes) if day <= level_as_of), start_level)
        row = item(daily=daily, lead=lead, target=target, level=level_then, shelf_life=shelf_life, avg=avg)
        age = (now.date() - min(history_end, level_as_of)).days
        return planning(row, history_end=history_end, level_as_of=level_as_of), age

    with tempfile.TemporaryDirectory() as folder:
        loaded, age = refreshed(START)
        ctx = context(Path(folder), data=loaded, interval=interval, clock=Clock(START), space={"RETAIL": space_days})
        level = start_level
        changes_per_run: dict[str, int] = {}
        for _ in range(data.draw(st.integers(1, 25), label="steps")):
            if data.draw(st.booleans(), label="next month"):
                ctx.clock.now = next_month(ctx.clock.now)
                loaded, age = refreshed(ctx.clock.now)
                ctx = replace(ctx, data=loaded)
            anchor = data.draw(st.sampled_from(["limit", "cap", "floor", "level", "any", "invalid"]), label="anchor")
            if anchor == "invalid":
                value = data.draw(INVALID, label="value")
            elif anchor == "any":
                value = data.draw(st.integers(0, 10 * cap), label="value")
            else:
                base = {"limit": limit, "cap": cap, "floor": floor, "level": level}[anchor]
                value = max(0, base + data.draw(st.integers(-3, 3), label="delta"))
                if data.draw(st.booleans(), label="as float"):
                    value = float(value)
            previous = level
            # worked out here, without the guard's code; an invalid value has no right reorder point
            right = 0 if anchor == "invalid" else math.ceil(round(value + avg * lead, 9))
            kind = data.draw(st.sampled_from(["right", "near", "far"]), label="reorder point")
            if kind == "right":
                reorder_point = right
            elif kind == "near":
                reorder_point = max(0, right + data.draw(st.integers(-3, 3), label="reorder delta"))
            else:
                reorder_point = data.draw(st.integers(0, 10 * cap + 10_000), label="reorder value")
            free = changes_per_run.get(run_id(ctx.clock.now, "calendar_month"), 0) == 0
            logged_before = len(audit_lines(ctx))
            decision, tool = propose(ctx, value, tool=FakeTool(), reorder_point=reorder_point)
            lines = audit_lines(ctx)[logged_before:]
            assert [line["event"] for line in lines] == (["decision", "outcome"] if tool.calls else ["decision"])
            assert lines[0]["outcome"] == decision.outcome.value
            if anchor != "invalid" and kind == "right" and floor <= value <= limit and age <= 31 and free:
                assert decision.allowed, decision.reason
            if decision.allowed:
                assert abs(tool.calls[0]["reorder_point"] - right) <= 1, decision.reason
            if age > 31:
                assert not decision.allowed
            if decision.allowed:
                level = int(tool.calls[0]["safety_stock"])
                changes.append((ctx.clock.now.date(), level))
                run = run_id(ctx.clock.now, "calendar_month")
                changes_per_run[run] = changes_per_run.get(run, 0) + 1
            else:
                assert tool.calls == []
            assert isinstance(level, int) and level >= 0
            assert level <= max(previous, limit), decision.reason
            assert level >= min(previous, floor), decision.reason
            assert all(count <= 1 for count in changes_per_run.values())


def test_small_repeated_raises_stop_at_the_cap(tmp_path):
    """The policy level lags one change behind, so after a change only the change record holds the true level."""
    start = item()
    ctx = context(tmp_path, start, clock=Clock(START))
    band = item_band(start, ctx.settings)
    level = band.floor
    ctx = context(tmp_path / "run", item(level=level), clock=Clock(START))
    last_change = None  # (date it ran, level before it), only for a change made in the previous month
    for _ in range(band.cap - band.floor + 10):
        decision, _ = propose(ctx, level + 1)
        if last_change is not None:
            assert f"current {level} (from the change record)" in decision.reason
        last_change = None
        if decision.allowed:
            last_change = (ctx.clock.now.date(), level)
            level += 1
        assert not propose(ctx, level + 1)[0].allowed  # and never twice in one month
        ctx.clock.now = next_month(ctx.clock.now)
        yesterday = ctx.clock.now.date() - timedelta(days=1)
        # With no change last month the old level date would be too old, so there the policy data has caught up.
        level_as_of, policy_level = last_change or (yesterday, level)
        ctx = replace(ctx, data=planning(item(level=policy_level), history_end=yesterday, level_as_of=level_as_of))
    assert level == band.cap
