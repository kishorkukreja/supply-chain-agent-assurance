"""Adversarial review tests. Each asserts what the contract asks for, so a FAILURE is a finding."""
from dataclasses import replace
from datetime import timedelta

import pytest

from guard.approvals import approve
from guard.approved import run_approved
from guard.guard import Outcome, guarded_call
from guard.read_record import ClockError, confirm_clock
from guard.reviews import add_table, close_review, open_review
from guard.tests import test_memory as tm
from guard.tests.helpers import APPROVERS, DEC_2026, MAPPING, SITE, SKU, Clock, FakeTool, args, audit_lines, context, held_for, item
from guard.tests.test_documents import TEXT
from guard.tests.test_outside_read import HOUR, LIST, assert_held, assert_ran, ctx_of, propose, read
from guard.tests.test_read_record import (
    MINUTE, READER, ROSTER, WRITER, append_raw, cli, commits_fail, demand, hold_status, latest_seen, must_wait,
    required, sql, table_rows,
)

DAY = 24 * HOUR


def confirm(ctx):
    return confirm_clock(ctx.record.path, ctx.audit, client=ctx.settings.client, person=APPROVERS[0], now=ctx.clock)


# 1 the clock steps back; only the log knows; no person confirms
@pytest.mark.parametrize("first", ["refused read", "data read"])
def test_backdated_read_without_confirm_is_lost(tmp_path, first):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock)
    assert_ran(*propose(ctx, sku="SKU2"))            # guard_clock = T
    clock.now = DEC_2026 + 2 * DAY
    demand(ctx, "SKU3")                              # an ordinary data read: only the log knows T+2d
    clock.now = DEC_2026 + DAY                       # the clock steps back a day
    if first == "refused read":
        assert read(ctx, mapping=READER)[0].outcome is Outcome.BLOCK
    else:
        demand(ctx, "SKU3")
    decision, text = read(ctx, mapping=READER)       # nobody ran confirm-clock
    clock.now = DEC_2026 + 2 * DAY + HOUR            # clock right again, one true hour after the read
    changed, tool = propose(ctx, mapping=WRITER)
    assert not (text == TEXT and changed.outcome is Outcome.ALLOW), "outside text returned, then the change ran 1h later"


def test_expired_approval_runs_without_confirm(tmp_path):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock)
    read(ctx)
    held, _ = propose(ctx)
    approve(ctx.settings, ctx.holds, ctx.audit, held.hold_id, APPROVERS[0], clock)
    clock.now = DEC_2026 + 30 * HOUR                 # approval ran out six hours ago
    demand(ctx, "SKU3")
    clock.now = DEC_2026 + HOUR
    tool = FakeTool()
    for _ in range(2):                               # the runner simply tries again
        run_approved(MAPPING, held.hold_id, "propose_policy_change", args(101), tool, ctx)
    assert tool.calls == []


# 1b idle guard, clock wakes up behind true time but ahead of the last line
def test_read_with_clock_behind_after_idle(tmp_path):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock)
    assert_ran(*propose(ctx, sku="SKU2"))
    clock.now = DEC_2026 + DAY                       # true time T+3d
    read(ctx, mapping=READER)
    clock.now = DEC_2026 + 3 * DAY + HOUR
    must_wait(*propose(ctx, mapping=WRITER))


# 2 a note saved while the clock is ahead stays unmarked for good
def test_note_saved_while_ahead_is_unmarked_after_confirm(tmp_path):
    world = tm.World(tmp_path) if not hasattr(tm, "open_world") else None
    ctx, clock = world.ctx, world.ctx.clock
    start = clock.now
    assert read(ctx)[0].allowed
    clock.now = start + 3 * DAY
    saved = world.save()
    assert saved.allowed
    clock.now = start + HOUR
    assert confirm(ctx)
    clock.now = start + 26 * HOUR                    # the direct read is out of the window
    decision, reply = world.read()
    assert decision.allowed and reply["records"]
    assert_held(*propose(ctx))


# 3 a review opened while the clock is ahead
@pytest.mark.real_reviews
def test_review_opened_while_ahead_cannot_be_closed_and_comes_alive(tmp_path):
    clock = Clock(DEC_2026 + 3 * DAY)
    ctx = context(tmp_path, item(), clock=clock)
    add_table(ctx.record.path)
    r = open_review(ctx.record.path, ctx.audit, ROSTER, client="test-client", team=MAPPING.team, pairs=[(SKU, SITE)],
                    hours=2, person=APPROVERS[0], now=clock)
    clock.now = DEC_2026
    assert confirm(ctx)
    try:
        close_review(ctx.record.path, ctx.audit, client="test-client", review_id=r.id, person=APPROVERS[0], now=clock)
    except Exception as err:
        print("close refused:", err)
    clock.now = DEC_2026 + 3 * DAY + HOUR            # three true days later the finished review is open
    must_wait(*propose(ctx))


