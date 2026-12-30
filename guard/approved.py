"""run_approved (day 05): run a held call once, with exactly what a named person approved.

It imports from guard.py and never the other way round. Order:
  0. with a `pin_check`: one transaction that finds the hold and checks it is the caller's and still approved, then
     leaves having written nothing; then the check, outside any transaction; then the clock is read again;
  1. one transaction, whose time is the clock read once its write lock is held, so the time spent waiting for the lock
     counts against the deadline: the clock must not be behind the latest time the guard has seen (guard/read_record.py),
     or the hold stays approved and nothing runs; expire old approved holds; the hold must be this agent's and approved;
     the call, the approver and every guard check must still match what was approved; for a safety stock change the limits must still pass, the current
     level must be the one the person saw and no new hold label may have appeared; then reserve the run in the change
     record, mark the hold running and write the run line;
  2. run the tool once, with the arguments stored in the hold;
  3. mark the hold, and its change row, done or raised in one transaction, then write the outcome line.
A crash after step 1 leaves the hold running. It is never retried: a person resolves it (guard/approvals.py).
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Callable

from guard.audit import AuditError
from guard.change_record import read_state, start_change
from guard.exact import canonical
from guard.guard import (
    MESSAGE_ACTION,
    NO_LOG_REASON,
    AgentMapping,
    Decision,
    Effect,
    GuardContext,
    OpenRecord,
    Outcome,
    Proposal,
    Trail,
    assess,
    blocked,
    judge,
    log_block,
    own_args,
    read_clock,
    run_tool,
    safe_repr,
    tool_name,
    unlogged,
)
from guard.holds import Hold, QueueTransaction, same_name
from guard.labels import new_hold_labels
from guard.tool_pins import PinProblem


def run_approved(
    mapping: AgentMapping, hold_id: int, tool: str, args: dict[str, Any], tool_fn: Callable[..., Any],
    context: GuardContext, trace_id: str | None = None, pin_check: Callable[[], PinProblem | None] | None = None,
    pin_logged: set[tuple[int, str, str]] | None = None,
) -> tuple[Decision, Any]:
    """Run hold `hold_id` if it is approved and `tool` and `args` are what was approved. Else (decision, None).

    A different tool or argument cancels the hold, and so does a check that no longer passes, a current level that has
    moved, or a new reason for a person. A call from another agent
    or client, a hold that is not approved, a clock or a log that cannot be used change nothing. Another agent or client
    learns nothing about the hold, and its line carries the caller's own agent, client and arguments. What happens after
    the tool ran is reported as by guarded_call.

    `pin_check` checks the hold's tool (guard/tool_pins.py). It runs once, outside any transaction, after a first look at
    the hold and before the clock is read again for the claim, so an approval that runs out meanwhile is expired and not
    run. A problem leaves the hold approved and unsent, after a second look at the hold in one transaction: one that is
    no longer approved is refused as that. Its line is written in that transaction once for each (hold id, tool, seen) in
    `pin_logged`, which the caller keeps from one try to the next, and the key is added only after the commit. None means
    the caller does not check the tool, and it is not covered.
    """
    args, inexact = own_args(args)
    number = hold_id if type(hold_id) is int else None
    asked = Decision(Outcome.BLOCK, "", tool_name(tool), hold_id=number)
    if context is None:
        return blocked(asked, NO_LOG_REASON), None
    call = Trail(context, context.settings.client, mapping.agent, args, inexact is None, trace_id)
    now, clock_problem = read_clock(context)

    if pin_check is not None and clock_problem is None:
        refused = _pin_step(context, now, hold_id, call, asked, trace_id, pin_check, pin_logged)
        if refused is not None:
            return refused, None
        now, clock_problem = read_clock(context)  # the check took time, and the claim must judge the deadline by now

    if clock_problem is not None:
        refused = blocked(asked, clock_problem)
        try:
            call.write(refused, now, event="run")
        except AuditError as err:
            return unlogged(refused, err), None
        return refused, None

    def claim(queue: QueueTransaction, hold: Hold) -> tuple[Decision, Hold]:
        return _claim(queue, hold, mapping, tool, args, inexact, context, trace_id)

    decision, hold = _in_queue(context, now, hold_id, call, asked, trace_id, claim)
    if not decision.allowed:
        return decision, None
    return decision, _run_claimed(hold, decision, tool_fn, context, trace_id)


Step = Callable[[QueueTransaction, Hold], tuple[Decision | None, Hold]]


def _in_queue(
    context: GuardContext, now: datetime, hold_id: int, call: Trail, asked: Decision, trace_id: str | None, step: Step,
) -> tuple[Decision | None, Hold | None]:
    """In one write transaction: find the hold, check it is the caller's, and let `step` act on it.

    The transaction's time is the clock read once its write lock is held (`queue.now`). Everything inside uses it: the
    expiry, the checks, the claim and the lines. `now`, an earlier reading, is only for the line of a refusal after a
    rollback. Returns the decision and the hold. The decision is None only when `step` returned None, found nothing to
    refuse and wrote nothing. Any failure rolls the transaction back and is a refusal.
    """
    decision, hold = asked, None
    try:
        with context.holds.locked(context.clock, context.audit) as queue:
            hold = queue.get(hold_id)
            if hold is None:
                decision = blocked(asked, f"there is no hold #{safe_repr(hold_id)}, so nothing runs")
                call.write(decision, queue.now, event="run")
            elif not _made_by(hold, call):  # before the status, and the caller is told nothing about the hold
                decision = blocked(asked, f"hold #{hold.id} was not made by this agent for this client, so nothing runs")
                call.write(replace(decision, reason=f"{decision.reason}; it belongs to agent {hold.agent!r} of client "
                                                    f"{hold.client!r}"), queue.now, event="run")
            else:
                stepped, hold = step(queue, hold)
                if stepped is None:
                    return None, hold
                decision = stepped
    except AuditError as err:
        return unlogged(asked, err), None
    except BaseException as err:
        reason = f"the hold could not be claimed, so nothing runs: {type(err).__name__}: {err}"
        if decision.allowed:
            reason += "; the claim was not committed, so the line that allowed it does not stand"
        refused = blocked(decision, reason)
        trail = _trail(context, hold, trace_id) if hold is not None and _made_by(hold, call) else call
        return log_block(lambda line: trail.write(line, now, event="run"), refused, err), None
    return decision, hold


def _pin_step(
    context: GuardContext, now: datetime, hold_id: int, call: Trail, asked: Decision, trace_id: str | None,
    pin_check: Callable[[], PinProblem | None], pin_logged: set[tuple[int, str, str]] | None,
) -> Decision | None:
    """The refusal, or None when the hold is the caller's, still approved, and its tool is as reviewed."""

    def look(queue: QueueTransaction, hold: Hold) -> tuple[Decision | None, Hold]:
        return _refused_as_it_is(queue, hold, trace_id), hold

    refused, hold = _in_queue(context, now, hold_id, call, asked, trace_id, look)
    if refused is not None:
        return refused
    problem = pin_check()
    if problem is None:
        return None
    return _pin_refusal(context, now, hold_id, call, asked, trace_id, problem, pin_logged)


