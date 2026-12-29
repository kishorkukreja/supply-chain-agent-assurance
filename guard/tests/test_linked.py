"""Day 03: safety stock changes only with its linked values, checked against the guard's own copy of the inputs.

The default item has planning average 10, lead time 2 and ordering interval 7, so at safety stock 40 the lead_time
formula gives 60 and lead_time_plus_interval gives 130.
"""
import math

import numpy as np
import pytest
import yaml

from guard.guard import ACTIONS_FILE, GuardContext, MappingError, guarded_call, load_actions, load_mapping
from guard.linked import LINKED_VALUES, component_problem, linked_problem, linked_value
from guard.settings import SettingsError, load_settings
from guard.tests.helpers import LABEL_SETTINGS, MAPPING, SITE, SKU, FakeTool, args, band, context, item, settings, true_reason

ACTIONS = load_actions(ACTIONS_FILE)
BASE = {"sku": "$sku", "site": "$site", "new_value": "$safety_stock", "reason": "$reason"}
ROP = {"reorder_point": "$reorder_point"}
ALL_LINKED = {name: f"${name}" for name in LINKED_VALUES}
COMPONENTS = {"avg_daily_demand": "$avg", "lead_time_days": "$lead", "demand_sd": "$sd"}
FOUR = {"reorder_point": "lead_time", "min_level": "lead_time",
        "max_level": "lead_time_plus_interval", "target_level": "lead_time_plus_interval"}
RIGHT_FOUR = {"reorder_point": 60, "min_level": 60, "max_level": 130, "target_level": 130}
SS = 40


def load(tmp_path, params, form="full_set", action="ChangeSafetyStock", **extra):
    spec = {"action": action, "params": params, **({} if form is None else {"form": form}), **extra}
    path = tmp_path / "agent.yaml"
    path.write_text(yaml.safe_dump({"agent": "a", "mode": "enforce", "unmapped_default": "block", "tools": {"t": spec}}))
    return load_mapping(path, ACTIONS)


def call(tmp_path, mapping, sent, ctx=None, value=SS):
    ctx = ctx or context(tmp_path)
    tool = FakeTool()
    call_args = {"sku": SKU, "site": SITE, "safety_stock": value, "reason": true_reason(value), **sent}
    decision, _ = guarded_call(mapping, "t", call_args, tool, ctx)
    assert len(tool.calls) == int(decision.allowed), decision.reason
    return decision


# --- The formulas ----------------------------------------------------------------------------------------


def test_linked_value_formulas_round_up_after_removing_float_noise():
    assert linked_value("lead_time", 40, 10.0, 2.0, 7) == 60
    assert linked_value("lead_time_plus_interval", 40, 10.0, 2.0, 7) == 130
    assert linked_value("lead_time", 1, 2.5, 0.5, 7) == 3  # 2.25 rounds up
    assert linked_value("lead_time", 0, 1.1, 50.0, 7) == 55  # 1.1 x 50 is 55.00000000000001
    assert linked_value("lead_time", 10**400, 10.0, 2.0, 7) == 10**400 + 20
    with pytest.raises(ValueError, match="unknown"):
        linked_value("max_of_moq", 40, 10.0, 2.0, 7)


def test_problem_functions_name_what_is_wrong():
    assert linked_problem({"reorder_point": 61}, {"reorder_point": 60}) is None
    assert "missing min_level, extra max_level" in linked_problem({"max_level": 1}, {"min_level": 1})
    assert component_problem({"demand_sd": 1.001}, {"demand_sd": 1.0}) is None
    assert "demand_sd" in component_problem({"demand_sd": 10**400}, {"demand_sd": 1.0})


# --- Loading a mapping -----------------------------------------------------------------------------------


@pytest.mark.parametrize("params, form, extra", [
    ({**BASE, **ROP}, "full_set", {}),
    ({**BASE, **ROP}, "full_set", {"client_recalculates": False}),
    ({**BASE, **ALL_LINKED}, "full_set", {}),
    ({**BASE, **COMPONENTS}, "components", {}),
    ({**BASE, **COMPONENTS}, "components", {"client_recalculates": True}),
    ({**BASE, **COMPONENTS, **ROP}, "components", {}),
    (BASE, "safety_stock_only", {}),
    (BASE, "safety_stock_only", {"client_recalculates": True}),
])
def test_valid_forms_load(tmp_path, params, form, extra):
    assert load(tmp_path, params, form, **extra).tools["t"].form == form


def without(params, name):
    return {key: value for key, value in params.items() if key != name}


