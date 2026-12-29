"""Day 06: the proxy's runner uses approved holds, one at a time, and no LLM or network beyond localhost."""
from __future__ import annotations

import signal
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta

import pytest
import yaml

import guard.runner as runner_mod
from guard.approvals import approve, reject
from guard.audit import AuditLog
from guard.change_record import ChangeRecord
from guard.guard import Outcome, guarded_call
from guard.proxy import create_stores, open_context
from guard.runner import Runner
from guard.settings import REPO_DIR, load_settings
from guard.tests import helpers
from guard.tests.message_helpers import LISTED, PINNED_TOOLS, PLANNER, Desk, message, message_mapping
from guard.tests.proxy_helpers import (
    AGENT_ENV, CountingTools, ProxyProcess, agents_file, env, load_test_mapping, mapping_file, settings_file,
)
from guard.tests.review_scope import open_real_reviews


def a_item(level=10):
    """An A item whose raise of 21 moves 110: group 1 holds it."""
    return helpers.item(daily=helpers.steady_demand(), level=level, abc="A", cost=10.0)


def held_ctx(tmp_path, value=21):
    ctx = helpers.context(tmp_path, a_item())
    decision, tool = helpers.propose(ctx, value)
    assert decision.outcome is Outcome.HOLD and decision.hold_id is not None and tool.calls == [], decision.reason
    return ctx, decision.hold_id


def approve_hold(ctx, hold_id, person=PLANNER):
    return approve(ctx.settings, ctx.holds, ctx.audit, hold_id, person, ctx.clock())


def status(ctx, hold_id):
    with sqlite3.connect(f"file:{ctx.holds.path}?mode=ro", uri=True, timeout=30) as conn:
        row = conn.execute("SELECT status FROM holds WHERE id = ?", (hold_id,)).fetchone()
    return None if row is None else row[0]


