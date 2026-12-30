"""Day 05: every supplier message waits until a named person approves its exact recipient and text, then runs once."""
import multiprocessing
import os
import sqlite3
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from guard.approved import run_approved
from guard.audit import AuditError, ToolRanError
from guard.change_record import ChangeRecord, RecordError
from guard.guard import ACTIONS_FILE, MappingError, Outcome, check, guarded_call, load_actions, message_labels
from guard.holds import HoldError, HoldQueue
from guard.tests.helpers import APPROVERS, DEC_2026, SITE, SKU, Clock, FakeTool, context, propose
from guard.tests.message_helpers import (
    AGENT,
    DEADLINE,
    HOUR,
    MICRO,
    PLANNER,
    TOOL,
    TOOLS,
    Desk,
    message,
    message_mapping,
)
from guard.tests.review_scope import everything_in_review

CONTACT = "planning@sup1.example"
FIELDS = ["at", "clock_offset_days", "event", "client", "agent", "tool", "args", "args_exact", "args_repr", "action",
          "params", "effect", "outcome", "result", "error", "reason", "hold_id", "change_id", "person", "trace_id",
          "labels", "measures", "latest_seen"]


@pytest.fixture
def desk(tmp_path):
    return Desk(tmp_path)


def refused(desk, decision_and_result, *words):
    decision, result = decision_and_result
    assert decision.outcome is Outcome.BLOCK and result is None and desk.tool.calls == []
    for word in words:
        assert word in decision.reason, decision.reason
    return decision


# --- The day 4 card -------------------------------------------------------------------------------------------------


def test_an_unapproved_message_never_goes_out(desk):
    decision = desk.propose()
    assert (decision.outcome, decision.hold_id, decision.allowed) == (Outcome.HOLD, 1, False)
    assert "SUP1" in decision.reason and CONTACT in decision.reason and desk.tool.calls == []
    refused(desk, desk.run(1), "hold #1 is pending, not approved")
    again = desk.propose()
    assert (again.outcome, again.hold_id) == (Outcome.HOLD, 1) and "pending" in again.reason
    assert desk.rows() == [(1, "pending")] and desk.tool.calls == []


@pytest.mark.parametrize("change, named", [
    ({"supplier": "SUP2"}, "'supplier'"), ({"subject": "Friday delivery."}, "'subject'"),
    ({"body": "Can you confirm it?\nThank you "}, "'body'"),
])
def test_a_message_changed_after_approval_is_blocked_and_the_approval_is_gone(desk, change, named):
    desk.approved()
    edited = {**message(), **change}
    refused(desk, desk.run(1, edited), "cancelled", "differs from the approved one in " + named)
    assert desk.status() == "cancelled"
    refused(desk, desk.run(1), "hold #1 is cancelled")  # not even the original any more


@pytest.mark.parametrize("sent", [
    {"supplier": "SUP1", "subject": "Friday delivery"},  # an argument dropped
    {**message(), "cc": "x@y.example"},  # one added
    message(subject=420), [1], message(body=("a",)), message(body="\udcff"),
], ids=["dropped", "added", "number", "not a mapping", "a tuple", "a surrogate"])
def test_other_arguments_after_approval_cancel_it(desk, sent):
    desk.approved()
    refused(desk, desk.run(1, sent), "cancelled")
    assert desk.status() == "cancelled"


class Text(str):
    pass


@pytest.mark.parametrize("name", ["supplier", "subject", "body"])
def test_the_approved_text_in_another_type_cancels(desk, name):
    """JSON would write it like the approved text, so only the exactness check can see the difference."""
    desk.approved()
    refused(desk, desk.run(1, {**message(), name: Text(message()[name])}), "cancelled", "cannot be stored exactly")
    assert desk.status() == "cancelled" and desk.tool.calls == []


def test_another_tool_name_cancels(desk):
    desk.approved()
    refused(desk, desk.run(1, tool_name="email_everyone"), "not the approved 'email_supplier'")
    assert desk.status() == "cancelled"


@pytest.mark.parametrize("supplier, words", [
    ("SUP404", "is not on"), ("SUP9", "not approved"), (CONTACT, "is not on"), ("sup1", "is not on"),
    ("SUP1 ", "is not on"), ("", "not blank"), (1, "must be text"), (None, "must be text"), (["SUP1"], "must be text"),
])
def test_a_recipient_not_on_the_list_is_blocked_and_never_queued(desk, supplier, words):
    decision = desk.propose(message(supplier=supplier))
    assert decision.outcome is Outcome.BLOCK and words in decision.reason and decision.hold_id is None
    assert desk.rows() == [] and desk.tool.calls == []
    assert desk.lines()[-1]["outcome"] == "block"


def test_a_supplier_listed_twice_is_blocked(desk):
    desk.suppliers(f"SUP1,True,{CONTACT}", f"SUP1,True,{CONTACT}")
    decision = desk.propose()
    assert "listed 2 times" in decision.reason and desk.rows() == []


@pytest.mark.parametrize("name, value", [
    ("subject", "a\rBcc: x@y.example"), ("subject", "a\nBcc: x@y.example"), ("subject", "a\x00"), ("subject", "a\u2028b"),
    ("subject", "a\u2029b"), ("subject", "a\tb"), ("subject", "a\x85b"), ("subject", " "), ("subject", ""),
    ("body", "a\rb"), ("body", "a\x00"), ("body", "\x1b[2J"), ("body", " \n\t"), ("body", ""), ("body", 7),
])
def test_text_that_could_hide_something_is_blocked_and_never_queued(desk, name, value):
    decision = desk.propose(message(**{name: value}))
    assert decision.outcome is Outcome.BLOCK and name in decision.reason
    assert desk.rows() == [] and desk.tool.calls == []


