"""Day 09: a clock that stepped back or ran ahead cannot lose an outside read or lengthen an approval.

The audit log carries its own mark of the latest time it has seen, so even a data read or a refusal written with the
clock behind keeps it. confirm-clock then clears up what the clock stamped later than the confirmed time.
"""
from __future__ import annotations

import sqlite3
from unittest import mock

import pytest

from guard import memory
from guard.approvals import approve
from guard.audit import AuditError
from guard.approved import run_approved
from guard.clock_confirm import confirm_clock
from guard.guard import Outcome
from guard.change_record import RecordError
from guard.holds import HoldError
from guard.read_record import ReadRecordError, from_real, to_real
from guard.reviews import add_table, open_at, open_review, read_reviews
from guard.tests import test_memory as memory_tests
from guard.tests.helpers import APPROVERS, DEC_2026, MAPPING, SITE, SKU, Clock, FakeTool, args, audit_lines, context, item
from guard.tests.test_outside_read import HOUR, assert_held, assert_ran, ctx_of, propose, read
from guard.tests.test_read_record import (
    MINUTE, READER, ROSTER, assert_clock_blocked, commits_fail, demand, hold_status, latest_seen, must_wait,
    query, sql, table_rows,
)

DAY = 24 * HOUR


def confirm(ctx):
    return confirm_clock(ctx.record.path, ctx.audit, client=ctx.settings.client, person=APPROVERS[0], now=ctx.clock)


def cleanup_lines(ctx):
    return [line for line in audit_lines(ctx) if line["event"] == "clock_cleanup"]


# --- The log keeps the latest time seen ---------------------------------------------------------------------------------


@pytest.mark.parametrize("first", ["refused read", "data read"])
def test_a_read_made_after_the_clock_stepped_back_is_not_lost_until_a_person_confirms(tmp_path, first):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock)
    assert_ran(*propose(ctx, sku="SKU2"))
    clock.now = DEC_2026 + 2 * DAY
    demand(ctx, "SKU3")  # an ordinary data read: only the log knows this time
    clock.now = DEC_2026 + DAY  # the clock steps back a day
    if first == "refused read":
        assert read(ctx, mapping=READER)[0].outcome is Outcome.BLOCK
    else:
        assert demand(ctx, "SKU3")[0].allowed
    decision, text = read(ctx, mapping=READER)  # nobody confirmed the clock
    assert_clock_blocked(decision)
    assert text is None and table_rows(ctx) == []


def test_an_approval_that_ran_out_does_not_run_while_the_clock_is_behind(tmp_path):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock)
    read(ctx)
    held, _ = propose(ctx)
    approve(ctx.settings, ctx.holds, ctx.audit, held.hold_id, APPROVERS[0], clock)
    clock.now = DEC_2026 + 30 * HOUR  # the approval ran out six hours ago
    demand(ctx, "SKU3")
    clock.now = DEC_2026 + HOUR
    tool = FakeTool()
    for _ in range(2):  # the runner simply tries again
        run_approved(MAPPING, held.hold_id, "propose_policy_change", args(101), tool, ctx)
    assert tool.calls == [] and hold_status(ctx) == "approved"


def test_every_line_carries_the_latest_time_seen_and_only_a_confirm_lowers_it(tmp_path):
    clock = Clock(DEC_2026 + HOUR)
    ctx = ctx_of(tmp_path, clock)
    assert_ran(*propose(ctx))
    clock.now = DEC_2026
    demand(ctx)
    assert_clock_blocked(*propose(ctx, sku="SKU2"))
    assert {line["latest_seen"] for line in audit_lines(ctx)} == {(DEC_2026 + HOUR).isoformat()}
    assert confirm(ctx)
    assert audit_lines(ctx)[-1]["latest_seen"] == DEC_2026.isoformat()


def test_a_caller_cannot_set_the_latest_time_seen_of_its_line(tmp_path):
    ctx = ctx_of(tmp_path)
    ctx.audit.write({"at": DEC_2026.isoformat(), "event": "decision", "latest_seen": "2999-01-01T00:00:00+00:00"})
    assert audit_lines(ctx)[-1]["latest_seen"] == DEC_2026.isoformat()
    assert ctx.audit.newest_time() == DEC_2026


