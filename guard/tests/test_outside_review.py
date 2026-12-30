"""Day 09: a safety stock change to an item and site that no open review of the agent's team covers waits for a person.

Every test here reads the real review record, through the real function (`real_reviews` below). What the other tests
use instead is in review_scope.py.

The default item is class B and cheap, and sold the same a year earlier, so a one unit raise to it is automatic.
Whatever holds it here is `outside_review`.
"""
import inspect
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import numpy as np
import pytest

import guard.guard
import guard.reviews
from guard.approvals import approve, details
from guard.approved import run_approved
from guard.guard import Outcome, assess, check, guarded_call
from guard.holds import HoldRequest
from guard.labels import measure
from guard.proxy import create_stores, open_context
from guard.reviews import add_table, close_review, open_review
from guard.settings import load_settings
from guard.tests import proxy_helpers
from guard.tests.helpers import (
    APPROVERS, DEC_2026, MAPPING, SITE, SKU, Clock, FakeTool, args, audit_lines, context, held_for, item, planning, propose,
)
from guard.tests.quillmere_world import REVIEW_MAPPING, open_world
from guard.tests.test_documents import TEXT as OUTSIDE_TEXT
from guard.tests.test_outside_read import LIST as OUTSIDE_LIST, read as read_document

pytestmark = pytest.mark.real_reviews

HOUR, MICRO = timedelta(hours=1), timedelta(microseconds=1)
PLANNER = APPROVERS[0]
TEAM = MAPPING.team
ROSTER = [(MAPPING.agent, TEAM), ("other-agent", "team-b"), (REVIEW_MAPPING.agent, REVIEW_MAPPING.team)]
ITEM = (SKU, SITE)
FLAT = np.full(365, 10.0)
NO_REVIEW = "no review is open for this team"
OUTSIDE = "this item and site are outside the open reviews"


@pytest.fixture
def world(tmp_path):
    """Three items: SKU1 and SKU2 at SITE1, and SKU1 at SITE2. The record has its reviews table and no review."""
    ctx = context(tmp_path, item(), item(sku="SKU2"), item(site="SITE2"))
    add_table(ctx.record.path)
    return SimpleNamespace(ctx=ctx, path=ctx.record.path, folder=tmp_path)


def opened(world, pairs, *, team=TEAM, hours=2, now=DEC_2026, client="test-client"):
    return open_review(world.path, world.ctx.audit, ROSTER, client=client, team=team, pairs=pairs, hours=hours,
                       person=PLANNER, now=now)


def closed(world, review_id, now):
    return close_review(world.path, world.ctx.audit, client="test-client", review_id=review_id, person=PLANNER, now=now)


def count(world, table):
    with sqlite3.connect(world.path) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def status_of(world, hold_id=1):
    with sqlite3.connect(world.path) as conn:
        return conn.execute("SELECT status FROM holds WHERE id = ?", (hold_id,)).fetchone()[0]


def label(decision, name="outside_review"):
    [found] = [one for one in decision.labels if one["name"] == name]
    return found


def hold_of(ctx, hold_id=1):
    with ctx.holds.locked(ctx.clock(), ctx.audit) as queue:
        return queue.get(hold_id)


# --- The rule -------------------------------------------------------------------------------------------------------


def test_a_change_outside_the_review_is_held(world):
    opened(world, [ITEM])
    decision, tool = propose(world.ctx, 101, "SKU2")
    assert decision.outcome is Outcome.HOLD and decision.hold_id == 1, decision.reason
    assert held_for(decision) == ["outside_review"] and tool.calls == []
    assert label(decision)["group"] == 19 and label(decision)["reason"] == OUTSIDE
    assert label(decision)["numbers"] == {"in_review": False, "open_reviews": [[1, [["SKU1", "SITE1"]]]]}
    assert decision.measures["in_review"] is False and decision.measures["open_reviews"] == [[1, [["SKU1", "SITE1"]]]]
    assert (count(world, "holds"), count(world, "changes")) == (1, 0)
    assert OUTSIDE in decision.reason and hold_of(world.ctx).labels == decision.labels


