"""A person's side of the hold queue (day 05). No mapped tool reaches anything here.

    python -m guard.approvals --client <settings.yaml> <command>

    add-queue                                  add the hold queue to an existing change record
    add-read-record                            add the outside reads and clock tables to an existing change record
    add-change-values                          upgrade a version 1 change record: each change keeps its stock value
    confirm-clock --as NAME                    say that the guard's clock is right, after a person has checked it
    list                                       the holds that are still open, and changes without a hold
    show ID                                    everything about one hold
    approve ID --as NAME
    reject ID --as NAME --reason TEXT          also withdraws an approval
    resolve ID --as NAME --applied|--not-applied --note TEXT
    resolve-change ID --as NAME --applied|--not-applied --note TEXT

NAME must be on the `approvers` list in the client's settings, and is never the agent that asked. A name is not a login:
whoever deploys the guard must keep the agent's account away from this command and from the files it uses. The proxy
refuses to start if an agent's name is on that list.

`approve`, `reject` and the two `resolve` commands, like every call the guard judges, need the guard's clock to be at
most five minutes behind the latest time it has seen (guard/read_record.py). `list` and `show` do not.
"""
from __future__ import annotations

import argparse
import json
import sys
import unicodedata
from datetime import datetime
from typing import Callable, Sequence

from guard.audit import AuditLog, entry
from guard.change_record import SCHEMA_VERSION, UNKNOWN, ChangeRecord, Clock, add_change_values, close_change
from guard.holds import (
    LINES, OPEN, TOO_OLD, Hold, HoldError, HoldQueue, QueueTransaction, deadline_passed, same_name, too_old,
)
from guard.labels import PRIORITY, hold_labels
from guard.month_cuts import month_cuts
from guard.read_record import add_tables
from guard.settings import ClientSettings, client_clock, load_settings

WIDTH = 76  # columns of someone else's text on a line, before the prefix
SHORT = 30  # columns of one value in `list`
# Characters Python calls printable that show as nothing, or as blank space: Hangul fillers, variation selectors, the
# combining grapheme joiner, the blank Braille pattern and two Khmer vowels.
INVISIBLE = frozenset("\u034f\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180f\u2800\u3164\uffa0") | {
    chr(code) for code in (*range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0))}


# --- What a person can do -------------------------------------------------------------------------------------------


def approve(
    settings: ClientSettings, queue: HoldQueue, audit: AuditLog, hold_id: int, person: str, now: datetime | Clock,
) -> Hold:
    """Approve exactly what the hold holds. It can then run once, with run_approved, before the approval runs out.

    The approval lasts approval_valid_hours from now. A hold already too old is closed as expired instead. `now` is a
    moment, or the clock: a clock is read once the write lock is held, so the time spent waiting for it counts.
    """
    def change(holds: QueueTransaction, hold: Hold) -> Hold:
        now = holds.now
        if now < hold.created_at:
            raise _Refused(f"the clock reads {now.isoformat()}, earlier than hold #{hold.id} was made "
                           f"({hold.created_at.isoformat()}), so it is not approved")
        if too_old(hold, now):
            reason = f"{person} tried to approve hold #{hold.id}; {deadline_passed(hold)}"
            holds.move(hold, "expired", reason, person)
            raise _Refused(f"hold #{hold.id} is {TOO_OLD}; it was closed as expired")
        return holds.move(hold, "approved", f"approved by {person}", person, valid_hours=settings.approval_valid_hours)

    return _act(settings, queue, audit, hold_id, person, now, ("pending",), change)


def reject(
    settings: ClientSettings, queue: HoldQueue, audit: AuditLog, hold_id: int, person: str, reason: str, now: datetime | Clock,
) -> Hold:
    """Refuse a pending hold, or withdraw the approval of one that has not run."""
    why = _needed(reason, "rejecting a hold needs a reason")
    return _act(settings, queue, audit, hold_id, person, now, ("pending", "approved"),
                lambda holds, hold: holds.move(hold, "rejected", why, person))


def resolve(
    settings: ClientSettings, queue: HoldQueue, audit: AuditLog, hold_id: int, person: str, applied: bool, note: str,
    now: datetime | Clock,
) -> Hold:
    """A person's verdict on a running or raised hold: did the call go through?

    A safety stock change's row in the change record is closed with it. If a person already resolved that row, only the
    same verdict is accepted.
    """
    checked = _needed(note, "resolving a hold needs a note saying what the person checked")
    status = "applied" if applied else "not_applied"

    def change(holds: QueueTransaction, hold: Hold) -> Hold:
        if hold.change_id is not None:
            found = holds.change_status(hold.change_id)
            if found not in ("started", "raised", status):
                raise _Refused(f"change #{hold.change_id} is already {found}, so hold #{hold.id} cannot be marked {status}")
        return holds.move(hold, status, checked, person)

    return _act(settings, queue, audit, hold_id, person, now, ("running", "raised"), change)


