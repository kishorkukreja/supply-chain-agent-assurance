"""Day 05: the hold queue sits in the change record's file, is added on purpose, and moves only along its states."""
import json
import sqlite3
from dataclasses import replace
from datetime import timedelta

import pytest
import yaml

from guard.audit import AuditError
from guard.change_record import ChangeRecord, RecordError
from guard.guard import Outcome
from guard.holds import COLUMNS, MOVES, STATUSES, HoldError, HoldQueue, HoldRequest, same_name
from guard.settings import SettingsError, load_settings
from guard.tests.helpers import CUTOFFS, DEC_2026, LABEL_SETTINGS, FakeTool, audit_log, context, propose
from guard.tests.message_helpers import Desk, message

ASKED = ["id", "fingerprint", "client", "agent", "tool", "args", "action", "params", "resolved", "labels", "value_moved",
         "status", "created_at", "expires_at", "person", "decided_at", "decision_note", "closed_at", "closed_reason",
         "change_id", "trace_id"]
REQUEST = HoldRequest(client="c", agent="a", tool="t", args={"x": 1}, effect="send", action="MessageSupplier",
                      params={"x": 1}, resolved={"contact_email": "a@b.example"}, labels=[])


@pytest.fixture
def parts(tmp_path):
    ChangeRecord.create(tmp_path / "changes.sqlite")
    return HoldQueue.create(tmp_path / "changes.sqlite"), audit_log(tmp_path / "audit.jsonl")


def add(queue, log, request=REQUEST, hours=24, now=DEC_2026):
    with queue.locked(now, log) as holds:
        return holds.find_or_add(request, hours)


def test_the_table_has_the_columns_the_next_part_needs(parts):
    queue, _ = parts
    with sqlite3.connect(queue.path) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(holds)")]
        version = conn.execute("SELECT value FROM meta WHERE key = 'holds_schema_version'").fetchone()
    assert columns == COLUMNS and sorted(columns) == sorted([*ASKED, "effect"]) and version == ("1",)


