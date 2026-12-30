"""Open reviews (day 09): which items a team is reviewing, until when. The guard's own record, in the change record.

    python -m guard.reviews --client <settings.yaml> <command>

    add-table                                  add the reviews table to an existing change record
    open --agents FILE --team T --item SKU SITE [--item SKU SITE ...] [--hours N] --as NAME
    close ID --as NAME
    list                                       the reviews that are not closed, and the ones past their time
    run --agents FILE --team T (--item SKU SITE ... | --items-file FILE) [--hours N] --as NAME -- COMMAND [ARGS...]
                                               open a review, run COMMAND, close that review when it ends

A person or a launcher opens and closes a review with this command. No mapped tool reaches it, so the agent cannot.
The name given with --as is written down, not proven: whoever deploys the guard keeps the agent's account away from
this command and from the files it uses. `run` is for a person or a timer: it closes its own review whatever way the
command ends, and passes the command's exit code on (guard/review_run.py). The rule review_scope reads the record: a
safety stock change outside the open reviews of the agent's team waits for a person, and an unreadable record blocks it.

A review lasts at most MAX_HOURS. Rows are never deleted or changed except to close them, so a past moment can be asked
about. Every operation is one transaction, and its audit line is written before the commit: if the line cannot be
written, nothing is committed. Opening and closing check the guard's clock first (guard/read_record.py): a clock more
than five minutes behind the latest time the guard has seen opens and closes nothing until a person confirms it.
"""
from __future__ import annotations

import argparse
import json
import shlex
import sqlite3
import sys
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence

import yaml

from guard import strict_yaml
from guard.approvals import shown
from guard.audit import AuditLog, entry
from guard.change_record import ChangeRecord, Clock, Connection, RecordError, read_time, transaction, utc
from guard.holds import same_name
from guard.read_record import check_clock
from guard.review_run import run_in_review
from guard.settings import MAX_REVIEW_HOURS, REPO_DIR, client_clock, load_settings

VERSION_KEY = "reviews_schema_version"
VERSION = "1"
MAX_HOURS = MAX_REVIEW_HOURS
SCHEMA = """CREATE TABLE reviews(
  id INTEGER PRIMARY KEY,
  client TEXT NOT NULL, team TEXT NOT NULL, pairs TEXT NOT NULL,
  opened_at TEXT NOT NULL, expires_at TEXT NOT NULL, opened_by TEXT NOT NULL,
  closed_at TEXT, closed_by TEXT)"""
COLUMNS = ["id", "client", "team", "pairs", "opened_at", "expires_at", "opened_by", "closed_at", "closed_by"]
ADD_TABLE = "python -m guard.reviews --client <settings.yaml> add-table"
SHOWN_ITEMS = 3  # items of one review that `list` names


class ReviewError(RecordError):
    """A review cannot be opened, closed or read as asked."""


@dataclass(frozen=True)
class Review:
    id: int
    client: str
    team: str
    pairs: tuple[tuple[str, str], ...]  # (sku, site), at least one
    opened_at: datetime  # all times are UTC
    expires_at: datetime
    opened_by: str
    closed_at: datetime | None
    closed_by: str | None


# --- Reading --------------------------------------------------------------------------------------------------------


def parse_review(row: Sequence[object]) -> Review:
    """One row of the table as a Review, or ReviewError. Nothing is repaired or skipped."""
    review_id, client, team, pairs, opened, expires, opened_by, closed, closed_by = row

    def bad(problem: str) -> ReviewError:
        return ReviewError(f"the reviews table holds an unreadable row (id {review_id!r:.40}): {problem}")

    if type(review_id) is not int or review_id < 1:
        raise bad("the id is not a whole number above 0")
    for name, value in (("client", client), ("team", team), ("opened_by", opened_by)):
        if not _text(value):
            raise bad(f"{name} is blank or not text")
    kept = _pairs(pairs)
    if kept is None:
        raise bad("pairs is not a non-empty list of different [sku, site] pairs of text")
    start, end = _time(opened), _time(expires)
    if start is None or end is None:
        raise bad("opened_at or expires_at is not a time with a time zone")
    if not start < end <= start + timedelta(hours=MAX_HOURS):
        raise bad(f"expires_at is not after opened_at, or is more than {MAX_HOURS} hours after it")
    stop = None if closed is None else _time(closed)
    if closed is not None and (stop is None or stop < start):
        raise bad("closed_at is not a time with a time zone, or is before opened_at")
    if (closed is None) != (closed_by is None) or (closed_by is not None and not _text(closed_by)):
        raise bad("closed_at and closed_by must both be there, and closed_by must be text")
    return Review(review_id, client, team, kept, start, end, opened_by, stop, closed_by)


