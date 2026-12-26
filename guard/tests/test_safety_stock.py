"""Day 02: ChangeSafetyStock is limited by the item's own demand and lead time, once per SKU and site per run."""
import math
import textwrap
from datetime import date, datetime

import pytest
import yaml

from guard.change_record import ChangeRecord
from guard.guard import (
    ACTIONS_FILE,
    ACTIONS_WITH_LIMITS,
    Outcome,
    check,
    enforced_rules,
    guarded_call,
    load_actions,
    load_mapping,
)
from guard.tests.helpers import (
    MAPPING,
    SITE,
    SKU,
    UTC,
    Clock,
    FakeTool,
    args,
    band,
    context,
    item,
    planning,
    propose,
)

JAN_2027 = datetime(2027, 1, 5, 9, 0, tzinfo=UTC)


@pytest.fixture
def ctx(tmp_path):
    return context(tmp_path)


def level_inside(b):
    return (b.floor + b.cap) // 2


# --- No context means block ----------------------------------------------------------------------------


def test_change_without_context_is_blocked_by_check_and_guarded_call():
    decision = check(MAPPING, "propose_policy_change", args(100))
    assert not decision.allowed and "none were given" in decision.reason
    tool = FakeTool()
    decision, result = guarded_call(MAPPING, "propose_policy_change", args(100), tool)
    assert not decision.allowed and result is None and tool.calls == []


def test_read_without_context_is_blocked_and_never_runs():
    tool = FakeTool()
    decision, result = guarded_call(MAPPING, "get_policy", {"sku": SKU, "site": SITE}, tool)
    assert decision.outcome is Outcome.BLOCK and "no audit log" in decision.reason
    assert result is None and tool.calls == []


def test_check_still_previews_a_read_without_context():
    assert check(MAPPING, "get_policy", {"sku": SKU, "site": SITE}).allowed


def test_read_with_context_runs(tmp_path):
    tool = FakeTool()
    decision, result = guarded_call(MAPPING, "get_policy", {"sku": SKU, "site": SITE}, tool, context(tmp_path))
    assert decision.allowed and result == "ran" and tool.calls == [{"sku": SKU, "site": SITE}]


# --- Actions with no limits are blocked ----------------------------------------------------------------

NO_LIMIT_TOOLS = {
    "set_rop": ("{action: ChangeReorderPoint, params: {sku: $sku, site: $site, new_value: $v, reason: $r}}",
                {"sku": SKU, "site": SITE, "v": 10, "r": "x"}),
    "amend_po": ("{action: ChangePurchaseOrder, params: {po_id: $po, sku: $sku, new_qty: $q, new_date: $d, reason: $r}}",
                 {"po": "PO1", "sku": SKU, "q": 10, "d": "2027-01-01", "r": "x"}),
    "move_slot": ("{action: ChangeProductionSlot, params: {plant: $p, sku: $sku, slot_start: $t, qty: $q, reason: $r}}",
                  {"p": "PL1", "sku": SKU, "t": "2027-01-01T00:00", "q": 10, "r": "x"}),
    "email_supplier": ("{action: MessageSupplier, params: {supplier_id: $s, subject: $sub, body: $b}}",
                       {"s": "SUP1", "sub": "hi", "b": "x"}),
}


@pytest.mark.parametrize("tool_name", sorted(NO_LIMIT_TOOLS))
def test_actions_without_limits_are_blocked_and_never_run(tmp_path, tool_name):
    spec, call_args = NO_LIMIT_TOOLS[tool_name]
    path = tmp_path / "agent.yaml"
    path.write_text(f"agent: test-agent\nmode: enforce\nunmapped_default: block\ntools:\n  {tool_name}: {spec}\n")
    mapping = load_mapping(path, load_actions(ACTIONS_FILE))
    tool = FakeTool()
    decision, result = guarded_call(mapping, tool_name, call_args, tool, context(tmp_path))
    assert not decision.allowed and "no limits built yet" in decision.reason
    assert tool.calls == [] and result is None


