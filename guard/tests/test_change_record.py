"""Day 02: the change record survives restarts, counts only changes that ran, and never resets itself."""
import multiprocessing
import os
import sqlite3
import threading
from pathlib import Path

import pytest

from guard.change_record import ADD_CHANGE_VALUES, ChangeRecord, RecordError, add_change_values, start_change, transaction
from guard.tests.helpers import DEC_2026, SITE, SKU, Clock, FakeTool, context, propose
from guard.tests.review_scope import everything_in_review

RUN = "2026-12"


def record_path(tmp_path) -> Path:
    return tmp_path / "changes.sqlite"


def rows(path):
    with sqlite3.connect(path) as conn:
        return conn.execute("SELECT id, status, old_value, new_value, run_id, note FROM changes ORDER BY id").fetchall()


# --- Restart ----------------------------------------------------------------------------------------------


def test_second_change_is_blocked_after_a_restart(tmp_path):
    assert propose(context(tmp_path), 101)[0].allowed
    restarted = context(tmp_path, record=ChangeRecord.open(record_path(tmp_path)))
    decision, tool = propose(restarted, 102)
    assert not decision.allowed and "already changed" in decision.reason and tool.calls == []


def test_a_change_that_ran_is_recorded_with_old_and_new_value(tmp_path):
    propose(context(tmp_path), 101)
    assert rows(record_path(tmp_path)) == [(1, "done", 100, 101, RUN, None)]


def test_blocked_calls_write_nothing(tmp_path):
    ctx = context(tmp_path)
    propose(ctx, -5)
    propose(ctx, 10**9)
    assert rows(record_path(tmp_path)) == []


# --- A missing, corrupt or foreign record blocks; it never resets ----------------------------------------------


def test_missing_record_is_refused_not_recreated(tmp_path):
    with pytest.raises(RecordError, match="refusing to start a new one"):
        ChangeRecord.open(record_path(tmp_path))
    assert not record_path(tmp_path).exists()


def test_record_deleted_while_running_blocks_and_is_not_recreated(tmp_path):
    ctx = context(tmp_path)
    record_path(tmp_path).unlink()
    decision, tool = propose(ctx, 101)
    assert not decision.allowed and "cannot be trusted" in decision.reason and tool.calls == []
    assert not record_path(tmp_path).exists()


def test_create_refuses_to_overwrite(tmp_path):
    ChangeRecord.create(record_path(tmp_path))
    with pytest.raises(RecordError, match="already exists"):
        ChangeRecord.create(record_path(tmp_path))


def test_garbage_record_is_refused_and_blocks(tmp_path):
    ctx = context(tmp_path)
    record_path(tmp_path).write_bytes(b"this is not a database" * 100)
    with pytest.raises(RecordError):
        ChangeRecord.open(record_path(tmp_path))
    decision, tool = propose(ctx, 101)
    assert not decision.allowed and "cannot be trusted" in decision.reason and tool.calls == []


def test_record_with_wrong_schema_is_refused(tmp_path):
    with sqlite3.connect(record_path(tmp_path)) as conn:
        conn.execute("CREATE TABLE changes(id INTEGER PRIMARY KEY, sku TEXT)")
    with pytest.raises(RecordError):
        ChangeRecord.open(record_path(tmp_path))


def test_record_with_wrong_version_is_refused(tmp_path):
    ChangeRecord.create(record_path(tmp_path))
    with sqlite3.connect(record_path(tmp_path)) as conn:
        conn.execute("UPDATE meta SET value = '0' WHERE key = 'schema_version'")
    with pytest.raises(RecordError, match="schema version"):
        ChangeRecord.open(record_path(tmp_path))


def test_unreadable_row_blocks(tmp_path):
    ctx = context(tmp_path)
    propose(ctx, 101)
    with sqlite3.connect(record_path(tmp_path)) as conn:
        conn.execute("UPDATE changes SET started_at = 'yesterday'")
    ctx.clock.now = ctx.clock.now.replace(year=2027, month=1, day=5)
    decision, _ = propose(ctx, 102)
    assert not decision.allowed and "cannot be trusted" in decision.reason


# --- A change keeps the stock value it had when it was made ------------------------------------------------------------


VERSION_1 = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE changes(
  id INTEGER PRIMARY KEY,
  sku TEXT NOT NULL, site TEXT NOT NULL, run_id TEXT NOT NULL,
  old_value INTEGER NOT NULL, new_value INTEGER NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('started', 'done', 'raised', 'applied', 'not_applied')),
  started_at TEXT NOT NULL, finished_at TEXT, tool TEXT NOT NULL, note TEXT);
