"""Day 09: `python -m guard.reviews ... run ... -- command`. It opens a review, runs the command, closes that review.

The launcher and the commands here are real processes (sys.executable -c scripts). A script says it is ready by
printing a line and waits for a line on its input, so no test waits for a fixed time. Every process has a watchdog that
kills it, so a broken test ends instead of hanging."""
import itertools
import json
import os
import pty
import select
import shlex
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import yaml

import guard.review_run
from guard.audit import AuditLog
from guard.change_record import ChangeRecord
from guard.read_record import add_tables
from guard.review_run import SIGNALS, Relay, run_in_review
from guard.reviews import add_table, close_review, main, open_at, open_review, read_reviews, read_roster
from guard.settings import REPO_DIR
from guard.tests.helpers import LABEL_SETTINGS

pytestmark = pytest.mark.real_reviews

CLIENT, TEAM = "test-client", "quillmere-review"
PERSON, OTHER = "demo-planner-1", "demo-planner-2"
AGENTS_FILE = REPO_DIR / "guard" / "agents" / "quillmere.yaml"
ITEM = ("SKU1", "SITE1")
WAIT = 60  # seconds; the most any test waits for a process
NEVER = "__never_started__"

PRELUDE = "import signal, sys; signal.alarm(60)\n"  # a script that is left behind ends by itself
READY_THEN = PRELUDE + 'print("ready", flush=True); sys.stdin.readline(); sys.exit(int(sys.argv[1]))'
NOTES_SIGNALS = PRELUDE + """
import os
log, code = sys.argv[1], int(sys.argv[2])
def note(number, frame):
    with open(log, "a") as out:
        out.write(f"{number}\\n")
    os.write(1, f"got {number}\\n".encode())  # print() here could meet the print of "ready" half way
for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(number, note)
print("ready", flush=True)
sys.stdin.readline()
sys.exit(code)
"""
REPORTS_ITSELF = PRELUDE + """
import json, os
print(json.dumps({"argv": sys.argv[1:], "env": dict(os.environ), "fds": sorted(os.listdir("/proc/self/fd"))}))
"""
WRITES_A_FILE = PRELUDE + "open(sys.argv[1], 'w').write('started')"


def python(script: str, *args: str) -> list[str]:
    return [sys.executable, "-c", script, *args]


@pytest.fixture
def world(tmp_path):
    record, audit = tmp_path / "changes.sqlite", tmp_path / "audit.jsonl"
    ChangeRecord.create(record)
    AuditLog.create(audit)
    add_table(record)
    add_tables(record)
    doc = {
        "client": CLIENT, "ordering_interval_days": 7, "run_length": "calendar_month", "timezone": "UTC",
        "history_days": 365, "record_path": str(record), "audit_path": str(audit), "shelf_life_divisor": 3,
        "channel_space_days": {"RETAIL": "no_limit"}, "max_data_age_days": 31,
        "linked_values": {"reorder_point": "lead_time"}, "approvers": [PERSON, OTHER], "max_hold_age_hours": 24,
        **LABEL_SETTINGS,
    }
    client_file = tmp_path / "client.yaml"
    client_file.write_text(yaml.safe_dump(doc))
    return SimpleNamespace(folder=tmp_path, path=record, audit=audit, client_file=client_file)


def reviews(world):
    with sqlite3.connect(world.path) as conn:
        return read_reviews(conn, CLIENT)


def audit_events(world):
    return [json.loads(line)["event"] for line in world.audit.read_text(encoding="ascii").splitlines()]


def run_args(world, *, items=(ITEM,), team=TEAM, person=PERSON, extra=()):
    item_args = [part for sku, site in items for part in ("--item", sku, site)]
    return ["--client", str(world.client_file), "run", "--agents", str(AGENTS_FILE), "--team", team, *item_args,
            "--as", person, *extra]


