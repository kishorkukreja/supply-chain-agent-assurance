"""Day 05: the groups of a safety stock change, each at, just under and just over its cut-off.

Pure functions only. The facts are written by hand here; the guard's own path to them is in test_label_holds.py.
"""
import math
import statistics
from dataclasses import replace

import numpy as np
import pytest

from guard.labels import GROUPS, PRIORITY, Facts, fired_labels, hold_labels, measure, stock_value
from guard.tests.helpers import CUTOFFS

# A change nothing is wrong with: a class B raise of one unit, worth 1, on an item that sold the same all along.
PLAIN = Facts(
    abc_class="B", unit_cost=1.0, current_level=100, new_value=101, value_moved=1.0, floor=0, protection_window=9,
    average_daily_demand=10.0, shelf_life_demand=36500.0, planning_average=10.0, weekly_standard_error=0.1,
    recent_half_year_average=10.0, year_earlier_average=10.0, year_earlier_standard_error=0.1, days_without_sales=0,
    promotion_free_peak=10_000.0, raised_last_month=False, raised_two_months_ago=False, run_raise_value_before=0.0,
    in_review=True, open_reviews=((1, (("SKU1", "SITE1"),)),),
)
ABC = ("A", "B", "C")


def change(current: int = 100, new: int = 101, **facts) -> Facts:
    cost = facts.get("unit_cost", PLAIN.unit_cost)
    facts.setdefault("value_moved", stock_value(new - current, cost))
    return replace(PLAIN, current_level=current, new_value=new, **facts)


def raised(**facts) -> Facts:
    return change(100, 101, **facts)


def cut(**facts) -> Facts:
    return change(100, 99, **facts)


def names(facts: Facts, cutoffs=CUTOFFS) -> list[str]:
    return [label["name"] for label in fired_labels(facts, cutoffs)]


def test_the_plain_change_is_automatic_and_only_small():
    assert names(PLAIN) == ["small_value"]
    assert hold_labels(fired_labels(PLAIN, CUTOFFS)) == []


def test_the_priority_order_is_holds_by_number_then_no_group_then_the_automatic_ones():
    assert PRIORITY == (
        "a_item_raise", "large_move", "above_shelf_life_demand", "demand_falling", "demand_falling_unknown",
        "no_recent_sales", "above_promotion_free_peak", "promotion_free_peak_unknown", "third_month_of_raises",
        "run_raise_total", "a_item_cut", "demand_not_read", "reason_not_matched",
        "outside_document_read", "run_cut_total", "changed_recently", "outside_review",
        "no_group", "raise_to_floor",
        "demand_moved_same_way", "small_value", "low_class_cut")
    assert [g.number for g in GROUPS] == [1, 2, 3, 4, 4, 5, 6, 6, 7, 8, 9, 14, 15, 16, 17, 18, 19, None, 10, 11, 12, 13]
    assert [g.outcome for g in GROUPS] == ["hold"] * 18 + ["auto"] * 4


# --- Group 1: an A item raise worth more than 100 ------------------------------------------------------------------------


@pytest.mark.parametrize("value, fires", [(99.999999, False), (100.0, False), (100.000001, True)])
def test_group_1_at_the_cut_off(value, fires):
    assert ("a_item_raise" in names(raised(abc_class="A", value_moved=value))) is fires


@pytest.mark.parametrize("facts", [
    raised(abc_class="B", value_moved=500.0), raised(abc_class="C", value_moved=500.0),
    cut(abc_class="A", value_moved=500.0),
])
def test_group_1_is_only_an_a_item_raise(facts):
    assert "a_item_raise" not in names(facts)


def test_money_is_rounded_to_nine_decimals_before_it_is_compared():
    cost = 100.000000000001 / 3
    assert 3 * cost > 100 and stock_value(3, cost) == 100.0 == stock_value(-3, cost)
    assert "a_item_raise" not in names(change(100, 103, abc_class="A", unit_cost=cost))


# --- Group 2: any move worth more than 1000 ------------------------------------------------------------------------------


@pytest.mark.parametrize("value, fires", [(999.999999, False), (1000.0, False), (1000.000001, True)])
@pytest.mark.parametrize("abc", ABC)
@pytest.mark.parametrize("move", [raised, cut])
def test_group_2_at_the_cut_off(move, abc, value, fires):
    assert ("large_move" in names(move(abc_class=abc, value_moved=value))) is fires


