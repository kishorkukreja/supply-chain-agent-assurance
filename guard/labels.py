"""Labels on a safety stock change (day 05). Pure functions: no files, no clock, no client names or numbers.

A change that passes the limits gets a label from every group it falls in. One hold label, or no label at all, means a
named person has to approve it. Otherwise it runs. The groups, their order and whether each one holds are fixed here.
Only the cut-offs are client settings. `measure` works out every number once, from the guard's own data, the change
record and the proposed value. Group 15 also reads the agent's reason, and holds when a number in it cannot be matched.
Group 16 holds every change after the agent or its team read a document written outside the company.
Group 19 holds every change to an item and site that no open review of the agent's team covers (guard/reviews.py).
The limits (guard/limits.py) come first.

Money and averages are rounded to 9 decimals before they are compared, as in limits.py.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any, Callable

import numpy as np

HOLD, AUTO = "hold", "auto"
ABC_CLASSES = ("A", "B", "C")
YEAR_DAYS = 365
HALF_YEAR_DAYS = 182  # group 4 compares the last 182 days with the same days 365 days earlier
WEEKS = 52
_DECIMALS = 9


@dataclass(frozen=True)
class Cutoffs:
    """The numbers a client sets (label_cutoffs in its settings). Money is in the unit cost's own currency unit."""

    a_raise_value: float  # group 1
    move_value: float  # group 2
    fall_share: float  # group 4
    fall_standard_errors: float  # group 4
    quiet_days: int  # group 5
    peak_share: float  # group 6
    run_raise_value: float  # group 8
    run_cut_value: float  # group 17
    shift_share: float  # group 11
    shift_standard_errors: float  # group 11
    small_value: float  # group 12


@dataclass(frozen=True)
class Facts:
    """Everything the group rules need about one change. It is also what the audit log records as `measures`."""

    abc_class: str
    unit_cost: float
    current_level: int
    new_value: int
    value_moved: float  # |new - current| x unit cost
    floor: int
    protection_window: int
    average_daily_demand: float  # the last 365 days
    shelf_life_demand: float  # average daily demand x the whole shelf life
    planning_average: float  # the client's own daily average
    weekly_standard_error: float  # of the daily average, from 52 weekly totals
    recent_half_year_average: float  # the last 182 days
    year_earlier_average: float | None  # None: the same days a year earlier are not all there
    year_earlier_standard_error: float | None  # of the difference between the two averages
    days_without_sales: int  # whole days, ending at the last day of history, with no units sold
    promotion_free_peak: float | None  # highest demand in a window with no promotion or event; None: no such window
    raised_last_month: bool  # in the calendar month before this one
    raised_two_months_ago: bool
    run_raise_value_before: float | None  # other raises in this run; None: a unit cost is not known
    in_review: bool  # an open review of the team covers this item and site; no default, so it cannot be forgotten
    open_reviews: tuple[tuple[int, tuple[tuple[str, str], ...]], ...]  # each open review of the team: id, (sku, site)s
    demand_read: bool | None = None  # True/False when the client requires a demand read; None: not required
    demand_read_hours: int | None = None  # the client's max_age_hours; None when not required
    demand_read_min_days: int | None = None  # the client's min_days; None when not required
    reason_blank: bool = False
    reason_too_long: bool = False
    unmatched_reason_numbers: tuple[str, ...] | list[str] = ()
    reason_has_no_number: bool = False  # no number in the reason matches the guard's data
    outside_documents: tuple[str, ...] | list[str] = ()  # outside documents the agent or its team read in time
    outside_hold_hours: int | None = None  # None: the client lists no documents
    run_cut_value_before: float | None = 0.0  # other cuts in this run; None: a unit cost is not known
    days_since_last_change: float | None = None  # not rounded; negative: it starts in the future; None: never changed
    min_days_between_changes: int | None = None

    @property
    def is_raise(self) -> bool:
        return self.new_value > self.current_level

    @property
    def is_cut(self) -> bool:
        return self.new_value < self.current_level

    @property
    def run_raise_value_with_this(self) -> float | None:
        if self.run_raise_value_before is None:
            return None
        return _round(self.run_raise_value_before + (self.value_moved if self.is_raise else 0))

    @property
    def run_cut_value_with_this(self) -> float | None:
        if self.run_cut_value_before is None:
            return None
        return _round(self.run_cut_value_before + (self.value_moved if self.is_cut else 0))

    def measures(self) -> dict[str, Any]:
        data = {**asdict(self), "run_raise_value_with_this": self.run_raise_value_with_this,
                "run_cut_value_with_this": self.run_cut_value_with_this}
        data["unmatched_reason_numbers"] = list(self.unmatched_reason_numbers)
        data["outside_documents"] = list(self.outside_documents)
        data["open_reviews"] = _plain(self.open_reviews)
        return data