def resolve_change(
    settings: ClientSettings, queue: HoldQueue, audit: AuditLog, change_id: int, person: str, applied: bool, note: str,
    now: datetime | Clock,
) -> str:
    """A person's verdict on a started or raised change that has no hold.

    The row update and its audit line share one transaction: if the line cannot be written, the change stays as it was.
    A change that belongs to a hold must be closed with resolve on that hold instead.
    """
    checked = _needed(note, "resolving a change needs a note saying what the person checked")
    if person not in settings.approvers:
        raise HoldError(f"{person!r} is not on the approvers list in the client's settings")
    status = "applied" if applied else "not_applied"
    refusal = None
    with queue.locked(now, audit) as holds:
        if type(change_id) is not int or not 0 < change_id < 2**63:
            refusal = f"there is no change #{change_id}"
        else:
            row = holds.conn.execute(
                "SELECT sku, site, old_value, new_value, status, tool FROM changes WHERE id = ?",
                (change_id,),
            ).fetchone()
            held = holds.conn.execute("SELECT id FROM holds WHERE change_id = ? ORDER BY id LIMIT 1", (change_id,)).fetchone()
            if row is None:
                refusal = f"there is no change #{change_id}"
            elif held is not None:
                refusal = f"change #{change_id} belongs to hold #{held[0]}; use resolve {held[0]} to close both"
            elif row[4] not in UNKNOWN:
                refusal = f"change #{change_id} is {row[4]}; this needs it to be started or raised"
            else:
                sku, site, old_value, new_value, _, tool = row
                close_change(holds.conn, change_id, UNKNOWN, status, holds.now, checked)
                event, outcome = LINES[status]
                audit.write(entry(
                    at=holds.now, event=event, client=settings.client, agent=None, tool=tool,
                    action="ChangeSafetyStock", effect="change",
                    params={"sku": sku, "site": site, "old_value": old_value, "new_value": new_value},
                    outcome=outcome, result=status, reason=checked, change_id=change_id, person=person,
                ))
    if refusal is not None:
        raise HoldError(refusal)
    return status


class _Refused(Exception):
    pass


def _needed(text: str, message: str) -> str:
    if not isinstance(text, str) or not text.strip():
        raise HoldError(message)
    return text.strip()


def _act(
    settings: ClientSettings, queue: HoldQueue, audit: AuditLog, hold_id: int, person: str, now: datetime | Clock,
    wanted: tuple[str, ...], change: Callable[[QueueTransaction, Hold], Hold],
) -> Hold:
    """One decision by a named person. A refusal is raised after the commit, so that expiries stand."""
    if person not in settings.approvers:
        raise HoldError(f"{person!r} is not on the approvers list in the client's settings")
    with queue.locked(now, audit) as holds:
        hold, refusal = holds.get(hold_id), None
        if hold is None:
            refusal = f"there is no hold #{hold_id}"
        elif hold.client != settings.client:
            refusal = f"hold #{hold_id} belongs to client {hold.client!r}, not {settings.client!r}"
        elif same_name(person, hold.agent):
            refusal = f"{person!r} is the agent that asked, and an agent never decides on its own call"
        elif hold.status not in wanted:
            refusal = f"hold #{hold_id} is {hold.status}; this needs it to be {' or '.join(wanted)}"
        else:
            try:
                hold = change(holds, hold)
            except _Refused as err:
                refusal = str(err)
    if refusal is not None:
        raise HoldError(refusal)
    return hold


# --- Showing other people's text ------------------------------------------------------------------------------------


def shown(text: str) -> str:
    """Text with every character that could hide, reorder or move something written as an escape."""
    return "".join(map(_escaped, text))


def _escaped(character: str) -> str:
    if character == "\\":
        return "\\\\"
    if character.isprintable() and character not in INVISIBLE:
        return character
    code = ord(character)
    return f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}"


def _columns(token: str) -> int:
    """How many terminal columns a character or an escape takes."""
    return sum(2 if unicodedata.east_asian_width(character) in "WF" else 1 for character in token)