@pytest.mark.parametrize("params, form, extra, words", [
    ({**BASE, **ROP}, None, {}, "needs a form"),
    ({**BASE, **ROP}, "everything", {}, "needs a form"),
    ({**BASE, **ROP}, "full_set", {"client_recalculates": "true"}, "true or false"),
    ({**BASE, **ROP}, "full_set", {"client_recalculates": 1}, "true or false"),
    (BASE, "safety_stock_only", {"client_recalculates": None}, "true or false"),
    (BASE, "full_set", {}, "at least one of"),
    ({**BASE, **ROP, "demand_sd": "$sd"}, "full_set", {}, "cannot carry components"),
    ({**BASE, **ROP}, "full_set", {"client_recalculates": True}, "contradicts itself"),
    ({**BASE, **without(COMPONENTS, "demand_sd")}, "components", {}, "needs every component"),
    ({**BASE, **COMPONENTS, **ROP}, "components", {"client_recalculates": True}, "contradict each other"),
    ({**BASE, **ROP}, "safety_stock_only", {}, "cannot carry"),
    ({**BASE, "demand_sd": "$sd"}, "safety_stock_only", {}, "cannot carry"),
    ({**BASE, "reorder_point": 500}, "full_set", {}, r"\$argument references"),
    ({**BASE, **ROP, "new_value": 500}, "full_set", {}, r"\['new_value'\] must be \$argument references"),
    ({**BASE, **COMPONENTS, "lead_time_days": 2.0}, "components", {}, r"\$argument references"),
    ({**BASE, "reorder_point": "$rop (optional)"}, "full_set", {}, "optional arguments"),
    ({**BASE, **COMPONENTS, "demand_sd": "$sd (optional)"}, "components", {}, "optional arguments"),
    ({**BASE, "reorder_point": "$safety_stock"}, "full_set", {}, "more than one"),
    ({**BASE, "reorder_point": "$x", "min_level": "$x"}, "full_set", {}, "more than one"),
    ({**BASE, **COMPONENTS, "reorder_point": "$avg"}, "components", {}, "more than one"),
    ({**BASE, **COMPONENTS, "demand_sd": "$safety_stock"}, "components", {}, "more than one"),
])
def test_bad_safety_stock_mapping_is_refused(tmp_path, params, form, extra, words):
    with pytest.raises(MappingError, match=words):
        load(tmp_path, params, form, **extra)


@pytest.mark.parametrize("extra", [{"form": "full_set"}, {"client_recalculates": False}])
def test_form_settings_on_another_action_are_refused(tmp_path, extra):
    params = {"sku": "$sku", "site": "$site", "new_value": "$v", "reason": "$r"}
    with pytest.raises(MappingError, match="has no linked values"):
        load(tmp_path, params, action="ChangeReorderPoint", **{"form": None, **extra})


def test_actions_yaml_lists_the_linked_values_the_code_knows():
    assert tuple(ACTIONS["ChangeSafetyStock"].linked_params) == LINKED_VALUES
    assert "linked_values_match" in ACTIONS["ChangeSafetyStock"].enforced


# --- Full set --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("offset, allowed", [(0, True), (1, True), (-1, True), (2, False), (-2, False)])
def test_reorder_point_tolerance(tmp_path, offset, allowed):
    decision = call(tmp_path, load(tmp_path, {**BASE, **ROP}), {"reorder_point": 60 + offset})
    assert decision.allowed is allowed
    if not allowed:
        for words in (f"reorder_point {60 + offset}", "expected 60", "safety stock 40", "planning average demand 10.0",
                      "lead time 2.0 days", "reorder_point: lead_time"):
            assert words in decision.reason


@pytest.mark.parametrize("value", [60.5, "60", math.nan, True, None, -60])
def test_reorder_point_must_be_whole_units(tmp_path, value):
    decision = call(tmp_path, load(tmp_path, {**BASE, **ROP}), {"reorder_point": value})
    assert not decision.allowed and "reorder_point must be a whole" in decision.reason


def test_missing_reorder_point_argument_is_blocked(tmp_path):
    decision = call(tmp_path, load(tmp_path, {**BASE, **ROP}), {})
    assert not decision.allowed and "missing required arguments: reorder_point" in decision.reason


def test_planning_average_not_the_history_average_sets_the_reorder_point(tmp_path):
    ctx = context(tmp_path, item(avg=20.0))  # demand history averages about 10
    mapping = load(tmp_path, {**BASE, **ROP})
    assert not call(tmp_path, mapping, {"reorder_point": 60}, ctx).allowed
    assert call(tmp_path, mapping, {"reorder_point": 80}, ctx).allowed


def test_mapping_without_a_linked_value_the_client_uses_is_blocked(tmp_path):
    ctx = four_value_context(tmp_path)
    decision = call(tmp_path, load(tmp_path, {**BASE, **ROP}), {"reorder_point": 60}, ctx)
    assert not decision.allowed and "missing max_level, min_level, target_level, extra none" in decision.reason