def _text(value: object) -> bool:
    return type(value) is str and bool(value.strip())


def _time(value: object) -> datetime | None:
    if type(value) is not str:
        return None
    try:
        found = datetime.fromisoformat(value)
        return None if found.utcoffset() is None else found.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _pairs(value: object) -> tuple[tuple[str, str], ...] | None:
    if type(value) is not str:
        return None
    try:
        found = json.loads(value)
    except (ValueError, RecursionError):
        return None
    if type(found) is not list or not found:
        return None
    pairs = []
    for item in found:
        if type(item) is not list or len(item) != 2 or not all(_text(part) for part in item):
            return None
        pairs.append((item[0], item[1]))
    return tuple(pairs) if len(set(pairs)) == len(pairs) else None


def read_reviews(conn: sqlite3.Connection, client: str) -> list[Review]:
    """Every review of `client`, oldest first, on a transaction's connection.

    The table, its version and every row of every client must be sound: the client field may be the damaged one.
    """
    _check_table(conn)
    rows = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM reviews ORDER BY id").fetchall()
    return [review for review in map(parse_review, rows) if review.client == client]


def open_at(reviews: Sequence[Review], team: str, at: datetime) -> list[Review]:
    """The reviews of `team` that were open at `at`: opened, not yet expired, not closed. A past moment works."""
    if at.utcoffset() is None:
        raise ValueError("open_at needs a time zone aware datetime")
    return [review for review in reviews if review.team == team and review.opened_at <= at < review.expires_at
            and (review.closed_at is None or at < review.closed_at)]


def _columns(conn: sqlite3.Connection) -> list[str]:
    return [row[1] for row in conn.execute("PRAGMA table_info(reviews)")]


def _version(conn: sqlite3.Connection) -> tuple | None:
    return conn.execute("SELECT value FROM meta WHERE key = ?", (VERSION_KEY,)).fetchone()


def _check_table(conn: sqlite3.Connection) -> None:
    if _columns(conn) != COLUMNS or _version(conn) != (VERSION,):
        raise ReviewError(f"the reviews table is missing, damaged or not version {VERSION}; a missing one is added "
                          f"with: {ADD_TABLE}; that never repairs or replaces one")


# --- Writing --------------------------------------------------------------------------------------------------------


def add_table(path: Path) -> bool:
    """Add the table to an existing change record: True if added, False if it was already there.

    It touches nothing else and never starts a record. A table with the wrong columns or version is refused.
    """
    ChangeRecord.open(path)
    with transaction(path) as conn:
        if not _columns(conn) and _version(conn) is None:
            conn.execute(SCHEMA)
            conn.execute("INSERT INTO meta VALUES (?, ?)", (VERSION_KEY, VERSION))
            return True
        _check_table(conn)
    return False


def open_review(
    path: Path, audit: AuditLog, roster: Sequence[tuple[str, str]], *, client: str, team: str,
    pairs: Sequence[tuple[str, str]], hours: int, person: str, now: datetime | Clock,
) -> Review:
    """Open a review of these (sku, site) pairs for `team` and write its audit line, in one transaction.

    `roster` is (agent name, team) for every agent, from read_roster. The team must be in it, and the person must not
    be one of the agents. `now` is a moment or the clock: a clock is read once the write lock is held.
    """
    _check_new(roster, client, team, pairs, hours, person)
    stored = json.dumps([list(pair) for pair in pairs])
    with transaction(path) as conn:
        now = _locked_time(now)
        check_clock(conn, now, audit)  # a clock that is behind the latest time the guard has seen opens nothing
        read_reviews(conn, client)  # a damaged table is refused before anything is added to it
        opened = conn.execute(
            "INSERT INTO reviews (client, team, pairs, opened_at, expires_at, opened_by) VALUES (?, ?, ?, ?, ?, ?)",
            (client, team, stored, utc(now), utc(now + timedelta(hours=hours)), person),
        ).lastrowid
        row = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM reviews WHERE id = ?", (opened,)).fetchone()
        review = parse_review(row)
        _line(audit, now, "review_opened", review, person, f"review #{opened} opened for team {team} by {person}")
    return review