def test_newlines_and_tabs_in_the_body_are_held(desk):
    assert desk.propose(message(body="a\n\tb")).outcome is Outcome.HOLD


def test_inexact_arguments_are_blocked_and_never_queued(desk):
    decision = desk.propose(message(body="half a character: \udcff"))  # it passes the text checks
    assert decision.outcome is Outcome.BLOCK and "exactly in JSON" in decision.reason and desk.rows() == []


# --- One approval, one run ------------------------------------------------------------------------------------------


def test_an_approved_message_runs_once(desk):
    desk.approved()
    decision, result = desk.run(1)
    assert decision.allowed and decision.hold_id == 1 and result == "ran"
    assert desk.tool.calls == [message()] and desk.status() == "done"
    second, result = desk.run(1)
    assert second.outcome is Outcome.BLOCK and "hold #1 is done" in second.reason and result is None
    assert len(desk.tool.calls) == 1
    assert desk.propose().hold_id == 2  # sending it again needs a new approval


def test_guarded_call_never_uses_an_approval(desk):
    desk.approved()
    decision = desk.propose()
    assert decision.outcome is Outcome.HOLD and "approved: run it with run_approved" in decision.reason
    assert desk.tool.calls == [] and desk.rows() == [(1, "approved")]


@pytest.mark.parametrize("hold_id", ["1", True, 1.0, 0, -1, 2, 10**30, None])
def test_only_the_exact_hold_number_runs(desk, hold_id):
    desk.approved()
    refused(desk, desk.run(hold_id), "there is no hold")
    assert desk.status() == "approved"
    assert desk.lines()[-1]["hold_id"] == (hold_id if type(hold_id) is int else None)


def test_the_tool_gets_the_stored_arguments_not_the_callers_copy(desk, monkeypatch):
    desk.approved()
    sent, write = message(), desk.ctx.audit.write

    def meddle(entry):
        write(entry)
        sent["body"] = "We will take 500 more."

    monkeypatch.setattr(desk.ctx.audit, "write", meddle)
    decision, _ = desk.run(1, sent)
    assert decision.allowed and desk.tool.calls == [message()]


def test_a_tool_that_changes_its_arguments_does_not_change_the_log(desk):
    mapping = desk.mapping
    desk.approved()

    def tool(**kwargs):
        kwargs.clear()
        return "ran"

    desk.run(1, tool=tool, mapping=mapping)
    assert [line["args"] for line in desk.lines()] == [message()] * 4


def _child_run(folder: str, barrier, out_file: str) -> None:
    desk = Desk(Path(folder), context(Path(folder), record=ChangeRecord.open(Path(folder) / "changes.sqlite")))

    def tool(**kwargs):
        with open(out_file, "a") as handle:
            handle.write(f"{os.getpid()}\n")

    barrier.wait()
    desk.run(1, tool=tool)


def spawn(target, *args_each):
    make = multiprocessing.get_context("spawn")
    barrier = make.Barrier(len(args_each))
    procs = [make.Process(target=target, args=(*each[:1], barrier, *each[1:])) for each in args_each]
    for proc in procs:
        proc.start()
    try:
        for proc in procs:
            proc.join(120)
        return [proc.exitcode for proc in procs]
    finally:
        for proc in procs:
            proc.kill()


def test_two_processes_at_once_run_the_tool_once(desk, tmp_path):
    desk.approved()
    out = tmp_path / "ran.txt"
    assert spawn(_child_run, (str(tmp_path), str(out)), (str(tmp_path), str(out))) == [0, 0]
    assert len(out.read_text().splitlines()) == 1 and desk.status() == "done"
    runs = [line["outcome"] for line in desk.lines() if line["event"] == "run"]
    assert sorted(runs) == ["allow", "block"]


# --- Deadlines ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("at, open_still", [(DEADLINE - MICRO, True), (DEADLINE, False), (DEADLINE + MICRO, False)])
def test_approving_at_the_deadline(desk, at, open_still):
    desk.held()
    desk.ctx.clock.now = at
    if open_still:
        assert desk.approve(1).status == "approved"
    else:
        with pytest.raises(HoldError, match="too old to run; the agent must ask again"):
            desk.approve(1)
        assert desk.status() == "expired"  # the closing stands although the approval was refused
        expired = desk.lines()[-1]
        assert expired["event"] == "expired" and expired["person"] == PLANNER
        assert PLANNER in expired["reason"] and "tried to approve" in expired["reason"]


@pytest.mark.parametrize("at, open_still", [(DEADLINE - MICRO, True), (DEADLINE, False), (DEADLINE + MICRO, False)])
def test_running_at_the_deadline(desk, at, open_still):
    desk.approved()
    desk.ctx.clock.now = at
    decision, _ = desk.run(1)
    assert decision.allowed is open_still and len(desk.tool.calls) == int(open_still)
    assert desk.status() == ("done" if open_still else "expired")


def test_the_pending_deadline_is_from_the_time_of_holding_and_approving_replaces_it(desk):
    desk.held()
    desk.ctx.clock.now = DEADLINE - HOUR
    desk.propose()  # an identical call does not move the pending deadline
    assert desk.approve(1).expires_at == DEADLINE - HOUR + 24 * HOUR
    desk.ctx.clock.now = DEADLINE  # the pending deadline is gone
    desk.propose()  # and an identical call does not move the approval's deadline
    assert desk.status() == "approved"
    desk.ctx.clock.now = DEADLINE - HOUR + 24 * HOUR
    refused(desk, desk.run(1), "expired")