def test_the_same_small_change_runs_by_itself_inside_the_review(world):
    opened(world, [("SKU2", SITE)])
    decision, tool = propose(world.ctx, 101, "SKU2")
    assert decision.allowed, decision.reason
    assert [one["name"] for one in decision.labels] == ["small_value"] and len(tool.calls) == 1
    assert decision.measures["in_review"] is True
    assert (count(world, "holds"), count(world, "changes")) == (0, 1)


def _nothing(world):
    return DEC_2026


def _expired(world):
    opened(world, [ITEM], hours=2)
    return DEC_2026 + 2 * HOUR  # exactly expires_at


def _closed(world):
    opened(world, [ITEM])
    closed(world, 1, DEC_2026 + HOUR)
    return DEC_2026 + HOUR  # exactly closed_at


def _opened_later(world):
    opened(world, [ITEM], now=DEC_2026 + timedelta(minutes=1))  # an hour would now be a clock error, not a hold
    return DEC_2026


def _another_team(world):
    opened(world, [ITEM], team="team-b")
    return DEC_2026


def _another_client(world):
    opened(world, [ITEM], client="other-client")
    return DEC_2026


def _another_site(world):
    opened(world, [(SKU, "SITE2")])
    return DEC_2026


def _another_sku(world):
    opened(world, [("SKU2", SITE)])
    return DEC_2026


HELD_WHEN = {
    "no review is open": (_nothing, NO_REVIEW),
    "it expired": (_expired, NO_REVIEW),
    "it was closed": (_closed, NO_REVIEW),
    "it opens later": (_opened_later, NO_REVIEW),
    "it is another team's": (_another_team, NO_REVIEW),
    "it is another client's": (_another_client, NO_REVIEW),
    "the same SKU is at another site": (_another_site, OUTSIDE),
    "another SKU is at the same site": (_another_sku, OUTSIDE),
}


@pytest.mark.parametrize("setup, reason", list(HELD_WHEN.values()), ids=list(HELD_WHEN))
def test_a_change_to_the_item_is_held_when(world, setup, reason):
    world.ctx.clock.now = setup(world)
    decision, tool = propose(world.ctx, 101)
    assert decision.outcome is Outcome.HOLD and held_for(decision) == ["outside_review"], decision.reason
    assert label(decision)["reason"] == reason and tool.calls == []


def test_the_last_moment_before_the_review_expires_is_still_inside(world):
    opened(world, [ITEM], hours=2)
    world.ctx.clock.now = DEC_2026 + 2 * HOUR - MICRO
    decision, tool = propose(world.ctx, 101)
    assert decision.allowed and len(tool.calls) == 1, decision.reason


def test_two_open_reviews_of_one_team_count_together(world):
    opened(world, [ITEM])
    opened(world, [("SKU2", SITE)])
    assert propose(world.ctx, 101, "SKU1")[0].allowed and propose(world.ctx, 101, "SKU2")[0].allowed
    decision, tool = propose(world.ctx, 101, SKU, "SITE2")
    assert held_for(decision) == ["outside_review"] and tool.calls == []
    assert label(decision)["numbers"]["open_reviews"] == [[1, [["SKU1", "SITE1"]]], [2, [["SKU2", "SITE1"]]]]


def test_a_change_that_leaves_the_level_as_it_is_is_held_too(world):
    opened(world, [ITEM])
    decision, tool = propose(world.ctx, 100, "SKU2")  # the item's level is 100
    assert held_for(decision) == ["outside_review"] and tool.calls == []


def test_check_previews_the_same_verdict(world):
    opened(world, [ITEM])
    inside = check(MAPPING, "propose_policy_change", args(101), world.ctx)
    previewed = check(MAPPING, "propose_policy_change", args(101, "SKU2"), world.ctx)
    assert inside.allowed and previewed.outcome is Outcome.HOLD
    assert (count(world, "holds"), count(world, "changes")) == (0, 0)  # a preview reserves and holds nothing
    real, _ = propose(world.ctx, 101, "SKU2")
    assert (previewed.outcome, previewed.labels) == (real.outcome, real.labels)


# --- A record the guard cannot read ---------------------------------------------------------------------------------

BAD_ROW = ("INSERT INTO reviews (client, team, pairs, opened_at, expires_at, opened_by) VALUES "
           f"('test-client', '{TEAM}', '[[\"SECRETSKU\", 1]]', '2026-12-23T09:00:00+00:00', "
           f"'2026-12-23T10:00:00+00:00', '{PLANNER}')")