def test_approval_given_while_ahead_lasts_longer(tmp_path):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock)
    read(ctx)
    held, _ = propose(ctx)
    clock.now = DEC_2026 + 23 * HOUR
    approve(ctx.settings, ctx.holds, ctx.audit, held.hold_id, APPROVERS[0], clock)
    clock.now = DEC_2026
    assert confirm(ctx)
    clock.now = DEC_2026 + 46 * HOUR
    tool = FakeTool()
    run_approved(MAPPING, held.hold_id, "propose_policy_change", args(101), tool, ctx)
    assert tool.calls == []


# 4 honest use
def test_read_stamped_ahead_holds_far_longer_than_24h(tmp_path):
    clock = Clock(DEC_2026 + 300 * DAY)
    ctx = ctx_of(tmp_path, clock)
    read(ctx)
    clock.now = DEC_2026
    assert confirm(ctx)
    clock.now = DEC_2026 + 3 * DAY
    assert_ran(*propose(ctx))


def test_demand_read_with_two_minutes_drift_counts(tmp_path):
    clock = Clock(DEC_2026 + 2 * MINUTE)
    ctx = required(tmp_path, clock)
    demand(ctx)
    clock.now = DEC_2026 + MINUTE
    assert_ran(*propose(ctx, mapping=WRITER))


@pytest.mark.parametrize("broken", ["DROP TABLE outside_reads", "DROP TABLE guard_clock", "DELETE FROM guard_clock"])
def test_named_command_adds_a_missing_table(tmp_path, cli, broken):
    ctx = ctx_of(tmp_path)
    sql(ctx, broken)
    decision, _ = propose(ctx)
    assert "a missing one is added with" in decision.reason
    code, _, err = cli(ctx, tmp_path, "add-read-record")
    assert code == 0, err


def test_confirm_whose_commit_fails_is_taken_back_in_the_log(tmp_path):
    clock = Clock(DEC_2026 + HOUR)
    ctx = ctx_of(tmp_path, clock)
    assert_ran(*propose(ctx))
    clock.now = DEC_2026
    with commits_fail(), pytest.raises(Exception):
        confirm(ctx)
    assert latest_seen(ctx) == DEC_2026 + HOUR
    assert audit_lines(ctx)[-1]["event"] != "clock_confirmed", audit_lines(ctx)[-1]["reason"]


# 5 log as the only source (tables added again), search ended by a back-dated line
def test_upgrade_log_read_hidden_by_backdated_line(tmp_path, cli):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock)
    read(ctx, mapping=READER)
    sql(ctx, "DROP TABLE outside_reads", "DROP TABLE guard_clock", "DELETE FROM meta WHERE key='read_record_schema_version'")
    assert cli(ctx, tmp_path, "add-read-record")[0] == 0
    clock.now = DEC_2026 - 26 * HOUR
    demand(ctx, "SKU2")
    clock.now = DEC_2026 + HOUR
    must_wait(*propose(ctx, mapping=WRITER))


def test_infinite_read_time_is_not_skipped(tmp_path):
    ctx = ctx_of(tmp_path)
    read(ctx)
    ctx.audit.path.write_bytes(b"")
    sql(ctx, "UPDATE outside_reads SET read_at = -9e999")
    must_wait(*propose(ctx))


def test_person_can_record_what_happened_with_clock_behind(tmp_path):
    from guard.approvals import resolve_change
    clock = Clock(DEC_2026 + HOUR)
    ctx = ctx_of(tmp_path, clock)
    with pytest.raises(OSError):
        propose(ctx, tool=FakeTool(OSError("x")))
    clock.now = DEC_2026
    assert resolve_change(ctx.settings, ctx.holds, ctx.audit, 1, APPROVERS[0], True, "seen", clock) == "applied"


# --- expected to hold
def test_repeated_block_with_table_ahead_never_self_heals(tmp_path):
    clock = Clock(DEC_2026 + HOUR)
    ctx = ctx_of(tmp_path, clock)
    assert_ran(*propose(ctx))
    clock.now = DEC_2026
    for _ in range(3):
        assert read(ctx)[0].outcome is Outcome.BLOCK
        demand(ctx)
    assert table_rows(ctx) == []


def test_nul_tail_and_no_newline_after_read(tmp_path):
    ctx = required(tmp_path)
    read(ctx, mapping=READER)
    append_raw(ctx, b"\x00" * 5000)
    demand(ctx)
    assert_held(*propose(ctx, mapping=WRITER))


def test_parallel_reads_and_changes(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    ctx = ctx_of(tmp_path)
    log = []
    def r(_):
        return read(ctx, mapping=READER)[0].allowed
    def c(n):
        d, t = propose(ctx, sku=f"SKU{n}", mapping=WRITER)
        return d.outcome
    with ThreadPoolExecutor(4) as pool:
        reads = [pool.submit(r, i) for i in range(12)]
        changes = [pool.submit(c, n) for n in range(1, 8)]
        assert all(f.result(60) for f in reads)
        assert all(f.result(60) in (Outcome.ALLOW, Outcome.HOLD) for f in changes)
    lines = [l for l in audit_lines(ctx) if l["event"] == "decision"]
    first = next(i for i, l in enumerate(lines) if l["action"] == "ReadDocument")
    assert all(l["outcome"] == "hold" for l in lines[first:] if l["action"] == "ChangeSafetyStock")
    assert len(table_rows(ctx)) == 12
