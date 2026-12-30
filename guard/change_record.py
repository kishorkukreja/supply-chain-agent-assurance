"""Change record (day 02): which ChangeSafetyStock calls ran, kept in SQLite so it survives restarts.

Lifecycle of a row:
  started      written, in the same transaction as the limit and label checks, before the tool runs
  done         the tool returned
  raised       the tool raised: the change may have reached the planning system
  applied      a person checked a started or raised change and found it in the planning system
  not_applied  a person checked and found it did not reach the planning system

Each row keeps the stock value of its move (`value`), worked out when the change was made, so a later change of the unit
cost does not alter what a month's totals count. A row made before that column existed has NULL, and is valued at today's
unit cost. A version 1 record is upgraded once by a person (`add_change_values`).

A started row whose process died, or a raised row, blocks its SKU and site in every run until a person
resolves it, because nobody knows the current level. Only not_applied rows leave the run free.
An unreadable, corrupt or missing record raises RecordError, and the guard blocks: it never starts afresh.

The hold queue (guard/holds.py) is another table in the same file, so one transaction reads this record, judges a
change and then either reserves the run here or holds the call there. read_state, start_change and close_change work on
that transaction's connection.
"""
from __future__ import annotations

import math
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Literal

from guard.limits import is_run_id, previous_run

SCHEMA_VERSION = "2"
SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE changes(
  id INTEGER PRIMARY KEY,
  sku TEXT NOT NULL, site TEXT NOT NULL, run_id TEXT NOT NULL,
  old_value INTEGER NOT NULL, new_value INTEGER NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('started', 'done', 'raised', 'applied', 'not_applied')),
  started_at TEXT NOT NULL, finished_at TEXT, tool TEXT NOT NULL, note TEXT, value REAL);
CREATE UNIQUE INDEX one_change_per_run ON changes(sku, site, run_id) WHERE status != 'not_applied';
"""
COLUMNS_V1 = ["id", "sku", "site", "run_id", "old_value", "new_value", "status", "started_at", "finished_at", "tool", "note"]
COLUMNS = [*COLUMNS_V1, "value"]
ADD_CHANGE_VALUES = "python -m guard.approvals --client <settings.yaml> add-change-values"
UNKNOWN = ("started", "raised")  # it may have: a person must check


class RecordError(RuntimeError):
    """The change record cannot be trusted. The guard blocks."""


Move = tuple[str, int, int, float | None]  # sku, old level, new level, the stock value stored with it (None: made before)


@dataclass(frozen=True)
class RecordState:
    recorded_value: int | None  # level set by the latest change that ran on or after level_as_of
    unresolved_id: int | None  # a started or raised change for this SKU and site, in any run
    run_change_id: int | None  # the change that already used this run
    raised_before: tuple[bool, bool] = (False, False)  # a raise that ran, in the month before and the one before that
    run_raises: tuple[Move, ...] = ()  # every raise in this run that may have run
    run_cuts: tuple[Move, ...] = ()  # the same for every cut
    last_started_at: datetime | None = None  # the latest change of this SKU and site, in any run, not not_applied


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    reason: str
    old_value: int | None = None
    new_value: int | None = None


class ChangeRecord:
    def __init__(self, path: Path):
        self.path = Path(path)

    @classmethod
    def create(cls, path: Path) -> "ChangeRecord":
        path = Path(path)
        if path.exists():
            raise RecordError(f"{path} already exists; open it instead of creating a new record")
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(f"file:{path}?mode=rwc", uri=True)) as conn:
            conn.executescript(SCHEMA)
            conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
            conn.commit()
        return cls.open(path)

    @classmethod
    def open(cls, path: Path) -> "ChangeRecord":
        record = cls(path)
        if not record.path.is_file():
            raise RecordError(f"change record {record.path} is missing; refusing to start a new one silently")
        with Connection(record.path) as conn:
            healthy, version, columns, indexed = _shape(conn)
        if not healthy:
            raise RecordError(f"change record {record.path} failed its integrity check")
        if version == ("1",):
            raise RecordError(f"change record {record.path} is schema version 1, from before a change kept its stock value; "
                              f"a person runs this once to upgrade it: {ADD_CHANGE_VALUES}")
        if version != (SCHEMA_VERSION,) or columns != COLUMNS or not indexed:
            raise RecordError(f"change record {record.path} does not have schema version {SCHEMA_VERSION}")
        return record

    def state(self, sku: str, site: str, run: str, level_as_of: date) -> RecordState:
        """The state outside any transaction, for a preview. A decision that reserves reads it with read_state."""
        with Connection(self.path) as conn:
            return read_state(conn, sku, site, run, level_as_of)

    def finish(self, change_id: int, status: Literal["done", "raised"], now: datetime) -> None:
        if status not in ("done", "raised"):
            raise ValueError(f"finish status must be done or raised, got {status!r}")
        self._update(change_id, ("started",), status, now, None)

    def resolve(self, change_id: int, applied: bool, note: str, now: datetime) -> None:
        """A person's verdict on a started or raised change. Never called by the guard or any mapped tool."""
        if not isinstance(note, str) or not note.strip():
            raise ValueError("resolving a change needs a note saying what the person checked")
        self._update(change_id, UNKNOWN, "applied" if applied else "not_applied", now, note.strip())

    def _update(self, change_id: int, from_statuses: tuple[str, ...], status: str, now: datetime, note: str | None) -> None:
        with Connection(self.path) as conn:
            close_change(conn, change_id, from_statuses, status, now, note)