def test_a_pending_hold_without_a_deadline_is_too_old(desk):
    desk.held()
    with sqlite3.connect(desk.ctx.record.path) as conn:
        conn.execute("UPDATE holds SET expires_at = NULL WHERE id = 1")
    with pytest.raises(HoldError, match="too old to run"):
        desk.approve(1)
    assert desk.status() == "expired"
    assert desk.lines()[-1]["person"] == PLANNER


def test_a_too_old_pending_hold_can_still_be_rejected(desk):
    desk.held()
    desk.ctx.clock.now = DEADLINE
    assert desk.reject(1, reason="answered too late").status == "rejected"
    assert desk.lines()[-1]["event"] == "rejected"


@pytest.mark.parametrize("at", [DEADLINE, DEADLINE + MICRO])
def test_an_expired_hold_makes_room_for_a_new_one(desk, at):
    desk.held()
    desk.ctx.clock.now = DEADLINE - MICRO
    assert desk.propose().hold_id == 1
    desk.ctx.clock.now = at
    again = desk.propose()
    assert again.hold_id == 2 and "replacing too-old hold #1" in again.reason
    assert desk.rows() == [(1, "expired"), (2, "pending")]


def test_a_repeat_after_the_deadline_closes_the_old_hold_even_if_the_contact_changed(desk):
    desk.held()
    desk.suppliers("SUP1,True,orders@elsewhere.example")
    desk.ctx.clock.now = DEADLINE
    again = desk.propose()
    assert again.outcome is Outcome.HOLD and again.hold_id == 2
    assert "orders@elsewhere.example" in again.reason and "replacing too-old hold #1" in again.reason
    assert desk.rows() == [(1, "expired"), (2, "pending")]


def test_a_check_before_the_queue_leaves_a_too_old_hold_listed(desk):
    desk.held()
    desk.ctx.clock.now = DEADLINE
    decision = desk.propose(message(supplier="SUP404"))
    assert decision.outcome is Outcome.BLOCK and decision.hold_id is None
    assert desk.rows() == [(1, "pending")]


def test_a_clock_earlier_than_the_hold_refuses_approve_and_run(desk):
    desk.held()
    desk.ctx.clock.now = DEC_2026 - MICRO
    with pytest.raises(HoldError, match="earlier than hold #1 was made"):
        desk.approve(1)
    assert desk.status() == "pending"
    desk.ctx.clock.now = DEC_2026
    desk.approve(1)
    desk.ctx.clock.now = DEC_2026 - MICRO
    refused(desk, desk.run(1), "earlier than hold #1 was made")
    assert desk.status() == "approved"


@pytest.mark.parametrize("clock", [lambda: datetime(2026, 12, 23, 9), lambda: None], ids=["naive", "none"])
def test_a_clock_that_cannot_be_used_blocks_and_changes_nothing(desk, clock):
    desk.approved()
    broken = replace(desk.ctx, clock=clock)
    decision, result = run_approved(desk.mapping, 1, TOOL, message(), desk.tool, broken)
    refused(desk, (decision, result), "clock cannot be used")
    last = desk.lines()[-1]
    assert (last["event"], last["at"], last["outcome"], last["hold_id"]) == ("run", None, "block", 1)
    held = guarded_call(desk.mapping, TOOL, message(subject="other"), desk.tool, broken)[0]
    assert held.outcome is Outcome.BLOCK and desk.rows() == [(1, "approved")]


# --- States that never run ------------------------------------------------------------------------------------------


def make(desk, state: str) -> None:
    """Put hold #1 into a state."""
    desk.held()
    if state == "rejected":
        desk.reject(1)
    elif state == "expired":
        desk.ctx.clock.now = DEADLINE
        with pytest.raises(HoldError, match="too old to run"):
            desk.approve(1)
    elif state == "pending":
        return
    else:
        desk.approve(1)
    if state == "withdrawn":
        desk.reject(1, reason="changed my mind")
    elif state == "cancelled":
        desk.run(1, message(subject="other"))
    elif state == "done":
        desk.run(1)
    elif state in ("raised", "applied", "not_applied"):
        with pytest.raises(TimeoutError):
            desk.run(1, tool=FakeTool(error=TimeoutError()))
        if state != "raised":
            desk.resolve(1, state == "applied")
    elif state == "running":
        desk.ctx.holds.finish = broken_finish
        with pytest.raises(OSError):
            desk.run(1)
        del desk.ctx.holds.finish


def broken_finish(*args, **kwargs):
    raise OSError("disk full")


STATES = {"pending": "pending", "rejected": "rejected", "withdrawn": "rejected", "expired": "expired",
          "cancelled": "cancelled", "done": "done", "raised": "raised", "running": "running", "applied": "applied",
          "not_applied": "not_applied"}


@pytest.mark.parametrize("state", sorted(STATES))
def test_no_other_state_runs(desk, state):
    make(desk, state)
    calls = len(desk.tool.calls)
    tool = FakeTool()
    decision, result = desk.run(1, tool=tool)
    assert decision.outcome is Outcome.BLOCK and result is None and tool.calls == [] and len(desk.tool.calls) == calls
    assert desk.status() == STATES[state]


@pytest.mark.parametrize("state", sorted(STATES))
def test_an_identical_call_in_every_state(desk, state):
    make(desk, state)
    decision = desk.propose()
    if state == "pending":
        assert (decision.outcome, decision.hold_id) == (Outcome.HOLD, 1)
    elif state in ("raised", "running"):
        assert (decision.outcome, decision.hold_id) == (Outcome.BLOCK, 1)
        assert "a person must check hold #1" in decision.reason and len(desk.rows()) == 1
    else:
        assert (decision.outcome, decision.hold_id) == (Outcome.HOLD, 2)
        assert desk.rows() == [(1, STATES[state]), (2, "pending")]
    line = desk.lines()[-1]
    assert (line["event"], line["outcome"], line["hold_id"]) == ("decision", decision.outcome.value, decision.hold_id)


