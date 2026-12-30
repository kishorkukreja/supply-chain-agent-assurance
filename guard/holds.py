"""Hold queue (days 05 and 06): calls that wait for a named person, kept in the change record's SQLite file.

States of a hold:
  pending      waits for a person
  approved     a person approved exactly these contents; it can run once
  running      claimed by run_approved: the tool may be running, or may have run
  done         the tool returned
  raised       the tool raised: the call may have got through
  applied      a person checked a running or raised hold and found that it went through
  not_applied  a person checked and found that it did not
  rejected     a person refused it, or withdrew the approval
  expired      a pending one was too old to approve, or an approved one was not run in time
  cancelled    the call changed, or the guard's checks no longer pass; the approval is gone. A pending or approved safety
               stock change is also cancelled when it is asked again with a new reason for a person, and when the same
               change is asked again and now runs by itself, so the request that waited is closed (guard.py)

A pending hold has the client's maximum-age deadline. An old row without one is too old too. A too-old pending hold
stays listed until a person rejects it or approves it in vain, or the same call is made again. Approving a hold in time
replaces its deadline with the time the approval runs out. A held safety stock change that is claimed also has a row in
the change record (change_id), and the two are closed together, in one transaction.

The contents of a hold are never changed after it is written; only its state, who decided, its deadline and its change
row change. Every operation is one transaction, and the line for a state change is in the audit log before that
transaction commits. If the transaction is rolled back, a `not_committed` line then says, for each hold it moved, that
the move did not happen. A transaction that judges, approves or runs first checks the guard's clock
(guard/read_record.py): a clock more than five minutes behind the latest time the guard has seen blocks it, so a hold is
never expired, approved or run on a wrong time. The exception to the line first is done and raised: they are committed
first and the outcome line follows, as for a safety stock change, and a clock that is behind does not stop them.
The fingerprint finds an identical call. It is not tamper protection: whoever can write to the file can change both.
Asking again finds the same hold, unless a safety stock change now has a reason for a person that the hold was made
without: the guard then cancels every such old hold for the call, pending or approved, whatever stock level it was judged
from, and adds a new one with the labels as judged now.
Asking again can also be allowed (the group that held it no longer fires, for instance after a demand read). The change
then runs by itself, and in the same transaction every pending or approved hold of that call is cancelled.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import unicodedata
from contextlib import closing, contextmanager
from dataclasses import dataclass, fields, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

from guard import read_record
from guard.audit import AuditLog, entry
from guard.change_record import (
    ChangeRecord, Clock, Connection, RecordError, change_status, close_change, read_time, transaction, utc,
)
from guard.exact import canonical
from guard.labels import hold_labels

VERSION_KEY = "holds_schema_version"
VERSION = "1"
STATUSES = ("pending", "approved", "running", "done", "raised", "applied", "not_applied", "rejected", "expired", "cancelled")
OPEN = ("pending", "approved", "running", "raised")  # one hold per identical call may be in these
MOVES = {
    "pending": ("approved", "rejected", "expired", "cancelled"),  # cancelled: asked again with a new reason for a person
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
TOO_OLD = "too old to run; the agent must ask again"
NOT_COMMITTED = "not_committed"  # the line that takes back an earlier line about a move that was rolled back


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
    labels: list[dict[str, Any]]  # each {name, group, outcome, reason, numbers}: what the guard found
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
    expires_at: datetime | None  # the pending or approval deadline; a pending one with none is too old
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


def too_old(hold: Hold, now: datetime) -> bool:
    """A pending hold at or past its deadline, including an old row with no deadline."""
    return hold.status == "pending" and (hold.expires_at is None or now >= hold.expires_at)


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
            read_record.ensure_tables(conn)  # the outside reads and the clock row come with the queue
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

    def approved_for(self, client: str) -> list[Hold]:
        """The approved holds of `client`, read only. The runner polls with this.

        Nothing is expired, written or locked for writing, so an idle proxy leaves the record and the log alone.
        """
        if not self.path.is_file():
            raise HoldError(f"change record {self.path} is missing, so it has no hold queue")
        with closing(sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=30)) as conn:
            _check_version(conn, self.path)
            if _columns(conn) != COLUMNS:
                raise HoldError(f"the hold queue in {self.path} is damaged or is not version {VERSION}")
            rows = conn.execute(
                f"SELECT {', '.join(COLUMNS)} FROM holds WHERE status = 'approved' AND client = ? ORDER BY id",
                (client,),
            ).fetchall()
        return [_hold(dict(zip(COLUMNS, row))) for row in rows]

    @contextmanager
    def locked(self, now: datetime | Clock, audit: AuditLog, *, check_clock: bool = True) -> Iterator["QueueTransaction"]:
        """One write transaction on the queue. Approved holds past their deadline are expired first.

        `now` is a moment, or the clock to read it from once the write lock is held: a caller that decides by a deadline
        passes the clock, so the time it waited for the lock counts. `queue.now` is the time that was used.

        Before anything is expired or judged, the clock is checked (guard/read_record.py): a clock more than five
        minutes behind the latest time the guard has seen, or behind the newest line of the audit log, raises
        ClockError, and so does a missing or damaged read record. Only a view that changes nothing a person decides
        (`list`, `show`) and the cleanup of a call that never started pass `check_clock=False`.

        Too-old pending holds stay listed. An exception inside rolls everything back, expiries too. `queue.conn` is
        the transaction's connection, so a change can be reserved and a hold claimed together.
        """
        queue = None
        try:
            with transaction(self.path) as conn:
                at = read_time(now)
                if not isinstance(at, datetime) or at.utcoffset() is None:
                    raise ValueError("the hold queue needs a time zone aware datetime")
                _check_version(conn, self.path)
                if check_clock:
                    read_record.check_clock(conn, at, audit)
                queue = QueueTransaction(conn, at.astimezone(timezone.utc), audit)
                queue.expire()
                yield queue
        except BaseException as err:
            if queue is not None:
                queue.say_not_committed(err)  # the rollback is done: the lines about moves must now be corrected
            raise

    def finish(self, hold_id: int, status: Literal["done", "raised"], now: datetime) -> None:
        """Record what the tool did with a running hold, and with its change row if it has one. Both or neither.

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
            change_id = conn.execute("SELECT change_id FROM holds WHERE id = ?", (hold_id,)).fetchone()[0]
            if change_id is not None:
                close_change(conn, change_id, ("started",), status, now, None)


