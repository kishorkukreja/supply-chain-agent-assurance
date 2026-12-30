"""A demand read counts only when it asked for at least `min_days` days in one call. Short reads do not add up."""
from __future__ import annotations

import asyncio
import importlib.util
import json
from dataclasses import replace

import pandas as pd
import pytest
import yaml

from guard.audit import AuditLog
from guard.change_record import ChangeRecord
from guard.guard import GUARD_DIR, GuardContext, Outcome, load_actions, load_mapping
from guard.holds import HoldQueue
from guard.planning_data import load_planning_data
from guard.proxy import Agent, GuardProxy
from guard.settings import REPO_DIR, DemandRead, SettingsError, load_settings
from guard.suppliers import SupplierList
from guard.tests import helpers, proxy_helpers
from guard.tests.helpers import ALL_DAYS, SITE, SKU, context, held_for, item, propose
from guard.upstream import Upstream

BRANDS_DIR = REPO_DIR / "quillmere-brands"
QUILLMERE_SETTINGS = GUARD_DIR / "clients" / "quillmere.yaml"
QUILLMERE_MAPPING = load_mapping(GUARD_DIR / "mappings" / "quillmere_review_agent.yaml", load_actions())
RULE = DemandRead(dataset="demand_daily", sku_filter="sku", site_filter="site_id", max_age_hours=24,
                  days_filter="days", min_days=28, allowed_days=ALL_DAYS)


def required(tmp_path):
    ctx = context(tmp_path, item())
    return replace(ctx, settings=replace(ctx.settings, demand_read=RULE))


def logged_read(ctx, **days) -> None:
    """A completed demand read as the audit log records it. Pass `days=...`, or nothing to leave the filter out."""
    filters = {"sku": SKU, "site_id": SITE, **days}
    line = {
        "at": ctx.clock().isoformat(), "clock_offset_days": ctx.audit.clock_offset_days, "event": "outcome",
        "client": ctx.settings.client, "agent": helpers.MAPPING.agent, "tool": "get_demand_history",
        "action": "ReadData", "params": {"dataset": "demand_daily", "filters": filters}, "result": "done",
    }
    with ctx.audit.path.open("a", encoding="ascii") as handle:
        handle.write(json.dumps(line) + "\n")


def assert_held(ctx) -> str:
    decision, tool = propose(ctx, 101)
    assert decision.outcome is Outcome.HOLD and held_for(decision) == ["demand_not_read"], decision.reason
    assert tool.calls == []
    return decision.reason


def assert_runs(ctx) -> None:
    decision, tool = propose(ctx, 101)
    assert decision.allowed and len(tool.calls) == 1, decision.reason


@pytest.mark.parametrize("days", [28, 29, 365])
def test_a_read_of_at_least_the_minimum_lets_the_change_run(tmp_path, days):
    ctx = required(tmp_path)
    logged_read(ctx, days=days)
    assert_runs(ctx)


@pytest.mark.parametrize("filters", [
    {"days": 27}, {"days": 1}, {}, {"days": None}, {"days": True}, {"days": "28"}, {"days": "365"},
    {"days": 28.0}, {"days": 90.5}, {"days": [28]},
])
def test_a_short_missing_or_wrongly_typed_days_value_is_held(tmp_path, filters):
    ctx = required(tmp_path)
    logged_read(ctx, **filters)
    assert_held(ctx)


def test_true_does_not_count_even_when_one_day_is_enough(tmp_path):
    ctx = required(tmp_path)
    ctx = replace(ctx, settings=replace(ctx.settings, demand_read=replace(RULE, min_days=1)))
    logged_read(ctx, days=True)
    assert_held(ctx)


@pytest.mark.parametrize("reads", [[14, 14], [27, 27, 27], [1] * 40])
def test_short_reads_do_not_add_up(tmp_path, reads):
    ctx = required(tmp_path)
    for days in reads:
        logged_read(ctx, days=days)
    assert_held(ctx)


def test_a_short_read_after_a_long_one_does_not_cancel_it(tmp_path):
    ctx = required(tmp_path)
    logged_read(ctx, days=28)
    logged_read(ctx, days=1)
    assert_runs(ctx)


def test_the_approver_is_told_that_a_short_read_does_not_count(tmp_path):
    ctx = required(tmp_path)
    logged_read(ctx, days=27)
    assert "a read of fewer than 28 days does not count" in assert_held(ctx)


def test_the_minimum_comes_from_the_settings(tmp_path):
    ctx = required(tmp_path)
    ctx = replace(ctx, settings=replace(ctx.settings, demand_read=replace(RULE, min_days=90)))
    logged_read(ctx, days=89)
    assert "fewer than 90 days" in assert_held(ctx)


# --- Settings --------------------------------------------------------------------------------------------------------


def load_with(tmp_path, demand_read):
    path = proxy_helpers.settings_file(tmp_path)
    values = yaml.safe_load(path.read_text())
    values["demand_read"] = demand_read
    path.write_text(yaml.safe_dump(values))
    return load_settings(path)


