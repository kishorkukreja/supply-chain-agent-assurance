"""The month's cuts, for a person who looks at a held cut (day 09). Read only, and worked out when `show` prints it.

A cut is one that lowers a safety stock level. Only one change can run for an item and site in a month, so each item and
site counts once. Three parts add up to the month's total, and a held cut adds its own:

  made      the cuts of this month's run that are in the change record and not `not_applied`, each at the stock value
            stored with it. A running or raised hold has a row, so it is counted here and only here.
  waiting   other holds of this client that are pending, not too old, and cut a safety stock level
  approved  other holds of this client that are approved, and cut a safety stock level

Of the other holds, one is left out when its item and site already changed this month (a raise counts too) or is the
shown hold's own. Of the rest, only the largest cut for each item and site counts, over waiting and approved together,
under its own status, and the approved one on equal values. The part says how many cuts were left out, and why.
A hold left out for the first reason is not asked for its value. If one of the holds of a counted item and site has no
usable value, or a cut has no usable item or site, the part says it cannot be worked out and names the hold.

Everything comes from the change record and the hold queue on the connection and transaction `show` already has, and from
numbers the guard stored itself. Nothing the agent wrote in words is read. A part that cannot be worked out says so and
names the change or hold, and no total or partial sum is made from it. Nothing here changes an approval or a limit.
"""
from __future__ import annotations

import math

from guard.change_record import RecordError, changed_pairs, cuts_in_run
from guard.holds import OPEN, Hold, HoldError, QueueTransaction, too_old
from guard.limits import run_id
from guard.settings import ClientSettings

CHANGE = "ChangeSafetyStock"
Part = float | str  # a stock value, or why it cannot be worked out
Pair = tuple[str, str]  # an item and a site, compared exactly as the change record does


def month_cuts(queue: QueueTransaction, hold: Hold, settings: ClientSettings) -> list[tuple[str, str]]:
    """(label, text) lines for an open held cut, or none for a raise, a message or a hold that is closed."""
    if hold.action != CHANGE or hold.status not in OPEN:
        return []
    cut = _cut(hold)
    if cut is None:
        return []
    own = cut if isinstance(cut, str) else _value(hold)
    own_pair = None if isinstance(cut, str) else cut
    try:
        run = run_id(queue.now, settings.run_length)
    except ValueError as err:
        return [("Cuts this month", f"cannot be worked out: {err}")]
    made = _made(queue, run)
    left_out = 0
    try:
        others = [other for other in queue.open_holds() if other.client == settings.client and other.id != hold.id]
        others = [o for o in others if (o.status == "pending" and not too_old(o, queue.now)) or o.status == "approved"]
        changed = changed_pairs(queue.conn, run)
    except (HoldError, RecordError) as err:  # nothing of the queue or the month's changes can be added up
        waiting = approved = str(err)
        changed = set()
    else:
        waiting, approved, left_out = _others(others, changed | ({own_pair} if own_pair else set()))
    lines = [("Cuts this month, run", run), ("Cuts this month, already made", _text(made)),
             ("Cuts this month, other cuts waiting", _text(waiting)),
             ("Cuts this month, other cuts approved and not run", _text(approved))]
    if left_out:
        lines.append(("Cuts this month, other cuts left out", f"{left_out}: only one change can run for an item and site "
                      "in a month, so a cut for an item and site that already changed, or that is asked for again, counts "
                      "once, at its largest value"))
    parts = (made, waiting, approved)
    others_total = None if any(isinstance(part, str) for part in parts) else round(sum(parts, 0.0), 9)
    if hold.status in ("running", "raised"):
        lines.append(("Cuts this month, this hold", "not added: it has a change record row, which counts in the month it was made"))
        return [*lines, ("Cuts this month, total", _text(others_total))]
    if own_pair in changed:
        lines.append(("Cuts this month, this hold", "not added: this item and site already changed this month, and only one "
                      "change can run for an item and site in a month"))
        return [*lines, ("Cuts this month, total", _text(others_total))]
    lines.append(("Cuts this month, this hold", _text(own)))
    without = "cannot be worked out" if others_total is None else str(others_total)
    with_it = "cannot be worked out" if others_total is None or isinstance(own, str) else str(round(others_total + own, 9))
    return [*lines, ("Cuts this month, total without this hold", without), ("Cuts this month, total with this hold", with_it)]


def _others(others: list[Hold], skipped: set[Pair]) -> tuple[Part, Part, int]:
    """The waiting and approved parts, and how many usable cuts were left out. A `skipped` pair's value is not looked at."""
    cuts = [(other, cut) for other in others if (cut := _cut(other)) is not None]
    looked_at = [(other.status, cut, cut if isinstance(cut, str) else _value(other)) for other, cut in cuts if cut not in skipped]
    usable = [one for one in looked_at if not isinstance(one[2], str)]
    by_size = sorted(usable, key=lambda one: (one[2], one[0] == "approved"))
    largest = {pair: (status, value) for status, pair, value in by_size}  # the last one of a pair stays

    def part(wanted: str) -> Part:
        problems = [value for status, _, value in looked_at if status == wanted and isinstance(value, str)]
        return "; ".join(problems) or round(sum((value for status, value in largest.values() if status == wanted), 0.0), 9)

    unusable = len(looked_at) - len(usable)
    return part("pending"), part("approved"), len(cuts) - unusable - len(largest)


def _made(queue: QueueTransaction, run: str) -> Part:
    try:
        cuts = cuts_in_run(queue.conn, run)
    except RecordError as err:
        return str(err)
    without = [f"change #{change_id}" for change_id, value in cuts if value is None]
    if without:
        return f"{', '.join(without)} was made before the record kept stock values, so its value is not known"
    return round(sum((value for _, value in cuts), 0.0), 9)


def _cut(hold: Hold) -> Pair | str | None:
    """None when the hold is not a safety stock cut. Else its item and site, or why they or its levels cannot be used."""
    if hold.action != CHANGE:
        return None
    resolved, params = hold.resolved, hold.params
    current = resolved.get("current_level") if isinstance(resolved, dict) else None
    new = params.get("new_value") if isinstance(params, dict) else None
    if not all(type(level) is int and level >= 0 for level in (current, new)):
        return f"hold #{hold.id} has no usable current level or new level"
    if new >= current:
        return None
    sku, site = params.get("sku"), params.get("site")
    if type(sku) is not str or type(site) is not str:
        return f"hold #{hold.id} has no usable item or site"
    return sku, site


def _value(hold: Hold) -> Part:
    """The stock value of a cut, or why it cannot be worked out."""
    value = hold.value_moved
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return f"hold #{hold.id} has no usable stock value"
    return float(value)


def _text(part: Part | None) -> str:
    if part is None:
        return "cannot be worked out"
    return f"cannot be worked out: {part}" if isinstance(part, str) else str(part)