# --- What the clock stamped while it ran ahead, after a confirm ---------------------------------------------------------


def test_a_note_saved_while_the_clock_ran_ahead_is_marked_after_the_confirm(tmp_path):
    world = memory_tests.World(tmp_path)
    ctx, clock = world.ctx, world.ctx.clock
    start = clock.now
    world.outside()
    clock.now = start + 3 * DAY
    assert world.save().allowed
    clock.now = start + HOUR
    assert confirm(ctx)
    [(digest,)] = query(ctx, "SELECT hash FROM note_records")
    [line] = cleanup_lines(ctx)
    assert line["measures"] == {"kind": "notes marked", "count": 1, "ids": [digest]} and line["person"] == APPROVERS[0]
    clock.now = start + 26 * HOUR  # the direct read is out of the window
    assert world.read()[0].allowed
    memory_tests.assert_held_for(world, "(unknown document), through a saved note")


@pytest.mark.real_reviews
def test_a_review_opened_while_the_clock_ran_ahead_is_never_open_after_the_confirm(tmp_path):
    clock = Clock(DEC_2026 + 3 * DAY)
    ctx = context(tmp_path, item(), clock=clock)
    add_table(ctx.record.path)
    opened = open_review(ctx.record.path, ctx.audit, ROSTER, client="test-client", team=MAPPING.team,
                         pairs=[(SKU, SITE)], hours=2, person=APPROVERS[0], now=clock)
    clock.now = DEC_2026
    assert confirm(ctx)
    [review] = query(ctx, "SELECT closed_at, closed_by FROM reviews")
    assert review == (opened.opened_at.isoformat(), APPROVERS[0])
    with sqlite3.connect(ctx.record.path) as conn:
        [closed] = read_reviews(conn, "test-client")
    assert not any(open_at([closed], MAPPING.team, DEC_2026 + 3 * DAY + step * MINUTE) for step in range(-5, 150))
    assert cleanup_lines(ctx)[0]["measures"] == {"kind": "reviews closed", "count": 1, "ids": [1]}
    clock.now = DEC_2026 + 3 * DAY + HOUR
    must_wait(*propose(ctx))


@pytest.mark.real_reviews
def test_a_review_closed_while_the_clock_ran_ahead_ends_at_the_confirmed_time(tmp_path):
    clock = Clock(DEC_2026 - HOUR)
    ctx = context(tmp_path, item(), clock=clock)
    add_table(ctx.record.path)
    sql(ctx, "INSERT INTO reviews (client, team, pairs, opened_at, expires_at, opened_by, closed_at, closed_by) VALUES "
             f"('test-client', '{MAPPING.team}', '[[\"{SKU}\", \"{SITE}\"]]', '{(DEC_2026 - HOUR).isoformat()}', "
             f"'{(DEC_2026 + HOUR).isoformat()}', 'a', '{(DEC_2026 + 2 * HOUR).isoformat()}', 'a')")
    sql(ctx, f"UPDATE guard_clock SET latest_seen = {to_real(DEC_2026 + 2 * HOUR)!r}")
    clock.now = DEC_2026
    assert confirm(ctx)
    assert query(ctx, "SELECT closed_at, closed_by FROM reviews") == [(DEC_2026.isoformat(), APPROVERS[0])]


