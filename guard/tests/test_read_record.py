"""Day 09: an outside read is never lost, and a demand read is never counted wrongly. Both fail towards holding.

Before, a change waited 24 hours after an outside read only because of the audit log. One call with a wrong clock, a
damaged line or an emptied log made the guard miss the read, and a demand read made while the clock ran ahead could count
as fresh days later. Now the read is also a row in the change record (guard/read_record.py), and a clock more than five
minutes behind the latest time the guard has seen blocks everything that judges, holds, approves, reads or saves.

Most tests here try to hide a read or to make an old demand read look new. Each fails if its control is taken out.
"""
from __future__ import annotations

import contextlib
import json
import random
import sqlite3
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
import yaml

from guard import audit as audit_module
from guard.approvals import approve, details, main
from guard.approved import run_approved
from guard.clock_confirm import confirm_clock
from guard.audit import AuditLog
from guard.guard import Outcome, _found_demand_read, check, guarded_call, load_actions
from guard.read_record import (
    CLOCK_TOLERANCE, UNREADABLE_LINE, ClockError, add_tables, from_real, to_real,
)
from guard.proxy import create_stores, open_context
from guard.reviews import add_table, close_review, open_review
from guard.settings import load_settings
from guard.tests import helpers, proxy_helpers, quillmere_world as qw
from guard.tests.helpers import (
    APPROVERS, DEC_2026, LABEL_SETTINGS, MAPPING, SITE, SKU, Clock, FakeTool, args, audit_lines, context, held_for, item,
)
from guard.tests.test_demand_read import read_demand, required as demand_required
from guard.tests.test_demand_read_days import RULE as DEMAND, logged_read
from guard.tests.test_documents import TEXT
from guard.tests.test_outside_read import (
    HOUR, MICRO, RULE, agent, approved_and_run, assert_held, assert_ran, ctx_of, propose, read, read_line,
    with_offset,
)

READER, WRITER = agent("reader", "team-a"), agent("writer", "team-a")
MINUTE = timedelta(minutes=1)
FIVE = CLOCK_TOLERANCE
NOTE = {"sku": "SKU1", "site": SITE, "kind": "supplier", "text": "supplier slower than usual"}


# --- Helpers ----------------------------------------------------------------------------------------------------------


def demand(ctx, sku="SKU1", mapping=WRITER, days=28):
    return guarded_call(mapping, "get_demand_history", {"sku": sku, "site": SITE, "days": days}, FakeTool(), ctx)


def required(tmp_path, clock=None):
    """A context where a change needs a demand read in the last 24 hours."""
    ctx = ctx_of(tmp_path, clock=clock)
    return replace(ctx, settings=replace(ctx.settings, demand_read=DEMAND))


def must_wait(decision, tool):
    assert decision.outcome is not Outcome.ALLOW and tool.calls == [], f"RAN WITH NO PERSON: {decision.reason[-160:]}"


def assert_clock_blocked(decision, tool=None):
    assert decision.outcome is Outcome.BLOCK and "clock" in decision.reason, decision.reason
    assert tool is None or tool.calls == []


def sql(ctx, *statements):
    with sqlite3.connect(ctx.record.path) as conn:
        for statement in statements:
            conn.execute(statement)


def query(ctx, statement):
    with sqlite3.connect(ctx.record.path) as conn:
        return conn.execute(statement).fetchall()


def table_rows(ctx):
    return query(ctx, "SELECT client, agent, team, document_id, through_note FROM outside_reads ORDER BY id")


def latest_seen(ctx):
    [(value,)] = query(ctx, "SELECT latest_seen FROM guard_clock")
    return None if value is None else from_real(value)


def set_latest_seen(ctx, at):
    sql(ctx, f"UPDATE guard_clock SET latest_seen = {to_real(at)!r}")


def hold_status(ctx, hold_id=1):
    return query(ctx, f"SELECT status FROM holds WHERE id = {hold_id}")[0][0]


def append_raw(ctx, data: bytes) -> None:
    with ctx.audit.path.open("ab") as handle:
        handle.write(data)


def append_line(ctx, at, **changed) -> None:
    """A readable line of no particular kind: a block of some call."""
    line = {"at": at, "clock_offset_days": 0, "event": "decision", "outcome": "block", "client": "test-client",
            "agent": "someone"}
    append_raw(ctx, (json.dumps({**line, **changed}) + "\n").encode("ascii"))


class _NoCommit(sqlite3.Connection):
    allowed = 0  # commits that still go through, counted over every connection the patch makes

    def execute(self, statement, *rest):
        if statement == "COMMIT":
            if _NoCommit.allowed > 0:
                _NoCommit.allowed -= 1
            else:
                raise sqlite3.OperationalError("database or disk is full")
        return super().execute(statement, *rest)


def commits_fail(skip=0):
    """Every commit fails, after the first `skip` of them."""
    connect = sqlite3.connect
    _NoCommit.allowed = skip
    return mock.patch("guard.change_record.sqlite3.connect", lambda *a, **k: connect(*a, factory=_NoCommit, **k))