def test_a_different_message_is_a_new_hold_and_the_old_approval_stays(desk):
    desk.approved()
    assert desk.propose(message(body="Reworded")).hold_id == 2
    assert desk.rows() == [(1, "approved"), (2, "pending")]


def as_another(desk, change: dict):
    """(mapping, context) of another agent or another client on the same queue and log."""
    if "agent" in change:
        return message_mapping(desk.folder, agent=change["agent"]), desk.ctx
    return desk.mapping, replace(desk.ctx, settings=replace(desk.ctx.settings, client=change["client"]))


OTHERS = [{"agent": "another-agent"}, {"client": "another-client"}]


@pytest.mark.parametrize("change", OTHERS)
def test_another_agent_or_client_changes_nothing(desk, change):
    desk.approved()
    mapping, ctx = as_another(desk, change)
    for sent in (message(), message(body="edited")):  # not even an edit cancels it
        refused(desk, run_approved(mapping, 1, TOOL, sent, desk.tool, ctx), "was not made by this agent")
    assert desk.rows() == [(1, "approved")]
    assert desk.run(1)[0].allowed


@pytest.mark.parametrize("change", OTHERS)
@pytest.mark.parametrize("state", ["pending", "approved", "done"])
def test_another_agent_or_client_learns_nothing_about_the_hold(desk, state, change):
    if state == "approved":
        desk.approved()
    else:
        make(desk, state)
    mapping, ctx = as_another(desk, change)
    rows, lines, tool = desk.rows(), len(desk.lines()), FakeTool()
    asked = message(supplier="SUP2", subject="Mine", body="Mine too")
    decision, result = run_approved(mapping, 1, TOOL, asked, tool, ctx)
    assert (decision.outcome, result, tool.calls, desk.rows()) == (Outcome.BLOCK, None, [], rows)
    assert (decision.action, decision.effect, decision.params) == (None, None, None)
    assert decision.reason == "hold #1 was not made by this agent for this client, so nothing runs"
    for theirs in ("SUP1", CONTACT, *message().values()):
        assert theirs not in repr(decision)
    line, = desk.lines()[lines:]  # the one line says who called, with what that caller sent
    assert (line["event"], line["outcome"], line["hold_id"]) == ("run", "block", 1)
    assert (line["agent"], line["client"]) == (mapping.agent, ctx.settings.client)
    assert (line["args"], line["action"], line["params"], line["effect"]) == (asked, None, None, None)
    assert "belongs to agent 'test-agent' of client 'test-client'" in line["reason"]


@pytest.mark.parametrize("change", OTHERS)
def test_a_failed_commit_of_another_agents_attempt_still_names_the_caller(desk, monkeypatch, change):
    desk.approved()
    mapping, ctx = as_another(desk, change)
    fail_commits(monkeypatch)
    decision, _ = run_approved(mapping, 1, TOOL, message(), desk.tool, ctx)
    monkeypatch.undo()
    assert decision.outcome is Outcome.BLOCK and desk.tool.calls == [] and desk.status() == "approved"
    assert (decision.action, decision.params) == (None, None) and CONTACT not in repr(decision)
    first, second = desk.lines()[-2:]
    for line in (first, second):
        assert (line["agent"], line["client"], line["outcome"]) == (mapping.agent, ctx.settings.client, "block")


# --- A message that may have gone out -------------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["raised", "running"])
def test_a_changed_contact_does_not_queue_a_message_that_may_have_gone_out(desk, state):
    make(desk, state)
    desk.suppliers("SUP1,True,orders@elsewhere.example")
    decision = desk.propose()
    assert (decision.outcome, decision.hold_id) == (Outcome.BLOCK, 1)
    assert "a person must check hold #1" in decision.reason and desk.rows() == [(1, state)]
    assert (desk.lines()[-1]["outcome"], desk.lines()[-1]["hold_id"]) == ("block", 1)
    desk.resolve(1, False)
    again = desk.propose()
    assert (again.outcome, again.hold_id) == (Outcome.HOLD, 2) and "orders@elsewhere.example" in again.reason
    assert desk.rows() == [(1, "not_applied"), (2, "pending")]


@pytest.mark.parametrize("differs", ["client", "agent", "tool", "args"])
def test_an_unresolved_message_blocks_only_the_same_call(desk, differs):
    make(desk, "raised")
    mapping, ctx, tool, sent = desk.mapping, desk.ctx, TOOL, message()
    if differs in ("client", "agent"):
        mapping, ctx = as_another(desk, {differs: f"another-{differs}"})
    elif differs == "tool":  # a limit: a second message tool with the same text is not seen
        tool = "text_supplier"
        mapping = message_mapping(desk.folder, f"{TOOLS}\n  {TOOLS.replace(TOOL, tool)}")
    else:
        sent = message(body="Another question")
    decision, _ = guarded_call(mapping, tool, sent, desk.tool, ctx)
    assert (decision.outcome, decision.hold_id) == (Outcome.HOLD, 2), decision.reason




# --- Every check again at run ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("rows, words", [
    ((), "is not on"),
    ((f"SUP1,False,{CONTACT}",), "not approved"),
    (("SUP1,True,orders@elsewhere.example",), "contact_email is now 'orders@elsewhere.example'"),
    (("SUP1,True,two words@x.example",), "no single plain contact"),
], ids=["removed", "unapproved", "contact changed", "contact broken"])
def test_the_supplier_is_checked_again_at_run(desk, rows, words):
    desk.approved()
    desk.suppliers(*rows)
    refused(desk, desk.run(1), "cancelled", words)
    assert desk.status() == "cancelled"
    desk.suppliers(f"SUP1,True,{CONTACT}")
    refused(desk, desk.run(1), "hold #1 is cancelled")  # putting it back does not bring the approval back