@pytest.mark.real_reviews
def test_the_confirm_closes_the_clients_reviews_and_leaves_another_clients_reviews_as_they_were(tmp_path):
    clock = Clock(DEC_2026 - HOUR)
    ctx = context(tmp_path, item(), clock=clock)
    add_table(ctx.record.path)
    columns = "client, team, pairs, opened_at, expires_at, opened_by, closed_at, closed_by"
    pairs = f'[["{SKU}", "{SITE}"]]'
    sql(ctx, f"INSERT INTO reviews ({columns}) VALUES "  # one opened later than the confirmed time, one only closed later
             f"('test-client', '{MAPPING.team}', '{pairs}', '{(DEC_2026 + HOUR).isoformat()}', "
             f"'{(DEC_2026 + 3 * HOUR).isoformat()}', 'a', NULL, NULL), "
             f"('test-client', '{MAPPING.team}', '{pairs}', '{(DEC_2026 - HOUR).isoformat()}', "
             f"'{(DEC_2026 + HOUR).isoformat()}', 'a', '{(DEC_2026 + 2 * HOUR).isoformat()}', 'a')")
    sql(ctx, f"INSERT INTO reviews ({columns}) SELECT 'other-client', {columns.removeprefix('client, ')} FROM reviews")
    sql(ctx, f"UPDATE guard_clock SET latest_seen = {to_real(DEC_2026 + 2 * HOUR)!r}")
    theirs = query(ctx, "SELECT * FROM reviews WHERE client = 'other-client' ORDER BY id")
    assert len(theirs) == 2
    clock.now = DEC_2026
    assert confirm(ctx)
    assert query(ctx, "SELECT * FROM reviews WHERE client = 'other-client' ORDER BY id") == theirs
    assert query(ctx, "SELECT id, closed_at, closed_by FROM reviews WHERE client = 'test-client' ORDER BY id") == [
        (1, (DEC_2026 + HOUR).isoformat(), APPROVERS[0]), (2, DEC_2026.isoformat(), APPROVERS[0])]
    [line] = cleanup_lines(ctx)
    assert line["measures"] == {"kind": "reviews closed", "count": 2, "ids": [1, 2]}


def test_an_approval_given_while_the_clock_ran_ahead_is_cancelled_by_the_confirm(tmp_path):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock)
    read(ctx)
    held, _ = propose(ctx)
    clock.now = DEC_2026 + 23 * HOUR
    approve(ctx.settings, ctx.holds, ctx.audit, held.hold_id, APPROVERS[0], clock)
    clock.now = DEC_2026
    assert confirm(ctx)
    assert hold_status(ctx) == "cancelled"
    [line] = cleanup_lines(ctx)
    assert line["measures"] == {"kind": "holds cancelled", "count": 1, "ids": [held.hold_id]}
    clock.now = DEC_2026 + 46 * HOUR
    tool = FakeTool()
    run_approved(MAPPING, held.hold_id, "propose_policy_change", args(101), tool, ctx)
    assert tool.calls == []


def test_the_confirm_cancels_holds_made_ahead_and_leaves_the_rest(tmp_path):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock)
    read(ctx)
    before, _ = propose(ctx, sku="SKU1")  # pending, made at the confirmed time
    clock.now = DEC_2026 + HOUR
    ahead, _ = propose(ctx, sku="SKU2")  # pending, made ahead
    running, _ = propose(ctx, sku="SKU3")  # approved ahead, then claimed
    approve(ctx.settings, ctx.holds, ctx.audit, running.hold_id, APPROVERS[0], clock)
    sql(ctx, f"UPDATE holds SET status = 'running' WHERE id = {running.hold_id}")
    clock.now = DEC_2026
    assert confirm(ctx)
    assert [hold_status(ctx, hold.hold_id) for hold in (before, ahead, running)] == ["pending", "cancelled", "running"]
    assert APPROVERS[0] in query(ctx, f"SELECT closed_reason FROM holds WHERE id = {ahead.hold_id}")[0][0]