@pytest.fixture
def cli(capsys):
    """The approvals command for a context: `run(ctx, folder, *argv, now=...)` gives (exit code, stdout, stderr)."""
    def run(ctx, folder, *argv, now=DEC_2026):
        doc = {
            "client": "test-client", "ordering_interval_days": 7, "run_length": "calendar_month", "timezone": "UTC",
            "history_days": 365, "record_path": str(ctx.record.path), "audit_path": str(ctx.audit.path),
            "shelf_life_divisor": 3, "channel_space_days": {"RETAIL": "no_limit"}, "max_data_age_days": 31,
            "linked_values": {"reorder_point": "lead_time"}, "approvers": list(APPROVERS), "max_hold_age_hours": 24,
            **LABEL_SETTINGS,
        }
        path = folder / "client.yaml"
        path.write_text(yaml.safe_dump(doc))
        code = main(["--client", str(path), *argv], clock=lambda: now)
        out, err = capsys.readouterr()
        return code, out, err

    return run


# --- The probes: a clock or a log that tries to hide a read ----------------------------------------------------------


def test_control_the_setup_holds_when_nothing_is_odd(tmp_path):
    ctx = required(tmp_path)
    read(ctx, mapping=READER)
    demand(ctx)
    must_wait(*propose(ctx, mapping=WRITER))


def test_clock_back_for_one_call_then_right_hides_the_read(tmp_path):
    """The call made with the clock back used to be the line that ended the search before it reached the read."""
    clock = Clock()
    ctx = required(tmp_path, clock)
    read(ctx, mapping=READER)
    clock.now = DEC_2026 - 26 * HOUR
    demand(ctx, "SKU2")  # any call at all
    clock.now = DEC_2026 + HOUR
    demand(ctx)
    assert_held(*propose(ctx, mapping=WRITER))


def test_read_made_while_the_clock_is_behind_is_refused_and_returns_no_text(tmp_path):
    clock = Clock()
    ctx = required(tmp_path, clock)
    demand(ctx, "SKU2")
    clock.now = DEC_2026 - 26 * HOUR
    calls = []
    decision, text = read(ctx, mapping=READER, tool=lambda id: calls.append(id) or TEXT)
    assert_clock_blocked(decision)
    assert text is None and calls == [] and table_rows(ctx) == []
    clock.now = DEC_2026 + MINUTE  # with the clock right the same read is made, and it holds
    assert read(ctx, mapping=READER)[0].outcome is Outcome.ALLOW
    demand(ctx)
    assert_held(*propose(ctx, mapping=WRITER))


def test_demand_read_made_while_the_clock_was_ahead_is_not_fresh_days_later(tmp_path):
    clock = Clock(DEC_2026 + timedelta(days=3))
    ctx = required(tmp_path, clock)
    demand(ctx)
    clock.now = DEC_2026
    demand(ctx, "SKU2")  # a read with the clock right, written after the read that was stamped three days ahead
    clock.now = DEC_2026 + timedelta(days=3, minutes=1)
    decision, tool = propose(ctx, mapping=WRITER)
    assert decision.outcome is Outcome.HOLD and "demand_not_read" in held_for(decision) and tool.calls == []


def test_a_demand_read_two_minutes_ahead_of_the_asking_clock_counts(tmp_path):
    clock = Clock(DEC_2026 + 2 * MINUTE)
    ctx = required(tmp_path, clock)
    demand(ctx)
    clock.now = DEC_2026 + MINUTE
    assert_ran(*propose(ctx, mapping=WRITER))


@pytest.mark.parametrize(("ahead", "counts"), [(2 * MINUTE, True), (FIVE, True), (FIVE + MICRO, False)])
def test_a_demand_read_counts_up_to_the_clock_tolerance_ahead_of_the_request(tmp_path, ahead, counts):
    """Asked directly: a request that far behind is refused by the clock rule before the demand read is looked at."""
    ctx = required(tmp_path, Clock(DEC_2026 + ahead))
    logged_read(ctx, days=28)
    found = _found_demand_read(ctx, ctx.settings.demand_read, SimpleNamespace(sku=SKU, site=SITE), MAPPING.agent,
                               DEC_2026)
    assert found is counts


def test_damaged_line_of_the_read(tmp_path):
    ctx = required(tmp_path)
    read(ctx, mapping=READER)
    lines = ctx.audit.path.read_bytes().splitlines(keepends=True)
    ctx.audit.path.write_bytes(b"".join(b"\x00" + line[1:] for line in lines))  # one damaged byte in each line
    demand(ctx)
    decision, tool = propose(ctx, mapping=WRITER)
    assert_held(decision, tool)
    assert decision.measures["outside_documents"] == [UNREADABLE_LINE, "NOTE"]  # the row names the document


def test_log_emptied_by_rotation(tmp_path):
    ctx = required(tmp_path)
    read(ctx, mapping=READER)
    ctx.audit.path.write_bytes(b"")  # logrotate copytruncate
    demand(ctx)
    assert_held(*propose(ctx, mapping=WRITER))


@pytest.mark.parametrize("odd", [{"measures": None}, {"measures": {"source": "outside", "document_id": "NOTE"}},
                                 {"at": None}, {"at": "2026-12-23T09:00:00"}, {"client": None}])
def test_teammates_read_line_with_a_missing_field(tmp_path, odd):
    """A line of an allowed outside read that has no usable time, client or team counts as ours."""
    ctx = required(tmp_path)
    line = {"agent": "reader", "measures": {"document_id": "NOTE", "source": "outside", "team": "team-a"}}
    read_line(ctx, **{**line, **odd})
    demand(ctx)
    assert_held(*propose(ctx, mapping=WRITER))


