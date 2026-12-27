"""Audit log (day 05): one JSON object per line, appended to a file and on disk before write() returns.

The log is only ever added to by this code, and a missing log is never replaced with a new one. It is not tamper-proof:
anyone who can write to the file can edit it, and there is no hash chain. It uses fcntl, so it needs Linux or macOS.

Lock order for the whole guard: the change record's database first, then the audit file. The guard writes a change's or
a hold's line while it holds the database's write lock, so nothing may ask for the database while it holds the file's lock.
"""
from __future__ import annotations

import fcntl
import json
import os
import stat
from datetime import datetime
from pathlib import Path
from typing import Any


class AuditError(RuntimeError):
    """The audit log cannot be written or trusted. The guard blocks."""


class ToolRanError(AuditError):
    """The tool DID run, but the log could not be written afterwards. Do not take this as a blocked call."""

    def __init__(self, message: str, decision: Any, result: Any):
        super().__init__(message)
        self.decision = decision
        self.result = result


def entry(
    *, at: datetime | None, event: str, client: str, agent: str, tool: str, outcome: str, reason: str,
    args: Any = None, args_exact: bool = True, args_repr: str | None = None, action: str | None = None,
    params: dict | None = None, effect: str | None = None, result: str | None = None, error: str | None = None,
    hold_id: int | None = None, change_id: int | None = None, person: str | None = None, trace_id: object = None,
    labels: list | None = None, measures: dict | None = None,
) -> dict:
    """One line of the log: every line has the same fields, in this order."""
    return {
        "at": None if at is None else at.isoformat(), "event": event, "client": client, "agent": agent, "tool": tool,
        "args": args, "args_exact": args_exact, "args_repr": args_repr, "action": action, "params": params,
        "effect": effect, "outcome": outcome, "result": result, "error": error, "reason": reason, "hold_id": hold_id,
        "change_id": change_id, "person": person,
        "trace_id": trace_id if isinstance(trace_id, str) and trace_id else None,
        "labels": labels, "measures": measures,
    }


class AuditLog:
    def __init__(self, path: Path):
        self.path = Path(path)

    @classmethod
    def create(cls, path: Path) -> "AuditLog":
        """Start a new, empty log that only its owner can read. Done once, by a person setting up the guard."""
        path = Path(path)
        if os.path.lexists(path):
            raise AuditError(f"{path} already exists; open it instead of creating a new audit log")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except OSError as err:
            raise AuditError(f"cannot create audit log {path}: {err}") from err
        return cls.open(path)

    @classmethod
    def open(cls, path: Path) -> "AuditLog":
        log = cls(path)
        try:
            mode = os.stat(log.path).st_mode
        except FileNotFoundError:
            raise AuditError(f"audit log {log.path} is missing; refusing to start a new one silently") from None
        except OSError as err:
            raise AuditError(f"cannot open audit log {log.path}: {err}") from err
        if not stat.S_ISREG(mode):
            raise AuditError(f"audit log {log.path} is not a regular file")
        return log

    def write(self, entry: dict) -> None:
        """Append `entry` as one line, or raise AuditError and leave the file as it was.

        Each write opens the file, so writers in other threads and processes queue on the file's lock.
        """
        line = _encode(entry)
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_APPEND)  # no O_CREAT: a deleted log is not quietly replaced
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                _append(fd, line)
            finally:
                os.close(fd)  # closing also releases the lock
        except OSError as err:
            raise AuditError(f"cannot write audit log {self.path}: {err}") from err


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
