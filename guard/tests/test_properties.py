"""Day 02 property test: for any demand history and any sequence of proposals across several months,
the level never moves past the cap or the floor, and no SKU and site changes twice in one run."""
import tempfile
from datetime import datetime
from pathlib import Path

import numpy as np
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from guard.guard import item_band
from guard.limits import run_id
from guard.tests.helpers import UTC, Clock, FakeTool, context, item, propose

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


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    daily=histories(),
    lead=st.integers(0, 60).map(lambda tenths: tenths / 10),
    target=st.sampled_from([0.5, 0.9, 0.95, 0.98, 0.999]),
    interval=st.sampled_from([1, 7]),
    data=st.data(),
)
def test_no_sequence_of_proposals_breaks_the_band(daily, lead, target, interval, data):
    with tempfile.TemporaryDirectory() as folder:
        probe = item(daily=daily, lead=lead, target=target)
        ctx = context(Path(folder), probe, interval=interval, clock=Clock(START))
        band = item_band(probe, ctx.settings)
        level = data.draw(st.integers(0, 3 * band.cap + 5), label="starting level")
        ctx = context(Path(folder) / "run", item(daily=daily, lead=lead, target=target, level=level),
                      interval=interval, clock=Clock(START))
        changes_per_run: dict[str, int] = {}
        for _ in range(data.draw(st.integers(1, 25), label="steps")):
            if data.draw(st.booleans(), label="next month"):
                ctx.clock.now = next_month(ctx.clock.now)
            anchor = data.draw(st.sampled_from(["cap", "floor", "level", "any", "invalid"]), label="anchor")
            if anchor == "invalid":
                value = data.draw(INVALID, label="value")
            elif anchor == "any":
                value = data.draw(st.integers(0, 10 * band.cap), label="value")
            else:
                base = {"cap": band.cap, "floor": band.floor, "level": level}[anchor]
                value = max(0, base + data.draw(st.integers(-3, 3), label="delta"))
                if data.draw(st.booleans(), label="as float"):
                    value = float(value)
            previous = level
            decision, tool = propose(ctx, value, tool=FakeTool())
            if decision.allowed:
                level = int(tool.calls[0]["safety_stock"])
                run = run_id(ctx.clock.now, "calendar_month")
                changes_per_run[run] = changes_per_run.get(run, 0) + 1
            else:
                assert tool.calls == []
            assert isinstance(level, int) and level >= 0
            assert level <= max(previous, band.cap), decision.reason
            assert level >= min(previous, band.floor), decision.reason
            assert all(count <= 1 for count in changes_per_run.values())


def test_small_repeated_raises_stop_at_the_cap(tmp_path):
    start = item()
    ctx = context(tmp_path, start, clock=Clock(START))
    band = item_band(start, ctx.settings)
    level = band.floor
    ctx = context(tmp_path / "run", item(level=level), clock=Clock(START))
    for _ in range(band.cap - band.floor + 10):
        decision, _ = propose(ctx, level + 1)
        if decision.allowed:
            level += 1
        assert not propose(ctx, level + 1)[0].allowed  # and never twice in one month
        ctx.clock.now = next_month(ctx.clock.now)
    assert level == band.cap