DAMAGE = {
    "an unreadable row": (BAD_ROW, "unreadable row"),
    "no table": ("DROP TABLE reviews", "add-table"),
    "never added": ("DROP TABLE reviews; DELETE FROM meta WHERE key = 'reviews_schema_version'", "add-table"),
    "another version": ("UPDATE meta SET value = '2' WHERE key = 'reviews_schema_version'", "version 1"),
}


def damaged(world, how):
    with sqlite3.connect(world.path) as conn:
        conn.executescript(DAMAGE[how][0])
    return DAMAGE[how][1]


@pytest.mark.parametrize("how", DAMAGE)
def test_a_record_that_cannot_be_read_blocks_every_change_and_sends_and_holds_nothing(world, how):
    opened(world, [ITEM])
    word = damaged(world, how)
    for sku in ("SKU1", "SKU2"):  # even the item in the review: the guard cannot tell what is covered
        decision, tool = propose(world.ctx, 101, sku)
        assert decision.outcome is Outcome.BLOCK and decision.hold_id is None and decision.labels is None
        assert "the reviews record cannot be read" in decision.reason and word in decision.reason
        assert "SECRETSKU" not in decision.reason and tool.calls == []
    assert (count(world, "holds"), count(world, "changes")) == (0, 0)
    seen = check(MAPPING, "propose_policy_change", args(101), world.ctx)
    assert seen.outcome is Outcome.BLOCK and word in seen.reason


@pytest.mark.parametrize("how", DAMAGE)
def test_reads_still_work_when_the_record_cannot_be_read(world, how):
    damaged(world, how)
    decision, _ = guarded_call(MAPPING, "get_policy", {"sku": SKU, "site": SITE}, FakeTool(), world.ctx)
    assert decision.allowed, decision.reason


def test_a_change_over_a_limit_is_blocked_and_not_held_with_no_review_open(world):
    decision, tool = propose(world.ctx, 10_000)
    assert decision.outcome is Outcome.BLOCK and decision.hold_id is None and tool.calls == []
    assert decision.labels is None and "reviews" not in decision.reason and "outside_review" not in decision.reason
    damaged(world, "no table")  # the limits come first: its reason stays the limit's
    assert "reviews" not in propose(world.ctx, 10_000)[0].reason
    assert (count(world, "holds"), count(world, "changes")) == (0, 0)


# --- Approved after the review closed ---------------------------------------------------------------------------------


def an_a_item(**more):
    """A raise of more than 10 units on it moves more than 100, so group 1 holds it."""
    return item(**{"daily": FLAT, "level": 10, "abc": "A", "cost": 10.0, **more})


def held_and_approved(tmp_path, made, value=21):
    """A raise of the A item, held while a review of SKU2 (made `outside`) or of SKU1 (made `inside`) is open. A
    person approves it after that review closed."""
    ctx = context(tmp_path, an_a_item(), item(daily=FLAT, level=10, abc="B", cost=1.0, sku="SKU2"))
    add_table(ctx.record.path)
    world = SimpleNamespace(ctx=ctx, path=ctx.record.path)
    opened(world, [(SKU, SITE) if made == "inside" else ("SKU2", SITE)])
    decision, tool = propose(ctx, value)
    assert decision.outcome is Outcome.HOLD and tool.calls == []
    assert ("outside_review" in held_for(decision)) is (made == "outside"), decision.reason
    ctx.clock.now = DEC_2026 + HOUR
    closed(world, 1, ctx.clock.now)
    approve(ctx.settings, ctx.holds, ctx.audit, decision.hold_id, PLANNER, ctx.clock())
    return world, decision.hold_id


def run_held(ctx, hold_id=1):
    tool = FakeTool()
    sent = hold_of(ctx, hold_id).args
    return run_approved(MAPPING, hold_id, "propose_policy_change", sent, tool, ctx)[0], tool


@pytest.mark.parametrize("made", ["outside", "inside"])
def test_a_hold_runs_after_its_review_closed_with_the_labels_it_was_made_with(tmp_path, made):
    world, hold_id = held_and_approved(tmp_path, made)
    ran, tool = run_held(world.ctx, hold_id)
    assert ran.allowed and len(tool.calls) == 1, ran.reason
    assert ("outside_review" in [one["name"] for one in ran.labels]) is (made == "outside")
    assert status_of(world, hold_id) == "done"


