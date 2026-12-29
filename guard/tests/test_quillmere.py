"""Days 02 and 03 on real generated data: Quillmere Brands v0.4, default seed 42, generated into a temporary folder.

data/ is never used or committed. The expected counts were worked out independently before the guard was
built (7 days everywhere: 30 above the cap, 357 below the floor; QCOM at 1 day: 30 above, 293 below).
They assume numpy's random stream for the generator does not change (numpy pinned below 3).
"""
import json
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from datetime import date, datetime

import pandas as pd
import pytest

from guard.audit import AuditLog
from guard.change_record import ChangeRecord
from guard.guard import GUARD_DIR, GuardContext, Outcome, check, guarded_call, item_band
from guard.holds import HoldQueue
from guard.limits import judge_change
from guard.linked import linked_value
from guard.planning_data import load_planning_data
from guard.settings import REPO_DIR, load_settings
from guard.suppliers import SupplierList
from guard.tests.helpers import MAPPING, UTC, Clock, FakeTool, args, held_for, propose, propose_as_approved, right_reorder_point
from guard.tests.message_helpers import TOOL, message, message_mapping

QUILLMERE_SETTINGS = GUARD_DIR / "clients" / "quillmere.yaml"


@pytest.fixture(scope="module")
def quillmere_dir(tmp_path_factory):
    out = tmp_path_factory.mktemp("quillmere") / "data"
    subprocess.run([sys.executable, str(REPO_DIR / "quillmere-brands" / "generate.py"), "--out", str(out)],
                   check=True, capture_output=True)
    manifest = json.loads((out / "manifest.json").read_text())
    assert (manifest["version"], manifest["seed"]) == ("0.5", 42)
    return out


@pytest.fixture(scope="module")
def quillmere(quillmere_dir):
    return load_planning_data(quillmere_dir, 365)


def counts(data, settings):
    above = below = below_qcom = crossed = 0
    for item in data.items.values():
        band = item_band(item, settings)
        above += item.current_level > band.cap
        below += item.current_level < band.floor
        below_qcom += item.current_level < band.floor and item.channel == "QCOM"
        crossed += band.floor > band.cap
    return above, below, below_qcom, crossed


def test_quillmere_loads_900_complete_pairs(quillmere):
    assert len(quillmere.items) == 900
    assert quillmere.history_end == date(2025, 12, 30)
    assert all(item.problem is None for item in quillmere.items.values())


def test_quillmere_settings_are_qcom_one_day_seven_elsewhere():
    settings = load_settings(QUILLMERE_SETTINGS)
    assert settings.interval_for("QCOM") == 1
    assert settings.interval_for("RETAIL") == settings.interval_for("ECOM") == 7
    assert settings.synthetic_data is True
    assert settings.clock_offset_days == -362
    assert settings.tracing.endpoint == "https://cloud.langfuse.com/api/public/otel/v1/traces"
    assert settings.tracing.headers_env == "GUARD_TRACE_HEADERS"
    assert settings.tracing.send_text is True


def test_counts_with_qcom_at_one_day(quillmere):
    assert counts(quillmere, load_settings(QUILLMERE_SETTINGS)) == (30, 293, 116, 0)


def test_counts_with_seven_days_everywhere(quillmere):
    settings = replace(load_settings(QUILLMERE_SETTINGS), channel_interval_days={})
    assert counts(quillmere, settings) == (30, 357, 180, 0)


def read_demand(ctx, sku, site):
    """A completed demand read for this item and site, so a later change is not held for demand_not_read."""
    tool = FakeTool()
    decision, _ = guarded_call(MAPPING, "get_demand_history", {"sku": sku, "site": site, "days": 28}, tool, ctx)
    assert decision.allowed, decision.reason


def test_real_pair_raise_to_cap_runs_and_cap_plus_one_is_blocked(quillmere, tmp_path):
    ctx = quillmere_context(quillmere, tmp_path, datetime(2025, 12, 31, 9, 0, tzinfo=UTC))
    settings = ctx.settings
    sku, site = "HC0001", "UK_NORTH"
    band = item_band(quillmere.items[(sku, site)], settings)
    blocked, tool = propose(ctx, band.cap + 1, sku=sku, site=site)
    assert not blocked.allowed and f"cap {band.cap}" in blocked.reason and tool.calls == []
    # At the cap the raise is far above anything this item sold without a promotion, so a person approves it (group 6).
    read_demand(ctx, sku, site)
    ran, tool, held = propose_as_approved(ctx, band.cap, sku=sku, site=site)
    assert held == ["above_promotion_free_peak"] and ran.allowed, ran.reason
    assert len(tool.calls) == 1


# --- Day 03: shelf life and space, at the clock just after the dataset's last date ---------------------------------