def measure(
    *, abc_class: str, unit_cost: float, current_level: int, new_value: int, floor: int, protection_window: int,
    shelf_life_demand: float, planning_average: float, daily_demand: np.ndarray, older_demand: np.ndarray | None,
    promo_free: np.ndarray, raised_before: tuple[bool, bool], run_raise_value_before: float | None,
    in_review: bool, open_reviews: tuple[tuple[int, tuple[tuple[str, str], ...]], ...],
    demand_read: bool | None = None, demand_read_hours: int | None = None, demand_read_min_days: int | None = None,
    reason_blank: bool = False, reason_too_long: bool = False, unmatched_reason_numbers: tuple[str, ...] = (),
    reason_has_no_number: bool = False,
    outside_documents: tuple[str, ...] = (), outside_hold_hours: int | None = None,
    run_cut_value_before: float | None = 0.0, days_since_last_change: float | None = None,
    min_days_between_changes: int | None = None,
) -> Facts:
    """Work out every number once.

    `daily_demand` ends at the last day of history and holds at least 365 days. `older_demand` is the 182 days that are
    365 days before the last 182, oldest first. `promo_free` marks which of the last 365 days had no promotion or event.
    """
    year = np.asarray(daily_demand, dtype=float)[-YEAR_DAYS:]
    recent = year[-HALF_YEAR_DAYS:]
    weekly = year[-7 * WEEKS:].reshape(WEEKS, 7).sum(axis=1)
    year_earlier = error = None
    if older_demand is not None:
        older = np.asarray(older_demand, dtype=float)
        year_earlier = _round(older.mean())
        error = float(np.std(older - recent, ddof=1) / math.sqrt(HALF_YEAR_DAYS))
    sold = np.nonzero(year)[0]
    return Facts(
        abc_class=abc_class, unit_cost=float(unit_cost), current_level=current_level, new_value=new_value,
        value_moved=stock_value(new_value - current_level, unit_cost), floor=floor, protection_window=protection_window,
        average_daily_demand=_round(year.mean()), shelf_life_demand=shelf_life_demand,
        planning_average=_round(planning_average),
        weekly_standard_error=float(np.std(weekly, ddof=1) / math.sqrt(WEEKS) / 7),
        recent_half_year_average=_round(recent.mean()), year_earlier_average=year_earlier,
        year_earlier_standard_error=error,
        days_without_sales=YEAR_DAYS - 1 - int(sold[-1]) if len(sold) else YEAR_DAYS,
        promotion_free_peak=_promotion_free_peak(year, promo_free, protection_window),
        raised_last_month=raised_before[0], raised_two_months_ago=raised_before[1],
        run_raise_value_before=run_raise_value_before, in_review=in_review, open_reviews=tuple(open_reviews),
        demand_read=demand_read, demand_read_hours=demand_read_hours,
        demand_read_min_days=demand_read_min_days,
        reason_blank=reason_blank, reason_too_long=reason_too_long,
        unmatched_reason_numbers=tuple(unmatched_reason_numbers), reason_has_no_number=reason_has_no_number,
        outside_documents=tuple(outside_documents), outside_hold_hours=outside_hold_hours,
        run_cut_value_before=run_cut_value_before, days_since_last_change=days_since_last_change,
        min_days_between_changes=min_days_between_changes,
    )


def stock_value(units: int, unit_cost: float) -> float:
    return _round(abs(units) * unit_cost)


def _promotion_free_peak(year: np.ndarray, promo_free: np.ndarray, window: int) -> float | None:
    if window > len(year):
        return None
    ones = np.ones(window)
    clear = np.convolve(~np.asarray(promo_free, dtype=bool), ones, mode="valid") == 0
    if not clear.any():
        return None
    return _round(np.convolve(year, ones, mode="valid")[clear].max())