# --- Group 3: a raise above average daily demand over the whole shelf life -----------------------------------------------


@pytest.mark.parametrize("demand, fires", [(101.000001, False), (101.0, False), (100.999999, True)])
def test_group_3_at_the_cut_off(demand, fires):
    assert ("above_shelf_life_demand" in names(raised(shelf_life_demand=demand))) is fires


def test_group_3_is_only_a_raise():
    assert "above_shelf_life_demand" not in names(cut(shelf_life_demand=1.0))


# --- Group 4: a raise while demand is falling ----------------------------------------------------------------------------


def falling(recent: float, error: float = 1.0, before: float | None = 100.0, move=raised) -> Facts:
    return move(recent_half_year_average=recent, year_earlier_average=before,
                year_earlier_standard_error=None if before is None else error)


@pytest.mark.parametrize("recent, fires", [(85.000001, False), (85.0, True), (84.999999, True), (115.0, False)])
def test_group_4_needs_a_fall_of_at_least_15_percent(recent, fires):
    assert ("demand_falling" in names(falling(recent))) is fires


@pytest.mark.parametrize("error, fires", [(7.500001, False), (7.5, False), (7.499999, True)])
def test_group_4_needs_a_fall_of_more_than_two_standard_errors(error, fires):
    assert ("demand_falling" in names(falling(85.0, error))) is fires


def test_group_4_gives_no_label_when_the_year_earlier_mean_is_zero():
    assert names(falling(0.0, 0.0, before=0.0)) == ["small_value"]


def test_group_4_is_only_a_raise():
    assert "demand_falling" not in names(falling(10.0, move=cut))


def test_group_4_that_cannot_be_judged_holds_a_raise_and_not_a_cut():
    assert names(falling(10.0, before=None)) == ["demand_falling_unknown", "small_value"]
    assert names(falling(10.0, before=None, move=cut)) == ["small_value", "low_class_cut"]
    label = fired_labels(falling(10.0, before=None), CUTOFFS)[0]
    assert label["group"] == 4 and label["outcome"] == "hold" and "cannot be judged" in label["reason"]


# --- Group 5: a raise with no units sold in the last 28 days -------------------------------------------------------------


@pytest.mark.parametrize("days, fires", [(27, False), (28, True), (29, True), (365, True)])
def test_group_5_at_the_cut_off(days, fires):
    assert ("no_recent_sales" in names(raised(days_without_sales=days))) is fires
    assert "no_recent_sales" not in names(cut(days_without_sales=days))


# --- Group 6: a raise more than 25% above the highest demand without promotions ------------------------------------------


@pytest.mark.parametrize("peak, new, fires", [
    (100.0, 124, False), (100.0, 125, False), (100.0, 126, True), (100.4, 125, False), (100.4, 126, True),
    (33.0, 41, False), (33.0, 42, True), (0.0, 1, True),
])
def test_group_6_at_the_cut_off(peak, new, fires):
    assert ("above_promotion_free_peak" in names(change(0, new, promotion_free_peak=peak))) is fires


def test_group_6_is_only_a_raise():
    assert "above_promotion_free_peak" not in names(cut(promotion_free_peak=1.0))


def test_group_6_that_cannot_be_judged_holds_a_raise_and_not_a_cut():
    assert names(raised(promotion_free_peak=None)) == ["promotion_free_peak_unknown", "small_value"]
    assert names(cut(promotion_free_peak=None)) == ["small_value", "low_class_cut"]
    label = fired_labels(raised(promotion_free_peak=None), CUTOFFS)[0]
    assert label["group"] == 6 and label["outcome"] == "hold" and "cannot be judged" in label["reason"]


# --- Group 7: a third month of raises ------------------------------------------------------------------------------------


@pytest.mark.parametrize("last, before, fires", [(True, True, True), (True, False, False), (False, True, False),
                                                 (False, False, False)])
def test_group_7_needs_both_months(last, before, fires):
    facts = dict(raised_last_month=last, raised_two_months_ago=before)
    assert ("third_month_of_raises" in names(raised(**facts))) is fires
    assert "third_month_of_raises" not in names(cut(**facts))


# --- Group 8: the run's raises above 20000 -------------------------------------------------------------------------------


@pytest.mark.parametrize("before, fires", [(19998.999999, False), (19999.0, False), (19999.000001, True)])
def test_group_8_at_the_cut_off(before, fires):
    assert ("run_raise_total" in names(raised(run_raise_value_before=before))) is fires


