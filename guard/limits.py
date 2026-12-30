"""Limit maths for ChangeSafetyStock (days 02 and 03). Pure functions: no files, no clock, no client names or numbers.

The limits come from each item's own demand and lead time, never from a percentage:
- protection window = lead time + ordering interval, rounded up to whole days
- cap   = the highest total demand in any run of consecutive days as long as the window, at least 1 unit
- floor = z(service target) x sample standard deviation of daily demand x sqrt(window), rounded up
- shelf life limit = average daily demand x (shelf life / divisor, at least 1 day), rounded down, at least 1
- space limit = average daily demand x the channel's days of cover, rounded down, at least 1
- raise limit = the cap, lowered to the shelf life and space limits, but never below the floor unless the cap is
It also says when the guard's data is too old to judge any change.
"""
from __future__ import annotations

import math
import re
from datetime import date, datetime, timezone
from statistics import NormalDist

import numpy as np

SUPPORTED_RUN_LENGTHS = ("calendar_month",)
# Sums of fractional demand pick up float noise (0.1 x 10 = 0.9999999999999999). Round before floor or ceil.
_DECIMALS = 9


def protection_window(lead_time_days: float, interval_days: int) -> int:
    window = math.ceil(round(lead_time_days + interval_days, _DECIMALS))
    if window < 1:
        raise ValueError(f"protection window must be at least 1 day, got {window}")
    return window


def demand_cap(daily: np.ndarray, window: int) -> int:
    """Highest total demand in any `window` consecutive days, rounded down to whole units, at least 1."""
    if window < 1 or window > len(daily):
        raise ValueError(f"window of {window} days does not fit {len(daily)} days of history")
    sums = np.convolve(np.asarray(daily, dtype=float), np.ones(window), mode="valid")
    return max(1, math.floor(round(float(sums.max()), _DECIMALS)))


def cover_limit(avg_daily: float, days: int) -> int:
    """`days` of average daily demand, rounded down to whole units, at least 1."""
    return max(1, math.floor(round(avg_daily * days, _DECIMALS)))


def shelf_life_cover_days(shelf_life_days: int, divisor: int) -> int:
    """The days of cover shelf life allows: the whole days in shelf life / divisor, at least 1."""
    return max(1, shelf_life_days // divisor)


def raise_limit(cap: int, floor: int, shelf_limit: int, space_limit: int | None) -> int:
    """The highest level a raise may reach. space_limit None means the channel has no space limit."""
    tightest = shelf_limit if space_limit is None else min(shelf_limit, space_limit)
    return min(cap, max(floor, tightest))


def data_age_problem(today: date, history_end: date, level_as_of: date, max_age_days: int) -> str | None:
    """None if both data dates are usable on `today`, else the reason. The older date sets the age."""
    for name, day in (("demand history ends on", history_end), ("current levels are dated", level_as_of)):
        if day > today:
            return f"the guard's {name} {day}, after today's date {today} (UTC), so the data cannot be trusted"
    age = (today - min(history_end, level_as_of)).days
    if age > max_age_days:
        return (f"the guard's data is {age} days old (demand history ends {history_end}, current levels dated "
                f"{level_as_of}, today is {today} UTC); the most allowed is {max_age_days} days")
    return None


def formula_floor(daily: np.ndarray, window: int, service_target: float) -> int:
    """Standard safety stock: z x sample standard deviation (ddof=1) x sqrt(window), rounded up."""
    if not 0.5 <= service_target < 1:
        raise ValueError(f"service target must be at least 0.5 and below 1, got {service_target}")
    z = NormalDist().inv_cdf(service_target)
    sd = float(np.std(np.asarray(daily, dtype=float), ddof=1))
    return max(0, math.ceil(round(z * sd * math.sqrt(window), _DECIMALS)))


def whole_units(value: object) -> int | None:
    """A whole, non-negative number as an int, or None. 420 and 420.0 pass; "420", True, NaN and 420.5 do not."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and math.isfinite(value) and value.is_integer() and value >= 0:
        return int(value)
    return None


def judge_change(current: int, new: int, cap: int, floor: int, shelf_limit: int, space_limit: int | None) -> str | None:
    """None if the move is allowed, else a plain reason with the numbers.

    A raise is blocked only if it ends above both the current level and the raise limit; a cut only if it ends
    below both the current level and the floor. So a level already outside the limits can still move towards them.
    """
    limit = raise_limit(cap, floor, shelf_limit, space_limit)
    if new > current and new > limit:
        return f"raise from {current} to {new} is above the {_binding(limit, cap, floor, shelf_limit, space_limit)}"
    if new < current and new < floor:
        return f"cut from {current} to {new} is below the floor of {floor} (standard safety stock formula)"
    return None


def _binding(limit: int, cap: int, floor: int, shelf_limit: int, space_limit: int | None) -> str:
    """Names the limit that sets the raise limit. The cap wins a tie."""
    if limit == cap:
        return f"cap of {cap} (highest demand in any protection window)"
    if limit == floor and floor > (shelf_limit if space_limit is None else min(shelf_limit, space_limit)):
        return f"floor of {floor} (the standard safety stock formula sets the raise limit here)"
    names = [name for name, value in (("shelf life limit", shelf_limit), ("space limit", space_limit)) if value == limit]
    return f"{' and '.join(names)} of {limit}"


def run_id(now: datetime, run_length: str) -> str:
    """The planning run a moment falls in, in UTC. A datetime without a time zone is rejected."""
    if run_length not in SUPPORTED_RUN_LENGTHS:
        raise ValueError(f"run length {run_length!r} is not supported; only 'calendar_month' is")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("the guard's clock must return a time zone aware datetime")
    utc = now.astimezone(timezone.utc)
    return f"{utc.year:04d}-{utc.month:02d}"


def is_run_id(text: object) -> bool:
    """True if `text` is what run_id writes: a four digit year, a dash and a month from 01 to 12, in ASCII digits."""
    return isinstance(text, str) and re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", text) is not None


def previous_run(run: str) -> str:
    """The calendar month before a run, "2027-01" giving "2026-12"."""
    year, month = map(int, run.split("-"))
    return f"{year - 1:04d}-12" if month == 1 else f"{year:04d}-{month - 1:02d}"
