"""The month's cuts, for a person who looks at a held cut (day 09). Read only, and worked out when `show` prints it.

A cut is one that lowers a safety stock level. Three parts add up to the month's total, and a held cut adds its own:

  made      the cuts of this month's run that are in the change record and not `not_applied`, each at the stock value
            stored with it. A running or raised hold has a row, so it is counted here and only here.
  waiting   other holds of this client that are pending, not too old, and cut a safety stock level
  approved  other holds of this client that are approved, and cut a safety stock level

Everything comes from the change record and the hold queue on the connection and transaction `show` already has, and from
numbers the guard stored itself. Nothing the agent wrote in words is read. A part that cannot be worked out says so and
names the change or hold, and no total or partial sum is made from it. Nothing here changes an approval or a limit.
"""
from __future__ import annotations

import math

from guard.change_record import RecordError, cuts_in_run
from guard.holds import OPEN, Hold, HoldError, QueueTransaction, too_old
from guard.limits import run_id
from guard.settings import ClientSettings

CHANGE = "ChangeSafetyStock"
Part = float | str  # a stock value, or why it cannot be worked out


def month_cuts(queue: QueueTransaction, hold: Hold, settings: ClientSettings) -> list[tuple[str, str]]:
    """(label, text) lines for an open held cut, or none for a raise, a message or a hold that is closed."""
    if hold.action != CHANGE or hold.status not in OPEN:
        return []
    own = _cut_value(hold)
    if own is None:
        return []
    try:
        run = run_id(queue.now, settings.run_length)
    except ValueError as err:
        return [("Cuts this month", f"cannot be worked out: {err}")]
    made = _made(queue, run)
    try:
        others = [other for other in queue.open_holds() if other.client == settings.client and other.id != hold.id]
    except HoldError as err:  # a row that cannot be read: nothing of the queue can be added up
        waiting = approved = str(err)
    else:
        waiting = _sum(_cut_value(o) for o in others if o.status == "pending" and not too_old(o, queue.now))
        approved = _sum(_cut_value(o) for o in others if o.status == "approved")
    lines = [("Cuts this month, run", run), ("Cuts this month, already made", _text(made)),
             ("Cuts this month, other cuts waiting", _text(waiting)),
             ("Cuts this month, other cuts approved and not run", _text(approved))]
    parts = (made, waiting, approved)
    others_total = None if any(isinstance(part, str) for part in parts) else round(sum(parts, 0.0), 9)
    if hold.status in ("running", "raised"):
        lines.append(("Cuts this month, this hold", "not added: it has a change record row, which counts in the month it was made"))
        return [*lines, ("Cuts this month, total", _text(others_total))]
    lines.append(("Cuts this month, this hold", _text(own)))
    without = "cannot be worked out" if others_total is None else str(others_total)
    with_it = "cannot be worked out" if others_total is None or isinstance(own, str) else str(round(others_total + own, 9))
    return [*lines, ("Cuts this month, total without this hold", without), ("Cuts this month, total with this hold", with_it)]


def _made(queue: QueueTransaction, run: str) -> Part:
    try:
        cuts = cuts_in_run(queue.conn, run)
    except RecordError as err:
        return str(err)
    without = [f"change #{change_id}" for change_id, value in cuts if value is None]
    if without:
        return f"{', '.join(without)} was made before the record kept stock values, so its value is not known"
    return round(sum((value for _, value in cuts), 0.0), 9)


def _cut_value(hold: Hold) -> Part | None:
    """None when the hold is not a safety stock cut. Else its stock value, or why that cannot be worked out."""
    if hold.action != CHANGE:
        return None
    resolved, params = hold.resolved, hold.params
    current = resolved.get("current_level") if isinstance(resolved, dict) else None
    new = params.get("new_value") if isinstance(params, dict) else None
    if not all(type(level) is int and level >= 0 for level in (current, new)):
        return f"hold #{hold.id} has no usable current level or new level"
    if new >= current:
        return None
    value = hold.value_moved
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return f"hold #{hold.id} has no usable stock value"
    return float(value)


def _sum(values) -> Part:
    found = [value for value in values if value is not None]
    problems = [value for value in found if isinstance(value, str)]
    return "; ".join(problems) if problems else round(sum(found, 0.0), 9)


def _text(part: Part | None) -> str:
    if part is None:
        return "cannot be worked out"
    return f"cannot be worked out: {part}" if isinstance(part, str) else str(part)