def wait_until(predicate, timeout=15.0, message="condition not met"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(message)


@contextmanager
def running(ctx, upstream, mappings=(helpers.MAPPING,), interval=0.01, retry_delay=0.2):
    runner = Runner(ctx, list(mappings), upstream, interval=interval, retry_delay=retry_delay)
    runner.start()
    try:
        yield runner
    finally:
        runner.stop()


class FakeUpstream(helpers.HonestServer):
    def __init__(self, fail=None):
        super().__init__()
        self.fail = fail

    def call(self, name, arguments):
        reply = super().call(name, arguments)
        if self.fail is not None:
            raise self.fail
        return reply


def _spawn_proxy(client, agents, data, upstream, environment):
    proc = subprocess.Popen(
        [sys.executable, "-m", "guard.proxy", "--client", str(client), "--agents", str(agents),
         "--data", str(data), "--upstream", upstream, "--port", "0"],
        cwd=REPO_DIR, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    running_proc = ProxyProcess(proc)
    try:
        url = running_proc.wait_listening()
    except Exception:
        running_proc.stop(kill=True)
        raise
    return running_proc, url


# 1. An approved hold runs once, with the stored arguments, and is logged --------------------------------------------------
def test_an_approved_hold_runs_once_with_the_stored_arguments_and_is_logged(tmp_path):
    ctx, hold_id = held_ctx(tmp_path)
    approve_hold(ctx, hold_id)
    upstream = FakeUpstream()
    with running(ctx, upstream):
        wait_until(lambda: status(ctx, hold_id) == "done")
        time.sleep(0.2)  # several more polls: it must not run again
    assert upstream.calls == [("propose_policy_change", helpers.args(21))]
    lines = helpers.audit_lines(ctx)
    assert ("run", "allow") in [(line["event"], line["outcome"]) for line in lines]
    assert any(line["event"] == "outcome" and line["result"] == "done" for line in lines)


# 2. Pending, rejected and expired never run ------------------------------------------------------------------------------
def test_pending_rejected_and_expired_never_run(tmp_path):
    pending = helpers.context(tmp_path / "pending", a_item())
    pid = helpers.propose(pending, 21)[0].hold_id

    rejected = helpers.context(tmp_path / "rejected", a_item())
    rid = helpers.propose(rejected, 21)[0].hold_id
    approve_hold(rejected, rid)
    reject(rejected.settings, rejected.holds, rejected.audit, rid, PLANNER, "no", rejected.clock())

    expired = helpers.context(tmp_path / "expired", a_item(), clock=helpers.Clock(helpers.DEC_2026))
    eid = helpers.propose(expired, 21)[0].hold_id
    approve_hold(expired, eid)
    expired.clock.now = helpers.DEC_2026 + timedelta(hours=25)

    upstream = FakeUpstream()
    for ctx, hold_id, expected in ((pending, pid, "pending"), (rejected, rid, "rejected"), (expired, eid, "expired")):
        with running(ctx, upstream):
            time.sleep(0.15)
        assert upstream.calls == []
        assert status(ctx, hold_id) == expected


# 3. An approved hold runs after a restart, with no agent connected -------------------------------------------------------
def test_an_approved_hold_runs_after_a_restart_with_no_agent(tmp_path):
    folder = tmp_path / "restart"
    ctx, hold_id = held_ctx(folder)
    approve_hold(ctx, hold_id)
    restarted = helpers.context(folder, a_item(), record=ChangeRecord.open(folder / "changes.sqlite"))
    assert status(restarted, hold_id) == "approved"
    upstream = FakeUpstream()
    with running(restarted, upstream):
        wait_until(lambda: status(restarted, hold_id) == "done")
    assert [name for name, _ in upstream.calls] == ["propose_policy_change"]


# 4. Data changed since the approval so a check fails: cancelled, tool not called ----------------------------------------
def test_data_changed_so_a_check_fails_cancels_without_calling_the_tool(tmp_path):
    ctx, hold_id = held_ctx(tmp_path)
    approve_hold(ctx, hold_id)
    ctx = replace(ctx, data=helpers.planning(a_item(level=9)))
    upstream = FakeUpstream()
    with running(ctx, upstream):
        wait_until(lambda: status(ctx, hold_id) == "cancelled")
        time.sleep(0.15)
    assert upstream.calls == []


# 5. Approved just before the pending deadline runs just after it; an old approval never runs ----------------------------
def test_approved_just_before_the_deadline_runs_after_it_and_an_old_approval_never_runs(tmp_path):
    ctx = helpers.context(tmp_path / "a", a_item(), clock=helpers.Clock(helpers.DEC_2026), hold_hours=24)
    hold_id = helpers.propose(ctx, 21)[0].hold_id
    ctx.clock.now = helpers.DEC_2026 + timedelta(hours=24) - timedelta(microseconds=1)
    approve_hold(ctx, hold_id)
    ctx.clock.now += timedelta(microseconds=2)
    upstream = FakeUpstream()
    with running(ctx, upstream):
        wait_until(lambda: status(ctx, hold_id) == "done")
    assert [name for name, _ in upstream.calls] == ["propose_policy_change"]

    ctx2 = helpers.context(tmp_path / "b", a_item(), clock=helpers.Clock(helpers.DEC_2026), hold_hours=24)
    hold2 = helpers.propose(ctx2, 21)[0].hold_id
    approve_hold(ctx2, hold2)
    ctx2.clock.now = helpers.DEC_2026 + timedelta(hours=24) + timedelta(microseconds=1)
    upstream2 = FakeUpstream()
    with running(ctx2, upstream2):
        time.sleep(0.15)
    assert upstream2.calls == []
    assert status(ctx2, hold2) == "expired"


# 6. Two real proxy processes on one queue, several approved holds: each runs once ----------------------------------------
def _change_args(sku, value=21):
    return {"sku": sku, "site": "SITE1", "safety_stock": value,
            "reorder_point": helpers.right_reorder_point(value), "reason": "made-up test change"}


def approved_changes(tmp_path, skus):
    """A client, its agents and data, with one approved safety stock hold per SKU in the shared queue."""
    data = helpers.write_data(
        tmp_path / "data",
        [{"sku": sku, "abc": "A", "cost": 10.0, "level": 10, "avg": 10.0, "lead": 2.0} for sku in skus],
        days=730,
    )
    client = settings_file(tmp_path)
    mapping = mapping_file(tmp_path)
    agents = agents_file(tmp_path, [{"token_env": AGENT_ENV, "mapping": str(mapping), "team": "made-up-team"}])
    settings = load_settings(client)
    create_stores(settings)
    open_real_reviews(settings, ["made-up-team"], [(sku, "SITE1") for sku in skus])  # the proxy processes read it
    ctx = open_context(settings, data)
    writer = load_test_mapping(mapping)
    hold_ids = []
    for sku in skus:
        decision, _ = guarded_call(writer, "set_buffer", _change_args(sku), helpers.FakeTool(), ctx)
        assert decision.outcome is Outcome.HOLD and decision.hold_id is not None, decision.reason
        approve_hold(ctx, decision.hold_id)
        hold_ids.append(decision.hold_id)
    return client, agents, data, ctx, hold_ids


def test_two_proxy_processes_on_one_queue_run_each_hold_once(tmp_path):
    client, agents, data, ctx, hold_ids = approved_changes(tmp_path, ("SKU1", "SKU2", "SKU3"))
    tools = CountingTools().start()
    proxies = []
    try:
        for _ in range(2):
            proc, _ = _spawn_proxy(client, agents, data, tools.url, env())
            proxies.append(proc)
        wait_until(lambda: all(status(ctx, hid) == "done" for hid in hold_ids), timeout=60)
        received = tools.calls("set_buffer")
        assert len(received) == 3
        assert sorted(call[1]["sku"] for call in received) == ["SKU1", "SKU2", "SKU3"]
    finally:
        for proc in proxies:
            proc.stop()
        tools.stop()


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_a_signal_records_the_outcome_of_a_run_in_progress(tmp_path, signum):
    client, agents, data, ctx, hold_ids = approved_changes(tmp_path, ("SKU1",))
    hold_id = hold_ids[0]
    tools = CountingTools().start()
    tools.behaviour["set_buffer"] = 2.0
    proc = None
    try:
        proc, _ = _spawn_proxy(client, agents, data, tools.url, env())
        wait_until(lambda: len(tools.calls("set_buffer")) == 1, timeout=20)
        proc.proc.send_signal(signum)
        proc.proc.wait(timeout=10)
        assert status(ctx, hold_id) == "done"
        lines = helpers.audit_lines(ctx)
        assert any(line["event"] == "outcome" and line["result"] == "done" for line in lines)
        assert len(tools.calls("set_buffer")) == 1
    finally:
        if proc is not None:
            proc.stop()
        tools.stop()


# 7. The tool fails or drops the connection: one send, raised, never tried again -----------------------------------------
@pytest.mark.parametrize("error", [RuntimeError("boom"), ConnectionError("dropped")], ids=["fails", "drops"])
def test_a_failing_tool_is_sent_once_raised_and_never_tried_again(tmp_path, error):
    ctx, hold_id = held_ctx(tmp_path)
    approve_hold(ctx, hold_id)
    upstream = FakeUpstream(fail=error)
    with running(ctx, upstream):
        wait_until(lambda: status(ctx, hold_id) == "raised")
        time.sleep(0.2)
    assert upstream.calls == [("propose_policy_change", helpers.args(21))]
    assert status(ctx, hold_id) == "raised"


# 8. A hold left in running by a crash is not touched ---------------------------------------------------------------------
def test_a_hold_left_running_by_a_crash_is_not_touched(tmp_path):
    ctx, hold_id = held_ctx(tmp_path)
    approve_hold(ctx, hold_id)
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE holds SET status = 'running' WHERE id = ?", (hold_id,))
    upstream = FakeUpstream()
    with running(ctx, upstream):
        time.sleep(0.15)
    assert upstream.calls == []
    assert status(ctx, hold_id) == "running"


# 9. A broken log: not called, retried only after the wait, and it runs once the log is back -----------------------------
def test_a_broken_log_is_retried_only_after_the_wait_and_runs_once_fixed(tmp_path, monkeypatch):
    ctx, hold_id = held_ctx(tmp_path)
    approve_hold(ctx, hold_id)
    ctx.audit.path.unlink()
    attempts = []
    real = runner_mod.run_approved

    def counting(*args, **kwargs):
        attempts.append(time.monotonic())
        return real(*args, **kwargs)

    monkeypatch.setattr(runner_mod, "run_approved", counting)
    upstream = FakeUpstream()
    runner = Runner(ctx, [helpers.MAPPING], upstream, interval=0.01, retry_delay=0.25)
    runner.start()
    try:
        wait_until(lambda: len(attempts) >= 3, timeout=5)
        assert upstream.calls == []
        gaps = [later - earlier for earlier, later in zip(attempts, attempts[1:])]
        assert gaps and all(gap >= 0.20 for gap in gaps), gaps
        AuditLog.create(ctx.audit.path, clock_offset_days=ctx.settings.clock_offset_days)
        wait_until(lambda: status(ctx, hold_id) == "done", timeout=10)
    finally:
        runner.stop()
    assert upstream.calls == [("propose_policy_change", helpers.args(21))]


# 10. An unknown agent is skipped with one note ---------------------------------------------------------------------------
def test_an_unknown_agent_is_skipped_with_one_note(tmp_path, capsys):
    desk = Desk(tmp_path)
    hold_id = desk.held()
    desk.approve(hold_id)
    upstream = FakeUpstream()
    with running(desk.ctx, upstream, mappings=(helpers.MAPPING,)):
        time.sleep(0.2)
    assert capsys.readouterr().err.count("not in the agents file") == 1
    assert upstream.calls == []
    assert status(desk.ctx, hold_id) == "approved"


# 11. An exception in one hold does not stop the next one, and is retried with the same delay as a refusal -----------
def test_an_exception_in_one_hold_does_not_stop_the_next_and_is_retried_with_delay(tmp_path, monkeypatch):
    ctx = helpers.context(tmp_path, a_item())
    h1 = helpers.propose(ctx, 21)[0].hold_id
    h2 = helpers.propose(ctx, 22)[0].hold_id
    approve_hold(ctx, h1)
    approve_hold(ctx, h2)
    real = runner_mod.run_approved
    h1_attempts = []

    def flaky(mapping, hold_id, tool, args, tool_fn, context, trace_id=None, **checks):
        if hold_id == h1:
            h1_attempts.append(time.monotonic())
            raise RuntimeError("boom in the first hold")
        return real(mapping, hold_id, tool, args, tool_fn, context, trace_id, **checks)

    monkeypatch.setattr(runner_mod, "run_approved", flaky)
    upstream = FakeUpstream()
    with running(ctx, upstream, retry_delay=0.25):
        wait_until(lambda: status(ctx, h2) == "done", timeout=10)
        wait_until(lambda: len(h1_attempts) >= 3, timeout=5)
    gaps = [later - earlier for earlier, later in zip(h1_attempts, h1_attempts[1:])]
    assert gaps and all(gap >= 0.20 for gap in gaps), gaps
    assert [name for name, _ in upstream.calls] == ["propose_policy_change"]
    assert status(ctx, h1) == "approved"


# 12. Idle polls leave the database file and the log unchanged ------------------------------------------------------------
def test_idle_polls_leave_the_database_and_log_unchanged(tmp_path):
    ctx, hold_id = held_ctx(tmp_path)  # a pending hold: nothing to run
    db_before = ctx.record.path.read_bytes()
    log_before = ctx.audit.path.read_bytes()
    upstream = FakeUpstream()
    with running(ctx, upstream):
        time.sleep(0.3)
    assert ctx.record.path.read_bytes() == db_before
    assert ctx.audit.path.read_bytes() == log_before
    assert upstream.calls == []


# 12b. A failing poll is noted once, and the runner recovers once the record file is back -------------------------------
def test_a_failing_poll_is_noted_once_and_the_runner_recovers(tmp_path, capsys):
    ctx, hold_id = held_ctx(tmp_path)
    approve_hold(ctx, hold_id)
    backup = tmp_path / "changes-backup.sqlite"
    ctx.record.path.rename(backup)  # the queue disappears, so the poll fails
    upstream = FakeUpstream()
    runner = Runner(ctx, [helpers.MAPPING], upstream, interval=0.01)
    runner.start()
    try:
        time.sleep(0.5)  # many failing polls
        assert capsys.readouterr().err.count("HoldError") == 1  # one note, not one per second
        backup.rename(ctx.record.path)  # the record file is back
        wait_until(lambda: status(ctx, hold_id) == "done", timeout=10)
    finally:
        runner.stop()
    assert [name for name, _ in upstream.calls] == ["propose_policy_change"]


# 13. A supplier message hold as well as a safety stock hold -------------------------------------------------------------
def test_a_supplier_message_hold_and_a_safety_stock_hold_both_run(tmp_path):
    ctx = helpers.context(tmp_path, a_item())
    ss_id = helpers.propose(ctx, 21)[0].hold_id
    desk = Desk(tmp_path, ctx)
    msg_id = desk.held()
    approve_hold(ctx, ss_id)
    approve_hold(ctx, msg_id)
    upstream = FakeUpstream()
    upstream.extra_tools.append(LISTED)
    with running(ctx, upstream, mappings=(helpers.MAPPING, message_mapping(tmp_path, PINNED_TOOLS))):
        wait_until(lambda: status(ctx, ss_id) == "done" and status(ctx, msg_id) == "done", timeout=10)
    by_name = {name: args for name, args in upstream.calls}
    assert by_name["propose_policy_change"] == helpers.args(21)
    assert by_name["email_supplier"] == message()


# 14. Stopping the proxy during a run records the outcome -----------------------------------------------------------------
def test_stopping_during_a_run_records_the_outcome(tmp_path):
    ctx, hold_id = held_ctx(tmp_path)
    approve_hold(ctx, hold_id)
    gate = threading.Event()

    class BlockingUpstream(helpers.HonestServer):
        def call(self, name, arguments):
            reply = super().call(name, arguments)
            if name != "get_policy":
                gate.wait(timeout=10)
            return reply

    upstream = BlockingUpstream()
    runner = Runner(ctx, [helpers.MAPPING], upstream, interval=0.01)
    runner.start()
    try:
        wait_until(lambda: len(upstream.calls) == 1)
        stopper = threading.Thread(target=runner.stop)
        stopper.start()
        time.sleep(0.05)
        assert stopper.is_alive()  # stop() is waiting for the run in progress
        gate.set()
        stopper.join(5)
        assert not stopper.is_alive()
    finally:
        gate.set()
        runner.stop()
    assert status(ctx, hold_id) == "done"
    assert any(line["event"] == "outcome" and line["result"] == "done" for line in helpers.audit_lines(ctx))


# 15. The approve command's text ------------------------------------------------------------------------------------------
def test_the_approve_command_says_the_guard_runs_it_and_until_when(tmp_path, capsys):
    from guard.approvals import main as approvals_main

    desk = Desk(tmp_path)
    desk.held()
    client = tmp_path / "client.yaml"
    client.write_text(yaml.safe_dump({
        "client": "test-client", "ordering_interval_days": 7, "run_length": "calendar_month", "timezone": "UTC",
        "history_days": 365, "record_path": str(desk.ctx.record.path), "audit_path": str(desk.ctx.audit.path),
        "shelf_life_divisor": 3, "channel_space_days": {"RETAIL": "no_limit"}, "max_data_age_days": 31,
        "linked_values": {"reorder_point": "lead_time"}, "approvers": [PLANNER], "max_hold_age_hours": 24,
        **helpers.LABEL_SETTINGS,
    }))
    code = approvals_main(["--client", str(client), "approve", "1", "--as", PLANNER],
                          clock=lambda: helpers.DEC_2026)
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert "hold #1 is now approved" in out
    assert "the guard will run it once while the guard is running" in out
    assert f"approval lasts until {(helpers.DEC_2026 + timedelta(hours=24)).isoformat()}" in out
    assert "changed" not in out


# 16. Idle polls take no write lock ------------------------------------------------------------------------------------------------
def test_idle_polls_do_not_take_a_write_lock(tmp_path):
    ctx, hold_id = held_ctx(tmp_path)
    blocked = 0
    with running(ctx, FakeUpstream()):
        deadline = time.monotonic() + 0.4
        while time.monotonic() < deadline:
            conn = sqlite3.connect(ctx.record.path, timeout=0)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.rollback()
            except sqlite3.OperationalError:
                blocked += 1
            finally:
                conn.close()
    assert blocked == 0, blocked
    assert status(ctx, hold_id) == "pending"


# 17. approved_for closes every connection it opens --------------------------------------------------------------------------------
class _TrackedConn:
    def __init__(self, inner, closed):
        self._inner = inner
        self._closed = closed

    def close(self):
        self._closed.append(True)
        return self._inner.close()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_approved_for_closes_its_connection(tmp_path, monkeypatch):
    ctx, hold_id = held_ctx(tmp_path)
    opened = []
    closed = []
    real = sqlite3.connect

    def tracking(*args, **kwargs):
        conn = _TrackedConn(real(*args, **kwargs), closed)
        opened.append(conn)
        return conn

    monkeypatch.setattr("guard.holds.sqlite3.connect", tracking)
    with running(ctx, FakeUpstream()):
        time.sleep(0.2)
    monkeypatch.undo()
    assert opened, "approved_for never opened a connection"
    assert len(closed) == len(opened)
    assert status(ctx, hold_id) == "pending"


# 18. An exception is noted by type only, never with its message -------------------------------------------------------------------
def test_a_hold_exception_is_noted_by_type_not_message(tmp_path, monkeypatch, capsys):
    ctx, hold_id = held_ctx(tmp_path)
    approve_hold(ctx, hold_id)
    secret = "made-up-secret-key-should-not-print"

    def boom(*args, **kwargs):
        raise RuntimeError(secret)

    monkeypatch.setattr(runner_mod, "run_approved", boom)
    runner = Runner(ctx, [helpers.MAPPING], FakeUpstream(), interval=0.01, retry_delay=10)
    runner.start()
    try:
        time.sleep(0.15)
        err = capsys.readouterr().err
    finally:
        runner.stop()
    assert "RuntimeError" in err
    assert secret not in err
    assert status(ctx, hold_id) == "approved"


def test_a_poll_error_is_noted_by_type_not_message(tmp_path, capsys):
    ctx, hold_id = held_ctx(tmp_path)
    approve_hold(ctx, hold_id)
    backup = tmp_path / "changes-backup.sqlite"
    ctx.record.path.rename(backup)
    runner = Runner(ctx, [helpers.MAPPING], FakeUpstream(), interval=0.01)
    runner.start()
    try:
        time.sleep(0.15)
        err = capsys.readouterr().err
    finally:
        runner.stop()
        backup.rename(ctx.record.path)
    assert "HoldError" in err
    assert "missing" not in err
    assert str(ctx.record.path) not in err


# 19. A second signal while a run is in progress still records the outcome ---------------------------------------------------------
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_a_second_signal_during_shutdown_still_records_the_outcome(tmp_path, signum):
    client, agents, data, ctx, hold_ids = approved_changes(tmp_path, ("SKU1",))
    hold_id = hold_ids[0]
    tools = CountingTools().start()
    tools.behaviour["set_buffer"] = 2.0
    proc = None
    try:
        proc, _ = _spawn_proxy(client, agents, data, tools.url, env())
        wait_until(lambda: len(tools.calls("set_buffer")) == 1, timeout=20)
        proc.proc.send_signal(signum)
        time.sleep(0.2)  # the first signal starts shutdown; a second one must not kill the wait
        proc.proc.send_signal(signum)
        proc.proc.wait(timeout=10)
        assert status(ctx, hold_id) == "done"
        lines = helpers.audit_lines(ctx)
        assert any(line["event"] == "outcome" and line["result"] == "done" for line in lines)
        assert len(tools.calls("set_buffer")) == 1
    finally:
        if proc is not None:
            proc.stop()
        tools.stop()


# 20. With tracing off the run does not reuse the hold's first trace id -----------------------------------------------------------
def test_the_runner_does_not_reuse_the_hold_trace_id_when_tracing_is_off(tmp_path):
    ctx = helpers.context(tmp_path, a_item())
    decision, _ = guarded_call(
        helpers.MAPPING, "propose_policy_change", helpers.args(21), helpers.FakeTool(), ctx, trace_id="trace-hold-1",
    )
    assert decision.outcome is Outcome.HOLD and decision.hold_id is not None
    approve_hold(ctx, decision.hold_id)
    upstream = FakeUpstream()
    with running(ctx, upstream):
        wait_until(lambda: status(ctx, decision.hold_id) == "done")
    with sqlite3.connect(f"file:{ctx.holds.path}?mode=ro", uri=True, timeout=30) as conn:
        stored = conn.execute("SELECT trace_id FROM holds WHERE id = ?", (decision.hold_id,)).fetchone()
    assert stored is not None and stored[0] == "trace-hold-1"
    run_lines = [line for line in helpers.audit_lines(ctx) if line["event"] in ("run", "outcome")]
    assert run_lines
    # With tracing off the run has no trace of its own. The hold keeps the first call's ID.
    assert all(line["trace_id"] is None for line in run_lines)


# 21. The approve command does not say the change was made -------------------------------------------------------------------------
def test_the_approve_command_does_not_say_the_change_was_made(tmp_path, capsys):
    from guard.approvals import main as approvals_main

    desk = Desk(tmp_path)
    desk.held()
    client = tmp_path / "client.yaml"
    client.write_text(yaml.safe_dump({
        "client": "test-client", "ordering_interval_days": 7, "run_length": "calendar_month", "timezone": "UTC",
        "history_days": 365, "record_path": str(desk.ctx.record.path), "audit_path": str(desk.ctx.audit.path),
        "shelf_life_divisor": 3, "channel_space_days": {"RETAIL": "no_limit"}, "max_data_age_days": 31,
        "linked_values": {"reorder_point": "lead_time"}, "approvers": [PLANNER], "max_hold_age_hours": 24,
        **helpers.LABEL_SETTINGS,
    }))
    code = approvals_main(["--client", str(client), "approve", "1", "--as", PLANNER],
                          clock=lambda: helpers.DEC_2026)
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert "the change was made" not in out
    assert "was made" not in out


# 22. stop() during a list of several approved holds does not start the next one ---------------------------------------------------
def test_stop_during_a_run_does_not_start_the_next_approved_hold(tmp_path):
    ctx = helpers.context(
        tmp_path, a_item(), helpers.item(daily=helpers.steady_demand(), level=10, abc="A", cost=10.0, sku="SKU2"),
    )
    h1 = helpers.propose(ctx, 21)[0].hold_id
    h2 = helpers.propose(ctx, 21, sku="SKU2")[0].hold_id
    approve_hold(ctx, h1)
    approve_hold(ctx, h2)
    gate = threading.Event()

    class BlockingUpstream(helpers.HonestServer):
        def call(self, name, arguments):
            reply = super().call(name, arguments)
            if name != "get_policy" and len(self.calls) == 1:
                gate.wait(timeout=10)
            return reply

    upstream = BlockingUpstream()
    runner = Runner(ctx, [helpers.MAPPING], upstream, interval=0.01)
    runner.start()
    try:
        wait_until(lambda: len(upstream.calls) == 1)
        stopper = threading.Thread(target=runner.stop)
        stopper.start()
        wait_until(lambda: runner._stop.is_set())
        gate.set()
        stopper.join(5)
        assert not stopper.is_alive()
    finally:
        gate.set()
        runner.stop()
    assert len(upstream.calls) == 1
    assert status(ctx, h1) == "done"
    assert status(ctx, h2) == "approved"
