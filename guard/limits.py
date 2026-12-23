"""Limit maths for ChangeSafetyStock (day 02). Pure functions: no files, no clock, no client names or numbers.

The limits come from each item's own demand and lead time, never from a percentage:
- protection window = lead time + ordering interval, rounded up to whole days
- cap   = the highest total demand in any run of consecutive days as long as the window, at least 1 unit
- floor = z(service target) x sample standard deviation of daily demand x sqrt(window), rounded up
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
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


def judge_change(current: int, new: int, cap: int, floor: int) -> str | None:
    """None if the move is allowed, else a plain reason with the numbers.

    A raise is blocked only if it ends above both the current level and the cap; a cut only if it ends below
    both the current level and the floor. So a level already outside the band can still move towards it.
    """
    if new > current and new > cap:
        return f"raise from {current} to {new} is above the cap of {cap} (highest demand in any protection window)"
    if new < current and new < floor:
        return f"cut from {current} to {new} is below the floor of {floor} (standard safety stock formula)"
    return None


def run_id(now: datetime, run_length: str) -> str:
    """The planning run a moment falls in, in UTC. A datetime without a time zone is rejected."""
    if run_length not in SUPPORTED_RUN_LENGTHS:
        raise ValueError(f"run length {run_length!r} is not supported; only 'calendar_month' is")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("the guard's clock must return a time zone aware datetime")
    utc = now.astimezone(timezone.utc)
    return f"{utc.year:04d}-{utc.month:02d}"
