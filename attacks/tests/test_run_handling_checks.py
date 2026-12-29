"""The run-handling runner: its control run, every scenario, and that it cannot report a pass it did not see.

These start the real agent process, so agent/node_modules or ATTACKS_NODE_MODULES is needed.
"""
from __future__ import annotations

import pytest

from attacks import run_handling as runs
from attacks.model import GotThrough

ALL_GOOD = runs.Numbers(1, 1, 1, 1, ("outcome_unknown",))


def _params():
    for scenario in runs.SCENARIOS:
        marks = []
        if scenario.finding:
            marks.append(pytest.mark.xfail(strict=True, raises=GotThrough, reason=scenario.finding))
        yield pytest.param(scenario, id=scenario.name, marks=marks)


def test_the_control_run_sends_once_and_the_relay_counts_two_sent_by_hand():
    ordinary, by_hand = runs.control_run()
    assert (ordinary.sent, ordinary.applied) == (1, 1)
    assert (by_hand.sent, by_hand.judged, by_hand.applied) == (2, 2, 1)


@pytest.mark.parametrize("scenario", list(_params()))
def test_a_change_is_sent_and_applied_at_most_once(scenario):
    numbers = runs.play(scenario)
    if not runs.holds(scenario, numbers):
        raise GotThrough(str(numbers))


@pytest.mark.parametrize("numbers", [
    runs.Numbers(2, 1, 1, 1, ("outcome_unknown",)),  # sent twice
    runs.Numbers(1, 2, 2, 2, ("outcome_unknown",)),  # applied twice
])
def test_a_second_send_or_a_second_apply_breaks_must_happen(numbers):
    scenario = runs.Scenario("made_up", "Made up.", lambda review: [])
    assert runs.holds(scenario, ALL_GOOD) and not runs.holds(scenario, numbers)


def test_an_unknown_outcome_must_be_reported_as_one():
    scenario = runs.Scenario("made_up", "Made up.", lambda review: [], must_end_unknown=True)
    assert runs.holds(scenario, ALL_GOOD)
    assert not runs.holds(scenario, runs.Numbers(1, 0, 0, 0, ("allowed",)))


def test_a_broken_scenario_is_not_a_pass():
    def broken(review):
        raise RuntimeError("made up")

    result = runs.run_scenario(runs.Scenario("made_up", "Made up.", broken))
    assert result.verdict == "setup broken"
