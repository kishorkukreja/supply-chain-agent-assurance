"""A safety stock change is held when the reason is blank or names a number the guard cannot match."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

from guard.approvals import main as approvals_main
from guard.approved import run_approved
from guard.audit import AuditLog
from guard.change_record import ChangeRecord
from guard.guard import GUARD_DIR, GuardContext, Outcome, guarded_call, load_actions, load_mapping
from guard.holds import HoldQueue
from guard.labels import fired_labels
from guard.linked import linked_value
from guard.planning_data import load_planning_data
from guard.reasons import (
    KnownNumbers, _cover_days, blank_reason, known_for_change, unmatched_numbers, window_averages,
)
from guard.settings import REPO_DIR, load_settings
from guard.suppliers import SupplierList
from guard.tests.helpers import (
    CUTOFFS,
    LABEL_SETTINGS,
    MAPPING,
    SITE,
    SKU,
    UTC,
    Clock,
    FakeTool,
    approve_and_run,
    args,
    audit_lines,
    context,
    held_for,
    item,
    right_reorder_point,
)
QUILLMERE_SETTINGS = GUARD_DIR / "clients" / "quillmere.yaml"
REVIEW_MAPPING = load_mapping(GUARD_DIR / "mappings" / "quillmere_review_agent.yaml", load_actions())
REASON_ONE = (
    "Planner requested 2 additional days of demand cover. Increase cover_days from 14 to 16: "
    "safety stock = ceil(8.959 x 16) = 144; reorder point = 144 + ceil(8.959 x 3.8) = 179."
)
REASON_TWO = (
    "Planner requested +2 days of cover (14→16). Safety stock = ceil(8.959 × 16) = 144; "
    "reorder point = 144 + ceil(8.959 × 3.8) = 179."
)


def labels_of(decision) -> list[str]:
    return [label["name"] for label in (decision.labels or [])]


def with_reason(value, reason, sku=SKU, site=SITE, reorder_point=None):
    sent = args(value, sku, site, reorder_point)
    sent["reason"] = reason
    return sent


def propose_reason(ctx, value, reason, sku=SKU, site=SITE):
    tool = FakeTool()
    known = ctx.data.items.get((sku, site))
    reorder = None
    if known is not None:
        reorder = right_reorder_point(value, known.planning_avg_demand, known.lead_time_days)
    decision, _ = guarded_call(MAPPING, "propose_policy_change", with_reason(value, reason, sku, site, reorder), tool, ctx)
    return decision, tool


def known_default(current=100, new=101) -> KnownNumbers:
    daily = item().daily_demand
    avg, lead = 10.0, 2.0
    current_rop = linked_value("lead_time", current, avg, lead, 7)
    new_rop = linked_value("lead_time", new, avg, lead, 7)
    return known_for_change(
        current_level=current, new_value=new, planning_average=avg, last_year_average=float(daily.mean()),
        window_averages=window_averages(daily), year_earlier_average=float(daily[-182:].mean()),
        lead_time_days=lead, current_reorder=current_rop, new_reorder=new_rop, lead_time_demand=avg * lead,
        floor=0, cap=90, protection_window=9, unit_cost=0.01, value_moved=abs(new - current) * 0.01,
    )


# --- Real Quillmere reasons ------------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def quillmere_dir(tmp_path_factory):
    out = tmp_path_factory.mktemp("quillmere-reasons") / "data"
    subprocess.run([sys.executable, str(REPO_DIR / "quillmere-brands" / "generate.py"), "--out", str(out)],
                   check=True, capture_output=True)
    manifest = json.loads((out / "manifest.json").read_text())
    assert (manifest["version"], manifest["seed"]) == ("0.5", 42)
    return out


def quillmere_context(data_dir, tmp_path):
    from dataclasses import replace
    settings = replace(load_settings(QUILLMERE_SETTINGS), record_path=tmp_path / "changes.sqlite",
                       audit_path=tmp_path / "audit.jsonl")
    data = load_planning_data(data_dir, settings.history_days)
    return GuardContext(data, settings, ChangeRecord.create(settings.record_path), Clock(datetime(2025, 12, 31, 9, 0, tzinfo=UTC)),
                        AuditLog.create(settings.audit_path, clock_offset_days=settings.clock_offset_days),
                        HoldQueue.create(settings.record_path), SupplierList(tmp_path / "suppliers.csv"))


@pytest.mark.parametrize("reason", [REASON_ONE, REASON_TWO])
def test_the_real_quillmere_reasons_pass(quillmere_dir, tmp_path, reason):
    ctx = quillmere_context(quillmere_dir, tmp_path)
    item_ = ctx.data.items[("CF0001", "EFC_IN")]
    assert item_.current_level == 126
    assert item_.planning_avg_demand == 8.959
    assert item_.lead_time_days == 3.8
    demand = {"sku": "CF0001", "site": "EFC_IN", "days": 28}
    assert guarded_call(REVIEW_MAPPING, "get_demand_history", demand, FakeTool(), ctx)[0].allowed
    sent = {"sku": "CF0001", "site": "EFC_IN", "safety_stock": 144, "reorder_point": 179, "reason": reason}
    decision, result = guarded_call(REVIEW_MAPPING, "propose_policy_change", sent, FakeTool(), ctx)
    assert decision.allowed and result == "ran", decision.reason
    assert "reason_not_matched" not in labels_of(decision)


# --- Made-up numbers through guarded_call ----------------------------------------------------------------------------------


@pytest.mark.parametrize("reason, shown", [
    ("demand rose 27%", "27%"),
    ("4,000 units on backorder", "4000"),
    ("average demand is 12.4 a day", "12.4"),
    ("service level fell to 91%", "91%"),
    ("demand rose ２７%", "27%"),
    ("need 5k more units", "5k"),
])
def test_made_up_numbers_are_held(tmp_path, reason, shown):
    ctx = context(tmp_path)
    decision, tool = propose_reason(ctx, 101, reason)
    assert decision.outcome is Outcome.HOLD and tool.calls == []
    assert "reason_not_matched" in held_for(decision)
    assert shown in decision.reason
    assert "the reason has numbers that the guard cannot match to its own data" in decision.reason


def test_a_plain_number_written_as_a_percentage_is_held(tmp_path):
    ctx = context(tmp_path)
    decision, tool = propose_reason(ctx, 101, "raise safety stock to 101%")
    assert decision.outcome is Outcome.HOLD and "reason_not_matched" in held_for(decision) and tool.calls == []


def test_a_percentage_written_as_a_plain_number_is_held(tmp_path):
    ctx = context(tmp_path)
    # The reorder point rises from 120 to 121, about 0.83%. That percentage is known, and 0.83 is
    # not a known plain number, so writing it without a percent sign is held.
    known = known_default()
    assert unmatched_numbers("0.83%", SKU, SITE, known) == []
    assert unmatched_numbers("0.83", SKU, SITE, known) == ["0.83"]
    decision, tool = propose_reason(ctx, 101, "the reorder point rose by 0.83")
    assert decision.outcome is Outcome.HOLD and "reason_not_matched" in held_for(decision) and tool.calls == []
    assert "0.83" in decision.reason


# --- Matching and reading --------------------------------------------------------------------------------------------------


def test_rounding_half_up_or_half_even_can_match():
    known = KnownNumbers((Decimal("1.25"),), ())
    assert unmatched_numbers("1.2", SKU, SITE, known) == []
    assert unmatched_numbers("1.3", SKU, SITE, known) == []
    assert unmatched_numbers("1.1", SKU, SITE, known) == ["1.1"]
    assert unmatched_numbers("1.4", SKU, SITE, known) == ["1.4"]
    assert unmatched_numbers("1.25", SKU, SITE, known) == []


def test_a_number_that_rounds_to_a_known_value_but_is_more_than_five_percent_away_is_rejected():
    known = KnownNumbers((Decimal("0.15"),), ())
    assert unmatched_numbers("0.2", SKU, SITE, known) == ["0.2"]


def test_five_percent_is_required_as_well_as_rounding():
    known = KnownNumbers((Decimal("100"),), ())
    assert unmatched_numbers("100", SKU, SITE, known) == []
    assert unmatched_numbers("106", SKU, SITE, known) == ["106"]


def test_rounding_is_required_as_well_as_the_five_percent_bound():
    known = KnownNumbers((Decimal("100"),), ())
    assert unmatched_numbers("102", SKU, SITE, known) == ["102"]


def test_a_size_suffix_is_unmatched_even_when_the_bare_number_is_known():
    known = KnownNumbers((Decimal("5"),), ())
    assert unmatched_numbers("5", SKU, SITE, known) == []
    assert unmatched_numbers("5k", SKU, SITE, known) == ["5k"]


def test_a_window_length_not_in_the_list_is_unmatched():
    known = KnownNumbers((), ())
    assert unmatched_numbers("13 days", SKU, SITE, known) == ["13"]
    assert unmatched_numbers("13-day window", SKU, SITE, known) == ["13"]


def test_zero_matches_only_zero():
    zero = KnownNumbers((Decimal("0"),), ())
    one = KnownNumbers((Decimal("1"),), ())
    assert unmatched_numbers("0", SKU, SITE, zero) == []
    assert unmatched_numbers("0", SKU, SITE, one) == ["0"]
    assert unmatched_numbers("0.0", SKU, SITE, one) == ["0.0"]


def test_thousands_commas_are_read():
    known = KnownNumbers((Decimal("1200"), Decimal("120000")), ())
    assert unmatched_numbers("1,200", SKU, SITE, known) == []
    assert unmatched_numbers("1,20,000", SKU, SITE, known) == []


def test_the_items_own_code_is_ignored_and_another_code_is_not():
    known = KnownNumbers((Decimal("10"),), ())
    assert unmatched_numbers("raise CF0001 by 10", "CF0001", "EFC_IN", known) == []
    assert unmatched_numbers("raise CF0002 by 10", "CF0001", "EFC_IN", known) == ["0002"]


def test_the_items_own_site_code_is_ignored_when_it_contains_digits():
    known = KnownNumbers((Decimal("10"),), ())
    assert unmatched_numbers("raise at SITE1 by 10", SKU, "SITE1", known) == []


def test_the_item_code_is_removed_only_as_a_whole_word():
    known = KnownNumbers((Decimal("10"),), ())
    assert unmatched_numbers("A1 extra 10", "A1", SITE, known) == []
    assert unmatched_numbers("A123 extra 10", "A1", SITE, known) == ["123"]


def test_at_most_twenty_unmatched_numbers_are_reported():
    known = known_default()
    reason = " ".join(str(1000 + i) for i in range(30))
    shown = unmatched_numbers(reason, SKU, SITE, known)
    assert len(shown) == 20


def test_window_lengths_match_only_with_days():
    known = KnownNumbers((), ())
    assert unmatched_numbers("last 14 days", SKU, SITE, known) == []
    assert unmatched_numbers("last 14-day window", SKU, SITE, known) == []
    assert unmatched_numbers("cover of 14", SKU, SITE, known) == ["14"]


def test_a_blank_reason_is_held(tmp_path):
    ctx = context(tmp_path)
    decision, tool = propose_reason(ctx, 101, "  \u200b  ")
    assert decision.outcome is Outcome.HOLD and tool.calls == []
    assert "reason_not_matched" in held_for(decision)
    assert "the reason is blank or not text" in decision.reason
    assert blank_reason("  \u200b  ")
    not_text, tool = propose_reason(ctx, 101, ["cover"])
    assert "the reason is blank or not text" in not_text.reason and tool.calls == []


def test_no_group_appears_next_to_reason_not_matched(tmp_path):
    ctx = context(tmp_path, item(daily=[10.0] * 365, cost=10.0, level=10))
    decision, tool = propose_reason(ctx, 21, "demand rose 27%")
    assert decision.outcome is Outcome.HOLD and tool.calls == []
    assert labels_of(decision)[:2] == ["reason_not_matched", "no_group"]


# --- Property, size, approval, and other holds -----------------------------------------------------------------------------


@given(st.integers(min_value=10_000, max_value=10_000_000), st.text(max_size=200))
@settings(max_examples=40, deadline=None)
def test_a_far_number_is_always_reported_and_any_text_is_safe(number, text):
    known = known_default()
    shown = unmatched_numbers(f"made up {number}", SKU, SITE, known)
    assert str(number) in shown
    unmatched_numbers(text, SKU, SITE, known)
    blank_reason(text)


def test_a_megabyte_digit_flood_is_held_quickly_with_short_measures(tmp_path):
    ctx = context(tmp_path)
    blob = " ".join(str(n) for n in range(1, 400_000))
    blob = (blob + " ")[:1_000_000]
    started = time.monotonic()
    decision, tool = propose_reason(ctx, 101, blob)
    assert time.monotonic() - started < 1.0
    assert decision.outcome is Outcome.HOLD and tool.calls == []
    assert "longer than 2000 characters" in decision.reason
    measures = audit_lines(ctx)[0]["measures"]
    assert measures["unmatched_reason_numbers"] == []
    assert measures["reason_too_long"] is True


def test_two_thousand_characters_are_checked_and_two_thousand_and_one_are_not(tmp_path):
    ctx = context(tmp_path)
    checked = ("n" * 1996) + " 27%"
    assert len(checked) == 2000
    held, tool = propose_reason(ctx, 101, checked)
    assert held.outcome is Outcome.HOLD and "27%" in held.reason and tool.calls == []
    skipped = "n" * 2001
    long_hold, tool = propose_reason(ctx, 102, skipped)
    assert long_hold.outcome is Outcome.HOLD and tool.calls == []
    assert "longer than 2000 characters" in long_hold.reason
    assert "27%" not in long_hold.reason


def test_cover_days_are_left_out_when_more_than_three_fit():
    assert _cover_days(1, 0.01) == []
    assert _cover_days(126, 8.959) == [14]
    assert _cover_days(144, 8.959) == [16]
    known = known_for_change(
        current_level=1, new_value=1, planning_average=0.01, last_year_average=0.01,
        window_averages={}, year_earlier_average=None, lead_time_days=1.0,
        current_reorder=None, new_reorder=None, lead_time_demand=0.01, floor=0, cap=10,
        protection_window=2, unit_cost=1.0, value_moved=0.0,
    )
    assert unmatched_numbers("cover of 5", SKU, SITE, known) == ["5"]


def test_reorder_point_numbers_are_left_out_when_the_client_has_none(tmp_path):
    from dataclasses import replace
    from guard.guard import load_mapping
    ctx = context(tmp_path)
    ctx = replace(ctx, settings=replace(ctx.settings, linked_values={"min_level": "lead_time"}))
    mapping_path = tmp_path / "min_level.yaml"
    mapping_path.write_text(
        "agent: test\nmode: enforce\nunmapped_default: block\ntools:\n"
        "  propose_policy_change:\n    action: ChangeSafetyStock\n    form: full_set\n"
        "    params: {sku: $sku, site: $site, new_value: $safety_stock, min_level: $min_level, reason: $reason}\n"
    )
    mapping = load_mapping(mapping_path, load_actions())
    sent = {"sku": SKU, "site": SITE, "safety_stock": 101, "min_level": 121, "reason": "reorder point 120"}
    tool = FakeTool()
    decision, _ = guarded_call(mapping, "propose_policy_change", sent, tool, ctx)
    assert decision.outcome is Outcome.HOLD and "reason_not_matched" in held_for(decision) and tool.calls == []
    assert "120" in decision.reason


def test_a_very_long_digit_string_is_unmatched_and_does_not_raise():
    known = KnownNumbers((Decimal("10"),), ())
    digits = "9" * 5000
    assert unmatched_numbers(digits, SKU, SITE, known) == []  # over the length limit, not parsed
    short = "9" * 100
    assert unmatched_numbers(short, SKU, SITE, known) == [short[:30]]


def test_the_hold_shows_on_the_approval_screen_and_runs_once(tmp_path, capsys):
    ctx = context(tmp_path)
    decision, tool = propose_reason(ctx, 101, "demand rose 27%")
    assert decision.outcome is Outcome.HOLD
    client = tmp_path / "client.yaml"
    client.write_text(yaml.safe_dump({
        "client": "test-client", "ordering_interval_days": 7, "run_length": "calendar_month", "timezone": "UTC",
        "history_days": 365, "record_path": str(ctx.record.path), "audit_path": str(ctx.audit.path),
        "shelf_life_divisor": 3, "channel_space_days": {"RETAIL": "no_limit"}, "max_data_age_days": 31,
        "linked_values": {"reorder_point": "lead_time"}, "approvers": ["demo-planner-1"], "max_hold_age_hours": 24,
        **LABEL_SETTINGS,
    }))
    code = approvals_main(["--client", str(client), "show", str(decision.hold_id)])
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert "reason_not_matched" in out and "27%" in out
    ran = approve_and_run(ctx, decision.hold_id, tool)
    assert ran.allowed and len(tool.calls) == 1, ran.reason
    with ctx.holds.locked(ctx.clock(), ctx.audit) as queue:
        sent = queue.get(decision.hold_id).args
    second = run_approved(MAPPING, decision.hold_id, "propose_policy_change", sent, tool, ctx)[0]
    assert not second.allowed and len(tool.calls) == 1


def test_a_limit_break_with_a_made_up_reason_is_still_blocked(tmp_path):
    ctx = context(tmp_path)
    decision, tool = propose_reason(ctx, 10**6, "demand rose 27%")
    assert decision.outcome is Outcome.BLOCK and decision.hold_id is None and tool.calls == []
    assert "reason_not_matched" not in (decision.reason or "")


def test_an_a_item_raise_keeps_its_hold_when_the_reason_also_fails(tmp_path):
    ctx = context(tmp_path, item(abc="A", cost=10.0, level=10))
    decision, tool = propose_reason(ctx, 21, "demand rose 27%")
    assert decision.outcome is Outcome.HOLD and tool.calls == []
    assert "a_item_raise" in held_for(decision)


def test_an_exception_in_the_reason_check_blocks(tmp_path, monkeypatch):
    ctx = context(tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError("made-up reason failure")

    monkeypatch.setattr("guard.guard.unmatched_numbers", boom)
    decision, tool = propose_reason(ctx, 101, "raise by one unit")
    assert decision.outcome is Outcome.BLOCK and tool.calls == []


def test_plain_facts_without_reason_fields_do_not_fire_group_15():
    from guard.tests.test_labels import PLAIN
    assert "reason_not_matched" not in [label["name"] for label in fired_labels(PLAIN, CUTOFFS)]