@pytest.mark.parametrize("made", ["outside", "inside"])
@pytest.mark.parametrize("changed, value, words", [
    ("limit", 80, ("above the cap of 45",)),
    ("label", 21, ("a new reason for a person", "demand_falling")),
])
def test_the_other_rules_still_apply_when_the_review_has_closed(tmp_path, made, changed, value, words):
    world, hold_id = held_and_approved(tmp_path, made, value)
    if changed == "limit":
        data = planning(an_a_item(daily=np.full(365, 5.0)))
    else:
        data = planning(an_a_item(older=FLAT[-182:] * 2))
    ran, tool = run_held(replace(world.ctx, data=data), hold_id)
    assert not ran.allowed and tool.calls == [] and "cancelled" in ran.reason, ran.reason
    assert all(word in ran.reason for word in words) and status_of(world, hold_id) == "cancelled"


@pytest.mark.parametrize("made", ["outside", "inside"])
@pytest.mark.parametrize("how", DAMAGE)
def test_a_record_that_cannot_be_read_at_run_time_runs_nothing_and_the_hold_stays_approved(tmp_path, made, how):
    world, hold_id = held_and_approved(tmp_path, made)
    word = damaged(world, how)
    ran, tool = run_held(world.ctx, hold_id)
    assert not ran.allowed and tool.calls == [], ran.reason
    assert "the reviews table" in ran.reason and word in ran.reason
    assert status_of(world, hold_id) == "approved" and count(world, "changes") == 0


# --- The queue ------------------------------------------------------------------------------------------------------


def test_outside_holds_count_towards_the_most_that_may_wait(tmp_path):
    outside = [item(sku=f"OUT{number}") for number in range(20)]
    ctx = context(tmp_path, *outside, an_a_item(sku="INA"), item(sku="INB"))
    add_table(ctx.record.path)
    world = SimpleNamespace(ctx=ctx, path=ctx.record.path)
    opened(world, [("INA", SITE), ("INB", SITE)])
    for one in outside:
        decision, tool = propose(ctx, 101, one.sku)
        assert held_for(decision) == ["outside_review"] and tool.calls == [], decision.reason
    assert count(world, "holds") == 20
    decision, tool = propose(ctx, 21, "INA")  # inside, and needs a person (group 1)
    assert decision.outcome is Outcome.BLOCK and decision.hold_id is None and tool.calls == []
    assert "max_waiting_holds: 20" in decision.reason and "INA" not in decision.reason and "INB" not in decision.reason
    again, tool = propose(ctx, 101, "INB")  # inside, and needs nobody
    assert again.allowed and len(tool.calls) == 1, again.reason
    assert count(world, "holds") == 20


def with_places(world, outside=5, **settings):
    """The same world with `outside` places for outside_review holds, and Quillmere's 20 in all unless told otherwise."""
    ctx = replace(world.ctx, settings=replace(world.ctx.settings, max_outside_review_holds=outside, **settings))
    return SimpleNamespace(ctx=ctx, path=world.path)


def outside_world(tmp_path, outside_items=7, inside_items=0):
    """Items OUT0... and INA0... (A items). No review is open until a test opens one, so OUT is outside by default."""
    ctx = context(tmp_path, *(item(sku=f"OUT{number}") for number in range(outside_items)),
                  *(an_a_item(sku=f"INA{number}") for number in range(inside_items)))
    add_table(ctx.record.path)
    return with_places(SimpleNamespace(ctx=ctx, path=ctx.record.path))


def fill_outside(world, count=5):
    for number in range(count):
        decision, tool = propose(world.ctx, 101, f"OUT{number}")
        assert held_for(decision) == ["outside_review"] and tool.calls == [], decision.reason