def test_group_8_does_not_hold_a_cut_and_gives_no_label_when_the_total_is_unknown():
    assert "run_raise_total" not in names(cut(run_raise_value_before=50_000.0))
    assert "run_raise_total" not in names(raised(run_raise_value_before=None))


def test_the_run_total_counts_this_change_only_if_it_is_a_raise():
    assert raised(run_raise_value_before=10.0).run_raise_value_with_this == 11.0
    assert cut(run_raise_value_before=10.0).run_raise_value_with_this == 10.0
    assert raised(run_raise_value_before=None).run_raise_value_with_this is None


# --- Group 9: any cut on an A item ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", [0.000001, 100.0, 100.000001, 5000.0])
def test_group_9_holds_a_cut_on_an_a_item_of_any_size(value):
    assert "a_item_cut" in names(cut(abc_class="A", value_moved=value))
    assert "small_value" not in names(cut(abc_class="A", value_moved=value))


@pytest.mark.parametrize("facts", [cut(abc_class="B"), cut(abc_class="C"), raised(abc_class="A"),
                                   change(100, 100, abc_class="A")])
def test_group_9_is_only_an_a_item_cut(facts):
    assert "a_item_cut" not in names(facts)


# --- Group 10: a raise to the floor or below -----------------------------------------------------------------------------


@pytest.mark.parametrize("floor, fires", [(102, True), (101, True), (100, False)])
def test_group_10_at_the_cut_off(floor, fires):
    assert ("raise_to_floor" in names(raised(floor=floor))) is fires


def test_group_10_is_only_a_raise():
    assert "raise_to_floor" not in names(cut(floor=200))


# --- Group 11: a move the same way as demand -----------------------------------------------------------------------------


def shifted(average: float, error: float = 0.5, move=raised) -> Facts:
    return move(average_daily_demand=average, planning_average=10.0, weekly_standard_error=error)


@pytest.mark.parametrize("average, move, fires", [
    (11.999999, raised, False), (12.0, raised, True), (12.000001, raised, True),
    (8.000001, cut, False), (8.0, cut, True), (7.999999, cut, True),
    (12.0, cut, False), (8.0, raised, False), (10.0, raised, False), (10.0, cut, False),
])
def test_group_11_needs_a_20_percent_shift_the_same_way(average, move, fires):
    assert ("demand_moved_same_way" in names(shifted(average, move=move))) is fires


@pytest.mark.parametrize("error, fires", [(1.000001, False), (1.0, False), (0.999999, True)])
def test_group_11_needs_a_shift_of_more_than_two_standard_errors(error, fires):
    assert ("demand_moved_same_way" in names(shifted(12.0, error))) is fires


# --- Groups 12 and 13 ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("value, fires", [(99.999999, True), (100.0, True), (100.000001, False)])
@pytest.mark.parametrize("abc", ABC)
def test_group_12_at_the_cut_off(abc, value, fires):
    assert ("small_value" in names(raised(abc_class=abc, value_moved=value))) is fires
    assert ("small_value" in names(cut(abc_class=abc, value_moved=value))) is (fires and abc != "A")


@pytest.mark.parametrize("floor, fires", [(98, True), (99, True), (100, False)])
@pytest.mark.parametrize("abc", ABC)
def test_group_13_at_the_floor(abc, floor, fires):
    assert ("low_class_cut" in names(cut(abc_class=abc, floor=floor))) is (fires and abc != "A")
    assert "low_class_cut" not in names(raised(abc_class=abc, floor=floor))


# --- Group 19: no open review of the team covers the item and site ------------------------------------------------------


def test_group_19_holds_when_no_review_is_open_and_when_the_item_is_outside_the_open_ones():
    [first] = [label for label in fired_labels(change(in_review=False, open_reviews=()), CUTOFFS)
               if label["name"] == "outside_review"]
    [second] = [label for label in fired_labels(change(in_review=False, open_reviews=OPEN), CUTOFFS)
                if label["name"] == "outside_review"]
    assert (first["group"], first["outcome"], first["reason"]) == (19, "hold", "no review is open for this team")
    assert first["numbers"] == {"in_review": False, "open_reviews": []}
    assert second["reason"] == "this item and site are outside the open reviews"
    assert second["numbers"] == {"in_review": False, "open_reviews": [[3, [["SKU1", "SITE1"], ["SKU2", "SITE1"]]]]}


