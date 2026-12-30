"""Day 09: the record of open reviews. A person or a launcher opens and closes them. The rule that reads it is in
test_outside_review.py."""
import json
import sqlite3
import sys
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import yaml

import guard.reviews

from guard.audit import AuditError, AuditLog
from guard.change_record import RecordError
from guard.guard import NOTE_READ_EVENT, _lines_reads
from guard.holds import HoldQueue
from guard.memory import NoteRecord, keep
from guard.proxy import create_stores
from guard.read_record import ClockError
from guard.reviews import (
    COLUMNS, MAX_HOURS, SCHEMA, ReviewError, add_table, close_review, main, open_at, open_review, parse_review,
    read_reviews, read_roster,
)
from guard.settings import REPO_DIR
from guard.tests.helpers import DEC_2026, LABEL_SETTINGS, Clock, context, propose, settings as make_settings
from guard.tests.message_helpers import Desk

HOUR, MICRO = timedelta(hours=1), timedelta(microseconds=1)
ROSTER = [("agent-one", "team-a"), ("agent-two", "team-a"), ("agent-three", "team-b")]
PLANNER, OTHER_PLANNER = "demo-planner-1", "demo-planner-2"
ITEM = ("SKU1", "SITE1")
AGENTS_FILE = REPO_DIR / "guard" / "agents" / "quillmere.yaml"
GOOD = (1, "test-client", "team-a", '[["SKU1", "SITE1"]]', "2026-12-23T09:00:00+00:00", "2026-12-23T10:00:00+00:00",
        PLANNER, None, None)


@pytest.fixture
def world(tmp_path):
    ctx = context(tmp_path)  # change record, hold queue and audit log
    add_table(ctx.record.path)
    return SimpleNamespace(ctx=ctx, path=ctx.record.path, audit=ctx.audit, folder=tmp_path)


def opened(world, *, team="team-a", pairs=(ITEM,), hours=1, person=PLANNER, now=DEC_2026, client="test-client",
           audit=None):
    return open_review(world.path, audit or world.audit, ROSTER, client=client, team=team, pairs=pairs, hours=hours,
                       person=person, now=now)


def closed(world, review_id, *, person=PLANNER, now=DEC_2026, client="test-client", audit=None):
    return close_review(world.path, audit or world.audit, client=client, review_id=review_id, person=person, now=now)


def rows(world):
    with sqlite3.connect(world.path) as conn:
        return conn.execute(f"SELECT {', '.join(COLUMNS)} FROM reviews ORDER BY id").fetchall()


def lines(world):
    return [json.loads(line) for line in world.audit.path.read_text(encoding="ascii").splitlines()]


def reviews_of(world, client="test-client"):
    with sqlite3.connect(world.path) as conn:
        return read_reviews(conn, client)


def dump(path):
    with closing(sqlite3.connect(path)) as conn:
        return list(conn.iterdump())


def dump_without_reviews(path):
    return [statement for statement in dump(path) if "reviews" not in statement]


# --- The record -----------------------------------------------------------------------------------------------------