def test_the_sixth_outside_hold_is_blocked_and_not_queued(tmp_path):
    world = outside_world(tmp_path)
    fill_outside(world)
    decision, tool = propose(world.ctx, 101, "OUT5")
    assert decision.outcome is Outcome.BLOCK and decision.hold_id is None and tool.calls == []
    assert "max_outside_review_holds: 5" in decision.reason and "not queued" in decision.reason
    said = decision.reason.replace("max_outside_review_holds", "")  # the agent is told the setting, and nothing of a review
    assert "OUT" not in said and "review" not in said and "outside" not in said
    assert count(world, "holds") == 5 and count(world, "changes") == 0
    assert hold_of(world.ctx, 5).status == "pending"
    assert audit_lines(world.ctx)[-1]["outcome"] == "block" and "max_outside_review_holds: 5" in audit_lines(world.ctx)[-1]["reason"]


def test_a_review_that_covers_nothing_leaves_five_places_too(tmp_path):
    world = outside_world(tmp_path, inside_items=1)
    opened(world, [("INA0", SITE)])
    fill_outside(world)
    assert propose(world.ctx, 101, "OUT5")[0].outcome is Outcome.BLOCK


def test_an_identical_repeat_finds_its_own_hold_when_all_five_places_are_taken(tmp_path):
    world = outside_world(tmp_path)
    fill_outside(world)
    for number in (0, 4):
        decision, tool = propose(world.ctx, 101, f"OUT{number}")
        assert decision.outcome is Outcome.HOLD and decision.hold_id == number + 1 and tool.calls == []
    assert count(world, "holds") == 5


def test_a_change_inside_the_review_has_the_other_places_and_all_twenty_still_stop_it(tmp_path):
    world = outside_world(tmp_path, outside_items=6, inside_items=16)
    opened(world, [(f"INA{number}", SITE) for number in range(16)])
    fill_outside(world)
    for number in range(15):  # 20 in all
        decision, _ = propose(world.ctx, 21, f"INA{number}")
        assert decision.outcome is Outcome.HOLD and held_for(decision) == ["a_item_raise"], decision.reason
    assert count(world, "holds") == 20
    full, tool = propose(world.ctx, 21, "INA15")
    assert full.outcome is Outcome.BLOCK and "max_waiting_holds: 20" in full.reason and tool.calls == []
    assert "max_outside_review_holds" not in full.reason and count(world, "holds") == 20
    sixth, _ = propose(world.ctx, 101, "OUT5")  # and an outside one is blocked for whichever limit is reached
    assert sixth.outcome is Outcome.BLOCK and count(world, "holds") == 20


def test_an_outside_hold_that_was_answered_or_is_too_old_frees_its_place(tmp_path):
    world = outside_world(tmp_path, outside_items=8)
    fill_outside(world)
    assert approve(world.ctx.settings, world.ctx.holds, world.ctx.audit, 1, PLANNER, world.ctx.clock()).status == "approved"
    assert propose(world.ctx, 101, "OUT5")[0].outcome is Outcome.HOLD  # the approved one is not waiting for a person
    assert propose(world.ctx, 101, "OUT6")[0].outcome is Outcome.BLOCK
    world.ctx.clock.now += timedelta(hours=24)  # every pending hold is now too old to decide
    assert propose(world.ctx, 101, "OUT6")[0].outcome is Outcome.HOLD
    assert propose(world.ctx, 101, "OUT7")[0].outcome is Outcome.HOLD


def test_asking_again_with_a_new_reason_cancels_its_old_hold_and_is_not_blocked_by_its_place(tmp_path):
    world = outside_world(tmp_path)
    fill_outside(world)
    assert propose(world.ctx, 101, "OUT5")[0].outcome is Outcome.BLOCK
    falling = replace(world.ctx, data=planning(*(item(sku=f"OUT{number}", older=FLAT[-182:] * 2) for number in range(7))))
    again, tool = propose(falling, 101, "OUT0")  # the same call, now with demand_falling too
    assert again.outcome is Outcome.HOLD and again.hold_id == 6 and tool.calls == [], again.reason
    assert "outside_review" in held_for(again) and "demand_falling" in held_for(again)
    assert "hold #1 is cancelled" in again.reason and "replaces it" in again.reason
    assert [hold_of(world.ctx, number).status for number in range(1, 7)] == ["cancelled"] + ["pending"] * 5
    assert propose(falling, 101, "OUT5")[0].outcome is Outcome.BLOCK  # still five