def test_an_old_record_is_refused_not_upgraded_and_add_queue_keeps_its_changes(tmp_path):
    ctx = context(tmp_path)
    assert propose(ctx, 101)[0].allowed
    path = ctx.record.path
    with sqlite3.connect(path) as conn:  # a record made before the queue existed
        conn.execute("DROP TABLE holds")
        conn.execute("DELETE FROM meta WHERE key = 'holds_schema_version'")
    before = path.read_bytes()
    with pytest.raises(HoldError, match="has no hold queue.*add-queue"):
        HoldQueue.open(path)
    assert path.read_bytes() == before
    ChangeRecord.open(path)  # the record itself opens as before

    HoldQueue.create(path)
    HoldQueue.open(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT new_value, status FROM changes").fetchall() == [(101, "done")]
    assert "already changed" in propose(ctx, 102)[0].reason


def test_a_queue_is_not_added_twice(parts):
    queue, log = parts
    add(queue, log)
    with pytest.raises(HoldError, match="already has a hold queue"):
        HoldQueue.create(queue.path)
    assert len(add(queue, log)[0].fingerprint) == 64


@pytest.mark.parametrize("make", [
    lambda path: None, lambda path: path.write_bytes(b"not a database" * 500),
], ids=["missing", "corrupt"])
def test_a_queue_is_never_added_to_a_missing_or_corrupt_record(tmp_path, make):
    path = tmp_path / "changes.sqlite"
    make(path)
    existed = path.exists()
    for act in (HoldQueue.create, HoldQueue.open):
        with pytest.raises(RecordError):
            act(path)
    assert path.exists() is existed
    with pytest.raises(HoldError, match="add-queue"):
        HoldQueue.open(path)


@pytest.mark.parametrize("damage", [
    "UPDATE meta SET value = '2' WHERE key = 'holds_schema_version'",
    "DELETE FROM meta WHERE key = 'holds_schema_version'",
    "ALTER TABLE holds ADD COLUMN extra TEXT",
    "DROP INDEX one_open_hold",
])
def test_a_queue_of_another_shape_is_refused(parts, damage):
    queue, _ = parts
    with sqlite3.connect(queue.path) as conn:
        conn.execute(damage)
    with pytest.raises(HoldError, match="add-queue"):
        HoldQueue.open(queue.path)


def test_the_version_is_checked_on_every_operation(parts):
    queue, log = parts
    add(queue, log)
    with sqlite3.connect(queue.path) as conn:
        conn.execute("UPDATE meta SET value = '2' WHERE key = 'holds_schema_version'")
    with pytest.raises(HoldError, match="not version 1"):
        add(queue, log)
    with pytest.raises(HoldError, match="not version 1"):
        queue.finish(1, "done", DEC_2026)


def test_an_identical_call_finds_the_open_hold_and_the_index_holds_one(parts):
    queue, log = parts
    hold, new = add(queue, log)
    assert new and (hold.id, hold.status, hold.value_moved, hold.expires_at) == (1, "pending", None,
                                                                                 DEC_2026 + timedelta(hours=24))
    same, new = add(queue, log, replace(REQUEST, trace_id="another", labels=[{"name": "x"}]))
    assert not new and same == hold
    with sqlite3.connect(queue.path) as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO holds (fingerprint, client, agent, tool, args, effect, action, params, resolved, "
                     "labels, status, created_at) SELECT fingerprint, client, agent, tool, args, effect, action, "
                     "params, resolved, labels, 'raised', created_at FROM holds")


@pytest.mark.parametrize("name, value", [
    ("client", "d"), ("agent", "b"), ("tool", "u"), ("args", {"x": 2}), ("args", {"x": 1.0}), ("action", "Other"),
    ("params", {"x": True}), ("resolved", {"contact_email": "c@d.example"}),
])
def test_the_fingerprint_covers_what_was_asked_and_looked_up(name, value):
    assert replace(REQUEST, **{name: value}).fingerprint != REQUEST.fingerprint


def test_only_the_listed_moves_are_made(parts):
    queue, log = parts
    hold, _ = add(queue, log)
    for start in STATUSES:
        for status in STATUSES:
            if status in MOVES.get(start, ()) and status not in ("done", "raised"):
                continue
            with queue.locked(DEC_2026, log) as holds, pytest.raises(HoldError, match="cannot be marked"):
                holds.move(replace(hold, status=start), status, "no", "p")
    with sqlite3.connect(queue.path) as conn:
        assert conn.execute("SELECT status FROM holds").fetchall() == [("pending",)]
    assert log.path.read_bytes() == b""


def test_a_move_needs_the_state_it_was_read_in(parts):
    queue, log = parts
    hold, _ = add(queue, log)
    with queue.locked(DEC_2026, log) as holds:
        holds.move(hold, "approved", "yes", "p", valid_hours=24)
    with queue.locked(DEC_2026, log) as holds, pytest.raises(HoldError, match="no longer pending"):
        holds.move(hold, "rejected", "no", "p")


def test_the_states():
    assert MOVES == {
        "pending": ("approved", "rejected", "expired", "cancelled"),
        "approved": ("rejected", "expired", "cancelled", "running"),
        "running": ("done", "raised", "cancelled", "applied", "not_applied"),
        "raised": ("applied", "not_applied"),
    }


@pytest.mark.parametrize("status", ["done", "raised"])
def test_finish_needs_a_running_hold(parts, status):
    queue, log = parts
    add(queue, log)
    with pytest.raises(HoldError, match="not running"):
        queue.finish(1, status, DEC_2026)
    with pytest.raises(ValueError, match="done or raised"):
        queue.finish(1, "applied", DEC_2026)


def test_finish_does_not_depend_on_the_log(parts):
    queue, log = parts
    hold, _ = add(queue, log)
    with queue.locked(DEC_2026, log) as holds:
        holds.move(holds.move(hold, "approved", "yes", "p", valid_hours=24), "running", "go")
    add(queue, log, replace(REQUEST, tool="other"), hours=1)
    log.path.unlink()
    queue.finish(1, "done", DEC_2026 + timedelta(hours=2))  # hold 2 is past its deadline, and there is no log
    with sqlite3.connect(queue.path) as conn:
        assert conn.execute("SELECT status FROM holds ORDER BY id").fetchall() == [("done",), ("pending",)]


def test_a_row_that_cannot_be_read_stops_the_queue(parts):
    queue, log = parts
    add(queue, log)
    with sqlite3.connect(queue.path) as conn:
        conn.execute("UPDATE holds SET expires_at = 'soon'")
    with pytest.raises(HoldError, match="unreadable row, hold #1"):
        add(queue, log)


def test_a_naive_time_is_refused(parts):
    queue, log = parts
    with pytest.raises(ValueError, match="time zone"):
        add(queue, log, now=DEC_2026.replace(tzinfo=None))


def test_a_queue_that_cannot_be_written_blocks_a_hold(tmp_path):
    desk = Desk(tmp_path)
    with sqlite3.connect(desk.ctx.record.path) as conn:
        conn.execute("CREATE TRIGGER no_writes BEFORE INSERT ON holds BEGIN SELECT RAISE(ABORT, 'read only'); END")
    decision = desk.propose()
    assert decision.outcome is Outcome.BLOCK and decision.hold_id is None and "read only" in decision.reason
    assert desk.rows() == [] and desk.lines()[-1]["outcome"] == "block"


def test_the_change_record_and_the_queue_share_a_transaction(parts):
    queue, log = parts
    with pytest.raises(RuntimeError), queue.locked(DEC_2026, log) as holds:
        holds.find_or_add(REQUEST, 24)
        holds.conn.execute("INSERT INTO changes (sku, site, run_id, old_value, new_value, status, started_at, tool)"
                           " VALUES ('s', 'x', 'r', 1, 2, 'started', 't', 'u')")
        raise RuntimeError("both or neither")
    with sqlite3.connect(queue.path) as conn:
        assert conn.execute("SELECT (SELECT count(*) FROM holds), (SELECT count(*) FROM changes)").fetchone() == (0, 0)


@pytest.mark.parametrize("one, other, same", [
    ("agent", "AGENT", True), ("agent", " Agent ", True), ("agent", "ａｇｅｎｔ", True), ("Straße", "STRASSE", True),
    ("agent", "agent2", False), ("agent", "a gent", False),
])
def test_names_are_compared_without_case_or_width(one, other, same):
    assert same_name(one, other) is same


@pytest.mark.parametrize("field, value", [
    ("agent", "other-agent"),
    ("client", "other-client"),
    ("tool", "other-tool"),
    ("args", {"x": 2}),
])
def test_close_too_old_closes_only_the_same_call(parts, field, value):
    queue, log = parts
    ours, _ = add(queue, log)
    with queue.locked(DEC_2026, log) as holds:
        other, _ = holds.find_or_add(replace(REQUEST, **{field: value}), 24)
    later = DEC_2026 + timedelta(hours=25)
    with queue.locked(later, log) as holds:
        closed = holds.close_too_old("c", "a", "t", {"x": 1})
        assert [h.id for h in closed] == [ours.id]
        assert holds.get(ours.id).status == "expired"
        assert holds.get(other.id).status == "pending"


# --- Settings ---------------------------------------------------------------------------------------------------------

GOOD = {
    "client": "c", "ordering_interval_days": 7, "run_length": "calendar_month", "timezone": "UTC", "history_days": 365,
    "record_path": "r.sqlite", "audit_path": "r-audit.jsonl", "shelf_life_divisor": 3,
    "channel_space_days": {"RETAIL": "no_limit"}, "max_data_age_days": 31, "linked_values": {"reorder_point": "lead_time"},
    "approvers": ["demo-planner-1", "demo-planner-2"], "max_hold_age_hours": 24, **LABEL_SETTINGS,
}


def load(tmp_path, **changes):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump({k: v for k, v in {**GOOD, **changes}.items() if v != "leave out"}))
    return load_settings(path)


