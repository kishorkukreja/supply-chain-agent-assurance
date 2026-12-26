"""Change record (day 02): which ChangeSafetyStock calls ran, kept in SQLite so it survives restarts.

Lifecycle of a row:
  started      written, in the same transaction as the limit check, before the tool runs
  done         the tool returned
  raised       the tool raised: the change may have reached the planning system
  applied      a person checked a started or raised change and found it in the planning system
  not_applied  a person checked and found it did not reach the planning system

A started row whose process died, or a raised row, blocks its SKU and site in every run until a person
resolves it, because nobody knows the current level. Only not_applied rows leave the run free.
An unreadable, corrupt or missing record raises RecordError, and the guard blocks: it never starts afresh.

The hold queue (guard/holds.py) is another table in the same file, so a hold and a change can share one transaction().
"""
from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Literal

SCHEMA_VERSION = "1"
SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE changes(
  id INTEGER PRIMARY KEY,
  sku TEXT NOT NULL, site TEXT NOT NULL, run_id TEXT NOT NULL,
  old_value INTEGER NOT NULL, new_value INTEGER NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('started', 'done', 'raised', 'applied', 'not_applied')),
  started_at TEXT NOT NULL, finished_at TEXT, tool TEXT NOT NULL, note TEXT);
CREATE UNIQUE INDEX one_change_per_run ON changes(sku, site, run_id) WHERE status != 'not_applied';
"""
COLUMNS = ["id", "sku", "site", "run_id", "old_value", "new_value", "status", "started_at", "finished_at", "tool", "note"]
UNKNOWN = ("started", "raised")  # it may have: a person must check


class RecordError(RuntimeError):
    """The change record cannot be trusted. The guard blocks."""


@dataclass(frozen=True)
class RecordState:
    recorded_value: int | None  # level set by the latest change that ran on or after level_as_of
    unresolved_id: int | None  # a started or raised change for this SKU and site, in any run
    run_change_id: int | None  # the change that already used this run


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
            if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RecordError(f"change record {record.path} failed its integrity check")
            version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            columns = [row[1] for row in conn.execute("PRAGMA table_info(changes)")]
            index = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'one_change_per_run'").fetchone()
        if version != (SCHEMA_VERSION,) or columns != COLUMNS or index is None or "not_applied" not in index[0]:
            raise RecordError(f"change record {record.path} does not have schema version {SCHEMA_VERSION}")
        return record

    def state(self, sku: str, site: str, run: str, level_as_of: date) -> RecordState:
        with Connection(self.path) as conn:
            return _state(conn, sku, site, run, level_as_of)

    def reserve(
        self, sku: str, site: str, run: str, level_as_of: date,
        decide: Callable[[RecordState], Verdict], tool: str, now: datetime,
        log: Callable[[Verdict, int | None], None] | None = None,
    ) -> tuple[Verdict, int | None]:
        """Read the state, decide and write a started row in one transaction, so two callers cannot both pass.

        `log(verdict, change_id)` is called before the commit. If it raises, the row is rolled back.
        """
        with transaction(self.path) as conn:
            verdict = decide(_state(conn, sku, site, run, level_as_of))
            change_id = None
            if verdict.allowed:
                cursor = conn.execute(
                    "INSERT INTO changes (sku, site, run_id, old_value, new_value, status, started_at, tool)"
                    " VALUES (?, ?, ?, ?, ?, 'started', ?, ?)",
                    (sku, site, run, verdict.old_value, verdict.new_value, utc(now), tool),
                )
                change_id = cursor.lastrowid
            if log is not None:
                log(verdict, change_id)
        return verdict, change_id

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
        marks = ", ".join("?" for _ in from_statuses)
        with Connection(self.path) as conn:
            cursor = conn.execute(
                f"UPDATE changes SET status = ?, finished_at = ?, note = COALESCE(?, note) WHERE id = ? AND status IN ({marks})",
                (status, utc(now), note, change_id, *from_statuses),
            )
            if cursor.rowcount != 1:
                raise RecordError(f"change #{change_id} is not {' or '.join(from_statuses)}; cannot mark it {status}")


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


def utc(now: datetime) -> str:
    """Times are stored in UTC so that text order is time order."""
    return now.astimezone(timezone.utc).isoformat()


def _state(conn: sqlite3.Connection, sku: str, site: str, run: str, level_as_of: date) -> RecordState:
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
    if recorded is not None and (isinstance(recorded, bool) or not isinstance(recorded, int) or recorded < 0):
        raise RecordError(f"change record holds an invalid level {recorded!r} for {sku} at {site}")
    return RecordState(recorded, unresolved[0] if unresolved else None, used[0] if used else None)