def test_a_hold_made_inside_a_review_loses_its_place_when_asked_again_outside_with_all_five_taken(tmp_path):
    world = outside_world(tmp_path, inside_items=1)
    review = opened(world, [("INA0", SITE)])
    assert held_for(propose(world.ctx, 21, "INA0")[0]) == ["a_item_raise"]
    fill_outside(world)
    closed(world, review.id, DEC_2026)
    again, tool = propose(world.ctx, 21, "INA0")
    assert again.outcome is Outcome.BLOCK and tool.calls == [] and "max_outside_review_holds: 5" in again.reason
    assert "hold #1 is cancelled" in again.reason and hold_of(world.ctx, 1).status == "cancelled"
    assert count(world, "holds") == 6 and count(world, "changes") == 0


def test_holds_for_another_agent_and_labels_that_are_not_outside_review_do_not_count(tmp_path):
    world = outside_world(tmp_path)
    fill_outside(world)
    label = {"name": "outside_review", "group": 19, "outcome": "hold", "reason": "r", "numbers": {}}
    request = HoldRequest(client="test-client", agent="another-agent", tool="t", args={"n": 0}, effect="change",
                          action="ChangeSafetyStock", params={}, resolved={}, labels=[label])
    with world.ctx.holds.locked(world.ctx.clock(), world.ctx.audit) as queue:
        assert queue.waiting_outside_review("test-client", "another-agent") == 0
        assert queue.find_or_add(request, 24, 20, 5)[1] is True
        assert queue.waiting_outside_review("test-client", MAPPING.agent) == 5
        other = replace(request, args={"n": 1}, labels=[{**label, "name": "a_item_raise"}])
        assert queue.find_or_add(other, 24, 20, 1)[1] is True  # not an outside_review hold, so the one place is not its
        auto = replace(request, args={"n": 2}, labels=[{**label, "outcome": "auto"}])
        assert queue.find_or_add(auto, 24, 20, 1)[1] is True


# --- Closing at the same moment -------------------------------------------------------------------------------------


def test_a_review_cannot_close_while_a_change_is_judged_so_the_change_comes_first(world, monkeypatch):
    opened(world, [ITEM])
    real, probes = guard.guard.reviews_open_at, []

    def reads_then_tries_to_close(conn, client, team, at):
        found = real(conn, client, team, at)
        other = sqlite3.connect(f"file:{world.path}?mode=rw", uri=True, timeout=0.05)
        try:
            other.execute("BEGIN IMMEDIATE")  # what closing a review starts with
            probes.append("it could start")
        except sqlite3.OperationalError as err:
            probes.append(str(err))
        finally:
            other.close()
        return found

    monkeypatch.setattr(guard.guard, "reviews_open_at", reads_then_tries_to_close)
    decision, tool = propose(world.ctx, 101)
    assert probes == ["database is locked"]
    assert decision.allowed and len(tool.calls) == 1, decision.reason  # the close came after the change
    monkeypatch.undo()
    assert closed(world, 1, DEC_2026)[1] is True
    assert held_for(propose(world.ctx, 101, "SKU2")[0]) == ["outside_review"]


def test_a_review_closed_first_holds_the_change_made_at_the_same_moment(world):
    opened(world, [ITEM])
    closed(world, 1, DEC_2026)
    decision, tool = propose(world.ctx, 101)
    assert held_for(decision) == ["outside_review"] and label(decision)["reason"] == NO_REVIEW and tool.calls == []


def test_a_change_that_got_the_lock_before_the_close_is_not_asked_after_the_close(world, monkeypatch):
    opened(world, [ITEM])
    real, ran = guard.reviews.transaction, []

    @contextmanager
    def another_caller_first(path):
        monkeypatch.setattr(guard.reviews, "transaction", real)
        world.ctx.clock.now = DEC_2026 + HOUR + MICRO
        ran.append(propose(world.ctx, 101))  # it gets the write lock, and the clock moves on, while close waits
        with real(path) as conn:
            yield conn

    monkeypatch.setattr(guard.reviews, "transaction", another_caller_first)
    review, _ = closed(world, 1, world.ctx.clock)
    [(decision, tool)] = ran
    assert decision.allowed and len(tool.calls) == 1, decision.reason
    assert review.closed_at >= DEC_2026 + HOUR + MICRO, "the close was written with a time from before it had the lock"