def another_review(world, *, pairs=(("SKU9", "SITE9"),), team=TEAM):
    return open_review(world.path, AuditLog.open(world.audit), read_roster(AGENTS_FILE), client=CLIENT, team=team,
                       pairs=pairs, hours=1, person=OTHER, now=datetime.now(timezone.utc))


# --- A real launcher process --------------------------------------------------------------------------------------


class Launched:
    """The launcher as a process. Its stdin and stdout are pipes; its stderr is a file, read at the end."""
    count = itertools.count()

    def __init__(self, world, argv, env=None):
        self.stderr_path = world.folder / f"launcher-stderr-{next(self.count)}.txt"
        with self.stderr_path.open("w") as err:
            self.proc = subprocess.Popen(
                [sys.executable, "-m", "guard.reviews", *argv], cwd=REPO_DIR, env=env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=err, text=True, start_new_session=True)  # no terminal, as in a job
        self.watchdog = threading.Timer(WAIT, self.proc.kill)
        self.watchdog.start()

    def line(self) -> str:
        found = self.proc.stdout.readline()
        assert found, "the launcher's output ended before the line the test waits for\n" + self.stderr_path.read_text()
        return found.strip()

    def say(self, text: str = "go\n") -> None:
        self.proc.stdin.write(text)
        self.proc.stdin.flush()

    def end(self) -> tuple[int, str, str]:
        """Close its input, wait for it, and return its code, the rest of its output and its stderr."""
        try:
            self.proc.stdin.close()
            code = self.proc.wait(timeout=WAIT)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            pytest.fail("the launcher did not end")
        finally:
            self.watchdog.cancel()
        return code, self.proc.stdout.read(), self.stderr_path.read_text()


def launch(world, command, env=None, **options) -> Launched:
    """`options` are those of run_args."""
    return Launched(world, [*run_args(world, **options), "--", *command], env)


def finish(world, command, **options) -> tuple[int, str, str]:
    return launch(world, command, **options).end()


def test_the_review_closes_when_the_command_ends(world):
    run = launch(world, python(READY_THEN, "0"), extra=("--hours", "2"))
    assert run.line() == "ready"
    (inside,) = reviews(world)  # seen from the record, while the command runs
    assert (inside.team, inside.pairs, inside.opened_by, inside.closed_at) == (TEAM, (ITEM,), PERSON, None)
    assert inside.expires_at - inside.opened_at == timedelta(hours=2)
    assert open_at(reviews(world), TEAM, datetime.now(timezone.utc)) == [inside]
    assert audit_events(world) == ["review_opened"]
    run.say()
    code, out, err = run.end()
    assert (code, out) == (0, "")
    (after,) = reviews(world)
    assert (after.id, after.closed_by) == (inside.id, PERSON) and after.closed_at >= after.opened_at
    assert audit_events(world) == ["review_opened", "review_closed"]
    assert f"review #{inside.id} opened" in err and f"review #{inside.id} closed" in err


def test_one_hour_is_the_default(world):
    run = launch(world, python(READY_THEN, "0"))
    run.line()
    (inside,) = reviews(world)
    run.say()
    assert run.end()[0] == 0 and inside.expires_at - inside.opened_at == timedelta(hours=1)


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP], ids=lambda n: n.name)
def test_a_signal_reaches_the_command_once_and_the_launcher_waits_for_it(world, number, tmp_path):
    log = tmp_path / "signals.txt"
    run = launch(world, python(NOTES_SIGNALS, str(log), "7"))
    assert run.line() == "ready"
    run.proc.send_signal(number)
    assert run.line() == f"got {int(number)}"  # the command has it
    assert run.proc.poll() is None  # the launcher keeps waiting: it never ends the command
    assert reviews(world)[0].closed_at is None  # and the review stays open until the command ends
    run.say()  # the command ends in its own time, with its own code
    code, _, err = run.end()
    assert code == 7
    assert log.read_text().split() == [str(int(number))]  # once
    assert reviews(world)[0].closed_by == PERSON
    assert audit_events(world) == ["review_opened", "review_closed"]
    assert "closed" in err