def _check_new(
    roster: Sequence[tuple[str, str]], client: str, team: str, pairs: Sequence[tuple[str, str]], hours: object,
    person: str,
) -> None:
    if not all(_text(value) for value in (client, team, person)):
        raise ReviewError("a review needs a client, a team and a person, each as non-blank text")
    if type(hours) is not int or not 1 <= hours <= MAX_HOURS:
        raise ReviewError(f"hours must be a whole number from 1 to {MAX_HOURS}")
    if not pairs or not all(type(pair) in (tuple, list) and len(pair) == 2 and all(map(_text, pair)) for pair in pairs):
        raise ReviewError("a review needs at least one item, each with a sku and a site as non-blank text")
    if len({tuple(pair) for pair in pairs}) != len(pairs):
        raise ReviewError("the same item is listed twice")
    if team not in {name for _, name in roster}:
        raise ReviewError("that team is not in the agents file")
    if any(same_name(person, agent) for agent, _ in roster):
        raise ReviewError("an agent never opens or closes a review: the name is an agent's")


def _locked_time(now: datetime | Clock) -> datetime:
    """The moment, read once the write lock is held. A change judged after the commit can then never be earlier than
    the time written here."""
    at = read_time(now)
    if at.utcoffset() is None:
        raise ReviewError("the clock gave a time without a time zone")
    return at


def close_review(
    path: Path, audit: AuditLog, *, client: str, review_id: int, person: str, now: datetime | Clock,
) -> tuple[Review, bool]:
    """Close a review, also one past its time. Returns it and True; False, with nothing written, if it was closed.

    `now` is a moment or the clock: a clock is read once the write lock is held."""
    if not _text(person):
        raise ReviewError("closing a review needs a person's name")
    with transaction(path) as conn:
        now = _locked_time(now)
        check_clock(conn, now, audit)
        found = [review for review in read_reviews(conn, client) if type(review_id) is int and review.id == review_id]
        if not found:
            raise ReviewError(f"there is no review #{review_id} for client {client!r}")
        review = found[0]
        if review.closed_at is not None:
            return review, False
        if now < review.opened_at:
            raise ReviewError(f"the clock reads {now.isoformat()}, earlier than review #{review_id} was opened")
        conn.execute("UPDATE reviews SET closed_at = ?, closed_by = ? WHERE id = ?", (utc(now), person, review_id))
        closed = replace(review, closed_at=now.astimezone(timezone.utc), closed_by=person)
        _line(audit, now, "review_closed", closed, person, f"review #{review_id} closed by {person}")
    return closed, True


def close_ahead(conn: sqlite3.Connection, client: str, at: datetime, person: str) -> list[int]:
    """Close, as of `at`, every review of `client` opened or closed later than `at`: a review stamped by a clock that ran
    ahead. One opened later than `at` is closed at its own start, so it is never open. Returns their IDs.

    A record with no reviews table has none. A row that cannot be read raises ReviewError and nothing is closed.
    """
    if not _columns(conn) and _version(conn) is None:
        return []
    ahead = [(review, max(review.opened_at, at)) for review in read_reviews(conn, client)
             if review.opened_at > at or (review.closed_at is not None and review.closed_at > at)]
    ahead = [(review, stop) for review, stop in ahead if review.closed_at != stop]  # closed this way already
    for review, stop in ahead:
        conn.execute("UPDATE reviews SET closed_at = ?, closed_by = ? WHERE id = ?", (utc(stop), person, review.id))
    return [review.id for review, _ in ahead]


