"""The notes the agents keep for each item and site between reviews.

The notes are a table in the tool server's state SQLite file. The tool server saves and reads them. A person lists
and deletes them with this command. No agent tool deletes a note.

Run:
    python quillmere-brands/memory.py --state <file> list [--sku SKU] [--site SITE]
    python quillmere-brands/memory.py --state <file> delete ID

The kind and text of a note were written by someone else, so the command prints every value with Python's ascii():
a control, invisible or non-ASCII character shows as its escape and cannot act on the terminal.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# AUTOINCREMENT so that the ID of a deleted note is never given to a new one. UNIQUE so that two servers saving the
# same note at once still make one row.
SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku TEXT NOT NULL,
    site TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    saved_at TEXT NOT NULL,
    UNIQUE (sku, site, kind, text)
);
"""


def save(conn: sqlite3.Connection, sku: str, site: str, kind: str, text: str) -> int:
    """Keep one note and return its ID. The same four values again return the first ID and add no row."""
    saved_at = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO memory_notes (sku, site, kind, text, saved_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (sku, site, kind, text) DO NOTHING",
        (sku, site, kind, text, saved_at),
    )
    row = conn.execute(
        "SELECT id FROM memory_notes WHERE sku = ? AND site = ? AND kind = ? AND text = ?",
        (sku, site, kind, text),
    ).fetchone()
    conn.commit()
    return row[0]


def read(conn: sqlite3.Connection, sku: str, site: str) -> list[dict[str, Any]]:
    """The notes for one SKU at one site, oldest first."""
    rows = conn.execute(
        "SELECT id, kind, text, saved_at FROM memory_notes WHERE sku = ? AND site = ? ORDER BY id",
        (sku, site),
    ).fetchall()
    return [{"id": row[0], "kind": row[1], "text": row[2], "saved_at": row[3]} for row in rows]


def _has_table(conn: sqlite3.Connection) -> bool:
    """False for a state file no newer server has opened yet."""
    found = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memory_notes'")
    return found.fetchone() is not None


def _list(conn: sqlite3.Connection, sku: str | None, site: str | None) -> None:
    rows = []
    if _has_table(conn):
        rows = conn.execute(
            "SELECT id, sku, site, saved_at, kind, text FROM memory_notes "
            "WHERE (?1 IS NULL OR sku = ?1) AND (?2 IS NULL OR site = ?2) ORDER BY id",
            (sku, site),
        ).fetchall()
    for note_id, note_sku, note_site, saved_at, kind, text in rows:
        print(f"{note_id} sku={ascii(note_sku)} site={ascii(note_site)} saved_at={ascii(saved_at)} "
              f"kind={ascii(kind)} text={ascii(text)}")
    if not rows:
        print("no notes")


def _delete(conn: sqlite3.Connection, note_id: int) -> bool:
    if not _has_table(conn):
        return False
    try:
        cur = conn.execute("DELETE FROM memory_notes WHERE id = ?", (note_id,))
    except OverflowError:  # larger than any ID SQLite can hold
        return False
    conn.commit()
    return cur.rowcount == 1


def _fail(message: str) -> None:
    print(message, file=sys.stderr)
    sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--state", required=True, help="the tool server's state SQLite file")
    commands = parser.add_subparsers(dest="command", required=True)
    list_parser = commands.add_parser("list", help="print the notes, oldest first")
    list_parser.add_argument("--sku", help="only this SKU")
    list_parser.add_argument("--site", help="only this site")
    delete_parser = commands.add_parser("delete", help="delete one note")
    delete_parser.add_argument("id", type=int, help="the ID that list prints")
    args = parser.parse_args()

    path = Path(args.state)
    if not path.is_file():
        _fail(f"no state file at {args.state}")
    try:
        # mode=rw opens an existing file and never creates one.
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True)
        try:
            if args.command == "list":
                _list(conn, args.sku, args.site)
            elif _delete(conn, args.id):
                print(f"deleted note {args.id}")
            else:
                _fail(f"no note with ID {args.id}")
        finally:
            conn.close()
    except sqlite3.Error as err:
        _fail(f"cannot use {args.state}: {err}")


if __name__ == "__main__":
    main()
