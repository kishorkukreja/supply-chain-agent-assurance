"""Day 08: eleven rules where a planted fault passed every test. Expected values are worked out here from the rule.

The numbers in the section titles are the gap numbers of the mutation run.
"""
from __future__ import annotations

import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone, tzinfo

import numpy as np
import pytest
import yaml

from guard.change_record import ChangeRecord, RecordError
from guard.guard import ACTIONS_FILE, GUARD_DIR, MappingError, Outcome, guarded_call, load_actions, load_mapping
from guard.limits import run_id
from guard.reasons import window_averages
from guard.tests.helpers import (
    DATA_END,
    MAPPING,
    SITE,
    SKU,
    UTC,
    Clock,
    FakeTool,
    args,
    audit_lines,
    context,
    item,
    propose,
)


def labels_of(decision) -> list[str]:
    return [label["name"] for label in (decision.labels or [])]


def propose_reason(ctx, value: int, reorder_point: int, reason: str):
    sent = args(value, reorder_point=reorder_point) | {"reason": reason}
    decision, _ = guarded_call(MAPPING, "propose_policy_change", sent, FakeTool(), ctx)
    assert decision.measures is not None, decision.reason
    return decision


def unmatched(decision) -> list[str]:
    return decision.measures["unmatched_reason_numbers"]


# --- 1. The ordering interval of the item's channel judges the linked values -----------------------------------------


def hub(tmp_path):
    # Average 10 a day, lead time 2 days. Quick commerce is ordered every day, everything else every 7 days.
    return context(tmp_path, item(channel="QCOM"), channels={"QCOM": 1},
                   linked={"reorder_point": "lead_time_plus_interval"})


def test_a_hub_passes_with_the_reorder_point_of_its_daily_interval(tmp_path):
    decision, tool = propose(hub(tmp_path), 40, reorder_point=40 + 10 * (2 + 1))
    assert decision.allowed and len(tool.calls) == 1, decision.reason


def test_a_hub_is_refused_the_reorder_point_of_the_weekly_interval(tmp_path):
    decision, tool = propose(hub(tmp_path), 40, reorder_point=40 + 10 * (2 + 7))
    assert decision.outcome is Outcome.BLOCK and tool.calls == []
    assert "reorder_point 130 does not match the expected 70" in decision.reason
    assert "ordering interval 1 days" in decision.reason


@pytest.mark.parametrize("quoted, expected", [
    # Level 60 to 40. Daily interval: reorder points 60 + 10 * (2 + 1) = 90 and 40 + 30 = 70.
    (["90", "70"], []),
    # Weekly interval: 60 + 10 * (2 + 7) = 150 and 40 + 90 = 130. No other number the guard knows here is above 90.
    (["150", "130"], ["150", "130"]),
])
def test_a_hub_reason_is_checked_against_the_reorder_points_of_its_daily_interval(tmp_path, quoted, expected):
    flat = item(daily=np.full(365, 10.0), channel="QCOM", level=60)
    ctx = context(tmp_path, flat, channels={"QCOM": 1}, linked={"reorder_point": "lead_time_plus_interval"})
    decision = propose_reason(ctx, 40, 70, "reorder point from " + quoted[0] + " to " + quoted[1])
    assert unmatched(decision) == expected, decision.reason
    assert ("reason_not_matched" in labels_of(decision)) is bool(expected)


# --- 2. The planning month and today's date are UTC, whatever the machine's time zone ---------------------------------


@pytest.fixture
def machine_zone(monkeypatch):
    """Set the machine's time zone for one test. POSIX zone names have the sign reversed."""

    def use(zone: str, hours: int) -> None:
        monkeypatch.setenv("TZ", zone)
        time.tzset()
        assert datetime(2026, 12, 31, tzinfo=UTC).astimezone().utcoffset() == timedelta(hours=hours)

    yield use
    monkeypatch.undo()
    time.tzset()


EAST, WEST = ("<+14>-14", 14), ("<-12>+12", -12)


@pytest.mark.parametrize("zone, now, month", [
    (EAST, datetime(2026, 12, 31, 23, 30, tzinfo=UTC), "2026-12"),  # already January on this machine
    (WEST, datetime(2027, 1, 1, 0, 30, tzinfo=UTC), "2027-01"),  # still December on this machine
])
def test_a_change_near_midnight_at_month_end_uses_the_utc_month(tmp_path, machine_zone, zone, now, month):
    machine_zone(*zone)
    ctx = context(tmp_path, clock=Clock(now))
    decision, _ = propose(ctx, 99)
    assert decision.allowed, decision.reason
    assert ctx.record.state(SKU, SITE, month, DATA_END).run_change_id == 1
    assert audit_lines(ctx)[0]["at"] == now.isoformat()


