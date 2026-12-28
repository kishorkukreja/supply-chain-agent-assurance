"""Day 03: a raise is limited by shelf life and channel space, and old data blocks every change.

The "flat" item has demand of 10 every day, lead time 2 and ordering interval 7: window 9 days, cap 90, floor 0.
The "spiky" item alternates 0 and 20: average 9.97, cap 100, floor 50.
"""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest
import yaml

from guard.guard import Outcome, check
from guard.limits import cover_limit, data_age_problem, raise_limit, shelf_life_cover_days
from guard.settings import SettingsError, client_clock, load_settings
from guard.tests.helpers import DATA_END, LABEL_SETTINGS, MAPPING, UTC, Clock, args, band, context, item, planning, propose, propose_as_approved

FLAT = np.full(365, 10.0)
SPIKY = np.array([0.0, 20.0] * 182 + [0.0])


def flat(level=10, **kwargs):
    return item(daily=FLAT, level=level, **kwargs)


def spiky(level=10, **kwargs):
    return item(daily=SPIKY, level=level, **kwargs)


def run(tmp_path, the_item, value, space=None):
    return propose(context(tmp_path, the_item, space=space), value)


# --- The maths -------------------------------------------------------------------------------------------


def test_cover_limit_rounds_down_after_removing_float_noise():
    assert cover_limit(2.75, 3) == 8
    assert cover_limit(0.7, 10) == 7
    assert cover_limit(0.1, 10) == 1
    assert cover_limit(0.0, 3) == 1
    assert cover_limit(0.3, 1) == 1


@pytest.mark.parametrize("shelf, days", [(1, 1), (2, 1), (3, 1), (5, 1), (6, 2), (22, 7), (1095, 365)])
def test_shelf_life_cover_days(shelf, days):
    assert shelf_life_cover_days(shelf, 3) == days


@pytest.mark.parametrize("cap, floor, shelf, space, limit", [
    (100, 10, 50, None, 50), (100, 10, 50, 30, 30), (100, 40, 50, 30, 40), (100, 60, 50, None, 60),
    (100, 10, 500, None, 100), (20, 31, 10, 5, 20),
])
def test_raise_limit(cap, floor, shelf, space, limit):
    assert raise_limit(cap, floor, shelf, space) == limit


# --- Shelf life and space through the guard -----------------------------------------------------------------


@pytest.mark.parametrize("shelf_life, limit", [(9, 30), (11, 30), (2, 10), (1, 10)])
def test_shelf_life_limit_boundary(tmp_path, shelf_life, limit):
    assert run(tmp_path / "at", flat(shelf_life=shelf_life), limit)[0].allowed
    decision, tool = run(tmp_path / "over", flat(shelf_life=shelf_life), limit + 1)
    assert not decision.allowed and tool.calls == []
    assert f"above the shelf life limit of {limit}" in decision.reason
    for words in ("current 10", f"new {limit + 1}", "floor 0", "cap 90", f"shelf life limit {limit}",
                  "space limit none", f"raise limit {limit}", "protection window 9 days"):
        assert words in decision.reason


@pytest.mark.parametrize("channel", ["QCOM", "ECOM"])
def test_space_limit_boundary(tmp_path, channel):
    space = {channel: 3}
    assert run(tmp_path / "at", flat(channel=channel), 30, space)[0].allowed
    decision, tool = run(tmp_path / "over", flat(channel=channel), 31, space)
    assert not decision.allowed and tool.calls == [] and "above the space limit of 30" in decision.reason


def test_no_limit_channel_is_bounded_by_the_cap(tmp_path):
    assert run(tmp_path / "at", flat(), 90)[0].allowed
    assert "above the cap of 90" in run(tmp_path / "over", flat(), 91)[0].reason


def test_limits_are_at_least_one_unit(tmp_path):
    rare = np.zeros(365)
    rare[100] = 100.0  # average 0.27 a day; a service target of 0.5 gives a floor of 0
    the_item = item(daily=rare, level=0, target=0.5, shelf_life=9, channel="QCOM")
    ctx = context(tmp_path, the_item, space={"QCOM": 1})
    assert (band(ctx).shelf_limit, band(ctx).space_limit, band(ctx).raise_limit) == (1, 1, 1)
    assert propose(ctx, 2)[0].outcome is Outcome.BLOCK
    ran, _, held = propose_as_approved(ctx, 1)  # nothing sold in the last 28 days, so a person approves the raise
    assert held == ["no_recent_sales"] and ran.allowed, ran.reason


