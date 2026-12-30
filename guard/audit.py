"""Audit log (day 05): one JSON object per line, appended to a file and on disk before write() returns.

The log is only ever added to by this code, and a missing log is never replaced with a new one. It is not tamper-proof:
anyone who can write to the file can edit it, and there is no hash chain. It uses fcntl, so it needs Linux or macOS.

Day 09: the log is no longer the only record of an outside read (guard/read_record.py keeps a row for each), and what
the guard concludes from a line it cannot read is no longer "nothing". `entries_back_to` skips such a line by default,
and yields it when asked (`unusable`), so the callers that must not miss a read or a later line can see it.
`newest_time` gives the latest real time the log has seen, for the clock rule: every line carries it as `latest_seen`,
the later of the previous line's mark and its own real time. Only a person's confirm-clock may lower it.

Lock order for the whole guard: the change record's database first, then the audit file. The guard writes a change's or
a hold's line while it holds the database's write lock, so nothing may ask for the database while it holds the file's lock.
"""
from __future__ import annotations

import fcntl
import json
import os
import stat
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator


class AuditError(RuntimeError):
    """The audit log cannot be written or trusted. The guard blocks."""


class ToolRanError(AuditError):
    """The tool DID run, but the log could not be written afterwards. Do not take this as a blocked call."""

    def __init__(self, message: str, decision: Any, result: Any):
        super().__init__(message)
        self.decision = decision
        self.result = result


def entry(
    *, at: datetime | None, event: str, client: str, agent: str | None, tool: str, outcome: str, reason: str,
    args: Any = None, args_exact: bool = True, args_repr: str | None = None, action: str | None = None,
    params: dict | None = None, effect: str | None = None, result: str | None = None, error: str | None = None,
    hold_id: int | None = None, change_id: int | None = None, person: str | None = None, trace_id: object = None,
    labels: list | None = None, measures: dict | None = None, clock_offset_days: int = 0,
) -> dict:
    """One line of the log: every line has the same fields, in this order."""
    return {
        "at": None if at is None else at.isoformat(), "clock_offset_days": clock_offset_days, "event": event,
        "client": client, "agent": agent, "tool": tool,
        "args": args, "args_exact": args_exact, "args_repr": args_repr, "action": action, "params": params,
        "effect": effect, "outcome": outcome, "result": result, "error": error, "reason": reason, "hold_id": hold_id,
        "change_id": change_id, "person": person,
        "trace_id": trace_id if isinstance(trace_id, str) and trace_id else None,
        "labels": labels, "measures": measures,
    }