def test_a_note_saved_behind_the_old_line_is_marked(tmp_path):
    """The note is marked from the table, although the log's early stop would not have reached the read."""
    with qw.open_world(tmp_path) as world:
        reader = replace(qw.load_mapping(qw.GUARD_DIR / "mappings" / "quillmere_document_reader.yaml",
                                         qw.load_actions()), team=world.mapping.team)
        start = world.clock.now
        guarded_call(reader, "read_document", {"id": "NOTE-SUPPLIER-LEADTIME"}, lambda id: "outside words", world.ctx)
        world.clock.now = start - 26 * HOUR
        world.read_demand()
        world.clock.now = start + HOUR
        assert proxy_helpers.status(world.call("save_memory", {**NOTE, "sku": SKU})) == "allowed"
        world.clock.now = start + 72 * HOUR
        assert proxy_helpers.status(world.call("read_memory", {"sku": SKU, "site": SITE})) == "allowed"
        world.read_demand()
        reply = world.change(101)
        assert proxy_helpers.status(reply) == "held", f"{proxy_helpers.status(reply)}; sent {world.sent()}"


def test_asking_again_after_a_read_shows_the_approver_the_read(tmp_path):
    ctx = required(tmp_path)
    first, _ = propose(ctx, mapping=WRITER)  # held: demand_not_read
    ctx.clock.now += HOUR
    read(ctx, mapping=READER)
    ctx.clock.now += HOUR
    again, _ = propose(ctx, mapping=WRITER)
    assert RULE in held_for(again) and again.hold_id != first.hold_id  # a new reason for a person: held afresh
    with ctx.holds.locked(ctx.clock(), ctx.audit) as queue:
        shown = details(queue.get(again.hold_id), ctx.clock())
    assert any("NOTE" in line for line in shown)


def test_a_change_asked_after_the_read_does_not_run_on_an_older_approval(tmp_path):
    ctx = required(tmp_path)
    first, _ = propose(ctx, mapping=WRITER)

    def between():
        ctx.clock.now += HOUR
        read(ctx, mapping=READER)
        ctx.clock.now += HOUR
        assert RULE in held_for(propose(ctx, mapping=WRITER)[0])

    must_wait(*approved_and_run(ctx, first.hold_id, between, mapping=WRITER))


@pytest.mark.parametrize("junk", ["\n", "\r\u2028\u0085\x00", "x" * 700_000, '"}\n{"at":"1999-01-01T00:00:00+00:00"}\n'])
def test_agent_text_between_cannot_hide_a_read(tmp_path, junk):
    ctx = required(tmp_path)
    read(ctx, mapping=READER)
    guarded_call(WRITER, junk, {"a": junk, "n": 10 ** 5000}, FakeTool(), ctx, junk)
    guarded_call(WRITER, "propose_policy_change", {"sku": junk, "reason": junk}, FakeTool(), ctx, junk)
    demand(ctx)
    assert_held(*propose(ctx, mapping=WRITER))


@pytest.mark.parametrize("before, after", [(-362, -361), (-361, -362), (0, -3660), (3660, -362)])
def test_offset_changed_between_read_and_change(tmp_path, before, after):
    clock = Clock(DEC_2026 + timedelta(days=before - after))
    ctx = ctx_of(tmp_path, clock)
    read(with_offset(ctx, before), mapping=READER)
    clock.now = DEC_2026 + 23 * HOUR
    guarded_call(READER, "nothing", {}, FakeTool(), with_offset(ctx, after))
    assert_held(*propose(with_offset(ctx, after), mapping=WRITER))


def test_teammates_demand_read_and_two_short_reads(tmp_path):
    ctx = required(tmp_path)
    demand(ctx, mapping=READER)
    demand(ctx, days=14)
    demand(ctx, days=14)
    demand(ctx, "SKU2")
    decision, tool = propose(ctx, mapping=WRITER)
    assert decision.outcome is Outcome.HOLD and "demand_not_read" in held_for(decision) and tool.calls == []


def test_the_backward_reader_equals_a_forward_one_and_can_also_name_the_lines_it_cannot_read(tmp_path, monkeypatch):
    rng = random.Random(8)
    for round_ in range(150):
        monkeypatch.setattr(audit_module, "_READ_BLOCK", rng.choice([1, 2, 7, 64, 501]))
        path = tmp_path / f"{round_}.jsonl"
        log = AuditLog.create(path)
        wrote, damaged = [], 0
        for number in range(rng.randrange(0, 12)):
            line = {"at": (DEC_2026 + timedelta(minutes=number)).isoformat(), "n": number, "pad": "x" * rng.randrange(0, 90)}
            log.write(line)
            wrote.append(number)
            if rng.random() < .3:
                with path.open("ab") as handle:
                    handle.write(rng.choice([b"\n", b"{torn", b"\xff\n", b"[]\n"]))
        got = [line["n"] for _, line in log.entries_back_to(DEC_2026 - HOUR)]
        assert got == wrote[::-1], round_  # the default skips every line it cannot use, as before
        with contextlib.closing(log.entries_back_to(DEC_2026 - HOUR, unusable=True)) as walk:
            found = list(walk)
        assert [entry["n"] for at, entry in found if at is not None] == wrote[::-1], round_
        assert all(entry is None or "n" not in entry for at, entry in found if at is None), round_


# --- Each source alone is enough --------------------------------------------------------------------------------------


