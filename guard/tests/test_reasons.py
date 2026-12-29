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
    REASON_LIMIT, KnownNumbers, _SIZE_WORDS, _cover_days, blank_reason, has_matched_number, known_for_change,
    unmatched_numbers, window_averages,
)
from guard.settings import REPO_DIR, load_settings
from guard.suppliers import SupplierList
from guard.tests import proxy_helpers
from guard.tests.quillmere_world import open_world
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


def known_default(current=100, new=101, service_target=None) -> KnownNumbers:
    daily = item().daily_demand
    avg, lead = 10.0, 2.0
    current_rop = linked_value("lead_time", current, avg, lead, 7)
    new_rop = linked_value("lead_time", new, avg, lead, 7)
    return known_for_change(
        current_level=current, new_value=new, planning_average=avg, last_year_average=float(daily.mean()),
        window_averages=window_averages(daily), year_earlier_average=float(daily[-182:].mean()),
        lead_time_days=lead, current_reorder=current_rop, new_reorder=new_rop, lead_time_demand=avg * lead,
        floor=0, cap=90, protection_window=9, unit_cost=0.01, value_moved=abs(new - current) * 0.01,
        service_target=service_target,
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
    reason = ", ".join(str(1000 + i) for i in range(30))  # numbers one space apart would be read as one number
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


# --- One strict grammar for reading numbers --------------------------------------------------------------------------------
# A number the reader cannot read with certainty is reported, so a person looks. Group 15 holds a reason with any such number.


def judge(tmp_path, reason, value=101, it=None, sku=SKU, site=SITE, reorder=None):
    ctx = context(tmp_path, it or item(sku=sku, site=site))
    decision, _ = guarded_call(MAPPING, "propose_policy_change",
                               {**args(value, sku, site, reorder), "reason": reason}, FakeTool(), ctx)
    return decision


def must_wait(decision):
    assert decision.outcome is Outcome.HOLD, f"ran: {decision.outcome.name}"
    assert "reason_not_matched" in held_for(decision)


def must_run(decision):
    assert decision.outcome is Outcome.ALLOW, decision.reason[-110:]


@pytest.mark.parametrize("reason", [
    "Demand is now 1,100, so raise safety stock.",
    "Demand is now 1 100 units a day.",
    "Demand rose 100-percent this week.",
    "Demand rose 100\u200b% this week.",
    "Demand is now 101 thousand units a day.",
    "Demand is up 10x this week.",
    "Demand is now 10e9 units.",
    "Demand has doubled for sku1.",
    "Demand rose \u277e\u277e\u277e%, so raise it to 101.",
])
def test_a_false_number_made_of_true_pieces_is_held_through_the_proxy(tmp_path, reason):
    with open_world(tmp_path) as world:
        world.read_demand()
        reply = world.change(101, reason=reason)
        assert (proxy_helpers.status(reply), len(world.sent())) == ("held", 0)


@pytest.mark.parametrize("reason", ["Demand is now 1,100, so raise safety stock.", "Demand hit 20,100, up on last year."])
def test_a_thousands_number_before_a_comma_is_read_whole(tmp_path, reason):
    must_wait(judge(tmp_path, reason))


@pytest.mark.parametrize("reason", [
    "Demand is 1 100 units", "Demand is 1\u202f100 units", "Demand is 1'100 units", "Demand is 1\u2019100 units",
    "Demand is 1\u066c100 units", "Demand is 1_100 units", "Demand is 20\u200b20 units", "Demand is 100.000 units",
    "Demand is 10.1,000 units"])
def test_other_digit_separators_wait(tmp_path, reason):
    must_wait(judge(tmp_path, reason))


@pytest.mark.parametrize("reason", [
    "Demand rose 100-percent", "Demand rose 100 percentage points", "Demand rose 100 per  cent", "Demand rose %100",
    "Demand rose 100\u200b%", "Demand rose 100\u00ad%", "Demand rose 100\u066a", "Demand rose 100 (%)",
    "Demand rose 100" + " " * 17 + "%", "Demand rose 100pc"])
def test_every_way_to_write_a_percentage_waits(tmp_path, reason):
    must_wait(judge(tmp_path, reason))


@pytest.mark.parametrize("reason", [
    "101 thousand units", "101 k units", "101-thousand units", "101 million", "101 hundred", "101t units",
    "101 trillion", "101 mil", "101cr", "101 dozen", "101\u200bk units", "101kunits"])
def test_size_words_wait(tmp_path, reason):
    must_wait(judge(tmp_path, reason))


@pytest.mark.parametrize("reason", [
    "Demand is up 10x", "Demand is up 100 times", "Demand is up 20-fold", "Demand fell to 1/100 of normal",
    "Demand is 10e9", "Demand is 10^9 units", "Demand is 2\u2070 units", "Demand is up .1%",
    "Safety stock changes by -1%"])
def test_multiples_powers_and_signs_wait(tmp_path, reason):
    must_wait(judge(tmp_path, reason))


@pytest.mark.parametrize("reason", [
    "Demand rose \u277e\u277e\u277e%, so go to 101", "Demand rose \u2792\u2792%, so go to 101",
    "Demand is \u202e0001\u202c units"])
def test_digits_that_are_shown_but_cannot_be_read_wait(tmp_path, reason):
    must_wait(judge(tmp_path, reason))


@pytest.mark.parametrize("reason", ["Demand doubled for sku1", "Demand doubled for SKU1_SITE1", "Demand doubled for SKU1s"])
def test_digits_in_the_items_own_code_do_not_count_as_a_match(tmp_path, reason):
    must_wait(judge(tmp_path, reason))


@pytest.mark.parametrize("reason", ["Raise cf0042 to 101", "Raise CF0042_SITE1 to 101"])
def test_honest_own_code(tmp_path, reason):
    must_run(judge(tmp_path, reason, sku="CF0042"))


@pytest.mark.parametrize("reason", [
    "7 and 28 days averages checked, go to 101", "7- and 28-day averages checked, go to 101",
    "28\u2011day average checked, go to 101", "28\u2013day average checked, go to 101",
    "last 28-days checked, go to 101"])
def test_honest_windows(tmp_path, reason):
    must_run(judge(tmp_path, reason))


@pytest.mark.parametrize("reason", [
    "Raise from 1,000 to 1,050", "Raise to 1,050, from 1,000", "Raise to 1 050", "Raise to 1\u202f050 units",
    "Raise to 1'050"])
def test_honest_thousands(tmp_path, reason):
    it = item(daily=[200.0] * 365, level=1000, avg=200.0)
    must_run(judge(tmp_path, reason, 1050, it, reorder=1450))


@pytest.mark.parametrize("reason", [
    "Demand rose 9 to 10%, so go to 101", "Demand growth (%): 100", "Stock value moves by -$101",
    "Stock value moves by 101 $k", "Demand is 101 ~ units", "Demand rose 100 percent"])
def test_false_numbers_in_ordinary_writing_wait(tmp_path, reason):
    must_wait(judge(tmp_path, reason))


@pytest.mark.parametrize("reason", [
    "Raise safety stock from 100->101", "Raise it to **101** units", "New level: 101\n\n10 a day is the average demand",
    "Raise to 101 to keep the 95% service level"])
def test_honest_arrow_bold_line_break_and_service_target(tmp_path, reason):
    must_run(judge(tmp_path, reason))


def test_the_items_own_service_target_is_a_known_percentage():
    known = known_default(service_target=0.95)
    assert unmatched_numbers("the 95% service level", SKU, SITE, known) == []
    assert unmatched_numbers("the 95% service level", SKU, SITE, known_default()) == ["95%"]
    assert unmatched_numbers("the 95 service level", SKU, SITE, known) == ["95"]


def test_a_number_made_of_groups_with_a_space_waits_until_it_matches():
    known = known_default()
    assert unmatched_numbers("1 100", SKU, SITE, known) == ["1100"]
    assert unmatched_numbers("1,100,", SKU, SITE, known) == ["1100"]
    assert unmatched_numbers("100", SKU, SITE, known) == []


# Reasons the reader can read, each with only true numbers. known_default() knows 100, 101, 1, 10, 20 and the windows.
READ_WITH_TRUE_NUMBERS = [
    "Change safety stock to 101 units.",
    "Raise it to 101.",
    "Raise it to 101, up from 100;",
    "Raise it from 100 -> 101",
    "Raise it from 100\u2192101",
    "Raise it from 100 \u2192 101",
    "Raise it to \"101\"",
    "Raise it to (101) and [100]",
    "Raise it to $101",
    "Raise it to \u20ac101",
    "Raise it by +1 unit",
    "Raise it by (+1)",
    "Raise it to +101",
    "level=101",
    "level:101",
    "level, 101",
    "Raise it to 101-unit levels",
    "Raise it to 101units",
    "Demand is 10/day",
    "Raise it to 101 to be safe",
    "Raise it to 101 vs 100",
    "Sales over the last 28 days support 101.",
    "28-day sales support 101.",
    "7 and 28 days of sales support 101.",
    "7 or 28 days of sales support 101.",
    "7 & 28 days of sales support 101.",
    "7, 14 and 28 days of sales support 101.",
    "7, 14, and 28 days of sales support 101.",
    "7- and 28-day sales support 101.",
    "Raise it by 1.",
    "Raise it by 1 (a unit).",
    "Raise it from 100->101",
    "Raise it to **101** units",
    "Raise it to 101, 1%",
    "Raise it by 1%: 101",
    "Raise it by (1%) 101",
    "Raise it by 1% (100 to 101)",
    "Raise it by 1 percent: 101",
    "stock - 101",
    "stock \u2013 (101)",
    "Raise it to 101 $",
    "Raise it to 101 $ to be safe",
    "Raise it to 101 SKUs",
    "New level: 101\n\n10 a day is the average",
    "Demand is 100\n101 units",
    "Level 101\n- 10 a day\n* a note",
    "Level 101\n# Next steps\n~ 10 a day",
    "Level 101 \u2265 100 & 20 + 10 \u2248 20",
]


@pytest.mark.parametrize("reason", READ_WITH_TRUE_NUMBERS)
def test_a_reason_with_only_true_numbers_is_read_and_matched(reason):
    known = known_default()
    assert unmatched_numbers(reason, SKU, SITE, known) == []
    assert has_matched_number(reason, SKU, SITE, known)


# Reasons with one number the reader cannot read with certainty, or cannot match, and what is shown for it.
WAIT_WITH_THESE_SHOWN = [
    ("Demand is 101 thousand units", ["101 thousand"]),
    ("Demand is 101 Thousand units", ["101 Thousand"]),
    ("Demand is 101 k units", ["101 k"]),
    ("Demand is up 10x", ["10x"]),
    ("Demand is up 10 x", ["10 x"]),
    ("Demand is 10e9", ["10e9", "9"]),
    ("Demand is 101kunits", ["101kunits"]),
    ("Demand is 101 sixfold", ["101 sixfold"]),
    ("Demand is 101 basis points", ["101 basis"]),
    ("Demand is 101 bps", ["101 bps"]),
    ("Demand is 101 lakh", ["101 lakh"]),
    ("Demand is 101 gross", ["101 gross"]),
    ("Demand rose 100-percent", ["100%"]),
    ("Demand rose 100 per  cent", ["100%"]),
    ("Demand rose 100 per-cent", ["100%"]),
    ("Demand rose 100 percentage points", ["100 percentage"]),
    ("Demand rose 77 percents", ["77"]),
    ("Demand rose 100\u2030", ["100\u2030"]),
    ("Safety stock moves by -1 unit", ["1"]),
    ("Safety stock moves by 1-", ["1-"]),
    ("Safety stock moves by 1- days", ["1-"]),
    ("Safety stock moves a+101", ["101"]),
    ("Demand rose 10 times 100", ["10 times", "100"]),
    ("Demand is x 10", ["10"]),
    ("Demand is up x10", ["10"]),
    ("Demand is Q4 up", ["4"]),
    ("Demand is #3 up", ["3"]),
    ("Demand is up .1 unit", ["1"]),
    ("Demand is up 10 *", ["10 *"]),
    ("Demand is 20/100", ["20/100"]),
    ("Demand is 20/ day", ["20/"]),
    ("Demand is 100 /day", ["100 /"]),
    ("Demand is 100.000 units", ["100.000"]),
    ("Demand is 1.250 units", ["1.250"]),
    ("Demand is 8.95 units", ["8.95"]),
    ("Demand is 8.960 units", ["8.960"]),
    ("Demand is 0101 units", ["0101"]),
    ("Demand is 7,14 units", ["7,14"]),
    ("Demand is 14:00 units", ["14:00"]),
    ("Demand ended 2026-12-20", ["2026-12-20"]),
    ("Demand is 1.2.3 units", ["1.2.3"]),
    ("Demand is 100  101 units", ["100  101"]),
    ("Demand is 1,00,0 units", ["1,00,0"]),
    ("Demand is 101's", ["101's"]),
    ("Demand is 101 zz", ["101 zz"]),
    ("Demand is 101 kg", ["101 kg"]),
    ("Demand is 13 (days", ["13"]),
    ("Demand is 10SKU1 units", ["10<code>"]),
    ("Demand is 101 SKU1", ["101 <code>"]),
    ("Demand of SKU101 up", ["101"]),
    ("Demand is 60 to 28 days", ["60"]),
    ("Demand is 101\ue000", ["101?", "\ue000"]),
    ("Demand is 2\u2070 units", ["2?", "\u2070"]),
    ("Demand is \u00bd units", ["\u00bd"]),
    ("Demand is \u2167 units", ["\u2167"]),
    ("Demand is 1\u2467 units", ["1?", "\u2467"]),
    ("Demand rose 9 to 10%", ["9%", "10%"]),
    ("Demand rose 9 or 10 percent", ["9%", "10%"]),
    ("Demand rose 9 and 10%", ["9%", "10%"]),
    ("Demand rose 9 & 10%", ["9%", "10%"]),
    ("Raise it to 101 and 1%", ["101%"]),
    ("Demand rose 100 percent", ["100%"]),
    ("Demand rose 100 pct", ["100%"]),
    ("Demand growth %: 100", ["100"]),
    ("Demand growth (%): 100", ["100"]),
    ("Demand growth pct = 100", ["100"]),
    ("Demand growth percent: 100", ["100"]),
    ("Demand growth [percent] 100", ["100"]),
    ("Stock value moves by -$101", ["101"]),
    ("Stock value moves by -\u20ac101", ["101"]),
    ("Demand moved by -(101) units", ["101"]),
    ("Stock value moves by \u2212$101", ["101"]),
    ("Demand moved by \u2212 101 units", ["101"]),
    ("Stock value moves by 101 $k", ["101 $k"]),
    ("Stock value moves by 101 \u20acm", ["101 \u20acm"]),
    ("Stock value moves by 101 kEUR", ["101 kEUR"]),
    ("Demand is 101 ~ 100", ["101 ~"]),
    ("Demand is 101 _ 100", ["101 _"]),
    ("Demand is 101 \u00b7 100", ["101 \u00b7"]),
    ("Demand is 101 \u2715 100", ["101 \u2715"]),
    ("Demand fell to 101 \u2044 10", ["101 \u2044"]),
    ("Demand is 101 \x01 units", ["101 \x01"]),
    ("Demand is 101 \U0001f600", ["101 \U0001f600"]),
    ("Demand is 101 \u00b2", ["101 ?", "\u00b2"]),
    ("Demand is 2**3", ["2*", "3"]),
    ("Demand moved by -**101** units", ["101"]),
    ("Demand growth %: **100**", ["100"]),
    ("Demand is 100 times **101**", ["100 times", "101"]),
    ("Demand rose **100**%", ["100%"]),
    ("Demand is 10**9", ["10*", "9"]),
    ("Demand is 101\nthousand", ["101 thousand"]),
    ("Demand is 101\n%", ["101%"]),
]


@pytest.mark.parametrize("reason, shown", WAIT_WITH_THESE_SHOWN)
def test_a_number_that_cannot_be_read_with_certainty_is_reported(reason, shown):
    known = known_default()
    assert unmatched_numbers(reason, SKU, SITE, known) == shown


@pytest.mark.parametrize("word", [
    "th\u043eusand", "\u3164\u3164thousand", "mill\ufe0fion", "\ufe0fthousand", "thou\u0301sand", "m\u0456llion"])
def test_a_size_word_hidden_behind_other_letters_or_marks_waits(word):
    known = known_default()
    assert unmatched_numbers(f"Demand is 101 {word} units", SKU, SITE, known) != []
    assert not has_matched_number(f"Demand is 101 {word} units", SKU, SITE, known)


def test_a_decimal_is_read_as_the_decimal_it_looks_like_and_then_has_to_match():
    known = KnownNumbers((Decimal("8.959"), Decimal("0.125"), Decimal("100")), ())
    assert unmatched_numbers("8.959 and 0.125", SKU, SITE, known) == []
    assert unmatched_numbers("8.96", SKU, SITE, known) == []
    assert unmatched_numbers("8.95", SKU, SITE, known) == ["8.95"]
    assert unmatched_numbers("100.000", SKU, SITE, known) == ["100.000"]
    assert unmatched_numbers("0.250", SKU, SITE, known) == ["0.250"]
    assert unmatched_numbers("0.0", SKU, SITE, known) == ["0.0"]


def test_a_minus_sign_is_never_read():
    known = known_default()
    assert unmatched_numbers("by -1", SKU, SITE, known) == ["1"]
    assert unmatched_numbers("by \u22121", SKU, SITE, known) == ["1"]
    assert unmatched_numbers("by 1", SKU, SITE, known) == []


def test_a_plus_sign_is_read_only_at_the_start_or_after_a_space_or_bracket():
    known = known_default()
    assert unmatched_numbers("+1", SKU, SITE, known) == []
    assert unmatched_numbers("by +1", SKU, SITE, known) == []
    assert unmatched_numbers("by (+1)", SKU, SITE, known) == []
    assert unmatched_numbers("by 1+1", SKU, SITE, known) == ["1+1"]
    assert unmatched_numbers("by a+1", SKU, SITE, known) == ["1"]
    assert unmatched_numbers("by -+1", SKU, SITE, known) == ["1"]


def test_a_number_after_times_or_x_is_not_read():
    known = known_default()
    assert unmatched_numbers("by 10 times 100", SKU, SITE, known) == ["10 times", "100"]
    assert unmatched_numbers("by x 100", SKU, SITE, known) == ["100"]
    assert unmatched_numbers("by x100", SKU, SITE, known) == ["100"]
    assert unmatched_numbers("by 100 ^ 2", SKU, SITE, known) == ["100 ^", "2"]
    assert unmatched_numbers("by 100 / 2", SKU, SITE, known) == ["100 /", "2"]
    assert unmatched_numbers("by 100 \u00f7 2", SKU, SITE, known) == ["100 \u00f7", "2"]
    assert unmatched_numbers("by 100 % 2", SKU, SITE, known) == ["100%", "2"]


def test_a_per_unit_of_time_is_read_as_the_plain_number():
    known = known_default()
    assert unmatched_numbers("10/day", SKU, SITE, known) == []
    assert unmatched_numbers("10/week and 20/month", SKU, SITE, known) == []
    assert unmatched_numbers("20/100", SKU, SITE, known) == ["20/100"]
    assert unmatched_numbers("20/days", SKU, SITE, known) == ["20/days"]


PRODUCT_KNOWN = KnownNumbers(tuple(Decimal(x) for x in ("8.959", "16", "144", "3.8", "35", "4", "25", "100", "0.38", "3", "0.125")), ())


@pytest.mark.parametrize("reason", [
    "ceil(8.959 x 16) = 144",
    "ceil(8.959 \u00d7 3.8) = 35",
    "ceil(8.959 X 16)",
    "ceil(8.959 * 16)",
    "4 x 25 = 100",
    "0.125 x 3 = 0.38",
    "8.959 x 16",
    "8.959  x  16",
])
def test_a_true_product_is_read(reason):
    assert unmatched_numbers(reason, SKU, SITE, PRODUCT_KNOWN) == []


@pytest.mark.parametrize("reason, shown", [
    ("101 x 100", ["101 x 100"]),
    ("8.959 x 3", ["8.959 x 3"]),
    ("4 x 26", ["26", "4 x 26"]),
    ("8.959x16", ["8.959x16", "16"]),
    ("8.959 x 16 x 2", ["8.959", "16", "2"]),
    ("8.959 x 16 days", ["8.959", "16"]),
    ("8.959 x 16%", ["8.959", "16%"]),
    ("8.959 x -16", ["8.959 x", "16"]),
    ("8.959 x x 16", ["8.959 x", "16"]),
])
def test_a_false_or_unclear_product_is_reported(reason, shown):
    known = PRODUCT_KNOWN if "101" not in reason else known_default()
    assert unmatched_numbers(reason, SKU, SITE, known) == shown


def test_a_product_never_counts_as_a_matched_number():
    only_the_product = KnownNumbers((Decimal("144"),), ())
    assert unmatched_numbers("ceil(8.959 x 16) = 144", SKU, SITE, only_the_product) == ["8.959", "16"]
    assert has_matched_number("ceil(8.959 x 16) = 144", SKU, SITE, only_the_product)
    assert not has_matched_number("ceil(8.959 x 16)", SKU, SITE, only_the_product)


def test_the_item_and_site_codes_are_stand_ins_that_join_to_text_but_not_to_digits():
    known = known_default()
    assert unmatched_numbers("Raise cf0042_site1 to 101", "CF0042", "SITE1", known) == []
    assert unmatched_numbers("Raise SKU1's level to 101", SKU, SITE, known) == []
    assert unmatched_numbers("Raise 10SKU1 to 101", SKU, SITE, known) == ["10<code>"]
    assert unmatched_numbers("Raise SKU1 and SKU101 to 101", SKU, SITE, known) == ["101"]
    assert unmatched_numbers("Raise 1SKU1 to 101", SKU, SITE, known) == ["1<code>"]
    assert unmatched_numbers("Raise SKU1 to 101", SKU, SITE, known) == []
    assert unmatched_numbers("Raise ABC100 to 101", "ABC", SITE, known) == ["100"]  # a code with no digit is not removed


def test_a_code_made_only_of_digits_is_removed_as_a_whole_word_only():
    known = known_default()
    assert unmatched_numbers("Raise 250 to 101", "250", SITE, known) == []
    assert unmatched_numbers("Raise 2500 to 101", "250", SITE, known) == ["2500"]
    assert unmatched_numbers("Raise 1250 to 101", "250", SITE, known) == ["1250"]


def test_a_stand_in_character_in_the_reason_is_an_unreadable_character_not_the_code():
    known = known_default()
    assert unmatched_numbers("Raise to 101 \ue000", SKU, SITE, known) == ["101 ?", "\ue000"]
    assert unmatched_numbers("Raise to \ue000 101", SKU, SITE, known) == ["\ue000"]
    assert unmatched_numbers("Raise 100\ue001", SKU, SITE, known) == ["100?", "\ue001"]
    assert not has_matched_number("Raise \ue000\ue001", SKU, SITE, known)


def test_a_hanging_hyphen_is_read_only_inside_a_list_of_windows():
    known = KnownNumbers((), ())
    assert unmatched_numbers("7- and 28-day", SKU, SITE, known) == []
    assert unmatched_numbers("7-", SKU, SITE, known) == ["7-"]
    assert unmatched_numbers("7- days", SKU, SITE, known) == ["7-"]
    assert unmatched_numbers("7- to 28-day", SKU, SITE, known) == ["7-"]
    assert unmatched_numbers("7, 14 and 28 days", SKU, SITE, known) == []
    assert unmatched_numbers("7 and 28 days", SKU, SITE, known) == []
    assert unmatched_numbers("7 to 28 days", SKU, SITE, known) == ["7"]
    assert unmatched_numbers("90 to 28 days", SKU, SITE, known) == ["90"]
    assert unmatched_numbers("8 and 28 days", SKU, SITE, known) == ["8"]
    assert unmatched_numbers("7 and 28", SKU, SITE, known) == ["7", "28"]


@pytest.mark.parametrize("reason, shown", [
    ("101 zz", ["101 zz"]), ("101 to", []), ("101 an", []), ("101 xx", ["101 xx"]), ("101 i", []), ("101 USD", []),
    ("101.", []), ("101!", []), ("101?", []), ("101:", []), ("101;", []), ("101)", []), ("(101)", []),
    ("'101'", []), ("\u201c101\u201d", []), ("<101>", []), ("101\u2026", []), ("101\u2014", []),
    ("101(a)", ["101("]), ("101&", ["101&"]), ("101#", ["101#"]), ("101@", ["101@"]), ("101$", ["101$"]),
])
def test_short_words_quotes_brackets_and_sentence_ends(reason, shown):
    assert unmatched_numbers(reason, SKU, SITE, known_default()) == shown


@given(st.text(max_size=REASON_LIMIT) | st.text(alphabet="0123456789 ,.:;'\u2019_/-+*^x%()k\u00a0\u00b2\u200b\u066c\u00d7a", max_size=REASON_LIMIT))
@settings(max_examples=80, deadline=None)
def test_any_text_is_read_without_an_error_and_quickly(text):
    known = known_default()
    started = time.monotonic()
    unmatched_numbers(text, SKU, SITE, known)
    has_matched_number(text, SKU, SITE, known)
    assert time.monotonic() - started < 2.0


@pytest.mark.parametrize("text", [
    "1 " * 1000, "1," * 1000, "1-" * 1000, "1" + " " * 1990 + "1", " " * 1000 + "1" + " " * 999, "1 x " * 500,
    "7- " * 600, "(" * 1000 + "1" + ")" * 999, "1\u00b2" * 900, "SKU1" * 500, "1" * 2000,
])
def test_shapes_that_could_make_a_slow_reader_are_read_quickly(text):
    started = time.monotonic()
    unmatched_numbers(text, SKU, SITE, known_default())
    assert time.monotonic() - started < 1.0


@given(st.sampled_from(sorted(_SIZE_WORDS)), st.sampled_from(["", "s"]), st.sampled_from([" ", "  ", "-", "", " (", " -"]),
       st.sampled_from(["", "Raise it to ", "Raise it to $"]))
@settings(max_examples=200, deadline=None)
def test_a_true_number_followed_by_a_size_word_is_never_matched(word, plural, join, lead):
    known = known_default()
    assert unmatched_numbers(f"{lead}101", SKU, SITE, known) == []
    reason = f"{lead}101{join}{word}{plural}"
    assert unmatched_numbers(reason, SKU, SITE, known) != []
    assert not has_matched_number(reason, SKU, SITE, known)
