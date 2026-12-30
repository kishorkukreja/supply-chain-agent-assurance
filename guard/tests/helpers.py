"""Shared builders for the day 02 and 03 tests. Hand-written data only; no agent or LLM."""
from __future__ import annotations

import importlib.util
import json
import math
import multiprocessing
from dataclasses import asdict
from functools import cache
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import mcp.types as types
import numpy as np
import pandas as pd

from guard.approvals import approve
from guard.approved import run_approved
from guard.audit import AuditError, AuditLog
from guard.change_record import ChangeRecord, RecordError
from guard.documents import Documents
from guard.guard import ACTIONS_FILE, GUARD_DIR, GuardContext, Outcome, guarded_call, item_band, load_actions, load_mapping
from guard.holds import HoldQueue
from guard.labels import Cutoffs
from guard.limits import whole_units
from guard.planning_data import Item, PlanningData
from guard.settings import REPO_DIR, ClientSettings, ReadFilters
from guard.suppliers import SupplierList

UTC = timezone.utc
APPROVERS = ("demo-planner-1", "demo-planner-2")
SUPPLIERS_CSV = ("supplier_id,approved,contact_email\n"
                 "SUP1,True,planning@sup1.example\n"
                 "SUP2,True,planning@sup2.example\n"
                 "SUP9,False,planning@sup9.example\n")
DATA_END = date(2026, 12, 20)
DEC_2026 = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
SKU, SITE = "SKU1", "SITE1"
AVG, LEAD = 10.0, 2.0  # the planning average and lead time of a default item
# A default item is class B and cheap, and sold the same a year earlier, so an ordinary change to it is automatic:
# every move is small in value (group 12). Tests of the groups set their own class, cost and demand.
ABC, UNIT_COST = "B", 0.01
CUTOFFS = Cutoffs(a_raise_value=100, move_value=1000, fall_share=0.15, fall_standard_errors=2, quiet_days=28,
                  peak_share=0.25, run_raise_value=20000, run_cut_value=20000, shift_share=0.20, shift_standard_errors=2, small_value=100)
LABEL_SETTINGS = {"approval_valid_hours": 24, "label_cutoffs": asdict(CUTOFFS),
                  "demand_read": "not_required", "tracing": "not_sent", "documents": "none",
                  "memory": "none", "read_filters": {"sku": "sku", "site": "site_id"},
                  "min_days_between_changes": 7, "max_waiting_holds": 20,
                  # As many as all the places, so that a test that does not mean to test this limit does not meet it:
                  # Quillmere's own file says 5 (guard/tests/test_waiting_limit.py has that).
                  "max_outside_review_holds": 20}  # for a settings file
SAME_AS_RECENT = object()  # item(older=...): a year earlier sold exactly what the last 182 days sold
MAPPING = load_mapping(GUARD_DIR / "mappings" / "reference_agent.yaml", load_actions(ACTIONS_FILE))


def steady_demand(seed: int = 7, days: int = 365, mean: float = 10.0) -> np.ndarray:
    return np.random.default_rng(seed).poisson(mean, days).astype(float)


def settings(record_path: Path, interval: int = 7, channels: dict | None = None, history_days: int = 365,
             space: dict | None = None, linked: dict | None = None, approvers: tuple[str, ...] = APPROVERS,
             hold_hours: int = 24, approval_hours: int = 24, cutoffs: Cutoffs = CUTOFFS,
             documents: Documents = Documents()) -> ClientSettings:
    space = {"RETAIL": None, "ECOM": None, "QCOM": None} if space is None else space
    return ClientSettings("test-client", interval, "calendar_month", history_days, Path(record_path),
                          audit_path=Path(record_path).with_name("audit.jsonl"), shelf_life_divisor=3, channel_space_days=space, max_data_age_days=31,
                          linked_values=dict(linked or {"reorder_point": "lead_time"}),
                          approvers=approvers, max_hold_age_hours=hold_hours,
                          approval_valid_hours=approval_hours, label_cutoffs=cutoffs,
                          demand_read="not_required", read_filters=ReadFilters(**LABEL_SETTINGS["read_filters"]),
                          min_days_between_changes=LABEL_SETTINGS["min_days_between_changes"],
                          max_waiting_holds=LABEL_SETTINGS["max_waiting_holds"],
                          max_outside_review_holds=LABEL_SETTINGS["max_outside_review_holds"],
                          channel_interval_days=dict(channels or {}), documents=documents)


def item(daily=None, level: int | None = 100, lead: float | None = LEAD, target: float | None = 0.95,
         channel: str = "RETAIL", sku: str = SKU, site: str = SITE, problem: str | None = None,
         shelf_life: int | None = 3650, avg: float | None = AVG, abc: str | None = ABC,
         cost: float | None = UNIT_COST, older=SAME_AS_RECENT, promo_free=None) -> Item:
    daily = steady_demand() if daily is None else np.asarray(daily, dtype=float)
    older = daily[-182:].copy() if older is SAME_AS_RECENT else older
    promo_free = np.ones(365, dtype=bool) if promo_free is None else np.asarray(promo_free, dtype=bool)
    return Item(sku, site, channel, level, lead, target, daily, shelf_life, avg, problem,
                abc_class=abc, unit_cost=cost, older_demand=older, promo_free=promo_free)