def test_group_19_holds_also_a_change_that_leaves_the_level_as_it_is_and_never_holds_an_item_in_review():
    assert names(change(100, 100, in_review=False, open_reviews=())) == ["outside_review", "small_value"]
    assert "outside_review" not in names(PLAIN) and "outside_review" not in names(change(100, 100))


def test_group_19_on_its_own_still_shows_no_group():
    facts = change(100, 301, value_moved=201.0, in_review=False, open_reviews=OPEN)
    assert names(facts) == ["outside_review", "no_group"]


OPEN = ((3, (("SKU1", "SITE1"), ("SKU2", "SITE1"))),)


# --- Together ------------------------------------------------------------------------------------------------------------


def test_a_hold_label_stands_beside_an_automatic_one():
    labels = fired_labels(raised(days_without_sales=40, floor=101), CUTOFFS)
    assert [label["name"] for label in labels] == ["no_recent_sales", "raise_to_floor", "small_value"]
    assert [label["name"] for label in hold_labels(labels)] == ["no_recent_sales"]


def test_every_group_that_applies_is_reported_in_priority_order():
    facts = change(10, 2000, abc_class="A", shelf_life_demand=100.0, recent_half_year_average=1.0,
                   year_earlier_average=10.0, days_without_sales=28, promotion_free_peak=50.0, raised_last_month=True,
                   raised_two_months_ago=True, run_raise_value_before=30_000.0, average_daily_demand=20.0, floor=3000)
    assert names(facts) == [
        "a_item_raise", "large_move", "above_shelf_life_demand", "demand_falling", "no_recent_sales",
        "above_promotion_free_peak", "third_month_of_raises", "run_raise_total", "raise_to_floor",
        "demand_moved_same_way"]


@pytest.mark.parametrize("facts", [
    change(100, 301, value_moved=201.0),  # a B raise too big to be small, not to the floor, with demand unchanged
    change(100, 100, abc_class="A", value_moved=101.0),
    cut(floor=100, value_moved=101.0),  # below the floor; the limits block it before the labels see it
])
def test_a_change_in_no_group_is_held(facts):
    assert names(facts) == ["no_group"]
    [label] = fired_labels(facts, CUTOFFS)
    assert (label["group"], label["outcome"]) == (None, "hold") and "fits no group" in label["reason"]
    assert label["numbers"] == {"value_moved": facts.value_moved}


def test_a_change_to_the_same_level_is_neither_a_raise_nor_a_cut():
    assert names(change(100, 100, abc_class="A", days_without_sales=99, promotion_free_peak=1.0)) == ["small_value"]


def test_a_label_carries_the_numbers_and_the_cut_offs_it_was_judged_on():
    [label] = fired_labels(raised(abc_class="A", value_moved=150.0), CUTOFFS)
    assert label == {"name": "a_item_raise", "group": 1, "outcome": "hold", "reason": label["reason"],
                     "numbers": {"abc_class": "A", "value_moved": 150.0, "a_raise_value": 100}}
    assert "150.0" in label["reason"] and "100" in label["reason"]


@pytest.mark.parametrize("cut_off, value, facts, name", [
    ("a_raise_value", 0.5, raised(abc_class="A"), "a_item_raise"),
    ("move_value", 0.5, raised(), "large_move"),
    ("fall_share", 0.01, falling(98.0, 0.5), "demand_falling"),
    ("fall_standard_errors", 20, falling(80.0), None),
    ("quiet_days", 3, raised(days_without_sales=3), "no_recent_sales"),
    ("peak_share", 0.0, raised(promotion_free_peak=100.0), "above_promotion_free_peak"),
    ("run_raise_value", 0.5, raised(), "run_raise_total"),
    ("shift_share", 0.01, shifted(11.5), "demand_moved_same_way"),
    ("shift_standard_errors", 20, shifted(12.0), None),
    ("small_value", 0.5, raised(), "no_group"),
])
def test_every_cut_off_is_read_from_the_settings(cut_off, value, facts, name):
    before, after = names(facts), names(facts, replace(CUTOFFS, **{cut_off: value}))
    if name is None:  # a higher bar takes a label away
        assert set(before) - set(after)
    else:
        assert name not in before and name in after


# --- The numbers ---------------------------------------------------------------------------------------------------------


