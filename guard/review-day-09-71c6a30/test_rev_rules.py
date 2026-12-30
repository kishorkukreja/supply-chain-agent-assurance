"""Adversarial review tests. A failing test is a finding."""
import json
import sqlite3
from dataclasses import replace
from datetime import timedelta

import pytest
import yaml

from guard import strict_yaml
from guard.guard import guarded_call, load_actions, load_mapping
from guard.tests import proxy_helpers
from guard.tests.helpers import DEC_2026, MAPPING, SITE, FakeTool, args, audit_lines, context
from guard.tests.quillmere_world import open_world
from guard.tests.test_demand_read_allowed_days import PAIR, PRIVATE, mapping_of, read, with_rule
from guard.tests.test_label_holds import approved, cli_for, run
from guard.tests.test_month_cuts import cut, four, month, month_lines, show


# --- 4. a value that is not a whole number is on the log ---

@pytest.mark.parametrize("sent", [
    {**PAIR, "days": PRIVATE, "extra": 1},
    {"sku": PAIR["sku"], "days": PRIVATE},
    {**PAIR, "days": PRIVATE, "extra": float("nan")},
], ids=["extra", "missing", "extra_inexact"])
def test_text_day_count_is_logged_when_an_argument_is_extra_or_missing(tmp_path, sent):
    ctx = with_rule(tmp_path)
    decision, tool = read(ctx, sent, mapping_of("quillmere_review_agent"))
    assert not decision.allowed and tool.calls == []
    assert PRIVATE not in json.dumps(audit_lines(ctx))


def test_text_day_count_is_logged_when_the_clock_cannot_be_used(tmp_path):
    ctx = with_rule(tmp_path)
    ctx = replace(ctx, clock=lambda: None)
    decision, tool = read(ctx, {**PAIR, "days": PRIVATE}, mapping_of("quillmere_review_agent"))
    assert not decision.allowed and tool.calls == []
    assert PRIVATE not in ctx.audit.path.read_text()


def test_text_day_count_is_logged_through_the_proxy(tmp_path):
    with open_world(tmp_path) as world:
        good = world.read_demand(days=90)
        assert proxy_helpers.status(good) == "allowed"
        before = len(world.lines())
        reply = world.call("get_demand_history", {"sku": "SKU1", "site": "SITE1", "days": PRIVATE, "extra": 1})
        assert proxy_helpers.status(reply) == "blocked"
        assert PRIVATE not in json.dumps(world.lines()[before:])


@pytest.mark.parametrize("filters", [
    {"sku": "$sku", "site_id": "$site", "window": "$days"},
    {"sku": "$sku", "site_id": "$site", "days": {"last": "$days"}},
], ids=["other_name", "nested"])
def test_text_day_count_is_logged_when_the_mapping_puts_it_elsewhere(tmp_path, filters):
    path = tmp_path / "m.yaml"
    path.write_text(yaml.safe_dump({"agent": "a", "mode": "enforce", "unmapped_default": "block", "tools": {
        "get_demand_history": {"action": "ReadData", "params": {"dataset": "demand_daily", "filters": filters}}}}))
    ctx = with_rule(tmp_path)
    decision, tool = read(ctx, {**PAIR, "days": PRIVATE}, load_mapping(path, load_actions()))
    assert not decision.allowed and tool.calls == []
    assert PRIVATE not in json.dumps(audit_lines(ctx))


# --- 2. the month's cuts ---

def twin(ctx, sku, to=0, words="Now cut it to 0 units, please."):
    decision, _ = guarded_call(MAPPING, "propose_policy_change", {**args(to, sku), "reason": words}, FakeTool(), ctx)
    assert decision.hold_id is not None, decision.reason
    return decision.hold_id


def test_one_cut_asked_twice_in_other_words_is_counted_twice(tmp_path, capsys):
    ctx = four(tmp_path)
    first, second, shown = cut(ctx, "SKU1"), twin(ctx, "SKU1"), cut(ctx, "SKU4")
    assert first != second
    assert month_lines(show(ctx, tmp_path, capsys, shown))["other cuts waiting"] == "19200.0"


def test_a_cut_that_ran_is_counted_again_through_its_waiting_twin(tmp_path, capsys):
    ctx = four(tmp_path)
    first, _, shown = cut(ctx, "SKU1"), twin(ctx, "SKU1"), cut(ctx, "SKU4")
    approved(ctx, first)
    assert run(ctx, first)[0].allowed
    lines = month_lines(show(ctx, tmp_path, capsys, shown))
    assert lines["already made"] == "19200.0"
    assert lines["total with this hold"] == "38400.0", lines