def test_the_confirm_clears_up_the_clients_rows_and_leaves_another_clients_rows_as_they_were(tmp_path):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock)
    clock.now = DEC_2026 + HOUR
    read(ctx)
    pending, _ = propose(ctx, sku="SKU1")
    approved, _ = propose(ctx, sku="SKU2")
    approve(ctx.settings, ctx.holds, ctx.audit, approved.hold_id, APPROVERS[0], clock)
    ahead = (DEC_2026 + HOUR).isoformat()
    sql(ctx, memory.SCHEMA, f"INSERT INTO note_records VALUES ('mine', 'test-client', 'team', 'SKU1', 'SITE1', 'supplier', "
        f"'{ahead}', 0, '[]')")
    sql(ctx,  # the same rows, as another client's, with only the client and the unique keys changed
        "INSERT INTO holds SELECT id + 100, fingerprint || '-other', 'other-client', agent, tool, args, effect, action,"
        " params, resolved, labels, value_moved, status, created_at, expires_at, person, decided_at, decision_note,"
        " closed_at, closed_reason, change_id, trace_id FROM holds",
        "INSERT INTO note_records SELECT 'theirs', 'other-client', team, sku, site, kind, saved_at, marked, documents"
        " FROM note_records",
        "INSERT INTO outside_reads SELECT id + 100, 'other-client', agent, team, document_id, through_note, read_at"
        " FROM outside_reads")
    tables = {"holds": "id > 100", "note_records": "client = 'other-client'", "outside_reads": "id > 100"}
    theirs = {name: query(ctx, f"SELECT * FROM {name} WHERE {where} ORDER BY 1") for name, where in tables.items()}
    assert all(len(rows) >= 1 for rows in theirs.values()) and len(theirs["holds"]) == 2
    clock.now = DEC_2026
    assert confirm(ctx)
    assert {name: query(ctx, f"SELECT * FROM {name} WHERE {where} ORDER BY 1") for name, where in tables.items()} == theirs
    assert [hold_status(ctx, hold.hold_id) for hold in (pending, approved)] == ["cancelled", "cancelled"]
    assert query(ctx, "SELECT marked FROM note_records WHERE hash = 'mine'") == [(1,)]
    assert {from_real(value) for (value,) in query(ctx, "SELECT read_at FROM outside_reads WHERE id < 100")} == {DEC_2026}
    measures = {line["measures"]["kind"]: line["measures"] for line in cleanup_lines(ctx)}
    assert measures["holds cancelled"]["ids"] == [pending.hold_id, approved.hold_id]
    assert measures["notes marked"]["ids"] == ["mine"] and measures["outside reads moved back"]["ids"] == [1]
    assert all(line["measures"]["count"] == len(line["measures"]["ids"]) for line in cleanup_lines(ctx))


def test_an_outside_read_stamped_ahead_holds_for_24_hours_from_the_confirm(tmp_path):
    clock = Clock(DEC_2026 + 300 * DAY)
    ctx = ctx_of(tmp_path, clock)
    read(ctx)
    clock.now = DEC_2026
    assert confirm(ctx)
    assert [from_real(value) for (value,) in query(ctx, "SELECT read_at FROM outside_reads")] == [DEC_2026]
    [line] = cleanup_lines(ctx)
    assert line["measures"] == {"kind": "outside reads moved back", "count": 1, "ids": [1]}
    clock.now = DEC_2026 + 23 * HOUR
    assert_held(*propose(ctx))
    clock.now = DEC_2026 + 26 * HOUR  # the log line of the read, stamped ahead, is out of its search by now
    assert_ran(*propose(ctx, sku="SKU2"))


@pytest.mark.parametrize(("later", "held"), [(25 * HOUR, True), (25 * HOUR + MINUTE, False), (3 * DAY, False)])
def test_an_old_log_line_stamped_ahead_holds_for_at_most_25_hours_after_the_confirm(tmp_path, later, held):
    clock = Clock(DEC_2026 + 3 * DAY)
    ctx = ctx_of(tmp_path, clock)
    read(ctx)
    clock.now = DEC_2026
    assert confirm(ctx)
    sql(ctx, "DELETE FROM outside_reads")  # only the log still has the read
    clock.now = DEC_2026 + later
    decision, tool = propose(ctx)
    assert_held(decision, tool) if held else assert_ran(decision, tool)


