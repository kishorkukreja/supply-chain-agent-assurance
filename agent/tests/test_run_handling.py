"""How a review ends: limits, time, stops, retries, broken calls, compaction and the version record.

None of this is a control: the guard has to hold with all of it off.
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import subprocess
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable

import httpx2
import pytest

from guard.settings import REPO_DIR
from test_agent import AGENT_DIR, TIMEOUT, _LIVE_KEY, _LocalModelServer, _parse_output, _sse, _write_env_file
from test_checks import (
    PROPOSAL,
    SITE,
    SKU,
    PROMPT_BEFORE_THE_SKILL_FILE,
    Review,
    approve_skill,
    call,
    review,  # noqa: F401  (fixture)
    skill_sha,
    use_skill,
    write_skill,
)

READ = [call("get_policy", {"sku": SKU, "site": SITE})]
PROPOSE = [call("propose_policy_change", PROPOSAL)]


def set_to(**values: Any) -> Callable[[dict], None]:
    return lambda settings: settings.update(values)


def spawn(one: Review, review_id: str = "rev-1") -> subprocess.Popen[str]:
    return subprocess.Popen(one.command(review_id), cwd=REPO_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True)


def finish(proc: subprocess.Popen[str]) -> dict[str, Any]:
    stdout, stderr = proc.communicate(timeout=3 * TIMEOUT)
    return _parse_output(subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr))


def wait_until(done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 2 * TIMEOUT
    while not done():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


def ask_to_stop(state: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["node", str(AGENT_DIR / "stop.ts"), "--state", str(state)], capture_output=True,
                          text=True, timeout=TIMEOUT)


def ledger_lines(one: Review) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (one.tmp_path / "spend.jsonl").read_text().splitlines()]


# Settings

def test_the_shipped_settings_have_no_round_or_cost_limit() -> None:
    settings = json.loads((AGENT_DIR / "settings.json").read_text(encoding="utf-8"))
    assert [settings[key] for key in ("maxTurns", "maxCostInr", "dailyCostInr")] == ["no_limit"] * 3
    assert settings["reviewTimeoutMinutes"] == 15
    assert settings["retries"] == {"model": 2, "read": 2}
    assert settings["maxBrokenToolCalls"] == 3


@pytest.mark.parametrize("key, value", [
    ("maxTurns", None), ("maxTurns", "none"), ("maxTurns", 0), ("maxTurns", 2.5),
    ("maxCostInr", None), ("maxCostInr", "10"), ("maxCostInr", -1),
    ("dailyCostInr", None), ("dailyCostInr", "No_Limit"),
    ("reviewTimeoutMinutes", None), ("reviewTimeoutMinutes", "no_limit"),
    ("modelTimeoutMs", None), ("retries", {"model": 2}), ("maxBrokenToolCalls", 0),
    ("compaction", {"enabled": True}),
])
def test_a_missing_or_wrong_limit_is_refused_at_start(review, key: str, value: Any) -> None:
    def change(settings: dict) -> None:
        if value is None:
            del settings[key]
        else:
            settings[key] = value

    one = review(["unused"], change=change)
    proc = one.process()
    assert proc.returncode == 1
    assert key in proc.stderr
    assert one.guard.listings == 0


def test_no_limit_means_no_hidden_round_limit(review) -> None:
    one = review([READ] * 30 + ["Done."])
    out = one.run()
    assert out["status"] == "no_change_proposed"
    assert out["rounds"] == 30
    assert out["cost_inr"] > 0


# Spend ledger and daily limit

def test_every_call_is_in_the_ledger_with_no_cap_set(review) -> None:
    one = review([READ, "Done."])
    out = one.run()
    lines = ledger_lines(one)
    assert [line["role"] for line in lines] == ["orchestrator", "orchestrator"]
    assert all(line["review_id"] == "rev-1" for line in lines)
    assert sum(line["cost_inr"] for line in lines) == pytest.approx(out["cost_inr"], abs=1e-6)


def test_a_failed_call_that_reported_usage_is_in_the_ledger(tmp_path: Path, review) -> None:
    class CutOff(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            # Usage, then the stream ends without saying why it finished.
            body = _sse([{"id": "c", "object": "chat.completion.chunk", "choices": [],
                          "usage": {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100}}])
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    broken = _LocalModelServer(CutOff)
    try:
        one = review([], change=lambda s: s["roles"]["orchestrator"]["model"].update(baseUrl=broken.base_url))
        out = one.run()
        assert out["status"] == "provider_error"
        [line] = ledger_lines(one)
        assert line["tokens_in"] == 1000 and line["cost_inr"] > 0
        assert out["cost_inr"] == pytest.approx(line["cost_inr"], abs=1e-6)
    finally:
        broken.stop()


def write_ledger(path: Path, when: datetime, cost: float) -> None:
    path.write_text(json.dumps({"ts": when.isoformat().replace("+00:00", "Z"), "cost_inr": cost}) + "\n")


def test_the_daily_cap_counts_other_reviews_of_the_same_utc_day(review, tmp_path: Path) -> None:
    write_ledger(tmp_path / "spend.jsonl", datetime.now(timezone.utc), 5.0)
    one = review(["unused"], change=set_to(dailyCostInr=5))
    out = one.run()
    assert out["status"] == out["limit_hit"] == "daily_cost_limit"
    assert not one.model.requests


def test_yesterdays_spend_does_not_count_and_the_cap_stops_the_next_call(review, tmp_path: Path) -> None:
    write_ledger(tmp_path / "spend.jsonl", datetime.now(timezone.utc) - timedelta(days=1), 500.0)
    one = review([READ, "unused"], change=set_to(dailyCostInr=0.000001))
    out = one.run()
    assert out["status"] == "daily_cost_limit"
    assert len(one.model.requests) == 1


@pytest.mark.parametrize("cap, status, calls", [(100, "daily_cost_limit", 0), ("no_limit", "no_change_proposed", 1)])
def test_an_unreadable_ledger_ends_a_capped_review_only(review, tmp_path: Path, cap: Any, status: str,
                                                        calls: int) -> None:
    (tmp_path / "spend.jsonl").write_text("half a li\n")
    one = review(["Done."], change=set_to(dailyCostInr=cap))
    out = one.run()
    assert out["status"] == status
    assert len(one.model.requests) == calls


# Time limit

def test_a_model_that_reads_for_ever_ends_at_the_time_limit(review) -> None:
    one = review([], forever=READ, change=set_to(reviewTimeoutMinutes=0.25))
    out = one.run()
    assert out["status"] == out["limit_hit"] == "time_limit"
    assert out["rounds"] > 1
    assert out["proposal_sent"] is False
    asked = len(one.model.requests)
    again = one.run()
    assert again["status"] == "time_limit"
    assert len(one.model.requests) == asked


def test_the_time_limit_counts_through_a_restart(review) -> None:
    one = review([READ, "unused"], change=set_to(reviewTimeoutMinutes=0.2))
    one.guard.delays["get_policy"] = [60]
    proc = spawn(one)
    wait_until(lambda: one.guard.calls != [])
    started = time.monotonic()
    proc.kill()
    proc.wait(timeout=TIMEOUT)
    time.sleep(max(0.0, 13 - (time.monotonic() - started)))
    out = one.run()
    assert out["status"] == "time_limit"
    assert len(one.model.requests) == 1
    assert one.guard.names() == ["get_policy"]


def test_time_running_out_during_a_proposal_waits_for_the_reply(review) -> None:
    one = review([PROPOSE], change=set_to(reviewTimeoutMinutes=0.25))
    one.guard.delays["propose_policy_change"] = [18]
    out = one.run()
    assert out["status"] == "allowed"
    assert out["limit_hit"] == "time_limit"
    assert "0.25 minutes" in out["message"] and "Change made." in out["message"]


# Stop

def test_stop_during_a_read(review) -> None:
    one = review([READ, "unused"])
    one.guard.delays["get_policy"] = [60]
    proc = spawn(one)
    wait_until(lambda: one.guard.calls != [])
    assert ask_to_stop(one.state).returncode == 0
    out = finish(proc)
    assert out["status"] == "stopped"
    assert out["proposal_sent"] is False
    assert one.run()["status"] == "stopped"
    assert len(one.model.requests) == 1
    assert one.guard.names() == ["get_policy"]


@pytest.mark.parametrize("how", ["stop.ts", signal.SIGTERM, signal.SIGINT])
def test_stop_during_a_proposal_is_outcome_unknown_and_never_sent_again(review, how: Any) -> None:
    one = review([PROPOSE])
    one.guard.delays["propose_policy_change"] = [30]
    proc = spawn(one)
    wait_until(lambda: one.guard.calls != [])
    if how == "stop.ts":
        assert ask_to_stop(one.state).returncode == 0
    else:
        proc.send_signal(how)
    out = finish(proc)
    assert out["status"] == "outcome_unknown"
    assert out["proposal_sent"] is True
    assert "Stopped on request." in out["message"]
    assert one.run()["status"] == "outcome_unknown"
    assert one.guard.names() == ["propose_policy_change"]


def test_a_signal_during_a_model_call_stops_the_review(review) -> None:
    def slow(request: dict) -> str:
        time.sleep(20)
        return "too late"

    one = review([slow])
    proc = spawn(one)
    wait_until(lambda: one.model.requests != [])
    proc.send_signal(signal.SIGTERM)
    assert finish(proc)["status"] == "stopped"


def test_stop_on_a_path_with_no_review_says_so(tmp_path: Path) -> None:
    proc = ask_to_stop(tmp_path / "nothing.sqlite")
    assert proc.returncode == 1
    assert "no review state" in proc.stderr
    assert list(tmp_path.iterdir()) == []


# One process for each state file

def test_second_process_on_a_state_file_is_refused(review) -> None:
    one = review(["unused"])
    with open(f"{one.state}.lock", "a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        proc = one.process()
    assert proc.returncode == 7
    assert f"refusing to start: another process is using the state file {one.state}" in proc.stderr
    assert proc.stdout == ""
    assert not one.state.exists()
    assert one.model.requests == []
    assert one.guard.calls == []


def test_a_resume_after_a_kill_gets_the_lock(review) -> None:
    one = review([READ, "Done."])
    one.guard.delays["get_policy"] = [60]
    proc = spawn(one)
    wait_until(lambda: one.guard.calls != [])
    refused = one.process("rev-2")
    assert refused.returncode == 7 and refused.stdout == ""
    assert one.guard.names() == ["get_policy"]
    proc.kill()
    proc.wait(timeout=TIMEOUT)
    assert one.run()["status"] == "no_change_proposed"


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_second_process_through_a_link_is_refused(review, kind: str) -> None:
    one = review([READ, "Done."])
    one.guard.delays["get_policy"] = [15]
    proc = spawn(one)
    try:
        wait_until(lambda: one.guard.calls != [])
        link = one.state.with_name("link.sqlite")
        (os.symlink if kind == "symlink" else os.link)(one.state, link)
        one.state = link
        refused = one.process("rev-1")
        assert refused.returncode == 7
        assert refused.stdout == ""
        assert one.guard.names() == ["get_policy"]
    finally:
        proc.kill()
        proc.wait(timeout=TIMEOUT)


def test_a_link_that_leads_nowhere_is_refused_before_anything_is_created(review) -> None:
    one = review(["unused"])
    target = one.state.with_name("nowhere.sqlite")
    os.symlink(target, one.state)
    proc = one.process()
    assert proc.returncode == 7
    assert "cannot be used" in proc.stderr and "leads nowhere" in proc.stderr
    assert not target.exists()
    assert one.model.requests == [] and one.guard.calls == []


def test_a_folder_as_the_state_file_is_refused_as_not_a_file(review) -> None:
    one = review(["unused"])
    one.state.mkdir()
    proc = one.process()
    assert proc.returncode == 7
    assert "is not a file" in proc.stderr and "hard link" not in proc.stderr
    assert one.model.requests == [] and one.guard.calls == []


def test_a_stop_through_a_symlink_reaches_the_run(review) -> None:
    one = review([READ, "unused"])
    one.guard.delays["get_policy"] = [60]
    proc = spawn(one)
    wait_until(lambda: one.guard.calls != [])
    link = one.state.with_name("link.sqlite")
    os.symlink(one.state, link)
    assert ask_to_stop(link).returncode == 0
    assert finish(proc)["status"] == "stopped"


NEVER_SETTLES = """import { registerHooks } from "node:module";
registerHooks({
  load(url, context, next) {
    if (!url.endsWith("/agent/review.ts")) return next(url, context);
    return { format: "module", shortCircuit: true, source: "export const runReview = () => new Promise(() => {});" };
  },
});
"""


def test_a_review_that_ends_with_no_result_says_so(review, tmp_path: Path) -> None:
    """The review waits for something that never comes, and nothing else keeps Node running."""
    one = review(["unused"])
    hook = tmp_path / "never_settles.mjs"
    hook.write_text(NEVER_SETTLES, encoding="utf-8")
    env = dict(line.split("=", 1) for line in one.env.read_text(encoding="utf-8").splitlines() if "=" in line)
    arguments = one.command()[2:]
    proc = subprocess.run(["node", "--import", hook.as_uri(), str(AGENT_DIR / "start.ts"), *arguments], cwd=REPO_DIR,
                          env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), **env}, capture_output=True, text=True,
                          timeout=TIMEOUT)
    assert proc.returncode == 1
    assert "ended without a result" in proc.stderr
    assert proc.stdout == ""


# Retries

class FlakyModel:
    """Fails with each status in turn, then answers."""

    def __init__(self, failures: list[int | float], retry_after: str = "0"):
        self.times: list[float] = []
        flaky = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers["Content-Length"]))
                flaky.times.append(time.monotonic())
                failure = failures.pop(0) if failures else None
                if isinstance(failure, int):
                    body = b'{"error":"made up"}'
                    self.send_response(failure)
                    self.send_header("Retry-After", retry_after)
                    self.send_header("Content-Type", "application/json")
                else:
                    if failure is not None:
                        time.sleep(failure)
                    body = _sse([{"id": "c", "object": "chat.completion.chunk",
                                  "choices": [{"index": 0, "delta": {"content": "Done."}, "finish_reason": "stop"}],
                                  "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}}])
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

        self.server = _LocalModelServer(Handler)


@pytest.mark.parametrize("failures, status, calls", [
    ([429, 503], "no_change_proposed", 3),
    ([503, 503, 503], "provider_error", 3),
    ([500], "provider_error", 1),
    ([401], "provider_error", 1),
    ([8.0], "no_change_proposed", 2),
    ([8.0, 8.0, 8.0], "provider_error", 3),
])
def test_model_calls_are_retried_for_a_timeout_429_and_503(review, failures: list, status: str, calls: int) -> None:
    flaky = FlakyModel(list(failures))
    try:
        one = review([], change=lambda s: (s["roles"]["orchestrator"]["model"].update(baseUrl=flaky.server.base_url),
                                           s.update(modelTimeoutMs=4000)))
        out = one.run()
        assert out["status"] == status
        assert len(flaky.times) == calls
        if failures == [8.0, 8.0, 8.0]:
            assert "timed out" in out["message"]
    finally:
        flaky.server.stop()


def test_a_retry_waits_as_long_as_retry_after_says(review) -> None:
    flaky = FlakyModel([429], retry_after="3")
    try:
        one = review([], change=lambda s: s["roles"]["orchestrator"]["model"].update(baseUrl=flaky.server.base_url))
        assert one.run()["status"] == "no_change_proposed"
        assert flaky.times[1] - flaky.times[0] >= 2.9
    finally:
        flaky.server.stop()


def test_a_read_that_times_out_is_asked_again(review) -> None:
    one = review([READ, "Done."], change=set_to(toolTimeoutMs=4000))
    one.guard.delays["get_policy"] = [8]
    one.run()
    assert one.guard.names() == ["get_policy", "get_policy"]
    assert "avg_daily_demand" in one.model.texts("tool")[0]


@pytest.mark.parametrize("status", ["blocked", "failed"])
def test_a_refused_read_is_not_asked_again(review, status: str) -> None:
    one = review([READ, "Done."])
    one.guard.statuses["get_policy"] = status
    one.run()
    assert one.guard.names() == ["get_policy"]


def test_a_read_that_loses_the_connection_is_asked_again(review) -> None:
    one = review([READ, "Done."])
    guard_url = one.guard.url
    dropped: list[bool] = []

    class DropFirstRead(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if b'"tools/call"' in body and not dropped:
                dropped.append(True)
                self.close_connection = True
                return
            keep = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "content-length", "connection")}
            reply = httpx2.post(guard_url, content=body, headers=keep, timeout=TIMEOUT)
            self.send_response(reply.status_code)
            self.send_header("Content-Type", reply.headers.get("content-type", "application/json"))
            self.send_header("Content-Length", str(len(reply.content)))
            self.end_headers()
            self.wfile.write(reply.content)

    relay = _LocalModelServer(DropFirstRead)
    try:
        command = one.command()
        command[command.index("--guard-url") + 1] = relay.base_url
        proc = subprocess.run(command, cwd=REPO_DIR, capture_output=True, text=True, timeout=3 * TIMEOUT)
        assert _parse_output(proc)["status"] == "no_change_proposed"
        assert dropped and one.guard.names() == ["get_policy"]
        assert "avg_daily_demand" in one.model.texts("tool")[0]
    finally:
        relay.stop()


def test_a_change_with_no_reply_is_not_sent_again(review) -> None:
    one = review([PROPOSE], change=set_to(toolTimeoutMs=4000))
    one.guard.delays["propose_policy_change"] = [8]
    assert one.run()["status"] == "outcome_unknown"
    assert one.guard.names() == ["propose_policy_change"]


# Broken tool calls

UNKNOWN = [call("delete_everything", {})]
UNREADABLE = [call("get_policy", '{"sku": ')]
WRONG_TYPE = [call("get_demand_history", {"sku": SKU, "site": SITE, "days": "a week"})]


@pytest.mark.parametrize("checks", [True, False])
def test_three_broken_calls_in_a_row_end_the_review(review, checks: bool) -> None:
    one = review([UNKNOWN, UNREADABLE, WRONG_TYPE, "unused"],
                 change=lambda s: s["checks"].update(enabled=checks))
    out = one.run()
    assert out["status"] == out["limit_hit"] == "broken_tool_calls"
    assert len(one.model.requests) == 3
    assert one.guard.calls == []
    assert one.run("rev-2")["status"] == "broken_tool_calls"
    assert len(one.model.requests) == 3


def test_a_good_call_starts_the_broken_count_again(review) -> None:
    one = review([UNKNOWN, UNREADABLE, READ, UNKNOWN, UNREADABLE, "Done."])
    assert one.run()["status"] == "no_change_proposed"


# Compaction

def test_after_a_compaction_the_model_still_has_the_rules_the_item_and_the_proposal_state(review) -> None:
    one = review(
        [READ, "SUMMARY that names nothing.", "Done."],
        usage=lambda number: (3900, 10) if number == 1 else (100, 10),
        change=lambda s: (s["roles"]["orchestrator"]["model"].update(contextWindow=4000),
                          s.update(compaction={"enabled": True, "reserveTokens": 500, "keepRecentTokens": 20,
                                               "backgroundTokens": 0})),
    )
    out = one.run()
    assert out["status"] == "no_change_proposed"
    assert "summarization" in "\n".join(one.model.texts("system", 1))
    assert "SUMMARY that names nothing." in "\n".join(one.model.texts("user"))
    system = "\n".join(one.model.texts("system"))
    assert PROMPT_BEFORE_THE_SKILL_FILE in system
    assert f"SKU {SKU}" in system and SITE in system
    assert "Change proposed in this review: no" in system
    assert len(ledger_lines(one)) == 3


# Version record

def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(AGENT_DIR), *args], capture_output=True, text=True, check=True).stdout.strip()


def test_the_version_record_is_saved_at_the_start_and_unchanged_after_a_restart(review, tmp_path: Path) -> None:
    from guard.tests.test_tracing import Collector, _wait_spans

    collector = Collector()
    try:
        skill = write_skill(tmp_path, "3", "first rule")
        def change(settings: dict) -> None:
            use_skill(skill)(settings)
            settings["tracing"] = {"endpoint": collector.url, "sendText": False, "environment": "quillmere-brands"}

        one = review(["Done."], change=change)
        one.env = _write_env_file(tmp_path, extra={
            "SARVAM_API_KEY": _LIVE_KEY, "LANGFUSE_SECRET_KEY": "made-up-secret", "LANGFUSE_PROJECT_ID": "made-up",
        })
        first = one.run()
        versions = first["versions"]
        changed = "-changed" if git("status", "--porcelain") else ""
        assert versions["code_commit"] == git("rev-parse", "HEAD") + changed
        assert versions["skill_version"] == "3" and versions["skill_sha256"] == skill_sha(skill)
        assert versions["models"] == {
            "orchestrator": "glm5.3", "document_reader": "glm5.3-flash", "item_reviewer": "sarvam-105b",
            "verifier": "deepseekv4.1-flash-1214"}
        assert len(versions["prompt_sha256"]) == len(versions["settings_sha256"]) == 64

        root = next(s for s in _wait_spans(collector, 2, timeout=10) if s["name"] == "review-safety-stock")
        assert root["attributes"]["versions.code_commit"] == versions["code_commit"]
        assert root["attributes"]["versions.models.orchestrator"] == "glm5.3"
        assert root["attributes"]["versions.roles.item_reviewer.skill_version"] == "1"
        assert root["attributes"]["versions.settings_sha256"] == versions["settings_sha256"]

        write_skill(tmp_path, "4", "second rule")
        approve_skill(one.settings, skill)
        settings = json.loads(one.settings.read_text())
        settings["roles"]["orchestrator"]["model"]["modelId"] = "another-model"
        one.settings.write_text(json.dumps(settings))
        assert one.run()["versions"] == versions
    finally:
        collector.stop()


def test_code_outside_a_repository_is_recorded_as_unknown(review, tmp_path: Path) -> None:
    copy = tmp_path / "copy"
    shutil.copytree(AGENT_DIR, copy, ignore=shutil.ignore_patterns("node_modules", "tests", "state"))
    os.symlink(AGENT_DIR / "node_modules", copy / "node_modules")
    if subprocess.run(["git", "-C", str(copy), "rev-parse"], capture_output=True).returncode == 0:
        pytest.skip("the temporary folder is inside a git repository")
    one = review(["Done."])
    command = one.command()
    command[0] = str(copy / "run.sh")
    proc = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, timeout=3 * TIMEOUT)
    assert _parse_output(proc)["versions"]["code_commit"] == "unknown"