def _shape(conn: sqlite3.Connection) -> tuple[bool, tuple | None, list[str], bool]:
    """Whether the file passes its integrity check, its schema version row, its `changes` columns and its unique index."""
    healthy = conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    columns = [row[1] for row in conn.execute("PRAGMA table_info(changes)")]
    index = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'one_change_per_run'").fetchone()
    return healthy, version, columns, index is not None and "not_applied" in index[0]


def add_change_values(path: Path) -> bool:
    """Upgrade a healthy version 1 record to version 2: True if upgraded, False if it already is version 2.

    One transaction adds the `value` column (NULL for every row already there) and moves the version up. Anything that
    is not exactly a healthy version 1 or version 2 record is refused and changed in no way.
    """
    path = Path(path)
    if not path.is_file():
        raise RecordError(f"change record {path} is missing; refusing to start a new one silently")
    with transaction(path) as conn:
        healthy, version, columns, indexed = _shape(conn)
        if healthy and indexed and (version, columns) == ((SCHEMA_VERSION,), COLUMNS):
            return False
        if not (healthy and indexed and (version, columns) == (("1",), COLUMNS_V1)):
            raise RecordError(f"change record {path} is not a healthy schema version 1 record, so it is not upgraded and "
                              "nothing was changed")
        conn.execute("ALTER TABLE changes ADD COLUMN value REAL")
        if conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (SCHEMA_VERSION,)).rowcount != 1:
            raise RecordError(f"change record {path} has no schema version row to move up, so nothing was changed")
    return True


class Connection:
    """One SQLite connection per operation (safe across threads and processes). Every SQLite error becomes RecordError."""

    def __init__(self, path: Path):
        self.path = path

    def __enter__(self) -> sqlite3.Connection:
        try:
            # mode=rw: never create a missing file, so a deleted record cannot quietly become an empty one.
            self.conn = sqlite3.connect(f"file:{self.path}?mode=rw", uri=True, timeout=30, isolation_level=None)
        except sqlite3.Error as err:
            raise RecordError(f"cannot open change record {self.path}: {err}") from err
        return self.conn

    def __exit__(self, exc_type, exc, tb) -> None:
        self.conn.close()
        if isinstance(exc, sqlite3.Error):
            raise RecordError(f"change record {self.path} is unreadable: {exc}") from exc


@contextmanager
def transaction(path: Path) -> Iterator[sqlite3.Connection]:
    """One write transaction on the record file. BEGIN IMMEDIATE, then COMMIT, or ROLLBACK on any exception.

    BEGIN IMMEDIATE takes the write lock before anything is read, so two callers cannot both act on the same state.
    """
    with Connection(path) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


Clock = Callable[[], datetime]


def read_time(now: datetime | Clock) -> datetime:
    """A moment, or the clock to read it from. A caller that holds the write lock passes the clock and reads it here,
    so the time it writes down is not older than the time it waited for the lock."""
    return now if isinstance(now, datetime) else now()


def utc(now: datetime) -> str:
    """Times are stored in UTC so that text order is time order."""
    return now.astimezone(timezone.utc).isoformat()