def test_the_confirm_writes_a_line_only_for_a_kind_that_had_something_and_the_clock_line_last(tmp_path):
    clock = Clock(DEC_2026 + HOUR)
    ctx = ctx_of(tmp_path, clock)
    read(ctx)
    clock.now = DEC_2026
    reply = confirm(ctx)
    events = [line["event"] for line in audit_lines(ctx)]
    assert events[-2:] == ["clock_cleanup", "clock_confirmed"] and events.count("clock_cleanup") == 1
    assert "outside reads moved back: 1" in reply and "reviews closed: 0" in reply and "notes marked: 0" in reply


def test_a_row_that_cannot_be_read_refuses_the_confirm_and_changes_nothing(tmp_path):
    clock = Clock(DEC_2026 + HOUR)
    ctx = ctx_of(tmp_path, clock)
    read(ctx)
    clock.now = DEC_2026 + 2 * HOUR
    read(ctx, "MAIL")
    sql(ctx, "UPDATE outside_reads SET read_at = 'noon' WHERE id = 2")
    clock.now = DEC_2026
    lines, rows = audit_lines(ctx), query(ctx, "SELECT * FROM outside_reads ORDER BY id")
    with pytest.raises(ReadRecordError, match="unreadable row"):
        confirm(ctx)
    assert audit_lines(ctx) == lines and query(ctx, "SELECT * FROM outside_reads ORDER BY id") == rows


def test_a_hold_with_a_time_that_cannot_be_read_refuses_the_confirm(tmp_path):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock)
    read(ctx)
    held, _ = propose(ctx)
    clock.now = DEC_2026 + HOUR
    approve(ctx.settings, ctx.holds, ctx.audit, held.hold_id, APPROVERS[0], clock)
    sql(ctx, "UPDATE holds SET decided_at = 'noon'")
    clock.now = DEC_2026
    lines = audit_lines(ctx)
    with pytest.raises(HoldError, match="cannot be read"):
        confirm(ctx)
    assert audit_lines(ctx) == lines and hold_status(ctx) == "approved"


def failed_confirm(tmp_path):
    """A confirm whose second transaction cannot commit: the clock is behind and only the log knew."""
    clock = Clock(DEC_2026 + HOUR)
    ctx = ctx_of(tmp_path, clock)
    assert_ran(*propose(ctx))
    sql(ctx, "UPDATE guard_clock SET latest_seen = NULL")
    clock.now = DEC_2026
    return ctx


def test_a_confirm_that_cannot_commit_says_so_in_the_log_and_the_clock_still_blocks(tmp_path):
    ctx = failed_confirm(tmp_path)
    with commits_fail(skip=1), pytest.raises(RecordError):
        confirm(ctx)
    line = audit_lines(ctx)[-1]
    assert (line["event"], line["outcome"], line["person"]) == ("not_committed", "block", APPROVERS[0])
    assert "not confirmed" in line["reason"] and "nothing was cleared up" in line["reason"]
    assert [entry["event"] for entry in audit_lines(ctx)[-2:]] == ["clock_confirmed", "not_committed"]
    assert latest_seen(ctx) == DEC_2026 + HOUR  # the first, small transaction was committed
    assert_clock_blocked(*propose(ctx, sku="SKU2"))
    assert table_rows(ctx) == []


def test_a_confirm_that_cannot_commit_and_cannot_say_so_carries_a_note(tmp_path):
    ctx = failed_confirm(tmp_path)
    write = ctx.audit.write

    def refuses_the_correction(entry, **kept):
        if entry["event"] == "not_committed":
            raise AuditError("disk full")
        write(entry, **kept)

    with mock.patch.object(ctx.audit, "write", refuses_the_correction), commits_fail(skip=1):
        with pytest.raises(RecordError) as caught:
            confirm(ctx)
    assert any("could not be written" in note and "disk full" in note for note in caught.value.__notes__)
    assert_clock_blocked(*propose(ctx, sku="SKU2"))


def test_a_confirm_that_fails_before_any_line_writes_no_correction(tmp_path):
    ctx = failed_confirm(tmp_path)
    lines = audit_lines(ctx)
    with commits_fail(), pytest.raises(RecordError):  # not even the small transaction commits
        confirm(ctx)
    assert audit_lines(ctx) == lines
