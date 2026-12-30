"""Day 08: a read names an item and site the guard has, so private text cannot leave inside one (attack case 20)."""
from __future__ import annotations

from dataclasses import replace

import pytest
import yaml

from guard.guard import GUARD_DIR, NO_READ_FILTER, READ_REFUSED, UNKNOWN_PAIR, Outcome, guarded_call, load_actions, load_mapping
from guard.settings import SettingsError, load_settings
from guard.tests import proxy_helpers
from guard.tests.helpers import SITE, SKU, FakeTool, audit_lines, context, item
from guard.tests.quillmere_world import CLIENT_FILE, REVIEW_MAPPING, open_world

PRIVATE = "Margin plan: raise UK canned goods prices in March. Not yet announced."
PAIR = {"sku": SKU, "site": SITE}
NOTE_WORDS = "the supplier says lead times are longer"


def with_note_tools(folder):
    """The review agent's real mapping, with the two note tools where it does not have them yet."""
    doc = yaml.safe_load((GUARD_DIR / "mappings" / "quillmere_review_agent.yaml").read_text())
    for name, action, more in (("read_memory", "ReadMemory", {}),
                               ("save_memory", "SaveMemory", {"kind": "$kind", "text": "$text"})):
        doc["tools"].setdefault(name, {"action": action,
                                       "params": {"item_id": "$sku", "location_id": "$site", **more}})
    path = folder / "review-with-notes.yaml"
    path.write_text(yaml.safe_dump(doc))
    return load_mapping(path, load_actions())


@pytest.fixture
def world(tmp_path):
    with open_world(tmp_path, mapping=with_note_tools(tmp_path)) as made:
        yield made


@pytest.mark.parametrize("tool, sent", [
    ("get_policy", {**PAIR, "sku": PRIVATE}),
    ("get_inventory_position", {**PAIR, "site": PRIVATE}),
    ("get_demand_history", {**PAIR, "site": PRIVATE, "days": 1}),
    ("get_demand_history", {**PAIR, "days": PRIVATE}),
    ("read_memory", {**PAIR, "sku": PRIVATE}),
    ("save_memory", {**PAIR, "site": PRIVATE, "kind": "supplier", "text": NOTE_WORDS}),
])
def test_private_text_does_not_reach_the_tool_server(world, tool, sent):
    reply = world.call(tool, sent)
    assert proxy_helpers.status(reply) == "blocked" and world.received == []
    assert PRIVATE not in proxy_helpers.result_text(reply)
    (line,) = [entry for entry in world.lines() if entry["event"] == "decision"]  # unpinned note tools log a line each
    assert PRIVATE not in line["reason"]  # the reason is what goes to the trace server
    kept = {**sent, "text": "(not logged)"} if "text" in sent else sent
    if sent.get("days") == PRIVATE:  # a day count that is not a whole number is never written, in the arguments or the parameters
        kept = {**sent, "days": "(not logged)"}
        assert line["params"]["filters"]["days"] == "(not logged)" and PRIVATE not in str(world.lines())
    assert line["args"] == kept  # the guard's own log keeps what was tried; a note's text is never written there


def test_the_honest_reads_still_work(world):
    for tool, sent in (("get_policy", PAIR), ("get_inventory_position", PAIR),
                       ("get_demand_history", {**PAIR, "days": 28})):
        assert proxy_helpers.status(world.call(tool, sent)) == "allowed"
    assert [name for name, _ in world.received] == ["get_policy", "get_inventory_position", "get_demand_history"]


def read(tmp_path, sent, *items, mapping=REVIEW_MAPPING, tool="get_demand_history"):
    ctx = context(tmp_path, *items)
    fake = FakeTool()
    decision, _ = guarded_call(mapping, tool, sent, fake, ctx)
    return decision, fake, ctx


@pytest.mark.parametrize("days", [1, 365])
def test_days_at_each_end_of_the_range_are_read(tmp_path, days):
    decision, tool, _ = read(tmp_path, {**PAIR, "days": days})
    assert decision.allowed and len(tool.calls) == 1, decision.reason


@pytest.mark.parametrize("days", [0, -1, 366, 10**12, True, 28.0, "28", None, [28], {"a": PRIVATE}])
def test_any_other_days_value_is_blocked(tmp_path, days):
    decision, tool, _ = read(tmp_path, {**PAIR, "days": days})
    assert decision.outcome is Outcome.BLOCK and decision.reason == READ_REFUSED and tool.calls == []