class AuditLog:
    def __init__(self, path: Path, clock_offset_days: int = 0):
        self.path = Path(path)
        self.clock_offset_days = clock_offset_days

    @classmethod
    def create(cls, path: Path, clock_offset_days: int = 0) -> "AuditLog":
        """Start a new, empty log that only its owner can read. Done once, by a person setting up the guard."""
        path = Path(path)
        if os.path.lexists(path):
            raise AuditError(f"{path} already exists; open it instead of creating a new audit log")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except OSError as err:
            raise AuditError(f"cannot create audit log {path}: {err}") from err
        return cls.open(path, clock_offset_days=clock_offset_days)

    @classmethod
    def open(cls, path: Path, clock_offset_days: int = 0) -> "AuditLog":
        log = cls(path, clock_offset_days=clock_offset_days)
        try:
            mode = os.stat(log.path).st_mode
        except FileNotFoundError:
            raise AuditError(f"audit log {log.path} is missing; refusing to start a new one silently") from None
        except OSError as err:
            raise AuditError(f"cannot open audit log {log.path}: {err}") from err
        if not stat.S_ISREG(mode):
            raise AuditError(f"audit log {log.path} is not a regular file")
        return log

    def write(self, entry: dict, restart_clock: bool = False) -> None:
        """Append `entry` as one line, or raise AuditError and leave the file as it was.

        Stamps the log's clock_offset_days right after `at` so no caller can omit or override it, and `latest_seen` at
        the end: the later of the newest usable line's mark and this line's own real time. A line with no usable time
        keeps the previous mark. `restart_clock` is the one way down: the mark is this line's own real time. Each write
        opens the file, so writers in other threads and processes queue on the file's lock.
        """
        stamped = _stamp(entry, self.clock_offset_days)
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_APPEND)  # no O_CREAT: a deleted log is not quietly replaced
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                if isinstance(stamped, dict):
                    stamped = {**stamped, "latest_seen": self._mark(fd, stamped, restart_clock)}
                _append(fd, _encode(stamped))
            finally:
                os.close(fd)  # closing also releases the lock
        except OSError as err:
            raise AuditError(f"cannot write audit log {self.path}: {err}") from err

    def entries_back_to(
        self, until: datetime, real_time: bool = False, unusable: bool = False,
    ) -> Iterator[tuple[datetime | None, dict | None]]:
        """Yield `(time, entry)` from the newest line back toward `until`.

        Reads the file backwards in blocks, so a long log is not loaded whole. Lines may be slightly out of time
        order, so reading stops only at a line more than 1 hour older than `until`. A line that is not valid JSON, or
        is not an object with a usable time, is skipped and never counts, unless `unusable` is given. A missing or
        unreadable log raises AuditError. A shared lock is held while reading, so the caller must close the iterator,
        for example with `contextlib.closing`. Lock order stays: the change record's database first, then this file.

        With `real_time`, `until` and the yielded times are real times: each line's time minus its own clock offset, or
        minus this log's if the line has no usable one. So a changed offset cannot end the reading early.

        With `unusable`, a line with no usable time is yielded too, in its place in the file, as `(None, entry)`, or as
        `(None, None)` if it is not even a JSON object. Such a line never ends the reading: it has no time to be old.
        """
        if not isinstance(until, datetime) or until.utcoffset() is None:
            raise ValueError("until must be a time zone aware datetime")
        yield from self._walk(until - timedelta(hours=1), real_time, unusable)

    def newest_time(self) -> datetime | None:
        """The latest real time the log has seen: the mark of the newest line that has a usable time, or that line's own
        real time if it has no usable mark. None if the log has no such line.

        Only the end of the log is read. A missing or unreadable log raises AuditError.
        """
        with closing(self._walk(_EARLIEST, True, False)) as lines:
            at, line = next(lines, (None, None))
        return None if at is None else _seen(at, line)

    def _mark(self, fd: int, entry: dict, restart_clock: bool) -> str | None:
        """The `latest_seen` for a line about to be written. The caller holds the file's exclusive lock."""
        newest = next(_entries_backwards(fd, os.fstat(fd).st_size, _EARLIEST, self.clock_offset_days, False), None)
        marks = [] if newest is None else [_seen(*newest)]
        at = _usable_time(entry.get("at"))
        if at is not None:
            own = _real_time(at, entry, self.clock_offset_days)
            marks = [own] if restart_clock else [*marks, own]
        return max(marks).astimezone(timezone.utc).isoformat() if marks else None

    def _walk(
        self, stop_before: datetime, real_time: bool, unusable: bool,
    ) -> Iterator[tuple[datetime | None, dict | None]]:
        try:
            fd = os.open(self.path, os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise AuditError(f"audit log {self.path} is not a regular file")
                offset = self.clock_offset_days if real_time else None
                yield from _entries_backwards(fd, info.st_size, stop_before, offset, unusable)
            finally:
                os.close(fd)
        except AuditError:
            raise
        except OSError as err:
            raise AuditError(f"cannot read audit log {self.path}: {err}") from err


_READ_BLOCK = 65536
_EARLIEST = datetime.min.replace(tzinfo=timezone.utc)


def _seen(at: datetime, line: dict) -> datetime:
    """The latest real time a line says the log had seen: its mark, or its own real time `at` if it has no usable mark."""
    mark = _usable_time(line.get("latest_seen"))
    return at if mark is None else mark


def _entries_backwards(
    fd: int, size: int, stop_before: datetime, log_offset: int | None, unusable: bool,
) -> Iterator[tuple[datetime | None, dict | None]]:
    """Walk complete lines from the end of the file. The caller holds the shared lock.

    `log_offset` is None to read the lines' times as written, else the offset of a line that has none.
    """
    pos = size
    leftover = b""
    while pos > 0 or leftover:
        if pos > 0:
            n = min(_READ_BLOCK, pos)
            pos -= n
            leftover = os.pread(fd, n, pos) + leftover
        if pos > 0:
            split = leftover.find(b"\n")
            if split < 0:
                continue
            lines = leftover[split + 1:].split(b"\n")
            leftover = leftover[:split]
        else:
            lines = leftover.split(b"\n")
            leftover = b""
        for raw in reversed(lines):
            if not raw:
                continue
            obj = _decoded(raw)
            at = None if obj is None else _usable_time(obj.get("at"))
            if at is None:
                if unusable:
                    yield None, obj
                continue
            if log_offset is not None:
                at = _real_time(at, obj, log_offset)
            if at < stop_before:
                return
            yield at, obj


def _decoded(raw: bytes) -> dict | None:
    """The line's object, or None if it cannot count as a log entry: not JSON, or not an object."""
    try:
        obj = json.loads(raw.decode("ascii"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def _real_time(at: datetime, line: dict, log_offset: int) -> datetime:
    """`at` without the line's clock offset, or without the log's if the line's is not a whole number that fits."""
    offset = line.get("clock_offset_days")
    if type(offset) is int:
        try:
            return at - timedelta(days=offset)
        except OverflowError:
            pass
    return at - timedelta(days=log_offset)


def _usable_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    if at.utcoffset() is None:
        return None
    return at


def _stamp(entry: dict, clock_offset_days: int) -> dict:
    """Copy `entry` with this log's clock_offset_days placed right after `at` (or at the end if `at` is absent)."""
    if not isinstance(entry, dict):
        return entry
    if "at" not in entry:
        return {**{k: v for k, v in entry.items() if k != "clock_offset_days"}, "clock_offset_days": clock_offset_days}
    stamped = {}
    for key, value in entry.items():
        if key == "clock_offset_days":
            continue
        stamped[key] = value
        if key == "at":
            stamped["clock_offset_days"] = clock_offset_days
    return stamped


def _encode(entry: dict) -> bytes:
    try:
        return (json.dumps(entry, ensure_ascii=True, allow_nan=False) + "\n").encode("ascii")
    except (TypeError, ValueError, RecursionError) as err:
        raise AuditError(f"the audit entry cannot be written as JSON: {err}") from err


def _append(fd: int, line: bytes) -> None:
    """Add the line in one write and flush it to disk. The caller holds the file's lock."""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise OSError("the audit log is not a regular file")
    size = info.st_size
    if size and os.pread(fd, 1, size - 1) != b"\n":
        line = b"\n" + line  # a crash left a torn line: end it, so this one stands alone
    try:
        written = os.write(fd, line)
        if written != len(line):
            raise OSError(f"short write: {written} of {len(line)} bytes")
        os.fsync(fd)
    except BaseException:
        os.ftruncate(fd, size)
        raise
