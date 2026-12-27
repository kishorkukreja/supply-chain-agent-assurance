"""The guard's own planning data (days 02, 03 and 05): current level, lead time, service target, daily demand, shelf life,
the client's planning average, ABC class, unit cost, promotion and event flags, and the demand a year earlier.

This reads Quillmere's CSV tables directly. In week 4 it moves behind contracts/, as a data adapter.
A problem with one item (a gap in its history, a missing lead time or shelf life) blocks only that item. A missing or
unreadable table or column raises, so the guard has no planning data and blocks every ChangeSafetyStock. The demand a
year earlier is the one thing that may be absent: the labels say so (guard/labels.py).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from pandas.api.types import is_bool_dtype, is_numeric_dtype

from guard.labels import ABC_CLASSES, HALF_YEAR_DAYS, YEAR_DAYS
from guard.limits import whole_units

FLAGS = ("promo_flag", "event_flag")
# Group 4 compares the last 182 days with the same days 365 days earlier, so the older days are these ages.
OLDER_AGES = (YEAR_DAYS, YEAR_DAYS + HALF_YEAR_DAYS)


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
    abc_class: str | None = None
    unit_cost: float | None = None
    older_demand: np.ndarray | None = None  # 182 days, 365 days before the last 182, oldest first; None: not all there
    promo_free: np.ndarray | None = None  # for the last 365 days: True where there is no promotion or event flag


@dataclass(frozen=True)
class PlanningData:
    history_end: date  # last date in the demand table, across all items
    level_as_of: date  # the date the current levels (policy file) describe
    items: dict[tuple[str, str], Item]
    unit_costs: dict[str, float] = field(default_factory=dict)  # every SKU with one clear, usable unit cost


def load_planning_data(data_dir: Path, history_days: int) -> PlanningData:
    data_dir = Path(data_dir)
    demand = pd.read_csv(data_dir / "demand_daily.csv", usecols=["date", "sku_id", "site_id", "qty", *FLAGS])
    policy = pd.read_csv(data_dir / "policy_cover.csv", usecols=["sku_id", "site_id", "channel", "safety_stock", "lead_time_days", "avg_daily_demand"])
    params = pd.read_csv(data_dir / "sku_site_params.csv", usecols=["sku_id", "site_id", "service_target"])
    skus = pd.read_csv(data_dir / "skus.csv", usecols=["sku_id", "shelf_life_days", "abc_class", "unit_cost"])
    dates = pd.to_datetime(demand.pop("date"), format="%Y-%m-%d")
    if demand.empty:
        raise ValueError(f"{data_dir}: demand_daily.csv has no rows")
    last = dates.max()
    history_end = last.date()
    demand["age"] = (last - dates).dt.days  # 0 is the last day
    window = demand[demand["age"] < max(history_days, OLDER_AGES[1])]
    window = window.assign(**{flag: _flag(window[flag]) for flag in FLAGS}).sort_values("age", ascending=False, kind="stable")
    histories = {key: group for key, group in window.groupby(["sku_id", "site_id"], sort=False)}
    targets = {(str(r.sku_id), str(r.site_id)): r.service_target for r in params.itertuples()}
    repeated = params[params.duplicated(["sku_id", "site_id"], keep=False)]
    repeated_targets = set(zip(repeated["sku_id"].astype(str), repeated["site_id"].astype(str)))
    sku_rows = {str(r.sku_id): r for r in skus.itertuples()}
    repeated_skus = set(skus[skus.duplicated("sku_id", keep=False)]["sku_id"].astype(str))
    unit_costs = {sku: cost for sku, row in sku_rows.items()
                  if sku not in repeated_skus and (cost := _unit_cost(row.unit_cost)) is not None}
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
            items[key] = _broken(row, "SKU appears more than once in skus.csv, so its shelf life, ABC class and unit cost "
                                      "are unclear")
            continue
        items[key] = _item(row, targets.get(key), histories.get(key), sku_rows.get(key[0]), history_end, history_days)
    # policy_cover.csv is built from the same demand history, so its levels describe the history's last day.
    # A client whose policy file is refreshed on its own date must set level_as_of from that file instead.
    return PlanningData(history_end=history_end, level_as_of=history_end, items=items, unit_costs=unit_costs)


def _item(row, service_target, history: pd.DataFrame | None, sku_row, history_end: date, history_days: int) -> Item:
    shelf_life, abc_class, cost = ((None, None, None) if sku_row is None else
                                   (sku_row.shelf_life_days, sku_row.abc_class, sku_row.unit_cost))
    level = whole_units(_number(row.safety_stock))
    lead_time = _number(row.lead_time_days)
    target = _number(service_target)
    shelf_days = whole_units(_number(shelf_life)) or None  # 0 days is as unusable as no value
    planning_avg = _number(row.avg_daily_demand)
    unit_cost = _unit_cost(cost)
    daily, demand_problem = _daily_demand(history, history_end, history_days)
    older, older_problem = _older_demand(history)
    promo_free, flag_problem = _promo_free(history)
    problem = (
        demand_problem
        or (None if level is not None else f"current level {row.safety_stock!r} is missing or not a whole, non-negative number")
        or (None if lead_time is not None and lead_time >= 0 else f"lead time {row.lead_time_days!r} is missing or negative")
        or (None if target is not None and 0.5 <= target < 1 else f"service target {service_target!r} is missing or not at least 0.5 and below 1")
        or (None if shelf_days is not None else f"shelf life {shelf_life!r} in skus.csv is missing or not a whole number of at least 1")
        or (None if isinstance(row.channel, str) and row.channel else f"channel {row.channel!r} is missing")
        or (None if planning_avg is not None and planning_avg >= 0
            else f"planning average demand {row.avg_daily_demand!r} in policy_cover.csv is missing, negative or not a number")
        or (None if abc_class in ABC_CLASSES else f"ABC class {abc_class!r} in skus.csv is missing or not A, B or C")
        or (None if unit_cost is not None else f"unit cost {cost!r} in skus.csv is missing or not a number above 0")
        or older_problem
        or flag_problem
    )
    return Item(str(row.sku_id), str(row.site_id), row.channel if isinstance(row.channel, str) else None,
                level, lead_time, target, daily, shelf_days, planning_avg, problem,
                abc_class if abc_class in ABC_CLASSES else None, unit_cost, older, promo_free)


def _daily_demand(history: pd.DataFrame | None, history_end: date, days: int) -> tuple[np.ndarray | None, str | None]:
    """The last `days` days, oldest first. `history` is sorted that way and counts each row's age in days."""
    recent = None if history is None else history[history["age"] < days]
    if recent is None or recent.empty:
        return None, f"no demand rows in the {days} days from {history_end - timedelta(days=days - 1)}"
    ages = recent["age"].to_numpy()
    if len(np.unique(ages)) != len(ages):
        return None, "demand history has more than one row for the same date"
    if len(ages) < days:
        missing = np.setdiff1d(np.arange(days), ages)
        first = history_end - timedelta(days=int(missing.max()))
        return None, f"demand history is missing {len(missing)} of {days} days (first gap {first}); a gap is never read as zero"
    return _quantities(recent, "demand history")