def _line(audit: AuditLog, now: datetime, event: str, review: Review, person: str, reason: str) -> None:
    audit.write(entry(
        at=now, event=event, client=review.client, agent=None, tool="reviews", outcome="allow", reason=reason,
        person=person, measures={"review_id": review.id, "team": review.team, "expires_at": utc(review.expires_at),
                                 "pairs": [list(pair) for pair in review.pairs]},
    ))


def read_roster(path: Path) -> list[tuple[str, str]]:
    """(agent name, team) of every agent in an agents file. It needs no token, so a person can run it anywhere."""
    try:
        specs = strict_yaml.load(Path(path).read_text())
        specs = specs.get("agents") if type(specs) is dict else None
        if type(specs) is not list or not specs:
            raise ReviewError(f"{path}: expected one non-empty 'agents' list")
        roster = []
        for spec in specs:
            if type(spec) is not dict or type(spec.get("mapping")) is not str or not _text(spec.get("team")):
                raise ReviewError(f"{path}: every agent needs a mapping and a team")
            mapping = Path(spec["mapping"])
            mapping = mapping if mapping.is_absolute() else REPO_DIR / mapping
            doc = strict_yaml.load(mapping.read_text())
            roster.append((str(doc.get("agent", mapping.stem)), spec["team"]))
    except (OSError, yaml.YAMLError, AttributeError) as err:
        raise ReviewError(f"{path} or a mapping it names cannot be read: {err}") from err
    return roster


def read_items_file(path: Path) -> list[tuple[str, str]]:
    """(sku, site) of every item in a JSON file: an object with a non-empty "items" list. Other keys are ignored."""
    name = shown(str(path))
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as err:
        raise ReviewError(f"{name} cannot be read as JSON: {err}") from err
    items = doc.get("items") if type(doc) is dict else None
    if type(items) is not list or not items:
        raise ReviewError(f"{name}: expected an object with a non-empty 'items' list")
    pairs = []
    for item in items:
        if type(item) is not dict or not _text(item.get("sku")) or not _text(item.get("site")):
            raise ReviewError(f"{name}: every item needs a sku and a site, each as non-blank text")
        pairs.append((item["sku"], item["site"]))
    if len(set(pairs)) != len(pairs):
        raise ReviewError(f"{name}: the same item is listed twice")
    return pairs


# --- The command ----------------------------------------------------------------------------------------------------


def summary(review: Review, now: datetime) -> str:
    state = "expired, not closed" if now >= review.expires_at else "starts later" if now < review.opened_at else "open"
    items = ", ".join(f"{shown(sku)} at {shown(site)}" for sku, site in review.pairs[:SHOWN_ITEMS])
    more = len(review.pairs) - SHOWN_ITEMS
    return (f"#{review.id}  {state}  team {shown(review.team)}  until {review.expires_at.isoformat()}  "
            f"by {shown(review.opened_by)}  {items}" + (f" and {more} more" if more > 0 else ""))


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        raise ValueError(f"{message} (see --help)")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="python -m guard.reviews", description="Open and close reviews.")
    parser.add_argument("--client", required=True, help="the client's settings file")
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    commands.add_parser("add-table", help="add the reviews table to an existing change record")
    commands.add_parser("list", help="the reviews that are not closed")
    opening = commands.add_parser("open", help="open a review")
    opening.add_argument("--agents", required=True, help="the agents file: it names the teams and the agents")
    opening.add_argument("--team", required=True)
    opening.add_argument("--item", nargs=2, action="append", required=True, metavar=("SKU", "SITE"))
    opening.add_argument("--hours", type=int, default=1, help=f"1 to {MAX_HOURS}")
    closing = commands.add_parser("close", help="close a review")
    closing.add_argument("id", type=int)
    running = commands.add_parser("run", help="open a review, run the command after --, close the review")
    running.add_argument("--agents", required=True, help="the agents file: it names the teams and the agents")
    running.add_argument("--team", required=True)
    which = running.add_mutually_exclusive_group(required=True)
    which.add_argument("--item", nargs=2, action="append", metavar=("SKU", "SITE"))
    which.add_argument("--items-file", help='a JSON file with an "items" list of objects with "sku" and "site"')
    running.add_argument("--hours", type=int, default=1, help=f"1 to {MAX_HOURS}")
    for command in (opening, closing, running):
        command.add_argument("--as", dest="person", required=True, help="your name; it is written down, not proven")
    return parser


