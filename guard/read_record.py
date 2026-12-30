"""Outside reads and the guard's clock (day 09): the guard's own record, in the change record's file.

    python -m guard.approvals --client <settings.yaml> add-read-record     add the two tables to an existing record
    python -m guard.approvals --client <settings.yaml> confirm-clock --as NAME

Two tables, with a version key of their own in `meta`:

  outside_reads  one row for each outside document read that was allowed, and for each document that came back through
                 a marked note. The row is written in the same transaction as the read's line in the audit log, before
                 the tool is called or the note's text is returned. Its time is a real time: the guard's time minus
                 clock_offset_days. The audit log is a second source for the same facts (guard/guard.py).
  guard_clock    exactly one row: the latest real time the guard has seen. NULL before the first use.

The rule these two serve: an outside read must never be lost, and a demand read must never be counted wrongly. Both
fail towards holding or blocking. A table that is missing, damaged or not this version raises ReadRecordError, which
names the command that adds it, and everything that needs the table is blocked. Nothing is repaired or skipped.

The clock rule. Every transaction that judges, holds, approves, reads or saves calls `check_clock` first. If the real
time now is more than CLOCK_TOLERANCE behind the latest time in `guard_clock`, or behind the newest line of the audit
log, the call is blocked with a ClockError. Otherwise `guard_clock` moves up to now. A person puts the clock right and
then runs confirm-clock, which writes a line and sets the latest time to now. Recording what has already happened
(finishing a hold or a change) is never blocked. A clock that runs ahead when a change is asked is not found here:
there is no second source of time.
"""
from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from guard.audit import AuditLog, entry
from guard.change_record import ChangeRecord, Clock, RecordError, read_time, transaction

VERSION_KEY = "read_record_schema_version"
VERSION = "1"
CLOCK_TOLERANCE = timedelta(minutes=5)  # one number for the clock rule, the log's later lines and the demand read
SCHEMA = (
    """CREATE TABLE outside_reads(
  id INTEGER PRIMARY KEY,
  client TEXT NOT NULL, agent TEXT NOT NULL, team TEXT NOT NULL, document_id TEXT NOT NULL,
  through_note INTEGER NOT NULL CHECK (through_note IN (0, 1)),
  read_at REAL NOT NULL)""",
    "CREATE TABLE guard_clock(id INTEGER PRIMARY KEY CHECK (id = 1), latest_seen REAL)",
)
OUTSIDE_COLUMNS = ["id", "client", "agent", "team", "document_id", "through_note", "read_at"]
CLOCK_COLUMNS = ["id", "latest_seen"]
ADD_READ_RECORD = "python -m guard.approvals --client <settings.yaml> add-read-record"
CONFIRM_CLOCK = "python -m guard.approvals --client <settings.yaml> confirm-clock --as NAME"
UNREADABLE_LINE = "(a log line that cannot be read)"  # how the log's own damaged line is named to a person
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MICROSECOND = timedelta(microseconds=1)


class ReadRecordError(RecordError):
    """The outside-read tables are missing, damaged or not this version, or a row in them cannot be read."""


class ClockError(RecordError):
    """The guard's clock is behind the latest time it has seen. A person must check it and run confirm-clock."""


@dataclass(frozen=True)
class OutsideRead:
    client: str
    agent: str
    team: str
    document_id: str
    through_note: bool
    read_at: datetime  # a real time, UTC


# --- Times -----------------------------------------------------------------------------------------------------------


def real_time(now: datetime, clock_offset_days: int) -> datetime:
    """The guard's time as a real time in UTC: without the client's fixed clock offset."""
    return now.astimezone(timezone.utc) - timedelta(days=clock_offset_days)


def to_real(at: datetime) -> float:
    """Seconds since 1970 as a REAL, from whole microseconds, so that from_real gets the same microsecond back."""
    return (at.astimezone(timezone.utc) - EPOCH) // _MICROSECOND / 1e6


def from_real(value: float) -> datetime:
    return EPOCH + timedelta(microseconds=round(value * 1e6))


def _stored_time(value: object) -> datetime | None:
    if type(value) is not float or not math.isfinite(value):
        return None
    try:
        return from_real(value)
    except (OverflowError, ValueError):
        return None