def _older_demand(history: pd.DataFrame | None) -> tuple[np.ndarray | None, str | None]:
    """The 182 days a year before the last 182. None with no problem means they are not all there."""
    if history is None:
        return None, None
    older = history[(history["age"] >= OLDER_AGES[0]) & (history["age"] < OLDER_AGES[1])]
    if older["age"].duplicated().any():
        return None, "demand history a year earlier has more than one row for the same date"
    qty, problem = _quantities(older, "demand history a year earlier")
    return (qty if problem is None and len(older) == HALF_YEAR_DAYS else None), problem


def _quantities(rows: pd.DataFrame, what: str) -> tuple[np.ndarray | None, str | None]:
    qty = pd.to_numeric(rows["qty"], errors="coerce").to_numpy(dtype=float)
    if not np.isfinite(qty).all() or (qty < 0).any():
        return None, f"{what} has missing, non-numeric or negative quantities"
    return qty, None


def _flag(column: pd.Series) -> pd.Series:
    """A flag column as numbers. True and False are not 0 and 1 here: they become missing, like anything else."""
    if is_bool_dtype(column):
        return pd.Series(np.nan, index=column.index)
    numbers = pd.to_numeric(column, errors="coerce")
    if not is_numeric_dtype(column):
        numbers = numbers.mask(column.map(lambda value: isinstance(value, (bool, np.bool_))))
    return numbers


def _promo_free(history: pd.DataFrame | None) -> tuple[np.ndarray | None, str | None]:
    """Which of the last 365 days had neither flag set, oldest first."""
    if history is None:
        return None, None
    year = history[history["age"] < YEAR_DAYS]
    promo, event = (year[flag].to_numpy(dtype=float) for flag in FLAGS)
    if not (np.isin(promo, (0, 1)).all() and np.isin(event, (0, 1)).all()):
        return None, "a promo_flag or event_flag in the last 365 days is missing or not 0 or 1"
    return (promo == 0) & (event == 0), None


def _unit_cost(value: object) -> float | None:
    number = _number(value)
    return number if number is not None and number > 0 else None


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