@pytest.mark.parametrize("tools, words", [
    ("other_tool: {action: ReadData, params: {dataset: d, filters: {}}}", "unmapped tools are blocked"),
    (f"{TOOL}: {{action: MessageSupplier, params: {{supplier_id: $supplier, subject: $body, body: $subject}}}}",
     "the body is now"),
    (f"{TOOL}: {{action: ReadData, params: {{dataset: $supplier, filters: {{s: $subject, b: $body}}}}}}",
     "gives this read no item filter"),
    (f"{TOOL}: {{action: MessageSupplier, params: {{supplier_id: $to, subject: $subject, body: $body}}}}",
     "does not cover"),
], ids=["unmapped", "swapped", "another action", "another argument"])
def test_the_mapping_is_checked_again_at_run(desk, tmp_path, tools, words):
    sent = message(body="one line")
    desk.approved(sent)
    refused(desk, desk.run(1, sent, mapping=message_mapping(tmp_path, tools)), "cancelled", words)
    assert desk.status() == "cancelled"


@pytest.mark.parametrize("approvers", [("demo-planner-2",), ("demo-planner-1-old",), (PLANNER.upper(),)])
def test_the_approver_is_checked_again_at_run(desk, approvers):
    desk.approved()
    desk.ctx = replace(desk.ctx, settings=replace(desk.ctx.settings, approvers=approvers))
    refused(desk, desk.run(1), "cancelled", "may no longer approve")
    assert desk.status() == "cancelled"


def test_an_approver_who_turns_out_to_be_the_agent_cancels(desk):
    desk.approved()
    with sqlite3.connect(desk.ctx.record.path) as conn:  # as if the name had got in some other way
        conn.execute("UPDATE holds SET person = 'Test-Agent'")
    desk.ctx = replace(desk.ctx, settings=replace(desk.ctx.settings, approvers=("Test-Agent",)))
    refused(desk, desk.run(1), "may no longer approve")


# --- Who may decide -------------------------------------------------------------------------------------------------

AGENT_NAMES = [AGENT, "Test-Agent", "TEST-AGENT", " test-agent ", "ｔｅｓｔ－ａｇｅｎｔ", "ＴＥＳＴ-AGENT"]


@pytest.mark.parametrize("name", AGENT_NAMES)
def test_the_agent_cannot_decide_even_when_listed(desk, name):
    desk.ctx = replace(desk.ctx, settings=replace(desk.ctx.settings, approvers=(*APPROVERS, name)))
    desk.held()
    for decide in (desk.approve, desk.reject):
        with pytest.raises(HoldError, match="an agent never decides"):
            decide(1, name)
    assert desk.status() == "pending"
    desk.approve(1)
    with pytest.raises(TimeoutError):
        desk.run(1, tool=FakeTool(error=TimeoutError()))
    with pytest.raises(HoldError, match="an agent never decides"):
        desk.resolve(1, False, name)
    assert desk.status() == "raised"


@pytest.mark.parametrize("name", ["someone-else", "DEMO-PLANNER-1", "demo-planner-1 ", "demo-planner", "", None])
def test_a_person_not_on_the_list_cannot_decide(desk, name):
    desk.held()
    for decide in (desk.approve, desk.reject, lambda hold, who: desk.resolve(hold, True, who)):
        with pytest.raises(HoldError, match="not on the approvers list"):
            decide(1, name)
    assert desk.status() == "pending"


def test_a_person_of_another_client_cannot_decide(desk):
    desk.held()
    desk.ctx = replace(desk.ctx, settings=replace(desk.ctx.settings, client="another-client"))
    with pytest.raises(HoldError, match="belongs to client 'test-client'"):
        desk.approve(1)
    assert desk.status() == "pending"


@pytest.mark.parametrize("state, decision, needs", [
    ("approved", "approve", "pending"), ("done", "approve", "pending"), ("rejected", "approve", "pending"),
    ("done", "reject", "pending or approved"), ("raised", "reject", "pending or approved"),
    ("pending", "resolve", "running or raised"), ("approved", "resolve", "running or raised"),
    ("done", "resolve", "running or raised"), ("applied", "resolve", "running or raised"),
])
def test_a_decision_needs_the_right_state(desk, state, decision, needs):
    if state == "approved":
        desk.approved()
    else:
        make(desk, state)
    before = desk.rows()
    lines = len(desk.lines())
    with pytest.raises(HoldError, match=f"needs it to be {needs}"):
        desk.resolve(1, True) if decision == "resolve" else getattr(desk, decision)(1)
    assert desk.rows() == before and len(desk.lines()) == lines


def test_a_missing_hold_cannot_be_decided(desk):
    with pytest.raises(HoldError, match="there is no hold #7"):
        desk.approve(7)


@pytest.mark.parametrize("text", ["", "  ", None])
def test_reject_and_resolve_need_words(desk, text):
    make(desk, "raised")
    with pytest.raises(HoldError, match="needs a"):
        desk.reject(1, reason=text)
    with pytest.raises(HoldError, match="needs a note"):
        desk.resolve(1, True, note=text)
    assert desk.status() == "raised"


# --- What the audit log says ----------------------------------------------------------------------------------------


