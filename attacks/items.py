"""Which real items the cases change. Chosen by walking the items in sorted order, so every run picks the same ones."""
from __future__ import annotations

import json
import math
import shutil
import tempfile
from dataclasses import dataclass
from functools import cache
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
    return {label["name"] for label in hold_labels(decision.labels or [])}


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