def _pin_refusal(
    context: GuardContext, now: datetime, hold_id: int, call: Trail, asked: Decision, trace_id: str | None,
    problem: PinProblem, pin_logged: set[tuple[int, str, str]] | None,
) -> Decision:
    """Look at the hold again, in one transaction, now that the check has found a problem.

    A hold that is no longer approved (a person rejected it, or it ran out during the check) is refused as that, with
    its own line, and never described as staying approved. Otherwise the hold stays approved, and the line that says so
    is written in the same transaction, once for each tool and version seen. It is remembered only after the commit.
    """
    key = (hold_id, problem.tool, problem.seen)
    wrote = False

    def refuse(queue: QueueTransaction, hold: Hold) -> tuple[Decision, Hold]:
        nonlocal wrote
        gone = _refused_as_it_is(queue, hold, trace_id)
        if gone is not None:
            return gone, hold
        refused = blocked(_decision_of(hold), f"hold #{hold.id} stays approved and nothing runs: {problem.reason}")
        if pin_logged is None or key not in pin_logged:
            queue.line(_with_trace(hold, trace_id), "run", "block", refused.reason)
            wrote = True
        return refused, hold

    refused, hold = _in_queue(context, now, hold_id, call, asked, trace_id, refuse)
    if wrote and hold is not None and pin_logged is not None:
        pin_logged.add(key)  # the transaction committed: `_in_queue` gives no hold back when it failed
    return refused


def _made_by(hold: Hold, call: Trail) -> bool:
    """True if the hold is this caller's. Another agent may not use it, cancel it or learn what is in it."""
    return (hold.client, hold.agent) == (call.client, call.agent)


