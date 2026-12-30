"""Case 19: one agent cannot bury a person in requests. Made-up suppliers, items and agents only."""
from __future__ import annotations

import threading

import pytest
import yaml

from guard.guard import Outcome, guarded_call, load_actions, load_mapping
from guard.settings import SettingsError, load_settings
from guard.tests import proxy_helpers
from guard.tests.helpers import GUARD_DIR, MAPPING, FakeTool, args, context
from guard.tests.message_helpers import AGENT, HOUR, MICRO, Desk, message
from guard.tests.quillmere_world import CLIENT_FILE, REVIEW_MAPPING, open_world

LIMIT = 20
FULL = "max_waiting_holds: 20"


def note(number: int) -> dict:
    """A different message each time, so each one is a request of its own."""
    return message(body=f"Can you confirm delivery {number}?")


def fill(desk: Desk, count: int = LIMIT, first: int = 0) -> list[int]:
    return [desk.held(note(number)) for number in range(first, first + count)]


def pending(desk: Desk) -> int:
    return [status for _, status in desk.rows()].count("pending")


def assert_full(desk: Desk, decision) -> None:
    assert decision.outcome is Outcome.BLOCK and decision.hold_id is None, decision.reason
    assert FULL in decision.reason and "not queued" in decision.reason
    assert desk.lines()[-1]["outcome"] == "block" and FULL in desk.lines()[-1]["reason"]


def test_the_flood_stops_at_twenty_through_the_proxy(tmp_path):
    """The attack: change after change that each wait for a person, through Quillmere's own mapping."""
    def reason(number: int) -> str:
        return f"The supplier said {700 + number} pallets are coming."  # no number the guard can match, so it waits

    with open_world(tmp_path) as world:
        world.read_demand()
        replies = [world.change(101, reason=reason(number)) for number in range(LIMIT + 1)]
        assert [proxy_helpers.status(reply) for reply in replies] == ["held"] * LIMIT + ["blocked"]
        assert FULL in world.lines()[-1]["reason"]
        with world.ctx.holds.locked(world.clock(), world.ctx.audit) as queue:
            assert len(queue.open_holds()) == LIMIT
        assert world.sent() == []
        first = replies[0].meta["supply-chain-guard/hold_id"]
        again = world.change(101, reason=reason(0))
        assert proxy_helpers.status(again) == "held" and again.meta["supply-chain-guard/hold_id"] == first
        assert proxy_helpers.status(world.change(102)) == "allowed"  # an honest change that needs no person still runs
        world.approve(first)
        world.run_approved_holds()
        assert world.hold(first).status in ("done", "cancelled")  # the queue being full does not leave it waiting


def test_the_twentieth_is_held_and_the_next_is_blocked(tmp_path):
    desk = Desk(tmp_path)
    fill(desk, LIMIT - 1)
    assert desk.propose(note(LIMIT - 1)).outcome is Outcome.HOLD
    before = desk.rows()
    assert_full(desk, desk.propose(note(LIMIT)))
    assert desk.rows() == before and desk.tool.calls == []


def test_an_identical_call_finds_its_hold_and_is_not_counted_again(tmp_path):
    desk = Desk(tmp_path)
    ids = fill(desk, LIMIT - 1)
    assert desk.held(note(0)) == ids[0]
    desk.held(note(LIMIT - 1))  # asking again took no place
    assert desk.held(note(0)) == ids[0] and pending(desk) == LIMIT


def test_a_hold_past_its_deadline_does_not_count(tmp_path):
    desk = Desk(tmp_path)
    fill(desk)
    desk.ctx.clock.now += 24 * HOUR - MICRO
    assert_full(desk, desk.propose(note(LIMIT)))
    desk.ctx.clock.now += MICRO
    fill(desk, LIMIT, first=LIMIT)
    assert_full(desk, desk.propose(note(2 * LIMIT)))


@pytest.mark.parametrize("decide", ["approve", "reject"])
def test_an_answered_hold_frees_its_place(tmp_path, decide):
    desk = Desk(tmp_path)
    ids = fill(desk)
    getattr(desk, decide)(ids[0])
    desk.held(note(LIMIT))
    assert_full(desk, desk.propose(note(LIMIT + 1)))


def test_an_approved_message_still_runs_while_the_queue_is_full(tmp_path):
    desk = Desk(tmp_path)
    ids = fill(desk)
    desk.approve(ids[0])
    desk.held(note(LIMIT))
    desk.run(ids[0], note(0))
    assert desk.status(ids[0]) == "done" and len(desk.tool.calls) == 1


