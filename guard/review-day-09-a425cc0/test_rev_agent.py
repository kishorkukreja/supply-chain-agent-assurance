import os, subprocess, sys, shutil
from pathlib import Path
import pytest
from agent.tests.test_run_handling import *  # noqa
from agent.tests.test_run_handling import review, spawn, wait_until, READ  # noqa
for _n in [n for n in list(globals()) if n.startswith("test_")]:
    del globals()[_n]
import agent.tests.test_scheduled as ts
REPO = Path(__file__).resolve().parents[2]

@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_second_process_through_a_link_is_refused(review, kind):
    one = review([READ, "Done."])
    one.guard.delays["get_policy"] = [15]
    proc = spawn(one)
    wait_until(lambda: one.guard.calls != [])
    real = one.state
    link = real.with_name("link.sqlite")
    (os.symlink if kind == "symlink" else os.link)(real, link)
    one.state = link
    try:
        refused = one.process("rev-1")
        assert refused.returncode == 7, (refused.returncode, refused.stdout[-600:], refused.stderr[-300:], one.guard.calls)
    finally:
        proc.kill(); proc.wait()

def test_full_stdout_is_not_success(review):
    one = review(["Done."])
    cmd = None
    real = subprocess.run
    def run(*a, **k):
        k.pop("capture_output", None)
        with open("/dev/full", "w") as full:
            return real(*a, **{**k, "stdout": full, "stderr": subprocess.PIPE})
    subprocess.run = run
    try: p = one.process()
    finally: subprocess.run = real
    assert p.returncode != 0, p.stderr

def test_install_refuses_python_that_needs_shell_pythonpath(tmp_path):
    import yaml
    bare = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(bare)], check=True)
    py = str(bare / "bin/python")
    site = str(Path(yaml.__file__).parents[1])
    for n in ("env", "tok"): (tmp_path / n).write_text("")
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "cfg"), "PATH": os.environ["PATH"], "PYTHON": py, "PYTHONPATH": site}
    p = subprocess.run([str(REPO / "agent/schedule/install.sh"), str(tmp_path/"env"), str(tmp_path/"tok")], env=env, capture_output=True, text=True)
    unit = subprocess.run([py, "-c", "import guard.reviews"], cwd=REPO, env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
    assert unit.returncode != 0
    assert p.returncode != 0, "installed, but as the unit runs it: " + unit.stderr.splitlines()[-1]
