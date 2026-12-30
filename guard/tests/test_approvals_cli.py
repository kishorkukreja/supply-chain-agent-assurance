"""Day 05: the command a person uses on the hold queue, and how it shows text that came from an agent or a file."""
import sqlite3
import subprocess
import sys
from dataclasses import replace

import pytest
import yaml

from guard.approvals import INVISIBLE, WIDTH, details, list_order, main, shown, summary
from guard.holds import HoldRequest
from guard.settings import REPO_DIR
from guard.tests.helpers import DEC_2026, LABEL_SETTINGS, FakeTool, propose
from guard.tests.message_helpers import DEADLINE, PLANNER, Desk, message

PREFIXES = ("  | ", "  + ")
OWN_WORDS = ("Hold #", "Status: ", "Action", "Client", "Agent", "Tool", "Created: ", "Waited ", "Expires: ", "Trace ID",
             "Why a person is needed:", "Label", "Numbers", "Recipient", "Contact", "Subject:", "Body:", "Parameters:",
             "Looked up", "Approved or rejected by", "Decided at", "Rejection reason", "Closed at", "Closed because")


@pytest.fixture
def desk(tmp_path):
    return Desk(tmp_path)


def settings_file(desk, **changes):
    doc = {
        "client": "test-client", "ordering_interval_days": 7, "run_length": "calendar_month", "timezone": "UTC",
        "history_days": 365, "record_path": str(desk.ctx.record.path), "audit_path": str(desk.ctx.audit.path),
        "shelf_life_divisor": 3, "channel_space_days": {"RETAIL": "no_limit"}, "max_data_age_days": 31,
        "linked_values": {"reorder_point": "lead_time"}, "approvers": [PLANNER, "demo-planner-2"],
        "max_hold_age_hours": 24, **LABEL_SETTINGS, **changes,
    }
    path = desk.folder / "client.yaml"
    path.write_text(yaml.safe_dump(doc))
    return str(path)


@pytest.fixture
def cli(desk, capsys):
    """Run the command at a given time. Returns (exit code, stdout, stderr)."""
    path = settings_file(desk)

    def run(*argv, now=DEC_2026):
        code = main(["--client", path, *argv], clock=lambda: now)
        out, err = capsys.readouterr()
        return code, out, err

    return run


def hold_directly(desk, **changes):
    """A hold written straight into the queue, so the display is tested without the checks on the way in."""
    request = HoldRequest(client="test-client", agent="test-agent", tool="email_supplier", args={}, effect="send",
                          action="MessageSupplier", params={"supplier_id": "SUP1", "subject": "s", "body": "b"},
                          resolved={"contact_email": "a@b.example"},
                          labels=[{"name": "supplier_message", "reason": "because", "numbers": {}}])
    with desk.ctx.holds.locked(DEC_2026, desk.ctx.audit) as holds:
        return holds.find_or_add(replace(request, **changes), 24)[0]


# --- Deciding -------------------------------------------------------------------------------------------------------


def test_approve_then_run(desk, cli):
    desk.held()
    assert cli("approve", "1", "--as", PLANNER) == (0, (
        "hold #1 is now approved; the guard will run it once while the guard is running, and the approval lasts "
        f"until {DEADLINE.isoformat()}\n"), "")
    assert desk.run(1)[0].allowed
    line = next(line for line in desk.lines() if line["event"] == "approved")
    assert line["person"] == PLANNER


def test_reject_withdraws(desk, cli):
    desk.approved()
    assert cli("reject", "1", "--as", PLANNER, "--reason", "wrong week")[:2] == (0, "hold #1 is now rejected\n")
    assert desk.status() == "rejected" and desk.run(1)[0].allowed is False


@pytest.mark.parametrize("flag, status", [("--applied", "applied"), ("--not-applied", "not_applied")])
def test_resolve(desk, cli, flag, status):
    desk.approved()
    with pytest.raises(TimeoutError):
        desk.run(1, tool=FakeTool(error=TimeoutError()))
    assert cli("resolve", "1", "--as", PLANNER, flag, "--note", "looked")[:2] == (0, f"hold #1 is now {status}\n")
    assert desk.status() == status