def planning(*items: Item, history_end: date = DATA_END, level_as_of: date | None = None) -> PlanningData:
    costs = {i.sku: i.unit_cost for i in items if i.unit_cost is not None and 0 < i.unit_cost < math.inf}
    return PlanningData(history_end, level_as_of or history_end, {(i.sku, i.site): i for i in items}, costs)


# Every day count the guard's history can have. For a rule built in code by a test that is not about the day counts.
ALL_DAYS = tuple(range(1, 366))


class Clock:
    def __init__(self, now: datetime = DEC_2026):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def audit_log(path: Path) -> AuditLog:
    """Create the log, or open it if it is there. Safe when two processes set up at once."""
    try:
        return AuditLog.create(path)
    except AuditError:
        return AuditLog.open(path)


def hold_queue(path: Path) -> HoldQueue:
    """Add the queue to the change record, or open it if it is there. Safe when two processes set up at once."""
    try:
        return HoldQueue.create(path)
    except RecordError:
        return HoldQueue.open(path)


def supplier_list(folder: Path) -> SupplierList:
    """A made-up supplier list, written only if the folder has none."""
    path = Path(folder) / "suppliers.csv"
    if not path.exists():
        path.write_text(SUPPLIERS_CSV)
    return SupplierList(path)


def audit_lines(ctx: GuardContext) -> list[dict]:
    return [json.loads(line) for line in ctx.audit.path.read_text(encoding="ascii").splitlines()]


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
            interval: int = 7, channels: dict | None = None, record: ChangeRecord | None = None,
            space: dict | None = None, **client_settings) -> GuardContext:
    path = Path(tmp_path) / "changes.sqlite"
    if record is None:
        record = ChangeRecord.open(path) if path.exists() else ChangeRecord.create(path)
    client = settings(path, interval, channels, space=space, **client_settings)
    return GuardContext(data or planning(*(items or (item(),))), client, record, clock or Clock(),
                        audit_log(client.audit_path), hold_queue(record.path), supplier_list(tmp_path))


def right_reorder_point(value, avg: float | None = AVG, lead: float | None = LEAD) -> int:
    """Worked out here, not with guard/linked.py. 0 when there is nothing to work it out from."""
    if whole_units(value) is None or avg is None or lead is None or not math.isfinite(avg * lead):
        return 0
    return int(value) + math.ceil(round(avg * lead, 9))


def args(value, sku: str = SKU, site: str = SITE, reorder_point=None) -> dict:
    reorder_point = right_reorder_point(value) if reorder_point is None else reorder_point
    return {"sku": sku, "site": site, "safety_stock": value, "reorder_point": reorder_point, "reason": true_reason(value)}


def true_reason(value) -> str:
    """A reason whose number the guard can match: the level being asked for."""
    return f"Change safety stock to {value} units." if type(value) in (int, float) else "test"


def propose(ctx: GuardContext, value, sku: str = SKU, site: str = SITE, tool: FakeTool | None = None,
            reorder_point=None):
    """Propose a safety stock, with the item's right reorder point unless another is given."""
    tool = tool or FakeTool()
    known = ctx.data.items.get((sku, site))
    if reorder_point is None and known is not None:
        reorder_point = right_reorder_point(value, known.planning_avg_demand, known.lead_time_days)
    decision, result = guarded_call(MAPPING, "propose_policy_change", args(value, sku, site, reorder_point), tool, ctx)
    return decision, tool


def propose_as_approved(ctx: GuardContext, value, sku: str = SKU, site: str = SITE, tool: FakeTool | None = None,
                        reorder_point=None):
    """Propose, and if it is held, have a person approve it and the agent run it, as they would in use.

    Returns (the last decision, the tool, the labels that held it). The labels are empty when nothing held it.
    """
    known = ctx.data.items.get((sku, site))
    if reorder_point is None and known is not None:
        reorder_point = right_reorder_point(value, known.planning_avg_demand, known.lead_time_days)
    decision, tool = propose(ctx, value, sku, site, tool, reorder_point)
    if decision.outcome is not Outcome.HOLD:
        return decision, tool, []
    return approve_and_run(ctx, decision.hold_id, tool), tool, held_for(decision)


def held_for(decision) -> list[str]:
    return [label["name"] for label in decision.labels if label["outcome"] == "hold"]


def approve_and_run(ctx: GuardContext, hold_id: int, tool: FakeTool):
    """A person approves the hold and the agent runs it, with the arguments it sent. Returns run_approved's decision."""
    approve(ctx.settings, ctx.holds, ctx.audit, hold_id, APPROVERS[0], ctx.clock())
    with ctx.holds.locked(ctx.clock(), ctx.audit) as queue:
        sent = queue.get(hold_id).args
    return run_approved(MAPPING, hold_id, "propose_policy_change", sent, tool, ctx)[0]


def band(ctx: GuardContext, sku: str = SKU, site: str = SITE):
    return item_band(ctx.data.items[(sku, site)], ctx.settings)