def _pieces(line: str, width: int) -> list[str]:
    """The escaped line, cut to `width` columns. An escape is never cut in two."""
    pieces, used = [""], 0
    for token in map(_escaped, line):
        if used + _columns(token) > width:
            pieces.append("")
            used = 0
        pieces[-1] += token
        used += _columns(token)
    return pieces


def _block(label: str, text: str) -> list[str]:
    """A label, then the text under it. Every line of it has a prefix, so it cannot pass for the command's own words.

    "  | " starts a line of the text, and "  + " carries on a line that was too long.
    """
    lines = [f"{shown(label)}:"]
    for line in text.split("\n"):
        first, *more = _pieces(line, WIDTH)
        lines += [f"  | {first}", *(f"  + {piece}" for piece in more)]
    return lines


def _field(label: str, value: str) -> list[str]:
    """One line when it fits, else a block."""
    line = f"{shown(label)}: {shown(value)}"
    return [line] if "\n" not in value and _columns(line) <= WIDTH else _block(label, value)


def _short(value: object) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    pieces = _pieces(text, SHORT)
    return pieces[0] if len(pieces) == 1 else f"{pieces[0]}...[cut]"


def list_order(hold: Hold) -> tuple:
    """Supplier messages first. Then the changes by their most urgent hold label, the value moved (largest first) and ID."""
    if hold.action == "MessageSupplier":
        return (0, 0, 0.0, hold.id)
    ranks = [PRIORITY.index(label["name"]) for label in hold_labels(hold.labels) if label.get("name") in PRIORITY]
    return (1, min(ranks, default=len(PRIORITY)), -(hold.value_moved or 0.0), hold.id)


