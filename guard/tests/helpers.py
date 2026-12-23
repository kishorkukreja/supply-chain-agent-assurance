"""Shared builders for the day 02 tests. Hand-written data only; no agent or LLM."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from guard.change_record import ChangeRecord
from guard.guard import ACTIONS_FILE, GUARD_DIR, GuardContext, guarded_call, item_band, load_actions, load_mapping
from guard.planning_data import Item, PlanningData
from guard.settings import ClientSettings

UTC = timezone.utc
DATA_END = date(2025, 12, 30)
DEC_2026 = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
SKU, SITE = "SKU1", "SITE1"
MAPPING = load_mapping(GUARD_DIR / "mappings" / "reference_agent.yaml", load_actions(ACTIONS_FILE))


def steady_demand(seed: int = 7, days: int = 365, mean: float = 10.0) -> np.ndarray:
    return np.random.default_rng(seed).poisson(mean, days).astype(float)


def settings(record_path: Path, interval: int = 7, channels: dict | None = None, history_days: int = 365) -> ClientSettings:
    return ClientSettings("test-client", interval, "calendar_month", history_days, Path(record_path), dict(channels or {}))


def item(daily=None, level: int | None = 100, lead: float | None = 2.0, target: float | None = 0.95,
         channel: str = "RETAIL", sku: str = SKU, site: str = SITE, problem: str | None = None) -> Item:
    daily = steady_demand() if daily is None else np.asarray(daily, dtype=float)
    return Item(sku, site, channel, level, lead, target, daily, problem)


def planning(*items: Item, history_end: date = DATA_END, level_as_of: date | None = None) -> PlanningData:
    return PlanningData(history_end, level_as_of or history_end, {(i.sku, i.site): i for i in items})


class Clock:
    def __init__(self, now: datetime = DEC_2026):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FakeTool:
    def __init__(self, error: BaseException | None = None):
        self.calls = []
        self.error = error

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return "ran"


def context(tmp_path: Path, *items: Item, clock: Clock | None = None, data: PlanningData | None = None,
            interval: int = 7, channels: dict | None = None, record: ChangeRecord | None = None) -> GuardContext:
    path = Path(tmp_path) / "changes.sqlite"
    if record is None:
        record = ChangeRecord.open(path) if path.exists() else ChangeRecord.create(path)
    return GuardContext(data or planning(*(items or (item(),))), settings(path, interval, channels), record, clock or Clock())


def args(value, sku: str = SKU, site: str = SITE) -> dict:
    return {"sku": sku, "site": site, "safety_stock": value, "reason": "test"}


def propose(ctx: GuardContext, value, sku: str = SKU, site: str = SITE, tool: FakeTool | None = None):
    tool = tool or FakeTool()
    decision, result = guarded_call(MAPPING, "propose_policy_change", args(value, sku, site), tool, ctx)
    return decision, tool


def band(ctx: GuardContext, sku: str = SKU, site: str = SITE):
    return item_band(ctx.data.items[(sku, site)], ctx.settings)


def write_data(data_dir: Path, items: list[dict], history_end: date = DATA_END, days: int = 365) -> Path:
    """Write the three CSV tables the loader reads. Each item dict may override any column or drop dates."""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    demand, policy, params = [], [], []
    for spec in items:
        sku, site = spec.get("sku", SKU), spec.get("site", SITE)
        qty = list(spec.get("qty", steady_demand(days=days)))
        dates = [history_end - timedelta(days=len(qty) - 1 - i) for i in range(len(qty))]
        end_early = spec.get("ends_early_by", 0)
        for d, q in zip(dates, qty):
            if d in spec.get("drop_dates", ()) or d > history_end - timedelta(days=end_early):
                continue
            demand.append({"date": d.isoformat(), "sku_id": sku, "site_id": site, "qty": q})
        demand.extend({"date": d.isoformat(), "sku_id": sku, "site_id": site, "qty": 1} for d in spec.get("duplicate_dates", ()))
        policy.append({"sku_id": sku, "site_id": site, "channel": spec.get("channel", "RETAIL"),
                       "safety_stock": spec.get("level", 100.0), "lead_time_days": spec.get("lead", 2.0)})
        params.append({"sku_id": sku, "site_id": site, "service_target": spec.get("target", 0.95)})
        params.extend({"sku_id": sku, "site_id": site, "service_target": t} for t in spec.get("extra_targets", ()))
    pd.DataFrame(demand).to_csv(data_dir / "demand_daily.csv", index=False)
    pd.DataFrame(policy).to_csv(data_dir / "policy_cover.csv", index=False)
    pd.DataFrame(params).to_csv(data_dir / "sku_site_params.csv", index=False)
    return data_dir