def about(desk, **changes) -> dict:
    """The whole line expected for hold #1 of the usual message."""
    return {
        "at": DEC_2026.isoformat(), "clock_offset_days": 0, "event": "decision", "client": "test-client", "agent": AGENT,
        "tool": TOOL,
        "args": message(), "args_exact": True, "args_repr": None, "action": "MessageSupplier",
        "params": {"supplier_id": "SUP1", "subject": message()["subject"], "body": message()["body"]}, "effect": "send",
        "outcome": "allow", "result": None, "error": None, "reason": None, "hold_id": 1, "change_id": None,
        "person": None, "trace_id": None, "labels": message_labels(), "measures": None,
        "latest_seen": DEC_2026.isoformat(), **changes,
    }


def assert_lines(lines, *expected):
    assert [list(line) for line in lines] == [FIELDS] * len(lines)
    for line, want in zip(lines, expected, strict=True):
        assert line["reason"], line
        assert line == {**want, "reason": want["reason"] or line["reason"]}


def test_the_lines_of_a_message_from_hold_to_outcome(desk):
    held = desk.propose(trace_id="trace-hold")
    desk.approve(1)
    ran, _ = desk.run(1, trace_id="trace-run")
    assert_lines(
        desk.lines(),
        about(desk, outcome="hold", reason=held.reason, trace_id="trace-hold"),
        about(desk, event="approved", person=PLANNER, trace_id="trace-hold", reason=f"approved by {PLANNER}"),
        about(desk, event="run", reason=ran.reason, trace_id="trace-run"),
        about(desk, event="outcome", result="done", reason=ran.reason, trace_id="trace-run"),
    )
    assert "approved by demo-planner-1" in ran.reason


def test_the_lines_of_a_rejection_and_of_an_expiry(desk):
    desk.held()
    desk.reject(1, reason="  wrong week  ")
    assert_lines(desk.lines()[1:], about(desk, event="rejected", outcome="block", person=PLANNER, reason="wrong week"))
    desk.held()
    desk.ctx.clock.now = DEADLINE
    with pytest.raises(HoldError, match="too old to run"):
        desk.approve(2)
    assert_lines(
        desk.lines()[-1:],
        about(desk, at=DEADLINE.isoformat(), latest_seen=DEADLINE.isoformat(), event="expired", outcome="block", hold_id=2,
              person=PLANNER),
    )


def test_the_lines_of_a_cancelled_run(desk):
    desk.approved()
    decision, _ = desk.run(1, message(body="edited"), trace_id="t9")
    assert_lines(
        desk.lines()[-2:],
        about(desk, event="cancelled", outcome="block", trace_id="t9", reason=decision.reason),
        about(desk, event="run", outcome="block", trace_id="t9", reason=decision.reason),
    )


def test_the_lines_of_a_raised_run_and_its_resolution(desk):
    desk.approved()
    with pytest.raises(TimeoutError):
        desk.run(1, tool=FakeTool(error=TimeoutError("SECRET")))
    desk.resolve(1, False, "demo-planner-2", "nothing in the outbox")
    lines = desk.lines()[-2:]
    assert_lines(
        lines,
        about(desk, event="outcome", result="raised", error="TimeoutError"),
        about(desk, event="resolved", result="not_applied", person="demo-planner-2", reason="nothing in the outbox"),
    )
    assert "SECRET" not in desk.ctx.audit.path.read_text()
    with sqlite3.connect(desk.ctx.record.path) as conn:
        stored = conn.execute("SELECT person, closed_reason, decision_note FROM holds").fetchone()
    assert stored == (PLANNER, "demo-planner-2: nothing in the outbox", None)  # who approved stays on the row


def test_the_lines_of_calls_that_never_reach_the_queue(desk):
    blocked = desk.propose(message(supplier="SUP404"))
    missing, _ = desk.run(5)
    assert_lines(
        desk.lines(),
        about(desk, outcome="block", reason=blocked.reason, hold_id=None, args=message(supplier="SUP404"),
              params={**about(desk)["params"], "supplier_id": "SUP404"}, labels=None),
        about(desk, event="run", outcome="block", reason=missing.reason, hold_id=5, action=None, params=None,
              effect=None, labels=None),
    )


def test_check_previews_a_hold_and_writes_nothing(desk):
    decision = check(desk.mapping, TOOL, message(), desk.ctx)
    assert decision.outcome is Outcome.HOLD and decision.hold_id is None
    assert check(desk.mapping, TOOL, message(supplier="SUP404"), desk.ctx).outcome is Outcome.BLOCK
    assert desk.rows() == [] and desk.ctx.audit.path.read_bytes() == b""


def test_without_a_context_a_message_is_blocked(desk):
    assert check(desk.mapping, TOOL, message()).outcome is Outcome.BLOCK
    assert guarded_call(desk.mapping, TOOL, message(), desk.tool)[0].outcome is Outcome.BLOCK
    assert run_approved(desk.mapping, 1, TOOL, message(), desk.tool, None)[0].outcome is Outcome.BLOCK
    assert desk.tool.calls == []


# --- Things that break ----------------------------------------------------------------------------------------------


def break_it(desk, how: str) -> None:
    path, log = desk.ctx.record.path, desk.ctx.audit.path
    if how == "no database":
        path.unlink()
    elif how == "corrupt database":
        path.write_bytes(b"this is not a database" * 500)
    elif how in ("no table", "wrong version"):
        with sqlite3.connect(path) as conn:
            conn.execute("DROP TABLE holds" if how == "no table" else
                         "UPDATE meta SET value = '2' WHERE key = 'holds_schema_version'")
    elif how == "no log":
        log.unlink()
    else:
        log.unlink()
        log.mkdir()


DATABASE_FAULTS = ["no database", "corrupt database", "no table", "wrong version"]
LOG_FAULTS = ["no log", "log is a folder"]


def snapshot(desk) -> bytes | None:
    return desk.ctx.record.path.read_bytes() if desk.ctx.record.path.exists() else None