def waited(hold: Hold, now: datetime) -> str:
    """How long an open hold has waited since it was made, in its two largest units."""
    minutes = max(0, int((now - hold.created_at).total_seconds()) // 60)
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    parts = [(days, "day"), (hours, "hour")] if days else [(hours, "hour"), (minutes, "minute")]
    if not days and not hours:
        parts = [(minutes, "minute")]
    return "waited " + " ".join(f"{count} {unit}{'' if count == 1 else 's'}" for count, unit in parts)


def _deadline(hold: Hold) -> str:
    return "missing" if hold.expires_at is None else hold.expires_at.isoformat()


def summary(hold: Hold, now: datetime) -> str:
    line = f"#{hold.id}  {hold.status}  {_short(hold.action)}  agent {_short(hold.agent)}"
    if hold.action == "MessageSupplier":
        line += (f"  to {_short(hold.params.get('supplier_id'))} <{_short(hold.resolved.get('contact_email'))}>"
                 f"  subject \"{_short(hold.params.get('subject'))}\"")
    else:
        line += f"  tool {_short(hold.tool)}"
        if "current_level" in hold.resolved:
            line += (f"  {_short(hold.params.get('sku'))} at {_short(hold.params.get('site'))}"
                     f"  {_short(hold.resolved.get('current_level'))} to {_short(hold.params.get('new_value'))}"
                     f"  value {_short(hold.value_moved)}")
        names = [label.get("name") for label in hold_labels(hold.labels)]
        if names:
            line += f"  held for {shown(', '.join(map(str, names)))}"
    if hold.status in OPEN:
        line += f"  {waited(hold, now)}"
    if hold.status == "approved":
        return f"{line}  approval runs out {_deadline(hold)}"
    if hold.status == "pending":
        line += f"  expires {_deadline(hold)}"
        return f"{line}  {TOO_OLD}" if too_old(hold, now) else line
    return line


def open_changes(holds: QueueTransaction) -> list[tuple[int, str, str, int, int, str]]:
    """Started and raised changes that have no hold pointing at them."""
    return holds.conn.execute(
        "SELECT c.id, c.sku, c.site, c.old_value, c.new_value, c.status"
        " FROM changes c"
        " WHERE c.status IN ('started', 'raised')"
        "   AND NOT EXISTS (SELECT 1 FROM holds h WHERE h.change_id = c.id)"
        " ORDER BY c.id"
    ).fetchall()


def change_summary(row: tuple[int, str, str, int, int, str]) -> str:
    change_id, sku, site, old_value, new_value, status = row
    running = "may still be running; " if status == "started" else ""
    return (f"change #{change_id}  {shown(status)}  {shown(str(sku))} at {shown(str(site))}"
            f"  {shown(str(old_value))} to {shown(str(new_value))}  ({running}no hold; close with resolve-change)")


def _outside_review(numbers: object) -> str:
    """Plain words for group 19: the item is outside the open reviews, and what each of them covers."""
    reviews = numbers.get("open_reviews") if isinstance(numbers, dict) else None
    if not reviews:
        return "this item and site are outside the review: no review was open for this team when it was asked"
    try:
        covers = "; ".join(f"review #{number} covers " + ", ".join(f"{sku} at {site}" for sku, site in pairs)
                           for number, pairs in reviews)
    except (TypeError, ValueError):
        covers = f"{reviews} (not in the usual form)"
    return f"this item and site are outside the review; the open reviews cover: {covers}"


def details(hold: Hold, now: datetime, cuts: Sequence[tuple[str, str]] = ()) -> list[str]:
    """What `show` prints. `cuts` are the month's cuts for a held cut (guard/month_cuts.py), worked out by the caller."""
    lines = [f"Hold #{hold.id}", f"Status: {hold.status}", *_field("Action", f"{hold.action} ({hold.effect})"),
             *_field("Client", hold.client), *_field("Agent", hold.agent), *_field("Tool", hold.tool),
             f"Created: {hold.created_at.isoformat()}"]
    if hold.status in OPEN:
        lines.append(waited(hold, now).capitalize())
    label = "Approval runs out" if hold.status == "approved" else "Expires"
    deadline = _deadline(hold) + (f"; {TOO_OLD}" if too_old(hold, now) else "")
    lines += [f"{label}: {deadline}", *_field("Trace ID", hold.trace_id or "none")]
    message = hold.action == "MessageSupplier"
    lines.append("Why a person is needed:" if message else "What the guard found:")
    for label in hold.labels:
        kind = "" if message or not label.get("outcome") else f" ({label['outcome']})"
        lines += _field("Label", f"{label.get('name')}{kind}: {label.get('reason')}")
        lines += _field("Numbers", json.dumps(label.get("numbers"), ensure_ascii=False))
    if message:
        lines += _field("Recipient (supplier ID)", str(hold.params.get("supplier_id")))
        lines += _field("Contact on the supplier list", str(hold.resolved.get("contact_email")))
        lines += _block("Subject", str(hold.params.get("subject")))
        lines += _block("Body", str(hold.params.get("body")))
    else:
        for label in hold.labels:
            if label.get("name") == "outside_document_read":
                read = (label.get("numbers") or {}).get("outside_documents") or []
                lines += _field("Outside documents read", "; ".join(map(str, read)))
            if label.get("name") == "outside_review":
                lines += _field("Outside the review", _outside_review(label.get("numbers")))
        if "current_level" in hold.resolved:
            for name, value in (("SKU", hold.params.get("sku")), ("Site", hold.params.get("site")),
                                ("Current level", hold.resolved.get("current_level")),
                                ("New level", hold.params.get("new_value")), ("Value moved", hold.value_moved)):
                lines += _field(name, str(value))
        for label, value in cuts:
            lines += _field(label, value)
        checked = {name: value for name, value in hold.params.items() if name != "reason"}
        lines += _block("Parameters", json.dumps(checked, ensure_ascii=False, indent=2))
        if "reason" in hold.params:
            lines += _block("The agent's words, not checked as fact", str(hold.params["reason"]))
        lines += _block("Looked up by the guard", json.dumps(hold.resolved, ensure_ascii=False, indent=2))
    if hold.change_id is not None:
        lines.append(f"Change record row: #{hold.change_id}")
    for label, value in (("Approved or rejected by", hold.person), ("Decided at", hold.decided_at),
                         ("Rejection reason", hold.decision_note), ("Closed at", hold.closed_at),
                         ("Closed because", hold.closed_reason)):
        if value is not None:
            lines += _field(label, value)
    return lines


# --- The command ----------------------------------------------------------------------------------------------------


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        raise ValueError(f"{message} (see --help)")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="python -m guard.approvals", description="Decide on held calls.")
    parser.add_argument("--client", required=True, help="the client's settings file")
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    commands.add_parser("add-queue", help="add the hold queue to an existing change record")
    commands.add_parser("add-read-record", help="add the outside reads and clock tables to an existing change record")
    commands.add_parser("add-change-values", help="upgrade a version 1 change record so that each change keeps its value")
    confirming = commands.add_parser("confirm-clock", help="say that the guard's clock is right, after checking it")
    confirming.add_argument("--as", dest="person", required=True, help="your name, as on the approvers list")
    commands.add_parser("list", help="the holds that are still open, and changes without a hold")
    sub = {name: commands.add_parser(name) for name in ("show", "approve", "reject", "resolve", "resolve-change")}
    for command in sub.values():
        command.add_argument("id", type=int)
    for name in ("approve", "reject", "resolve", "resolve-change"):
        sub[name].add_argument("--as", dest="person", required=True, help="your name, as on the approvers list")
    sub["reject"].add_argument("--reason", required=True)
    for name in ("resolve", "resolve-change"):
        verdict = sub[name].add_mutually_exclusive_group(required=True)
        verdict.add_argument("--applied", action="store_true", help="it went through")
        verdict.add_argument("--not-applied", action="store_true", help="it did not")
        sub[name].add_argument("--note", required=True, help="what you checked")
    return parser