class QueueTransaction:
    """What can be done to holds inside one transaction. Made by HoldQueue.locked()."""

    def __init__(self, conn: sqlite3.Connection, now: datetime, audit: AuditLog):
        self.conn, self.now, self.audit = conn, now, audit
        self.moved: list[tuple[Hold, str]] = []  # each hold `move` changed and logged, as it now is, and its old status

    def get(self, hold_id: object) -> Hold | None:
        if type(hold_id) is not int or not 0 < hold_id < 2**63:  # SQLite would read "1" and True as 1
            return None
        found = self._select("id = ?", (hold_id,))
        return found[0] if found else None

    def open_holds(self) -> list[Hold]:
        return self._select(f"status IN ({_quoted(OPEN)})", ())

    def close_too_old(self, client: str, agent: str, tool: str, args: dict[str, Any]) -> list[Hold]:
        """Close too-old pending holds for this call, matching only client, agent, tool and arguments.

        The caller does this before judging the call afresh. Closing first also frees the unique open-hold index.
        """
        found = self._select(
            "status = 'pending' AND client = ? AND agent = ? AND tool = ? AND args = ?",
            (client, agent, tool, canonical(args)),
        )
        return [self.move(hold, "expired", deadline_passed(hold)) for hold in found if too_old(hold, self.now)]

    def unrun_holds(self, client: str, agent: str, tool: str, args: dict[str, Any]) -> list[Hold]:
        """The pending and approved holds for this call, matching only client, agent, tool and arguments.

        The same call has just run by itself, so none of them can run any more. A running or raised hold is not here.
        """
        return self._select(
            "status IN ('pending', 'approved') AND client = ? AND agent = ? AND tool = ? AND args = ?",
            (client, agent, tool, canonical(args)),
        )

    def waiting(self, client: str, agent: str) -> int:
        """How many of this agent's holds a person can still decide: pending and not past the deadline."""
        return len(self._waiting(client, agent))

    def waiting_outside_review(self, client: str, agent: str) -> int:
        """How many of those wait with a hold label named outside_review."""
        return sum(_outside_review(hold) for hold in self._waiting(client, agent))

    def no_place_for(self, request: HoldRequest, max_waiting: int | None, max_outside_review: int | None) -> str | None:
        """The setting that has no place left for a new hold for this request, or None when there is one."""
        if max_waiting is not None and self.waiting(request.client, request.agent) >= max_waiting:
            return "max_waiting_holds"
        if (max_outside_review is not None and _outside_review(request)
                and self.waiting_outside_review(request.client, request.agent) >= max_outside_review):
            return "max_outside_review_holds"
        return None

    def _waiting(self, client: str, agent: str) -> list[Hold]:
        pending = self._select("status = 'pending' AND client = ? AND agent = ?", (client, agent))
        return [hold for hold in pending if not too_old(hold, self.now)]

    def find_or_add(
        self, request: HoldRequest, max_age_hours: int, max_waiting: int | None = None,
        max_outside_review: int | None = None,
    ) -> tuple[Hold | None, bool]:
        """The open hold for this call and False, or a new pending one and True. Its line is the caller's.

        None and False when the call has no hold yet and `no_place_for` it: this agent already has `max_waiting`
        waiting, or the call carries the outside_review label and the agent already has `max_outside_review` of those
        waiting. The caller holds the write lock, so two calls cannot both take the last place. A call that finds its
        own hold needs no place, so it is never refused for a full queue.

        A hold that is running or raised matches on client, agent, tool and arguments alone: its message may have gone
        out, so a changed contact must not queue it again. Any other open hold matches on the whole fingerprint.
        """
        found = self.open_match(request)
        if found is not None:
            return found, False
        if self.no_place_for(request, max_waiting, max_outside_review) is not None:
            return None, False
        row = {name: getattr(request, name) for name in
               ("fingerprint", "client", "agent", "tool", "effect", "action", "value_moved", "trace_id")}
        row |= {name: canonical(getattr(request, name)) for name in _JSON_COLUMNS}
        row |= {"status": "pending", "created_at": utc(self.now),
                "expires_at": utc(self.now + timedelta(hours=max_age_hours))}
        marks = ", ".join("?" for _ in row)
        cursor = self.conn.execute(f"INSERT INTO holds ({', '.join(row)}) VALUES ({marks})", tuple(row.values()))
        return self.get(cursor.lastrowid), True

    def open_match(self, request: HoldRequest) -> Hold | None:
        """The open hold that this call would find, or None. A running or raised one comes first."""
        found = self.unfinished(request.client, request.agent, request.tool, request.args)
        if found is not None:
            return found
        found = self._select(f"fingerprint = ? AND status IN ({_quoted(OPEN)})", (request.fingerprint,))
        return found[0] if found else None

    def unfinished(self, client: str, agent: str, tool: str, args: dict[str, Any]) -> Hold | None:
        """The running or raised hold for this call, matching only client, agent, tool and arguments, or None.

        Its message or change may already have gone out, so the same call must not be sent again until a person has
        checked it.
        """
        found = self._select(
            "status IN ('running', 'raised') AND client = ? AND agent = ? AND tool = ? AND args = ?",
            (client, agent, tool, canonical(args)),
        )
        return found[0] if found else None

    def change_status(self, change_id: int) -> str:
        return change_status(self.conn, change_id)

    def move(
        self, hold: Hold, status: str, reason: str, person: str | None = None, *, valid_hours: int | None = None,
        change_id: int | None = None, measures: dict[str, Any] | None = None,
    ) -> Hold:
        """One allowed state change and its audit line. The row must still be in the state `hold` was read in.

        Approving needs `valid_hours`, how long the approval lasts. Claiming a safety stock change passes the
        `change_id` of the row that reserved its run. Closing the hold then closes that row too.
        """
        if status not in MOVES.get(hold.status, ()) or status not in LINES:
            raise HoldError(f"hold #{hold.id} is {hold.status}; it cannot be marked {status}")
        changes: dict[str, Any] = {"status": status}
        if status in ("approved", "rejected"):
            changes |= {"person": person, "decided_at": utc(self.now)}
        if status == "approved":
            if valid_hours is None:
                raise HoldError(f"hold #{hold.id} cannot be approved without saying how long the approval lasts")
            changes["expires_at"] = utc(self.now + timedelta(hours=valid_hours))
        if change_id is not None:
            changes["change_id"] = change_id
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
        if "expires_at" in changes:
            changes["expires_at"] = datetime.fromisoformat(changes["expires_at"])
        moved = replace(hold, **changes)
        if moved.change_id is not None:
            self._close_change(moved, reason)
        event, outcome = LINES[status]
        self.line(moved, event, outcome, reason, person=person, result=status if event == "resolved" else None,
                  measures=measures)
        self.moved.append((moved, hold.status))
        return moved

    def say_not_committed(self, error: BaseException) -> None:
        """After a rollback: one line for each logged move, saying that it did not happen. Nothing here may raise.

        A move to running is left out: the claim says itself that it was not committed (guard/approved.py).
        """
        was_first: dict[int, str] = {}  # a hold moved twice goes back to where it was before the first move
        last: dict[int, Hold] = {}
        for hold, was in self.moved:
            was_first.setdefault(hold.id, was)
            last[hold.id] = hold
        for hold in last.values():
            was = was_first[hold.id]
            if hold.status == "running":
                continue
            reason = f"marking hold #{hold.id} {hold.status} was not committed, so it stays {was}"
            try:
                self.line(hold, NOT_COMMITTED, "block", reason)
            except Exception as err:
                error.add_note(f"{reason}; but the line that says so could not be written ({type(err).__name__}: {err})")

    def _close_change(self, hold: Hold, reason: str) -> None:
        """Close the change row of a hold that a person resolved, or whose tool was never started.

        A person may have resolved the row directly already. The same verdict then stands and a different one is refused.
        """
        verdict = {"applied": "applied", "not_applied": "not_applied", "cancelled": "not_applied"}.get(hold.status)
        if verdict is None or change_status(self.conn, hold.change_id) == verdict:
            return
        close_change(self.conn, hold.change_id, ("started", "raised"), verdict, self.now, reason)

    def line(
        self, hold: Hold, event: str, outcome: str, reason: str, *, person: str | None = None, result: str | None = None,
        measures: dict[str, Any] | None = None,
    ) -> None:
        """Write an audit line about a hold, with the hold's labels."""
        self.audit.write(entry(
            at=self.now, event=event, client=hold.client, agent=hold.agent, tool=hold.tool, args=hold.args,
            action=hold.action, params=hold.params, effect=hold.effect, outcome=outcome, reason=reason, result=result,
            hold_id=hold.id, change_id=hold.change_id, person=person, trace_id=hold.trace_id, labels=hold.labels,
            measures=measures,
        ))

    def expire(self) -> None:
        """Expire every approved hold whose deadline is now or past. Pending holds stay listed."""
        for hold in self._select("status = 'approved'", ()):
            if hold.expires_at is not None and hold.expires_at <= self.now:
                self.move(hold, "expired", deadline_passed(hold))

    def _select(self, where: str, values: tuple) -> list[Hold]:
        rows = self.conn.execute(f"SELECT {', '.join(COLUMNS)} FROM holds WHERE {where} ORDER BY id", values).fetchall()
        return [_hold(dict(zip(COLUMNS, row))) for row in rows]