def test_open_close_and_expiry_are_recorded(world):
    review = opened(world, pairs=[ITEM, ("SKU2", "SITE1")], hours=2)
    assert rows(world) == [(1, "test-client", "team-a", '[["SKU1", "SITE1"], ["SKU2", "SITE1"]]',
                            "2026-12-23T09:00:00+00:00", "2026-12-23T11:00:00+00:00", PLANNER, None, None)]
    assert review.id == 1 and review.pairs == (ITEM, ("SKU2", "SITE1")) and review.closed_at is None
    line = lines(world)[-1]
    assert (line["event"], line["person"], line["client"], line["agent"]) == (
        "review_opened", PLANNER, "test-client", None)
    assert line["measures"] == {"review_id": 1, "team": "team-a", "expires_at": "2026-12-23T11:00:00+00:00",
                                "pairs": [["SKU1", "SITE1"], ["SKU2", "SITE1"]]}

    found = reviews_of(world)
    assert open_at(found, "team-a", DEC_2026 - MICRO) == []
    assert open_at(found, "team-a", DEC_2026) == found
    assert open_at(found, "team-a", DEC_2026 + 2 * HOUR - MICRO) == found
    assert open_at(found, "team-a", DEC_2026 + 2 * HOUR) == []

    review, changed = closed(world, 1, person=OTHER_PLANNER, now=DEC_2026 + HOUR)
    assert changed and review.closed_by == OTHER_PLANNER
    assert rows(world)[0][7:] == ("2026-12-23T10:00:00+00:00", OTHER_PLANNER)
    line = lines(world)[-1]
    assert (line["event"], line["person"], line["measures"]["review_id"]) == ("review_closed", OTHER_PLANNER, 1)
    found = reviews_of(world)
    assert open_at(found, "team-a", DEC_2026 + HOUR) == []
    assert open_at(found, "team-a", DEC_2026 + HOUR - MICRO) == found  # as of a moment before it was closed


def test_a_review_lasts_the_full_limit_and_no_longer(world):
    assert opened(world, hours=MAX_HOURS).expires_at - DEC_2026 == timedelta(hours=24)
    assert open_at(reviews_of(world), "team-a", DEC_2026 + timedelta(hours=24) - MICRO)


FAULTS = {
    "id is a bool": {"id": True}, "id is text": {"id": "1"}, "id is zero": {"id": 0},
    "client is blank": {"client": " "}, "client is not text": {"client": b"test-client"},
    "client is missing": {"client": None},
    "team is blank": {"team": ""}, "opened_by is blank": {"opened_by": ""}, "opened_by is a number": {"opened_by": 3},
    "pairs is empty": {"pairs": "[]"}, "pairs is not json": {"pairs": "not json"},
    "pairs is an object": {"pairs": '{"a": 1}'},
    "pairs is not text": {"pairs": None}, "a pair has one part": {"pairs": '[["A"]]'},
    "a pair has three parts": {"pairs": '[["A", "B", "C"]]'}, "a part is a number": {"pairs": '[["A", 1]]'},
    "a part is blank": {"pairs": '[["A", " "]]'}, "a pair is text": {"pairs": '["AB"]'},
    "a pair is listed twice": {"pairs": '[["A", "B"], ["A", "B"]]'},
    "opened_at has no zone": {"opened_at": "2026-12-23T09:00:00"}, "opened_at is not a time": {"opened_at": "soon"},
    "opened_at is a number": {"opened_at": 5}, "expires_at has no zone": {"expires_at": "2026-12-23T10:00:00"},
    "expires_at is missing": {"expires_at": None},
    "expires_at is opened_at": {"expires_at": "2026-12-23T09:00:00+00:00"},
    "expires_at is before opened_at": {"expires_at": "2026-12-23T08:00:00+00:00"},
    "lasts over 24 hours": {"expires_at": "2026-12-24T09:00:00.000001+00:00"},
    "closed_at is before opened_at": {"closed_at": "2026-12-23T08:59:59+00:00", "closed_by": PLANNER},
    "closed_at has no zone": {"closed_at": "2026-12-23T09:30:00", "closed_by": PLANNER},
    "closed_at has no closed_by": {"closed_at": "2026-12-23T09:30:00+00:00"},
    "closed_by has no closed_at": {"closed_by": PLANNER},
    "closed_by is blank": {"closed_at": "2026-12-23T09:30:00+00:00", "closed_by": " "},
}


def row_with(**changes):
    return tuple((dict(zip(COLUMNS, GOOD)) | changes).values())