@pytest.mark.parametrize("value", [1, 24, 8760])
def test_the_hold_settings_load(tmp_path, value):
    settings = load(tmp_path, max_hold_age_hours=value)
    assert settings.max_hold_age_hours == value and settings.approvers == ("demo-planner-1", "demo-planner-2")


@pytest.mark.parametrize("key", ["approvers", "max_hold_age_hours", "approval_valid_hours", "label_cutoffs"])
def test_the_hold_settings_are_required(tmp_path, key):
    with pytest.raises(SettingsError, match=key):
        load(tmp_path, **{key: "leave out"})


@pytest.mark.parametrize("value", [0, -1, 8761, 1.5, "24", "never", "Never", True, None, []])
def test_a_bad_deadline_is_refused(tmp_path, value):
    with pytest.raises(SettingsError, match="max_hold_age_hours"):
        load(tmp_path, max_hold_age_hours=value)


def test_the_old_hold_deadline_setting_is_refused(tmp_path):
    with pytest.raises(SettingsError, match="hold_expires_after_hours"):
        load(tmp_path, hold_expires_after_hours=24)


@pytest.mark.parametrize("value", [
    [], None, "demo-planner-1", {"a": 1}, [""], [" a"], ["a "], [1], [None], ["a\nb"], ["a\u200bb"], ["a", "a"],
    ["a", "A"], ["strasse", "Straße"],
])
def test_a_bad_approvers_list_is_refused(tmp_path, value):
    with pytest.raises(SettingsError, match="approvers"):
        load(tmp_path, approvers=value)


def test_quillmere_names_made_up_approvers_allows_two_days_for_an_answer_and_one_for_a_run():
    from guard.settings import REPO_DIR

    settings = load_settings(REPO_DIR / "guard" / "clients" / "quillmere.yaml")
    assert settings.approvers == ("demo-planner-1", "demo-planner-2")
    assert settings.max_hold_age_hours == 48 and settings.approval_valid_hours == 24
    assert settings.label_cutoffs == CUTOFFS


