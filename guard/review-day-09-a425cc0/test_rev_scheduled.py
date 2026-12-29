import os, subprocess, json, shutil
import pytest
from test_scheduled import scheduled, made, Model, Gate, MADE_UP, AGENT_DIR, REPO_DIR, TIMEOUT, wait_until  # noqa
from test_run_handling import NEVER_SETTLES

def test_scheduled_that_ends_with_no_result_is_not_success(scheduled, tmp_path):
    run = scheduled(Model(["unused"]), items=MADE_UP[:1])
    hook = tmp_path / "h.mjs"; hook.write_text(NEVER_SETTLES)
    env = dict(l.split("=", 1) for l in run.env.read_text().splitlines() if "=" in l)
    p = subprocess.run(["node", "--import", hook.as_uri(), str(AGENT_DIR/"scheduled.ts"), *run.command()[2:]], cwd=REPO_DIR,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), **env}, capture_output=True, text=True, timeout=TIMEOUT)
    assert p.returncode != 0, (p.returncode, p.stdout, p.stderr, run.statuses())

def test_start_refuses_a_state_file_a_scheduled_run_uses(scheduled, made, tmp_path):
    g1, g2 = Gate(made), Gate(made)
    run = scheduled(Model([g1, g2]), items=MADE_UP[:1])
    proc = run.spawn()
    try:
        wait_until(lambda: len(run.model.requests) == 1)
        [state] = run.state.glob("*/*.sqlite")
        s2 = run.settings.with_name("settings2.json")
        v = json.loads(run.settings.read_text()); v["spendLedger"] = str(tmp_path/"other.jsonl"); s2.write_text(json.dumps(v))
        cmd = [str(AGENT_DIR/"run.sh"), str(run.env), "--guard-url", run.guard.url, "--settings", str(s2), "--sku", "SKU-T1", "--site", "SITE-T1", "--request", "Review safety stock.", "--state", str(state), "--review-id", state.stem]
        two = subprocess.Popen(cmd, cwd=REPO_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try: code = two.wait(8)
        except subprocess.TimeoutExpired: code = "still running"
        n = len(run.model.requests)
        two.kill(); err = two.communicate()
        assert code == 7, (code, n, err)
    finally:
        proc.kill(); proc.wait()