@pytest.mark.parametrize("script, expected", [
    ("sys.exit(0)", 0), ("sys.exit(3)", 3),
    ("import os; os.kill(os.getpid(), signal.SIGTERM)", 128 + signal.SIGTERM),
    ("import os; os.kill(os.getpid(), signal.SIGKILL)", 128 + signal.SIGKILL),
], ids=["0", "3", "killed by SIGTERM", "killed by SIGKILL"])
def test_the_exit_code_of_the_command_is_kept_and_the_review_is_closed(world, script, expected):
    code, out, _ = finish(world, python(PRELUDE + script))
    assert (code, out) == (expected, "")
    assert reviews(world)[0].closed_by == PERSON
    assert audit_events(world) == ["review_opened", "review_closed"]


def test_only_its_own_review_is_closed(world):
    before = another_review(world)
    opens_one_more = PRELUDE + (
        "import subprocess\n"
        f"subprocess.run([sys.executable, '-m', 'guard.reviews', '--client', {str(world.client_file)!r}, 'open', "
        f"'--agents', {str(AGENTS_FILE)!r}, '--team', {TEAM!r}, '--item', 'SKU8', 'SITE8', '--as', {OTHER!r}], "
        f"cwd={str(REPO_DIR)!r}, check=True)\n")
    code, _, _ = finish(world, python(opens_one_more))
    assert code == 0
    first, ours, later = reviews(world)
    assert (first.id, first.closed_at) == (before.id, None)
    assert (ours.pairs, ours.closed_by) == ((ITEM,), PERSON)
    assert (later.pairs, later.closed_at) == ((("SKU8", "SITE8"),), None)


@pytest.mark.parametrize("what, expected", [("not found", 127), ("not executable", 126), ("a folder", 126)])
def test_a_command_that_cannot_start_closes_the_review(world, tmp_path, what, expected):
    plain = tmp_path / "plain.txt"
    plain.write_text("not a program")
    command = {"not found": "/no/such/command", "not executable": str(plain), "a folder": str(tmp_path)}[what]
    code, out, err = finish(world, [command])
    assert (code, out) == (expected, "") and "cannot start" in err
    assert reviews(world)[0].closed_by == PERSON
    assert audit_events(world) == ["review_opened", "review_closed"]


def break_version(world):
    with sqlite3.connect(world.path) as conn:
        conn.execute("DELETE FROM meta WHERE key = 'reviews_schema_version'")


def drop_table(world):
    with sqlite3.connect(world.path) as conn:
        conn.execute("DROP TABLE reviews")


@pytest.mark.parametrize("fault", [
    {"team": "no-such-team"}, {"person": "Quillmere-Verifier"}, {"damage": break_version}, {"damage": drop_table}],
    ids=["unknown team", "an agent's name", "damaged table", "missing table"])
def test_a_review_that_cannot_be_opened_never_starts_the_command(world, tmp_path, fault):
    marker = tmp_path / "started"
    if "damage" in fault:
        fault["damage"](world)
    options = {key: value for key, value in fault.items() if key != "damage"}
    code, out, err = finish(world, python(WRITES_A_FILE, str(marker)), **options)
    assert (code, out) == (1, "") and err.startswith("error: ")  # the launcher said nothing else
    assert not marker.exists()
    assert audit_events(world) == []
    if "damage" not in fault:
        assert reviews(world) == []


@pytest.mark.parametrize("exit_code, expected", [(0, 0), (5, 5)])
def test_a_review_closed_by_someone_else_meanwhile_is_fine(world, exit_code, expected):
    run = launch(world, python(READY_THEN, str(exit_code)))
    run.line()
    (inside,) = reviews(world)
    close_review(world.path, AuditLog.open(world.audit), client=CLIENT, review_id=inside.id, person=OTHER,
                 now=datetime.now(timezone.utc))
    run.say()
    code, _, err = run.end()
    assert code == expected and "already closed by someone else" in err
    assert reviews(world)[0].closed_by == OTHER  # the launcher changed nothing
    assert audit_events(world) == ["review_opened", "review_closed"]


