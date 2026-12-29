import json, os, pty, shlex, signal, subprocess, sys, time, shutil
import pytest
from guard.reviews import main, close_review
from guard.settings import REPO_DIR
from guard.tests.test_review_run import *  # noqa
from guard.tests.test_review_run import world, READY_THEN, PRELUDE  # noqa
for _n in [n for n in list(globals()) if n.startswith("test_")]:
    del globals()[_n]
pytestmark = pytest.mark.real_reviews

@pytest.mark.parametrize("number", [signal.SIGQUIT, signal.SIGUSR1])
def test_other_deadly_signal_closes_review(world, number, tmp_path):
    pidf = tmp_path / "pid"
    run = launch(world, python(PRELUDE + "import os,time; open(sys.argv[1],'w').write(str(os.getpid())); print('ready',flush=True); time.sleep(50)", str(pidf)))
    assert run.line() == "ready"
    run.proc.send_signal(number)
    try:
        code = run.proc.wait(10)
        time.sleep(.3)
        pid = int(pidf.read_text())
        alive = os.path.exists(f"/proc/{pid}") and "Z" not in open(f"/proc/{pid}/stat").read().split()[2]
        assert (reviews(world)[0].closed_by, alive) == (PERSON, False), f"launcher {code}"
    finally:
        run.watchdog.cancel()
        try: os.kill(int(pidf.read_text()), 9)
        except OSError: pass

def test_command_reads_terminal(world, tmp_path):
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(REPO_DIR)
        os.execv(sys.executable, [sys.executable, "-m", "guard.reviews", *run_args(world), "--",
                 *python(PRELUDE + "print('ready',flush=True); print('got', sys.stdin.readline().strip(), flush=True)")])
    out = b""
    def until(word, secs):
        nonlocal out
        import select
        end = time.time() + secs
        while time.time() < end and word not in out:
            if select.select([fd], [], [], .2)[0]:
                try: out += os.read(fd, 4096)
                except OSError: break
        return word in out
    try:
        assert until(b"ready", 20)
        os.write(fd, b"hello\n")
        got = until(b"got hello", 5)
        os.write(fd, b"\x03")
        ended = False
        for _ in range(50):
            if os.waitpid(pid, os.WNOHANG)[0]: ended = True; break
            time.sleep(.1)
        assert (got, ended) == (True, True), (out, reviews(world)[0].closed_at)
    finally:
        subprocess.run(["pkill", "-9", "-s", str(pid)])

def test_exit_code_when_stderr_reader_gone(world):
    r, w = os.pipe(); os.close(r)
    p = subprocess.run([sys.executable, "-m", "guard.reviews", *run_args(world), "--", *python("raise SystemExit(0)")], cwd=REPO_DIR, stderr=w, stdout=subprocess.PIPE)
    assert (p.returncode, p.stdout, reviews(world)[0].closed_by) == (0, b"", PERSON)

def test_nohup(world):
    run_ = [sys.executable, "-m", "guard.reviews", *run_args(world), "--", *python(PRELUDE + "print('ready',flush=True); sys.stdin.readline()")]
    p = subprocess.Popen(["nohup", *run_], cwd=REPO_DIR, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert p.stdout.readline() == "ready\n"
    p.send_signal(signal.SIGHUP); time.sleep(.5)
    try: p.communicate("go\n", timeout=20)
    except BrokenPipeError: pass
    assert p.returncode == 0

@pytest.mark.parametrize("folder, person", [("José", PERSON), ("a\\b", PERSON), ("plain", "-bob")])
def test_printed_close_command_works(world, tmp_path, folder, person, capfd):
    d = tmp_path / folder; d.mkdir()
    cf = d / "client.yaml"; shutil.copy(world.client_file, cf)
    world.client_file = cf
    argv = run_args(world, person=person)
    argv[-2:] = [f"--as={person}"]
    away = world.audit.with_suffix(".away")
    p = subprocess.run([sys.executable, "-m", "guard.reviews", *argv, "--", "mv", str(world.audit), str(away)], cwd=REPO_DIR, capture_output=True, text=True)
    assert p.returncode != 0
    away.rename(world.audit)
    line = next(l for l in p.stderr.splitlines() if "close it with: " in l).split("close it with: ")[1]
    q = subprocess.run(["bash", "-c", line.replace("python", sys.executable, 1)], cwd=REPO_DIR, capture_output=True, text=True)
    assert q.returncode == 0, (line, q.stderr)

def test_control_ctrl_c_ends_a_command_that_does_not_read(world):
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(REPO_DIR)
        os.execv(sys.executable, [sys.executable, "-m", "guard.reviews", *run_args(world), "--",
                 *python(PRELUDE + "import time; print('ready',flush=True); time.sleep(40)")])
    out = b""
    while b"ready" not in out: out += os.read(fd, 999)
    os.write(fd, b"\x03")
    for _ in range(50):
        if os.waitpid(pid, os.WNOHANG)[0]: break
        time.sleep(.1)
    else: subprocess.run(["pkill","-9","-s",str(pid)]); pytest.fail("hung")
    assert reviews(world)[0].closed_by == PERSON