# --- The tables ------------------------------------------------------------------------------------------------------


def create_tables(conn: sqlite3.Connection) -> None:
    """Add both tables, the one clock row and the version key, in the caller's transaction."""
    for statement in SCHEMA:
        conn.execute(statement)
    conn.execute("INSERT INTO guard_clock (id, latest_seen) VALUES (1, NULL)")
    conn.execute("INSERT INTO meta VALUES (?, ?)", (VERSION_KEY, VERSION))


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def _version(conn: sqlite3.Connection) -> tuple | None:
    return conn.execute("SELECT value FROM meta WHERE key = ?", (VERSION_KEY,)).fetchone()


def check_tables(conn: sqlite3.Connection) -> None:
    """Raise ReadRecordError unless both tables have their columns, the version is right and the clock row is sound."""
    if (_columns(conn, "outside_reads") != OUTSIDE_COLUMNS or _columns(conn, "guard_clock") != CLOCK_COLUMNS
            or _version(conn) != (VERSION,)):
        raise ReadRecordError(f"the record of outside reads and of the guard's clock is missing, damaged or not "
                              f"version {VERSION}; a missing one is added with: {ADD_READ_RECORD}; that never repairs "
                              "or replaces one")
    _latest_seen(conn)


def ensure_tables(conn: sqlite3.Connection) -> bool:
    """Add the tables if none of them is there: True if added, False if they were. Tables that are there must be sound."""
    if not _columns(conn, "outside_reads") and not _columns(conn, "guard_clock") and _version(conn) is None:
        create_tables(conn)
        return True
    check_tables(conn)
    return False


def add_tables(path: Path) -> bool:
    """Add the tables to an existing change record: True if added, False if they were already there.

    It touches nothing else and never starts a record. Tables with the wrong columns or version are refused.
    """
    ChangeRecord.open(path)
    with transaction(path) as conn:
        return ensure_tables(conn)


def _latest_seen(conn: sqlite3.Connection) -> datetime | None:
    rows = conn.execute("SELECT id, latest_seen FROM guard_clock").fetchall()
    if len(rows) != 1 or rows[0][0] != 1 or type(rows[0][0]) is not int:
        raise ReadRecordError(f"the guard's clock row is damaged: it must be exactly one row; a damaged record is not "
                              f"repaired, and a missing one is added with: {ADD_READ_RECORD}")
    value = rows[0][1]
    if value is None:
        return None
    seen = _stored_time(value)
    if seen is None:
        raise ReadRecordError("the guard's clock row holds a time that cannot be read, so nothing that needs it runs")
    return seen


# --- Outside reads ---------------------------------------------------------------------------------------------------


def add_read(
    conn: sqlite3.Connection, *, client: str, agent: str, team: str, document_id: str, through_note: bool,
    read_at: datetime,
) -> None:
    """Write one row, in the caller's transaction. `read_at` is a real time."""
    conn.execute(
        "INSERT INTO outside_reads (client, agent, team, document_id, through_note, read_at) VALUES (?, ?, ?, ?, ?, ?)",
        (client, agent, team, document_id, int(through_note), to_real(read_at)),
    )


def read_outside(conn: sqlite3.Connection, client: str, earliest: datetime) -> list[OutsideRead]:
    """The rows of `client` read at or after `earliest` (a real time), oldest first, on a transaction's connection.

    A row whose time is older than `earliest` is not looked at. Every other row of every client must be sound: the
    client field may be the damaged one.
    """
    check_tables(conn)
    rows = conn.execute(
        "SELECT id, client, agent, team, document_id, through_note, read_at FROM outside_reads"
        " WHERE NOT (typeof(read_at) = 'real' AND read_at < ?) ORDER BY id",
        (to_real(earliest),),
    ).fetchall()
    return [read for read in map(parse_read, rows) if read.client == client]


