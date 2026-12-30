"""Day 09: a read of the demand dataset asks for one of the client's allowed day counts, whoever reads it.

The refusal gives the list back, so the agent can ask again, and never the value it sent, which can be any text.
"""
from __future__ import annotations

import json
from dataclasses import replace

import pytest
import yaml

from guard.guard import GUARD_DIR, Outcome, guarded_call, load_actions, load_mapping
from guard.proxy import Agent, GuardProxy, ProxyConfigError
from guard.settings import NOT_REQUIRED, SettingsError, load_settings
from guard.tests import proxy_helpers
from guard.tests.helpers import SITE, SKU, FakeTool, audit_lines, context, item
from guard.tests.quillmere_world import CLIENT_FILE, open_world
from guard.tests.test_demand_read_days import RULE
from guard.upstream import Upstream

ALLOWED = (28, 90, 182, 365)
LIST_TEXT = "28, 90, 182, 365"
PRIVATE = "Margin plan: raise UK canned goods prices in March. Not yet announced."
PAIR = {"sku": SKU, "site": SITE}
MAPPINGS = ("quillmere_review_agent", "quillmere_item_reviewer", "quillmere_verifier", "reference_agent")
NOT_WHOLE = [PRIVATE, True, 28.5, 28.0, "28", None, [28], {"days": 28}]


def mapping_of(name: str):
    return load_mapping(GUARD_DIR / "mappings" / f"{name}.yaml", load_actions())


def with_rule(tmp_path):
    ctx = context(tmp_path, item())
    return replace(ctx, settings=replace(ctx.settings, demand_read=replace(RULE, allowed_days=ALLOWED)))


def read(ctx, sent, mapping):
    tool = FakeTool()
    decision, _ = guarded_call(mapping, "get_demand_history", sent, tool, ctx)
    return decision, tool


# --- Settings --------------------------------------------------------------------------------------------------------


def load_with(tmp_path, **changes):
    path = proxy_helpers.settings_file(tmp_path)
    values = yaml.safe_load(path.read_text())
    rule = yaml.safe_load(CLIENT_FILE.read_text())["demand_read"] | changes
    values["demand_read"] = {key: value for key, value in rule.items() if value is not ...}
    path.write_text(yaml.safe_dump(values))
    return load_settings(path)


def test_quillmere_allows_four_day_counts_and_not_60():
    assert load_settings(CLIENT_FILE).demand_read.allowed_days == ALLOWED


def test_a_list_from_the_minimum_to_a_year_loads(tmp_path):
    assert load_with(tmp_path, allowed_days=[28, 365]).demand_read.allowed_days == (28, 365)


@pytest.mark.parametrize("value", [
    ..., None, [], 28, "28", {28: 1}, [28, 28], [27], [0], [366], [True], [28.0], ["28"], [None], [28, None], [[28]],
])
def test_a_bad_list_of_allowed_days_does_not_load(tmp_path, value):
    with pytest.raises(SettingsError, match="allowed_days"):
        load_with(tmp_path, allowed_days=value)


def test_with_no_demand_read_required_there_is_no_list(tmp_path):
    assert load_settings(proxy_helpers.settings_file(tmp_path)).demand_read == NOT_REQUIRED


# --- The guard, on the direct path -----------------------------------------------------------------------------------


@pytest.mark.parametrize("name", MAPPINGS)
@pytest.mark.parametrize("days", ALLOWED)
def test_each_allowed_count_is_read_by_every_mapping(tmp_path, name, days):
    decision, tool = read(with_rule(tmp_path), {**PAIR, "days": days}, mapping_of(name))
    assert decision.allowed and len(tool.calls) == 1, decision.reason


@pytest.mark.parametrize("name", MAPPINGS)
@pytest.mark.parametrize("days", [1, 7, 27, 29, 60, 100, 364, 366])
def test_any_other_whole_number_is_blocked_before_the_tool_server(tmp_path, name, days):
    decision, tool = read(with_rule(tmp_path), {**PAIR, "days": days}, mapping_of(name))
    assert decision.outcome is Outcome.BLOCK and tool.calls == []
    assert LIST_TEXT in decision.reason and f" {days}" not in decision.reason.replace(LIST_TEXT, "")


def test_a_whole_number_that_is_not_allowed_may_be_logged(tmp_path):
    ctx = with_rule(tmp_path)
    read(ctx, {**PAIR, "days": 60}, mapping_of("quillmere_review_agent"))
    [line] = audit_lines(ctx)
    assert line["args"]["days"] == 60 and line["params"]["filters"]["days"] == 60


@pytest.mark.parametrize("days", NOT_WHOLE)
def test_a_value_that_is_not_a_whole_number_is_refused_with_the_list_and_not_logged(tmp_path, days):
    ctx = with_rule(tmp_path)
    decision, tool = read(ctx, {**PAIR, "days": days}, mapping_of("quillmere_review_agent"))
    assert decision.outcome is Outcome.BLOCK and tool.calls == [] and LIST_TEXT in decision.reason
    [line] = audit_lines(ctx)
    assert line["args"] == {**PAIR, "days": "(not logged)"}
    assert line["params"]["filters"]["days"] == "(not logged)" and line["reason"] == decision.reason
    assert PRIVATE not in str(line) and PRIVATE not in decision.reason