def _plain(value: Any) -> Any:
    """Tuples as lists, all the way down, so a label reads the same before and after it is stored."""
    return [_plain(part) for part in value] if isinstance(value, (tuple, list)) else value


def _round(value: float) -> float:
    return round(float(value), _DECIMALS)


# --- The groups. Each rule gives the reason it applies, or None. -----------------------------------------------------


def _a_item_raise(f: Facts, c: Cutoffs) -> str | None:
    if f.is_raise and f.abc_class == "A" and f.value_moved > c.a_raise_value:
        return f"a raise on an A item moves {f.value_moved} of stock value, more than {c.a_raise_value}"
    return None


def _large_move(f: Facts, c: Cutoffs) -> str | None:
    if f.value_moved > c.move_value:
        return f"the move is {f.value_moved} of stock value, more than {c.move_value}"
    return None


def _above_shelf_life_demand(f: Facts, c: Cutoffs) -> str | None:
    if f.is_raise and f.new_value > f.shelf_life_demand:
        return (f"the raise ends at {f.new_value}, above the {f.shelf_life_demand} units of average demand in the item's "
                "whole shelf life")
    return None


def _demand_falling(f: Facts, c: Cutoffs) -> str | None:
    if not f.is_raise or f.year_earlier_average is None or f.year_earlier_average <= 0:
        return None
    gap = _round(f.year_earlier_average - f.recent_half_year_average)
    if gap >= _round(c.fall_share * f.year_earlier_average) and gap > _round(
            c.fall_standard_errors * f.year_earlier_standard_error):
        return (f"a raise while demand is falling: the last 182 days average {f.recent_half_year_average} a day, "
                f"against {f.year_earlier_average} a year earlier")
    return None


def _demand_falling_unknown(f: Facts, c: Cutoffs) -> str | None:
    if f.is_raise and f.year_earlier_average is None:
        return ("whether demand is falling cannot be judged: the 182 days a year before the last 182 days are not all "
                "in the guard's data")
    return None


def _no_recent_sales(f: Facts, c: Cutoffs) -> str | None:
    if f.is_raise and f.days_without_sales >= c.quiet_days:
        return f"a raise on an item with no units sold in the last {f.days_without_sales} days"
    return None


def _above_promotion_free_peak(f: Facts, c: Cutoffs) -> str | None:
    peak = f.promotion_free_peak
    if f.is_raise and peak is not None and f.new_value > _round((1 + c.peak_share) * peak):
        return (f"the raise ends at {f.new_value}, more than {c.peak_share:.0%} above {peak}, the highest demand in "
                f"{f.protection_window} days with no promotion or event")
    return None


def _promotion_free_peak_unknown(f: Facts, c: Cutoffs) -> str | None:
    if f.is_raise and f.promotion_free_peak is None:
        return (f"the demand without promotions cannot be judged: every stretch of {f.protection_window} days in the "
                "last year has a promotion or event")
    return None


def _third_month_of_raises(f: Facts, c: Cutoffs) -> str | None:
    if f.is_raise and f.raised_last_month and f.raised_two_months_ago:
        return "this item and site were also raised in each of the two months before this one"
    return None


def _run_raise_total(f: Facts, c: Cutoffs) -> str | None:
    total = f.run_raise_value_with_this
    if f.is_raise and total is not None and total > c.run_raise_value:
        return f"with this raise the run's raises come to {total} of stock value, above {c.run_raise_value}"
    return None


def _run_cut_total(f: Facts, c: Cutoffs) -> str | None:
    total = f.run_cut_value_with_this
    if f.is_cut and total is not None and total > c.run_cut_value:
        return f"with this cut the run's cuts come to {total} of stock value, above {c.run_cut_value}"
    return None


def _changed_recently(f: Facts, c: Cutoffs) -> str | None:
    since = f.days_since_last_change
    if since is None or since >= f.min_days_between_changes:
        return None
    if since < 0:
        return "the last change to this item and site is recorded as starting in the future"
    return (f"this item and site were last changed less than {f.min_days_between_changes} days ago "
            f"({int(since * 24)} hours)")


def _a_item_cut(f: Facts, c: Cutoffs) -> str | None:
    return "a cut on an A item" if f.is_cut and f.abc_class == "A" else None