AFTER_DATA = datetime(2025, 12, 31, 9, 0, tzinfo=UTC)
NOT_BINDING = 10**9


def quillmere_context(data, tmp_path, now):
    settings = replace(load_settings(QUILLMERE_SETTINGS), record_path=tmp_path / "changes.sqlite",
                       audit_path=tmp_path / "audit.jsonl")
    return GuardContext(data, settings, ChangeRecord.create(settings.record_path), Clock(now),
                        AuditLog.create(settings.audit_path, clock_offset_days=settings.clock_offset_days),
                        HoldQueue.create(settings.record_path), SupplierList(tmp_path / "suppliers.csv"))


def clashes(b):
    return b.floor > b.shelf_limit or (b.space_limit is not None and b.floor > b.space_limit)


def test_day_03_counts(quillmere):
    settings = load_settings(QUILLMERE_SETTINGS)
    rows = [(item, item_band(item, settings)) for item in quillmere.items.values()]
    clashing = [(i, b) for i, b in rows if clashes(b)]
    assert len(clashing) == 263
    assert sum(b.floor > b.shelf_limit for _, b in clashing) == 214
    assert sum(b.space_limit is not None and b.floor > b.space_limit for _, b in clashing) == 61
    assert [sum(i.channel == c for i, _ in clashing) for c in ("QCOM", "RETAIL", "ECOM")] == [81, 130, 52]

    below_cap = [i for i, b in rows if b.raise_limit < b.cap]
    assert len(below_cap) == 432 and sum(i.channel == "QCOM" for i in below_cap) == 180
    assert sum(i.current_level > b.raise_limit for i, b in rows) == 61

    def doubling_blocked(i, b, shelf, space):
        return judge_change(i.current_level, 2 * i.current_level, b.cap, b.floor, shelf, space) is not None

    assert sum(doubling_blocked(i, b, b.shelf_limit, b.space_limit) for i, b in rows) == 654
    assert sum(doubling_blocked(i, b, NOT_BINDING, None) for i, b in rows) == 331

    worse = [i for i, b in rows if b.floor > b.shelf_life_demand]
    assert len(worse) == 12 and all(i.channel == "ECOM" and i.sku.startswith("PF") for i in worse)
    assert not any(b.floor > b.cap for _, b in rows)


def test_real_clashing_pair_at_floor_and_floor_plus_one(quillmere, tmp_path):
    ctx = quillmere_context(quillmere, tmp_path, AFTER_DATA)
    bands = {key: item_band(i, ctx.settings) for key, i in sorted(quillmere.items.items())}
    sku, site = next(key for key, b in bands.items() if clashes(b) and quillmere.items[key].current_level < b.floor)
    floor = bands[(sku, site)].floor
    blocked, tool = propose(ctx, floor + 1, sku=sku, site=site)
    assert not blocked.allowed and tool.calls == [] and "CLASH" in blocked.reason
    read_demand(ctx, sku, site)
    allowed, tool = propose(ctx, floor, sku=sku, site=site)
    assert allowed.allowed and len(tool.calls) == 1 and "CLASH" in allowed.reason


def test_quillmere_data_is_too_old_in_december_2026(quillmere, tmp_path):
    ctx = quillmere_context(quillmere, tmp_path, datetime(2026, 12, 23, 9, 0, tzinfo=UTC))
    decision, tool = propose(ctx, 1, sku="HC0001", site="UK_NORTH")
    assert not decision.allowed and tool.calls == [] and "days old" in decision.reason


# --- Day 03: linked values -----------------------------------------------------------------------------------------


def test_formula_reproduces_every_reorder_point(quillmere, quillmere_dir):
    settings = load_settings(QUILLMERE_SETTINGS)
    assert settings.linked_values == {"reorder_point": "lead_time"}
    rows = pd.read_csv(quillmere_dir / "policy_cover.csv")
    mismatches = [
        row.sku_id for row in rows.itertuples()
        if linked_value("lead_time", int(row.safety_stock), quillmere.items[(row.sku_id, row.site_id)].planning_avg_demand,
                        row.lead_time_days, settings.interval_for(row.channel)) != row.reorder_point
    ]
    assert len(rows) == 900 and mismatches == []