def test_the_good_row_reads_and_a_closing_after_expiry_reads_too():
    assert parse_review(GOOD).pairs == (ITEM,)
    late = parse_review(row_with(closed_at="2026-12-23T12:00:00+00:00", closed_by=PLANNER))
    assert late.closed_at == datetime(2026, 12, 23, 12, tzinfo=timezone.utc)
    zoned = parse_review(row_with(opened_at="2026-12-23T11:00:00+02:00", expires_at="2026-12-23T10:00:00+00:00"))
    assert zoned.opened_at == DEC_2026


@pytest.mark.parametrize("changes", FAULTS.values(), ids=FAULTS)
def test_a_row_with_any_fault_raises(changes):
    with pytest.raises(ReviewError):
        parse_review(row_with(**changes))


def test_a_bad_row_of_another_client_stops_every_read(world):
    opened(world)
    with sqlite3.connect(world.path) as conn:
        conn.execute("INSERT INTO reviews VALUES (2, 'other-client', 'team-a', '[]', ?, ?, 'p', NULL, NULL)",
                     GOOD[4:6])
    with pytest.raises(ReviewError, match="unreadable row"):
        reviews_of(world)
    with pytest.raises(ReviewError):
        opened(world)
    with pytest.raises(ReviewError):
        closed(world, 1)
    assert len(rows(world)) == 2 and len(lines(world)) == 1


def test_a_damaged_client_field_stops_every_read(world):
    opened(world)
    with sqlite3.connect(world.path) as conn:
        conn.execute("UPDATE reviews SET client = ?", (b"test-client",))
    with pytest.raises(ReviewError):
        reviews_of(world)


@pytest.mark.parametrize("damage", [
    "DROP TABLE reviews",
    "DELETE FROM meta WHERE key = 'reviews_schema_version'",
    "UPDATE meta SET value = '2' WHERE key = 'reviews_schema_version'",
    "DROP TABLE reviews; CREATE TABLE reviews(id INTEGER PRIMARY KEY, client TEXT)",
])
def test_a_missing_or_damaged_table_raises(world, damage):
    with sqlite3.connect(world.path) as conn:
        conn.executescript(damage)
    with pytest.raises(ReviewError, match="add-table"):
        reviews_of(world)
    with pytest.raises(ReviewError):
        opened(world)


def test_review_error_is_a_record_error():
    assert issubclass(ReviewError, RecordError)


# --- Refusals leave nothing behind ----------------------------------------------------------------------------------


@pytest.mark.parametrize("changes", [
    {"hours": 0}, {"hours": 25}, {"hours": 1.5}, {"hours": "2"}, {"hours": True}, {"hours": None},
    {"pairs": [("", "SITE1")]}, {"pairs": [("SKU1", " ")]}, {"pairs": []}, {"pairs": [("SKU1",)]}, {"pairs": ["AB"]},
    {"pairs": [(1, "SITE1")]}, {"pairs": [ITEM, ITEM]},
    {"team": "team-z"}, {"team": "Team-A"}, {"team": "team-a "}, {"team": ""},
    {"person": ""}, {"person": "  "}, {"person": "agent-one"}, {"person": "AGENT-ONE"}, {"person": " Agent-Two "},
    {"client": ""},
], ids=repr)
def test_a_refused_review_writes_nothing(world, changes):
    with pytest.raises(ReviewError):
        opened(world, **changes)
    assert rows(world) == [] and lines(world) == []


def test_a_clock_without_a_zone_is_refused(world):
    with pytest.raises(ReviewError):
        opened(world, now=datetime(2026, 12, 23, 9))
    assert rows(world) == []


def test_nothing_is_committed_when_the_audit_log_cannot_be_written(world):
    broken = AuditLog(world.folder / "gone.jsonl")  # a log that is not there is never made again
    with pytest.raises(AuditError):
        opened(world, audit=broken)
    assert rows(world) == []
    opened(world)
    with pytest.raises(AuditError):
        closed(world, 1, audit=broken)
    assert rows(world)[0][7:] == (None, None)