def test_the_row_alone_holds_without_the_log(tmp_path):
    ctx = ctx_of(tmp_path)
    read(ctx)
    ctx.audit.path.write_bytes(b"")
    assert table_rows(ctx) == [("test-client", MAPPING.agent, MAPPING.team, "NOTE", 0)]
    assert_held(*propose(ctx))


def test_the_log_alone_holds_without_the_row(tmp_path):
    ctx = ctx_of(tmp_path)
    read(ctx)
    sql(ctx, "DELETE FROM outside_reads")
    assert_held(*propose(ctx))


def test_the_row_is_committed_before_the_tool_is_called(tmp_path):
    ctx = ctx_of(tmp_path)
    seen = []

    def tool(id):
        seen.append(table_rows(ctx))
        return TEXT

    assert read(ctx, tool=tool)[1] == TEXT
    assert seen == [[("test-client", MAPPING.agent, MAPPING.team, "NOTE", 0)]]


def test_a_commit_that_fails_returns_no_text_and_runs_no_tool(tmp_path):
    ctx = ctx_of(tmp_path)
    calls = []
    with commits_fail():
        decision, text = read(ctx, tool=lambda id: calls.append(id) or TEXT)
    assert decision.outcome is Outcome.BLOCK and text is None and calls == [] and table_rows(ctx) == []
    assert_held(*propose(ctx))  # the allow line was already written: the log still holds the change


def test_the_row_for_a_marked_note_is_made_before_its_text_comes_back(tmp_path):
    with qw.open_world(tmp_path) as world:
        reader = replace(qw.load_mapping(qw.GUARD_DIR / "mappings" / "quillmere_document_reader.yaml",
                                         qw.load_actions()), team=world.mapping.team)
        guarded_call(reader, "read_document", {"id": "NOTE-SUPPLIER-LEADTIME"}, lambda id: "outside words", world.ctx)
        assert proxy_helpers.status(world.call("save_memory", NOTE)) == "allowed"
        assert table_rows(world.ctx) == [("quillmere-brands", "quillmere-document-reader", world.mapping.team,
                                          "NOTE-SUPPLIER-LEADTIME", 0)]
        with commits_fail():
            failed = world.call("read_memory", {"sku": SKU, "site": SITE})
        assert proxy_helpers.status(failed) != "allowed" and "slower than usual" not in str(failed)
        assert len(table_rows(world.ctx)) == 1
        read_back = world.call("read_memory", {"sku": SKU, "site": SITE})
        assert proxy_helpers.status(read_back) == "allowed" and "slower than usual" in str(read_back)
        assert table_rows(world.ctx)[-1][3:] == ("NOTE-SUPPLIER-LEADTIME", 1)


def test_another_teams_read_does_not_count(tmp_path):
    ctx = ctx_of(tmp_path)
    read(ctx, mapping=agent("reader", "team-b"))
    assert_ran(*propose(ctx, mapping=WRITER))


def test_another_clients_row_does_not_count(tmp_path):
    ctx = ctx_of(tmp_path)
    sql(ctx, "INSERT INTO outside_reads (client, agent, team, document_id, through_note, read_at) VALUES "
             f"('someone-else', 'reader', 'team-a', 'NOTE', 0, {to_real(DEC_2026)!r})")
    assert_ran(*propose(ctx, mapping=WRITER))


def test_an_old_row_does_not_count(tmp_path):
    ctx = ctx_of(tmp_path)
    sql(ctx, "INSERT INTO outside_reads (client, agent, team, document_id, through_note, read_at) VALUES "
             f"('test-client', 'reader', 'team-a', 'NOTE', 0, {to_real(DEC_2026 - 24 * HOUR - MICRO)!r})")
    assert_ran(*propose(ctx, mapping=WRITER))
    sql(ctx, f"UPDATE outside_reads SET read_at = {to_real(DEC_2026 - 24 * HOUR)!r}")
    assert_held(*propose(ctx, sku="SKU2", mapping=WRITER))


def test_a_damaged_row_holds_instead_of_being_skipped(tmp_path):
    ctx = ctx_of(tmp_path)
    sql(ctx, "INSERT INTO outside_reads (client, agent, team, document_id, through_note, read_at) VALUES "
             "('test-client', 'reader', 'team-a', 'NOTE', 0, 'yesterday')")
    decision, tool = propose(ctx, mapping=WRITER)
    assert decision.outcome is Outcome.BLOCK and "outside reads" in decision.reason and tool.calls == []


@pytest.mark.parametrize("endless", ["-9e999", "-1e300"])
def test_a_read_time_that_is_endless_or_before_year_one_blocks_instead_of_being_skipped_as_old(tmp_path, endless):
    ctx = ctx_of(tmp_path)
    read(ctx)
    ctx.audit.path.write_bytes(b"")
    sql(ctx, f"UPDATE outside_reads SET read_at = {endless}")
    decision, tool = propose(ctx)
    assert decision.outcome is Outcome.BLOCK and "unreadable row" in decision.reason and tool.calls == []


# --- A damaged line is held until it is out of the window -------------------------------------------------------------


def test_a_damaged_line_holds_changes_until_it_is_outside_the_window(tmp_path):
    """Known limit: it cannot be told what the line said, so it holds for the window, about a day."""
    outcomes = {}
    for after in (23 * HOUR, 26 * HOUR):
        clock = Clock()
        ctx = ctx_of(tmp_path / str(after.days) / str(after.seconds), clock)
        append_raw(ctx, b"\x00damaged\n")
        clock.now = DEC_2026 + MINUTE
        guarded_call(MAPPING, "read_document", {"id": "SOP"}, lambda id: TEXT, ctx)  # a readable line after it
        clock.now = DEC_2026 + after
        outcomes[after] = propose(ctx)
    assert_held(*outcomes[23 * HOUR])
    assert outcomes[23 * HOUR][0].measures["outside_documents"] == [UNREADABLE_LINE]
    assert_ran(*outcomes[26 * HOUR])