def quillmere_rule() -> dict:
    return yaml.safe_load(QUILLMERE_SETTINGS.read_text())["demand_read"]


def test_quillmere_asks_for_28_days():
    assert load_settings(QUILLMERE_SETTINGS).demand_read == replace(RULE, allowed_days=(28, 90, 182, 365))


@pytest.mark.parametrize("days", [1, 365])
def test_the_ends_of_the_allowed_range_load(tmp_path, days):
    assert load_with(tmp_path, quillmere_rule() | {"min_days": days, "allowed_days": [days]}).demand_read.min_days == days


@pytest.mark.parametrize("key, value", [
    ("min_days", 0), ("min_days", -1), ("min_days", 366), ("min_days", True), ("min_days", 28.0),
    ("min_days", "28"), ("min_days", None),
    ("days_filter", ""), ("days_filter", "  "), ("days_filter", 28), ("days_filter", None),
])
def test_each_bad_new_setting_is_refused(tmp_path, key, value):
    with pytest.raises(SettingsError, match=f"demand_read.{key}"):
        load_with(tmp_path, quillmere_rule() | {key: value})


@pytest.mark.parametrize("key", ["min_days", "days_filter"])
def test_each_missing_new_setting_is_refused(tmp_path, key):
    rule = quillmere_rule()
    del rule[key]
    with pytest.raises(SettingsError, match=f"missing keys.*{key}"):
        load_with(tmp_path, rule)


# --- Through the real proxy, mapping and tool server -----------------------------------------------------------------


def tool_server(monkeypatch):
    """quillmere-brands/tool_server.py, loaded with its own folder importable."""
    monkeypatch.syspath_prepend(str(BRANDS_DIR))
    spec = importlib.util.spec_from_file_location("quillmere_tool_server", BRANDS_DIR / "tool_server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def made_up_data(folder):
    """One item, with the columns both the guard and the tool server read."""
    data = helpers.write_data(folder, [{}], days=547)  # a year earlier too, for group 4
    policy = pd.read_csv(data / "policy_cover.csv")
    policy.assign(geo="UK", cover_days=10, reorder_point=120).to_csv(data / "policy_cover.csv", index=False)
    pd.DataFrame([{"as_of": helpers.DATA_END.isoformat(), "sku_id": SKU, "site_id": SITE, "geo": "UK",
                   "channel": "RETAIL", "on_hand": 100, "on_order": 0}]
                 ).to_csv(data / "inventory_position.csv", index=False)
    return data


@pytest.fixture
def world(tmp_path, monkeypatch):
    brands = tool_server(monkeypatch)
    data = made_up_data(tmp_path / "data")
    store = brands.Store(data, tmp_path / "applied.sqlite", BRANDS_DIR / "documents")
    settings = load_with(tmp_path, quillmere_rule())
    # This test is about the 28 day minimum, so short reads must reach it. The allowed list is tested in test_demand_read_allowed_days.py.
    settings = replace(settings, demand_read=replace(settings.demand_read, allowed_days=ALL_DAYS))
    proxy_helpers.make_stores(tmp_path / "client.yaml")
    ctx = GuardContext(
        load_planning_data(data, settings.history_days), settings, ChangeRecord.open(settings.record_path),
        helpers.Clock(), AuditLog.open(settings.audit_path), HoldQueue.open(settings.record_path),
        SupplierList(tmp_path / "suppliers.csv"),
    )
    tools = proxy_helpers.ThreadApp(brands.build_app(store, proxy_helpers.KEY))
    agents = [Agent(proxy_helpers.AGENT_ENV, proxy_helpers.TOKEN, QUILLMERE_MAPPING)]
    proxy = proxy_helpers.ThreadApp(GuardProxy(ctx, agents, Upstream(tools.url, proxy_helpers.KEY)).app())
    try:
        yield store, ctx, proxy.url
    finally:
        proxy.stop()
        tools.stop()


@pytest.mark.parametrize("days, expected", [(1, "held"), (27, "held"), (28, "allowed")])
def test_the_days_argument_reaches_the_log_as_a_number_and_decides(world, days, expected):
    store, ctx, url = world
    read = asyncio.run(proxy_helpers.call(url, "get_demand_history", {"sku": SKU, "site": SITE, "days": days}))
    change = asyncio.run(proxy_helpers.call(url, "propose_policy_change", {
        "sku": SKU, "site": SITE, "safety_stock": 101, "reorder_point": helpers.right_reorder_point(101),
        "reason": helpers.true_reason(101),
    }))
    assert proxy_helpers.status(read) == "allowed"
    assert proxy_helpers.status(change) == expected, proxy_helpers.result_text(change)
    logged = [line["params"]["filters"]["days"] for line in helpers.audit_lines(ctx)
              if line["event"] == "outcome" and line["tool"] == "get_demand_history"]
    assert logged == [days] and type(logged[0]) is int
    assert (store.latest_change(SKU, SITE) is None) == (expected == "held")