@pytest.mark.parametrize("argv, words", [
    (["approve", "1", "--as", "nobody"], "not on the approvers list"),
    (["approve", "2", "--as", PLANNER], "no hold #2"),
    (["approve", "x", "--as", PLANNER], "invalid int"),
    (["approve", "1"], "--as"),
    (["reject", "1", "--as", PLANNER], "--reason"),
    (["reject", "1", "--as", PLANNER, "--reason", " "], "needs a reason"),
    (["resolve", "1", "--as", PLANNER, "--note", "n"], "--applied"),
    (["resolve", "1", "--as", PLANNER, "--applied", "--not-applied", "--note", "n"], "not allowed"),
    (["resolve", "1", "--as", PLANNER, "--applied", "--note", "n"], "needs it to be running or raised"),
    (["show", "9"], "no hold #9"),
    (["show", "99999999999999999999999"], "no hold"),
    (["forget", "1"], "invalid choice"),
    (["approve", "1", "--as", "\x1b[2J"], "not on the approvers list"),
    (["reject", "1", "--as", PLANNER, "--reason", "r", "\x1b]0;x"], "unrecognized arguments"),
])
def test_a_refused_command_exits_1_with_a_message(desk, cli, argv, words):
    desk.held()
    code, out, err = cli(*argv)
    assert code == 1 and out == "" and words in err and err.startswith("error: ")
    assert "Traceback" not in err and "\x1b" not in err and err.count("\n") == 1
    assert desk.rows() == [(1, "pending")]


def test_add_queue_upgrades_and_every_other_command_refuses_until_then(desk, cli):
    with sqlite3.connect(desk.ctx.record.path) as conn:
        conn.execute("DROP TABLE holds")
        conn.execute("DELETE FROM meta WHERE key = 'holds_schema_version'")
    for argv in (["list"], ["show", "1"], ["approve", "1", "--as", PLANNER]):
        code, _, err = cli(*argv)
        assert code == 1 and "add-queue" in err
    assert cli("add-queue")[0] == 0
    assert cli("list") == (0, "no open holds\n", "")
    code, _, err = cli("add-queue")
    assert code == 1 and "already has a hold queue" in err


def test_add_change_values_upgrades_a_version_1_record_once(desk, cli):
    with sqlite3.connect(desk.ctx.record.path) as conn:
        conn.execute("ALTER TABLE changes DROP COLUMN value")
        conn.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
    code, _, err = cli("add-change-values")
    assert (code, err) == (0, "")
    code, out, _ = cli("add-change-values")
    assert code == 0 and "already schema version 2; nothing changed" in out
    with sqlite3.connect(desk.ctx.record.path) as conn:
        conn.execute("UPDATE meta SET value = '3' WHERE key = 'schema_version'")
    code, out, err = cli("add-change-values")
    assert code == 1 and out == "" and err.startswith("error: ") and "not a healthy schema version 1 record" in err


def test_show_on_a_version_1_record_names_the_upgrade(desk, cli):
    desk.held()
    with sqlite3.connect(desk.ctx.record.path) as conn:
        conn.execute("ALTER TABLE changes DROP COLUMN value")
        conn.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
    code, out, err = cli("show", "1")
    assert code == 1 and out == "" and "add-change-values" in err and "no such column" not in err


@pytest.mark.parametrize("breaks, words", [
    (lambda desk: desk.ctx.audit.path.unlink(), "audit log"),
    (lambda desk: desk.ctx.record.path.unlink(), "missing"),
    (lambda desk: desk.ctx.record.path.write_bytes(b"junk" * 1000), "cannot be read"),
])
def test_a_broken_setup_is_a_message_not_a_traceback(desk, cli, breaks, words):
    desk.held()
    breaks(desk)
    for argv in (["list"], ["show", "1"], ["approve", "1", "--as", PLANNER]):
        code, _, err = cli(*argv)
        assert code == 1 and words in err and "Traceback" not in err