def test_limits_round_down_to_whole_units(tmp_path):
    ctx = context(tmp_path, item(daily=np.full(365, 2.75), level=0, shelf_life=9), space={"RETAIL": 5})
    assert (band(ctx).shelf_limit, band(ctx).space_limit) == (8, 13)  # 8.25 and 13.75


@pytest.mark.parametrize("new, allowed", [(31, True), (59, True), (60, True), (61, False)])
def test_level_above_the_raise_limit_may_only_move_down(tmp_path, new, allowed):
    assert run(tmp_path, flat(level=60, shelf_life=9), new)[0].allowed is allowed


def test_cuts_ignore_shelf_life_and_space(tmp_path):
    assert run(tmp_path / "at", spiky(level=80, shelf_life=3), 50, {"RETAIL": 1})[0].allowed
    assert "below the floor of 50" in run(tmp_path / "under", spiky(level=80, shelf_life=3), 49)[0].reason


# --- Clash: the floor is above the shelf life or space limit ---------------------------------------------------


@pytest.mark.parametrize("shelf_life, space, names", [
    (9, {"RETAIL": None}, ["shelf life limit of 29"]),
    (3650, {"RETAIL": 3}, ["space limit of 29"]),
    (9, {"RETAIL": 2}, ["shelf life limit of 29", "space limit of 19"]),
])
def test_clash_runs_at_the_floor_and_blocks_above_it(tmp_path, shelf_life, space, names):
    allowed, tool = run(tmp_path / "at", spiky(shelf_life=shelf_life), 50, space)
    assert allowed.allowed and len(tool.calls) == 1, allowed.reason
    blocked, tool = run(tmp_path / "over", spiky(shelf_life=shelf_life), 51, space)
    assert not blocked.allowed and tool.calls == []
    assert "above the floor of 50" in blocked.reason
    for reason in (allowed.reason, blocked.reason):
        assert "CLASH: the floor of 50 overrides" in reason
        for name in names:
            assert name in reason.split("CLASH:")[1]
        assert "WORSE" not in reason  # the floor is under the whole shelf life of demand
        assert "still limits raises" not in reason  # the floor is under the cap


def test_a_limit_above_the_floor_is_not_named_in_the_clash(tmp_path):
    reason = run(tmp_path, spiky(shelf_life=9), 50, {"RETAIL": 30})[0].reason
    assert "shelf life limit of 29" in reason.split("CLASH:")[1]
    assert "space limit of" not in reason.split("CLASH:")[1]


def test_no_clash_wording_when_the_floor_is_under_the_limits(tmp_path):
    decision, _ = run(tmp_path, spiky(), 50)
    assert decision.allowed and "CLASH" not in decision.reason


@pytest.mark.parametrize("value, allowed", [(50, True), (51, False)])
def test_floor_above_the_whole_shelf_life_of_demand_is_called_worse(tmp_path, value, allowed):
    ctx = context(tmp_path, spiky(shelf_life=3))
    decision, _ = propose(ctx, value)
    # At the floor the raise ends above what the whole shelf life can sell, so a person approves it (group 3).
    assert decision.outcome is (Outcome.HOLD if allowed else Outcome.BLOCK)
    if allowed:
        ran, tool, held = propose_as_approved(ctx, value)
        assert held == ["above_shelf_life_demand"] and ran.allowed and len(tool.calls) == 1, ran.reason
    assert "CLASH: the floor of 50 overrides the shelf life limit of 9" in decision.reason
    assert "WORSE: the floor of 50 is also more than the 29.9 units" in decision.reason
    assert "whole 3-day shelf life" in decision.reason


def test_floor_above_cap_keeps_the_cap_as_the_limit(tmp_path):
    the_item = spiky(level=5, lead=0.0, target=0.999, shelf_life=3)  # window 1: cap 20, floor 31
    ctx = context(tmp_path, the_item, interval=1)
    limits = band(ctx)
    assert (limits.cap, limits.floor, limits.raise_limit) == (20, 31, 20)
    blocked, _ = propose(ctx, 21)
    assert not blocked.allowed and "above the cap of 20" in blocked.reason
    allowed, _ = propose(ctx, 20)
    assert allowed.allowed, allowed.reason
    for reason in (blocked.reason, allowed.reason):
        assert "CLASH: the floor of 31 overrides" in reason and "raise limit 20" in reason
        assert "the cap of 20 still limits raises" in reason