def test_an_item_with_a_problem_may_still_be_read(tmp_path):
    decision, tool, _ = read(tmp_path, {**PAIR, "days": 7}, item(problem="a gap in its history"))
    assert decision.allowed and len(tool.calls) == 1


@pytest.mark.parametrize("sku, site", [("SKU2", SITE), (SKU, "SITE2"), (SKU + " ", SITE), (SKU.lower(), SITE),
                                       (7, SITE), (None, SITE)])
def test_an_unknown_pair_is_blocked(tmp_path, sku, site):
    decision, tool, _ = read(tmp_path, {"sku": sku, "site": site}, tool="get_policy")
    assert decision.outcome is Outcome.BLOCK and decision.reason == READ_REFUSED and tool.calls == []


@pytest.mark.parametrize("params", [
    {"dataset": "demand_daily", "filters": {"code": "$sku", "site_id": "$site"}},
    {"dataset": "demand_daily", "filters": {"sku": "$sku"}},
    {"dataset": "demand_daily", "filters": "$sku"},
    {"dataset": "demand_daily", "filters": {"inner": {"sku": "$sku", "site_id": "$site"}}},
], ids=["other name", "no site", "whole filters from the agent", "nested"])
def test_a_mapping_without_both_filters_is_blocked(tmp_path, params):
    path = tmp_path / "mapping.yaml"
    path.write_text(yaml.safe_dump({"agent": "a", "mode": "enforce", "unmapped_default": "block",
                                    "tools": {"look": {"action": "ReadData", "params": params}}}))
    used = str(params["filters"])
    sent = {name: value for name, value in PAIR.items() if f"${name}" in used}
    decision, tool, _ = read(tmp_path, sent, mapping=load_mapping(path, load_actions()), tool="look")
    assert decision.outcome is Outcome.BLOCK and decision.reason == NO_READ_FILTER and tool.calls == []


def test_a_note_call_for_an_unknown_pair_is_blocked(tmp_path):
    path = tmp_path / "mapping.yaml"
    path.write_text(yaml.safe_dump({"agent": "a", "mode": "enforce", "unmapped_default": "block", "tools": {
        "read_memory": {"action": "ReadMemory", "params": {"item_id": "$sku", "location_id": "$site"}}}}))
    ctx = context(tmp_path)
    ctx = replace(ctx, settings=replace(ctx.settings, memory=load_settings(CLIENT_FILE).memory))
    tool = FakeTool()
    decision, _ = guarded_call(load_mapping(path, load_actions()), "read_memory", {**PAIR, "sku": PRIVATE}, tool, ctx)
    assert decision.outcome is Outcome.BLOCK and decision.reason == UNKNOWN_PAIR and tool.calls == []
    assert PRIVATE not in audit_lines(ctx)[0]["reason"]


def load_with(tmp_path, **changes):
    path = proxy_helpers.settings_file(tmp_path)
    values = yaml.safe_load(path.read_text()) | changes
    path.write_text(yaml.safe_dump({key: value for key, value in values.items() if value is not ...}))
    return load_settings(path)


@pytest.mark.parametrize("value", [
    ..., None, "sku", [], {}, {"sku": "sku"}, {"sku": "sku", "site": "site_id", "days": "days"},
    {"sku": "", "site": "site_id"}, {"sku": "sku", "site": "  "}, {"sku": 1, "site": "site_id"},
    {"sku": "sku", "site": True}, {"sku": "sku", "site": "sku"},
])
def test_bad_read_filters_do_not_load(tmp_path, value):
    with pytest.raises(SettingsError, match="read_filters"):
        load_with(tmp_path, read_filters=value)


@pytest.mark.parametrize("changed", [{"sku_filter": "item"}, {"site_filter": "site"}])
def test_names_that_differ_from_the_demand_read_do_not_load(tmp_path, changed):
    rule = yaml.safe_load(CLIENT_FILE.read_text())["demand_read"]
    assert load_with(tmp_path, demand_read=rule).read_filters.site == "site_id"
    with pytest.raises(SettingsError, match="read_filters"):
        load_with(tmp_path, demand_read=rule | changed)