@pytest.mark.parametrize("exit_code, expected", [(0, 1), (3, 3)], ids=["the command's 0 becomes 1", "its 3 is kept"])
def test_a_review_that_cannot_be_closed_is_reported_and_the_code_is_kept(world, exit_code, expected):
    drops_the_table = PRELUDE + (
        f"import sqlite3; db = sqlite3.connect({str(world.path)!r}); db.execute('DROP TABLE reviews'); db.commit(); "
        f"db.close(); sys.exit({exit_code})")
    code, out, err = finish(world, python(drops_the_table))
    assert (code, out) == (expected, "")
    assert "review #1 could not be closed" in err and "stays open until " in err and "+00:00" in err
    how = f"python -m guard.reviews --client {shlex.quote(str(world.client_file))} close 1 --as={PERSON}"
    assert f"close it with: {how}" in err
    assert audit_events(world) == ["review_opened"]


@pytest.mark.parametrize("number", [signal.SIGQUIT, signal.SIGUSR1, signal.SIGUSR2], ids=lambda n: n.name)
def test_a_signal_the_command_does_not_handle_ends_the_command_and_not_the_launcher(world, number):
    run = launch(world, python(PRELUDE + "print('ready', flush=True); sys.stdin.readline()"))
    assert run.line() == "ready"
    run.proc.send_signal(number)
    code, _, err = run.end()
    assert code == 128 + number  # the command died of it and the launcher reported that, so it was not killed itself
    assert reviews(world)[0].closed_by == PERSON and "closed" in err


def process_state(pid: int) -> str:
    with open(f"/proc/{pid}/stat") as stat:
        return stat.read().rsplit(")", 1)[1].split()[0]


def test_a_stopped_command_is_continued_so_that_it_acts_on_the_signal(world):
    run = launch(world, python(PRELUDE + "import os; print(os.getpid(), flush=True); sys.stdin.readline()"))
    pid = int(run.line())
    try:
        os.kill(pid, signal.SIGSTOP)
        end = time.monotonic() + WAIT
        while process_state(pid) != "T":
            assert time.monotonic() < end
            time.sleep(0.05)
        run.proc.send_signal(signal.SIGTERM)
        code, _, _ = run.end()
        assert code == 128 + signal.SIGTERM
    finally:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def test_a_signal_that_was_ignored_at_the_start_stays_ignored_and_the_command_inherits_it(world):
    command = ["nohup", sys.executable, "-m", "guard.reviews", *run_args(world), "--",
               *python(PRELUDE + "print('ready', flush=True); sys.stdin.readline()")]
    proc = subprocess.Popen(command, cwd=REPO_DIR, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, start_new_session=True)
    watchdog = threading.Timer(WAIT, proc.kill)
    watchdog.start()
    try:
        assert proc.stdout.readline() == "ready\n"
        proc.send_signal(signal.SIGHUP)
        with pytest.raises(subprocess.TimeoutExpired):
            proc.wait(timeout=1)  # a launcher that took the signal would pass it on and end the command at once
        proc.stdin.write("go\n")
        proc.stdin.close()
        assert proc.wait(timeout=WAIT) == 0
    finally:
        watchdog.cancel()
        proc.kill()
    assert reviews(world)[0].closed_by == PERSON


