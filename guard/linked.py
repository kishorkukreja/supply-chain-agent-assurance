"""Values linked to safety stock (day 03). Pure functions: no files, no clock, no client names or numbers.

A planning system holds values worked out from safety stock, such as the reorder point. Changing safety stock alone
leaves them wrong, so a change must come with them and they must match. The guard only judges: it never fills in or
corrects a value. The formulas are a fixed set in code; a client's settings say which one each value uses:
- lead_time               = safety stock + average daily demand x lead time, rounded up
- lead_time_plus_interval = safety stock + average daily demand x (lead time + ordering interval), rounded up
"""
from __future__ import annotations

import math

from guard.limits import whole_units

LINKED_VALUES = ("reorder_point", "min_level", "max_level", "target_level")
LINKED_FORMULAS = ("lead_time", "lead_time_plus_interval")
TOLERANCE_UNITS = 1
COMPONENT_TOLERANCE = 0.001


def linked_value(formula: str, safety_stock: int, avg_daily: float, lead_time_days: float, interval_days: int) -> int:
    if formula not in LINKED_FORMULAS:
        raise ValueError(f"unknown linked value formula {formula!r}")
    days = lead_time_days if formula == "lead_time" else lead_time_days + interval_days
    # safety_stock is whole, so it can stay outside the ceil, and a huge one cannot overflow a float.
    return safety_stock + math.ceil(round(avg_daily * days, 9))


def linked_problem(sent: dict, expected: dict[str, int]) -> str | None:
    """None if `sent` holds exactly the expected values, each in whole units and close enough, else the reason."""
    missing, extra = sorted(set(expected) - set(sent)), sorted(set(sent) - set(expected))
    if missing or extra:
        return (f"the mapping's linked values are not the client's: missing {', '.join(missing) or 'none'}, "
                f"extra {', '.join(extra) or 'none'}")
    for name, wanted in expected.items():
        value = whole_units(sent[name])
        if value is None:
            return f"{name} must be a whole, non-negative number; got {sent[name]!r}, expected {wanted}"
        if abs(value - wanted) > TOLERANCE_UNITS:
            return f"{name} {value} does not match the expected {wanted} (allowed difference {TOLERANCE_UNITS} unit)"
    return None


def component_problem(sent: dict, reference: dict[str, float]) -> str | None:
    """None if every component matches the guard's own copy, else the reason."""
    for name, own in reference.items():
        value = sent.get(name)
        number = _finite(value)
        if number is None:
            return f"{name} must be a finite number; got {value!r}, the guard's copy is {own}"
        if round(abs(number - own), 9) > COMPONENT_TOLERANCE:
            return f"{name} {value} differs from the guard's copy {own} by more than {COMPONENT_TOLERANCE}"
    return None


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None