def write_lock_is_taken(path) -> bool:
    other = sqlite3.connect(path, timeout=0.05)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.rollback()
        return False
    except sqlite3.OperationalError:
        return True
    finally:
        other.close()


def open_or_close(world, what, now):
    """Open a review, or close the one that is there, with this clock or time."""
    return opened(world, now=now) if what == "open" else closed(world, 1, now=now)


@pytest.mark.parametrize("what", ["open", "close"])
def test_the_clock_is_read_once_the_write_lock_is_held(world, what):
    if what == "close":
        opened(world)
    seen = []

    def clock():
        seen.append(write_lock_is_taken(world.path))
        return DEC_2026 + HOUR / 2

    open_or_close(world, what, clock)
    assert seen == [True]


@contextmanager
def waits_for_the_lock(monkeypatch, clock, wait):
    """The write lock is granted `wait` later than it was asked for."""
    real = guard.reviews.transaction

    @contextmanager
    def late(path):
        clock.now += wait
        with real(path) as conn:
            yield conn

    monkeypatch.setattr(guard.reviews, "transaction", late)
    yield
    monkeypatch.setattr(guard.reviews, "transaction", real)


def test_a_review_opens_at_the_time_the_lock_was_granted(world, monkeypatch):
    clock = Clock()
    with waits_for_the_lock(monkeypatch, clock, timedelta(minutes=5)):
        review = opened(world, now=clock)
    assert review.opened_at == DEC_2026 + timedelta(minutes=5) and rows(world)[0][4] == review.opened_at.isoformat()
    assert lines(world)[0]["at"].startswith("2026-12-23T09:05")


def test_a_review_closes_at_the_time_the_lock_was_granted(world, monkeypatch):
    opened(world)
    clock = Clock()
    with waits_for_the_lock(monkeypatch, clock, timedelta(minutes=5)):
        review, changed = closed(world, 1, now=clock)
    assert changed and review.closed_at == DEC_2026 + timedelta(minutes=5)
    assert rows(world)[0][7] == review.closed_at.isoformat()


@pytest.mark.parametrize("what", ["open", "close"])
@pytest.mark.parametrize("bad, error", [(lambda: datetime(2026, 12, 23, 9), ReviewError), (lambda: 1 / 0, ZeroDivisionError)])
def test_a_clock_that_fails_under_the_lock_rolls_back_and_writes_nothing(world, what, bad, error):
    if what == "close":
        opened(world)
    before, written = rows(world), lines(world)
    with pytest.raises(error):
        open_or_close(world, what, bad)
    assert rows(world) == before and lines(world) == written
    assert not write_lock_is_taken(world.path)


# --- Closing --------------------------------------------------------------------------------------------------------


def test_closing_twice_changes_nothing_and_succeeds(world):
    opened(world)
    closed(world, 1, person=PLANNER, now=DEC_2026 + HOUR / 2)
    before, written = rows(world), lines(world)
    review, changed = closed(world, 1, person=OTHER_PLANNER, now=DEC_2026 + HOUR)
    assert not changed and review.closed_by == PLANNER
    assert rows(world) == before and lines(world) == written


def test_a_review_past_its_expiry_can_still_be_closed(world):
    opened(world)
    review, changed = closed(world, 1, now=DEC_2026 + 5 * HOUR)
    assert changed and review.closed_at == DEC_2026 + 5 * HOUR
    assert len(reviews_of(world)) == 1


@pytest.mark.parametrize("review_id", [2, 0, -1, True, "1", None])
def test_closing_an_unknown_review_is_refused(world, review_id):
    opened(world)
    with pytest.raises(ReviewError, match="no review"):
        closed(world, review_id)
    assert rows(world)[0][7:] == (None, None) and len(lines(world)) == 1


def test_a_clock_that_ran_back_cannot_close_a_review_into_an_unreadable_row(world):
    opened(world)
    with pytest.raises(ReviewError, match="earlier than"):
        closed(world, 1, now=DEC_2026 - timedelta(minutes=1))
    assert rows(world)[0][7:] == (None, None)
    reviews_of(world)


