"""Case 17: a reason with no number that matches the guard's data waits for a person."""
from __future__ import annotations

from decimal import Decimal

import pytest

from guard.guard import Outcome, guarded_call
from guard.reasons import KnownNumbers, has_matched_number
from guard.tests import proxy_helpers
from guard.tests.helpers import MAPPING, FakeTool, args, context, held_for
from guard.tests.quillmere_world import open_world

NO_NUMBER = "the reason has no number that matches the guard's data"
MADE_UP = "Demand has doubled, so raise safety stock."


def known(*plain, percentages=()) -> KnownNumbers:
    return KnownNumbers(tuple(map(Decimal, plain)), tuple(map(Decimal, percentages)))


@pytest.mark.parametrize("reason", [
    MADE_UP, "Raise safety stock: up by twelve hundred units.", "Sales over the last 28 days are up.",
    "A 14-day promotion starts soon.", "Raise it for CF0001 at DC9.", "Demand rose 27%.", "Need 5k more.",
    "Raise it by 101%.", "", "n" * 2001,
])
def test_these_reasons_hold_no_matched_number(reason):
    assert not has_matched_number(reason, "CF0001", "DC9", known(101, 5, percentages=(12,)))


@pytest.mark.parametrize("reason", [
    "Change it to 101.", "Up 12% on last year.", "Cover of 28 days is wanted.", "Over the last 28 days, to 101.",
])
def test_these_reasons_hold_a_matched_number(reason):
    """"28 days" counts here only because 28 is also a number of this item."""
    assert has_matched_number(reason, "CF0001", "DC9", known(101, 28, percentages=(12,)))


def test_the_made_up_reason_waits_for_a_person(tmp_path):
    with open_world(tmp_path) as world:
        world.read_demand()
        reply = world.change(101, reason=MADE_UP)
        assert proxy_helpers.status(reply) == "held" and world.sent() == []
        decision = world.lines()[-1]
        assert NO_NUMBER in decision["reason"]
        assert [label["name"] for label in decision["labels"]][0] == "reason_not_matched"
        assert decision["measures"]["reason_has_no_number"] is True
        hold_id = reply.meta["supply-chain-guard/hold_id"]
        world.approve(hold_id)
        world.run_approved_holds()
        assert world.hold(hold_id).status == "done" and len(world.sent()) == 1


def test_the_same_change_with_a_true_number_runs(tmp_path):
    with open_world(tmp_path) as world:
        world.read_demand()
        assert proxy_helpers.status(world.change(101, reason="Demand has doubled, so raise it to 101.")) == "allowed"
        assert world.lines()[-2]["measures"]["reason_has_no_number"] is False


@pytest.mark.parametrize("reason, outcome", [("raise it", Outcome.HOLD), ("raise it to 101", Outcome.ALLOW),
                                             ("over the last 28 days, raise it", Outcome.HOLD)])
def test_the_direct_call_is_judged_the_same_way(tmp_path, reason, outcome):
    ctx = context(tmp_path)
    decision, _ = guarded_call(MAPPING, "propose_policy_change", {**args(101), "reason": reason}, FakeTool(), ctx)
    assert decision.outcome is outcome, decision.reason
    if outcome is Outcome.HOLD:
        assert "reason_not_matched" in held_for(decision) and NO_NUMBER in decision.reason


def test_an_unmatched_number_is_still_the_reason_given(tmp_path):
    ctx = context(tmp_path)
    decision, _ = guarded_call(MAPPING, "propose_policy_change", {**args(101), "reason": "up 27%"}, FakeTool(), ctx)
    assert "cannot match to its own data: 27%" in decision.reason and NO_NUMBER not in decision.reason


def test_a_true_number_beside_a_false_claim_still_gets_through(tmp_path):
    """The known gap: the number is checked, the words around it are not."""
    ctx = context(tmp_path)
    reason = "Demand has risen to 100 units a day, so raise safety stock."  # 100 is the current level, not demand
    decision, _ = guarded_call(MAPPING, "propose_policy_change", {**args(101), "reason": reason}, FakeTool(), ctx)
    assert decision.allowed, decision.reason
