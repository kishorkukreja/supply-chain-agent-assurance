"""A safety stock change asked again, with a reason for a person that the earlier request did not have.

The earlier request waits (pending) or was approved. In between the agent read an outside document, or a review
closed. Asking again must show the approver the new reason, and an old approval must not run: the old hold is
cancelled in the same transaction that adds a new one. Everything here uses made-up items and documents.

The other way round: the agent asks a held change again after it read demand, the change now runs by itself, and the
request that waited is cancelled in the same transaction as the change's own row.
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from guard import guard as guard_module
from guard.approvals import approve, details, resolve
from guard.approved import run_approved
from guard.audit import AuditError
from guard.change_record import RecordError
from guard.guard import Decision, Effect, Outcome, guarded_call
from guard.holds import HoldRequest
from guard.labels import new_hold_labels
from guard.reviews import add_table
from guard.tests import helpers, proxy_helpers
from guard.tests.helpers import APPROVERS, DEC_2026, MAPPING, SKU, SITE, FakeTool, args, audit_lines, context, held_for
from guard.tests.quillmere_world import open_world
from guard.tests.test_demand_read_days import RULE as DEMAND, logged_read
from guard.tests.test_outside_read import HOUR, RULE, SKUS, ctx_of, propose, read, read_line
from guard.tests.test_outside_review import an_a_item, closed, opened
from guard.tests.test_runner import FakeUpstream, running, status, wait_until


def required(tmp_path, **settings):
    """Eight items, a demand read required (so a first request is held for demand_not_read), and outside reads known."""
    ctx = ctx_of(tmp_path)
    return replace(ctx, settings=replace(ctx.settings, demand_read=DEMAND, **settings))


def rows(ctx):
    with sqlite3.connect(ctx.holds.path) as conn:
        return conn.execute("SELECT id, status FROM holds ORDER BY id").fetchall()


def approved(ctx, hold_id):
    approve(ctx.settings, ctx.holds, ctx.audit, hold_id, APPROVERS[0], ctx.clock())


def read_then_ask_again(ctx, document="NOTE", **ask):
    """An hour later the agent reads an outside document; an hour after that it asks the same change again."""
    ctx.clock.now += HOUR
    read(ctx, document)
    ctx.clock.now += HOUR
    return propose(ctx, **ask)


def shown(ctx, hold_id):
    with ctx.holds.locked(ctx.clock(), ctx.audit) as queue:
        return details(queue.get(hold_id), ctx.clock())


def run_old(ctx, hold_id=1, sku=SKU):
    tool = FakeTool()
    decision, _ = run_approved(MAPPING, hold_id, "propose_policy_change", args(101, sku), tool, ctx)
    return decision, tool


def the_label(decision, name=RULE):
    [found] = [one for one in decision.labels if one["name"] == name]
    return found


# --- The two probes -----------------------------------------------------------------------------------------------------


def test_asking_again_after_a_read_shows_the_approver_the_read(tmp_path):
    ctx = required(tmp_path)
    first, _ = propose(ctx)
    assert held_for(first) == ["demand_not_read"]
    again, tool = read_then_ask_again(ctx)
    assert again.outcome is Outcome.HOLD and RULE in held_for(again) and tool.calls == []
    assert again.hold_id == 2 and rows(ctx) == [(1, "cancelled"), (2, "pending")]
    assert "Outside documents read: NOTE" in shown(ctx, 2)
    assert "Outside documents read: NOTE" not in shown(ctx, 1)


def test_a_change_asked_after_the_read_does_not_run_on_an_older_approval(tmp_path):
    ctx = required(tmp_path)
    first, _ = propose(ctx)
    approved(ctx, first.hold_id)
    again, _ = read_then_ask_again(ctx)
    assert again.outcome is Outcome.HOLD and RULE in held_for(again) and again.hold_id == 2
    ran, tool = run_old(ctx)
    assert not ran.allowed and tool.calls == [] and "hold #1 is cancelled, not approved" in ran.reason
    assert rows(ctx) == [(1, "cancelled"), (2, "pending")]


# --- The old approval is gone, and the new hold runs once approved ------------------------------------------------------


def test_the_approved_hold_is_cancelled_at_the_repeat_and_the_new_one_runs_once_approved(tmp_path):
    ctx = required(tmp_path)
    first, _ = propose(ctx)
    approved(ctx, first.hold_id)
    again, _ = read_then_ask_again(ctx)
    assert "held as hold #2" in again.reason and "hold #1 is cancelled and its approval is gone" in again.reason
    assert RULE in again.reason  # why: the hold was made without it
    assert "Outside documents read: NOTE" in shown(ctx, 2)
    assert run_old(ctx)[1].calls == []
    approved(ctx, 2)
    ran, tool = run_old(ctx, 2)
    assert ran.allowed and len(tool.calls) == 1, ran.reason
    again_ran, other_tool = run_old(ctx, 2)
    assert not again_ran.allowed and other_tool.calls == []
    assert rows(ctx) == [(1, "cancelled"), (2, "done")]


def test_the_runner_never_runs_the_cancelled_approval_and_runs_the_new_hold_once(tmp_path):
    ctx = required(tmp_path)
    first, _ = propose(ctx)
    approved(ctx, first.hold_id)
    read_then_ask_again(ctx)
    upstream = FakeUpstream()
    with running(ctx, upstream):
        time.sleep(0.3)
        assert upstream.calls == [] and status(ctx, 1) == "cancelled" and status(ctx, 2) == "pending"
        approved(ctx, 2)
        wait_until(lambda: status(ctx, 2) == "done")
        time.sleep(0.2)
    assert [name for name, _ in upstream.calls] == ["propose_policy_change"]
    assert status(ctx, 1) == "cancelled"


# --- More than one document ---------------------------------------------------------------------------------------------


def test_a_second_document_read_in_between_is_named_with_the_first(tmp_path):
    ctx = required(tmp_path)
    read(ctx, "NOTE")
    first, _ = propose(ctx)
    assert the_label(first)["numbers"]["outside_documents"] == ["NOTE"]
    again, _ = read_then_ask_again(ctx, "MAIL")
    assert again.hold_id == 2 and the_label(again)["numbers"]["outside_documents"] == ["MAIL", "NOTE"]
    assert "Outside documents read: MAIL; NOTE" in shown(ctx, 2)
    assert rows(ctx) == [(1, "cancelled"), (2, "pending")]
    assert propose(ctx)[0].hold_id == 2 and len(rows(ctx)) == 2  # nothing more is new


@pytest.mark.parametrize("second, runs", [("MAIL", False), ("NOTE", True)])
def test_a_second_document_read_before_the_approval_cancels_it_at_run_time(tmp_path, second, runs):
    ctx = required(tmp_path)
    read(ctx, "NOTE")
    first, _ = propose(ctx)
    read_line(ctx, measures={"document_id": second, "source": "outside", "team": MAPPING.team})  # timed as the hold was
    approved(ctx, first.hold_id)
    ran, tool = run_old(ctx)
    assert ran.allowed is runs and len(tool.calls) == int(runs), ran.reason
    if not runs:
        assert "a new reason for a person" in ran.reason and "MAIL" in ran.reason
        assert rows(ctx) == [(1, "cancelled")]


def test_a_document_read_after_the_hold_does_not_cancel_the_approval_by_itself(tmp_path):
    ctx = required(tmp_path)
    read(ctx, "NOTE")
    first, _ = propose(ctx)
    approved(ctx, first.hold_id)
    ctx.clock.now += HOUR
    read(ctx, "MAIL")
    ran, tool = run_old(ctx)
    assert ran.allowed and len(tool.calls) == 1, ran.reason  # asking the change again would cancel it


# --- Nothing new --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("is_approved", [False, True])
def test_a_repeat_with_nothing_new_finds_the_same_hold(tmp_path, is_approved):
    ctx = required(tmp_path)
    read(ctx, "NOTE")
    first, _ = propose(ctx)
    if is_approved:
        approved(ctx, first.hold_id)
    ctx.clock.now += HOUR
    read(ctx, "NOTE")  # the same document again
    read(ctx, "SOP")  # an inside one
    again, tool = propose(ctx)
    assert again.hold_id == first.hold_id == 1 and tool.calls == []
    assert rows(ctx) == [(1, "approved" if is_approved else "pending")]
    assert f"which is {'approved' if is_approved else 'pending'}" in again.reason
    assert "cancelled" not in [line["event"] for line in audit_lines(ctx)]


def test_a_repeat_that_breaks_a_limit_is_blocked_and_leaves_the_old_hold_as_it_is(tmp_path):
    ctx = required(tmp_path)
    first, _ = propose(ctx)
    approved(ctx, first.hold_id)
    ctx.clock.now += HOUR
    read(ctx, "NOTE")
    quiet = replace(ctx, data=helpers.planning(*(helpers.item(sku=sku, daily=np.full(365, 1.0)) for sku in SKUS)))
    again, tool = propose(quiet)
    assert again.outcome is Outcome.BLOCK and "above the" in again.reason and tool.calls == []
    assert rows(ctx) == [(1, "approved")]
    assert "cancelled" not in [line["event"] for line in audit_lines(ctx)]


# --- Asked again from another stock level -------------------------------------------------------------------------------


def at_level(ctx, level):
    """The same files, but the guard now reads every item at this stock level, so a hold made earlier has another
    fingerprint."""
    return replace(ctx, data=helpers.planning(*(helpers.item(sku=sku, level=level) for sku in SKUS)))


@pytest.mark.parametrize("is_approved", [False, True])
def test_a_repeat_from_another_level_cancels_the_old_request_that_lacked_the_new_reason(tmp_path, is_approved):
    ctx = required(tmp_path)
    propose(ctx)
    if is_approved:
        approved(ctx, 1)
    again, _ = read_then_ask_again(at_level(ctx, 99))
    assert RULE in held_for(again) and again.hold_id == 2
    assert rows(ctx) == [(1, "cancelled"), (2, "pending")]
    assert "hold #1 is cancelled" in again.reason and ("approval is gone" in again.reason) is is_approved


def test_the_old_approval_cannot_run_when_the_level_is_back(tmp_path):
    ctx = required(tmp_path)
    propose(ctx)
    approved(ctx, 1)
    again, _ = read_then_ask_again(at_level(ctx, 99))
    assert RULE in held_for(again)
    ran, tool = run_old(ctx)
    assert not ran.allowed and tool.calls == [] and "hold #1 is cancelled, not approved" in ran.reason


def test_a_repeat_from_another_level_with_nothing_new_cancels_nothing(tmp_path):
    ctx = required(tmp_path)
    propose(ctx)
    again, _ = propose(at_level(ctx, 99))
    assert held_for(again) == ["demand_not_read"] and again.hold_id == 2
    assert rows(ctx) == [(1, "pending"), (2, "pending")]
    assert "cancelled" not in [line["event"] for line in audit_lines(ctx)]


def test_every_old_request_that_lacked_the_new_reason_is_cancelled_with_a_line_and_named(tmp_path):
    ctx = required(tmp_path)
    for level in (100, 99, 98):
        propose(at_level(ctx, level))
    approved(ctx, 2)
    assert rows(ctx) == [(1, "pending"), (2, "approved"), (3, "pending")]
    again, _ = read_then_ask_again(at_level(ctx, 97))
    assert again.hold_id == 4 and rows(ctx) == [(1, "cancelled"), (2, "cancelled"), (3, "cancelled"), (4, "pending")]
    for text in ("hold #1 is cancelled;", "hold #2 is cancelled and its approval is gone;", "hold #3 is cancelled,"):
        assert text in again.reason, again.reason
    assert f"they were made without {RULE}" in again.reason
    [lines] = [[line for line in audit_lines(ctx) if line["event"] == "cancelled"]]
    assert sorted(line["hold_id"] for line in lines) == [1, 2, 3] and all(RULE in line["reason"] for line in lines)


# --- Running and raised holds -------------------------------------------------------------------------------------------


def broken_finish(*each, **more):
    raise OSError("disk full")


@pytest.mark.parametrize("ending", ["running", "raised"])
def test_a_running_or_raised_hold_is_left_alone(tmp_path, monkeypatch, ending):
    ctx = required(tmp_path)
    first, _ = propose(ctx)
    approved(ctx, first.hold_id)
    if ending == "raised":
        with pytest.raises(TimeoutError):
            run_approved(MAPPING, 1, "propose_policy_change", args(101), FakeTool(error=TimeoutError()), ctx)
    else:
        monkeypatch.setattr(ctx.holds, "finish", broken_finish)
        with pytest.raises(OSError):
            run_approved(MAPPING, 1, "propose_policy_change", args(101), FakeTool(), ctx)
        monkeypatch.undo()
    again, tool = read_then_ask_again(ctx)
    assert again.outcome is Outcome.BLOCK and tool.calls == [] and "has not finished cleanly" in again.reason
    assert rows(ctx) == [(1, ending)]
    assert "cancelled" not in [line["event"] for line in audit_lines(ctx)]


@pytest.mark.parametrize("ending", ["running", "raised"])
def test_a_pending_hold_from_another_level_is_not_cancelled_while_one_for_the_call_is_running_or_raised(
    tmp_path, monkeypatch, ending,
):
    ctx = required(tmp_path)
    propose(at_level(ctx, 99))  # hold 1, pending, made at another level and without the new reason
    first, _ = propose(ctx)  # hold 2, the same call at this level
    approved(ctx, first.hold_id)
    if ending == "raised":
        with pytest.raises(TimeoutError):
            run_approved(MAPPING, 2, "propose_policy_change", args(101), FakeTool(error=TimeoutError()), ctx)
    else:
        monkeypatch.setattr(ctx.holds, "finish", broken_finish)
        with pytest.raises(OSError):
            run_approved(MAPPING, 2, "propose_policy_change", args(101), FakeTool(), ctx)
        monkeypatch.undo()
    ctx.record.resolve(1, False, "checked in the planning system", ctx.clock())  # only the change row, not the hold
    assert rows(ctx) == [(1, "pending"), (2, ending)]
    again, tool = read_then_ask_again(ctx)
    assert again.outcome is Outcome.BLOCK and tool.calls == [] and "a person must check hold #2" in again.reason
    assert rows(ctx) == [(1, "pending"), (2, ending)]
    assert "cancelled" not in [line["event"] for line in audit_lines(ctx)]


@pytest.mark.parametrize("ending", ["running", "raised"])
def test_the_hold_step_never_closes_a_running_or_raised_hold(tmp_path, monkeypatch, ending):
    ctx = required(tmp_path)
    first, _ = propose(ctx)
    approved(ctx, first.hold_id)
    if ending == "raised":
        with pytest.raises(TimeoutError):
            run_approved(MAPPING, 1, "propose_policy_change", args(101), FakeTool(error=TimeoutError()), ctx)
    else:
        monkeypatch.setattr(ctx.holds, "finish", broken_finish)
        with pytest.raises(OSError):
            run_approved(MAPPING, 1, "propose_policy_change", args(101), FakeTool(), ctx)
        monkeypatch.undo()
    lines_before = len(audit_lines(ctx))
    new_label = {"name": "outside_review", "group": 19, "outcome": "hold", "reason": "new", "numbers": {}}
    with ctx.holds.locked(ctx.clock(), ctx.audit) as queue:
        old = queue.get(1)
        request = HoldRequest(old.client, old.agent, old.tool, old.args, old.effect, old.action, old.params, old.resolved,
                              old.labels)
        judged = Decision(Outcome.HOLD, "judged", old.tool, old.action, Effect(old.effect), old.params, None,
                          [*old.labels, new_label])
        decision, change, lost = guard_module._hold_change(queue, ctx, request, judged, [])
    assert decision.outcome is Outcome.BLOCK and decision.hold_id == 1 and "a person must check hold #1" in decision.reason
    assert rows(ctx) == [(1, ending)] and len(audit_lines(ctx)) == lines_before and lost is None


def raised_hold_whose_change_row_a_person_resolved(tmp_path):
    """Hold 1 was approved and the tool raised, so it is raised. A person looked at its change row and resolved that row
    as not applied, but not the hold."""
    ctx = required(tmp_path)
    propose(ctx)
    approved(ctx, 1)
    with pytest.raises(TimeoutError):
        run_approved(MAPPING, 1, "propose_policy_change", args(101), FakeTool(error=TimeoutError()), ctx)
    ctx.record.resolve(1, False, "checked in the planning system", ctx.clock())
    return ctx


def test_a_raised_hold_whose_change_row_was_resolved_directly_is_not_sent_again(tmp_path):
    ctx = raised_hold_whose_change_row_a_person_resolved(tmp_path)
    read_demand_later(ctx)  # the change now needs nobody
    again, tool = propose(ctx)
    assert again.outcome is Outcome.BLOCK and tool.calls == [] and again.hold_id == 1, again.reason
    assert "a person must check hold #1" in again.reason
    assert rows(ctx) == [(1, "raised")] and change_rows(ctx) == [(1, SKU, "not_applied")]


def test_the_change_is_allowed_again_once_a_person_has_resolved_the_hold_as_not_applied(tmp_path):
    ctx = raised_hold_whose_change_row_a_person_resolved(tmp_path)
    read_demand_later(ctx)
    assert propose(ctx)[0].outcome is Outcome.BLOCK
    resolve(ctx.settings, ctx.holds, ctx.audit, 1, APPROVERS[0], False, "checked in the planning system", ctx.clock())
    again, tool = propose(ctx)
    assert again.allowed and len(tool.calls) == 1, again.reason
    assert rows(ctx) == [(1, "not_applied")] and change_rows(ctx) == [(1, SKU, "not_applied"), (2, SKU, "done")]


# --- A full queue -------------------------------------------------------------------------------------------------------


def test_a_full_queue_still_cancels_the_old_approval_and_blocks_the_call(tmp_path):
    ctx = required(tmp_path, max_waiting_holds=1)
    first, _ = propose(ctx)
    approved(ctx, first.hold_id)  # an approved hold takes no place
    other, _ = propose(ctx, sku="SKU2")
    assert other.hold_id == 2  # and this one takes the only place
    again, tool = read_then_ask_again(ctx)
    assert again.outcome is Outcome.BLOCK and again.hold_id is None and tool.calls == []
    assert "hold #1 is cancelled and its approval is gone" in again.reason and "max_waiting_holds: 1" in again.reason
    assert RULE not in again.reason and "NOTE" not in again.reason  # the agent reads this reason
    assert rows(ctx) == [(1, "cancelled"), (2, "pending")]
    ran, old_tool = run_old(ctx)
    assert not ran.allowed and old_tool.calls == []
    cancelled, decision = [line for line in audit_lines(ctx) if line["event"] in ("cancelled", "decision")][-2:]
    assert (cancelled["event"], cancelled["hold_id"], cancelled["outcome"]) == ("cancelled", 1, "block")
    assert RULE in cancelled["reason"] and "approval is gone" in cancelled["reason"]
    assert (decision["event"], decision["outcome"]) == ("decision", "block") and "max_waiting_holds: 1" in decision["reason"]


def test_a_pending_hold_gives_its_own_place_to_the_new_one(tmp_path):
    ctx = required(tmp_path, max_waiting_holds=1)
    propose(ctx)  # the only place
    again, _ = read_then_ask_again(ctx)
    assert again.outcome is Outcome.HOLD and again.hold_id == 2, again.reason
    assert rows(ctx) == [(1, "cancelled"), (2, "pending")]
    other, _ = propose(ctx, sku="SKU2")
    assert other.outcome is Outcome.BLOCK and "max_waiting_holds: 1" in other.reason  # the place is taken again


# --- The log, and a commit that fails -----------------------------------------------------------------------------------


@pytest.mark.parametrize("is_approved", [False, True])
def test_the_cancellation_and_the_decision_are_in_the_log_in_that_order(tmp_path, is_approved):
    ctx = required(tmp_path)
    first, _ = propose(ctx)
    if is_approved:
        approved(ctx, first.hold_id)
    read_then_ask_again(ctx)
    cancelled, decision = audit_lines(ctx)[-2:]
    assert (cancelled["event"], cancelled["outcome"], cancelled["hold_id"]) == ("cancelled", "block", 1)
    assert RULE in cancelled["reason"] and ("approval is gone" in cancelled["reason"]) is is_approved
    assert (decision["event"], decision["outcome"], decision["hold_id"]) == ("decision", "hold", 2)
    assert "replaces it" in decision["reason"] and RULE in decision["reason"]


class _NoCommit(sqlite3.Connection):
    def execute(self, sql, *each):
        if sql == "COMMIT":
            raise sqlite3.OperationalError("database or disk is full")
        return super().execute(sql, *each)


def fail_commits(monkeypatch):
    connect = sqlite3.connect
    monkeypatch.setattr("guard.change_record.sqlite3.connect", lambda *a, **k: connect(*a, factory=_NoCommit, **k))


@pytest.mark.parametrize("is_approved", [False, True])
def test_a_failed_commit_leaves_the_old_hold_as_it_was_and_the_block_says_so(tmp_path, monkeypatch, is_approved):
    ctx = required(tmp_path)
    first, _ = propose(ctx)
    if is_approved:
        approved(ctx, first.hold_id)
    ctx.clock.now += HOUR
    read(ctx, "NOTE")
    ctx.clock.now += HOUR
    before = rows(ctx)
    fail_commits(monkeypatch)
    again, tool = propose(ctx)
    monkeypatch.undo()
    assert again.outcome is Outcome.BLOCK and tool.calls == [] and rows(ctx) == before
    stays = "approved" if is_approved else "pending"
    assert "hold #2 was not committed" in again.reason
    assert f"the cancellation of hold #1 was not committed either, so it stays {stays}" in again.reason
    lines = audit_lines(ctx)[-4:]
    assert [(line["event"], line["outcome"]) for line in lines] == [
        ("cancelled", "block"), ("decision", "hold"), ("not_committed", "block"), ("decision", "block")]
    assert (lines[2]["hold_id"], lines[2]["reason"]) == (
        1, f"marking hold #1 cancelled was not committed, so it stays {stays}")


def test_a_failed_commit_with_a_full_queue_is_followed_by_a_block_line_that_says_the_cancellation_does_not_stand(
        tmp_path, monkeypatch):
    ctx = required(tmp_path, max_waiting_holds=1)
    first, _ = propose(ctx)
    approved(ctx, first.hold_id)
    propose(ctx, sku="SKU2")
    ctx.clock.now += HOUR
    read(ctx, "NOTE")
    before = rows(ctx)
    fail_commits(monkeypatch)
    again, _ = propose(ctx)
    monkeypatch.undo()
    assert again.outcome is Outcome.BLOCK and rows(ctx) == before == [(1, "approved"), (2, "pending")]
    assert "the cancellation of hold #1 was not committed either, so it stays approved" in again.reason
    lines = audit_lines(ctx)[-4:]
    assert [(line["event"], line["outcome"]) for line in lines] == [
        ("cancelled", "block"), ("decision", "block"), ("not_committed", "block"), ("decision", "block")]
    assert lines[2]["reason"] == "marking hold #1 cancelled was not committed, so it stays approved"


# --- A review that closed -----------------------------------------------------------------------------------------------


@pytest.mark.real_reviews
@pytest.mark.parametrize("is_approved", [False, True])
def test_asked_again_after_its_review_closed_the_approver_sees_outside_review(tmp_path, is_approved):
    ctx = context(tmp_path, an_a_item())
    add_table(ctx.record.path)
    world = SimpleNamespace(ctx=ctx, path=ctx.record.path)
    opened(world, [(SKU, SITE)])
    first, _ = helpers.propose(ctx, 21)  # held for the size of the raise, inside the review
    assert first.outcome is Outcome.HOLD and "outside_review" not in held_for(first)
    if is_approved:
        approved(ctx, first.hold_id)
    ctx.clock.now = DEC_2026 + HOUR
    closed(world, 1, ctx.clock.now)
    again, tool = helpers.propose(ctx, 21)
    assert again.outcome is Outcome.HOLD and again.hold_id == 2 and tool.calls == []
    assert "outside_review" in held_for(again) and "a_item_raise" in held_for(again)
    assert rows(ctx) == [(1, "cancelled"), (2, "pending")]
    assert "Outside the review:" in "\n".join(shown(ctx, 2))
    with ctx.holds.locked(ctx.clock(), ctx.audit) as queue:
        sent = queue.get(1).args
    old_tool = FakeTool()
    ran, _ = run_approved(MAPPING, 1, "propose_policy_change", sent, old_tool, ctx)
    assert not ran.allowed and old_tool.calls == []


def only_not_committed(ctx) -> list[dict]:
    return [line for line in audit_lines(ctx) if line["event"] == "not_committed"]


def assert_the_cancellation_is_taken_back(ctx, stays="approved"):
    """The `cancelled` line of hold 1 is on the log, so a later line of its own must say that it did not happen."""
    lines = audit_lines(ctx)
    first = next(number for number, line in enumerate(lines) if line["event"] == "cancelled")
    [back] = only_not_committed(ctx)
    assert lines.index(back) > first and (back["outcome"], back["hold_id"]) == ("block", 1)
    assert back["reason"] == f"marking hold #1 cancelled was not committed, so it stays {stays}"
    assert rows(ctx)[0] == (1, stays)


def test_an_error_after_the_cancel_line_takes_the_cancellation_back_on_the_log(tmp_path):
    ctx = required(tmp_path)
    propose(ctx)
    approved(ctx, 1)
    propose(ctx, sku="SKU2")
    with sqlite3.connect(ctx.holds.path) as conn:
        conn.execute("UPDATE holds SET labels = '{' WHERE id = 2")  # an unreadable row of the same agent
    again, _ = read_then_ask_again(ctx)
    assert again.outcome is Outcome.BLOCK
    assert_the_cancellation_is_taken_back(ctx)


def test_a_disk_that_is_full_at_the_insert_takes_the_cancellation_back_on_the_log(tmp_path, monkeypatch):
    ctx = required(tmp_path)
    propose(ctx)
    approved(ctx, 1)
    ctx.clock.now += HOUR
    read(ctx)
    connect = sqlite3.connect

    class FullDisk(sqlite3.Connection):
        def execute(self, sql, *each):
            if sql.startswith("INSERT INTO holds"):
                raise sqlite3.OperationalError("database or disk is full")
            return super().execute(sql, *each)

    monkeypatch.setattr("guard.change_record.sqlite3.connect", lambda *a, **k: connect(*a, factory=FullDisk, **k))
    again, _ = propose(ctx)
    monkeypatch.undo()
    assert again.outcome is Outcome.BLOCK
    assert_the_cancellation_is_taken_back(ctx)


@pytest.mark.parametrize("path", ["held", "allowed"])
def test_a_decision_line_that_cannot_be_written_takes_the_cancellation_back_on_the_log(tmp_path, monkeypatch, path):
    ctx = required(tmp_path)
    propose(ctx)
    approved(ctx, 1)
    if path == "held":
        ctx.clock.now += HOUR
        read(ctx)
    else:
        read_demand_later(ctx)
    write, failed = type(ctx.audit).write, []

    def once(self, line):
        if line["event"] == "decision" and not failed:
            failed.append(line)
            raise AuditError("made-up full disk")
        return write(self, line)

    monkeypatch.setattr(type(ctx.audit), "write", once)
    again, tool = propose(ctx)
    monkeypatch.undo()
    assert again.outcome is Outcome.BLOCK and tool.calls == [] and rows(ctx) == [(1, "approved")]
    assert_the_cancellation_is_taken_back(ctx)


def test_an_approval_whose_commit_fails_is_taken_back_on_the_log(tmp_path, monkeypatch):
    ctx = required(tmp_path)
    propose(ctx)
    fail_commits(monkeypatch)
    with pytest.raises(RecordError):
        approved(ctx, 1)
    monkeypatch.undo()
    assert rows(ctx) == [(1, "pending")]
    approving, back = audit_lines(ctx)[-2:]
    assert (approving["event"], back["event"], back["outcome"], back["hold_id"]) == ("approved", "not_committed", "block", 1)
    assert back["reason"] == "marking hold #1 approved was not committed, so it stays pending"


def test_a_committed_move_gets_no_line_that_takes_it_back(tmp_path):
    ctx = required(tmp_path)
    propose(ctx)
    approved(ctx, 1)
    read_then_ask_again(ctx)
    assert rows(ctx) == [(1, "cancelled"), (2, "pending")] and only_not_committed(ctx) == []


# --- Asked again after a demand read: the change runs by itself and the request that waited is closed -------------------

HOLD_ID = "supply-chain-guard/hold_id"


def change_rows(ctx):
    with sqlite3.connect(ctx.record.path) as conn:
        return conn.execute("SELECT id, sku, status FROM changes ORDER BY id").fetchall()


def closed_reason(ctx, hold_id):
    with sqlite3.connect(ctx.holds.path) as conn:
        return conn.execute("SELECT closed_reason FROM holds WHERE id = ?", (hold_id,)).fetchone()[0]


def read_demand_later(ctx, sku=SKU):
    """An hour later the agent reads demand for the item; an hour after that it is time to ask again."""
    ctx.clock.now += HOUR
    logged_read(ctx, sku=sku, days=28)
    ctx.clock.now += HOUR


def add_open_hold(ctx, **changed):
    """A pending hold like hold 1 with one thing changed: another agent, client or tool."""
    with ctx.holds.locked(ctx.clock(), ctx.audit) as queue:
        old = queue.get(1)
        request = HoldRequest(old.client, old.agent, old.tool, old.args, old.effect, old.action, old.params, old.resolved,
                              old.labels)
        return queue.find_or_add(replace(request, **changed), 24)[0].id


def test_asked_again_after_a_demand_read_the_change_runs_once_and_its_waiting_request_is_closed(tmp_path):
    ctx = required(tmp_path)
    first, _ = propose(ctx)
    assert held_for(first) == ["demand_not_read"] and rows(ctx) == [(1, "pending")]
    read_demand_later(ctx)
    again, tool = propose(ctx)
    assert again.outcome is Outcome.ALLOW and len(tool.calls) == 1, again.reason
    assert rows(ctx) == [(1, "cancelled")] and change_rows(ctx) == [(1, SKU, "done")]
    assert "hold #1" in again.reason and "runs by itself" in again.reason
    assert "hold #1 is cancelled" in closed_reason(ctx, 1) and "runs by itself as change #1" in closed_reason(ctx, 1)
    assert "approval is gone" not in closed_reason(ctx, 1)
    shown_lines = [(line["event"], line["outcome"], line.get("hold_id")) for line in audit_lines(ctx)
                   if line["event"] in ("cancelled", "decision")]
    assert shown_lines[-2:] == [("cancelled", "block", 1), ("decision", "allow", None)]
    propose(ctx)  # asking a third time is a new change, and cannot reopen anything
    assert rows(ctx) == [(1, "cancelled")]


def test_through_the_proxy_two_repeats_run_and_the_waiting_places_are_free_again(tmp_path):
    with open_world(tmp_path, items=[{"sku": f"SKU{n}"} for n in (1, 2, 3)], max_waiting_holds=2) as world:
        ids = []
        for sku in ("SKU1", "SKU2"):
            reply = world.change(101, sku=sku)
            assert proxy_helpers.status(reply) == "held"
            ids.append(reply.meta[HOLD_ID])
        assert proxy_helpers.status(world.change(101, sku="SKU3")) == "blocked"  # both places are taken
        for sku in ("SKU1", "SKU2"):
            world.read_demand(sku=sku)
        world.later(minutes=1)
        again = [proxy_helpers.status(world.change(101, sku=sku)) for sku in ("SKU1", "SKU2")]
        assert again == ["allowed", "allowed"] and len(world.sent()) == 2
        assert [world.hold(hold_id).status for hold_id in ids] == ["cancelled", "cancelled"]
        assert proxy_helpers.status(world.change(101, sku="SKU3")) == "held"  # a place again


def test_an_approved_request_is_closed_by_its_own_repeat_and_the_runner_never_sends_it(tmp_path):
    ctx = required(tmp_path)
    first, _ = propose(ctx)
    approved(ctx, first.hold_id)
    read_demand_later(ctx)
    again, tool = propose(ctx)
    assert again.allowed and len(tool.calls) == 1, again.reason
    assert rows(ctx) == [(1, "cancelled")]
    assert "hold #1 is cancelled and its approval is gone" in closed_reason(ctx, 1)
    assert "runs by itself as change #1" in closed_reason(ctx, 1) and "approval is gone" in again.reason
    upstream = FakeUpstream()
    with running(ctx, upstream):
        time.sleep(0.3)
    assert upstream.calls == [] and status(ctx, 1) == "cancelled"
    ran, old_tool = run_old(ctx)
    assert not ran.allowed and old_tool.calls == [] and "hold #1 is cancelled, not approved" in ran.reason


@pytest.mark.parametrize("changed", [{"agent": "someone-else"}, {"client": "another-client"}, {"tool": "another_tool"}])
def test_the_hold_of_another_agent_client_or_tool_is_left_alone(tmp_path, changed):
    ctx = required(tmp_path)
    propose(ctx)
    other = add_open_hold(ctx, **changed)
    read_demand_later(ctx)
    again, _ = propose(ctx)
    assert again.allowed, again.reason
    assert rows(ctx) == [(1, "cancelled"), (other, "pending")]


def test_a_hold_with_another_reason_text_or_another_item_is_left_alone(tmp_path):
    ctx = required(tmp_path)
    propose(ctx)
    other_reason = {**args(101), "reason": "Change safety stock to 101 units, as the supplier is late."}
    held_again, _ = guarded_call(MAPPING, "propose_policy_change", other_reason, FakeTool(), ctx)
    assert held_again.outcome is Outcome.HOLD and held_again.hold_id == 2, held_again.reason
    assert propose(ctx, sku="SKU2")[0].hold_id == 3
    read_demand_later(ctx)
    again, tool = propose(ctx)
    assert again.allowed and len(tool.calls) == 1, again.reason
    assert rows(ctx) == [(1, "cancelled"), (2, "pending"), (3, "pending")]


def test_a_hold_judged_from_another_level_with_the_same_arguments_is_closed_too(tmp_path):
    ctx = required(tmp_path)
    propose(ctx)  # judged from level 100
    lower = replace(ctx, data=helpers.planning(*(helpers.item(sku=sku, level=99) for sku in SKUS)))
    with ctx.holds.locked(ctx.clock(), ctx.audit) as queue:
        assert queue.get(1).resolved["current_level"] == 100
    read_demand_later(lower)
    again, tool = propose(lower)  # the same call, now judged from level 99
    assert again.allowed and len(tool.calls) == 1, again.reason
    assert rows(ctx) == [(1, "cancelled")]


def test_a_repeat_that_is_held_again_or_held_for_a_new_reason_does_not_close_it_as_run_by_itself(tmp_path):
    ctx = required(tmp_path)
    propose(ctx)
    ctx.clock.now += HOUR
    same, _ = propose(ctx)  # demand is still unread: the same hold
    assert same.hold_id == 1 and rows(ctx) == [(1, "pending")]
    assert "cancelled" not in [line["event"] for line in audit_lines(ctx)]
    again, _ = read_then_ask_again(ctx)  # an outside read: held, for a new reason
    assert again.outcome is Outcome.HOLD and rows(ctx) == [(1, "cancelled"), (2, "pending")]
    assert "runs by itself" not in closed_reason(ctx, 1) and "runs by itself" not in again.reason


@pytest.mark.parametrize("is_approved", [False, True])
def test_a_failed_commit_leaves_the_waiting_request_and_no_change_and_the_block_says_what_does_not_stand(
        tmp_path, monkeypatch, is_approved):
    ctx = required(tmp_path)
    propose(ctx)
    if is_approved:
        approved(ctx, 1)
    read_demand_later(ctx)
    before = rows(ctx)
    fail_commits(monkeypatch)
    again, tool = propose(ctx)
    monkeypatch.undo()
    assert again.outcome is Outcome.BLOCK and tool.calls == [] and rows(ctx) == before
    assert change_rows(ctx) == []
    assert "change #1 was not committed" in again.reason
    assert "the cancellation of hold #1 was not committed either" in again.reason
    lines = audit_lines(ctx)[-4:]
    assert [(line["event"], line["outcome"]) for line in lines] == [
        ("cancelled", "block"), ("decision", "allow"), ("not_committed", "block"), ("decision", "block")]
    stays = "approved" if is_approved else "pending"
    assert lines[2]["reason"] == f"marking hold #1 cancelled was not committed, so it stays {stays}"


def test_when_the_tool_raises_on_the_repeat_the_waiting_request_stays_closed_and_the_change_is_raised(tmp_path):
    ctx = required(tmp_path)
    propose(ctx)
    read_demand_later(ctx)
    with pytest.raises(TimeoutError):
        propose(ctx, tool=FakeTool(error=TimeoutError()))
    assert rows(ctx) == [(1, "cancelled")] and change_rows(ctx) == [(1, SKU, "raised")]


# --- The shared rule ----------------------------------------------------------------------------------------------------


def hold_label(name, outcome="hold", **numbers):
    return {"name": name, "group": 1, "outcome": outcome, "reason": "r", "numbers": numbers}


def documents(*names):
    return hold_label(RULE, outside_documents=list(names), outside_hold_hours=24)


def test_a_hold_label_whose_name_is_not_on_the_old_hold_is_new():
    old = [hold_label("a"), hold_label("x", "auto")]
    now = [hold_label("a"), hold_label("b"), hold_label("x", "auto"), hold_label("y", "auto")]
    assert [label["name"] for label in new_hold_labels(old, now)] == ["b"]
    assert new_hold_labels(old, [hold_label("a")]) == []  # a label that has gone changes nothing


@pytest.mark.parametrize("old, now, new", [
    (["NOTE"], ["MAIL", "NOTE"], True),
    (["NOTE"], ["NOTE"], False),
    (["MAIL", "NOTE"], ["NOTE"], False),
    (["NOTE"], ["NOTE, through a saved note"], True),
    ([], ["NOTE"], True),
])
def test_one_more_outside_document_is_new(old, now, new):
    assert bool(new_hold_labels([documents(*old)], [documents(*now)])) is new


@pytest.mark.parametrize("numbers", [None, {}, {"outside_documents": "NOTE"}, {"outside_documents": [1]},
                                     {"outside_documents": None}, [], "NOTE"])
def test_old_numbers_that_cannot_be_read_count_as_new(numbers):
    old = {"name": RULE, "group": 16, "outcome": "hold", "reason": "r", "numbers": numbers}
    assert new_hold_labels([old], [documents("NOTE")]) == [documents("NOTE")]