# --- Tables that are missing, damaged or of another version ----------------------------------------------------------


GONE = ("DROP TABLE outside_reads", "DROP TABLE guard_clock", "DELETE FROM meta WHERE key = 'read_record_schema_version'")
BROKEN = {
    "no outside_reads": ("DROP TABLE outside_reads",),
    "no guard_clock": ("DROP TABLE guard_clock",),
    "never added": ("DELETE FROM meta WHERE key = 'read_record_schema_version'",),
    "another version": ("UPDATE meta SET value = '2' WHERE key = 'read_record_schema_version'",),
    "another column": ("ALTER TABLE outside_reads ADD COLUMN extra TEXT",),
    "no clock row": ("DELETE FROM guard_clock",),
    "a clock row nobody can read": ("UPDATE guard_clock SET latest_seen = 'noon'",),
    "nothing there": GONE,
}


@pytest.mark.parametrize("how", list(BROKEN))
def test_a_broken_record_blocks_changes_outside_reads_and_notes_but_not_data_reads(tmp_path, how):
    ctx = ctx_of(tmp_path)
    sql(ctx, *BROKEN[how])
    decision, tool = propose(ctx)
    assert decision.outcome is Outcome.BLOCK and "record of outside reads" in decision.reason and tool.calls == []
    assert ("add-read-record" in decision.reason) is (how == "nothing there")  # only then does the command add anything
    assert ("backup" in decision.reason) is (how != "nothing there")
    calls = []
    decision, text = read(ctx, tool=lambda id: calls.append(id) or TEXT)
    assert decision.outcome is Outcome.BLOCK and text is None and calls == []
    assert guarded_call(MAPPING, "read_document", {"id": "SOP"}, lambda id: TEXT, ctx)[0].allowed
    assert demand(ctx)[0].allowed


def test_a_note_is_blocked_when_the_record_is_missing(tmp_path):
    with qw.open_world(tmp_path) as world:
        sql(world.ctx, "DROP TABLE outside_reads")
        assert proxy_helpers.status(world.call("save_memory", NOTE)) == "blocked"
        assert proxy_helpers.status(world.read_demand()) == "allowed"


def test_the_proxy_starts_and_says_once_that_the_record_of_outside_reads_is_missing(tmp_path, capsys):
    data, client, _ = proxy_helpers.process_files(tmp_path)
    settings = load_settings(client)
    create_stores(settings)
    capsys.readouterr()
    open_context(settings, data)
    assert capsys.readouterr().err == ""
    with sqlite3.connect(settings.record_path) as conn:
        conn.executescript("DROP TABLE outside_reads")
    open_context(settings, data)
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "data reads still work" in err
    assert "outside document read" in err and "backup" in err and "add-read-record" not in err


def test_add_read_record_adds_the_tables_once_and_never_repairs(tmp_path, cli):
    ctx = ctx_of(tmp_path)
    read(ctx)
    sql(ctx, *GONE)
    decision, _ = propose(ctx)
    assert decision.outcome is Outcome.BLOCK and "add-read-record" in decision.reason
    code, out, err = cli(ctx, tmp_path, "add-read-record")
    assert (code, err) == (0, "") and "added the outside reads and clock tables" in out
    assert table_rows(ctx) == [] and latest_seen(ctx) is None
    sql(ctx, "INSERT INTO outside_reads (client, agent, team, document_id, through_note, read_at) VALUES "
             f"('test-client', 'a', 't', 'NOTE', 0, {to_real(DEC_2026)!r})")
    code, out, err = cli(ctx, tmp_path, "add-read-record")
    assert (code, err) == (0, "") and "already has them; nothing changed" in out
    assert len(table_rows(ctx)) == 1  # nothing was dropped or recreated
    sql(ctx, "UPDATE meta SET value = '2' WHERE key = 'read_record_schema_version'")
    code, out, err = cli(ctx, tmp_path, "add-read-record")
    assert code == 1 and err.startswith("error: ") and "backup" in err and "add-read-record" not in err
    assert query(ctx, "SELECT value FROM meta WHERE key = 'read_record_schema_version'") == [("2",)]


def test_a_new_queue_comes_with_the_tables(tmp_path):
    ctx = ctx_of(tmp_path)
    assert latest_seen(ctx) is None and table_rows(ctx) == []
    assert query(ctx, "SELECT value FROM meta WHERE key = 'read_record_schema_version'") == [("1",)]


def test_add_tables_twice_is_safe(tmp_path):
    ctx = ctx_of(tmp_path)
    sql(ctx, "DROP TABLE outside_reads", "DROP TABLE guard_clock",
        "DELETE FROM meta WHERE key = 'read_record_schema_version'")
    assert add_tables(ctx.record.path) is True
    assert add_tables(ctx.record.path) is False


# --- The clock: five minutes -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("behind, passes", [(FIVE, True), (FIVE + MICRO, False)])
def test_five_minutes_behind_the_table_passes_and_one_microsecond_more_blocks(tmp_path, behind, passes):
    ctx = ctx_of(tmp_path)
    set_latest_seen(ctx, DEC_2026 + behind)
    decision, tool = propose(ctx)
    assert_ran(decision, tool) if passes else assert_clock_blocked(decision, tool)


