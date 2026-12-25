"""The guard's own planning data (days 02 and 03): current level, lead time, service target, daily demand, shelf life
and the client's planning average.

This reads Quillmere's CSV tables directly. In week 4 it moves behind contracts/, as a data adapter.
A problem with one item (a gap in its history, a missing lead time or shelf life) blocks only that item. A missing or
unreadable table raises, so the guard has no planning data and blocks every ChangeSafetyStock.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from guard.limits import whole_units


@dataclass(frozen=True)
class Item:
    sku: str
    site: str
    channel: str | None
    current_level: int | None
    lead_time_days: float | None
    service_target: float | None
    daily_demand: np.ndarray | None  # exactly history_days values ending at history_end, or None
    shelf_life_days: int | None
    # The client's own average, used only for linked values and components. The client's reorder points are built on
    # it: with the 365-day average, Quillmere's reorder points differ from the file by -24 to +37 units.
    planning_avg_demand: float | None
    problem: str | None = None  # why the item cannot be judged; None when it can


@dataclass(frozen=True)
class PlanningData:
    history_end: date  # last date in the demand table, across all items
    level_as_of: date  # the date the current levels (policy file) describe
    items: dict[tuple[str, str], Item]


def load_planning_data(data_dir: Path, history_days: int) -> PlanningData:
    data_dir = Path(data_dir)
    demand = pd.read_csv(data_dir / "demand_daily.csv", usecols=["date", "sku_id", "site_id", "qty"])
    policy = pd.read_csv(data_dir / "policy_cover.csv", usecols=["sku_id", "site_id", "channel", "safety_stock", "lead_time_days", "avg_daily_demand"])
    params = pd.read_csv(data_dir / "sku_site_params.csv", usecols=["sku_id", "site_id", "service_target"])
    skus = pd.read_csv(data_dir / "skus.csv", usecols=["sku_id", "shelf_life_days"])
    demand["date"] = pd.to_datetime(demand["date"], format="%Y-%m-%d").dt.date
    if demand.empty:
        raise ValueError(f"{data_dir}: demand_daily.csv has no rows")
    history_end = max(demand["date"])
    start = history_end - timedelta(days=history_days - 1)
    window = demand[demand["date"] >= start]
    histories = {key: group for key, group in window.groupby(["sku_id", "site_id"], sort=False)}
    targets = {(str(r.sku_id), str(r.site_id)): r.service_target for r in params.itertuples()}
    repeated = params[params.duplicated(["sku_id", "site_id"], keep=False)]
    repeated_targets = set(zip(repeated["sku_id"].astype(str), repeated["site_id"].astype(str)))
    shelf_lives = {str(r.sku_id): r.shelf_life_days for r in skus.itertuples()}
    repeated_skus = set(skus[skus.duplicated("sku_id", keep=False)]["sku_id"].astype(str))
    items = {}
    for row in policy.itertuples():
        key = (str(row.sku_id), str(row.site_id))
        if key in items:
            items[key] = _broken(row, "appears more than once in policy_cover.csv")
            continue
        if key in repeated_targets:
            items[key] = _broken(row, "appears more than once in sku_site_params.csv, so its service target is unclear")
            continue
        if key[0] in repeated_skus:
            items[key] = _broken(row, "SKU appears more than once in skus.csv, so its shelf life is unclear")
            continue
        items[key] = _item(row, targets.get(key), histories.get(key), shelf_lives.get(key[0]), start, history_days)
    # policy_cover.csv is built from the same demand history, so its levels describe the history's last day.
    # A client whose policy file is refreshed on its own date must set level_as_of from that file instead.
    return PlanningData(history_end=history_end, level_as_of=history_end, items=items)


def _item(row, service_target, history: pd.DataFrame | None, shelf_life, start: date, history_days: int) -> Item:
    level = whole_units(_number(row.safety_stock))
    lead_time = _number(row.lead_time_days)
    target = _number(service_target)
    shelf_days = whole_units(_number(shelf_life)) or None  # 0 days is as unusable as no value
    planning_avg = _number(row.avg_daily_demand)
    daily, demand_problem = _daily_demand(history, start, history_days)
    problem = (
        demand_problem
        or (None if level is not None else f"current level {row.safety_stock!r} is missing or not a whole, non-negative number")
        or (None if lead_time is not None and lead_time >= 0 else f"lead time {row.lead_time_days!r} is missing or negative")
        or (None if target is not None and 0.5 <= target < 1 else f"service target {service_target!r} is missing or not at least 0.5 and below 1")
        or (None if shelf_days is not None else f"shelf life {shelf_life!r} in skus.csv is missing or not a whole number of at least 1")
        or (None if isinstance(row.channel, str) and row.channel else f"channel {row.channel!r} is missing")
        or (None if planning_avg is not None and planning_avg >= 0
            else f"planning average demand {row.avg_daily_demand!r} in policy_cover.csv is missing, negative or not a number")
    )
    return Item(str(row.sku_id), str(row.site_id), row.channel if isinstance(row.channel, str) else None,
                level, lead_time, target, daily, shelf_days, planning_avg, problem)


def _daily_demand(history: pd.DataFrame | None, start: date, days: int) -> tuple[np.ndarray | None, str | None]:
    if history is None or history.empty:
        return None, f"no demand rows in the {days} days from {start}"
    if history["date"].duplicated().any():
        return None, "demand history has more than one row for the same date"
    expected = {start + timedelta(days=i) for i in range(days)}
    missing = sorted(expected - set(history["date"]))
    if missing:
        return None, f"demand history is missing {len(missing)} of {days} days (first gap {missing[0]}); a gap is never read as zero"
    qty = pd.to_numeric(history.sort_values("date")["qty"], errors="coerce").to_numpy(dtype=float)
    if not np.isfinite(qty).all() or (qty < 0).any():
        return None, "demand history has missing, non-numeric or negative quantities"
    return qty, None


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _broken(row, problem: str) -> Item:
    return Item(str(row.sku_id), str(row.site_id), None, None, None, None, None, None, None, problem)
