"""Hold queue (day 05): calls that wait for a named person, kept in the change record's SQLite file.

States of a hold:
  pending      waits for a person
  approved     a person approved exactly these contents; it can run once
  running      claimed by run_approved: the tool may be running, or may have run
  done         the tool returned
  raised       the tool raised: the call may have got through
  applied      a person checked a running or raised hold and found that it went through
  not_applied  a person checked and found that it did not
  rejected     a person refused it, or withdrew the approval
  expired      it was not approved and run before its deadline
  cancelled    the call changed, or the guard's checks no longer pass; the approval is gone

The contents of a hold are never changed after it is written; only its state, and who decided, change. Every operation
is one transaction, and the line for a state change is in the audit log before that transaction commits. The exception
is done and raised: they are committed first and the outcome line follows, as for a safety stock change.
The fingerprint finds an identical call. It is not tamper protection: whoever can write to the file can change both.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

from guard.audit import AuditLog, entry
from guard.change_record import ChangeRecord, Connection, RecordError, transaction, utc
from guard.exact import canonical

VERSION_KEY = "holds_schema_version"
VERSION = "1"
STATUSES = ("pending", "approved", "running", "done", "raised", "applied", "not_applied", "rejected", "expired", "cancelled")
OPEN = ("pending", "approved", "running", "raised")  # one hold per identical call may be in these
MOVES = {
    "pending": ("approved", "rejected", "expired"),
    "approved": ("rejected", "expired", "cancelled", "running"),
    "running": ("done", "raised", "cancelled", "applied", "not_applied"),  # cancelled: the tool never started
    "raised": ("applied", "not_applied"),
}
# The audit event and outcome written for a move into each state. done and raised have an outcome line instead.
LINES = {
    "approved": ("approved", "allow"), "rejected": ("rejected", "block"), "expired": ("expired", "block"),
    "cancelled": ("cancelled", "block"), "running": ("run", "allow"), "applied": ("resolved", "allow"),
    "not_applied": ("resolved", "allow"),
}


def _quoted(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


SCHEMA = (
    f"""CREATE TABLE holds(
  id INTEGER PRIMARY KEY,
  fingerprint TEXT NOT NULL,
  client TEXT NOT NULL, agent TEXT NOT NULL, tool TEXT NOT NULL, args TEXT NOT NULL,
  effect TEXT NOT NULL, action TEXT NOT NULL, params TEXT NOT NULL,
  resolved TEXT NOT NULL, labels TEXT NOT NULL, value_moved REAL,
  status TEXT NOT NULL CHECK (status IN ({_quoted(STATUSES)})),
  created_at TEXT NOT NULL, expires_at TEXT,
  person TEXT, decided_at TEXT, decision_note TEXT, closed_at TEXT, closed_reason TEXT,
  change_id INTEGER, trace_id TEXT)""",
    f"CREATE UNIQUE INDEX one_open_hold ON holds(fingerprint) WHERE status IN ({_quoted(OPEN)})",
)
ADD_QUEUE = "python -m guard.approvals --client <settings.yaml> add-queue"


class HoldError(RecordError):
    """A hold cannot be used or changed as asked."""


@dataclass(frozen=True)
class HoldRequest:
    """A call that needs a person: what was asked, and what the guard looked up for it."""

    client: str
    agent: str
    tool: str
    args: dict[str, Any]
    effect: str
    action: str
    params: dict[str, Any]
    resolved: dict[str, Any]
    labels: list[dict[str, Any]]  # each {name, reason, numbers}: why a person is needed
    trace_id: str | None = None
    value_moved: float | None = None

    @property
    def fingerprint(self) -> str:
        identity = {name: getattr(self, name) for name in ("client", "agent", "tool", "args", "action", "params", "resolved")}
        return hashlib.sha256(canonical(identity).encode("ascii")).hexdigest()


@dataclass(frozen=True)
class Hold:
    """One row of the queue. The fields are the table's columns, in order."""

    id: int
    fingerprint: str
    client: str
    agent: str
    tool: str
    args: dict[str, Any]
    effect: str
    action: str
    params: dict[str, Any]
    resolved: dict[str, Any]
    labels: list[dict[str, Any]]
    value_moved: float | None
    status: str
    created_at: datetime
    expires_at: datetime | None  # None: it never expires
    person: str | None  # who approved or rejected
    decided_at: str | None
    decision_note: str | None
    closed_at: str | None
    closed_reason: str | None
    change_id: int | None
    trace_id: str | None