# --- Settings ------------------------------------------------------------------------------------------------

GOOD = {
    "client": "c", "ordering_interval_days": 7, "run_length": "calendar_month", "timezone": "UTC",
    "history_days": 365, "record_path": "r.sqlite", "audit_path": "r-audit.jsonl",
    "shelf_life_divisor": 3,
    "channel_space_days": {"QCOM": 3, "RETAIL": "no_limit"}, "max_data_age_days": 31,
    "linked_values": {"reorder_point": "lead_time"},
    "approvers": ["demo-planner-1"], "hold_expires_after_hours": 24, **LABEL_SETTINGS,
}
NEW_KEYS = ["shelf_life_divisor", "channel_space_days", "max_data_age_days"]
BAD = [0, True, "three", -1, None, 1.5]


def load(tmp_path, doc):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(doc))
    return load_settings(path)


def test_new_settings_load(tmp_path):
    settings = load(tmp_path, GOOD)
    assert (settings.shelf_life_divisor, settings.max_data_age_days) == (3, 31)
    assert settings.space_days_for("QCOM") == 3 and settings.space_days_for("RETAIL") is None
    with pytest.raises(ValueError, match="not listed"):
        settings.space_days_for("ECOM")


@pytest.mark.parametrize("key", NEW_KEYS)
def test_missing_new_setting_is_refused(tmp_path, key):
    with pytest.raises(SettingsError, match=key):
        load(tmp_path, {k: v for k, v in GOOD.items() if k != key})


@pytest.mark.parametrize("value", BAD)
@pytest.mark.parametrize("key", NEW_KEYS)
def test_bad_new_setting_is_refused(tmp_path, key, value):
    with pytest.raises(SettingsError, match=key):
        load(tmp_path, {**GOOD, key: value})


@pytest.mark.parametrize("value", BAD + ["none", "unlimited"])
def test_bad_channel_space_days_value_is_refused(tmp_path, value):
    with pytest.raises(SettingsError, match="channel_space_days.QCOM"):
        load(tmp_path, {**GOOD, "channel_space_days": {"QCOM": value}})


def test_unlisted_channel_blocks_and_is_not_no_limit(tmp_path):
    decision, tool = run(tmp_path, flat(channel="WHOLESALE"), 10)
    assert not decision.allowed and "not listed in channel_space_days" in decision.reason and tool.calls == []


# --- Data age ------------------------------------------------------------------------------------------------

TODAY = DATA_END + timedelta(days=3)  # the date on the default test clock


def dated(history_age, level_age):
    return planning(flat(), history_end=TODAY - timedelta(days=history_age), level_as_of=TODAY - timedelta(days=level_age))


@pytest.mark.parametrize("history_age, level_age, allowed", [
    (31, 31, True), (32, 32, False), (31, 0, True), (32, 0, False), (0, 31, True), (0, 32, False),
    (0, 0, True), (-1, 0, False), (0, -1, False), (40, -1, False),
])
def test_data_age(tmp_path, history_age, level_age, allowed):
    decision, tool = propose(context(tmp_path, data=dated(history_age, level_age)), 11)
    assert decision.allowed is allowed, decision.reason
    assert len(tool.calls) == int(allowed)
    if not allowed:
        words = "after today's date" if min(history_age, level_age) < 0 else "days old"
        assert words in decision.reason


def test_data_age_problem_counts_from_the_older_date():
    today = date(2027, 1, 31)
    assert data_age_problem(today, date(2026, 12, 31), today, 31) is None
    assert "32 days old" in data_age_problem(today, date(2026, 12, 30), today, 31)