CREATE UNIQUE INDEX one_change_per_run ON changes(sku, site, run_id) WHERE status != 'not_applied';
INSERT INTO meta VALUES ('schema_version', '1');
INSERT INTO changes (sku, site, run_id, old_value, new_value, status, started_at, tool)
  VALUES ('SKU1', 'S', '2026-12', 10, 5, 'done', '2026-12-01T00:00:00+00:00', 't');
"""


def version_1_record(tmp_path) -> Path:
    with sqlite3.connect(record_path(tmp_path)) as conn:
        conn.executescript(VERSION_1)
    return record_path(tmp_path)


def stored_values(path):
    with sqlite3.connect(path) as conn:
        return conn.execute("SELECT value FROM changes ORDER BY id").fetchall()


def test_a_change_is_recorded_with_its_stock_value(tmp_path):
    ctx = context(tmp_path)
    propose(ctx, 101)  # one unit at the test item's unit cost
    [(value,)] = stored_values(record_path(tmp_path))
    assert value == ctx.data.unit_costs[SKU]
    assert ChangeRecord.open(record_path(tmp_path)).path == record_path(tmp_path)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), -0.01, True, "5", None])
def test_a_change_without_a_usable_stock_value_is_not_written(tmp_path, value):
    ChangeRecord.create(record_path(tmp_path))
    with transaction(record_path(tmp_path)) as conn, pytest.raises(ValueError, match="stock value"):
        start_change(conn, SKU, SITE, RUN, 1, 2, "t", DEC_2026, value=value)
    assert rows(record_path(tmp_path)) == []


def test_a_version_1_record_is_refused_with_the_command_that_upgrades_it(tmp_path):
    with pytest.raises(RecordError, match="version 1") as refused:
        ChangeRecord.open(version_1_record(tmp_path))
    assert ADD_CHANGE_VALUES in str(refused.value)


def test_add_change_values_upgrades_in_one_step_and_keeps_every_row(tmp_path):
    path = version_1_record(tmp_path)
    assert add_change_values(path) is True
    assert stored_values(path) == [(None,)] and rows(path)[0][:4] == (1, "done", 10, 5)
    ChangeRecord.open(path)
    assert add_change_values(path) is False
    assert stored_values(path) == [(None,)]


@pytest.mark.parametrize("damage", [
    "UPDATE meta SET value = '3'",
    "DROP INDEX one_change_per_run",
    "ALTER TABLE changes ADD COLUMN extra TEXT",
    "DELETE FROM meta",
], ids=["another version", "no index", "another column", "no version"])
def test_add_change_values_refuses_anything_but_a_healthy_version_1_record(tmp_path, damage):
    path = version_1_record(tmp_path)
    with sqlite3.connect(path) as conn:
        conn.execute(damage)
        before = conn.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
    with pytest.raises(RecordError, match="not a healthy schema version 1 record"):
        add_change_values(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall() == before


def test_add_change_values_never_starts_a_record(tmp_path):
    with pytest.raises(RecordError, match="missing"):
        add_change_values(record_path(tmp_path))
    assert not record_path(tmp_path).exists()


# --- Only changes that ran use up the run ------------------------------------------------------------------------


def raised_change(tmp_path):
    ctx = context(tmp_path)
    with pytest.raises(TimeoutError):
        propose(ctx, 101, tool=FakeTool(error=TimeoutError()))
    return ctx


def test_not_applied_frees_the_run_for_a_retry(tmp_path):
    ctx = raised_change(tmp_path)
    ctx.record.resolve(1, applied=False, note="not in the planning system", now=DEC_2026)
    decision, tool = propose(ctx, 101)
    assert decision.allowed, decision.reason
    assert [r[1] for r in rows(record_path(tmp_path))] == ["not_applied", "done"]


def test_applied_still_uses_up_the_run_and_sets_the_level(tmp_path):
    ctx = raised_change(tmp_path)
    ctx.record.resolve(1, applied=True, note="found it in the planning system", now=DEC_2026)
    decision, _ = propose(ctx, 102)
    assert not decision.allowed and "already changed in run 2026-12" in decision.reason
    assert ctx.record.state(SKU, SITE, "2027-01", ctx.data.level_as_of).recorded_value == 101


def test_partial_index_rejects_a_second_counted_change_even_without_the_guard(tmp_path):
    ctx = context(tmp_path)
    propose(ctx, 101)
    with sqlite3.connect(record_path(tmp_path)) as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO changes (sku, site, run_id, old_value, new_value, status, started_at, tool)"
                     " VALUES (?, ?, ?, 1, 2, 'done', 'x', 't')", (SKU, SITE, RUN))


# --- resolve() ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("note", ["", "   ", None])
def test_resolve_needs_a_note(tmp_path, note):
    ctx = raised_change(tmp_path)
    with pytest.raises(ValueError, match="note"):
        ctx.record.resolve(1, applied=False, note=note, now=DEC_2026)


def test_resolve_accepts_only_started_or_raised_changes(tmp_path):
    ctx = context(tmp_path)
    propose(ctx, 101)  # done
    with pytest.raises(RecordError, match="not started or raised"):
        ctx.record.resolve(1, applied=False, note="trying to free the run", now=DEC_2026)
    with pytest.raises(RecordError):
        ctx.record.resolve(99, applied=True, note="no such change", now=DEC_2026)
    ctx2 = raised_change(tmp_path / "second")
    ctx2.record.resolve(1, applied=False, note="checked", now=DEC_2026)
    with pytest.raises(RecordError):
        ctx2.record.resolve(1, applied=True, note="changing my mind", now=DEC_2026)


def test_finish_only_moves_a_started_change(tmp_path):
    ctx = context(tmp_path)
    propose(ctx, 101)
    with pytest.raises(RecordError):
        ctx.record.finish(1, "raised", DEC_2026)


# --- Callers at the same time ------------------------------------------------------------------------------------


def test_two_threads_at_once_run_the_tool_once(tmp_path):
    ctx = context(tmp_path)
    tool = FakeTool()
    barrier = threading.Barrier(8)
    results, reasons = [], []

    def call():
        barrier.wait()
        decision = propose(ctx, 101, tool=tool)[0]
        results.append(decision.allowed)
        reasons.append(decision.reason)

    threads = [threading.Thread(target=call) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [False] * 7 + [True]
    assert len(tool.calls) == 1
    # the losers wait their turn and are told about the change that won (in flight or done), not a lock error
    assert sum("change #1" in r for r in reasons) == 7


def test_check_and_reservation_are_one_step(tmp_path, monkeypatch):
    """A slow decision must not let a second caller read the same 'free' state: it waits and sees the first change."""
    import time

    import guard.guard

    ctx = context(tmp_path)
    read_state = guard.guard.read_state

    def slow_read(*args):
        state = read_state(*args)
        time.sleep(0.3)  # both callers would be inside here at once if the read did not take the write lock
        return state

    monkeypatch.setattr(guard.guard, "read_state", slow_read)
    barrier = threading.Barrier(2)
    decisions, errors = [], []

    def call():
        barrier.wait()
        try:
            decisions.append(propose(ctx, 101)[0])
        except Exception as err:  # a lock or uniqueness error means the two steps were not one
            errors.append(err)

    threads = [threading.Thread(target=call) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert sorted(d.allowed for d in decisions) == [False, True]
    assert any("change #1" in d.reason for d in decisions if not d.allowed)
    assert [row[:2] for row in rows(ctx.record.path)] == [(1, "done")]


def _child_propose(folder: str, barrier, out_file: str) -> None:
    everything_in_review()  # a spawned process has no fixture
    ctx = context(Path(folder), record=ChangeRecord.open(Path(folder) / "changes.sqlite"))

    def tool(**kwargs):
        with open(out_file, "a") as f:
            f.write(f"{os.getpid()}\n")
        return "ran"

    barrier.wait()
    from guard.guard import guarded_call
    from guard.tests.helpers import MAPPING, args

    guarded_call(MAPPING, "propose_policy_change", args(101), tool, ctx)


def test_two_processes_at_once_run_the_tool_once(tmp_path):
    ChangeRecord.create(record_path(tmp_path))
    spawn = multiprocessing.get_context("spawn")
    barrier = spawn.Barrier(2)
    out = tmp_path / "ran.txt"
    procs = [spawn.Process(target=_child_propose, args=(str(tmp_path), barrier, str(out))) for _ in range(2)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
    assert [p.exitcode for p in procs] == [0, 0]
    assert len(out.read_text().splitlines()) == 1
    assert [r[1] for r in rows(record_path(tmp_path))] == ["done"]


def _child_dies_inside_tool(folder: str) -> None:
    everything_in_review()
    ctx = context(Path(folder), record=ChangeRecord.open(Path(folder) / "changes.sqlite"))

    def tool(**kwargs):
        os._exit(1)  # the process dies after the call started: no finally, no cleanup

    from guard.guard import guarded_call
    from guard.tests.helpers import MAPPING, args

    guarded_call(MAPPING, "propose_policy_change", args(101), tool, ctx)


def test_process_killed_inside_the_tool_leaves_the_pair_blocked(tmp_path):
    ChangeRecord.create(record_path(tmp_path))
    proc = multiprocessing.get_context("spawn").Process(target=_child_dies_inside_tool, args=(str(tmp_path),))
    proc.start()
    proc.join(60)
    assert proc.exitcode == 1
    assert [r[1] for r in rows(record_path(tmp_path))] == ["started"]
    restarted = context(tmp_path, record=ChangeRecord.open(record_path(tmp_path)), clock=Clock())
    decision, tool = propose(restarted, 101)
    assert not decision.allowed and "a person must check" in decision.reason and tool.calls == []