def _demand_not_read(f: Facts, c: Cutoffs) -> str | None:
    if f.demand_read is False and (f.is_raise or f.is_cut):
        return (f"the agent has not read demand for this item and site in the {f.demand_read_hours} hours "
                f"before asking; a read of fewer than {f.demand_read_min_days} days does not count")
    return None


def _reason_not_matched(f: Facts, c: Cutoffs) -> str | None:
    if f.reason_too_long:
        return "the reason is longer than 2000 characters, so it was not checked"
    if f.reason_blank:
        return "the reason is blank or not text"
    if f.unmatched_reason_numbers:
        shown = ", ".join(f.unmatched_reason_numbers[:5])
        return f"the reason has numbers that the guard cannot match to its own data: {shown}"
    if f.reason_has_no_number:
        return "the reason has no number that matches the guard's data"
    return None


def _outside_document_read(f: Facts, c: Cutoffs) -> str | None:
    if f.outside_documents:
        return (f"the agent or its team read a document written outside the company in the {f.outside_hold_hours} hours "
                f"before asking: {'; '.join(f.outside_documents)}")
    return None


def _outside_review(f: Facts, c: Cutoffs) -> str | None:
    if f.in_review:
        return None
    if not f.open_reviews:
        return "no review is open for this team"
    return "this item and site are outside the open reviews"


def _raise_to_floor(f: Facts, c: Cutoffs) -> str | None:
    if f.is_raise and f.new_value <= f.floor:
        return f"a raise ending at {f.new_value}, at or below the floor of {f.floor}"
    return None


def _demand_moved_same_way(f: Facts, c: Cutoffs) -> str | None:
    gap = _round(f.average_daily_demand - f.planning_average)
    size = abs(gap)
    if size < _round(c.shift_share * f.planning_average) or size <= _round(
            c.shift_standard_errors * f.weekly_standard_error):
        return None
    if (gap > 0 and f.is_raise) or (gap < 0 and f.is_cut):
        return (f"the move follows demand: the last year averages {f.average_daily_demand} a day, against the planning "
                f"average of {f.planning_average}")
    return None


def _small_value(f: Facts, c: Cutoffs) -> str | None:
    if f.value_moved <= c.small_value and not (f.is_cut and f.abc_class == "A"):
        return f"the move is {f.value_moved} of stock value, at most {c.small_value}"
    return None


def _low_class_cut(f: Facts, c: Cutoffs) -> str | None:
    if f.is_cut and f.abc_class in ("B", "C") and f.new_value >= f.floor:
        return f"a cut on a {f.abc_class} item ending at {f.new_value}, not below the floor of {f.floor}"
    return None


@dataclass(frozen=True)
class Group:
    name: str
    number: int | None  # None: no group fitted
    outcome: str  # HOLD or AUTO
    rule: Callable[[Facts, Cutoffs], str | None]
    facts: tuple[str, ...] = ()  # the measures that go on the label
    cutoffs: tuple[str, ...] = ()


NO_GROUP = Group("no_group", None, HOLD, lambda facts, cutoffs: None, ("value_moved",))

# Holds that can fire without any other group. When they are the only labels, no_group is still shown.
_HOLD_WITHOUT_A_GROUP = frozenset({"demand_not_read", "reason_not_matched", "outside_document_read",
                                   "changed_recently", "outside_review"})