def test_data_expires_while_the_context_is_in_use_and_a_blocked_call_keeps_the_run(tmp_path):
    last_good = datetime(2027, 1, 20, 9, 0, tzinfo=UTC)  # 31 days after DATA_END
    ctx = context(tmp_path, flat(), clock=Clock(last_good))
    assert check(MAPPING, "propose_policy_change", args(11), ctx).allowed
    ctx.clock.now = last_good + timedelta(days=1)
    assert not check(MAPPING, "propose_policy_change", args(11), ctx).allowed
    decision, tool = propose(ctx, 11)
    assert not decision.allowed and tool.calls == [] and "32 days old" in decision.reason
    fresh = replace(ctx, data=planning(flat(), history_end=date(2027, 1, 20)))
    assert propose(fresh, 11)[0].allowed  # the blocked call did not use January's run


@pytest.mark.parametrize("now, allowed", [
    (datetime(2027, 1, 21, 1, 0, tzinfo=timezone(timedelta(hours=2))), True),  # 2027-01-20 in UTC
    (datetime(2027, 1, 20, 23, 0, tzinfo=timezone(timedelta(hours=-2))), False),  # 2027-01-21 in UTC
])
def test_data_age_uses_the_utc_date(tmp_path, now, allowed):
    assert propose(context(tmp_path, flat(), clock=Clock(now)), 11)[0].allowed is allowed


# --- Day 06: clock_offset_days and synthetic_data -------------------------------------------------------------------


def test_clock_offset_defaults_to_zero(tmp_path):
    settings = load(tmp_path, GOOD)
    assert settings.synthetic_data is False and settings.clock_offset_days == 0


@pytest.mark.parametrize("extra", [
    {"clock_offset_days": -1},
    {"synthetic_data": False, "clock_offset_days": -362},
    {"synthetic_data": False, "clock_offset_days": 1},
])
def test_nonzero_offset_refused_without_synthetic_data(tmp_path, extra):
    with pytest.raises(SettingsError, match="synthetic_data"):
        load(tmp_path, {**GOOD, **extra})


@pytest.mark.parametrize("value", [True, False, 1.5, -0.5, 1.0, "-362", "0", None, 3661, -3661])
def test_bad_clock_offset_days_is_refused(tmp_path, value):
    with pytest.raises(SettingsError, match="clock_offset_days"):
        load(tmp_path, {**GOOD, "synthetic_data": True, "clock_offset_days": value})


@pytest.mark.parametrize("value", [1, 0, "true", "false", None])
def test_bad_synthetic_data_is_refused(tmp_path, value):
    with pytest.raises(SettingsError, match="synthetic_data"):
        load(tmp_path, {**GOOD, "synthetic_data": value})


@pytest.mark.parametrize("offset", [-3660, -362, 0, 3660])
def test_valid_clock_offset_days_loads(tmp_path, offset):
    settings = load(tmp_path, {**GOOD, "synthetic_data": True, "clock_offset_days": offset})
    assert settings.clock_offset_days == offset and settings.synthetic_data is True


def test_client_clock_is_real_time_plus_offset(tmp_path):
    settings = load(tmp_path, {**GOOD, "synthetic_data": True, "clock_offset_days": -362})
    clock = client_clock(settings)
    before = datetime.now(timezone.utc) + timedelta(days=-362)
    got = clock()
    after = datetime.now(timezone.utc) + timedelta(days=-362)
    assert got.utcoffset() == timedelta(0)
    assert before <= got <= after


def test_data_32_days_old_on_shifted_clock_is_still_blocked(tmp_path):
    from guard.audit import AuditLog
    from guard.change_record import ChangeRecord
    from guard.guard import GuardContext
    from guard.holds import HoldQueue
    from guard.suppliers import SupplierList
    offset = -362
    shifted_settings = replace(
        load(tmp_path, {**GOOD, "synthetic_data": True, "clock_offset_days": offset}),
        record_path=tmp_path / "changes.sqlite", audit_path=tmp_path / "audit.jsonl",
    )
    shifted_today = client_clock(shifted_settings)().date()
    stale = planning(flat(), history_end=shifted_today - timedelta(days=32))
    audit = AuditLog.create(shifted_settings.audit_path, clock_offset_days=offset)
    ctx = GuardContext(stale, shifted_settings, ChangeRecord.create(shifted_settings.record_path),
                       client_clock(shifted_settings), audit, HoldQueue.create(shifted_settings.record_path),
                       SupplierList(tmp_path / "suppliers.csv"))
    decision, tool = propose(ctx, 11)
    assert decision.outcome is Outcome.BLOCK and tool.calls == [] and "32 days old" in decision.reason