def test_changes_and_messages_are_counted_together(tmp_path):
    desk = Desk(tmp_path, agent=MAPPING.agent)
    fill(desk, LIMIT - 1)
    waiting = {**args(101), "reason": "raise it"}
    change, _ = guarded_call(MAPPING, "propose_policy_change", waiting, FakeTool(), desk.ctx)
    assert change.outcome is Outcome.HOLD, change.reason
    assert_full(desk, desk.propose(note(LIMIT)))
    other = {**args(102), "reason": "raise it"}
    second, _ = guarded_call(MAPPING, "propose_policy_change", other, FakeTool(), desk.ctx)
    assert_full(desk, second)


def test_each_agent_has_its_own_count(tmp_path):
    ctx = context(tmp_path)
    (tmp_path / "other").mkdir()
    fill(Desk(tmp_path, ctx))
    other = Desk(tmp_path / "other", ctx, agent=f"{AGENT}-two")
    assert other.propose(note(0)).outcome is Outcome.HOLD


def test_two_calls_at_once_cannot_both_take_the_last_place(tmp_path):
    desk = Desk(tmp_path)
    fill(desk, LIMIT - 1)
    start, outcomes = threading.Barrier(2), []

    def ask(number: int) -> None:
        start.wait()
        outcomes.append(desk.propose(note(number)).outcome)

    threads = [threading.Thread(target=ask, args=(number,)) for number in (100, 101)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert sorted(outcome.value for outcome in outcomes) == ["block", "hold"]
    assert pending(desk) == LIMIT


def test_only_the_orchestrator_maps_an_action_that_can_be_held():
    """The count is per agent because no other Quillmere role can create a hold."""
    folder = GUARD_DIR / "mappings"
    holdable = {"ChangeSafetyStock", "MessageSupplier"}
    others = [path for path in folder.glob("quillmere_*.yaml") if load_mapping(path, load_actions()).agent
              != REVIEW_MAPPING.agent]
    assert len(others) == 3
    for path in others:
        assert not holdable & {tool.action.name for tool in load_mapping(path, load_actions()).tools.values()}, path
    assert holdable & {tool.action.name for tool in REVIEW_MAPPING.tools.values()}


@pytest.mark.parametrize("value", ["missing", True, False, "20", 0, -1, 20.5, None])
def test_the_setting_is_required_and_a_whole_number_above_zero(tmp_path, value):
    path = proxy_helpers.settings_file(tmp_path)
    values = yaml.safe_load(path.read_text())
    if value == "missing":
        del values["max_waiting_holds"]
    else:
        values["max_waiting_holds"] = value
    path.write_text(yaml.safe_dump(values))
    with pytest.raises(SettingsError, match="max_waiting_holds"):
        load_settings(path)


def test_the_setting_loads(tmp_path):
    assert load_settings(proxy_helpers.settings_file(tmp_path)).max_waiting_holds == LIMIT


def settings_with(tmp_path, **changes):
    path = proxy_helpers.settings_file(tmp_path)
    path.write_text(yaml.safe_dump({**yaml.safe_load(path.read_text()), **changes}))
    return path


@pytest.mark.parametrize("value", ["missing", True, False, "5", 0, -1, 5.5, None, LIMIT + 1])
def test_the_outside_review_setting_is_required_and_a_whole_number_from_one_to_the_waiting_limit(tmp_path, value):
    path = proxy_helpers.settings_file(tmp_path)
    values = yaml.safe_load(path.read_text())
    if value == "missing":
        del values["max_outside_review_holds"]
    else:
        values["max_outside_review_holds"] = value
    path.write_text(yaml.safe_dump(values))
    with pytest.raises(SettingsError, match="max_outside_review_holds"):
        load_settings(path)


def test_the_outside_review_setting_may_be_the_whole_waiting_limit_and_no_more(tmp_path):
    assert load_settings(settings_with(tmp_path, max_outside_review_holds=LIMIT)).max_outside_review_holds == LIMIT
    with pytest.raises(SettingsError, match=r"max_outside_review_holds must be at most max_waiting_holds \(3\)"):
        load_settings(settings_with(tmp_path, max_waiting_holds=3, max_outside_review_holds=4))


def test_quillmere_gives_an_agent_five_places_for_changes_outside_the_review():
    assert load_settings(CLIENT_FILE).max_outside_review_holds == 5