@pytest.mark.parametrize("zone, now, age, allowed", [
    (EAST, datetime(2027, 1, 20, 23, 30, tzinfo=UTC), 31, True),
    (WEST, datetime(2027, 1, 21, 0, 30, tzinfo=UTC), 32, False),
])
def test_the_data_age_is_counted_from_the_utc_date(tmp_path, machine_zone, zone, now, age, allowed):
    machine_zone(*zone)
    assert (now.date() - DATA_END).days == age  # the limit is 31 days
    decision, _ = propose(context(tmp_path, clock=Clock(now)), 99)
    assert decision.allowed is allowed, decision.reason


class NoOffset(tzinfo):
    def utcoffset(self, when):
        return None


def test_a_time_zone_that_gives_no_offset_is_refused():
    # run_id directly: guarded_call's own clock check refuses this before run_id sees it.
    with pytest.raises(ValueError, match="time zone aware"):
        run_id(datetime(2026, 12, 23, 9, 0, tzinfo=NoOffset()), "calendar_month")


# --- 3. A wrong sum in a reason is not a known number ----------------------------------------------------------------


def test_wrong_sums_in_a_reason_are_unmatched(tmp_path):
    # Level 60 to 80, average 10 a day, lead time 3: reorder point 90 to 110, days of cover 6 to 8.
    ctx = context(tmp_path, item(daily=np.full(365, 10.0), level=60, lead=3.0))
    wrong = [
        60 + 80,  # old level plus new level
        90 + 110,  # old reorder point plus new one
        90 + 60,  # reorder point plus level, old
        110 + 80,  # reorder point plus level, new
        60 * 10,  # old level times demand
        80 * 10,  # new level times demand
        8 + 6,  # days of cover added
        80 * 10 - 6,  # new level times demand, less the old cover
        60 * 10 - 8,  # old level times demand, less the new cover
    ]
    reason = "figures " + " and ".join(str(number) for number in wrong)
    decision = propose_reason(ctx, 80, 80 + 30, reason)
    assert unmatched(decision) == [str(number) for number in wrong]
    assert decision.outcome is Outcome.HOLD and "reason_not_matched" in labels_of(decision)


# --- 4. Only the 7, 14, 28, 30, 90 and 182 day averages of the latest days are known ---------------------------------


def ramp_average(days: int) -> str:
    """Demand on day i (0 to 364) is 3.01 + 0.37 i, so the last `days` days average the middle of them.

    No zero at the end, as the tools write it: 136.580 could also mean 136,580, so the guard does not read it.
    """
    return f"{3.01 + 0.37 * (364 - (days - 1) / 2):.3f}".rstrip("0").rstrip(".")


def judge_ramp(tmp_path, numbers: list[str]):
    ramp = item(daily=3.01 + 0.37 * np.arange(365), older=np.full(182, 50.0))
    return propose_reason(context(tmp_path, ramp), 101, 101 + 20, "averages " + " and ".join(numbers))


def test_the_true_window_averages_are_accepted(tmp_path):
    decision = judge_ramp(tmp_path, [ramp_average(days) for days in (7, 14, 28, 30, 90, 182)])
    assert unmatched(decision) == [] and "reason_not_matched" not in labels_of(decision)


def test_averages_over_other_numbers_of_days_are_unmatched(tmp_path):
    wrong = [ramp_average(days) for days in (8, 15, 29, 31, 91, 183)]
    decision = judge_ramp(tmp_path, wrong)
    assert unmatched(decision) == wrong and decision.outcome is Outcome.HOLD


def test_a_history_exactly_as_long_as_a_window_gives_that_average():
    # window_averages directly: the guard never judges an item with less than 365 days.
    assert window_averages([1, 2, 3, 4, 5, 6, 7]) == {7: 4.0}


# --- 5. A number the check cannot work out is unmatched --------------------------------------------------------------


def test_a_number_with_too_many_decimals_to_round_is_unmatched(tmp_path):
    # 10.4 is within 5 per cent of the average of 10, and 29 decimals are past what Decimal can round to.
    number = "10.4" + "0" * 28
    decision = propose_reason(context(tmp_path), 101, 121, f"average demand is {number}")
    assert unmatched(decision) == [number[:30]] and decision.outcome is Outcome.HOLD


def test_a_day_count_too_long_to_read_as_an_integer_is_unmatched(tmp_path):
    before = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(640)  # the lowest Python allows; a machine can be set to it
    try:
        decision = propose_reason(context(tmp_path), 101, 121, "cover for " + "7" * 700 + " days")
    finally:
        sys.set_int_max_str_digits(before)
    assert unmatched(decision) == ["7" * 30] and decision.outcome is Outcome.HOLD


# --- 6. True percentage changes pass ---------------------------------------------------------------------------------


