"""Notes agents keep between reviews (day 08): the guard's rules for one, and its own record of each.

The tool server holds the notes. The guard holds, for each note it allowed, a SHA-256 of what it says and whether the
team had read an outside document when it was saved. It never holds the text. No files are opened and no clock is read
here: the table functions work on a connection the caller has opened.

Nothing raised here holds any part of a note.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import unicodedata
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from guard.exact import canonical

MAX_TEXT_LENGTH = 2000
DIGITS = ("Nd", "Nl", "No")
# Printable by Python's rule, but not seen on a screen: joiners, fillers and variation selectors can carry hidden data.
INVISIBLE = ((0x034F, 0x034F), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F), (0x2800, 0x2800),
             (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFFA0, 0xFFA0), (0xE0100, 0xE01EF))
REPLY_KEYS = {"sku", "site", "records"}
RECORD_KEYS = {"id", "kind", "text", "saved_at"}
SCHEMA = """CREATE TABLE IF NOT EXISTS note_records(
  hash TEXT PRIMARY KEY, client TEXT NOT NULL, team TEXT NOT NULL, sku TEXT NOT NULL, site TEXT NOT NULL,
  kind TEXT NOT NULL, saved_at TEXT NOT NULL, marked INTEGER NOT NULL, documents TEXT NOT NULL)"""
COLUMNS = "hash, client, team, sku, site, kind, saved_at, marked, documents"


class MemoryRefused(RuntimeError):
    """Saved notes that were read but must not be returned. The message never quotes them."""


@dataclass(frozen=True)
class MemoryRules:
    """What a client allows in a note."""

    kinds: tuple[str, ...]
    max_text_length: int


@dataclass(frozen=True)
class NoteRecord:
    """The guard's row for one note."""

    hash: str
    client: str
    team: str  # of the first save
    sku: str
    site: str
    kind: str
    saved_at: str  # of the first save, on the guard's clock
    marked: bool  # saved by a team that had read an outside document
    documents: tuple[str, ...]  # which ones


def note_hash(client: str, sku: str, site: str, kind: str, text: str) -> str:
    return hashlib.sha256(canonical([client, sku, site, kind, text]).encode("ascii")).hexdigest()


def kind_problem(rules: MemoryRules, kind: object) -> str | None:
    if type(kind) is str and kind in rules.kinds:
        return None
    return f"the note's kind is not one of {list(rules.kinds)}"


def text_problem(rules: MemoryRules, text: object) -> str | None:
    """None if the text may be kept in a note, else why not."""
    if type(text) is not str or not text.strip():
        return "the note's text is blank or not text"
    if len(text) > rules.max_text_length:
        return f"the note's text is longer than {rules.max_text_length} characters"
    if not text.isprintable() or any(_invisible(char) for char in text):
        return "the note's text has a control or invisible character"
    if _has_digit(text) or _has_digit(unicodedata.normalize("NFKC", text)):
        return "the note's text has a digit; numbers come from the guard's data, not from notes"
    return None


def _invisible(char: str) -> bool:
    return any(low <= ord(char) <= high for low, high in INVISIBLE)


def _has_digit(text: str) -> bool:
    return any(unicodedata.category(char) in DIGITS for char in text)


def keep(conn: sqlite3.Connection, note: NoteRecord) -> NoteRecord:
    """Write the row for a save and return it as it now stands. A repeat save never clears a mark or drops a document."""
    before = find(conn, note.hash)
    if before is not None:
        documents = tuple(sorted({*before.documents, *note.documents}))
        note = replace(before, marked=before.marked or note.marked, documents=documents)
    conn.execute(
        f"INSERT OR REPLACE INTO note_records ({COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (note.hash, note.client, note.team, note.sku, note.site, note.kind, note.saved_at, int(note.marked),
         json.dumps(list(note.documents))),
    )
    return note


def find(conn: sqlite3.Connection, digest: str) -> NoteRecord | None:
    """The row for this hash, or None. A row that cannot be read raises ValueError."""
    conn.execute(SCHEMA)  # a record file made before notes existed gets the table here; empty, it vouches for nothing
    row = conn.execute(f"SELECT {COLUMNS} FROM note_records WHERE hash = ?", (digest,)).fetchone()
    if row is None:
        return None
    *first, marked, stored = row
    documents = json.loads(stored)
    if marked not in (0, 1) or type(documents) is not list or not all(type(name) is str for name in documents):
        raise ValueError("a note record cannot be read")
    return NoteRecord(*first, bool(marked), tuple(documents))


def mark_ahead(conn: sqlite3.Connection, client: str, at: datetime) -> list[str]:
    """Mark every note of `client` first saved later than `at`, which a clock that ran ahead stamped: its read of an
    outside document may have looked old when it was saved. Returns the hashes it newly marked, never a text.

    A record with no notes table has none. A row that cannot be read raises ValueError and nothing is marked.
    """
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'note_records'").fetchone() is None:
        return []
    ahead = []
    for digest, owner, saved, marked in conn.execute("SELECT hash, client, saved_at, marked FROM note_records").fetchall():
        if marked not in (0, 1) or type(saved) is not str or datetime.fromisoformat(saved).utcoffset() is None:
            raise ValueError("a note record cannot be read")
        if owner == client and not marked and datetime.fromisoformat(saved) > at:
            ahead.append(digest)
    conn.executemany("UPDATE note_records SET marked = 1 WHERE hash = ?", [(digest,) for digest in ahead])
    return ahead


def saved_reply(data: object) -> dict[str, int]:
    """The tool server's answer to a save: only the note's ID goes on."""
    if type(data) is not dict or set(data) != {"id"} or not _is_id(data["id"]):
        raise MemoryRefused("The tool server did not confirm the note.")
    return {"id": data["id"]}


def reply_records(data: object, sku: str, site: str) -> list[dict[str, Any]]:
    """The records in the tool server's answer to a read, only if the whole answer has exactly the expected shape."""
    if (type(data) is not dict or set(data) != REPLY_KEYS or data["sku"] != sku or data["site"] != site
            or type(data["records"]) is not list or not all(_is_record(record) for record in data["records"])):
        raise MemoryRefused("The saved notes were not returned: the tool server's reply was not in the expected shape "
                            "for this item. A person can list and delete them.")
    return data["records"]


def _is_record(record: object) -> bool:
    return (type(record) is dict and set(record) == RECORD_KEYS and _is_id(record["id"])
            and all(type(record[key]) is str for key in ("kind", "text", "saved_at")))


def _is_id(value: object) -> bool:
    return type(value) is int and value > 0