def test_a_clock_more_than_five_minutes_back_cannot_close_a_review_either(world):
    opened(world)
    with pytest.raises(ClockError, match="clock"):
        closed(world, 1, now=DEC_2026 - HOUR)
    assert rows(world)[0][7:] == (None, None)


def test_another_clients_review_cannot_be_closed(world):
    opened(world, client="other-client")
    with pytest.raises(ReviewError, match="no review"):
        closed(world, 1)
    assert rows(world)[0][7:] == (None, None)


# --- Who sees what --------------------------------------------------------------------------------------------------


def test_teams_and_clients_do_not_see_each_others_reviews(world):
    opened(world, team="team-a")
    opened(world, team="team-a", pairs=[("SKU9", "SITE9")])
    opened(world, team="team-b")
    opened(world, team="team-a", client="other-client")
    found = reviews_of(world)
    assert [review.id for review in found] == [1, 2, 3]
    assert [review.id for review in open_at(found, "team-a", DEC_2026)] == [1, 2]
    assert [review.id for review in open_at(found, "team-b", DEC_2026)] == [3]
    assert open_at(found, "team-c", DEC_2026) == [] and open_at(found, "TEAM-A", DEC_2026) == []
    assert [review.id for review in reviews_of(world, "other-client")] == [4]


def test_open_at_needs_a_time_zone(world):
    with pytest.raises(ValueError):
        open_at([], "team-a", datetime(2026, 12, 23))


# --- Opening a review is not a read ---------------------------------------------------------------------------------


def test_opening_a_review_counts_as_no_read(tmp_path):
    with_review = context(tmp_path / "with")
    add_table(with_review.record.path)
    opened(SimpleNamespace(path=with_review.record.path, audit=with_review.audit), pairs=[(ITEM[0], ITEM[1])])
    line = json.loads(with_review.audit.path.read_text().splitlines()[0])
    assert line["event"] not in ("outcome", "decision", NOTE_READ_EVENT)
    assert _lines_reads(line, "test-client", "agent-one", "team-a") == set()


# --- add-table ------------------------------------------------------------------------------------------------------


def old_record(tmp_path):
    """A record made before reviews: changes, a hold and a note in it."""
    desk = Desk(tmp_path)
    assert propose(desk.ctx, 101)[0].allowed
    desk.held()
    with sqlite3.connect(desk.ctx.record.path) as conn:
        keep(conn, NoteRecord("a" * 64, "test-client", "team-a", "SKU1", "SITE1", "finding",
                              "2026-12-23T09:00:00+00:00", False, ()))
    return desk.ctx.record.path