def _claim(
    queue: QueueTransaction, hold: Hold, mapping: AgentMapping, tool: str, args: Any, inexact: str | None,
    context: GuardContext, trace_id: str | None,
) -> tuple[Decision, Hold]:
    """Refuse, cancel, or mark running, inside the queue's transaction. Every branch writes its line there.

    The time is the queue's, read once the write lock was held. Returns the decision and the hold as it now stands.
    """
    refused = _refused_as_it_is(queue, hold, trace_id)
    if refused is not None:
        return refused, hold
    decision = _decision_of(hold)
    lines = _with_trace(hold, trace_id)
    found = _recheck(queue, hold, mapping, tool, args, inexact, context)
    if found.judged is not None:  # a safety stock change: the run line carries what was worked out now
        decision = replace(decision, labels=found.judged.labels, measures=found.judged.measures)
    now_lines = replace(lines, labels=decision.labels)
    if found.problem is not None:
        reason = f"hold #{hold.id} is cancelled and its approval is gone: {found.problem}"
        queue.move(lines, "cancelled", reason)
        queue.line(now_lines, "run", "block", reason, measures=decision.measures)
        return blocked(decision, reason), hold
    reason = f"hold #{hold.id}: approved by {hold.person}, unchanged, and every check still passes"
    change_id = None
    if found.proposal is not None:
        p = found.proposal
        change_id = start_change(queue.conn, p.sku, p.site, p.run, found.current_level, p.new_value, hold.tool, queue.now,
                                 value=found.judged.measures["value_moved"])
    claimed = queue.move(now_lines, "running", reason, change_id=change_id, measures=decision.measures)  # writes the run line
    return replace(decision, outcome=Outcome.ALLOW, reason=reason), claimed


def _decision_of(hold: Hold) -> Decision:
    return Decision(Outcome.BLOCK, "", hold.tool, hold.action, Effect(hold.effect), hold.params, hold.id, hold.labels)


def _own_trace(trace_id: str | None) -> str | None:
    return trace_id if isinstance(trace_id, str) else None


def _with_trace(hold: Hold, trace_id: str | None) -> Hold:
    """The hold with this call's trace, not the first one, for the lines of this call."""
    return replace(hold, trace_id=_own_trace(trace_id))


def _refused_as_it_is(queue: QueueTransaction, hold: Hold, trace_id: str | None) -> Decision | None:
    """The refusal, with its line, if the caller's own hold cannot be claimed and is left as it is. Else None."""
    problem = _left_as_it_is(hold, queue.now)
    if problem is None:
        return None
    queue.line(_with_trace(hold, trace_id), "run", "block", problem)
    return blocked(_decision_of(hold), problem)


def _left_as_it_is(hold: Hold, now: datetime) -> str | None:
    """Why the caller's own hold cannot be claimed, leaving it as it is."""
    if hold.status != "approved":
        check = "; a person must check it" if hold.status in ("running", "raised") else ""
        return f"hold #{hold.id} is {hold.status}, not approved, so nothing runs{check}"
    if now < hold.created_at:
        return (f"the guard's clock reads {now.isoformat()}, earlier than hold #{hold.id} was made "
                f"({hold.created_at.isoformat()}), so nothing runs")
    return None


@dataclass(frozen=True)
class _Recheck:
    """What running every check again found."""

    problem: str | None = None  # why the approval no longer covers this call
    judged: Decision | None = None  # a safety stock change as judged now, with its labels and measures
    proposal: Proposal | None = None  # set, with current_level, when a run is to be reserved
    current_level: int | None = None


def _recheck(
    queue: QueueTransaction, hold: Hold, mapping: AgentMapping, tool: str, args: Any, inexact: str | None,
    context: GuardContext,
) -> _Recheck:
    """Check that the approval still covers this call, with the current mapping, data and change record."""
    problem = _call_changed(hold, tool, args, inexact, context)
    if problem is not None:
        return _Recheck(problem)
    decision, held = judge(mapping, hold.tool, copy.deepcopy(hold.args), None, context, queue.now, None)
    if decision.outcome is Outcome.BLOCK:
        return _Recheck(f"the guard's checks no longer pass: {decision.reason}")
    proposal = held if isinstance(held, Proposal) else None
    resolved = hold.resolved if proposal is not None else getattr(held, "resolved", {})
    changed = [f"the {name} is now {new!r}, not {old!r}" for name, old, new in (
        ("action", hold.action, decision.action),
        *((name, hold.params.get(name), decision.params.get(name)) for name in sorted({*hold.params, *decision.params})),
        *((name, hold.resolved.get(name), resolved.get(name)) for name in sorted({*hold.resolved, *resolved})),
    ) if canonical(old) != canonical(new)]
    if changed or proposal is None:
        return _Recheck("; ".join(changed) or None)
    return _recheck_change(queue, hold, proposal, decision, context, mapping.team)