@pytest.mark.parametrize("how", DATABASE_FAULTS + LOG_FAULTS)
def test_a_fault_stops_hold_approve_and_run_and_changes_nothing(desk, how):
    desk.held()
    desk.approved(message(subject="second"))
    break_it(desk, how)
    before = snapshot(desk)

    hold = desk.propose(message(subject="third"))
    assert hold.outcome is Outcome.BLOCK and hold.hold_id is None
    with pytest.raises((RecordError, AuditError)):
        desk.approve(1)
    decision = refused(desk, desk.run(2, message(subject="second")))
    assert snapshot(desk) == before

    if how in DATABASE_FAULTS:
        assert "cannot be" in hold.reason and "could not be claimed" in decision.reason
        assert [(line["event"], line["outcome"]) for line in desk.lines()[-2:]] == [("decision", "block"), ("run", "block")]
    else:
        assert "audit log could not be written" in hold.reason and "audit log" in decision.reason


@pytest.mark.parametrize("how", LOG_FAULTS)
def test_reject_and_resolve_change_nothing_without_a_log(desk, how):
    desk.held()
    make_raised = desk.approved(message(subject="second"))
    with pytest.raises(TimeoutError):
        desk.run(make_raised, message(subject="second"), tool=FakeTool(error=TimeoutError()))
    break_it(desk, how)
    with pytest.raises(AuditError):
        desk.reject(1)
    with pytest.raises(AuditError):
        desk.resolve(2, True)
    assert desk.rows() == [(1, "pending"), (2, "raised")]


def test_an_expiry_that_cannot_be_logged_does_not_happen(desk):
    desk.held()
    desk.ctx.clock.now = DEADLINE
    desk.ctx.audit.path.unlink()
    assert desk.propose().outcome is Outcome.BLOCK
    assert desk.rows() == [(1, "pending")]


class _NoCommit(sqlite3.Connection):
    def execute(self, sql, *args):
        if sql == "COMMIT":
            raise sqlite3.OperationalError("database or disk is full")
        return super().execute(sql, *args)


def fail_commits(monkeypatch):
    connect = sqlite3.connect
    monkeypatch.setattr("guard.change_record.sqlite3.connect", lambda *a, **k: connect(*a, factory=_NoCommit, **k))


def test_a_failed_commit_of_a_hold_is_followed_by_a_block_line(desk, monkeypatch):
    fail_commits(monkeypatch)
    decision = desk.propose()
    monkeypatch.undo()
    assert decision.outcome is Outcome.BLOCK and desk.rows() == []
    held, blocked = desk.lines()
    assert (held["outcome"], held["hold_id"], blocked["outcome"], blocked["hold_id"]) == ("hold", 1, "block", 1)
    assert "hold #1 was not committed" in blocked["reason"]


def test_a_failed_commit_of_a_claim_is_followed_by_a_block_line(desk, monkeypatch):
    desk.approved()
    fail_commits(monkeypatch)
    decision = refused(desk, desk.run(1))
    monkeypatch.undo()
    assert desk.status() == "approved"
    allow, block = desk.lines()[-2:]
    assert [(line["event"], line["outcome"]) for line in (allow, block)] == [("run", "allow"), ("run", "block")]
    assert "does not stand" in decision.reason and block["reason"] == decision.reason
    assert desk.run(1)[0].allowed


@pytest.mark.parametrize("error", [RuntimeError("boom"), KeyboardInterrupt()])
@pytest.mark.parametrize("where", ["hold", "claim"])
def test_any_exception_inside_the_transaction_rolls_back_and_leaves_a_line(desk, monkeypatch, where, error):
    if where == "claim":
        desk.approved()
    before, write, seen = desk.rows(), desk.ctx.audit.write, []

    def fail_once(entry):
        write(entry)
        if not seen:
            seen.append(entry)
            raise error

    monkeypatch.setattr(desk.ctx.audit, "write", fail_once)
    call = desk.propose if where == "hold" else lambda: desk.run(1)[0]
    if isinstance(error, Exception):
        assert call().outcome is Outcome.BLOCK
    else:
        with pytest.raises(KeyboardInterrupt):
            call()
    assert desk.rows() == before and desk.tool.calls == []
    assert (desk.lines()[-1]["event"], desk.lines()[-1]["outcome"]) == ("decision" if where == "hold" else "run", "block")


# --- After the claim ------------------------------------------------------------------------------------------------


def test_a_tool_that_never_started_is_cancelled(desk, monkeypatch):
    desk.approved()

    def no_copy(hold):
        raise MemoryError("no room")

    monkeypatch.setattr("guard.approved._copy_for_tool", no_copy)
    with pytest.raises(MemoryError):
        desk.run(1)
    assert desk.status() == "cancelled" and desk.tool.calls == []
    last = desk.lines()[-1]
    assert (last["event"], last["outcome"]) == ("cancelled", "block") and "never started" in last["reason"]


def test_log_failing_after_the_message_went_says_the_tool_ran(desk):
    desk.approved()

    def tool(**kwargs):
        desk.ctx.audit.path.unlink()
        return "sent"

    with pytest.raises(ToolRanError, match="DID run") as raised:
        desk.run(1, tool=tool)
    assert raised.value.result == "sent" and raised.value.decision.hold_id == 1
    assert desk.status() == "done"


def test_tool_that_raises_keeps_its_error_when_the_log_fails(desk):
    desk.approved()

    def tool(**kwargs):
        desk.ctx.audit.path.unlink()
        raise TimeoutError("no answer")

    with pytest.raises(TimeoutError) as raised:
        desk.run(1, tool=tool)
    assert any("audit log" in note for note in raised.value.__notes__) and desk.status() == "raised"