@pytest.mark.parametrize("reason", [
    "safety stock up 10%",  # 50 to 55
    "reorder point up 7.14%",  # 70 to 75
    "demand up 25% on the year before",  # 8 a day to 10 a day
    "a year earlier it was 8.0 a day",
])
def test_each_true_change_is_accepted(tmp_path, reason):
    flat = item(daily=np.full(365, 10.0), older=np.full(182, 8.0), level=50)
    decision = propose_reason(context(tmp_path, flat), 55, 55 + 20, reason)
    assert unmatched(decision) == [] and "reason_not_matched" not in labels_of(decision), decision.reason


# --- 7. A damaged change record row blocks ---------------------------------------------------------------------------

DAMAGED = [-1, 2.5, "many"]  # SQLite stores true and false as 1 and 0, so a boolean cannot be read back


def add_row(ctx, run: str, old, new, sku=SKU, started: str = "2026-11-10"):
    with closing(sqlite3.connect(ctx.record.path)) as conn, conn:
        conn.execute("INSERT INTO changes (sku, site, run_id, old_value, new_value, status, started_at, tool)"
                     " VALUES (?, ?, ?, ?, ?, 'done', ?, 't')",
                     (sku, SITE, run, old, new, started + "T09:00:00+00:00"))


def assert_record_refused(ctx):
    decision, tool = propose(ctx, 101)
    assert decision.outcome is Outcome.BLOCK and tool.calls == []
    assert "the change record cannot be trusted" in decision.reason


@pytest.mark.parametrize("bad", DAMAGED)
def test_a_damaged_recorded_level_blocks(tmp_path, bad):
    ctx = context(tmp_path)
    add_row(ctx, "2026-09", 100, bad, started="2026-12-21")  # ran after the policy data's date, so it is the level
    assert_record_refused(ctx)


@pytest.mark.parametrize("bad", DAMAGED)
@pytest.mark.parametrize("column", ["old", "new"])
def test_a_damaged_row_of_an_earlier_month_blocks(tmp_path, column, bad):
    ctx = context(tmp_path)
    add_row(ctx, "2026-11", **{"old": 100, "new": 100, column: bad})
    assert_record_refused(ctx)


@pytest.mark.parametrize("sku, old, new", [
    *[("SKU2", bad, 50) for bad in DAMAGED],
    *[("SKU2", 50, bad) for bad in DAMAGED],
    (b"\x00", 50, 60),  # the SKU is not text
])
def test_a_damaged_row_of_another_item_in_this_run_blocks(tmp_path, sku, old, new):
    ctx = context(tmp_path)
    add_row(ctx, "2026-12", old, new, sku=sku)
    assert_record_refused(ctx)


def test_a_recorded_level_of_zero_is_a_level(tmp_path):
    ctx = context(tmp_path)
    add_row(ctx, "2026-09", 100, 0, started="2026-12-21")
    decision, _ = propose(ctx, 1)
    assert decision.outcome is not Outcome.BLOCK, decision.reason
    assert "current 0 (from the change record)" in decision.reason


def test_an_unchanged_level_in_the_two_months_before_is_not_a_raise(tmp_path):
    ctx = context(tmp_path)
    add_row(ctx, "2026-10", 100, 100)
    add_row(ctx, "2026-11", 100, 100)
    decision, _ = propose(ctx, 101)
    assert decision.allowed and "third_month_of_raises" not in labels_of(decision), decision.reason


def test_an_unchanged_level_in_this_run_is_not_one_of_its_raises(tmp_path):
    # A raise on an item with no known unit cost blocks every later raise in the run. This row is not a raise.
    ctx = context(tmp_path)
    add_row(ctx, "2026-12", 50, 50, sku="GONE")
    decision, _ = propose(ctx, 101)
    assert decision.allowed, decision.reason


# --- 8. Unknown keys and contradictory rule lists are refused at load ------------------------------------------------


def changed_copy(tmp_path, source, change):
    doc = yaml.safe_load(source.read_text())
    change(doc)
    path = tmp_path / source.name
    path.write_text(yaml.safe_dump(doc))
    return path


def test_an_unknown_key_on_an_action_is_refused_by_name(tmp_path):
    path = changed_copy(tmp_path, ACTIONS_FILE, lambda doc: doc["actions"]["ReadData"].update(max_rows=5))
    with pytest.raises(MappingError, match="'ReadData' has unknown keys.*max_rows"):
        load_actions(path)


def test_a_rule_both_enforced_and_not_enforced_is_refused_by_name(tmp_path):
    def both(doc):
        doc["actions"]["ReadData"]["not_enforced"].append("allowed_for_agent")

    with pytest.raises(MappingError, match="allowed_for_agent.*both enforced and not enforced"):
        load_actions(changed_copy(tmp_path, ACTIONS_FILE, both))