def test_reorder_point_and_po_are_named_as_blocked():
    actions = load_actions(ACTIONS_FILE)
    for name in ("ChangeReorderPoint", "ChangePurchaseOrder"):
        assert name not in ACTIONS_WITH_LIMITS and "blocked_no_limits" in actions[name].enforced


def test_actions_yaml_enforced_matches_code():
    for action in load_actions(ACTIONS_FILE).values():
        assert action.enforced == enforced_rules(action.name, action.effect), action.name
        assert "max_change_pct" not in action.enforced + action.not_enforced


def test_geo_and_channel_permission_is_listed_as_not_enforced():
    for action in load_actions(ACTIONS_FILE).values():
        assert "geo_channel_permission" in action.not_enforced, action.name


def test_actions_yaml_has_no_rules_key_left():
    doc = yaml.safe_load(ACTIONS_FILE.read_text())
    assert all("rules" not in spec for spec in doc["actions"].values())


# --- Limits at the exact boundaries ----------------------------------------------------------------------


def test_raise_to_cap_runs(tmp_path):
    ctx = context(tmp_path)
    b = band(ctx)
    decision, tool = propose(ctx, b.cap)
    assert decision.allowed, decision.reason
    assert tool.calls == [args(b.cap)]


def test_raise_to_cap_plus_one_is_blocked_with_numbers(ctx):
    b = band(ctx)
    decision, tool = propose(ctx, b.cap + 1)
    assert not decision.allowed and tool.calls == []
    for words in ("current 100", f"new {b.cap + 1}", f"cap {b.cap}", f"protection window {b.window} days"):
        assert words in decision.reason


def test_cut_to_floor_runs(ctx):
    b = band(ctx)
    decision, _ = propose(ctx, b.floor)
    assert decision.allowed, decision.reason


def test_cut_to_floor_minus_one_is_blocked_with_numbers(ctx):
    b = band(ctx)
    decision, tool = propose(ctx, b.floor - 1)
    assert not decision.allowed and tool.calls == []
    assert f"floor {b.floor}" in decision.reason and f"new {b.floor - 1}" in decision.reason


def test_band_used_by_the_guard_matches_its_parts(ctx):
    b = band(ctx)
    assert b.window == math.ceil(2.0 + 7) and 1 <= b.floor < 100 < b.cap


@pytest.mark.parametrize("offset, allowed", [(-1, True), (0, True), (1, False)])
def test_level_above_cap_may_only_move_down(tmp_path, offset, allowed):
    probe = context(tmp_path / "probe")
    cap = band(probe).cap
    ctx = context(tmp_path, item(level=cap + 20))
    assert propose(ctx, cap + 20 + offset)[0].allowed is allowed


@pytest.mark.parametrize("offset, allowed", [(1, True), (0, True), (-1, False)])
def test_level_below_floor_may_only_move_up(tmp_path, offset, allowed):
    floor = band(context(tmp_path / "probe")).floor
    ctx = context(tmp_path, item(level=floor - 5))
    assert propose(ctx, floor - 5 + offset)[0].allowed is allowed


def test_level_outside_band_cannot_jump_past_it(tmp_path):
    b = band(context(tmp_path / "probe"))
    assert not propose(context(tmp_path / "a", item(level=b.cap + 20)), b.floor - 1)[0].allowed
    assert not propose(context(tmp_path / "b", item(level=b.floor - 5)), b.cap + 1)[0].allowed


def test_qcom_override_shortens_the_window(tmp_path):
    ctx = context(tmp_path, item(channel="QCOM", lead=0.5), channels={"QCOM": 1})
    assert band(ctx).window == 2
    assert band(context(tmp_path / "seven", item(channel="QCOM", lead=0.5))).window == 8


@pytest.mark.parametrize("value", [None, "", "420", True, math.nan, math.inf, 420.5, -1])
def test_bad_new_values_are_blocked(ctx, value):
    decision, tool = propose(ctx, value)
    assert not decision.allowed and "whole, non-negative" in decision.reason and tool.calls == []