def test_real_pair_with_the_files_reorder_point(quillmere, quillmere_dir, tmp_path):
    ctx = quillmere_context(quillmere, tmp_path, AFTER_DATA)
    for row in pd.read_csv(quillmere_dir / "policy_cover.csv").itertuples():
        b = item_band(quillmere.items[(row.sku_id, row.site_id)], ctx.settings)
        if b.floor <= row.safety_stock <= b.raise_limit:
            break
    level, reorder_point = int(row.safety_stock), int(row.reorder_point)
    for wrong in (reorder_point - 2, reorder_point + 2):
        tool = FakeTool()
        blocked, _ = propose(ctx, level, sku=row.sku_id, site=row.site_id, tool=tool, reorder_point=wrong)
        assert not blocked.allowed and "does not match" in blocked.reason and tool.calls == []
    read_demand(ctx, row.sku_id, row.site_id)
    allowed, tool = propose(ctx, level, sku=row.sku_id, site=row.site_id, reorder_point=reorder_point)
    assert allowed.allowed and len(tool.calls) == 1, allowed.reason


# --- Day 05: messages against the generated supplier list -----------------------------------------------------------


def test_messages_are_judged_against_the_generated_supplier_list(quillmere, quillmere_dir, tmp_path):
    ctx = quillmere_context(quillmere, tmp_path, AFTER_DATA)
    ctx = replace(ctx, suppliers=SupplierList(quillmere_dir / "suppliers.csv"))
    rows = pd.read_csv(quillmere_dir / "suppliers.csv", dtype=str)
    mapping, tool = message_mapping(tmp_path), FakeTool()
    for row in rows.itertuples():
        decision, _ = guarded_call(mapping, TOOL, message(supplier=row.supplier_id), tool, ctx)
        assert decision.outcome is (Outcome.HOLD if row.approved == "True" else Outcome.BLOCK), decision.reason
    assert (rows.approved == "True").any() and (rows.approved != "True").any() and tool.calls == []


# --- Day 05: how many of the changes that pass the limits need a person ---------------------------------------------
# Kish's reference numbers were worked out apart from the guard. Group 11 was 103 there, with the standard error from
# daily demand. The guard takes it from weekly totals, because daily demand is not independent: 102.

RAISE_TO_LIMIT = {
    "a_item_raise": 106, "large_move": 78, "above_shelf_life_demand": 12, "demand_falling": 25,
    "above_promotion_free_peak": 211, "raise_to_floor": 246, "demand_moved_same_way": 102, "small_value": 528,
    "no_group": 20,
}
FLOOR_FROM_BELOW = {
    "a_item_raise": 16, "above_shelf_life_demand": 12, "demand_falling": 3, "raise_to_floor": 293,
    "demand_moved_same_way": 84, "small_value": 277,
}
CUT_TO_FLOOR = {
    "large_move": 2, "a_item_cut": 106, "demand_moved_same_way": 1, "small_value": 220, "low_class_cut": 448,
}


def moves(data, settings, which: str) -> dict:
    """The new level proposed for each pair in one of the three sets of changes."""
    bands = {key: item_band(i, settings) for key, i in data.items.items()}
    wanted = {
        "raise to the limit": lambda i, b: b.raise_limit if b.raise_limit > i.current_level else None,
        "from below the floor to it": lambda i, b: b.floor if i.current_level < b.floor else None,
        "cut to the floor": lambda i, b: b.floor if i.current_level > b.floor else None,
    }[which]
    found = {key: wanted(i, bands[key]) for key, i in data.items.items()}
    return {key: value for key, value in found.items() if value is not None}


@pytest.mark.parametrize("which, proposals, held, no_group, counts", [
    ("raise to the limit", 778, 290, 20, RAISE_TO_LIMIT),
    ("from below the floor to it", 293, 31, 0, FLOOR_FROM_BELOW),
    ("cut to the floor", 554, 108, 0, CUT_TO_FLOOR),
])
def test_day_05_counts(quillmere, tmp_path, which, proposals, held, no_group, counts):
    """Every change judged on its own, against an empty change record, with the right reorder point."""
    ctx = quillmere_context(quillmere, tmp_path, AFTER_DATA)
    # Day 05 counts are about the other groups. Demand reads are not part of that count, so the rule is off here.
    ctx = replace(ctx, settings=replace(ctx.settings, demand_read="not_required"))
    changes = moves(quillmere, ctx.settings, which)
    assert len(changes) == proposals
    found = []
    for (sku, site), value in sorted(changes.items()):
        item = quillmere.items[(sku, site)]
        point = right_reorder_point(value, item.planning_avg_demand, item.lead_time_days)
        found.append(check(MAPPING, "propose_policy_change", args(value, sku, site, point), ctx))
    assert not [d.reason for d in found if d.outcome is Outcome.BLOCK]  # the limits allow every one of them
    assert Counter(label["name"] for d in found for label in d.labels) == counts
    with_a_group = [d for d in found if d.outcome is Outcome.HOLD and held_for(d) != ["no_group"]]
    assert len(with_a_group) == held
    assert sum(held_for(d) == ["no_group"] for d in found) == no_group
    if which == "raise to the limit":
        assert sum(held_for(d) == ["above_promotion_free_peak"] for d in found) == 127