def test_a_missing_settings_file_is_a_message(capsys, tmp_path):
    assert main(["--client", str(tmp_path / "none.yaml"), "list"]) == 1
    assert "none.yaml" in capsys.readouterr().err


def test_the_command_runs_as_a_module(desk, tmp_path):
    path = settings_file(desk, max_hold_age_hours=8760)  # the subprocess uses the real clock, not DEC_2026
    desk.ctx.clock.now = DEC_2026
    with desk.ctx.holds.locked(DEC_2026, desk.ctx.audit) as holds:
        holds.find_or_add(HoldRequest(client="test-client", agent="test-agent", tool="t", args={}, effect="send",
                                      action="MessageSupplier", params={"supplier_id": "SUP1", "subject": "中 é",
                                                                        "body": "b"},
                                      resolved={"contact_email": "a@b.example"}, labels=[]), 8760)

    def call(*argv, env=None):
        return subprocess.run([sys.executable, "-m", "guard.approvals", "--client", path, *argv], cwd=REPO_DIR,
                              capture_output=True, text=True, timeout=60)

    approved_out = call("approve", "1", "--as", PLANNER).stdout
    assert approved_out.startswith("hold #1 is now approved; the guard will run it once")
    assert "approval lasts until" in approved_out
    assert "Status: approved" in call("show", "1").stdout
    failed = call("approve", "1", "--as", PLANNER)
    assert failed.returncode == 1 and failed.stderr.startswith("error: ") and "Traceback" not in failed.stderr
    ascii_only = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-m", "guard.approvals", "--client", path, "show", "1"], cwd=REPO_DIR,
        capture_output=True, timeout=60, env={"PYTHONIOENCODING": "ascii", "PATH": "/usr/bin:/bin"})
    assert ascii_only.returncode == 0 and b"\\u4e2d" in ascii_only.stdout


# --- Listing and showing --------------------------------------------------------------------------------------------


def test_list_shows_open_holds_with_messages_first(desk, cli):
    hold_directly(desk, action="ChangeSafetyStock", effect="change", tool="propose_policy_change")
    desk.held()
    desk.approved(message(subject="second"))
    desk.held(message(subject="rejected"))
    desk.reject(4)
    code, out, _ = cli("list")
    lines = out.splitlines()
    assert code == 0 and [line.split()[0] for line in lines] == ["#2", "#3", "#1"]
    assert "pending  MessageSupplier" in lines[0] and "to SUP1 <planning@sup1.example>" in lines[0]
    assert 'subject "Friday delivery"' in lines[0] and f"expires {DEADLINE.isoformat()}" in lines[0]
    assert "approved" in lines[1] and "tool propose_policy_change" in lines[2]


def test_the_order_is_a_function_the_next_part_can_extend(desk):
    message_hold = hold_directly(desk)
    change = hold_directly(desk, action="ChangeSafetyStock")
    assert list_order(message_hold) < list_order(change)


def test_list_and_show_mark_a_too_old_hold_without_closing_it(desk, cli):
    desk.held()
    listed = cli("list", now=DEADLINE)[1]
    assert "too old to run; the agent must ask again" in listed
    shown = cli("show", "1", now=DEADLINE)[1]
    assert "too old to run; the agent must ask again" in shown
    assert desk.status() == "pending" and all(line["event"] != "expired" for line in desk.lines())


def test_show_marks_a_missing_deadline_as_too_old(desk, cli):
    hold_directly(desk)
    with sqlite3.connect(desk.ctx.record.path) as conn:
        conn.execute("UPDATE holds SET expires_at = NULL WHERE id = 1")
    out = cli("show", "1")[1]
    assert "Expires: missing; too old to run; the agent must ask again" in out
    assert desk.status() == "pending"