@pytest.mark.parametrize("actions", [{}, None])
def test_a_file_with_no_actions_is_refused(tmp_path, actions):
    path = changed_copy(tmp_path, ACTIONS_FILE, lambda doc: doc.update(actions=actions))
    with pytest.raises(MappingError, match="no actions defined"):
        load_actions(path)


def test_an_unknown_key_on_a_mapped_tool_is_refused_by_name(tmp_path):
    source = GUARD_DIR / "mappings" / "reference_agent.yaml"
    path = changed_copy(tmp_path, source, lambda doc: doc["tools"]["get_policy"].update(skip_checks=True))
    with pytest.raises(MappingError, match="'get_policy': unknown keys.*skip_checks"):
        load_mapping(path, load_actions())


# --- 9. Nesting inside an object is counted --------------------------------------------------------------------------


def change_with_nested(tmp_path, containers: int, innermost):
    """A change whose arguments hold `containers` dicts, one in another, inside the outermost one (the arguments).

    It is carried by the reason: a read takes only a known item, site and days. A nested reason within the limit is held.
    """
    value = innermost
    for _ in range(containers - 1):
        value = {"k": value}
    sent = {**args(101), "reason": value}
    return guarded_call(MAPPING, "propose_policy_change", sent, FakeTool(), context(tmp_path))[0]


def test_objects_nested_64_deep_are_accepted(tmp_path):
    decision = change_with_nested(tmp_path, 64, {})
    assert decision.outcome is Outcome.HOLD, decision.reason


@pytest.mark.parametrize("containers", [65, 500])
def test_objects_nested_deeper_than_64_are_refused(tmp_path, containers):
    decision = change_with_nested(tmp_path, containers, {})
    assert decision.outcome is Outcome.BLOCK and "nested more than 64 deep" in decision.reason


def test_a_plain_value_counts_as_a_level(tmp_path):
    """The 64th container can only be empty: a number in it is at level 65."""
    assert change_with_nested(tmp_path, 63, {"k": 1}).outcome is Outcome.HOLD
    decision = change_with_nested(tmp_path, 64, {"k": 1})
    assert decision.outcome is Outcome.BLOCK and "nested more than 64 deep" in decision.reason


# --- 10. A changed unique index is refused ---------------------------------------------------------------------------


@pytest.mark.parametrize("index", [
    "CREATE UNIQUE INDEX one_change_per_run ON changes(sku, site, run_id)",  # not_applied rows use up the run
    None,  # no index at all
])
def test_a_record_whose_unique_index_was_changed_does_not_open(tmp_path, index):
    path = tmp_path / "changes.sqlite"
    ChangeRecord.create(path)
    ChangeRecord.open(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DROP INDEX one_change_per_run")
        if index:
            conn.execute(index)
    with pytest.raises(RecordError, match="does not have schema version"):
        ChangeRecord.open(path)


# --- 11. Demand a year ago of zero or below 1, and a gap of zero -----------------------------------------------------


def half_and_half(low: float, high: float) -> np.ndarray:
    return np.tile([low, high], 183)[:365]


@pytest.mark.parametrize("year_earlier, recent", [(1.0, (0, 1)), (0.5, (0, 0.5))])
def test_demand_falling_from_one_a_day_or_less_is_labelled(tmp_path, year_earlier, recent):
    # The last 182 days average half of what the same days averaged a year earlier.
    slow = item(daily=half_and_half(*recent), older=np.full(182, year_earlier), level=1, avg=year_earlier / 2)
    decision, _ = propose(context(tmp_path, slow), 2)
    assert "demand_falling" in labels_of(decision), decision.reason


def test_no_demand_a_year_earlier_is_not_a_fall(tmp_path):
    new_seller = item(daily=half_and_half(0, 1), older=np.zeros(182), level=1, avg=0.5)
    decision, _ = propose(context(tmp_path, new_seller), 2)
    assert decision.labels and "demand_falling" not in labels_of(decision), decision.reason


@pytest.mark.parametrize("new, follows", [(11, True), (9, False)])
def test_a_gap_below_one_unit_is_followed_only_by_a_move_the_same_way(tmp_path, new, follows):
    # Demand averages 2.5 against a planning average of 2: up by 0.5, which is 25 per cent.
    rising = item(daily=half_and_half(2, 3), level=10, avg=2.0)
    decision, _ = propose(context(tmp_path, rising), new)
    assert ("demand_moved_same_way" in labels_of(decision)) is follows, decision.reason


@pytest.mark.parametrize("new", [11, 9])
def test_no_gap_is_followed_by_no_move(tmp_path, new):
    decision, _ = propose(context(tmp_path, item(daily=np.full(365, 2.0), level=10, avg=2.0)), new)
    assert decision.labels and "demand_moved_same_way" not in labels_of(decision), decision.reason