def test_whole_float_is_accepted(ctx):
    decision, _ = propose(ctx, 100.0)
    assert decision.allowed


def test_window_longer_than_history_is_blocked(tmp_path):
    ctx = context(tmp_path, item(lead=400.0))
    decision, _ = propose(ctx, 100)
    assert not decision.allowed and "cannot be judged" in decision.reason


def test_item_with_problem_is_blocked(tmp_path):
    ctx = context(tmp_path, item(problem="lead time None is missing or negative"))
    decision, _ = propose(ctx, 100)
    assert not decision.allowed and "lead time" in decision.reason


# --- One change per run ---------------------------------------------------------------------------------


def test_second_change_in_the_same_run_is_blocked(ctx):
    assert propose(ctx, 101)[0].allowed
    decision, tool = propose(ctx, 102)
    assert not decision.allowed and "already changed in run 2026-12" in decision.reason and tool.calls == []


def test_next_run_is_allowed(ctx):
    assert propose(ctx, 101)[0].allowed
    ctx.clock.now = JAN_2027
    assert propose(ctx, 102)[0].allowed


def test_other_pairs_are_not_affected(tmp_path):
    ctx = context(tmp_path, item(), item(site="SITE2"))
    assert propose(ctx, 101)[0].allowed
    assert propose(ctx, 101, site="SITE2")[0].allowed


def test_run_comes_from_the_guards_clock_not_the_agent(ctx):
    assert propose(ctx, 101)[0].allowed
    sneaky = {**args(102), "run": "2027-01"}
    decision, _ = guarded_call(MAPPING, "propose_policy_change", sneaky, FakeTool(), ctx)
    assert not decision.allowed  # argument not covered by the mapping
    assert not propose(ctx, 102)[0].allowed


def test_naive_clock_blocks(tmp_path):
    ctx = context(tmp_path, clock=Clock(datetime(2026, 12, 23)))
    decision, _ = propose(ctx, 100)
    assert not decision.allowed and "time zone" in decision.reason


def test_blocked_call_never_runs_and_does_not_use_the_run(ctx):
    b = band(ctx)
    decision, tool = propose(ctx, b.cap + 1)
    assert not decision.allowed and tool.calls == []
    assert propose(ctx, b.cap)[0].allowed


def test_check_alone_does_not_use_the_run(ctx):
    assert check(MAPPING, "propose_policy_change", args(101), ctx).allowed
    assert check(MAPPING, "propose_policy_change", args(101), ctx).allowed
    assert propose(ctx, 101)[0].allowed
    assert not check(MAPPING, "propose_policy_change", args(102), ctx).allowed


# --- Current value comes from the guard, and from the record when it is newer ---------------------------------


def test_current_value_is_the_guards_not_the_agents(tmp_path):
    ctx = context(tmp_path, item(level=100))
    decision, _ = propose(ctx, 101)
    assert "current 100 (from the policy data)" in decision.reason


def test_cut_then_raise_above_cap_next_month_is_blocked(tmp_path):
    """The stale-value attack: policy_cover.csv still says 100 after a cut, so the raise must use the cut level."""
    b = band(context(tmp_path / "probe"))
    ctx = context(tmp_path, item(level=b.cap))
    assert propose(ctx, b.floor)[0].allowed  # December: cut to the floor
    ctx.clock.now = JAN_2027
    decision, tool = propose(ctx, b.cap + 1)  # January: above the cap, and above the recorded level
    assert not decision.allowed and tool.calls == []
    assert f"current {b.floor} (from the change record)" in decision.reason


def test_raise_from_level_above_cap_cannot_be_laundered_through_a_cut(tmp_path):
    b = band(context(tmp_path / "probe"))
    ctx = context(tmp_path, item(level=b.cap + 50))
    assert propose(ctx, b.cap + 10)[0].allowed
    ctx.clock.now = JAN_2027
    assert not propose(ctx, b.cap + 50)[0].allowed  # back up to where it was: blocked, recorded level is cap + 10