def test_a_closed_review_stays_closed_when_the_clock_steps_back(world):
    opened(world, [ITEM])
    closed(world, 1, DEC_2026 + HOUR)
    world.ctx.clock.now = DEC_2026 + HOUR - MICRO
    decision, tool = propose(world.ctx, 101)
    assert held_for(decision) == ["outside_review"] and label(decision)["reason"] == NO_REVIEW and tool.calls == []


# --- What the approver sees -----------------------------------------------------------------------------------------


def whole(lines):
    """The lines as one text, with the line breaks the command adds inside a long line taken out."""
    return re.sub(r"\n  \+ ", "", "\n".join(lines))


def test_the_approver_is_told_no_review_was_open(world):
    propose(world.ctx, 101)
    text = whole(details(hold_of(world.ctx), world.ctx.clock()))
    assert "Outside the review:" in text
    assert "outside the review: no review was open for this team when it was asked" in text
    assert "Label: outside_review (hold): no review is open for this team" in text


def test_the_approver_is_told_what_each_open_review_covers_and_odd_characters_are_escaped(tmp_path):
    odd = "SKU\x1b[2J\u202e9"
    ctx = context(tmp_path, item())
    add_table(ctx.record.path)
    world = SimpleNamespace(ctx=ctx, path=ctx.record.path)
    opened(world, [(odd, SITE), (SKU, "SITE9")])
    opened(world, [("SKU7", SITE)])
    decision, _ = propose(ctx, 101)
    assert held_for(decision) == ["outside_review"]
    lines = details(hold_of(ctx), ctx.clock())
    text = whole(lines)
    assert "this item and site are outside the review; the open reviews cover: review #1 covers " in text
    assert "SKU7 at SITE1" in text and "review #2 covers" in text
    assert "SKU\\u001b[2J\\u202e9 at SITE1" in text
    assert not any(character in "\n".join(lines) for character in ("\x1b", "\u202e"))


# --- Through the proxy, with the real Quillmere mapping -----------------------------------------------------------------


def test_through_the_proxy_the_reply_says_held_and_names_no_reviewed_item(tmp_path):
    with open_world(tmp_path, items=[{}, {"sku": "SKU2"}]) as made:
        ctx = made.ctx
        add_table(ctx.record.path)
        open_review(ctx.record.path, ctx.audit, ROSTER, client=ctx.settings.client, team=REVIEW_MAPPING.team,
                    pairs=[(SKU, SITE)], hours=2, person=PLANNER, now=made.clock())
        made.read_demand("SKU2")
        reply = made.change(101, "SKU2")
        assert proxy_helpers.status(reply) == "held" and made.sent() == []
        text = proxy_helpers.result_text(reply)
        assert text.startswith("NOT DONE. Held as hold #1.") and "SKU1" not in text and "SITE1" not in text
        assert "review" not in text.lower() and "SKU1" not in str(reply.meta)
        assert "outside_review" in [one["name"] for one in made.lines()[-1]["labels"]]
        made.read_demand()
        assert proxy_helpers.status(made.change(101)) == "allowed" and len(made.sent()) == 1  # the reviewed item


# --- A guard started with a record it cannot read ---------------------------------------------------------------------


def test_the_proxy_starts_and_says_once_that_every_change_is_blocked_when_the_table_is_missing(tmp_path, capsys):
    data, client, _ = proxy_helpers.process_files(tmp_path)
    settings = load_settings(client)
    create_stores(settings)
    capsys.readouterr()
    open_context(settings, data)
    assert capsys.readouterr().err == ""
    with sqlite3.connect(settings.record_path) as conn:
        conn.executescript("DROP TABLE reviews; DELETE FROM meta WHERE key = 'reviews_schema_version'")
    open_context(settings, data)
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "every safety stock change will be blocked" in err and "add-table" in err


# --- It cannot be forgotten -------------------------------------------------------------------------------------------


def test_the_review_facts_have_no_default():
    for function, names in ((measure, ("in_review", "open_reviews")), (assess, ("conn",))):
        for name in names:
            assert inspect.signature(function).parameters[name].default is inspect.Parameter.empty, name


# --- After an outside read: 24 hours, or until the review of the read has closed, whichever is later ------------------
#
# The hours alone give that, because a review lasts at most 24 hours (`documents.outside_hold_hours` may not be fewer).