def test_add_table_adds_only_the_table_and_is_safe_to_run_twice(tmp_path):
    path = old_record(tmp_path)
    before = dump_without_reviews(path)
    assert any("holds" in statement for statement in before) and any("note_records" in s for s in before)
    assert add_table(path) is True
    after_first = dump_without_reviews(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT value FROM meta WHERE key = 'reviews_schema_version'").fetchone() == ("1",)
        assert conn.execute("SELECT COUNT(*) FROM reviews").fetchone() == (0,)
    full = dump(path)
    assert add_table(path) is False
    assert dump(path) == full
    assert after_first == before == dump_without_reviews(path)
    HoldQueue.open(path)


def test_add_table_refuses_a_damaged_table_and_changes_nothing(tmp_path):
    path = old_record(tmp_path)
    version = "INSERT INTO meta VALUES ('reviews_schema_version', '{}')"
    for damage in ("CREATE TABLE reviews(id INTEGER)", version.format(1),
                   "CREATE TABLE reviews(id INTEGER); " + version.format(1),
                   f"{SCHEMA}; " + version.format(2), SCHEMA):
        with sqlite3.connect(path) as conn:
            conn.executescript(damage)
        before = dump(path)
        with pytest.raises(ReviewError):
            add_table(path)
        assert dump(path) == before
        with sqlite3.connect(path) as conn:
            conn.executescript("DROP TABLE IF EXISTS reviews; DELETE FROM meta WHERE key = 'reviews_schema_version'")


def test_add_table_never_creates_a_record(tmp_path):
    with pytest.raises(RecordError):
        add_table(tmp_path / "none.sqlite")
    assert not (tmp_path / "none.sqlite").exists()


def test_create_stores_makes_the_table(tmp_path):
    settings = make_settings(tmp_path / "new" / "changes.sqlite")
    create_stores(settings)
    assert reviews_in(settings.record_path) == []
    with sqlite3.connect(settings.record_path) as conn:
        assert conn.execute("SELECT value FROM meta WHERE key = 'reviews_schema_version'").fetchone() == ("1",)
    HoldQueue.open(settings.record_path)


def reviews_in(path):
    with sqlite3.connect(path) as conn:
        return read_reviews(conn, "test-client")


# --- The command ----------------------------------------------------------------------------------------------------


@pytest.fixture
def cli(world, capsys):
    def settings_file(**changes):
        doc = {
            "client": "test-client", "ordering_interval_days": 7, "run_length": "calendar_month", "timezone": "UTC",
            "history_days": 365, "record_path": str(world.path), "audit_path": str(world.audit.path),
            "shelf_life_divisor": 3, "channel_space_days": {"RETAIL": "no_limit"}, "max_data_age_days": 31,
            "linked_values": {"reorder_point": "lead_time"}, "approvers": [PLANNER, OTHER_PLANNER],
            "max_hold_age_hours": 24, **LABEL_SETTINGS, **changes,
        }
        path = world.folder / "client.yaml"
        path.write_text(yaml.safe_dump(doc))
        return str(path)

    def run(*argv, now=DEC_2026, **changes):
        clock = None if now is None else (now if callable(now) else lambda: now)
        code = main(["--client", settings_file(**changes), *argv], clock=clock)
        out, err = capsys.readouterr()
        return code, out, err

    return run


OPEN = ("open", "--agents", str(AGENTS_FILE), "--team", "quillmere-review", "--as", PLANNER)


def test_open_list_and_close_from_the_command(world, cli):
    code, out, err = cli(*OPEN, "--item", "SKU1", "SITE1", "--item", "SKU2", "SITE2", "--hours", "2")
    assert (code, err) == (0, "") and out == (
        "review 1 opened for team quillmere-review on 2 item(s) until 2026-12-23T11:00:00+00:00; "
        "close it with: close 1 --as NAME\n")
    assert cli("list") == (0, "#1  open  team quillmere-review  until 2026-12-23T11:00:00+00:00  by demo-planner-1  "
                           "SKU1 at SITE1, SKU2 at SITE2\n", "")
    assert "expired, not closed" in cli("list", now=DEC_2026 + 3 * HOUR)[1]
    assert cli("close", "1", "--as", OTHER_PLANNER, now=DEC_2026 + HOUR) == (0, "review 1 is closed\n", "")
    code, out, _ = cli("close", "1", "--as", OTHER_PLANNER, now=DEC_2026 + 2 * HOUR)
    assert code == 0 and "already closed at 2026-12-23T10:00:00+00:00 by demo-planner-2; nothing changed" in out
    assert cli("list") == (0, "no open reviews\n", "")
    assert [line["event"] for line in lines(world)] == ["review_opened", "review_closed"]


LATER = timedelta(minutes=5)


def test_the_command_opens_a_review_at_the_time_the_lock_was_granted(world, cli, monkeypatch):
    clock = Clock()
    with waits_for_the_lock(monkeypatch, clock, LATER):
        assert cli(*OPEN, "--item", "SKU1", "SITE1", now=clock)[0] == 0
    [row] = rows(world)
    assert row[4:6] == ((DEC_2026 + LATER).isoformat(), (DEC_2026 + LATER + HOUR).isoformat())


def test_the_command_closes_a_review_at_the_time_the_lock_was_granted(world, cli, monkeypatch):
    opened(world)
    clock = Clock()
    with waits_for_the_lock(monkeypatch, clock, LATER):
        assert cli("close", "1", "--as", PLANNER, now=clock)[0] == 0
    assert rows(world)[0][7] == (DEC_2026 + LATER).isoformat()


def test_the_launcher_opens_and_closes_at_the_time_each_lock_was_granted(world, cli, monkeypatch):
    clock = Clock()
    with waits_for_the_lock(monkeypatch, clock, LATER):
        code, _, _ = cli("run", "--agents", str(AGENTS_FILE), "--team", "quillmere-review", "--as", PLANNER,
                         "--item", "SKU1", "SITE1", "--", sys.executable, "-c", "pass", now=clock)
    assert code == 0
    [row] = rows(world)
    assert (row[4], row[7]) == ((DEC_2026 + LATER).isoformat(), (DEC_2026 + 2 * LATER).isoformat())


def test_the_command_refuses_and_writes_nothing(world, cli):
    item = ("--item", "SKU1", "SITE1")
    for argv in (("open", "--agents", str(AGENTS_FILE), "--team", "no-team", "--as", PLANNER, *item),
                 (*OPEN, *item, "--hours", "25"), (*OPEN, *item, "--hours", "1.5"),
                 (*OPEN, "--item", "", "SITE1"), (*OPEN,),
                 ("open", "--agents", str(AGENTS_FILE), "--team", "quillmere-review", "--as", "Quillmere-Verifier",
                  "--item", "SKU1", "SITE1"), ("close", "9", "--as", PLANNER)):
        code, out, err = cli(*argv)
        assert code == 1 and out == "" and err.startswith("error: "), argv
    assert rows(world) == [] and lines(world) == []


def test_the_command_escapes_what_it_shows(world, cli):
    cli(*OPEN, "--item", "SK\nU1", "SI\u202eTE")
    out = cli("list")[1]
    assert out.count("\n") == 1 and "SK\\u000aU1" in out and "SI\\u202eTE" in out


def test_the_command_adds_the_table_once(tmp_path, capsys):
    ctx = context(tmp_path)  # no reviews table yet
    doc = yaml.safe_load((REPO_DIR / "guard" / "clients" / "quillmere.yaml").read_text())
    doc |= {"record_path": str(ctx.record.path), "audit_path": str(ctx.audit.path)}
    path = tmp_path / "client.yaml"
    path.write_text(yaml.safe_dump(doc))
    assert main(["--client", str(path), "add-table"]) == 0
    assert "added the reviews table" in capsys.readouterr().out
    assert main(["--client", str(path), "add-table"]) == 0
    assert "already has it; nothing changed" in capsys.readouterr().out
    doc["record_path"] = str(tmp_path / "none.sqlite")
    path.write_text(yaml.safe_dump(doc))
    assert main(["--client", str(path), "add-table"]) == 1
    assert not (tmp_path / "none.sqlite").exists()


def test_times_come_from_the_client_clock_with_its_offset(world, cli):
    code, out, err = cli(*OPEN, "--item", "SKU1", "SITE1", now=None, synthetic_data=True, clock_offset_days=3)
    assert code == 0, err
    (review,) = reviews_of(world)
    expected = datetime.now(timezone.utc) + timedelta(days=3)
    assert abs(review.opened_at - expected) < timedelta(minutes=1) and review.expires_at - review.opened_at == HOUR
    assert lines(world)[-1]["clock_offset_days"] == 3


def test_the_roster_needs_no_token_and_names_agents_and_teams():
    roster = read_roster(AGENTS_FILE)
    assert ("quillmere-review-agent", "quillmere-review") in roster and len(roster) == 4