class OnATerminal:
    """The launcher as the foreground process of a pseudo terminal. It is killed, with all it started, at the end."""

    def __init__(self, world, command):
        self.pid, self.fd = pty.fork()
        if self.pid == 0:  # the child: its own session, with the terminal as its controlling terminal
            os.chdir(REPO_DIR)
            os.execv(sys.executable, [sys.executable, "-m", "guard.reviews", *run_args(world), "--", *command])
        self.seen = b""

    def wait_for(self, word: bytes) -> None:
        end = time.monotonic() + WAIT
        while word not in self.seen:
            assert time.monotonic() < end, self.seen
            if select.select([self.fd], [], [], 0.2)[0]:
                try:
                    self.seen += os.read(self.fd, 4096)
                except OSError:
                    assert word in self.seen, self.seen
                    return

    def write(self, data: bytes) -> None:
        os.write(self.fd, data)

    def exit_code(self) -> int:
        end = time.monotonic() + WAIT
        while time.monotonic() < end:
            done, status = os.waitpid(self.pid, os.WNOHANG)
            if done:
                return os.waitstatus_to_exitcode(status)
            time.sleep(0.05)
        pytest.fail(f"the launcher did not end: {self.seen!r}")

    def kill(self) -> None:
        subprocess.run(["pkill", "-9", "-s", str(self.pid)], check=False)  # everything in its session
        try:
            os.waitpid(self.pid, 0)
        except ChildProcessError:
            pass
        os.close(self.fd)


def test_a_command_in_a_terminal_can_read_it(world):
    terminal = OnATerminal(world, python(PRELUDE + "print('ready', flush=True); print('got', sys.stdin.readline().strip())"))
    try:
        terminal.wait_for(b"ready")
        terminal.write(b"hello\n")
        terminal.wait_for(b"got hello")  # a command in the background of the terminal is stopped when it reads
        assert terminal.exit_code() == 0
    finally:
        terminal.kill()
    assert reviews(world)[0].closed_by == PERSON


def test_ctrl_c_in_a_terminal_ends_a_command_that_is_not_reading(world):
    terminal = OnATerminal(world, python(PRELUDE + "import time; print('ready', flush=True); time.sleep(50)"))
    try:
        terminal.wait_for(b"ready")
        terminal.write(b"\x03")
        assert terminal.exit_code() == 128 + signal.SIGINT
    finally:
        terminal.kill()
    assert reviews(world)[0].closed_by == PERSON


def test_ctrl_c_in_a_terminal_reaches_the_command_once(world, tmp_path):
    log = tmp_path / "signals.txt"
    terminal = OnATerminal(world, python(NOTES_SIGNALS, str(log), "0"))
    try:
        terminal.wait_for(b"ready")
        terminal.write(b"\x03")
        terminal.wait_for(b"got 2")
        time.sleep(0.5)  # a second copy, if the launcher passed it on too, comes within this time
        terminal.write(b"\n")
        assert terminal.exit_code() == 0
    finally:
        terminal.kill()
    assert log.read_text().split() == [str(int(signal.SIGINT))]


@pytest.mark.parametrize("folder, person", [
    ("plain", PERSON), ("José", "-bob"), ("a\\b", "o'brien"), ("it's", "a\u200bb\\c")],
    ids=["plain", "a dash first and a non-ASCII folder", "a quote and a backslash", "an invisible character"])
def test_the_printed_close_command_works_when_pasted_into_bash_and_shows_no_raw_control_character(
        world, tmp_path, folder, person):
    inside = tmp_path / folder
    inside.mkdir()
    client_file = inside / "client.yaml"
    client_file.write_bytes(world.client_file.read_bytes())
    world.client_file = client_file
    argv = run_args(world)
    argv[-2:] = [f"--as={person}"]
    away = world.audit.with_suffix(".away")
    # The audit log is gone when the review is to be closed, so the close fails and the line is printed.
    code, _, err = Launched(world, [*argv, "--", "mv", str(world.audit), str(away)]).end()
    assert code == 1
    away.rename(world.audit)
    line = next(line for line in err.splitlines() if "close it with: " in line).split("close it with: ", 1)[1]
    assert all(character.isprintable() for character in line)
    assert "\u200b" not in line
    pasted = subprocess.run(["bash", "-c", line.replace("python", sys.executable, 1)], cwd=REPO_DIR,
                            capture_output=True, text=True, timeout=WAIT)
    assert pasted.returncode == 0, (line, pasted.stderr)
    assert reviews(world)[0].closed_by == person