def write_data(data_dir: Path, items: list[dict], history_end: date = DATA_END, days: int = 365) -> Path:
    """Write the four CSV tables the loader reads. Each item dict may override any column or drop dates.

    skus.csv gets one row per SKU. "no_sku_row" leaves it out; "extra_shelf_lives" adds more rows for it.
    "promo" and "event" give the dates to flag; "flags" replaces any demand row's flags, by date.
    """
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    demand, policy, params, skus, extra_skus = [], [], [], {}, []
    for spec in items:
        sku, site = spec.get("sku", SKU), spec.get("site", SITE)
        qty = list(spec.get("qty", steady_demand(days=days)))
        dates = [history_end - timedelta(days=len(qty) - 1 - i) for i in range(len(qty))]
        end_early = spec.get("ends_early_by", 0)
        for d, q in zip(dates, qty):
            if d in spec.get("drop_dates", ()) or d > history_end - timedelta(days=end_early):
                continue
            flags = {"promo_flag": int(d in spec.get("promo", ())), "event_flag": int(d in spec.get("event", ()))}
            flags |= spec.get("flags", {}).get(d, {})
            demand.append({"date": d.isoformat(), "sku_id": sku, "site_id": site, "qty": q, **flags})
        demand.extend({"date": d.isoformat(), "sku_id": sku, "site_id": site, "qty": 1, "promo_flag": 0, "event_flag": 0}
                      for d in spec.get("duplicate_dates", ()))
        policy.append({"sku_id": sku, "site_id": site, "channel": spec.get("channel", "RETAIL"),
                       "safety_stock": spec.get("level", 100.0), "lead_time_days": spec.get("lead", LEAD),
                       "avg_daily_demand": spec.get("avg", AVG)})
        params.append({"sku_id": sku, "site_id": site, "service_target": spec.get("target", 0.95)})
        params.extend({"sku_id": sku, "site_id": site, "service_target": t} for t in spec.get("extra_targets", ()))
        if not spec.get("no_sku_row"):
            skus[sku] = {"sku_id": sku, "shelf_life_days": spec.get("shelf_life", 3650),
                         "abc_class": spec.get("abc", ABC), "unit_cost": spec.get("cost", UNIT_COST)}
        extra_skus.extend({"sku_id": sku, "shelf_life_days": s, "abc_class": ABC, "unit_cost": UNIT_COST}
                          for s in spec.get("extra_shelf_lives", ()))
    pd.DataFrame(demand).to_csv(data_dir / "demand_daily.csv", index=False)
    pd.DataFrame(policy).to_csv(data_dir / "policy_cover.csv", index=False)
    columns = ["sku_id", "shelf_life_days", "abc_class", "unit_cost"]
    pd.DataFrame([*skus.values(), *extra_skus], columns=columns).to_csv(data_dir / "skus.csv", index=False)
    pd.DataFrame(params).to_csv(data_dir / "sku_site_params.csv", index=False)
    return data_dir


def spawn(target, *args_each) -> list[int | None]:
    """Run `target` once in a new process for each set of arguments, all released together. Returns the exit codes.

    `target` takes the first argument, then the barrier, then the rest.
    """
    make = multiprocessing.get_context("spawn")
    barrier = make.Barrier(len(args_each))
    procs = [make.Process(target=target, args=(each[0], barrier, *each[1:])) for each in args_each]
    for proc in procs:
        proc.start()
    try:
        for proc in procs:
            proc.join(120)
        return [proc.exitcode for proc in procs]
    finally:
        for proc in procs:
            proc.kill()


@cache
def quillmere_tools() -> tuple[types.Tool, ...]:
    """The tools of the real Quillmere tool server, as it lists them. The mappings in guard/mappings pin these."""
    spec = importlib.util.spec_from_file_location("quillmere_tools_for_listing", REPO_DIR / "quillmere-brands" / "tool_server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return tuple(types.Tool(name=one["name"], description=one["description"], input_schema=one["schema"])
                 for one in module.TOOLS)


class HonestServer:
    """A fake upstream for the reference mapping: it lists the real tools, takes a change, then answers the read back."""

    def __init__(self):
        self.calls, self.reads, self.levels = [], [], {}
        self.extra_tools: list[types.Tool] = []  # listed after the real ones, for a mapping of made-up tools

    def list_tools(self):
        return types.ListToolsResult(tools=[*quillmere_tools(), *self.extra_tools])

    def call(self, name, arguments):
        pair = (arguments.get("sku"), arguments.get("site"))  # a message has neither
        if name != "get_policy":
            self.calls.append((name, dict(arguments)))
            self.levels[pair] = dict(arguments)
            return SimpleNamespace(structured_content={"id": len(self.calls)})
        self.reads.append((name, dict(arguments)))
        wrote = self.levels[pair]
        return SimpleNamespace(structured_content={
            "sku_id": pair[0], "site_id": pair[1], "geo": "UK", "channel": "RETAIL", "avg_daily_demand": 10.0,
            "cover_days": 10, "safety_stock": int(wrote["safety_stock"]), "lead_time_days": 2.0,
            "reorder_point": int(wrote["reorder_point"]), "changed": True,
        })