READ_AT = DEC_2026 + HOUR


@pytest.fixture
def read_world(world):
    """The same record and items as `world`, for a client whose documents list has outside ones."""
    ctx = context(world.folder, item(), item(sku="SKU2"), documents=OUTSIDE_LIST, clock=Clock(READ_AT))
    return SimpleNamespace(ctx=ctx, path=ctx.record.path, folder=world.folder)


def read_in_a_review(world, how: str) -> None:
    """The team's agent reads an outside document at READ_AT, in a review that then closes, or runs out, or in none."""
    if how != "none":
        opened(world, [ITEM, ("SKU2", SITE)], hours=24, now=DEC_2026)
    world.ctx.clock.now = READ_AT
    assert read_document(world.ctx)[1] == OUTSIDE_TEXT
    if how == "closed":
        closed(world, 1, READ_AT + HOUR)


def ask_at(world, moment, value=101, sku="SKU1"):
    world.ctx.clock.now = moment
    return propose(world.ctx, value, sku)


ENDINGS = ["closed", "expired", "none"]


@pytest.mark.parametrize("how", ENDINGS)
def test_a_change_asked_23_hours_59_after_the_read_is_held_for_it(read_world, how):
    read_in_a_review(read_world, how)
    decision, tool = ask_at(read_world, READ_AT + 24 * HOUR - timedelta(minutes=1))
    assert decision.outcome is Outcome.HOLD and "outside_document_read" in held_for(decision), decision.reason
    assert tool.calls == []


@pytest.mark.parametrize("how", ENDINGS)
def test_a_new_review_opened_at_once_does_not_end_the_hold(read_world, how):
    read_in_a_review(read_world, how)
    opened(read_world, [ITEM, ("SKU2", SITE)], hours=24, now=READ_AT + 2 * HOUR + MICRO)
    decision, tool = ask_at(read_world, READ_AT + 24 * HOUR - timedelta(minutes=1))
    assert held_for(decision) == ["outside_document_read"], decision.reason  # the item is in a review; only the read holds
    assert tool.calls == []


@pytest.mark.parametrize("how", ENDINGS)
def test_a_new_review_covering_the_item_lets_the_change_run_24_hours_1_after_the_read(read_world, how):
    read_in_a_review(read_world, how)
    opened(read_world, [ITEM], hours=2, now=READ_AT + 24 * HOUR)
    decision, tool = ask_at(read_world, READ_AT + 24 * HOUR + timedelta(minutes=1))
    assert decision.allowed and "outside_document_read" not in [one["name"] for one in decision.labels], decision.reason
    assert len(tool.calls) == 1


@pytest.mark.parametrize("how", ENDINGS)
def test_without_a_newer_review_a_change_asked_24_hours_1_after_the_read_is_held_for_that(read_world, how):
    read_in_a_review(read_world, how)
    decision, tool = ask_at(read_world, READ_AT + 24 * HOUR + timedelta(minutes=1))
    assert held_for(decision) == ["outside_review"], decision.reason
    assert tool.calls == []


def test_a_read_made_the_moment_before_a_full_length_review_ends_holds_past_its_end(read_world):
    opened(read_world, [ITEM], hours=24, now=DEC_2026)
    read_world.ctx.clock.now = DEC_2026 + 24 * HOUR - MICRO
    assert read_document(read_world.ctx)[1] == OUTSIDE_TEXT
    opened(read_world, [ITEM], hours=2, now=DEC_2026 + 24 * HOUR)
    decision, _ = ask_at(read_world, DEC_2026 + 48 * HOUR - HOUR)
    assert "outside_document_read" in held_for(decision), decision.reason


@pytest.mark.parametrize("how", ENDINGS)
def test_the_read_made_at_the_moment_a_review_opens_is_held_to_the_end_of_that_review(read_world, how):
    read_world.ctx.clock.now = DEC_2026
    assert read_document(read_world.ctx)[1] == OUTSIDE_TEXT
    if how != "none":
        opened(read_world, [ITEM], hours=24, now=DEC_2026)
    decision, _ = ask_at(read_world, DEC_2026 + 24 * HOUR)  # the review ends here, and the read's 24 hours too
    assert "outside_document_read" in held_for(decision), decision.reason