# --- A signal before the command starts, and the handlers ---------------------------------------------------------


@pytest.mark.parametrize("number", [signal.SIGHUP, signal.SIGQUIT, signal.SIGUSR2], ids=lambda n: n.name)
def test_a_signal_before_the_command_starts_means_it_never_starts_and_the_review_is_closed(
    world, tmp_path, monkeypatch, number,
):
    marker, seen, started = tmp_path / "started", [], []
    monkeypatch.setattr(guard.review_run.subprocess, "Popen", lambda *args, **more: started.append(args))
    before = {number: signal.getsignal(number) for number in SIGNALS}

    def open_it():
        review = another_review(world, pairs=(ITEM,))
        signal.raise_signal(number)  # it comes after the review is open and before the command starts
        return review

    def close_it(review):
        seen.append(review.id)
        return close_review(world.path, AuditLog.open(world.audit), client=CLIENT, review_id=review.id, person=PERSON,
                            now=datetime.now(timezone.utc))

    code = run_in_review(python(WRITES_A_FILE, str(marker)), open_it, close_it, lambda review: "close it")
    assert code == 128 + number and started == [] and not marker.exists()
    assert seen == [1] and reviews(world)[0].closed_by == PERSON
    assert {number: signal.getsignal(number) for number in before} == before  # the earlier handlers are back


def test_a_signal_that_comes_before_the_child_is_known_is_sent_on_when_it_is():
    relay = Relay()
    relay(signal.SIGTERM, None)  # no child yet
    child = subprocess.Popen(python(PRELUDE + "sys.stdin.readline()"), stdin=subprocess.PIPE)
    try:
        relay.adopt(child)
        assert child.wait(timeout=WAIT) == -signal.SIGTERM
    finally:
        child.kill()
    assert relay.early == []


# --- The items ----------------------------------------------------------------------------------------------------


def items_file(folder, doc, name="items.json"):
    path = folder / name
    path.write_text(doc if isinstance(doc, str) else json.dumps(doc))
    return path


def run_main(world, file, capfd, *command):
    argv = ["--client", str(world.client_file), "run", "--agents", str(AGENTS_FILE), "--team", TEAM,
            "--items-file", str(file), "--as", PERSON, "--", *(command or python(PRELUDE + "sys.exit(0)"))]
    code = main(argv)
    out, err = capfd.readouterr()
    return code, out, err


def test_an_items_file_gives_the_items_and_is_read_once_before_the_review_opens(world, tmp_path, capfd):
    file = items_file(tmp_path, {"request": "ignored", "items": [
        {"sku": "A1", "site": "S1", "note": "ignored"}, {"sku": "A2", "site": "S1"}]})
    rewrites = PRELUDE + f"open({str(file)!r}, 'w').write('not json')"
    code, out, err = run_main(world, file, capfd, *python(rewrites))
    assert (code, out) == (0, "")
    (review,) = reviews(world)
    assert review.pairs == (("A1", "S1"), ("A2", "S1")) and review.closed_by == PERSON


BAD_FILES = {
    "not json": "{", "a list": "[]", "no items": {"request": "x"}, "items is not a list": {"items": {"sku": "A"}},
    "empty items": {"items": []}, "an item is text": {"items": ["A1 S1"]},
    "no sku": {"items": [{"site": "S1"}]}, "no site": {"items": [{"sku": "A1"}]},
    "sku is a number": {"items": [{"sku": 1, "site": "S1"}]}, "site is blank": {"items": [{"sku": "A1", "site": " "}]},
    "an item is listed twice": {"items": [{"sku": "A1", "site": "S1"}, {"sku": "A1", "site": "S1"}]},
    "a second item is bad": {"items": [{"sku": "A1", "site": "S1"}, {"sku": "A2"}]},
}


