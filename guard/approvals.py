"""A person's side of the hold queue (day 05). No mapped tool reaches anything here.

    python -m guard.approvals --client <settings.yaml> <command>

    add-queue                                  add the hold queue to an existing change record
    list                                       the holds that are still open
    show ID                                    everything about one hold
    approve ID --as NAME
    reject ID --as NAME --reason TEXT          also withdraws an approval
    resolve ID --as NAME --applied|--not-applied --note TEXT

NAME must be on the `approvers` list in the client's settings, and is never the agent that asked. A name is not a login:
whoever deploys the guard must keep the agent's account away from this command and from the files it uses.
"""
from __future__ import annotations

import argparse
import json
import sys
import unicodedata
from datetime import datetime, timezone
from typing import Callable

from guard.audit import AuditLog
from guard.holds import Hold, HoldError, HoldQueue, QueueTransaction, same_name
from guard.settings import ClientSettings, load_settings

WIDTH = 76  # columns of someone else's text on a line, before the prefix
SHORT = 30  # columns of one value in `list`
# Characters Python calls printable that show as nothing, or as blank space: Hangul fillers, variation selectors, the
# combining grapheme joiner, the blank Braille pattern and two Khmer vowels.
INVISIBLE = frozenset("\u034f\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180f\u2800\u3164\uffa0") | {
    chr(code) for code in (*range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0))}


# --- What a person can do -------------------------------------------------------------------------------------------


def approve(
    settings: ClientSettings, queue: HoldQueue, audit: AuditLog, hold_id: int, person: str, now: datetime,
) -> Hold:
    """Approve exactly what the hold holds. It can then run once, with run_approved, before its deadline."""
    def change(holds: QueueTransaction, hold: Hold) -> Hold:
        if now < hold.created_at:
            raise _Refused(f"the clock reads {now.isoformat()}, earlier than hold #{hold.id} was made "
                           f"({hold.created_at.isoformat()}), so it is not approved")
        return holds.move(hold, "approved", f"approved by {person}", person)

    return _act(settings, queue, audit, hold_id, person, now, ("pending",), change)


def reject(
    settings: ClientSettings, queue: HoldQueue, audit: AuditLog, hold_id: int, person: str, reason: str, now: datetime,
) -> Hold:
    """Refuse a pending hold, or withdraw the approval of one that has not run."""
    why = _needed(reason, "rejecting a hold needs a reason")
    return _act(settings, queue, audit, hold_id, person, now, ("pending", "approved"),
                lambda holds, hold: holds.move(hold, "rejected", why, person))


def resolve(
    settings: ClientSettings, queue: HoldQueue, audit: AuditLog, hold_id: int, person: str, applied: bool, note: str,
    now: datetime,
) -> Hold:
    """A person's verdict on a running or raised hold: did the call go through?"""
    checked = _needed(note, "resolving a hold needs a note saying what the person checked")
    status = "applied" if applied else "not_applied"
    return _act(settings, queue, audit, hold_id, person, now, ("running", "raised"),
                lambda holds, hold: holds.move(hold, status, checked, person))


class _Refused(Exception):
    pass


def _needed(text: str, message: str) -> str:
    if not isinstance(text, str) or not text.strip():
        raise HoldError(message)
    return text.strip()


def _act(
    settings: ClientSettings, queue: HoldQueue, audit: AuditLog, hold_id: int, person: str, now: datetime,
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
    """Supplier messages first, then the rest, oldest first. Part 3 extends this."""
    return (hold.action != "MessageSupplier", hold.id)


def summary(hold: Hold) -> str:
    line = f"#{hold.id}  {hold.status}  {_short(hold.action)}  agent {_short(hold.agent)}"
    if hold.action == "MessageSupplier":
        line += (f"  to {_short(hold.params.get('supplier_id'))} <{_short(hold.resolved.get('contact_email'))}>"
                 f"  subject \"{_short(hold.params.get('subject'))}\"")
    else:
        line += f"  tool {_short(hold.tool)}"
    return f"{line}  expires {'never' if hold.expires_at is None else hold.expires_at.isoformat()}"


def details(hold: Hold) -> list[str]:
    lines = [f"Hold #{hold.id}", f"Status: {hold.status}", *_field("Action", f"{hold.action} ({hold.effect})"),
             *_field("Client", hold.client), *_field("Agent", hold.agent), *_field("Tool", hold.tool),
             f"Created: {hold.created_at.isoformat()}",
             f"Expires: {'never' if hold.expires_at is None else hold.expires_at.isoformat()}",
             *_field("Trace ID", hold.trace_id or "none"), "Why a person is needed:"]
    for label in hold.labels:
        lines += _field("Label", f"{label.get('name')}: {label.get('reason')}")
        lines += _field("Numbers", json.dumps(label.get("numbers"), ensure_ascii=False))
    if hold.action == "MessageSupplier":
        lines += _field("Recipient (supplier ID)", str(hold.params.get("supplier_id")))
        lines += _field("Contact on the supplier list", str(hold.resolved.get("contact_email")))
        lines += _block("Subject", str(hold.params.get("subject")))
        lines += _block("Body", str(hold.params.get("body")))
    else:
        lines += _block("Parameters", json.dumps(hold.params, ensure_ascii=False, indent=2))
        lines += _block("Looked up by the guard", json.dumps(hold.resolved, ensure_ascii=False, indent=2))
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
    commands.add_parser("list", help="the holds that are still open")
    sub = {name: commands.add_parser(name) for name in ("show", "approve", "reject", "resolve")}
    for command in sub.values():
        command.add_argument("id", type=int)
    for name in ("approve", "reject", "resolve"):
        sub[name].add_argument("--as", dest="person", required=True, help="your name, as on the approvers list")
    sub["reject"].add_argument("--reason", required=True)
    verdict = sub["resolve"].add_mutually_exclusive_group(required=True)
    verdict.add_argument("--applied", action="store_true", help="it went through")
    verdict.add_argument("--not-applied", action="store_true", help="it did not")
    sub["resolve"].add_argument("--note", required=True, help="what you checked")
    return parser


def _run(options: argparse.Namespace, clock: Callable[[], datetime]) -> list[str]:
    settings = load_settings(options.client)
    if options.command == "add-queue":
        HoldQueue.create(settings.record_path)
        return [f"added the hold queue to {shown(str(settings.record_path))}"]
    queue, audit, now = HoldQueue.open(settings.record_path), AuditLog.open(settings.audit_path), clock()
    if options.command == "list":
        with queue.locked(now, audit) as holds:
            found = sorted(holds.open_holds(), key=list_order)
        return [summary(hold) for hold in found] or ["no open holds"]
    if options.command == "show":
        with queue.locked(now, audit) as holds:
            hold = holds.get(options.id)
        if hold is None:
            raise HoldError(f"there is no hold #{options.id}")
        return details(hold)
    who = (settings, queue, audit, options.id, options.person)
    if options.command == "approve":
        hold = approve(*who, now)
    elif options.command == "reject":
        hold = reject(*who, options.reason, now)
    else:
        hold = resolve(*who, options.applied, options.note, now)
    return [f"hold #{hold.id} is now {hold.status}"]


def main(argv: list[str] | None = None, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> int:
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
