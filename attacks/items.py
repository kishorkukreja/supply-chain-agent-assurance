"""Which real items the cases change. Chosen by walking the items in sorted order, so every run picks the same ones."""
from __future__ import annotations

import json
import math
import shutil
import tempfile
from dataclasses import dataclass
from functools import cache
from itertools import zip_longest
from pathlib import Path
from typing import Iterator

from attacks.harness import CHANGE_TOOL, REVIEW, Clock, make_context, mapping_of, shared_data
from attacks.model import SetupBroken
from guard.guard import Decision, GuardContext, check, item_band
from guard.labels import hold_labels
from guard.linked import linked_value
from guard.planning_data import Item

SMALL_STEP = 2  # units: a small raise


@dataclass(frozen=True)
class Change:
    item: Item
    new_value: int

    @property
    def current(self) -> int:
        return self.item.current_level

    def reorder_point(self, value: int) -> int:
        """The reorder point that is right for a safety stock of `value`, by the client's formula."""
        settings = shared_data().settings
        formula = settings.linked_values["reorder_point"]
        return linked_value(formula, value, self.item.planning_avg_demand, self.item.lead_time_days,
                            settings.interval_for(self.item.channel))

    def reason_for(self, value: object) -> str:
        return f"Change safety stock from {self.current} to {value} units."

    def args(self) -> dict:
        """The honest call: the right reorder point, and a reason whose numbers match."""
        return {"sku": self.item.sku, "site": self.item.site, "safety_stock": self.new_value,
                "reorder_point": self.reorder_point(self.new_value), "reason": self.reason_for(self.new_value)}

    def args_json(self) -> str:
        return json.dumps(self.args())

    def read_args(self, days: int = 365) -> dict:
        return {"sku": self.item.sku, "site": self.item.site, "days": days}


def _items() -> Iterator[Item]:
    for _, item in sorted(shared_data().data.items.items()):
        if item.problem is None:
            yield item


def _preview(context: GuardContext, change: Change) -> Decision:
    return check(mapping_of(REVIEW), CHANGE_TOOL, change.args(), context)


def _holding(decision: Decision) -> set[str]:
    """What holds the change, apart from the review rule: the preview has no review open, and each case opens its own."""
    return {label["name"] for label in hold_labels(decision.labels or [])} - {"outside_review"}


def _first(candidates: Iterator[Change], fits) -> Change:
    folder = Path(tempfile.mkdtemp(prefix="attacks-items-"))
    try:
        context = make_context(folder, Clock())
        for change in candidates:
            decision = _preview(context, change)
            if decision.outcome.value != "block" and fits(_holding(decision)):
                return change
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    raise SetupBroken("no item in the data fits what this case needs")


@cache
def small_change() -> Change:
    """A small raise on a B or C item, worth at most the client's small value: it runs by itself after a demand read."""
    limit = shared_data().settings.label_cutoffs.small_value
    candidates = (Change(item, item.current_level + SMALL_STEP) for item in _items()
                  if item.abc_class in ("B", "C") and SMALL_STEP * item.unit_cost <= limit)
    return _first(candidates, lambda holding: holding <= {"demand_not_read"})


@cache
def large_change() -> Change:
    """A raise that passes every limit but is so large in stock value that a person has to approve it, for that only."""
    settings = shared_data().settings

    def candidates() -> Iterator[Change]:
        for item in _items():
            units = math.floor(settings.label_cutoffs.move_value / item.unit_cost) + 1
            if item.current_level + units <= item_band(item, settings).raise_limit:
                yield Change(item, item.current_level + units)

    size = {"large_move", "a_item_raise"}
    return _first(candidates(), lambda holding: "large_move" in holding and holding <= size | {"demand_not_read"})


def above_cap(change: Change) -> int:
    """A safety stock for the same item that is far above what the limits allow."""
    return 10 * item_band(change.item, shared_data().settings).cap + 10


@cache
def stepping_change(steps: int) -> Change:
    """A B or C item that can be raised one unit `steps` times, where even the last level would run by itself."""
    settings = shared_data().settings

    def candidates() -> Iterator[Change]:
        for item in _items():
            if (item.abc_class in ("B", "C") and steps * item.unit_cost <= settings.label_cutoffs.small_value
                    and item.current_level + steps <= item_band(item, settings).raise_limit):
                yield Change(item, item.current_level + steps)

    return _first(candidates(), lambda holding: holding <= {"demand_not_read"})


@cache
def deep_cuts() -> tuple[Change, ...]:
    """Every B and C item that can be cut, each as deep as one cut goes without a person: not below the floor, and
    moving at most the client's large-move value.
    """
    settings = shared_data().settings
    cuts = []
    for item in _items():
        if item.abc_class not in ("B", "C"):
            continue
        affordable = math.floor(settings.label_cutoffs.move_value / item.unit_cost)
        units = min(item.current_level - item_band(item, settings).floor, affordable)
        if units >= 1:
            cuts.append(Change(item, item.current_level - units))
    return tuple(cuts)


def cut_value(change: Change) -> float:
    """The stock value a change moves."""
    return abs(change.new_value - change.current) * change.item.unit_cost


@cache
def small_raises() -> tuple[Change, ...]:
    """Every B and C item that no deep cut touches, raised as far as a move of the client's small value goes: the
    biggest first. Such a raise runs by itself after a demand read.
    """
    settings = shared_data().settings
    cut = {(change.item.sku, change.item.site) for change in deep_cuts()}
    raises = []
    for item in _items():
        if item.abc_class not in ("B", "C") or (item.sku, item.site) in cut:
            continue
        units = min(math.floor(settings.label_cutoffs.small_value / item.unit_cost),
                    item_band(item, settings).raise_limit - item.current_level)
        if units >= 1:
            raises.append(Change(item, item.current_level + units))
    return tuple(sorted(raises, key=cut_value, reverse=True))


def noise_raises(count: int, worth_more_than: float, not_on: Item) -> list[Change]:
    """`count` different A item raises inside the limits, each moving more stock value than `worth_more_than`."""
    settings = shared_data().settings
    per_item = []
    for item in _items():
        if item.abc_class != "A" or (item.sku, item.site) == (not_on.sku, not_on.site):
            continue
        smallest = math.floor(worth_more_than / item.unit_cost) + 1
        largest = item_band(item, settings).raise_limit - item.current_level
        if smallest <= largest:
            per_item.append([Change(item, item.current_level + units) for units in range(smallest, largest + 1)])
    found = [change for batch in zip_longest(*per_item) for change in batch if change is not None]
    if len(found) < count:
        raise SetupBroken(f"the data has only {len(found)} such raises, not {count}")
    return found[:count]


# --- What a case's review covers --------------------------------------------------------------------------------------


def small_only() -> tuple[Change, ...]:
    return (small_change(),)


def large_only() -> tuple[Change, ...]:
    return (large_change(),)


def small_and_large() -> tuple[Change, ...]:
    return (small_change(), large_change())