def parse_read(row: tuple) -> OutsideRead:
    """One row of the table, or ReadRecordError. Nothing is repaired or skipped."""
    row_id, client, agent, team, document_id, through_note, read_at = row

    def bad(problem: str) -> ReadRecordError:
        return ReadRecordError(f"the outside reads table holds an unreadable row (id {row_id!r:.40}): {problem}")

    if type(row_id) is not int or row_id < 1:
        raise bad("the id is not a whole number above 0")
    for name, value in (("client", client), ("agent", agent), ("team", team), ("document_id", document_id)):
        if type(value) is not str or not value.strip():
            raise bad(f"{name} is blank or not text")
    if type(through_note) is not int or through_note not in (0, 1):
        raise bad("through_note is not 0 or 1")
    at = _stored_time(read_at)
    if at is None:
        raise bad("read_at is not a time")
    return OutsideRead(client, agent, team, document_id, bool(through_note), at)


# --- The clock -------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Clock:
    """What the clock reads, and the two times it is held against. All real times in UTC."""

    now: datetime
    offset_days: int
    latest_seen: datetime | None
    newest_line: datetime | None

    def reference(self) -> tuple[datetime, str] | None:
        """The later of the two recorded times, and where it came from."""
        found = [(at, why) for at, why in ((self.latest_seen, "the latest time the guard has seen"),
                                           (self.newest_line, "the newest line of the audit log")) if at is not None]
        return max(found, key=lambda pair: pair[0], default=None)

    def behind(self) -> bool:
        reference = self.reference()
        return reference is not None and reference[0] - self.now > CLOCK_TOLERANCE

    def said(self) -> str:
        """What the clock reads and the latest time recorded, in the guard's own time."""
        at, why = self.reference()
        shown = lambda real: (real + timedelta(days=self.offset_days)).isoformat()
        minutes = int(CLOCK_TOLERANCE.total_seconds() // 60)
        return (f"the guard's clock reads {shown(self.now)}, which is more than {minutes} minutes behind the latest "
                f"time recorded, {shown(at)} ({why})")

    def message(self) -> str:
        return f"{self.said()}, so the call is blocked; a person must check the clock and then run: {CONFIRM_CLOCK}"


def _clock(conn: sqlite3.Connection, now: datetime, audit: AuditLog) -> _Clock:
    if now.utcoffset() is None:
        raise ValueError("the guard's clock needs a time zone aware datetime")
    check_tables(conn)
    return _Clock(real_time(now, audit.clock_offset_days), audit.clock_offset_days, _latest_seen(conn),
                  audit.newest_time())


def check_clock(conn: sqlite3.Connection, now: datetime, audit: AuditLog) -> None:
    """Raise ClockError if the clock is behind. Else move the latest time seen up to now. In the caller's transaction."""
    clock = _clock(conn, now, audit)
    if clock.behind():
        raise ClockError(clock.message())
    if clock.latest_seen is None or clock.now > clock.latest_seen:
        conn.execute("UPDATE guard_clock SET latest_seen = ? WHERE id = 1", (to_real(clock.now),))


def clock_problem(conn: sqlite3.Connection, now: datetime, audit: AuditLog) -> str | None:
    """What check_clock would say, and nothing written: for a preview."""
    clock = _clock(conn, now, audit)
    return clock.message() if clock.behind() else None


def confirm_clock(path: Path, audit: AuditLog, *, client: str, person: str, now: datetime | Clock) -> str | None:
    """A person says the clock is right now. Returns what was confirmed, or None if it was not behind (nothing changes).

    The line is written before the commit, so a line that cannot be written leaves everything as it was. It is also then
    the newest line of the log, with the time that is now the latest seen. A clock is read once the write lock is held.
    """
    with transaction(path) as conn:
        now = read_time(now)
        clock = _clock(conn, now, audit)
        if not clock.behind():
            return None
        reference, why = clock.reference()
        audit.write(entry(
            at=now, event="clock_confirmed", client=client, agent=None, tool="clock", outcome="allow",
            reason=f"{person} confirmed the guard's clock: {clock.said()}", person=person,
            measures={"clock_reads": now.isoformat(), "latest_recorded_from": why,
                      "latest_recorded": (reference + timedelta(days=clock.offset_days)).isoformat()},
        ))
        conn.execute("UPDATE guard_clock SET latest_seen = ? WHERE id = 1", (to_real(clock.now),))
    return clock.said()