@pytest.mark.parametrize("doc", BAD_FILES.values(), ids=BAD_FILES.keys())
def test_a_bad_items_file_names_the_file_and_nothing_starts(world, tmp_path, capfd, doc):
    marker = tmp_path / "started"
    file = items_file(tmp_path, doc, "my-items.json")
    code, out, err = run_main(world, file, capfd, *python(WRITES_A_FILE, str(marker)))
    assert (code, out) == (1, "") and "my-items.json" in err
    assert not marker.exists() and reviews(world) == [] and audit_events(world) == []


def test_an_items_file_that_is_missing_or_not_text_is_refused(world, tmp_path, capfd):
    code, _, err = run_main(world, tmp_path / "missing.json", capfd)
    assert code == 1 and "missing.json" in err
    broken = tmp_path / "bytes.json"
    broken.write_bytes(b'{"items": [{"sku": "\xff", "site": "S"}]}')
    code, _, err = run_main(world, broken, capfd)
    assert code == 1 and "bytes.json" in err
    assert reviews(world) == []


# --- Nothing about the review reaches the command; the launcher's own lines are on stderr ---------------------------


def test_the_command_gets_nothing_about_the_review_and_the_launcher_prints_only_to_stderr(world):
    env = {**os.environ, "SOME_SETTING": "kept"}
    alone = subprocess.run(python(REPORTS_ITSELF, "one", "--two"), env=env, capture_output=True, text=True,
                           timeout=WAIT)
    code, out, err = finish(world, python(REPORTS_ITSELF, "one", "--two"), env=env)
    assert code == 0
    assert json.loads(out) == json.loads(alone.stdout)  # the same arguments, environment and open files as without it
    assert out.count("\n") == 1  # stdout is the command's one line and nothing else
    assert "review #1 opened" in err and "review #1 closed" in err


# --- The "--" rules -----------------------------------------------------------------------------------------------


def test_everything_after_the_first_double_dash_belongs_to_the_command(world, capfd):
    show_argv = python(PRELUDE + "import json; print(json.dumps(sys.argv[1:]))", "--hours", "9", "--as", "x", "--", "y")
    code = main([*run_args(world, extra=("--hours", "3")), "--", *show_argv])
    out, _ = capfd.readouterr()
    assert code == 0 and json.loads(out) == ["--hours", "9", "--as", "x", "--", "y"]
    (review,) = reviews(world)
    assert review.expires_at - review.opened_at == timedelta(hours=3)


@pytest.mark.parametrize("argv", [
    ("run", "--agents", str(AGENTS_FILE), "--team", TEAM, "--item", "A", "B", "--as", PERSON),
    ("run", "--agents", str(AGENTS_FILE), "--team", TEAM, "--item", "A", "B", "--as", PERSON, "--"),
    ("open", "--agents", str(AGENTS_FILE), "--team", TEAM, "--item", "A", "B", "--as", PERSON, "--", "true"),
    ("list", "--", "true"), ("close", "1", "--as", PERSON, "--", "true"), ("add-table", "--", "true"),
    ("run", "--agents", str(AGENTS_FILE), "--team", TEAM, "--as", PERSON, "--", "true"),
    ("run", "--agents", str(AGENTS_FILE), "--team", TEAM, "--item", "A", "B", "--items-file", "x.json", "--as", PERSON,
     "--", "true"),
], ids=["no --", "nothing after --", "open with --", "list with --", "close with --", "add-table with --",
        "no items", "both kinds of items"])
def test_the_double_dash_rules_and_the_item_choice(world, capfd, argv):
    code = main(["--client", str(world.client_file), *argv])
    out, err = capfd.readouterr()
    assert (code, out) == (1, "") and err.startswith("error: ")
    assert reviews(world) == [] and audit_events(world) == []