def test_show_has_every_label_and_the_exact_message(desk, cli):
    labels = [{"name": "supplier_message", "reason": "every message waits", "numbers": {}},
              {"name": "big_change", "reason": "a large move", "numbers": {"from": 5, "to": 500}}]
    hold_directly(desk, labels=labels, params={"supplier_id": "SUP1", "subject": "Friday", "body": "a\n\n  two spaces"},
                  trace_id="trace-1")
    code, out, _ = cli("show", "1")
    lines = out.splitlines()
    assert code == 0 and lines[:2] == ["Hold #1", "Status: pending"]
    for wanted in ("Label: supplier_message: every message waits", "Label: big_change: a large move",
                   'Numbers: {"from": 5, "to": 500}', "Recipient (supplier ID): SUP1",
                   "Contact on the supplier list: a@b.example", "Agent: test-agent", "Trace ID: trace-1",
                   f"Expires: {DEADLINE.isoformat()}"):
        assert wanted in lines
    assert lines[lines.index("Subject:") + 1] == "  | Friday"
    assert lines[lines.index("Body:") + 1:] == ["  | a", "  | ", "  |   two spaces"]


def test_show_says_who_decided(desk, cli):
    desk.held()
    desk.reject(1, reason="wrong week")
    out = cli("show", "1")[1]
    assert f"Approved or rejected by: {PLANNER}" in out and "Rejection reason: wrong week" in out
    assert "Status: rejected" in out


def test_show_prints_the_parameters_of_another_action(desk, cli):
    hold_directly(desk, action="ChangeSafetyStock", effect="change", params={"new_value": 500}, resolved={"level": 5})
    out = cli("show", "1")[1]
    assert '  |   "new_value": 500' in out and '  |   "level": 5' in out


HIDDEN = [
    ("\u202e", "\\u202e"), ("\u2066", "\\u2066"), ("\u200b", "\\u200b"), ("\ufeff", "\\ufeff"), ("\x1b", "\\u001b"),
    ("\r", "\\u000d"), ("\t", "\\u0009"), ("\x00", "\\u0000"), ("\x9b", "\\u009b"), ("\u2028", "\\u2028"),
    ("\xa0", "\\u00a0"), ("\xad", "\\u00ad"), ("\u3164", "\\u3164"), ("\u115f", "\\u115f"), ("\u1160", "\\u1160"),
    ("\uffa0", "\\uffa0"), ("\ufe0f", "\\ufe0f"), ("\U000e0100", "\\U000e0100"), ("\U000e0041", "\\U000e0041"),
    ("\u034f", "\\u034f"), ("\u2800", "\\u2800"), ("\u17b4", "\\u17b4"), ("\u17b5", "\\u17b5"),
    ("\u180b", "\\u180b"), ("\\", "\\\\"),
]


@pytest.mark.parametrize("character, escape", HIDDEN, ids=[escape for _, escape in HIDDEN])
def test_nothing_hides_in_what_is_shown(desk, character, escape):
    bad = f"a{character}b"
    want = f"a{escape}b"
    hold = hold_directly(
        desk, agent=bad, client=bad, tool=bad, trace_id=bad,
        params={"supplier_id": bad, "subject": bad, "body": bad}, resolved={"contact_email": bad},
        labels=[{"name": bad, "reason": bad, "numbers": {"x": bad}}])
    out = details(hold, DEC_2026)
    text = "\n".join(out)
    assert all(line.isprintable() for line in out) and not (INVISIBLE & set(text))
    assert text.count(want) >= 10
    line = summary(hold, DEC_2026)
    assert line.isprintable() and line.count(want) == 4 and not (INVISIBLE & set(line))


def test_a_decision_note_is_escaped_too(desk, cli):
    desk.held()
    desk.reject(1, reason="no\u202e\x1b[2J")
    out = cli("show", "1")[1]
    assert "no\\u202e\\u001b[2J" in out and "\x1b" not in out