COLUMNS = [item.name for item in fields(Hold)]
_JSON_COLUMNS = ("args", "params", "resolved", "labels")


def same_name(one: str, other: str) -> bool:
    """True if two names differ only in case, character width or surrounding space."""
    fold = lambda name: unicodedata.normalize("NFKC", name).strip().casefold()
    return fold(one) == fold(other)


class HoldQueue:
    def __init__(self, path: Path):
        self.path = Path(path)

    @classmethod
    def create(cls, path: Path) -> "HoldQueue":
        """Add the queue to an existing change record. Done once, by a person setting up or upgrading the guard."""
        ChangeRecord.open(path)  # refuses a missing or corrupt record: this never starts one
        with transaction(path) as conn:
            if _columns(conn):
                raise HoldError(f"{path} already has a hold queue; open it instead of adding another")
            for statement in SCHEMA:
                conn.execute(statement)
            conn.execute("INSERT INTO meta VALUES (?, ?)", (VERSION_KEY, VERSION))
        return cls.open(path)

    @classmethod
    def open(cls, path: Path) -> "HoldQueue":
        """Open the queue, or refuse. It never adds or repairs one."""
        queue = cls(path)
        hint = f"(a missing queue is added with: {ADD_QUEUE}; that never repairs or replaces one)"
        if not queue.path.is_file():
            raise HoldError(f"change record {path} is missing, so it has no hold queue {hint}")
        try:
            with Connection(queue.path) as conn:
                healthy = conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
                columns = _columns(conn)
                if not columns:
                    raise HoldError(f"{path} has no hold queue {hint}")
                _check_version(conn, path)
                index = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'one_open_hold'").fetchone()
        except HoldError:
            raise
        except RecordError as err:
            raise HoldError(f"the hold queue cannot be read: {err} {hint}") from err
        if not healthy or columns != COLUMNS or index is None or index[0] != SCHEMA[1]:
            raise HoldError(f"the hold queue in {path} is damaged or is not version {VERSION} {hint}")
        return queue

    @contextmanager
    def locked(self, now: datetime, audit: AuditLog) -> Iterator["QueueTransaction"]:
        """One write transaction on the queue. Holds past their deadline are expired first.

        An exception inside rolls everything back, expiries too. `queue.conn` is the transaction's connection, so a
        change can be reserved and a hold claimed together.
        """
        if now.utcoffset() is None:
            raise ValueError("the hold queue needs a time zone aware datetime")
        with transaction(self.path) as conn:
            _check_version(conn, self.path)
            queue = QueueTransaction(conn, now.astimezone(timezone.utc), audit)
            queue.expire()
            yield queue

    def finish(self, hold_id: int, status: Literal["done", "raised"], now: datetime) -> None:
        """Record what the tool did with a running hold.

        It writes no line and expires nothing, so a broken audit log cannot stop the guard recording that the tool ran.
        """
        if status not in ("done", "raised"):
            raise ValueError(f"finish status must be done or raised, got {status!r}")
        with transaction(self.path) as conn:
            _check_version(conn, self.path)
            cursor = conn.execute("UPDATE holds SET status = ?, closed_at = ? WHERE id = ? AND status = 'running'",
                                  (status, utc(now), hold_id))
            if cursor.rowcount != 1:
                raise HoldError(f"hold #{hold_id} is not running; cannot mark it {status}")


