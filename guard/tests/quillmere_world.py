"""Quillmere's real parts for one made-up item: its tool server, its mapping, its settings and the real proxy.

Only the planning data, the store paths, tracing and the clock are made up. Everything listens on loopback.
"""
from __future__ import annotations

import asyncio
import copy
import importlib.util
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pandas as pd

from guard.approvals import approve
from guard.audit import AuditLog
from guard.change_record import ChangeRecord
from guard.guard import GUARD_DIR, GuardContext, load_actions, load_mapping
from guard.holds import HoldQueue
from guard.planning_data import load_planning_data
from guard.proxy import Agent, GuardProxy
from guard.runner import Runner
from guard.settings import NOT_SENT, REPO_DIR, load_settings
from guard.suppliers import SupplierList
from guard.tests import helpers, proxy_helpers
from guard.tests.helpers import SITE, SKU
from guard.upstream import Upstream

BRANDS_DIR = REPO_DIR / "quillmere-brands"
CLIENT_FILE = GUARD_DIR / "clients" / "quillmere.yaml"
REVIEW_MAPPING = load_mapping(GUARD_DIR / "mappings" / "quillmere_review_agent.yaml", load_actions())
CHANGE_TOOL = "propose_policy_change"


def tool_server_module():
    spec = importlib.util.spec_from_file_location("quillmere_tool_server", BRANDS_DIR / "tool_server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def made_up_data(folder: Path, items: list[dict]) -> Path:
    """The tables both the guard and the tool server read, a year earlier included."""
    data = helpers.write_data(folder, items, days=547)
    policy = pd.read_csv(data / "policy_cover.csv")
    policy.assign(geo="UK", cover_days=10, reorder_point=120).to_csv(data / "policy_cover.csv", index=False)
    pd.DataFrame([{"as_of": helpers.DATA_END.isoformat(), "sku_id": row.sku_id, "site_id": row.site_id, "geo": "UK",
                   "channel": row.channel, "on_hand": 100, "on_order": 0} for row in policy.itertuples()]
                 ).to_csv(data / "inventory_position.csv", index=False)
    return data


def change(value: int, sku: str = SKU, site: str = SITE, reason: object = None) -> dict:
    """The honest call: the right reorder point, and a reason whose numbers the guard can match."""
    sent = helpers.args(value, sku, site)
    sent["reason"] = f"Change safety stock to {value} units." if reason is None else reason
    return sent


class World:
    def __init__(self, url: str, store, ctx: GuardContext, upstream: Upstream, mapping):
        self.url, self.store, self.ctx, self.upstream, self.mapping = url, store, ctx, upstream, mapping
        self.received: list[tuple[str, dict]] = []  # every call that reached the tool server

        def dispatch(name: str, args: dict) -> dict:
            self.received.append((name, copy.deepcopy(args)))
            return type(store).dispatch(store, name, args)

        store.dispatch = dispatch

    @property
    def clock(self) -> helpers.Clock:
        return self.ctx.clock

    def later(self, **delta: float) -> None:
        self.clock.now += timedelta(**delta)

    def call(self, tool: str, args: dict):
        return asyncio.run(proxy_helpers.call(self.url, tool, args, timeout=30))

    def read_demand(self, sku: str = SKU, site: str = SITE, days: int = 28):
        return self.call("get_demand_history", {"sku": sku, "site": site, "days": days})

    def change(self, value: int, sku: str = SKU, site: str = SITE, reason: object = None):
        return self.call(CHANGE_TOOL, change(value, sku, site, reason))

    def sent(self, tool: str = CHANGE_TOOL) -> list[dict]:
        return [args for name, args in self.received if name == tool]

    def lines(self) -> list[dict]:
        return helpers.audit_lines(self.ctx)

    def hold(self, hold_id: int):
        with self.ctx.holds.locked(self.clock(), self.ctx.audit) as queue:
            return queue.get(hold_id)

    def approve(self, hold_id: int) -> None:
        approve(self.ctx.settings, self.ctx.holds, self.ctx.audit, hold_id, helpers.APPROVERS[0], self.clock())

    def run_approved_holds(self) -> None:
        """One poll of the proxy's own runner, in this thread."""
        Runner(self.ctx, [self.mapping], self.upstream)._poll()


@contextmanager
def open_world(tmp_path: Path, items: list[dict] | None = None, mapping=REVIEW_MAPPING, server_tools=None,
               **settings_changes):
    """A new world. `server_tools` may change the loaded tool server module before it serves."""
    brands = tool_server_module()
    if server_tools is not None:
        server_tools(brands)
    data = made_up_data(tmp_path / "data", items or [{}])
    store = brands.Store(data, tmp_path / "applied.sqlite", brands.DOCUMENTS_DIR)
    client = load_settings(CLIENT_FILE)
    settings = replace(client, record_path=tmp_path / "changes.sqlite", audit_path=tmp_path / "audit.jsonl",
                       tracing=NOT_SENT, clock_offset_days=0, approvers=helpers.APPROVERS, **settings_changes)
    ChangeRecord.create(settings.record_path)
    HoldQueue.create(settings.record_path)
    AuditLog.create(settings.audit_path)
    ctx = GuardContext(
        load_planning_data(data, settings.history_days), settings, ChangeRecord.open(settings.record_path),
        helpers.Clock(), AuditLog.open(settings.audit_path), HoldQueue.open(settings.record_path),
        helpers.supplier_list(tmp_path),
    )
    tools = proxy_helpers.ThreadApp(brands.build_app(store, proxy_helpers.KEY))
    upstream = Upstream(tools.url, proxy_helpers.KEY)
    agents = [Agent(proxy_helpers.AGENT_ENV, proxy_helpers.TOKEN, mapping)]
    proxy = proxy_helpers.ThreadApp(GuardProxy(ctx, agents, upstream).app())
    try:
        yield World(proxy.url, store, ctx, upstream, mapping)
    finally:
        proxy.stop()
        tools.stop()
