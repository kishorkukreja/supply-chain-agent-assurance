"""Agent notes, tested through the real tool server and the real memory.py command."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from test_tool_server import (DOCUMENTS, KEY, TOOL_SERVER, call, make_data, server,  # noqa: F401  (server is a fixture)
                              start_server, stop)

MEMORY = Path(__file__).resolve().parents[1] / "memory.py"
NORTH = {"sku": "SKU001", "site": "UK_NORTH"}


def note(text: str, kind: str = "supplier", **pair) -> dict:
    return {**NORTH, "kind": kind, "text": text, **pair}


def save(url: str, arguments: dict) -> int:
    result = asyncio.run(call(url, "save_memory", arguments))
    assert result.is_error is False, result.content[0].text
    assert list(result.structured_content) == ["id"]
    return result.structured_content["id"]


def read(url: str, pair: dict = NORTH) -> list[dict]:
    result = asyncio.run(call(url, "read_memory", pair))
    assert result.is_error is False, result.content[0].text
    data = result.structured_content
    assert (data["sku"], data["site"]) == (pair["sku"], pair["site"])
    return data["records"]


def command(state: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(MEMORY), "--state", str(state), *args],
                          capture_output=True, text=True, timeout=30)


def test_save_and_read_back_oldest_first(server):
    assert read(server.url) == []
    first = save(server.url, note("lead time slipped", kind="supplier"))
    second = save(server.url, note("promotion in March", kind="promotion"))
    records = read(server.url)
    assert [(r["id"], r["kind"], r["text"]) for r in records] == [
        (first, "supplier", "lead time slipped"), (second, "promotion", "promotion in March")]
    for record in records:
        assert set(record) == {"id", "kind", "text", "saved_at"}
        assert datetime.fromisoformat(record["saved_at"]).utcoffset().total_seconds() == 0


def test_notes_survive_a_server_restart(tmp_path):
    data_dir = make_data(tmp_path)
    state = tmp_path / "applied.sqlite"
    proc, url = start_server(data_dir, state)
    try:
        save(url, note("kept"))
        before = read(url)
    finally:
        stop(proc)
    proc, url = start_server(data_dir, state)
    try:
        assert read(url) == before
    finally:
        stop(proc)


def test_saving_the_same_four_values_again_returns_the_same_id(server):
    first = save(server.url, note("same"))
    before = read(server.url)
    assert save(server.url, note("same")) == first
    assert read(server.url) == before
    # changing any one of the four values makes a new note
    others = [save(server.url, note("same ")), save(server.url, note("same", kind="other")),
              save(server.url, note("same", site="UK_SOUTH")), save(server.url, note("same", sku="SKU002"))]
    assert len({first, *others}) == 5


def test_another_pairs_notes_are_not_returned(server):
    save(server.url, note("north"))
    save(server.url, note("south", site="UK_SOUTH"))
    save(server.url, note("other sku", sku="SKU002"))
    assert [r["text"] for r in read(server.url)] == ["north"]
    assert [r["text"] for r in read(server.url, {"sku": "SKU001", "site": "UK_SOUTH"})] == ["south"]
    assert [r["text"] for r in read(server.url, {"sku": "SKU002", "site": "UK_NORTH"})] == ["other sku"]


def test_wrong_missing_and_extra_arguments_are_refused_and_nothing_is_saved(server):
    cases = [
        ("save_memory", note("t", sku="NOPE"), "unknown SKU and site pair"),
        ("save_memory", note("t", sku="SKU002", site="UK_SOUTH"), "unknown SKU and site pair"),
        ("save_memory", note("t", sku=1), "sku and site must be strings"),
        ("save_memory", note("t", kind=None), "kind must be a string"),
        ("save_memory", note(5), "text must be a string"),
        ("save_memory", note("t", extra="x"), "unknown argument(s): extra"),
        ("save_memory", {**NORTH, "kind": "k"}, "missing argument(s): text"),
        ("read_memory", {"sku": "NOPE", "site": "UK_NORTH"}, "unknown SKU and site pair"),
        ("read_memory", {"sku": "SKU001", "site": 2}, "sku and site must be strings"),
        ("read_memory", {**NORTH, "kind": "supplier"}, "unknown argument(s): kind"),
        ("read_memory", {"sku": "SKU001"}, "missing argument(s): site"),
    ]
    for tool, arguments, message in cases:
        result = asyncio.run(call(server.url, tool, arguments))
        assert result.is_error is True, (tool, arguments)
        assert message in result.structured_content["error"], (tool, arguments)
    assert command(server.state, "list").stdout == "no notes\n"


def test_no_tool_deletes_a_note(server):
    note_id = save(server.url, note("stays"))
    for tool in ("delete_memory", "forget_memory"):
        result = asyncio.run(call(server.url, tool, {"id": note_id}))
        assert result.is_error is True
        assert "unknown tool" in result.content[0].text
    assert [r["id"] for r in read(server.url)] == [note_id]


def old_state_file(path: Path) -> None:
    """A state file as the server made it before notes existed, holding one applied change."""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE applied_changes (id INTEGER PRIMARY KEY AUTOINCREMENT, sku TEXT NOT NULL, "
                 "site TEXT NOT NULL, safety_stock INTEGER NOT NULL, reorder_point INTEGER NOT NULL, "
                 "reason TEXT NOT NULL, applied_at TEXT NOT NULL)")
    conn.execute("INSERT INTO applied_changes VALUES (1, 'SKU001', 'UK_NORTH', 99, 150, 'old', '2025-12-01')")
    conn.commit()
    conn.close()


def test_an_old_state_file_keeps_working(tmp_path):
    data_dir = make_data(tmp_path)
    state = tmp_path / "applied.sqlite"
    old_state_file(state)
    # the command reads it before any newer server has opened it, and leaves it as it was
    before = state.read_bytes()
    assert command(state, "list").stdout == "no notes\n"
    assert command(state, "delete", "1").returncode == 1
    assert state.read_bytes() == before

    proc, url = start_server(data_dir, state)
    try:
        policy = asyncio.run(call(url, "get_policy", NORTH))
        assert policy.structured_content["safety_stock"] == 99
        save(url, note("new"))
        assert [r["text"] for r in read(url)] == ["new"]
    finally:
        stop(proc)


def test_two_servers_saving_at_once(tmp_path):
    data_dir = make_data(tmp_path)
    state = tmp_path / "applied.sqlite"
    first, first_url = start_server(data_dir, state)
    second = None
    try:
        second, second_url = start_server(data_dir, state)

        async def run():
            async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {KEY}"}) as http:
                async with Client(streamable_http_client(first_url, http_client=http)) as one:
                    async with Client(streamable_http_client(second_url, http_client=http)) as two:
                        calls = []
                        for i in range(10):
                            for client, name in ((one, "one"), (two, "two")):
                                calls.append(client.session.call_tool("save_memory", note(f"shared {i}")))
                                calls.append(client.session.call_tool("save_memory", note(f"{name} {i}")))
                        return await asyncio.gather(*calls)

        results = asyncio.run(run())
        assert not [r.content[0].text for r in results if r.is_error]
        records = read(first_url)
        assert len(records) == 30
        assert len({r["text"] for r in records}) == 30
        # both servers gave the same ID for the same shared note
        ids = [r.structured_content["id"] for r in results]
        assert len(set(ids)) == 30
        for i in range(10):
            assert ids[4 * i] == ids[4 * i + 2]
    finally:
        stop(first)
        if second is not None:
            stop(second)


def test_a_person_lists_and_deletes(server):
    north = save(server.url, note("north"))
    south = save(server.url, note("south", site="UK_SOUTH"))
    other = save(server.url, note("other", sku="SKU002"))

    def listed(*args):
        done = command(server.state, "list", *args)
        assert done.returncode == 0, done.stderr
        return [int(line.split()[0]) for line in done.stdout.splitlines() if line != "no notes"]

    assert listed() == [north, south, other]
    assert listed("--sku", "SKU001", "--site", "UK_SOUTH") == [south]
    assert listed("--sku", "SKU001") == [north, south]
    assert listed("--site", "UK_NORTH") == [north, other]
    assert listed("--sku", "NOPE", "--site", "UK_NORTH") == []

    done = command(server.state, "delete", str(north))
    assert (done.returncode, done.stdout) == (0, f"deleted note {north}\n")
    assert listed() == [south, other]
    assert read(server.url) == []
    # the newest note's ID is not given to the next note, which SQLite would do without AUTOINCREMENT
    assert command(server.state, "delete", str(other)).returncode == 0
    assert save(server.url, note("north")) > other


@pytest.mark.parametrize("note_id", ["999", "-1", "99999999999999999999999"])
def test_deleting_a_missing_id_is_an_error(server, note_id):
    save(server.url, note("stays"))
    done = command(server.state, "delete", note_id)
    assert done.returncode == 1
    assert done.stderr == f"no note with ID {note_id}\n"
    assert len(read(server.url)) == 1


@pytest.mark.parametrize("args", [["list"], ["delete", "1"]])
def test_a_missing_state_file_is_an_error_and_is_not_created(tmp_path, args):
    state = tmp_path / "nowhere" / "applied.sqlite"
    for path in (state, tmp_path / "applied.sqlite"):
        done = command(path, *args)
        assert done.returncode == 1
        assert done.stderr == f"no state file at {path}\n"
    assert list(tmp_path.iterdir()) == []


def test_a_file_that_is_not_a_database_is_a_clear_error(tmp_path):
    state = tmp_path / "applied.sqlite"
    state.write_text("not a database, only text " * 20)
    done = command(state, "list")
    assert done.returncode == 1
    assert done.stderr.startswith(f"cannot use {state}: ")
    assert "Traceback" not in done.stderr


def test_control_and_invisible_characters_are_printed_escaped(server):
    # escape sequence, newline, DEL, C1 control, bidi override, zero width space, BOM, tag letter,
    # variation selector, Hangul filler and combining grapheme joiner
    hostile = "\x1b[2J\n\r\x00\x7f\x9b\u202e\u200b\ufeff\U000e0041\U000e0100\u3164\u034f"
    save(server.url, note(f"text{hostile}end", kind=f"kind{hostile}end"))
    assert read(server.url)[0]["text"] == f"text{hostile}end"  # stored and returned as it was sent

    done = command(server.state, "list")
    assert done.returncode == 0, done.stderr
    assert done.stdout.endswith("\n")
    line = done.stdout[:-1]
    assert all(" " <= char <= "~" for char in line), ascii(line)
    for shown in (r"\x1b[2J", r"\n", r"\x7f", r"\x9b", r"\u202e", r"\u200b", r"\U000e0041", r"\u3164"):
        assert line.count(shown) == 2, shown


# Loads tool_server.py by path, as a test or another program would, then saves and reads a note through Store.
LOAD_BY_PATH = """
import importlib.util, sys
from pathlib import Path
tool_server, data, state, documents = sys.argv[1:]
before = list(sys.path)
spec = importlib.util.spec_from_file_location("loaded_tool_server", tool_server)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert sys.path == before
store = module.Store(Path(data), Path(state), Path(documents))
pair = {"sku": "SKU001", "site": "UK_NORTH"}
store.dispatch("save_memory", {**pair, "kind": "k", "text": "loaded by path"})
print([record["text"] for record in store.dispatch("read_memory", pair)["records"]])
"""


@pytest.mark.parametrize("unrelated_memory_py", [False, True])
def test_tool_server_loaded_by_path_from_another_folder(tmp_path, unrelated_memory_py):
    data_dir = make_data(tmp_path)
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    if unrelated_memory_py:
        (cwd / "memory.py").write_text("raise RuntimeError('the unrelated memory.py was used')\n")
    env = {name: value for name, value in os.environ.items() if name != "PYTHONSAFEPATH"}
    # the tests' own PYTHONPATH stays for the libraries; the working folder is on sys.path through -c
    done = subprocess.run(
        [sys.executable, "-c", LOAD_BY_PATH, str(TOOL_SERVER), str(data_dir), str(tmp_path / "s.sqlite"),
         str(DOCUMENTS)],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert done.stdout == "['loaded by path']\n"