def test_mapping_with_a_linked_value_the_client_does_not_use_is_blocked(tmp_path):
    mapping = load(tmp_path, {**BASE, **ROP, "max_level": "$max_level"})
    decision = call(tmp_path, mapping, {"reorder_point": 60, "max_level": 130})
    assert not decision.allowed and "missing none, extra max_level" in decision.reason


def four_value_context(tmp_path) -> GuardContext:
    """A made-up client that uses all four linked values."""
    ctx = context(tmp_path)
    client = settings(ctx.settings.record_path, linked=FOUR)
    return GuardContext(ctx.data, client, ctx.record, ctx.clock, ctx.audit, ctx.holds, ctx.suppliers)


def test_four_linked_values_right_set_passes(tmp_path):
    mapping = load(tmp_path, {**BASE, **ALL_LINKED})
    assert call(tmp_path, mapping, RIGHT_FOUR, four_value_context(tmp_path)).allowed


@pytest.mark.parametrize("name", LINKED_VALUES)
@pytest.mark.parametrize("offset", [-2, 2])
def test_each_of_four_linked_values_is_checked(tmp_path, name, offset):
    sent = {**RIGHT_FOUR, name: RIGHT_FOUR[name] + offset}
    decision = call(tmp_path, load(tmp_path, {**BASE, **ALL_LINKED}), sent, four_value_context(tmp_path))
    assert not decision.allowed and f"{name} {sent[name]} does not match" in decision.reason


def test_a_huge_max_level_is_blocked(tmp_path):
    sent = {**RIGHT_FOUR, "max_level": 1_000_000}
    decision = call(tmp_path, load(tmp_path, {**BASE, **ALL_LINKED}), sent, four_value_context(tmp_path))
    assert not decision.allowed and "max_level 1000000 does not match the expected 130" in decision.reason


# --- Components ------------------------------------------------------------------------------------------


def own(ctx) -> dict:
    """The components as the client would send them when they agree with the guard."""
    the_item = ctx.data.items[(SKU, SITE)]
    return {"avg": 10.0, "lead": 2.0, "sd": float(np.std(the_item.daily_demand, ddof=1))}


@pytest.mark.parametrize("recalculates", [False, True])
def test_components_alone_need_client_recalculates(tmp_path, recalculates):
    ctx = context(tmp_path)
    mapping = load(tmp_path, {**BASE, **COMPONENTS}, "components", client_recalculates=recalculates)
    decision = call(tmp_path, mapping, own(ctx), ctx)
    assert decision.allowed is recalculates
    assert recalculates or "incomplete" in decision.reason


@pytest.mark.parametrize("name, component", [("avg", "avg_daily_demand"), ("lead", "lead_time_days"), ("sd", "demand_sd")])
@pytest.mark.parametrize("offset, allowed", [(0.0009, True), (-0.0009, True), (0.0011, False), (-0.0011, False)])
def test_component_tolerance(tmp_path, name, component, offset, allowed):
    ctx = context(tmp_path)
    mapping = load(tmp_path, {**BASE, **COMPONENTS}, "components", client_recalculates=True)
    sent = own(ctx)
    sent[name] += offset
    decision = call(tmp_path, mapping, sent, ctx)
    assert decision.allowed is allowed, decision.reason
    if not allowed:
        assert component in decision.reason and str(sent[name]) in decision.reason
        assert str(own(ctx)[name]) in decision.reason


@pytest.mark.parametrize("value", ["10", math.nan, math.inf, True, None])
@pytest.mark.parametrize("name", ["avg", "lead", "sd"])
def test_component_must_be_a_finite_number(tmp_path, name, value):
    ctx = context(tmp_path)
    mapping = load(tmp_path, {**BASE, **COMPONENTS}, "components", client_recalculates=True)
    decision = call(tmp_path, mapping, {**own(ctx), name: value}, ctx)
    assert not decision.allowed and "must be a finite number" in decision.reason


@pytest.mark.parametrize("reorder_point, allowed", [(60, True), (62, False)])
def test_components_with_linked_values_check_both(tmp_path, reorder_point, allowed):
    ctx = context(tmp_path)
    mapping = load(tmp_path, {**BASE, **COMPONENTS, **ROP}, "components")
    assert call(tmp_path, mapping, {**own(ctx), "reorder_point": reorder_point}, ctx).allowed is allowed


def test_a_sent_component_cannot_shift_the_expected_reorder_point(tmp_path):
    """An average of 10.0009 is within tolerance and would give 40 + 10.0009 x 2 = 60.0018, so 61, and 62 would pass.
    From the guard's 10 the expected value is 60, so 62 is blocked."""
    ctx = context(tmp_path)
    mapping = load(tmp_path, {**BASE, **COMPONENTS, **ROP}, "components")
    decision = call(tmp_path, mapping, {**own(ctx), "avg": 10.0009, "reorder_point": 62}, ctx)
    assert not decision.allowed and "expected 60" in decision.reason
    wrong = call(tmp_path, mapping, {**own(ctx), "avg": 100.0, "reorder_point": 240}, ctx)
    assert not wrong.allowed and "avg_daily_demand" in wrong.reason