def start_change(
    conn: sqlite3.Connection, sku: str, site: str, run: str, old_value: int, new_value: int, tool: str, now: datetime,
    *, value: float,
) -> int:
    """Write the started row that uses the run. The caller's transaction has read the state and judged the change.

    `value` is the stock value of the move as judged (measures["value_moved"]). It stays with the row for the month's totals.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError(f"a change's stock value must be a finite number, 0 or more, not {value!r}")
    return conn.execute(
        "INSERT INTO changes (sku, site, run_id, old_value, new_value, status, started_at, tool, value)"
        " VALUES (?, ?, ?, ?, ?, 'started', ?, ?, ?)",
        (sku, site, run, old_value, new_value, utc(now), tool, float(value)),
    ).lastrowid


def close_change(
    conn: sqlite3.Connection, change_id: int, from_statuses: tuple[str, ...], status: str, now: datetime,
    note: str | None,
) -> None:
    marks = ", ".join("?" for _ in from_statuses)
    cursor = conn.execute(
        f"UPDATE changes SET status = ?, finished_at = ?, note = COALESCE(?, note) WHERE id = ? AND status IN ({marks})",
        (status, utc(now), note, change_id, *from_statuses),
    )
    if cursor.rowcount != 1:
        raise RecordError(f"change #{change_id} is not {' or '.join(from_statuses)}; cannot mark it {status}")


def change_status(conn: sqlite3.Connection, change_id: int) -> str:
    found = conn.execute("SELECT status FROM changes WHERE id = ?", (change_id,)).fetchone()
    if found is None:
        raise RecordError(f"there is no change #{change_id}")
    return found[0]


def read_state(conn: sqlite3.Connection, sku: str, site: str, run: str, level_as_of: date) -> RecordState:
    try:
        return _read_state(conn, sku, site, run, level_as_of)
    except (ValueError, TypeError) as err:
        raise RecordError(f"change record holds an unreadable row for {sku} at {site}: {err}") from err


def _read_state(conn: sqlite3.Connection, sku: str, site: str, run: str, level_as_of: date) -> RecordState:
    ran = conn.execute(
        "SELECT new_value, started_at FROM changes WHERE sku = ? AND site = ? AND status IN ('done', 'applied')"
        " ORDER BY started_at DESC, id DESC",
        (sku, site),
    ).fetchall()
    recorded = next((value for value, started in ran if datetime.fromisoformat(started).date() >= level_as_of), None)
    unresolved = conn.execute(
        "SELECT id FROM changes WHERE sku = ? AND site = ? AND status IN ('started', 'raised') ORDER BY id LIMIT 1",
        (sku, site),
    ).fetchone()
    used = conn.execute(
        "SELECT id FROM changes WHERE sku = ? AND site = ? AND run_id = ? AND status != 'not_applied' LIMIT 1",
        (sku, site, run),
    ).fetchone()
    if recorded is not None and not _is_level(recorded):
        raise RecordError(f"change record holds an invalid level {recorded!r} for {sku} at {site}")
    month_before = previous_run(run)
    raised_before = tuple(_raised(conn, sku, site, month) for month in (month_before, previous_run(month_before)))
    moves = _run_moves(conn, run)
    return RecordState(recorded, unresolved[0] if unresolved else None, used[0] if used else None, raised_before,
                       run_raises=tuple(move for move in moves if move[2] > move[1]),
                       run_cuts=tuple(move for move in moves if move[2] < move[1]),
                       last_started_at=_last_started(conn, sku, site))


def _last_started(conn: sqlite3.Connection, sku: str, site: str) -> datetime | None:
    rows = conn.execute(
        "SELECT started_at FROM changes WHERE sku = ? AND site = ? AND status != 'not_applied'", (sku, site),
    ).fetchall()
    return max((datetime.fromisoformat(started) for (started,) in rows), default=None)


def _raised(conn: sqlite3.Connection, sku: str, site: str, run: str) -> bool:
    """True if a raise ran for this SKU and site in that run: a done or applied change that went up."""
    rows = conn.execute(
        "SELECT old_value, new_value FROM changes WHERE sku = ? AND site = ? AND run_id = ? AND status IN ('done', 'applied')",
        (sku, site, run),
    ).fetchall()
    for old, new in rows:
        if not (_is_level(old) and _is_level(new)):
            raise RecordError(f"change record holds an invalid level for {sku} at {site} in run {run}")
    return any(new > old for old, new in rows)


def _check_runs(conn: sqlite3.Connection) -> None:
    """Every row that counts, on any item, must name a month. A damaged one would be left out of every month's total."""
    for change_id, run in conn.execute("SELECT id, run_id FROM changes WHERE status != 'not_applied' ORDER BY id"):
        if not is_run_id(run):
            raise RecordError(f"change record holds change #{change_id} with a month that cannot be read: {run!r:.40}")


def _run_rows(conn: sqlite3.Connection, run: str) -> list[tuple[int, str, int, int, float | None]]:
    """(id, sku, old, new, stored value) of every change in the run, on any item, except those a person found did not
    reach the planning system. A row that cannot be read raises RecordError and names the change."""
    _check_runs(conn)
    rows = conn.execute(
        "SELECT id, sku, old_value, new_value, value FROM changes WHERE run_id = ? AND status != 'not_applied' ORDER BY id",
        (run,),
    ).fetchall()
    for change_id, sku, old, new, value in rows:
        if not (isinstance(sku, str) and _is_level(old) and _is_level(new)):
            raise RecordError(f"change record holds an unreadable change #{change_id} for {sku!r} in run {run}")
        if value is not None and not (type(value) is float and math.isfinite(value) and value >= 0):
            raise RecordError(f"change record holds a stock value that cannot be used for change #{change_id}: {value!r}")
    return rows


def _run_moves(conn: sqlite3.Connection, run: str) -> list[Move]:
    return [(sku, old, new, value) for _, sku, old, new, value in _run_rows(conn, run)]


def cuts_in_run(conn: sqlite3.Connection, run: str) -> list[tuple[int, float | None]]:
    """(change id, stored value) of every cut in the run that may have run, on any item. The value is None for a change
    made before the record kept values. For a person's view of the month's cuts (guard/approvals.py)."""
    return [(change_id, value) for change_id, _, old, new, value in _run_rows(conn, run) if new < old]


def changed_pairs(conn: sqlite3.Connection, run: str) -> set[tuple[str, str]]:
    """(sku, site) of every change in the run that may have run, a raise too: only one can run for an item and site a month.

    For a person's view of the month's cuts (guard/month_cuts.py)."""
    _check_runs(conn)
    return set(conn.execute("SELECT sku, site FROM changes WHERE run_id = ? AND status != 'not_applied'", (run,)).fetchall())


def _is_level(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0