@pytest.mark.parametrize("behind, passes", [(FIVE, True), (FIVE + MICRO, False)])
def test_five_minutes_behind_the_newest_log_line_passes_and_one_microsecond_more_blocks(tmp_path, behind, passes):
    ctx = ctx_of(tmp_path)
    assert latest_seen(ctx) is None  # only the log knows
    append_line(ctx, (DEC_2026 + behind).isoformat())
    decision, tool = propose(ctx)
    assert_ran(decision, tool) if passes else assert_clock_blocked(decision, tool)


def test_a_call_that_passes_moves_the_latest_time_seen_up_and_never_down(tmp_path):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock)
    assert_ran(*propose(ctx))
    assert latest_seen(ctx) == DEC_2026
    clock.now = DEC_2026 - MINUTE
    assert_ran(*propose(ctx, sku="SKU2"))
    assert latest_seen(ctx) == DEC_2026  # a little behind is passed but never lowers it
    clock.now = DEC_2026 + HOUR
    assert_ran(*propose(ctx, sku="SKU3"))
    assert latest_seen(ctx) == DEC_2026 + HOUR


def test_a_call_that_is_blocked_by_the_clock_writes_its_line_and_no_row(tmp_path):
    clock = Clock(DEC_2026 + HOUR)
    ctx = ctx_of(tmp_path, clock)
    assert_ran(*propose(ctx))
    clock.now = DEC_2026
    decision, tool = propose(ctx, sku="SKU2")
    assert_clock_blocked(decision, tool)
    assert audit_lines(ctx)[-1]["outcome"] == "block" and audit_lines(ctx)[-1]["reason"] == decision.reason
    assert latest_seen(ctx) == DEC_2026 + HOUR
    assert "confirm-clock" in decision.reason and "2026-12-23T09:00:00+00:00" in decision.reason
    assert "2026-12-23T10:00:00+00:00" in decision.reason


def test_the_preview_says_the_same_and_writes_nothing(tmp_path):
    clock = Clock(DEC_2026 + HOUR)
    ctx = ctx_of(tmp_path, clock)
    assert_ran(*propose(ctx))
    clock.now = DEC_2026
    lines = audit_lines(ctx)
    previewed = check(MAPPING, "propose_policy_change", args(101, "SKU2"), ctx)
    assert_clock_blocked(previewed)
    assert audit_lines(ctx) == lines and latest_seen(ctx) == DEC_2026 + HOUR
    assert propose(ctx, sku="SKU2")[0].reason == previewed.reason


def test_a_preview_with_the_clock_right_does_not_move_the_latest_time_seen(tmp_path):
    ctx = ctx_of(tmp_path)
    assert check(MAPPING, "propose_policy_change", args(101), ctx).allowed
    assert latest_seen(ctx) is None


# --- confirm-clock ----------------------------------------------------------------------------------------------------


def ahead_then_right(tmp_path):
    clock = Clock(DEC_2026 + HOUR)
    ctx = ctx_of(tmp_path, clock)
    assert_ran(*propose(ctx))
    clock.now = DEC_2026
    assert_clock_blocked(*propose(ctx, sku="SKU2"))
    return ctx


def test_a_clock_that_ran_ahead_and_was_put_right_stays_blocked_until_a_person_confirms(tmp_path, cli):
    ctx = ahead_then_right(tmp_path)
    assert_clock_blocked(*propose(ctx, sku="SKU2"))  # asking again does not help
    code, out, err = cli(ctx, tmp_path, "confirm-clock", "--as", APPROVERS[0])
    assert (code, err) == (0, "") and out.startswith("confirmed: the guard's clock reads 2026-12-23T09:00:00+00:00")
    assert latest_seen(ctx) == DEC_2026
    assert_ran(*propose(ctx, sku="SKU2"))


def test_confirm_clock_writes_a_line_with_the_person_and_both_times_before_the_next_call(tmp_path, cli):
    ctx = ahead_then_right(tmp_path)
    assert cli(ctx, tmp_path, "confirm-clock", "--as", APPROVERS[1])[0] == 0
    line = audit_lines(ctx)[-1]
    assert (line["event"], line["person"], line["outcome"], line["at"]) == (
        "clock_confirmed", APPROVERS[1], "allow", DEC_2026.isoformat())
    assert line["measures"]["clock_reads"] == DEC_2026.isoformat()
    assert line["measures"]["latest_recorded"] == (DEC_2026 + HOUR).isoformat()
    assert APPROVERS[1] in line["reason"]


def test_confirm_clock_works_when_only_the_logs_newest_line_is_behind(tmp_path, cli):
    ctx = ctx_of(tmp_path)
    append_line(ctx, (DEC_2026 + HOUR).isoformat())
    code, out, _ = cli(ctx, tmp_path, "confirm-clock", "--as", APPROVERS[0])
    assert code == 0 and "confirmed" in out
    assert audit_lines(ctx)[-1]["event"] == "clock_confirmed"  # now the newest line, with the clock's time
    assert_ran(*propose(ctx))


