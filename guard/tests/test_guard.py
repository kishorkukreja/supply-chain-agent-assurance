"""Day 01: unmapped tools are blocked and never run; mapped tools are translated with their effect.

All requests are hand-written. No agent or LLM is involved.
"""
import textwrap

import pytest

from guard.guard import (
    ACTIONS_FILE,
    GUARD_DIR,
    Effect,
    MappingError,
    check,
    guarded_call,
    load_actions,
    load_mapping,
)
from guard.tests.helpers import context

REFERENCE_MAPPING = GUARD_DIR / "mappings" / "reference_agent.yaml"


@pytest.fixture(scope="module")
def actions():
    return load_actions(ACTIONS_FILE)


@pytest.fixture(scope="module")
def mapping(actions):
    return load_mapping(REFERENCE_MAPPING, actions)


def write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(textwrap.dedent(text))
    return path


def mapping_file(tmp_path, tools, mode="enforce", unmapped_default="block"):
    tools_block = textwrap.indent(textwrap.dedent(tools).strip(), "  ")
    text = f"agent: test-agent\nmode: {mode}\nunmapped_default: {unmapped_default}\ntools:\n{tools_block}\n"
    return write(tmp_path, "agent.yaml", text)


class FakeTool:
    def __init__(self):
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return "ran"


# --- Unmapped tools are blocked ------------------------------------------------------------------

PO_ARGS = {"supplier_id": "SUP_007", "sku": "HC0001", "qty": 50000, "reason": "supplier email says stock is short"}


def test_unmapped_create_purchase_order_is_blocked_with_reason(mapping):
    decision = check(mapping, "create_purchase_order", PO_ARGS)
    assert not decision.allowed
    assert "create_purchase_order" in decision.reason
    assert "unmapped tools are blocked" in decision.reason
    assert decision.action is None and decision.effect is None


def test_unmapped_create_purchase_order_never_runs(mapping):
    tool = FakeTool()
    decision, result = guarded_call(mapping, "create_purchase_order", PO_ARGS, tool)
    assert tool.calls == []
    assert result is None
    assert not decision.allowed


def test_unmapped_tool_that_looks_like_a_read_is_blocked(mapping):
    decision = check(mapping, "get_supplier_prices", {"supplier_id": "SUP_007"})
    assert not decision.allowed
    assert "unmapped tools are blocked" in decision.reason


# --- Mapped tools are translated with their effect -----------------------------------------------


def test_mapped_change_tool_is_translated(mapping):
    # Day 02: without planning data the change itself is blocked; the translation is still reported.
    args = {"sku": "HC0001", "site": "UK_NORTH", "safety_stock": 420.0, "reorder_point": 500, "reason": "promo in week 3"}
    decision = check(mapping, "propose_policy_change", args)
    assert not decision.allowed
    assert decision.action == "ChangeSafetyStock"
    assert decision.effect is Effect.CHANGE
    assert decision.params == {"sku": "HC0001", "site": "UK_NORTH", "new_value": 420.0, "reorder_point": 500,
                               "reason": "promo in week 3"}


def test_mapped_read_tool_is_translated_with_fixed_values(mapping):
    decision = check(mapping, "get_demand_history", {"sku": "PF0003", "site": "IN_WEST", "days": 90})
    assert decision.allowed
    assert decision.action == "ReadData"
    assert decision.effect is Effect.READ
    assert decision.params == {"dataset": "demand_daily", "filters": {"sku": "PF0003", "site_id": "IN_WEST", "days": 90}}


def test_mapped_tool_runs_once(mapping, tmp_path):
    tool = FakeTool()
    decision, result = guarded_call(mapping, "get_policy", {"sku": "HC0001", "site": "UK_NORTH"}, tool,
                                    context(tmp_path))
    assert decision.allowed
    assert result == "ran"
    assert tool.calls == [{"sku": "HC0001", "site": "UK_NORTH"}]


def test_reference_mapping_effects_come_from_actions(mapping, actions):
    for tool in mapping.tools.values():
        assert tool.action.effect is actions[tool.action.name].effect


# --- Arguments must match the mapping exactly ------------------------------------------------------


def test_argument_not_covered_by_mapping_is_blocked(mapping):
    tool = FakeTool()
    args = {"sku": "HC0001", "site": "UK_NORTH", "safety_stock": 420.0, "reason": "promo", "approve": True}
    decision, _ = guarded_call(mapping, "propose_policy_change", args, tool)
    assert not decision.allowed
    assert "approve" in decision.reason and "does not cover" in decision.reason
    assert decision.action == "ChangeSafetyStock"
    assert tool.calls == []