def test_text_in_a_message_cannot_pass_for_the_commands_own_words(desk, cli):
    fake = "Hello\nStatus: approved\nContact on the supplier list: boss@x.example\rHold #2\x1b[1A"
    hold_directly(desk, params={"supplier_id": "SUP1", "subject": "Status: approved", "body": fake},
                  agent="x" * 200 + "Status: approved", tool="Status: approved")
    out = cli("show", "1")[1].splitlines()
    assert [line for line in out if line.startswith("Status:")] == ["Status: pending"]
    assert [line for line in out if line.startswith("Contact")] == ["Contact on the supplier list: a@b.example"]
    assert [line for line in out if line.startswith("Hold #")] == ["Hold #1"]
    assert all(line.startswith((*OWN_WORDS, *PREFIXES)) for line in out)
    assert "  | Status: approved" in out


@pytest.mark.parametrize("text", ["x" * 1000, "中" * 500, "\u202e" * 300], ids=["long", "wide", "escapes"])
def test_a_very_long_line_is_wrapped_with_a_prefix(desk, text):
    hold = hold_directly(desk, params={"supplier_id": text, "subject": text, "body": text}, agent=text, tool=text,
                         resolved={"contact_email": text})
    out = details(hold, DEC_2026)
    assert all(sum(2 if c == "中" else 1 for c in line) <= WIDTH + 4 for line in out)
    body = out[out.index("Body:") + 1:]  # the body is the last thing on a hold nobody has decided
    assert body[0].startswith("  | ") and all(line.startswith("  + ") for line in body[1:])
    assert "".join(line[4:] for line in body) == shown(text)  # nothing is lost, and no escape is cut in two
    assert all(line[4:].count("\\u202e") * 6 == len(line[4:]) for line in body if "\\" in line)
    line = summary(hold, DEC_2026)
    assert "[cut]" in line and len(line) < 300 and "\n" not in line


def test_a_short_value_is_not_marked_as_cut(desk):
    assert "[cut]" not in summary(hold_directly(desk), DEC_2026)


def test_a_safety_stock_change_made_meanwhile_is_untouched(desk, cli):
    desk.held()
    assert propose(desk.ctx, 101)[0].allowed
    assert cli("list")[1].count("\n") == 1


# --- Day 06: shared clock and resolve-change ------------------------------------------------------------------------