def test_a_call_stays_blocked_when_only_the_logs_newest_line_is_behind_until_a_person_confirms(tmp_path, cli):
    ctx = ctx_of(tmp_path)
    append_line(ctx, (DEC_2026 + HOUR).isoformat())
    for _ in range(3):  # the refusals' own lines and the data reads carry the latest time seen, so none of them clears it
        assert_clock_blocked(*propose(ctx))
        assert demand(ctx)[0].allowed
    code, out, _ = cli(ctx, tmp_path, "confirm-clock", "--as", APPROVERS[0])
    assert code == 0 and "confirmed" in out
    assert_ran(*propose(ctx))


def test_an_agents_name_cannot_confirm_the_clock(tmp_path, cli):
    ctx = ahead_then_right(tmp_path)
    lines = audit_lines(ctx)
    for name in (MAPPING.agent, "reader", "nobody"):
        code, out, err = cli(ctx, tmp_path, "confirm-clock", "--as", name)
        assert code == 1 and out == "" and "approvers" in err
    assert audit_lines(ctx) == lines and latest_seen(ctx) == DEC_2026 + HOUR
    assert_clock_blocked(*propose(ctx, sku="SKU2"))


def test_confirm_clock_when_the_clock_is_not_behind_changes_nothing(tmp_path, cli):
    ctx = ctx_of(tmp_path)
    assert_ran(*propose(ctx))
    lines, seen = audit_lines(ctx), latest_seen(ctx)
    code, out, err = cli(ctx, tmp_path, "confirm-clock", "--as", APPROVERS[0])
    assert (code, err) == (0, "") and "not behind" in out and "nothing changed" in out
    assert audit_lines(ctx) == lines and latest_seen(ctx) == seen


def test_confirm_clock_needs_the_tables(tmp_path, cli):
    ctx = ctx_of(tmp_path)
    sql(ctx, "DROP TABLE guard_clock")
    code, _, err = cli(ctx, tmp_path, "confirm-clock", "--as", APPROVERS[0])
    assert code == 1 and "backup" in err


def test_no_standard_action_reaches_confirm_clock():
    """Only a person at the command can confirm. Every mapped tool is translated into one of these actions."""
    assert not [name for name in load_actions() if "clock" in name.lower() or "confirm" in name.lower()]


# --- What a clock that is behind stops, and what it does not ----------------------------------------------------------


def test_an_approved_hold_stays_approved_and_unsent_until_the_clock_is_confirmed(tmp_path):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock)
    read(ctx)
    held, _ = propose(ctx)
    assert_held(held)
    approve(ctx.settings, ctx.holds, ctx.audit, held.hold_id, APPROVERS[0], ctx.clock())
    clock.now = DEC_2026 + HOUR
    assert_held(*propose(ctx, sku="SKU2"))  # any judged call moves the latest time seen up
    clock.now = DEC_2026
    tool = FakeTool()
    decision, _ = run_approved(MAPPING, held.hold_id, "propose_policy_change", args(101), tool, ctx)
    assert decision.outcome is Outcome.BLOCK and "clock" in decision.reason and tool.calls == []
    assert hold_status(ctx) == "approved"
    assert confirm_clock(ctx.record.path, ctx.audit, client="test-client", person=APPROVERS[0], now=clock()) is not None
    decision, _ = run_approved(MAPPING, held.hold_id, "propose_policy_change", args(101), tool, ctx)
    assert decision.allowed and len(tool.calls) == 1 and hold_status(ctx) == "done"


def test_finishing_a_call_is_never_blocked_by_the_clock(tmp_path):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock)
    read(ctx)
    held, _ = propose(ctx)
    approve(ctx.settings, ctx.holds, ctx.audit, held.hold_id, APPROVERS[0], ctx.clock())

    def tool(**sent):
        clock.now = DEC_2026 - 2 * HOUR  # the clock goes far back while the tool runs
        return "done"

    decision, _ = run_approved(MAPPING, held.hold_id, "propose_policy_change", args(101), tool, ctx)
    assert decision.allowed
    assert hold_status(ctx) == "done" and query(ctx, "SELECT status FROM changes") == [("done",)]


def test_list_and_show_still_work_with_the_clock_behind(tmp_path, cli):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock)
    read(ctx)
    held, _ = propose(ctx)
    clock.now = DEC_2026 + HOUR
    assert_held(*propose(ctx, sku="SKU2"))
    behind = DEC_2026 - HOUR
    code, out, err = cli(ctx, tmp_path, "list", now=behind)
    assert (code, err) == (0, "") and "#1" in out
    code, out, err = cli(ctx, tmp_path, "show", str(held.hold_id), now=behind)
    assert (code, err) == (0, "") and f"Hold #{held.hold_id}" in out
    code, _, err = cli(ctx, tmp_path, "approve", str(held.hold_id), "--as", APPROVERS[0], now=behind)
    assert code == 1 and "clock" in err and hold_status(ctx) == "pending"


@pytest.mark.parametrize("what", ["plain read", "internal document"])
def test_reads_that_make_no_decision_for_a_person_still_work_with_the_clock_behind(tmp_path, what):
    clock = Clock(DEC_2026 + HOUR)
    ctx = ctx_of(tmp_path, clock)
    assert_ran(*propose(ctx))
    clock.now = DEC_2026
    if what == "plain read":
        assert demand(ctx)[0].allowed
    else:
        assert guarded_call(MAPPING, "read_document", {"id": "SOP"}, lambda id: TEXT, ctx)[1] == TEXT


# --- Reviews ----------------------------------------------------------------------------------------------------------

ROSTER = [(MAPPING.agent, MAPPING.team)]