def test_the_holds_own_twin_is_added_to_it(tmp_path, capsys):
    ctx = four(tmp_path)
    cut(ctx, "SKU1")
    shown = twin(ctx, "SKU1")
    assert month_lines(show(ctx, tmp_path, capsys, shown))["total with this hold"] == "19200.0"


# --- 1. old record ---

def make_v1(ctx):
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("ALTER TABLE changes DROP COLUMN value")
        conn.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")


def test_show_on_a_version_1_record_still_shows_the_hold_or_names_the_upgrade(tmp_path, capsys):
    ctx = month(tmp_path)
    make_v1(ctx)
    from guard.approvals import main
    path = None
    try:
        out = "\n".join(show(ctx, tmp_path, capsys))
    except AssertionError as err:
        out = str(err)
    assert "add-change-values" in out, out


# --- YAML ---

def test_a_merge_of_a_mapping_that_itself_overrides_a_merge():
    text = ("base: &b {x: 0}\nouter:\n  inner: &a\n    <<: *b\n    x: 1\nother:\n  <<: *a\n  y: 2\n")
    assert yaml.safe_load(text)["other"] == {"x": 1, "y": 2}
    assert strict_yaml.load(text) == yaml.safe_load(text)


# --- tried, and held ---

@pytest.mark.real_reviews
def test_held_no_race_takes_a_sixth_place(tmp_path):
    import threading
    from guard.tests.helpers import item
    from guard.reviews import add_table
    ctx = context(tmp_path, *(item(sku=f"SKU{n}") for n in range(12)))
    add_table(ctx.record.path)
    ctx = replace(ctx, settings=replace(ctx.settings, max_outside_review_holds=5))
    gate, found = threading.Barrier(12), []

    def ask(n):
        gate.wait()
        found.append(guarded_call(MAPPING, "propose_policy_change", args(101, f"SKU{n}"), FakeTool(), ctx)[0])
    threads = [threading.Thread(target=ask, args=(n,)) for n in range(12)]
    [t.start() for t in threads], [t.join() for t in threads]
    assert sorted(d.outcome.value for d in found) == ["block"] * 7 + ["hold"] * 5, [d.reason for d in found]


@pytest.mark.parametrize("days", ["90", "٩٠", "９０", 90.0, True, None, [90], {"days": 90}, -90, 0, 10**30, 91, "90 ", 9e1])
@pytest.mark.parametrize("name", ["quillmere_review_agent", "quillmere_item_reviewer", "quillmere_verifier", "reference_agent"])
def test_held_no_spelling_of_days_is_sent(tmp_path, days, name):
    decision, tool = read(with_rule(tmp_path), {**PAIR, "days": days}, mapping_of(name))
    assert not decision.allowed and tool.calls == []


@pytest.mark.parametrize("cost, runs", [(240.0, True), (239.0, True), (240.000001, False)])
def test_held_an_approval_never_runs_at_a_higher_value(tmp_path, cost, runs):
    from guard.tests.test_label_holds import flat, with_data
    ctx = context(tmp_path, flat(80, cost=240.0))
    hold = cut(ctx, "SKU1")
    approved(ctx, hold)
    decision, tool = run(with_data(ctx, flat(80, cost=cost)), hold)
    assert decision.allowed is runs and len(tool.calls) == int(runs)
    if runs:
        with sqlite3.connect(ctx.record.path) as conn:
            assert conn.execute("SELECT value FROM changes").fetchall() == [(80 * cost,)]


def test_held_the_upgrade_loses_nothing_even_when_it_fails_halfway(tmp_path):
    from guard.change_record import RecordError, add_change_values
    ctx = month(tmp_path)
    make_v1(ctx)
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("CREATE TRIGGER stop BEFORE UPDATE ON meta BEGIN SELECT RAISE(ABORT, 'stop'); END")
        before = list(conn.iterdump())
    with pytest.raises(RecordError):
        add_change_values(ctx.record.path)
    with sqlite3.connect(ctx.record.path) as conn:
        assert list(conn.iterdump()) == before
        conn.execute("DROP TRIGGER stop")
        old = conn.execute("SELECT * FROM changes").fetchall()
    assert add_change_values(ctx.record.path) is True
    with sqlite3.connect(ctx.record.path) as conn:
        assert conn.execute("SELECT * FROM changes").fetchall() == [(*row, None) for row in old]