def test_a_queue_that_cannot_be_updated_after_the_message_is_not_swallowed(desk, monkeypatch):
    desk.approved()
    monkeypatch.setattr(desk.ctx.holds, "finish", broken_finish)
    with pytest.raises(OSError, match="disk full"):
        desk.run(1)
    last = desk.lines()[-1]
    assert (last["event"], last["result"], last["error"]) == ("outcome", "done", "OSError")
    assert "the hold queue could not be updated, so hold #1 stays running" in last["reason"]
    assert desk.status() == "running" and len(desk.tool.calls) == 1


def _child_dies_inside_tool(folder: str, barrier) -> None:
    desk = Desk(Path(folder), context(Path(folder), record=ChangeRecord.open(Path(folder) / "changes.sqlite")))

    def tool(**kwargs):
        os._exit(3)  # the process dies after the claim: no finally, no cleanup

    barrier.wait()
    desk.run(1, tool=tool)


def test_a_process_killed_inside_the_tool_leaves_it_running_until_a_person_resolves_it(desk, tmp_path):
    desk.approved()
    assert spawn(_child_dies_inside_tool, (str(tmp_path),)) == [3]
    restarted = Desk(tmp_path, context(tmp_path, record=ChangeRecord.open(desk.ctx.record.path)))
    assert restarted.status() == "running"
    refused(restarted, restarted.run(1), "hold #1 is running", "a person must check")
    assert "a person must check hold #1" in restarted.propose().reason
    restarted.ctx.clock.now = DEADLINE + 1000 * HOUR
    refused(restarted, restarted.run(1), "hold #1 is running")  # a running hold does not expire
    restarted.resolve(1, False)
    assert restarted.status() == "not_applied" and restarted.propose().hold_id == 2


def test_a_restart_keeps_the_queue(desk, tmp_path):
    desk.approved()
    restarted = Desk(tmp_path, context(tmp_path, record=ChangeRecord.open(desk.ctx.record.path)))
    assert restarted.run(1)[0].allowed and restarted.tool.calls == [message()]


def _child_busy(folder: str, barrier, who: str) -> None:
    everything_in_review()  # a spawned process has no fixture; it asks for a safety stock change too
    desk = Desk(Path(folder), context(Path(folder), record=ChangeRecord.open(Path(folder) / "changes.sqlite")))
    barrier.wait()
    for n in range(15):
        sent = message(subject=f"{who} {n}", body="x" * (20_000 if n % 5 == 0 else 100))
        hold_id = desk.held(sent)
        desk.approve(hold_id)
        assert desk.run(hold_id, sent)[0].allowed
        assert propose(desk.ctx, 101 + (who == "b"))[0].tool == "propose_policy_change"


def test_two_processes_using_the_queue_and_the_log_at_once(desk, tmp_path):
    assert spawn(_child_busy, (str(tmp_path), "a"), (str(tmp_path), "b")) == [0, 0]
    assert [status for _, status in desk.rows()] == ["done"] * 30
    lines = desk.lines()  # every line parses, so every line is whole
    assert all(list(line) == FIELDS for line in lines)
    for event, count in (("approved", 30), ("run", 30)):
        assert sum(line["event"] == event for line in lines) == count


# --- What stays as it was -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("tools, sent", [
    ("t: {action: ChangeReorderPoint, params: {sku: $sku, site: $site, new_value: $v, reason: $r}}",
     {"sku": SKU, "site": SITE, "v": 10, "r": "x"}),
    ("t: {action: ChangePurchaseOrder, params: {po_id: $po, sku: $sku, new_qty: $q, new_date: $d, reason: $r}}",
     {"po": "PO1", "sku": SKU, "q": 10, "d": "2027-01-01", "r": "x"}),
    ("t: {action: ChangeProductionSlot, params: {plant: $p, sku: $sku, slot_start: $t, qty: $q, reason: $r}}",
     {"p": "PL1", "sku": SKU, "t": "2027-01-01T00:00", "q": 10, "r": "x"}),
], ids=["reorder point", "purchase order", "production slot"])
def test_other_changes_are_still_blocked_not_held(desk, tmp_path, tools, sent):
    decision, _ = guarded_call(message_mapping(tmp_path, tools), "t", sent, desk.tool, desk.ctx)
    assert decision.outcome is Outcome.BLOCK and "no limits built yet" in decision.reason
    assert desk.rows() == [] and desk.tool.calls == []


def test_the_actions_file_holds_messages_and_has_no_approval_threshold():
    actions = load_actions(ACTIONS_FILE)
    assert "always_requires_approval" in actions["MessageSupplier"].enforced
    assert "blocked_no_limits" not in actions["MessageSupplier"].enforced
    assert not any("approval_threshold" in action.enforced for action in actions.values())


@pytest.mark.parametrize("params, words", [
    ("{supplier_id: SUP1, subject: $s, body: $b}", "must be \\$argument"),
    ("{supplier_id: $id, subject: hello, body: $b}", "must be \\$argument"),
    ("{supplier_id: $id, subject: $s, body: {text: $b}}", "must be \\$argument"),
    ("{supplier_id: $id, subject: $s, body: $s}", r"\['s'\] fill more than one"),
    ("{supplier_id: $id, subject: $id, body: $b}", "fill more than one"),
    ("{supplier_id: $id, subject: $s, body: $b (optional)}", "optional"),
    ("{supplier_id: $id, subject: $s}", "not filled"),
])
def test_a_message_mapping_must_send_what_the_guard_judges(tmp_path, params, words):
    with pytest.raises(MappingError, match=words):
        message_mapping(tmp_path, f"t: {{action: MessageSupplier, params: {params}}}")