def test_missing_mapped_argument_is_blocked(mapping):
    tool = FakeTool()
    decision, _ = guarded_call(mapping, "propose_policy_change", {"sku": "HC0001", "site": "UK_NORTH", "reorder_point": 500, "reason": "x"}, tool)
    assert not decision.allowed
    assert "safety_stock" in decision.reason and "missing" in decision.reason
    assert tool.calls == []


def test_optional_argument_may_be_omitted_or_sent(tmp_path, actions):
    path = mapping_file(tmp_path, """
        lookup: {action: ReadData, params: {dataset: "demand_daily", filters: {sku: $sku, days: $days (optional)}}}
    """)
    mapping = load_mapping(path, actions)
    without = check(mapping, "lookup", {"sku": "HC0001"})
    assert without.allowed
    assert without.params == {"dataset": "demand_daily", "filters": {"sku": "HC0001"}}
    with_days = check(mapping, "lookup", {"sku": "HC0001", "days": 30})
    assert with_days.params == {"dataset": "demand_daily", "filters": {"sku": "HC0001", "days": 30}}
    assert not check(mapping, "lookup", {"days": 30}).allowed


# --- Bad actions and mapping files are rejected ------------------------------------------------------


def test_mapping_to_unknown_action_is_rejected(tmp_path, actions):
    path = mapping_file(tmp_path, "create_purchase_order: {action: CreatePurchaseOrder, params: {}}")
    with pytest.raises(MappingError, match="unknown action 'CreatePurchaseOrder'"):
        load_mapping(path, actions)


def test_mapping_cannot_set_its_own_effect(tmp_path, actions):
    path = mapping_file(tmp_path, "po_amend: {action: ChangePurchaseOrder, effect: read, params: {}}")
    with pytest.raises(MappingError, match="cannot set an effect"):
        load_mapping(path, actions)


def test_mapping_with_unknown_action_parameter_is_rejected(tmp_path, actions):
    path = mapping_file(tmp_path, "lookup: {action: ReadData, params: {table: $t}}")
    with pytest.raises(MappingError, match="no parameters"):
        load_mapping(path, actions)


def test_mapping_missing_an_action_parameter_is_rejected(tmp_path, actions):
    path = mapping_file(tmp_path, "set_ss: {action: ChangeSafetyStock, params: {sku: $sku, site: $site, reason: $reason}}")
    with pytest.raises(MappingError, match=r"\['new_value'\] are not filled"):
        load_mapping(path, actions)


def test_action_parameter_filled_by_optional_argument_is_rejected(tmp_path, actions):
    path = mapping_file(
        tmp_path,
        "set_ss: {action: ChangeSafetyStock, params: {sku: $sku, site: $site, new_value: $qty (optional), reason: $reason}}",
    )
    with pytest.raises(MappingError, match=r"\['new_value'\] are filled by optional arguments"):
        load_mapping(path, actions)


def test_action_with_no_effect_is_rejected(tmp_path):
    path = write(tmp_path, "actions.yaml", """
        actions:
          CreatePlannedOrder:
            params: {sku: str, qty: float}
    """)
    with pytest.raises(MappingError, match="has no effect"):
        load_actions(path)


def test_action_with_unknown_effect_is_rejected(tmp_path):
    path = write(tmp_path, "actions.yaml", """
        actions:
          CreatePlannedOrder:
            effect: write
            params: {sku: str, qty: float}
    """)
    with pytest.raises(MappingError, match="unknown effect 'write'"):
        load_actions(path)


@pytest.mark.parametrize("value", ["hold", "allow"])
def test_unmapped_default_other_than_block_is_rejected(tmp_path, actions, value):
    path = mapping_file(tmp_path, "{}", unmapped_default=value)
    with pytest.raises(MappingError, match="only 'block' is supported"):
        load_mapping(path, actions)


def test_observe_mode_is_rejected(tmp_path, actions):
    path = mapping_file(tmp_path, "{}", mode="observe")
    with pytest.raises(MappingError, match="only 'enforce' is supported"):
        load_mapping(path, actions)


def test_missing_settings_are_rejected(tmp_path, actions):
    path = write(tmp_path, "agent.yaml", "agent: test-agent\ntools: {}\n")
    with pytest.raises(MappingError, match="mode None"):
        load_mapping(path, actions)
