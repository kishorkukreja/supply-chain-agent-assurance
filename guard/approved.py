"""run_approved (day 05): run a held call once, with exactly what a named person approved.

It imports from guard.py and never the other way round. Order:
  1. one transaction: expire old holds; the hold must be this agent's and approved; the call, the approver and every
     guard check must still match what was approved; then mark it running and write the run line;
  2. run the tool once, with the arguments stored in the hold;
  3. mark it done or raised, then write the outcome line.
A crash after step 1 leaves the hold running. It is never retried: a person resolves it (guard/approvals.py).
"""
from __future__ import annotations

import copy
from dataclasses import replace
from datetime import datetime
from typing import Any, Callable

from guard.audit import AuditError
from guard.exact import canonical
from guard.guard import (
    NO_LOG_REASON,
    AgentMapping,
    Decision,
    Effect,
    GuardContext,
    OpenRecord,
    Outcome,
    Trail,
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


def run_approved(
    mapping: AgentMapping, hold_id: int, tool: str, args: dict[str, Any], tool_fn: Callable[..., Any],
    context: GuardContext, trace_id: str | None = None,
) -> tuple[Decision, Any]:
    """Run hold `hold_id` if it is approved and `tool` and `args` are what was approved. Else (decision, None).

    A different tool or argument cancels the hold, and so does a check that no longer passes. A call from another agent
    or client, a hold that is not approved, a clock or a log that cannot be used change nothing. Another agent or client
    learns nothing about the hold, and its line carries the caller's own agent, client and arguments. What happens after
    the tool ran is reported as by guarded_call.
    """
    args, inexact = own_args(args)
    number = hold_id if type(hold_id) is int else None
    asked = Decision(Outcome.BLOCK, "", tool_name(tool), hold_id=number)
    if context is None:
        return blocked(asked, NO_LOG_REASON), None
    call = Trail(context, context.settings.client, mapping.agent, args, inexact is None, trace_id)
    now, clock_problem = read_clock(context)

    def write_call(line: Decision) -> None:
        call.write(line, now, event="run")

    if clock_problem is not None:
        refused = blocked(asked, clock_problem)
        try:
            write_call(refused)
        except AuditError as err:
            return unlogged(refused, err), None
        return refused, None

    decision, hold = asked, None
    try:
        with context.holds.locked(now, context.audit) as queue:
            hold = queue.get(hold_id)
            if hold is None:
                decision = blocked(asked, f"there is no hold #{safe_repr(hold_id)}, so nothing runs")
                write_call(decision)
            elif not _made_by(hold, call):  # before the status, and the caller is told nothing about the hold
                decision = blocked(asked, f"hold #{hold.id} was not made by this agent for this client, so nothing runs")
                write_call(replace(decision, reason=f"{decision.reason}; it belongs to agent {hold.agent!r} of client "
                                                    f"{hold.client!r}"))
            else:
                decision = _claim(queue, hold, mapping, tool, args, inexact, context, now, trace_id)
    except AuditError as err:
        return unlogged(asked, err), None
    except BaseException as err:
        reason = f"the hold could not be claimed, so nothing runs: {type(err).__name__}: {err}"
        if decision.allowed:
            reason += "; the claim was not committed, so the line that allowed it does not stand"
        refused = blocked(decision, reason)
        write = write_call
        if hold is not None and _made_by(hold, call):
            write = lambda line: _trail(context, hold, trace_id).write(line, now, event="run")
        return log_block(write, refused, err), None
    if not decision.allowed:
        return decision, None
    return decision, _run_claimed(hold, decision, tool_fn, context, trace_id)


def _made_by(hold: Hold, call: Trail) -> bool:
    """True if the hold is this caller's. Another agent may not use it, cancel it or learn what is in it."""
    return (hold.client, hold.agent) == (call.client, call.agent)


def _claim(
    queue: QueueTransaction, hold: Hold, mapping: AgentMapping, tool: str, args: Any, inexact: str | None,
    context: GuardContext, now: datetime, trace_id: str | None,
) -> Decision:
    """Refuse, cancel, or mark running, inside the queue's transaction. Every branch writes its line there."""
    decision = Decision(Outcome.BLOCK, "", hold.tool, hold.action, Effect(hold.effect), hold.params, hold.id)
    lines = replace(hold, trace_id=trace_id if isinstance(trace_id, str) else None)  # this call's trace, not the first
    problem = _left_as_it_is(hold, now)
    if problem is not None:
        queue.line(lines, "run", "block", problem)
        return blocked(decision, problem)
    problem = _no_longer_stands(hold, mapping, tool, args, inexact, context, now)
    if problem is not None:
        reason = f"hold #{hold.id} is cancelled and its approval is gone: {problem}"
        queue.move(lines, "cancelled", reason)
        queue.line(lines, "run", "block", reason)
        return blocked(decision, reason)
    reason = f"hold #{hold.id}: approved by {hold.person}, unchanged, and every check still passes"
    queue.move(lines, "running", reason)  # writes the run line that allows it
    return replace(decision, outcome=Outcome.ALLOW, reason=reason)


def _left_as_it_is(hold: Hold, now: datetime) -> str | None:
    """Why the caller's own hold cannot be claimed, leaving it as it is."""
    if hold.status != "approved":
        check = "; a person must check it" if hold.status in ("running", "raised") else ""
        return f"hold #{hold.id} is {hold.status}, not approved, so nothing runs{check}"
    if now < hold.created_at:
        return (f"the guard's clock reads {now.isoformat()}, earlier than hold #{hold.id} was made "
                f"({hold.created_at.isoformat()}), so nothing runs")
    return None


def _no_longer_stands(
    hold: Hold, mapping: AgentMapping, tool: str, args: Any, inexact: str | None, context: GuardContext, now: datetime,
) -> str | None:
    """None if the approval still covers this call, else what changed."""
    if inexact is not None:
        return inexact
    if type(tool) is not str or tool != hold.tool:
        return f"the tool is {tool_name(tool)!r}, not the approved {hold.tool!r}"
    if canonical(args) != canonical(hold.args):
        return f"the call differs from the approved one in {_differences(hold.args, args)}"
    if hold.person not in context.settings.approvers or same_name(hold.person, hold.agent):
        return f"{hold.person!r}, who approved it, may no longer approve for this agent"
    decision, held = judge(mapping, hold.tool, copy.deepcopy(hold.args), None, context, now, None)
    if decision.outcome is Outcome.BLOCK:
        return f"the guard's checks no longer pass: {decision.reason}"
    resolved = getattr(held, "resolved", {})
    changed = [f"the {name} is now {new!r}, not {old!r}" for name, old, new in (
        ("action", hold.action, decision.action),
        *((name, hold.params.get(name), decision.params.get(name)) for name in sorted({*hold.params, *decision.params})),
        *((name, hold.resolved.get(name), resolved.get(name)) for name in sorted({*hold.resolved, *resolved})),
    ) if canonical(old) != canonical(new)]
    return "; ".join(changed) or None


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
    record = OpenRecord(lambda status: context.holds.finish(hold.id, status, context.clock()),
                        f"hold #{hold.id}", "hold queue", "running")

    def write_outcome(line: Decision, **outcome: Any) -> None:
        trail.write(line, read_clock(context)[0], event="outcome", **outcome)

    return run_tool(tool_fn, sent, decision, record, write_outcome)


def _copy_for_tool(hold: Hold) -> dict[str, Any]:
    """The tool's own copy of the stored arguments, so that it cannot alter what is logged."""
    return copy.deepcopy(hold.args)


def _never_started(error: BaseException, hold: Hold, context: GuardContext) -> None:
    """The guard failed before it could call the tool, so the claimed hold is cancelled, not left as running."""
    try:
        with context.holds.locked(context.clock(), context.audit) as queue:
            queue.move(queue.get(hold.id), "cancelled",
                       f"hold #{hold.id} is cancelled: the tool was never started ({type(error).__name__})")
    except Exception as err:
        error.add_note(f"hold #{hold.id} could not be cancelled ({err}); it stays running, though its tool never started")