# --- The clock is read once the write lock is held ----------------------------------------------------------------------


def lock_is_taken(path) -> bool:
    other = sqlite3.connect(path, timeout=0.05)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.rollback()
        return False
    except sqlite3.OperationalError:
        return True
    finally:
        other.close()


def test_a_clock_is_read_once_the_write_lock_is_held_and_its_time_is_the_queues(parts):
    queue, log = parts
    seen = []

    def clock():
        seen.append(lock_is_taken(queue.path))
        return DEC_2026 + timedelta(hours=2)

    with queue.locked(clock, log) as holds:
        assert holds.now == DEC_2026 + timedelta(hours=2)
    assert seen == [True]


@pytest.mark.parametrize("bad", [lambda: DEC_2026.replace(tzinfo=None), lambda: "2026-12-23", lambda: None])
def test_a_clock_that_gives_no_time_with_a_zone_is_refused_and_nothing_stays_locked(parts, bad):
    queue, log = parts
    with pytest.raises(ValueError, match="time zone"):
        with queue.locked(bad, log):
            pass
    assert not lock_is_taken(queue.path)


# --- A move that is rolled back is taken back on the log ----------------------------------------------------------------


def log_lines(log):
    return [json.loads(text) for text in log.path.read_text(encoding="ascii").splitlines()]


def roll_back_after(queue, log, *moves, error=RuntimeError("made-up failure")):
    """Make `moves` (status, kwargs) on hold 1 in one transaction that then fails."""
    with pytest.raises(type(error)):
        with queue.locked(DEC_2026, log) as holds:
            hold = holds.get(1)
            for status, more in moves:
                hold = holds.move(hold, status, "for the test", "a person", **more)
            raise error


def test_a_move_that_is_rolled_back_is_followed_by_a_line_that_takes_it_back(parts):
    queue, log = parts
    add(queue, log)
    roll_back_after(queue, log, ("approved", {"valid_hours": 24}))
    moved, back = log_lines(log)
    assert (moved["event"], moved["outcome"]) == ("approved", "allow")
    assert (back["event"], back["outcome"], back["hold_id"], back["result"]) == ("not_committed", "block", 1, None)
    assert back["reason"] == "marking hold #1 approved was not committed, so it stays pending"
    assert (back["tool"], back["agent"], back["action"]) == (REQUEST.tool, REQUEST.agent, REQUEST.action)
    with queue.locked(DEC_2026, log) as holds:
        assert holds.get(1).status == "pending"


def test_a_hold_moved_twice_is_taken_back_once_to_where_it_was(parts):
    queue, log = parts
    add(queue, log)
    roll_back_after(queue, log, ("approved", {"valid_hours": 24}), ("rejected", {}))
    *_, back = log_lines(log)
    assert back["event"] == "not_committed" and len(log_lines(log)) == 3
    assert back["reason"] == "marking hold #1 rejected was not committed, so it stays pending"


def test_a_claim_that_is_rolled_back_is_left_to_its_own_line(parts):
    queue, log = parts
    add(queue, log)
    with queue.locked(DEC_2026, log) as holds:
        holds.move(holds.get(1), "approved", "ok", "a person", valid_hours=24)
    roll_back_after(queue, log, ("running", {}))
    assert [line["event"] for line in log_lines(log)] == ["approved", "run"]


def test_a_transaction_that_commits_writes_no_line_that_takes_anything_back(parts):
    queue, log = parts
    add(queue, log)
    with queue.locked(DEC_2026, log) as holds:
        holds.move(holds.get(1), "approved", "ok", "a person", valid_hours=24)
    assert [line["event"] for line in log_lines(log)] == ["approved"]


@pytest.mark.parametrize("error", [RuntimeError("made-up failure"), KeyboardInterrupt()], ids=["error", "interrupt"])
def test_a_line_that_cannot_be_written_becomes_a_note_and_the_error_goes_on_unchanged(parts, monkeypatch, error):
    queue, log = parts
    add(queue, log)
    write = log.write

    def refuses_the_correction(line):
        if line["event"] == "not_committed":
            raise AuditError("made-up full disk")
        write(line)

    monkeypatch.setattr(log, "write", refuses_the_correction)
    with pytest.raises(type(error)) as caught:
        with queue.locked(DEC_2026, log) as holds:
            holds.move(holds.get(1), "approved", "ok", "a person", valid_hours=24)
            raise error
    assert caught.value is error
    [note] = error.__notes__
    assert "marking hold #1 approved was not committed" in note and "AuditError" in note
    assert [line["event"] for line in log_lines(log)] == ["approved"]