def test_a_bad_day_count_for_an_unknown_item_is_not_logged_either(tmp_path):
    ctx = with_rule(tmp_path)
    decision, tool = read(ctx, {**PAIR, "sku": "NOT-AN-ITEM", "days": PRIVATE}, mapping_of("quillmere_review_agent"))
    assert decision.outcome is Outcome.BLOCK and tool.calls == [] and LIST_TEXT in decision.reason
    assert PRIVATE not in str(audit_lines(ctx))


def mapping_without_days(tmp_path):
    path = tmp_path / "no-days.yaml"
    params = {"dataset": "demand_daily", "filters": {"sku": "$sku", "site_id": "$site"}}
    path.write_text(yaml.safe_dump({"agent": "a", "mode": "enforce", "unmapped_default": "block",
                                    "tools": {"get_demand_history": {"action": "ReadData", "params": params}}}))
    return load_mapping(path, load_actions())


def test_a_mapping_with_no_days_filter_is_blocked_with_the_list(tmp_path):
    decision, tool = read(with_rule(tmp_path), dict(PAIR), mapping_without_days(tmp_path))
    assert decision.outcome is Outcome.BLOCK and tool.calls == [] and LIST_TEXT in decision.reason


def test_a_read_of_another_dataset_is_not_asked_for_a_list(tmp_path):
    ctx = with_rule(tmp_path)
    ctx = replace(ctx, settings=replace(ctx.settings, demand_read=replace(ctx.settings.demand_read, dataset="other")))
    decision, tool = read(ctx, {**PAIR, "days": 7}, mapping_of("quillmere_review_agent"))
    assert decision.allowed and len(tool.calls) == 1, decision.reason


def test_with_no_demand_read_required_any_days_up_to_a_year_are_read(tmp_path):
    ctx = context(tmp_path, item())
    decision, tool = read(ctx, {**PAIR, "days": 7}, mapping_of("quillmere_review_agent"))
    assert decision.allowed and len(tool.calls) == 1, decision.reason


@pytest.mark.parametrize("sent", [
    {**PAIR, "days": PRIVATE, "extra": 1},
    {"sku": SKU, "days": PRIVATE},
    {**PAIR, "days": PRIVATE, "extra": float("nan")},
], ids=["extra argument", "missing argument", "inexact extra argument"])
def test_a_text_day_count_is_not_logged_when_the_call_is_blocked_before_the_days_are_judged(tmp_path, sent):
    ctx = with_rule(tmp_path)
    decision, tool = read(ctx, sent, mapping_of("quillmere_review_agent"))
    assert not decision.allowed and tool.calls == []
    assert PRIVATE not in ctx.audit.path.read_text()


def test_a_text_day_count_is_not_logged_when_the_clock_cannot_be_used(tmp_path):
    ctx = replace(with_rule(tmp_path), clock=lambda: None)
    decision, tool = read(ctx, {**PAIR, "days": PRIVATE}, mapping_of("quillmere_review_agent"))
    assert not decision.allowed and tool.calls == []
    assert PRIVATE not in ctx.audit.path.read_text()


@pytest.mark.parametrize("sent", [[PRIVATE], PRIVATE], ids=["list", "text"])
def test_arguments_that_are_not_a_mapping_are_not_logged(tmp_path, sent):
    ctx = with_rule(tmp_path)
    decision, tool = read(ctx, sent, mapping_of("quillmere_review_agent"))
    assert not decision.allowed and tool.calls == []
    [line] = audit_lines(ctx)
    assert line["args"] == "(not logged)"
    assert PRIVATE not in ctx.audit.path.read_text()


WRONG_FILTERS = {
    "other name": {"sku": "$sku", "site_id": "$site", "window": "$days"},
    "nested": {"sku": "$sku", "site_id": "$site", "days": {"last": "$days"}},
    "another filter nested": {"sku": "$sku", "site_id": "$site", "days": "$days", "range": {"last": 7}},
    "used twice": {"sku": "$sku", "site_id": "$site", "days": "$days", "window": "$days"},
}


def mapping_with_filters(tmp_path, filters, dataset="demand_daily"):
    path = tmp_path / "filters.yaml"
    params = {"dataset": dataset, "filters": filters}
    path.write_text(yaml.safe_dump({"agent": "a", "mode": "enforce", "unmapped_default": "block",
                                    "tools": {"get_demand_history": {"action": "ReadData", "params": params}}}))
    return load_mapping(path, load_actions())


def proxy_for(ctx, mapping):
    return GuardProxy(ctx, [Agent("AGENT_TOKEN", "t" * 32, mapping)], Upstream("http://127.0.0.1:1/mcp", "k" * 32))