def _parse(argv: Sequence[str]) -> argparse.Namespace:
    """The options. For `run` only, everything after the first "--" is the command and is never read as options."""
    argv = list(argv)
    command = argv[argv.index("--") + 1:] if "--" in argv else None
    options = _parser().parse_args(argv[:argv.index("--")] if "--" in argv else argv)
    if options.command == "run":
        if not command:
            raise ValueError("run needs a command after -- (see --help)")
        options.child = command
    elif command is not None:
        raise ValueError("-- is only for the run command (see --help)")
    return options


def _run(options: argparse.Namespace, clock: Clock | None) -> list[str]:
    settings = load_settings(options.client)
    path = settings.record_path
    if options.command == "add-table":
        added = add_table(path)
        where = shown(str(path))
        return [f"added the reviews table to {where}" if added else f"{where} already has it; nothing changed"]
    clock = client_clock(settings) if clock is None else clock
    if options.command == "list":
        now = clock()
        with Connection(path) as conn:
            reviews = [review for review in read_reviews(conn, settings.client) if review.closed_at is None]
        return [summary(review, now) for review in reviews] or ["no open reviews"]
    audit = AuditLog.open(settings.audit_path, clock_offset_days=settings.clock_offset_days)
    if options.command == "open":
        review = open_review(path, audit, read_roster(options.agents), client=settings.client, team=options.team,
                             pairs=[tuple(pair) for pair in options.item], hours=options.hours, person=options.person,
                             now=clock)
        return [f"review {review.id} opened for team {shown(review.team)} on {len(review.pairs)} item(s) until "
                f"{review.expires_at.isoformat()}; close it with: close {review.id} --as NAME"]
    review, closed = close_review(path, audit, client=settings.client, review_id=options.id,
                                  person=options.person, now=clock)
    if closed:
        return [f"review {review.id} is closed"]
    when, who = review.closed_at.isoformat(), shown(str(review.closed_by))
    return [f"review {review.id} was already closed at {when} by {who}; nothing changed"]


def _launch(options: argparse.Namespace, clock: Clock | None) -> int:
    """Everything is read first, then the review is opened, the command runs and the same review is closed."""
    settings = load_settings(options.client)
    path, now = settings.record_path, (client_clock(settings) if clock is None else clock)
    roster = read_roster(options.agents)
    pairs = read_items_file(options.items_file) if options.items_file else [tuple(pair) for pair in options.item]
    audit = AuditLog.open(settings.audit_path, clock_offset_days=settings.clock_offset_days)

    def open_it() -> Review:
        return open_review(path, audit, roster, client=settings.client, team=options.team, pairs=pairs,
                           hours=options.hours, person=options.person, now=now)

    def close_it(review: Review) -> tuple[Review, bool]:
        return close_review(path, audit, client=settings.client, review_id=review.id, person=options.person, now=now)

    def how_to_close(review: Review) -> str:
        """A line to paste into bash. A part that shown() would change is written as $'...' with the shown text."""
        def word(part: str) -> str:
            if shown(part) == part:
                return shlex.quote(part)
            return "$'" + shown(part).replace("'", "\\'") + "'"

        return " ".join(word(part) for part in [
            "python", "-m", "guard.reviews", "--client", str(options.client), "close", str(review.id),
            f"--as={options.person}"])

    return run_in_review(options.child, open_it, close_it, how_to_close)


def main(argv: list[str] | None = None, clock: Clock | None = None) -> int:
    try:
        options = _parse(sys.argv[1:] if argv is None else argv)
        if options.command == "run":
            return _launch(options, clock)
        for line in _run(options, clock):
            print(line)
    except Exception as err:  # a message, never a traceback
        print(f"error: {shown(str(err) or type(err).__name__)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="backslashreplace")  # a terminal that cannot show a character gets an escape
    sys.exit(main())