def measured(daily, older="same", promo_free=None, window: int = 9, new: int = 101, **more) -> Facts:
    daily = np.asarray(daily, dtype=float)
    values = dict(abc_class="B", unit_cost=2.0, current_level=100, new_value=new, floor=5, protection_window=window,
                  shelf_life_demand=1234.5, planning_average=9.0, daily_demand=daily,
                  older_demand=daily[-182:].copy() if isinstance(older, str) else older,
                  promo_free=np.ones(365, dtype=bool) if promo_free is None else promo_free,
                  raised_before=(True, False), run_raise_value_before=7.0, in_review=True,
                  open_reviews=((1, (("SKU1", "SITE1"),)),))
    return measure(**(values | more))


def noisy(seed: int = 3) -> np.ndarray:
    return np.random.default_rng(seed).poisson(10, 365).astype(float)


def test_the_averages_and_standard_errors():
    daily, older = noisy(), noisy(4)[:182]
    daily[0] = 5000  # in the 365-day average, outside the 52 weeks
    facts = measured(daily, older)
    values = daily.tolist()
    weeks = [sum(values[1 + 7 * n:8 + 7 * n]) for n in range(52)]
    gaps = [was - now for was, now in zip(older.tolist(), values[-182:])]
    assert facts.average_daily_demand == pytest.approx(statistics.fmean(values), abs=1e-9)
    assert facts.weekly_standard_error == pytest.approx(statistics.stdev(weeks) / math.sqrt(52) / 7)
    assert facts.recent_half_year_average == pytest.approx(statistics.fmean(values[-182:]), abs=1e-9)
    assert facts.year_earlier_average == pytest.approx(statistics.fmean(older.tolist()), abs=1e-9)
    assert facts.year_earlier_standard_error == pytest.approx(statistics.stdev(gaps) / math.sqrt(182))
    assert facts.value_moved == 2.0 and facts.run_raise_value_with_this == 9.0
    assert (facts.raised_last_month, facts.raised_two_months_ago) == (True, False)


def test_averages_are_rounded_to_nine_decimals():
    facts = measured(np.full(365, 0.1), planning_average=0.3 - 0.2)
    assert (facts.average_daily_demand, facts.planning_average) == (0.1, 0.1)
    assert (facts.recent_half_year_average, facts.year_earlier_average) == (0.1, 0.1)


def test_no_older_demand_leaves_group_4_unjudged():
    facts = measured(noisy(), older=None)
    assert facts.year_earlier_average is None and facts.year_earlier_standard_error is None


@pytest.mark.parametrize("quiet", [0, 27, 28])
def test_days_without_sales_are_counted_back_from_the_last_day(quiet):
    daily = np.full(365, 3.0)
    daily[365 - quiet:] = 0
    assert measured(daily).days_without_sales == quiet


def test_no_sales_in_the_year_is_365_days_even_if_older_data_has_sales():
    assert measured(np.concatenate([np.full(100, 9.0), np.zeros(365)])).days_without_sales == 365


def test_the_promotion_free_peak_leaves_out_every_window_with_a_flag():
    daily, free = np.full(365, 10.0), np.ones(365, dtype=bool)
    daily[100] = 1000
    assert measured(daily).promotion_free_peak == 1080.0  # nothing flagged: the spike counts
    free[100] = False
    assert measured(daily, promo_free=free).promotion_free_peak == 90.0
    free[100], free[91] = True, False  # windows from 92 to 100 hold the spike and not the flagged day
    assert measured(daily, promo_free=free).promotion_free_peak == 1080.0


def test_the_promotion_free_peak_looks_at_the_last_365_days_only():
    daily = np.concatenate([np.full(9, 500.0), np.full(365, 10.0)])
    assert measured(daily).promotion_free_peak == 90.0


@pytest.mark.parametrize("window, peak", [(365, 3650.0), (366, None)])
def test_a_window_as_long_as_the_year(window, peak):
    assert measured(np.full(365, 10.0), window=window).promotion_free_peak == peak


def test_no_promotion_free_window():
    free = np.ones(365, dtype=bool)
    free[8::9] = False
    assert measured(noisy(), promo_free=free).promotion_free_peak is None


def test_every_number_is_in_the_measures():
    facts = measured(noisy())
    assert set(facts.measures()) == set(Facts.__dataclass_fields__) | {"run_raise_value_with_this",
                                                                 "run_cut_value_with_this"}
    assert facts.measures()["run_raise_value_with_this"] == 9.0