class QueueTransaction:
    """What can be done to holds inside one transaction. Made by HoldQueue.locked()."""

    def __init__(self, conn: sqlite3.Connection, now: datetime, audit: AuditLog):
        self.conn, self.now, self.audit = conn, now, audit

    def get(self, hold_id: object) -> Hold | None:
        if type(hold_id) is not int or not 0 < hold_id < 2**63:  # SQLite would read "1" and True as 1
            return None
        found = self._select("id = ?", (hold_id,))
        return found[0] if found else None

    def open_holds(self) -> list[Hold]:
        return self._select(f"status IN ({_quoted(OPEN)})", ())

    def find_or_add(self, request: HoldRequest, expires_after_hours: int | None) -> tuple[Hold, bool]:
        """The open hold for this call and False, or a new pending one and True. Its line is the caller's.

        A hold that is running or raised matches on client, agent, tool and arguments alone: its message may have gone
        out, so a changed contact must not queue it again. Any other open hold matches on the whole fingerprint.
        """
        found = self._select(
            "status IN ('running', 'raised') AND client = ? AND agent = ? AND tool = ? AND args = ?",
            (request.client, request.agent, request.tool, canonical(request.args)),
        ) or self._select(f"fingerprint = ? AND status IN ({_quoted(OPEN)})", (request.fingerprint,))
        if found:
            return found[0], False
        row = {name: getattr(request, name) for name in
               ("fingerprint", "client", "agent", "tool", "effect", "action", "value_moved", "trace_id")}
        row |= {name: canonical(getattr(request, name)) for name in _JSON_COLUMNS}
        expires = None if expires_after_hours is None else utc(self.now + timedelta(hours=expires_after_hours))
        row |= {"status": "pending", "created_at": utc(self.now), "expires_at": expires}
        marks = ", ".join("?" for _ in row)
        cursor = self.conn.execute(f"INSERT INTO holds ({', '.join(row)}) VALUES ({marks})", tuple(row.values()))
        return self.get(cursor.lastrowid), True

    def move(self, hold: Hold, status: str, reason: str, person: str | None = None) -> Hold:
        """One allowed state change and its audit line. The row must still be in the state `hold` was read in."""
        if status not in MOVES.get(hold.status, ()) or status not in LINES:
            raise HoldError(f"hold #{hold.id} is {hold.status}; it cannot be marked {status}")
        changes: dict[str, str | None] = {"status": status}
        if status in ("approved", "rejected"):
            changes |= {"person": person, "decided_at": utc(self.now)}
        if status == "rejected":
            changes["decision_note"] = reason
        if status not in ("approved", "running"):
            closed = f"{person}: {reason}" if status in ("applied", "not_applied") else reason
            changes |= {"closed_at": utc(self.now), "closed_reason": closed}
        assignments = ", ".join(f"{name} = ?" for name in changes)
        cursor = self.conn.execute(f"UPDATE holds SET {assignments} WHERE id = ? AND status = ?",
                                   (*changes.values(), hold.id, hold.status))
        if cursor.rowcount != 1:
            raise HoldError(f"hold #{hold.id} is no longer {hold.status}; it was not marked {status}")
        moved = replace(hold, **changes)
        event, outcome = LINES[status]
        self.line(moved, event, outcome, reason, person=person, result=status if event == "resolved" else None)
        return moved

    def line(
        self, hold: Hold, event: str, outcome: str, reason: str, *, person: str | None = None, result: str | None = None,
    ) -> None:
        """Write an audit line about a hold."""
        self.audit.write(entry(
            at=self.now, event=event, client=hold.client, agent=hold.agent, tool=hold.tool, args=hold.args,
            action=hold.action, params=hold.params, effect=hold.effect, outcome=outcome, reason=reason, result=result,
            hold_id=hold.id, change_id=hold.change_id, person=person, trace_id=hold.trace_id,
        ))

    def expire(self) -> None:
        """Expire every pending or approved hold whose deadline is now or past."""
        for hold in self._select("status IN ('pending', 'approved')", ()):
            if hold.expires_at is not None and hold.expires_at <= self.now:
                self.move(hold, "expired", f"hold #{hold.id} was not approved and run before {hold.expires_at.isoformat()}")

    def _select(self, where: str, values: tuple) -> list[Hold]:
        rows = self.conn.execute(f"SELECT {', '.join(COLUMNS)} FROM holds WHERE {where} ORDER BY id", values).fetchall()
        return [_hold(dict(zip(COLUMNS, row))) for row in rows]


def _hold(row: dict[str, Any]) -> Hold:
    try:
        for name in _JSON_COLUMNS:
            row[name] = json.loads(row[name])
        for name in ("created_at", "expires_at"):
            row[name] = None if row[name] is None else datetime.fromisoformat(row[name])
    except (ValueError, TypeError) as err:
        raise HoldError(f"the hold queue holds an unreadable row, hold #{row['id']}: {err}") from err
    return Hold(**row)


def _columns(conn: sqlite3.Connection) -> list[str]:
    return [row[1] for row in conn.execute("PRAGMA table_info(holds)")]


def _check_version(conn: sqlite3.Connection, path: Path) -> None:
    found = conn.execute("SELECT value FROM meta WHERE key = ?", (VERSION_KEY,)).fetchone()
    if found != (VERSION,):
        raise HoldError(f"the hold queue in {path} is not version {VERSION} (it says {found!r}), so it is not used; "
                        f"{ADD_QUEUE} only adds a missing queue and will not change this one")