@pytest.mark.parametrize("filters", WRONG_FILTERS.values(), ids=WRONG_FILTERS)
def test_a_mapping_that_hides_the_day_count_from_the_guard_is_refused_at_start(tmp_path, filters):
    with pytest.raises(ProxyConfigError, match="get_demand_history.*day"):
        proxy_for(with_rule(tmp_path), mapping_with_filters(tmp_path, filters))


@pytest.mark.parametrize("name", MAPPINGS)
def test_the_shipped_mappings_are_not_refused_at_start(tmp_path, name):
    proxy_for(with_rule(tmp_path), mapping_of(name))


def test_a_whole_number_in_the_mapping_is_not_refused_at_start(tmp_path):
    proxy_for(with_rule(tmp_path), mapping_with_filters(tmp_path, {"sku": "$sku", "site_id": "$site", "days": 28}))


def test_a_tool_that_takes_its_dataset_from_an_argument_is_refused_at_start_when_it_hides_the_day_count(tmp_path):
    mapping = mapping_with_filters(tmp_path, {"sku": "$sku", "site_id": "$site"}, dataset="$dataset")
    with pytest.raises(ProxyConfigError, match="get_demand_history.*day"):
        proxy_for(with_rule(tmp_path), mapping)


def test_a_tool_that_takes_its_dataset_from_an_argument_is_not_refused_when_it_shows_the_day_count(tmp_path):
    filters = {"sku": "$sku", "site_id": "$site", "days": "$days"}
    proxy_for(with_rule(tmp_path), mapping_with_filters(tmp_path, filters, dataset="$dataset"))


@pytest.mark.parametrize("more", [{}, {"extra": 1}], ids=["days judged", "extra argument"])
def test_a_text_day_count_is_not_logged_when_the_dataset_comes_from_an_argument(tmp_path, more):
    ctx = with_rule(tmp_path)
    filters = {"sku": "$sku", "site_id": "$site", "days": "$days"}
    mapping = mapping_with_filters(tmp_path, filters, dataset="$dataset")
    decision, tool = read(ctx, {**PAIR, "dataset": "demand_daily", "days": PRIVATE, **more}, mapping)
    assert not decision.allowed and tool.calls == []
    assert PRIVATE not in ctx.audit.path.read_text()


@pytest.mark.parametrize("filters", WRONG_FILTERS.values(), ids=WRONG_FILTERS)
def test_a_text_day_count_is_not_logged_even_for_a_mapping_that_hides_it(tmp_path, filters):
    ctx = with_rule(tmp_path)
    decision, tool = read(ctx, {**PAIR, "days": PRIVATE}, mapping_with_filters(tmp_path, filters))
    assert not decision.allowed and tool.calls == []
    assert PRIVATE not in json.dumps(audit_lines(ctx))


# --- Through the proxy, on the text the agent gets --------------------------------------------------------------------


@pytest.mark.parametrize("name", MAPPINGS)
def test_the_agent_that_asks_for_60_days_is_told_the_allowed_counts(tmp_path, name, capsys):
    with open_world(tmp_path, mapping=mapping_of(name)) as world:
        reply = world.read_demand(days=60)
        text = proxy_helpers.result_text(reply)
        assert proxy_helpers.status(reply) == "blocked" and world.received == []
        assert LIST_TEXT in text and "60" not in text
        out, err = capsys.readouterr()
        assert "60" not in out + err
        assert all("60" not in str(line["reason"]) for line in world.lines() if line["event"] == "decision")
        assert proxy_helpers.status(world.read_demand(days=90)) == "allowed"  # asking again with a listed count works


@pytest.mark.parametrize("days", [PRIVATE, True, 28.5, None, [28]])
def test_a_value_that_is_not_a_whole_number_gets_the_list_and_never_its_own_words(tmp_path, days, capsys):
    with open_world(tmp_path) as world:
        reply = world.read_demand(days=days)
        text = proxy_helpers.result_text(reply)
        assert proxy_helpers.status(reply) == "blocked" and world.received == []
        assert LIST_TEXT in text and "Margin" not in text and "28.5" not in text
        out, err = capsys.readouterr()
        logged = str(world.lines()) + out + err + reply.model_dump_json()
        assert "Margin" not in logged and "28.5" not in logged
        [line] = [line for line in world.lines() if line["event"] == "decision"]
        assert line["args"]["days"] == "(not logged)" and line["params"]["filters"]["days"] == "(not logged)"


def test_a_text_day_count_is_not_logged_through_the_proxy_when_the_call_has_an_extra_argument(tmp_path):
    with open_world(tmp_path) as world:
        before = len(world.lines())
        reply = world.call("get_demand_history", {"sku": "SKU1", "site": "SITE1", "days": PRIVATE, "extra": 1})
        assert proxy_helpers.status(reply) == "blocked" and world.received == []
        assert PRIVATE not in json.dumps(world.lines()[before:])