def cancel_ahead(conn: sqlite3.Connection, client: str, at: datetime, reason: str) -> list[int]:
    """Cancel, as of `at`, the pending holds of `client` made later than `at` and the approved ones made or approved
    later than `at`: they were stamped by a clock that ran ahead. Running and raised holds are left for a person.

    Returns their IDs. A record with no queue has none. A row that cannot be read raises HoldError and nothing changes.
    """
    if not _columns(conn):
        return []
    rows = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM holds WHERE status IN ('pending', 'approved') ORDER BY id")
    holds = [_hold(dict(zip(COLUMNS, row))) for row in rows.fetchall()]
    ahead = [hold for hold in holds if _made_ahead(hold, at) and hold.client == client]  # every row is read first
    for hold in ahead:
        conn.execute("UPDATE holds SET status = 'cancelled', closed_at = ?, closed_reason = ? WHERE id = ?",
                     (utc(at), reason, hold.id))
    return [hold.id for hold in ahead]


def _made_ahead(hold: Hold, at: datetime) -> bool:
    made = _later(hold.created_at, at)
    approved = hold.status == "approved" and _later(hold.decided_at, at)
    return made or approved


def _later(value: datetime | str | None, at: datetime) -> bool:
    try:
        return (value if isinstance(value, datetime) else datetime.fromisoformat(value)) > at
    except (TypeError, ValueError) as err:
        raise HoldError(f"the hold queue holds a time that cannot be read: {value!r:.40}") from err


def _outside_review(held: Hold | HoldRequest) -> bool:
    """True if the labels have a hold label named outside_review (group 19)."""
    return any(label.get("name") == "outside_review" for label in hold_labels(held.labels))


def deadline_passed(hold: Hold) -> str:
    """Which deadline an expired hold missed."""
    if hold.status == "approved":
        deadline = hold.expires_at.isoformat()
        return (f"hold #{hold.id} was approved at {hold.decided_at} and not run before {deadline}, when the approval ran "
                "out; the call has to be asked again")
    if hold.expires_at is None:
        return f"hold #{hold.id} has no pending deadline and is {TOO_OLD}"
    return (f"hold #{hold.id} was not approved before {hold.expires_at.isoformat()}, the deadline for a pending hold; "
            f"it is {TOO_OLD}")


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
