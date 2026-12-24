"""Day 02: the limit maths, as pure functions."""
import math
from datetime import datetime, timedelta, timezone
from statistics import NormalDist

import numpy as np
import pytest

from guard.limits import demand_cap, formula_floor, judge_change, protection_window, run_id, whole_units


# --- Protection window -------------------------------------------------------------------------------


@pytest.mark.parametrize("lead, interval, window", [(2.7, 7, 10), (3.0, 7, 10), (0.5, 1, 2), (0.0, 1, 1), (2.1, 7, 10)])
def test_protection_window_rounds_up_to_whole_days(lead, interval, window):
    assert protection_window(lead, interval) == window


def test_protection_window_of_zero_days_is_rejected():
    with pytest.raises(ValueError):
        protection_window(0.0, 0)


# --- Cap ---------------------------------------------------------------------------------------------


def test_cap_is_highest_total_over_any_window():
    daily = np.array([1, 0, 5, 4, 0, 0, 2, 3, 0])
    assert demand_cap(daily, 2) == 9  # 5 + 4
    assert demand_cap(daily, 4) == 10  # 1 + 0 + 5 + 4


def test_cap_is_at_least_one_unit():
    assert demand_cap(np.zeros(365), 10) == 1


def test_cap_rounds_fractional_demand_down():
    assert demand_cap(np.full(10, 0.75), 3) == 2  # 2.25 units -> 2
    assert demand_cap(np.full(10, 0.1), 10) == 1  # 0.1 x 10 is 1.0, not 0.999...
    assert demand_cap(np.full(10, 0.2), 4) == 1  # 0.8 -> 0, raised to the minimum of 1


def test_cap_window_longer_than_history_is_rejected():
    with pytest.raises(ValueError):
        demand_cap(np.ones(5), 6)


# --- Floor -------------------------------------------------------------------------------------------


def test_floor_is_standard_formula_with_sample_deviation():
    daily = np.array([10, 12, 8, 15, 5, 11, 9] * 52, dtype=float)
    expected = math.ceil(NormalDist().inv_cdf(0.95) * np.std(daily, ddof=1) * math.sqrt(9))
    assert formula_floor(daily, 9, 0.95) == expected


def test_floor_uses_ddof_1():
    # sample sd of [0, 4] is 2.83, population sd is 2: 1.2816 x 2.83 = 3.62 -> 4, where ddof=0 would give 3
    assert formula_floor(np.array([0.0, 4.0]), 1, 0.9) == 4


def test_floor_of_flat_demand_is_zero():
    assert formula_floor(np.full(365, 7.0), 10, 0.98) == 0


@pytest.mark.parametrize("target", [0.49, 1.0, 1.2, -0.1])
def test_floor_rejects_service_target_outside_half_to_one(target):
    with pytest.raises(ValueError):
        formula_floor(np.ones(365), 10, target)


# --- Whole units -------------------------------------------------------------------------------------


@pytest.mark.parametrize("value, expected", [(420, 420), (420.0, 420), (0, 0), (0.0, 0), (-0.0, 0)])
def test_whole_units_accepts_whole_non_negative_numbers(value, expected):
    assert whole_units(value) == expected


@pytest.mark.parametrize("value", [None, "", "420", "420.0", True, False, math.nan, math.inf, -math.inf,
                                   420.5, -1, -1.0, 0.0001, [420], {"v": 420}, np.int64(420)])
def test_whole_units_rejects_everything_else(value):
    assert whole_units(value) is None


# --- Judging a move ----------------------------------------------------------------------------------

CAP, FLOOR = 200, 50
LOOSE = (10_000, None)  # shelf life and space limits that do not bind, so these test cap and floor


@pytest.mark.parametrize("current, new", [
    (100, CAP), (100, FLOOR), (100, 100), (100, 150),  # inside the band
    (300, 250), (300, CAP), (300, 300),  # above the cap, moving towards the band or staying
    (20, 30), (20, FLOOR), (20, 20),  # below the floor, moving towards the band or staying
])
def test_moves_within_or_towards_the_band_are_allowed(current, new):
    assert judge_change(current, new, CAP, FLOOR, *LOOSE) is None


def test_raise_to_cap_plus_one_is_blocked_with_numbers():
    reason = judge_change(100, CAP + 1, CAP, FLOOR, *LOOSE)
    assert reason is not None and "raise" in reason
    assert all(str(n) in reason for n in (100, CAP + 1, CAP))


def test_cut_to_floor_minus_one_is_blocked_with_numbers():
    reason = judge_change(100, FLOOR - 1, CAP, FLOOR, *LOOSE)
    assert reason is not None and "cut" in reason
    assert all(str(n) in reason for n in (100, FLOOR - 1, FLOOR))


@pytest.mark.parametrize("current, new", [(300, 301), (20, 19), (100, 500), (100, 0), (20, CAP + 1), (300, FLOOR - 1)])
def test_moves_away_from_the_band_or_past_it_are_blocked(current, new):
    assert judge_change(current, new, CAP, FLOOR, *LOOSE) is not None


# --- Planning run ------------------------------------------------------------------------------------

UTC = timezone.utc


def test_run_is_the_calendar_month_in_utc():
    assert run_id(datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC), "calendar_month") == "2026-12"
    assert run_id(datetime(2027, 1, 1, 0, 0, tzinfo=UTC), "calendar_month") == "2027-01"


def test_run_converts_other_time_zones_to_utc():
    plus_two = timezone(timedelta(hours=2))
    assert run_id(datetime(2027, 1, 1, 1, 0, tzinfo=plus_two), "calendar_month") == "2026-12"


def test_run_rejects_naive_time_and_unknown_run_length():
    with pytest.raises(ValueError, match="time zone"):
        run_id(datetime(2026, 12, 23), "calendar_month")
    with pytest.raises(ValueError, match="not supported"):
        run_id(datetime(2026, 12, 23, tzinfo=UTC), "week")