def _call_changed(hold: Hold, tool: str, args: Any, inexact: str | None, context: GuardContext) -> str | None:
    """None if this is the approved call and the approver may still approve it."""
    if inexact is not None:
        return inexact
    if type(tool) is not str or tool != hold.tool:
        return f"the tool is {tool_name(tool)!r}, not the approved {hold.tool!r}"
    if canonical(args) != canonical(hold.args):
        return f"the call differs from the approved one in {_differences(hold.args, args)}"
    if hold.person not in context.settings.approvers or same_name(hold.person, hold.agent):
        return f"{hold.person!r}, who approved it, may no longer approve for this agent"
    return None


def _recheck_change(
    queue: QueueTransaction, hold: Hold, proposal: Proposal, decision: Decision, context: GuardContext, team: str,
) -> _Recheck:
    """The limits against the record as it is now, the level and stock value the person saw, and no new reason for a person.

    The value may be lower than the one approved, never higher: a change of the unit cost cannot make a move bigger than
    the one a person looked at.

    A new reason is a hold label the hold was made without, or one more outside document on `outside_document_read`
    (guard.labels.new_hold_labels). Reads are counted up to the time the hold was made, so a document read after that
    time does not cancel the approval here: asking the same change again does (guard._hold_change). A label that has
    gone, or a new automatic one, changes nothing. The reviews are read on the queue's own connection,
    as they stood when the hold was made.
    """
    state = read_state(queue.conn, proposal.sku, proposal.site, proposal.run, context.data.level_as_of)
    judged, current = assess(context, proposal, state, decision, agent=hold.agent, team=team, conn=queue.conn,
                             asked_at=hold.created_at)
    if judged.outcome is Outcome.BLOCK:
        return _Recheck(f"the guard's checks no longer pass: {judged.reason}", judged)
    approved_level = hold.resolved.get("current_level")
    if current != approved_level:
        return _Recheck(f"the current level is now {current}, not the {approved_level} the approval was given for; ask "
                        "again", judged)
    value, seen = judged.measures["value_moved"], hold.value_moved
    if seen is None or value > seen:
        was = "the approval has no stock value on record" if seen is None else f"the approval was given for {seen}"
        return _Recheck(f"the stock value of this move is now {value}, and {was}; ask again", judged)
    new = new_hold_labels(hold.labels, judged.labels)
    if new:
        named = "; ".join(f"{label['name']}: {label['reason']}" for label in new)
        return _Recheck(f"there is a new reason for a person that the approval did not cover ({named}); ask again", judged)
    return _Recheck(judged=judged, proposal=proposal, current_level=current)


def _differences(approved: dict[str, Any], sent: Any) -> str:
    if type(sent) is not dict:
        return "its arguments, which are not a mapping"
    names = sorted(
        name for name in {*approved, *sent}
        if name not in approved or name not in sent or canonical(approved[name]) != canonical(sent[name])
    )
    return ", ".join(repr(name) for name in names)


def _trail(context: GuardContext, hold: Hold, trace_id: str | None) -> Trail:
    return Trail(context, hold.client, hold.agent, hold.args, True, trace_id)


def _run_claimed(
    hold: Hold, decision: Decision, tool_fn: Callable[..., Any], context: GuardContext, trace_id: str | None,
) -> Any:
    """The hold is running and committed. Send the tool the stored arguments, once."""
    try:
        sent = _copy_for_tool(hold)
    except BaseException as err:
        _never_started(err, hold, context)
        raise
    trail = _trail(context, hold, trace_id)
    row = f"hold #{hold.id}" if hold.action == MESSAGE_ACTION else f"hold #{hold.id} (change #{hold.change_id})"
    record = OpenRecord(lambda status: context.holds.finish(hold.id, status, context.clock()), row, "hold queue", "running")

    def write_outcome(line: Decision, **outcome: Any) -> None:
        trail.write(line, read_clock(context)[0], event="outcome", change_id=hold.change_id, **outcome)

    return run_tool(tool_fn, sent, decision, record, write_outcome)


def _copy_for_tool(hold: Hold) -> dict[str, Any]:
    """The tool's own copy of the stored arguments, so that it cannot alter what is logged."""
    return copy.deepcopy(hold.args)


def _never_started(error: BaseException, hold: Hold, context: GuardContext) -> None:
    """The guard failed before it could call the tool, so the claimed hold is cancelled, not left as running."""
    try:  # records what already happened, like finish: a clock that is behind does not stop it
        with context.holds.locked(context.clock, context.audit, check_clock=False) as queue:
            queue.move(queue.get(hold.id), "cancelled",
                       f"hold #{hold.id} is cancelled: the tool was never started ({type(error).__name__})")
    except Exception as err:
        error.add_note(f"hold #{hold.id} could not be cancelled ({err}); it stays running, though its tool never started")