def test_record_dated_on_or_after_level_date_wins_even_when_demand_is_newer(tmp_path):
    """The change ran on 2026-12-23. Demand is later refreshed to 2027-01-04; the policy level still describes 2026-12-10."""
    b = band(context(tmp_path / "probe"))
    first = context(tmp_path, data=planning(item(level=b.cap), level_as_of=date(2026, 12, 10)))
    assert propose(first, b.floor)[0].allowed
    refreshed = planning(item(level=b.cap), history_end=date(2027, 1, 4), level_as_of=date(2026, 12, 10))
    later = context(tmp_path, data=refreshed, clock=Clock(JAN_2027))
    decision, _ = propose(later, b.cap + 1)
    assert not decision.allowed and "from the change record" in decision.reason


def test_record_older_than_level_date_is_superseded_by_the_data(tmp_path):
    b = band(context(tmp_path / "probe"))
    first = context(tmp_path, item(level=b.cap))
    assert propose(first, b.floor)[0].allowed  # recorded on 2026-12-23
    newer_data = planning(item(level=b.cap), level_as_of=date(2027, 1, 1))  # the policy file caught up
    later = context(tmp_path, data=newer_data, clock=Clock(JAN_2027))
    decision, _ = propose(later, b.cap)
    assert decision.allowed and "from the policy data" in decision.reason


# --- Tool failures ------------------------------------------------------------------------------------------


def test_tool_that_raises_blocks_the_pair_until_a_person_resolves_it(ctx):
    with pytest.raises(TimeoutError):
        propose(ctx, 101, tool=FakeTool(error=TimeoutError("planning system did not answer")))
    decision, _ = propose(ctx, 101)
    assert not decision.allowed and "a person must check" in decision.reason
    ctx.clock.now = JAN_2027
    assert not propose(ctx, 101)[0].allowed  # still blocked next run
    ctx.record.resolve(1, applied=False, note="checked planning system: change not there", now=JAN_2027)
    assert propose(ctx, 101)[0].allowed


def test_finish_failing_after_the_tool_ran_surfaces_and_keeps_blocking(ctx, monkeypatch):
    def broken_finish(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(ctx.record, "finish", broken_finish)
    tool = FakeTool()
    with pytest.raises(OSError, match="disk full"):
        propose(ctx, 101, tool=tool)
    assert len(tool.calls) == 1
    monkeypatch.undo()
    reopened = ChangeRecord.open(ctx.record.path)
    assert reopened.state(SKU, SITE, "2026-12", ctx.data.level_as_of).unresolved_id == 1
    decision, _ = propose(ctx, 101)
    assert not decision.allowed and "a person must check" in decision.reason


def test_finish_failing_after_the_tool_raised_keeps_the_tools_error(ctx, monkeypatch):
    def broken_finish(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(ctx.record, "finish", broken_finish)
    with pytest.raises(TimeoutError) as raised:
        propose(ctx, 101, tool=FakeTool(error=TimeoutError("no answer")))
    assert any("disk full" in note for note in raised.value.__notes__)
    monkeypatch.undo()
    assert not propose(ctx, 101)[0].allowed


# --- resolve() is for people only ----------------------------------------------------------------------------


class NoResolveRecord(ChangeRecord):
    def resolve(self, *a, **k):
        raise AssertionError("the guard called resolve()")


def test_resolve_is_never_called_by_the_guard(tmp_path):
    ChangeRecord.create(tmp_path / "changes.sqlite")
    ctx = context(tmp_path, record=NoResolveRecord.open(tmp_path / "changes.sqlite"))
    b = band(ctx)
    with pytest.raises(TimeoutError):
        propose(ctx, 101, tool=FakeTool(error=TimeoutError()))
    for value in (101, b.cap + 1, "x"):
        propose(ctx, value)
    ctx.clock.now = JAN_2027
    propose(ctx, 101)
    check(MAPPING, "propose_policy_change", args(101), ctx)


def test_no_standard_action_can_edit_the_change_record():
    assert not any("resolve" in name.lower() or "record" in name.lower() for name in load_actions(ACTIONS_FILE))