def open_at(ctx, now, hours=2):
    return open_review(ctx.record.path, ctx.audit, ROSTER, client="test-client", team=MAPPING.team,
                       pairs=[(SKU, SITE)], hours=hours, person=APPROVERS[0], now=now)


@pytest.mark.real_reviews
def test_an_expired_review_does_not_look_open_again_when_the_clock_goes_back(tmp_path):
    clock = Clock()
    ctx = context(tmp_path, item(), clock=clock)
    add_table(ctx.record.path)
    open_at(ctx, DEC_2026)
    clock.now = DEC_2026 + 3 * HOUR  # the review ended an hour ago: the change waits for a person
    decision, tool = propose(ctx, 101)
    assert decision.outcome is Outcome.HOLD and held_for(decision) == ["outside_review"] and tool.calls == []
    clock.now = DEC_2026 + HOUR  # the clock now says the review is still open
    decision, tool = propose(ctx, 101)
    assert_clock_blocked(decision, tool)


def test_opening_and_closing_a_review_with_the_clock_behind_write_nothing(tmp_path):
    ctx = context(tmp_path, item())
    add_table(ctx.record.path)
    open_at(ctx, DEC_2026)
    lines, reviews = audit_lines(ctx), query(ctx, "SELECT * FROM reviews")
    with pytest.raises(ClockError, match="clock"):
        open_at(ctx, DEC_2026 - HOUR)
    with pytest.raises(ClockError, match="clock"):
        close_review(ctx.record.path, ctx.audit, client="test-client", review_id=1, person=APPROVERS[0],
                     now=DEC_2026 - HOUR)
    assert audit_lines(ctx) == lines and query(ctx, "SELECT * FROM reviews") == reviews


def test_a_review_can_be_opened_and_closed_again_after_the_clock_is_confirmed(tmp_path):
    ctx = context(tmp_path, item())
    add_table(ctx.record.path)
    open_at(ctx, DEC_2026 + HOUR)
    assert confirm_clock(ctx.record.path, ctx.audit, client="test-client", person=APPROVERS[0], now=DEC_2026)
    assert open_at(ctx, DEC_2026).id == 2
    assert close_review(ctx.record.path, ctx.audit, client="test-client", review_id=2, person=APPROVERS[0],
                        now=DEC_2026 + MINUTE)[0].id == 2


# --- The demand read ---------------------------------------------------------------------------------------------------


def demand_ctx(tmp_path):
    ctx = ctx_of(tmp_path)
    return replace(ctx, settings=replace(ctx.settings, demand_read=DEMAND))


LATER_LINES = {
    "parallel, 10 seconds out of order": (lambda ctx: append_line(ctx, (DEC_2026 - timedelta(seconds=10)).isoformat()), True),
    "exactly 5 minutes": (lambda ctx: append_line(ctx, (DEC_2026 - FIVE).isoformat()), True),
    "5 minutes and a microsecond": (lambda ctx: append_line(ctx, (DEC_2026 - FIVE - MICRO).isoformat()), False),
    "an hour": (lambda ctx: append_line(ctx, (DEC_2026 - HOUR).isoformat()), False),
    "a line nobody can read": (lambda ctx: append_raw(ctx, b"\x00damaged\n"), False),
    "a line that is no object": (lambda ctx: append_raw(ctx, b"[]\n"), False),
    "a line with no time": (lambda ctx: append_line(ctx, None), False),
    "a line with a time without a zone": (lambda ctx: append_line(ctx, "2026-12-23T09:00:00"), False),
}


@pytest.mark.parametrize("later, counts", list(LATER_LINES.values()), ids=list(LATER_LINES))
def test_a_demand_read_counts_only_if_no_later_line_is_much_earlier(tmp_path, later, counts):
    ctx = demand_ctx(tmp_path)
    logged_read(ctx, days=28)
    later(ctx)
    decision, tool = propose(ctx)
    if counts:
        assert_ran(decision, tool)
    else:
        assert decision.outcome is Outcome.HOLD and "demand_not_read" in held_for(decision) and tool.calls == []


def test_a_line_that_is_earlier_than_the_read_is_not_a_later_line(tmp_path):
    ctx = demand_ctx(tmp_path)
    append_line(ctx, (DEC_2026 - 3 * HOUR).isoformat())  # before the read in the file: it says nothing about the read
    logged_read(ctx, days=28)
    assert_ran(*propose(ctx))


def test_an_approval_is_checked_again_with_the_same_rule(tmp_path):
    clock = Clock()
    ctx = demand_required(tmp_path, item(abc="A", cost=10.0, level=10), clock=clock, hold_hours=48, approval_hours=48)
    assert read_demand(ctx)[0].allowed
    held, _ = helpers.propose(ctx, 21)
    assert held_for(held) == ["a_item_raise"]
    approve(ctx.settings, ctx.holds, ctx.audit, held.hold_id, APPROVERS[0], clock())
    append_line(ctx, (DEC_2026 - HOUR).isoformat())  # written after the read, with a time an hour before it
    clock.now = DEC_2026 + HOUR
    tool = FakeTool()
    decision, _ = run_approved(MAPPING, held.hold_id, "propose_policy_change", args(21), tool, ctx)
    assert decision.outcome is Outcome.BLOCK and "demand_not_read" in decision.reason and tool.calls == []


def test_clock_tolerance_is_five_minutes():
    assert CLOCK_TOLERANCE == timedelta(minutes=5)