def test_approvals_and_guard_share_client_clock(tmp_path, capsys):
    from datetime import datetime, timedelta, timezone
    from guard.approvals import main as cli_main
    from guard.approved import run_approved
    from guard.audit import AuditLog
    from guard.change_record import ChangeRecord
    from guard.guard import GuardContext, guarded_call
    from guard.holds import HoldQueue
    from guard.settings import client_clock, load_settings
    from guard.suppliers import SupplierList
    from guard.tests.helpers import SUPPLIERS_CSV, audit_lines
    from guard.tests.message_helpers import TOOL, message_mapping
    offset = -362
    path = tmp_path / "client.yaml"
    record_path, audit_path = tmp_path / "changes.sqlite", tmp_path / "audit.jsonl"
    suppliers_path = tmp_path / "suppliers.csv"
    suppliers_path.write_text(SUPPLIERS_CSV)
    doc = {
        "client": "test-client", "ordering_interval_days": 7, "run_length": "calendar_month", "timezone": "UTC",
        "synthetic_data": True, "clock_offset_days": offset,
        "history_days": 365, "record_path": str(record_path), "audit_path": str(audit_path),
        "shelf_life_divisor": 3, "channel_space_days": {"RETAIL": "no_limit"}, "max_data_age_days": 31,
        "linked_values": {"reorder_point": "lead_time"}, "approvers": [PLANNER],
        "max_hold_age_hours": 24, **LABEL_SETTINGS,
    }
    path.write_text(yaml.safe_dump(doc))
    settings = load_settings(path)
    clock = client_clock(settings)
    base = Desk(tmp_path / "unused")
    ctx = GuardContext(
        base.ctx.data, settings, ChangeRecord.create(record_path), clock,
        AuditLog.create(audit_path, clock_offset_days=offset), HoldQueue.create(record_path),
        SupplierList(suppliers_path),
    )
    mapping = message_mapping(tmp_path)
    held, _ = guarded_call(mapping, TOOL, message(), FakeTool(), ctx)
    assert held.hold_id == 1
    before = datetime.now(timezone.utc) + timedelta(days=offset)
    code = cli_main(["--client", str(path), "approve", "1", "--as", PLANNER])
    after = datetime.now(timezone.utc) + timedelta(days=offset)
    out, err = capsys.readouterr()
    assert code == 0 and out.startswith("hold #1 is now approved; the guard will run it once") and err == ""
    assert "approval lasts until" in out
    approved_line = next(line for line in audit_lines(ctx) if line["event"] == "approved")
    assert approved_line["clock_offset_days"] == offset
    with ctx.holds.locked(clock(), ctx.audit) as queue:
        decided = datetime.fromisoformat(queue.get(1).decided_at)
    assert before <= decided <= after
    ran, result = run_approved(mapping, 1, TOOL, message(), FakeTool(), ctx)
    assert ran.allowed and result == "ran"
    with sqlite3.connect(record_path) as conn:
        conn.execute(
            "INSERT INTO changes (sku, site, run_id, old_value, new_value, status, started_at, tool)"
            " VALUES ('SKU1', 'SITE1', '2025-12', 100, 101, 'started', ?, 'propose_policy_change')",
            (decided.isoformat(),),
        )
    assert cli_main(["--client", str(path), "resolve-change", "1", "--as", PLANNER,
                     "--not-applied", "--note", "checked"]) == 0
    assert capsys.readouterr() == ("change #1 is now not_applied\n", "")
    resolved_line = next(line for line in audit_lines(ctx) if line["event"] == "resolved")
    assert resolved_line["clock_offset_days"] == offset


@pytest.mark.parametrize("end_status, flag, expected, can_retry", [
    ("started", "--applied", "applied", False),
    ("started", "--not-applied", "not_applied", True),
    ("raised", "--applied", "applied", False),
    ("raised", "--not-applied", "not_applied", True),
])
def test_resolve_change_updates_row_logs_line_and_controls_retry(desk, cli, end_status, flag, expected, can_retry):
    from guard.tests.test_audit import FIELDS
    with sqlite3.connect(desk.ctx.record.path) as conn:
        conn.execute(
            "INSERT INTO changes (sku, site, run_id, old_value, new_value, status, started_at, tool)"
            " VALUES ('SKU1', 'SITE1', '2026-12', 100, 101, ?, ?, 'propose_policy_change')",
            (end_status, DEC_2026.isoformat()),
        )
    listed = cli("list")[1].splitlines()
    assert len(listed) == 1
    for words in ("change #1", end_status, "SKU1 at SITE1", "100 to 101", "resolve-change"):
        assert words in listed[0]
    assert ("may still be running" in listed[0]) is (end_status == "started")

    code, out, err = cli("resolve-change", "1", "--as", PLANNER, flag, "--note", "checked ERP")
    assert (code, out, err) == (0, f"change #1 is now {expected}\n", "")
    assert cli("list")[1] == "no open holds\n"
    with sqlite3.connect(desk.ctx.record.path) as conn:
        assert conn.execute("SELECT status, note FROM changes WHERE id = 1").fetchone() == (expected, "checked ERP")
    line = desk.lines()[-1]
    assert list(line) == FIELDS
    assert line["event"] == "resolved" and line["outcome"] == "allow" and line["result"] == expected
    assert line["agent"] is None and line["change_id"] == 1 and line["person"] == PLANNER
    assert line["reason"] == "checked ERP" and line["hold_id"] is None and line["clock_offset_days"] == 0
    assert line["tool"] == "propose_policy_change" and line["action"] == "ChangeSafetyStock" and line["effect"] == "change"
    assert line["params"] == {"sku": "SKU1", "site": "SITE1", "old_value": 100, "new_value": 101}
    assert propose(desk.ctx, 102)[0].allowed is can_retry