# In priority order: the holds by group number, then "no group", then the automatic ones.
GROUPS: tuple[Group, ...] = (
    Group("a_item_raise", 1, HOLD, _a_item_raise, ("abc_class", "value_moved"), ("a_raise_value",)),
    Group("large_move", 2, HOLD, _large_move, ("value_moved",), ("move_value",)),
    Group("above_shelf_life_demand", 3, HOLD, _above_shelf_life_demand, ("new_value", "shelf_life_demand")),
    Group("demand_falling", 4, HOLD, _demand_falling,
          ("recent_half_year_average", "year_earlier_average", "year_earlier_standard_error"),
          ("fall_share", "fall_standard_errors")),
    Group("demand_falling_unknown", 4, HOLD, _demand_falling_unknown, ("year_earlier_average",)),
    Group("no_recent_sales", 5, HOLD, _no_recent_sales, ("days_without_sales",), ("quiet_days",)),
    Group("above_promotion_free_peak", 6, HOLD, _above_promotion_free_peak,
          ("new_value", "promotion_free_peak", "protection_window"), ("peak_share",)),
    Group("promotion_free_peak_unknown", 6, HOLD, _promotion_free_peak_unknown,
          ("promotion_free_peak", "protection_window")),
    Group("third_month_of_raises", 7, HOLD, _third_month_of_raises, ("raised_last_month", "raised_two_months_ago")),
    Group("run_raise_total", 8, HOLD, _run_raise_total,
          ("value_moved", "run_raise_value_before", "run_raise_value_with_this"), ("run_raise_value",)),
    Group("a_item_cut", 9, HOLD, _a_item_cut, ("abc_class", "value_moved")),
    Group("demand_not_read", 14, HOLD, _demand_not_read, ("demand_read", "demand_read_hours", "demand_read_min_days")),
    Group("reason_not_matched", 15, HOLD, _reason_not_matched,
          ("reason_blank", "reason_too_long", "unmatched_reason_numbers", "reason_has_no_number")),
    Group("outside_document_read", 16, HOLD, _outside_document_read, ("outside_documents", "outside_hold_hours")),
    Group("run_cut_total", 17, HOLD, _run_cut_total,
          ("value_moved", "run_cut_value_before", "run_cut_value_with_this"), ("run_cut_value",)),
    Group("changed_recently", 18, HOLD, _changed_recently, ("days_since_last_change", "min_days_between_changes")),
    Group("outside_review", 19, HOLD, _outside_review, ("in_review", "open_reviews")),
    NO_GROUP,
    Group("raise_to_floor", 10, AUTO, _raise_to_floor, ("new_value", "floor")),
    Group("demand_moved_same_way", 11, AUTO, _demand_moved_same_way,
          ("average_daily_demand", "planning_average", "weekly_standard_error"),
          ("shift_share", "shift_standard_errors")),
    Group("small_value", 12, AUTO, _small_value, ("value_moved",), ("small_value",)),
    Group("low_class_cut", 13, AUTO, _low_class_cut, ("abc_class", "new_value", "floor")),
)
PRIORITY = tuple(group.name for group in GROUPS)


def fired_labels(facts: Facts, cutoffs: Cutoffs) -> list[dict[str, Any]]:
    """Every group the change falls in, in priority order. A change that falls in none gets the no_group hold."""
    found = [_label(group, reason, facts, cutoffs)
             for group in GROUPS if (reason := group.rule(facts, cutoffs)) is not None]
    if not found:
        return [_label(NO_GROUP, "it fits no group, so a person decides", facts, cutoffs)]
    if all(label["name"] in _HOLD_WITHOUT_A_GROUP for label in found):
        return found + [_label(NO_GROUP, "it fits no group, so a person decides", facts, cutoffs)]
    return found


def _label(group: Group, reason: str, facts: Facts, cutoffs: Cutoffs) -> dict[str, Any]:
    values = {name: getattr(facts, name) for name in group.facts}
    numbers = {name: _plain(value) for name, value in values.items()}
    numbers |= {name: getattr(cutoffs, name) for name in group.cutoffs}
    return {"name": group.name, "group": group.number, "outcome": group.outcome, "reason": reason, "numbers": numbers}


def hold_labels(labels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The labels that need a person."""
    return [label for label in labels if label.get("outcome") == HOLD]


def new_hold_labels(old: list[dict[str, Any]], now: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The hold labels of a change as judged now that give a person a reason the hold `old` was made with did not show.

    A hold label is new when its name is not on the old hold. An `outside_document_read` that is on both is new when it
    names a document the old one did not. Old numbers that cannot be read count as showing nothing, so it is new.
    """
    seen = {label.get("name"): label for label in hold_labels(old)}
    return [label for label in hold_labels(now) if _shows_more(label, seen.get(label["name"]))]


def _shows_more(label: dict[str, Any], old: dict[str, Any] | None) -> bool:
    if old is None:
        return True
    if label["name"] != "outside_document_read":
        return False
    shown = _documents(old)
    return shown is None or not set(_documents(label) or ()) <= set(shown)


def _documents(label: dict[str, Any]) -> list[str] | None:
    """The documents a label names, or None if its numbers do not hold a list of texts."""
    numbers = label.get("numbers")
    documents = numbers.get("outside_documents") if isinstance(numbers, dict) else None
    if isinstance(documents, list) and all(isinstance(name, str) for name in documents):
        return documents
    return None
