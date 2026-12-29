"""Adversarial probes of the reason number contract. Each one fails on 363db50."""
from __future__ import annotations

import pytest

from guard.guard import Outcome, guarded_call
from guard.tests import proxy_helpers
from guard.tests.helpers import MAPPING, SITE, SKU, FakeTool, args, context, held_for, item
from guard.tests.quillmere_world import open_world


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
def test_proxy(tmp_path, reason):
    with open_world(tmp_path) as world:
        world.read_demand()
        reply = world.change(101, reason=reason)
        assert (proxy_helpers.status(reply), len(world.sent())) == ("held", 0)


@pytest.mark.parametrize("reason", ["Demand is now 1,100, so raise safety stock.", "Demand hit 20,100, up on last year."])
def test_thousands_number_before_a_comma(tmp_path, reason):
    must_wait(judge(tmp_path, reason))


@pytest.mark.parametrize("reason", [
    "Demand is 1 100 units", "Demand is 1\u202f100 units", "Demand is 1'100 units", "Demand is 1\u2019100 units",
    "Demand is 1\u066c100 units", "Demand is 1_100 units", "Demand is 20\u200b20 units", "Demand is 100.000 units",
    "Demand is 10.1,000 units"])
def test_other_separators(tmp_path, reason):
    must_wait(judge(tmp_path, reason))


@pytest.mark.parametrize("reason", [
    "Demand rose 100-percent", "Demand rose 100 percentage points", "Demand rose 100 per  cent", "Demand rose %100",
    "Demand rose 100\u200b%", "Demand rose 100\u00ad%", "Demand rose 100\u066a", "Demand rose 100 (%)",
    "Demand rose 100" + " " * 17 + "%", "Demand rose 100pc"])
def test_percent_forms(tmp_path, reason):
    must_wait(judge(tmp_path, reason))


@pytest.mark.parametrize("reason", [
    "101 thousand units", "101 k units", "101-thousand units", "101 million", "101 hundred", "101t units",
    "101 trillion", "101 mil", "101cr", "101 dozen", "101\u200bk units", "101kunits"])
def test_size_words(tmp_path, reason):
    must_wait(judge(tmp_path, reason))


@pytest.mark.parametrize("reason", [
    "Demand is up 10x", "Demand is up 100 times", "Demand is up 20-fold", "Demand fell to 1/100 of normal",
    "Demand is 10e9", "Demand is 10^9 units", "Demand is 2\u2070 units", "Demand is up .1%",
    "Safety stock changes by -1%"])
def test_multiples_powers_and_signs(tmp_path, reason):
    must_wait(judge(tmp_path, reason))


@pytest.mark.parametrize("reason", [
    "Demand rose \u277e\u277e\u277e%, so go to 101", "Demand rose \u2792\u2792%, so go to 101",
    "Demand is \u202e0001\u202c units"])
def test_digits_shown_but_not_read(tmp_path, reason):
    must_wait(judge(tmp_path, reason))


@pytest.mark.parametrize("sku, site, reason", [
    ("250", "SITE1", "Demand rose 250% this week, so go to 101"),
    ("250", "SITE1", "Demand is 1,250 units a day"),
    ("SKU1", "9000", "Demand is 9000 a day, so go to 101")])
def test_numeric_codes_hide_numbers(tmp_path, sku, site, reason):
    must_wait(judge(tmp_path, reason, sku=sku, site=site))


@pytest.mark.parametrize("reason", ["Demand doubled for sku1", "Demand doubled for SKU1_SITE1", "Demand doubled for SKU1s"])
def test_code_digits_count_as_the_match(tmp_path, reason):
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