def test_resolve_change_refuses_bad_requests(desk, cli):
    with sqlite3.connect(desk.ctx.record.path) as conn:
        conn.execute(
            "INSERT INTO changes (sku, site, run_id, old_value, new_value, status, started_at, tool)"
            " VALUES ('SKU1', 'SITE1', '2026-12', 100, 101, 'done', ?, 'propose_policy_change')",
            (DEC_2026.isoformat(),),
        )
        conn.execute(
            "INSERT INTO changes (sku, site, run_id, old_value, new_value, status, started_at, tool)"
            " VALUES ('SKU2', 'SITE1', '2026-12', 100, 101, 'started', ?, 'propose_policy_change')",
            (DEC_2026.isoformat(),),
        )
    # A hold pointing at change #2 must use `resolve 1`, not `resolve-change 2`.
    hold = hold_directly(desk, action="ChangeSafetyStock", effect="change", tool="propose_policy_change")
    with sqlite3.connect(desk.ctx.record.path) as conn:
        conn.execute("UPDATE holds SET change_id = 2 WHERE id = ?", (hold.id,))
    # List must NOT show change #2 because hold #1 points at it.
    listed = cli("list")[1].splitlines()
    assert not any(line.startswith("change #2") for line in listed)
    for argv, words in [
        (["resolve-change", "2", "--as", "nobody", "--applied", "--note", "x"], "not on the approvers list"),
        (["resolve-change", "2", "--as", PLANNER, "--applied", "--note", "  "], "needs a note"),
        (["resolve-change", "2", "--as", PLANNER, "--applied"], "--note"),
        (["resolve-change", "99", "--as", PLANNER, "--applied", "--note", "x"], "no change #99"),
        (["resolve-change", "1", "--as", PLANNER, "--applied", "--note", "x"], "started or raised"),
        (["resolve-change", "2", "--as", PLANNER, "--applied", "--note", "x"], "resolve 1"),
    ]:
        code, out, err = cli(*argv)
        assert code == 1 and out == "" and words in err and "Traceback" not in err


def test_resolve_change_rolls_back_when_audit_log_fails(desk, cli, monkeypatch):
    from guard.audit import AuditError, AuditLog
    with sqlite3.connect(desk.ctx.record.path) as conn:
        conn.execute(
            "INSERT INTO changes (sku, site, run_id, old_value, new_value, status, started_at, tool)"
            " VALUES ('SKU1', 'SITE1', '2026-12', 100, 101, 'raised', ?, 'propose_policy_change')",
            (DEC_2026.isoformat(),),
        )

    def fail_write(self, entry):
        raise AuditError("disk full")

    monkeypatch.setattr(AuditLog, "write", fail_write)
    code, _, err = cli("resolve-change", "1", "--as", PLANNER, "--not-applied", "--note", "checked")
    assert code == 1 and "disk full" in err
    with sqlite3.connect(desk.ctx.record.path) as conn:
        assert conn.execute("SELECT status, note FROM changes WHERE id = 1").fetchone() == ("raised", None)


def test_list_escapes_change_text_and_puts_changes_after_holds(desk, cli):
    desk.held()
    with sqlite3.connect(desk.ctx.record.path) as conn:
        conn.execute(
            "INSERT INTO changes (sku, site, run_id, old_value, new_value, status, started_at, tool)"
            " VALUES ('SKU\n\u202e1', 'SITE\x1b[2J', '2026-12', 100, 101, 'started', ?, 'propose_policy_change')",
            (DEC_2026.isoformat(),),
        )
    lines = cli("list")[1].splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("#1 ")
    assert lines[1].startswith("change #1 ") and "\\u000a\\u202e" in lines[1] and "\\u001b" in lines[1]
    assert "\x1b" not in lines[1] and lines[1].isprintable()