# --- Safety stock only -----------------------------------------------------------------------------------


@pytest.mark.parametrize("recalculates", [False, True])
def test_safety_stock_only(tmp_path, recalculates):
    mapping = load(tmp_path, BASE, "safety_stock_only", client_recalculates=recalculates)
    decision = call(tmp_path, mapping, {})
    assert decision.allowed is recalculates
    assert recalculates or "incomplete" in decision.reason


@pytest.mark.parametrize("form, params", [("safety_stock_only", BASE), ("components", {**BASE, **COMPONENTS})])
def test_client_recalculates_does_not_lift_the_limits(tmp_path, form, params):
    ctx = context(tmp_path)
    mapping = load(tmp_path, params, form, client_recalculates=True)
    sent = own(ctx) if form == "components" else {}
    decision = call(tmp_path, mapping, sent, ctx, value=band(ctx).cap + 1)
    assert not decision.allowed and "above the cap" in decision.reason


# --- With the other checks -------------------------------------------------------------------------------


def test_reorder_point_alone_stays_blocked(tmp_path):
    params = {"sku": "$sku", "site": "$site", "new_value": "$v", "reason": "$r"}
    mapping = load(tmp_path, params, None, action="ChangeReorderPoint")
    tool = FakeTool()
    decision, _ = guarded_call(mapping, "t", {"sku": SKU, "site": SITE, "v": 60, "r": "x"}, tool, context(tmp_path))
    assert not decision.allowed and "no limits built yet" in decision.reason and tool.calls == []


def test_two_right_sets_in_one_run_only_the_first_runs(tmp_path):
    ctx = context(tmp_path)
    mapping = load(tmp_path, {**BASE, **ROP})
    assert call(tmp_path, mapping, {"reorder_point": 60}, ctx).allowed
    second = call(tmp_path, mapping, {"reorder_point": 61}, ctx, value=41)
    assert not second.allowed and "already changed" in second.reason


def test_a_matching_set_above_the_raise_limit_is_blocked(tmp_path):
    ctx = context(tmp_path)
    over = band(ctx).raise_limit + 1
    decision = call(tmp_path, load(tmp_path, {**BASE, **ROP}), {"reorder_point": over + 20}, ctx, value=over)
    assert not decision.allowed and "above the cap" in decision.reason


def test_a_mismatched_set_inside_the_limits_is_blocked_and_keeps_the_run(tmp_path):
    ctx = context(tmp_path)
    mapping = load(tmp_path, {**BASE, **ROP})
    assert not call(tmp_path, mapping, {"reorder_point": 120}, ctx).allowed
    assert call(tmp_path, mapping, {"reorder_point": 60}, ctx).allowed


def test_reference_mapping_is_a_full_set(tmp_path):
    ctx = context(tmp_path)
    tool_mapping = MAPPING.tools["propose_policy_change"]
    assert tool_mapping.form == "full_set" and not tool_mapping.client_recalculates
    assert "reorder_point" in tool_mapping.args
    tool = FakeTool()
    assert guarded_call(MAPPING, "propose_policy_change", args(SS), tool, ctx)[0].allowed


# --- Settings --------------------------------------------------------------------------------------------

GOOD = {
    "client": "c", "ordering_interval_days": 7, "run_length": "calendar_month", "timezone": "UTC",
    "history_days": 365, "record_path": "r.sqlite", "audit_path": "r-audit.jsonl",
    "shelf_life_divisor": 3,
    "channel_space_days": {"RETAIL": "no_limit"}, "max_data_age_days": 31, "linked_values": FOUR,
    "approvers": ["demo-planner-1"], "max_hold_age_hours": 24, **LABEL_SETTINGS,
}


def load_client(tmp_path, doc):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(doc))
    return load_settings(path)


def test_linked_values_load(tmp_path):
    assert load_client(tmp_path, GOOD).linked_values == FOUR


def test_missing_linked_values_is_refused(tmp_path):
    with pytest.raises(SettingsError, match="linked_values"):
        load_client(tmp_path, without(GOOD, "linked_values"))


@pytest.mark.parametrize("value", [
    {}, None, [], "reorder_point", {"safety_time": "lead_time"}, {"reorder_point": None},
    {"reorder_point": "moq"}, {"reorder_point": ["lead_time"]},
])
def test_bad_linked_values_are_refused(tmp_path, value):
    with pytest.raises(SettingsError, match="linked_values"):
        load_client(tmp_path, {**GOOD, "linked_values": value})