def _confirm_clock(settings: ClientSettings, audit: AuditLog, person: str, now: datetime | Clock) -> str:
    """A person who is on the approvers list says that the clock is right. It changes nothing if it is not behind."""
    if person not in settings.approvers:
        raise HoldError(f"{person!r} is not on the approvers list in the client's settings")
    from guard.clock_confirm import confirm_clock  # here, not at the top: it needs guard.reviews, which needs this module

    said = confirm_clock(settings.record_path, audit, client=settings.client, person=person, now=now)
    if said is None:
        return "the guard's clock is not behind the latest time it has seen; nothing changed"
    return f"confirmed: {said}; the latest time seen is now the clock's"


def _run(options: argparse.Namespace, clock: Clock | None) -> list[str]:
    settings = load_settings(options.client)
    if options.command == "add-queue":
        HoldQueue.create(settings.record_path)
        return [f"added the hold queue to {shown(str(settings.record_path))}"]
    if options.command == "add-change-values":
        where = shown(str(settings.record_path))
        if add_change_values(settings.record_path):
            return [f"upgraded {where} to schema version {SCHEMA_VERSION}: each change keeps its stock value from now on; "
                    "changes made before keep none and are valued at today's unit cost"]
        return [f"{where} is already schema version {SCHEMA_VERSION}; nothing changed"]
    if options.command == "add-read-record":
        where = shown(str(settings.record_path))
        added = add_tables(settings.record_path)
        if added:
            return [f"added the outside reads and clock tables to {where}"]
        return [f"{where} already has them; nothing changed"]
    queue = HoldQueue.open(settings.record_path)
    audit = AuditLog.open(settings.audit_path, clock_offset_days=settings.clock_offset_days)
    clock = client_clock(settings) if clock is None else clock
    if options.command == "confirm-clock":
        return [_confirm_clock(settings, audit, options.person, clock)]
    now = clock()  # for what `list` and `show` print; a decision reads the clock again once it has the write lock
    if options.command == "list":
        with queue.locked(clock, audit, check_clock=False) as holds:
            found = sorted(holds.open_holds(), key=list_order)
            unheld = open_changes(holds)
        lines = [summary(hold, now) for hold in found] + [change_summary(row) for row in unheld]
        return lines or ["no open holds"]
    if options.command == "show":
        ChangeRecord.open(settings.record_path)  # a version 1 record fails here, naming the upgrade, not inside the query
        with queue.locked(clock, audit, check_clock=False) as holds:
            hold = holds.get(options.id)
            cuts = [] if hold is None else month_cuts(holds, hold, settings)
        if hold is None:
            raise HoldError(f"there is no hold #{options.id}")
        return details(hold, now, cuts)
    who = (settings, queue, audit, options.id, options.person)
    if options.command == "approve":
        hold = approve(*who, clock)
    elif options.command == "reject":
        hold = reject(*who, options.reason, clock)
    elif options.command == "resolve":
        hold = resolve(*who, options.applied, options.note, clock)
    else:
        status = resolve_change(*who, options.applied, options.note, clock)
        return [f"change #{options.id} is now {status}"]
    if options.command == "approve":
        expiry = hold.expires_at.isoformat() if hold.expires_at is not None else "an unknown time"
        return [f"hold #{hold.id} is now approved; the guard will run it once while the guard is running, and the "
                f"approval lasts until {expiry}"]
    return [f"hold #{hold.id} is now {hold.status}"]


def main(argv: list[str] | None = None, clock: Clock | None = None) -> int:
    try:
        for line in _run(_parser().parse_args(argv), clock):
            print(line)
    except Exception as err:  # a message, never a traceback
        print(f"error: {shown(str(err) or type(err).__name__)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="backslashreplace")  # a terminal that cannot show a character gets an escape
    sys.exit(main())
