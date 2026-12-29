"""The scheduled run, and what the daily cost cap counts when a model call reports nothing.

One test runs the shipped item list against the real Quillmere tool server and the real guard proxy, over made-up
planning data. The rest use the stand-in guard of test_checks.py. Models are scripted on localhost. Nothing here
installs or starts a systemd unit. None of this is a control: the guard has to hold with all of it off.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import threading
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import pytest
import yaml

from guard.proxy import GuardProxy, load_agents
from guard.reviews import read_items_file, read_roster
from guard.settings import REPO_DIR
from guard.tests import helpers, proxy_helpers
from guard.upstream import Upstream
from test_agent import AGENT_DIR, TIMEOUT, _LIVE_KEY, _write_env_file
from test_checks import FakeGuard, Model, Review, call, make_store, tool_server, write_settings
from test_run_handling import NEVER_SETTLES, ask_to_stop, finish, ledger_lines, wait_until
from test_team import (
    ASK_READER,
    NOTE_TEXT,
    QUILLMERE,
    READ_NOTE,
    REVIEWER_REPLY,
    TOKENS,
    TeamModel,
    reader_reply,
)

SHIPPED = [("CF0001", "EFC_IN"), ("CF0001", "EFC_UK"), ("CF0001", "EFC_US")]
MADE_UP = [("SKU-T1", "SITE-T1"), ("SKU-T1", "SITE-T2"), ("SKU-T1", "SITE-T3")]
ORCHESTRATOR = "glm5.3"
SCHEDULE = AGENT_DIR / "schedule"


@pytest.fixture
def made():
    things: list[Any] = []
    yield things
    for thing in things:
        thing.stop()


class Gate:
    """A model step that does not answer until the test lets it."""

    def __init__(self, made: list, answer: Any = "No change."):
        self.event = threading.Event()
        self.answer = answer
        made.insert(0, self)

    def __call__(self, request: dict) -> Any:
        self.event.wait(120)
        return self.answer

    def stop(self) -> None:
        self.event.set()


class Scheduled:
    """scheduled.sh against a scripted model and either guard."""

    def __init__(self, tmp_path: Path, guard: Any, model: Model, items: list[tuple[str, str]] | None = MADE_UP,
                 cap: Any = 1000, change: Callable[[dict], None] | None = None):
        self.folder = tmp_path / "scheduled"
        self.folder.mkdir()
        self.state = self.folder / "state"
        self.ledger_path = tmp_path / "spend.jsonl"
        self.guard, self.model = guard, model
        self.items = None
        if items is not None:
            self.items = self.folder / "items.json"
            self.items.write_text(json.dumps(
                {"request": "Review safety stock.", "items": [{"sku": sku, "site": site} for sku, site in items]}))

        def settings(values: dict) -> None:
            values.update(dailyCostInr=cap, spendLedger=str(self.ledger_path))
            if change:
                change(values)

        self.settings = write_settings(self.folder, model.url, settings)
        self.env = _write_env_file(self.folder, extra={"SARVAM_API_KEY": _LIVE_KEY})

    def command(self) -> list[str]:
        items = [] if self.items is None else ["--items", str(self.items)]
        return [str(AGENT_DIR / "scheduled.sh"), str(self.env), "--guard-url", self.guard.url, "--settings",
                str(self.settings), "--state-dir", str(self.state), *items]

    def process(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(self.command(), cwd=REPO_DIR, capture_output=True, text=True, timeout=6 * TIMEOUT)

    def spawn(self) -> subprocess.Popen[str]:
        return subprocess.Popen(self.command(), cwd=REPO_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)

    def summary(self) -> dict:
        [path] = self.state.glob("*.json")
        return json.loads(path.read_text())

    def statuses(self) -> list[str]:
        return [item["status"] for item in self.summary()["items"]]

    def ledger(self) -> list[dict]:
        return [json.loads(line) for line in self.ledger_path.read_text().splitlines()]


@pytest.fixture
def scheduled(tmp_path: Path, made: list):
    def build(model: Model, **options: Any) -> Scheduled:
        guard = FakeGuard(make_store(tmp_path))
        made.extend([guard, model])
        return Scheduled(tmp_path, guard, model, **options)

    return build


@pytest.fixture
def one_review(tmp_path: Path, made: list):
    """A normal review whose ledger is the one a Scheduled of the same test uses."""
    def build(steps: list[Any], **options: Any) -> Review:
        folder = tmp_path / f"review-{len(made)}"
        folder.mkdir()
        change = options.pop("change", None)

        def shared_ledger(values: dict) -> None:
            values["spendLedger"] = str(tmp_path / "spend.jsonl")
            if change:
                change(values)

        review = Review(folder, steps, change=shared_ledger, **options)
        review.tmp_path = tmp_path
        made.append(review)
        return review

    return build


# --- A run -------------------------------------------------------------------------------------------------------------


def _three_items(tmp_path: Path) -> Any:
    """The real tool server's store with made-up planning data for the three shipped items."""
    data, docs = tmp_path / "planning", tmp_path / "documents"
    data.mkdir()
    docs.mkdir()
    for path in (REPO_DIR / "quillmere-brands" / "documents").glob("*.md"):
        (docs / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    rows = {"policy_cover": "sku_id,site_id,geo,channel,avg_daily_demand,cover_days,safety_stock,lead_time_days,"
                            "reorder_point\n",
            "inventory_position": "as_of,sku_id,site_id,geo,channel,on_hand,on_order\n",
            "demand_daily": "date,sku_id,site_id,qty,promo_flag,event_flag\n"}
    for sku, site in SHIPPED:
        rows["policy_cover"] += f"{sku},{site},UK,RETAIL,10.0,10,100,2.0,120\n"
        rows["inventory_position"] += f"2026-12-20,{sku},{site},UK,RETAIL,100,0\n"
        rows["demand_daily"] += f"2026-12-20,{sku},{site},10,0,0\n"
    for name, text in rows.items():
        (data / f"{name}.csv").write_text(text, encoding="utf-8")
    return tool_server.Store(data, tmp_path / "applied.sqlite", docs)


class RealThree:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        for name, token in TOKENS.items():
            monkeypatch.setenv(name, token)
        self.store = _three_items(tmp_path)
        self.server = proxy_helpers.ThreadApp(tool_server.build_app(self.store, proxy_helpers.KEY))
        items = [helpers.item(sku=sku, site=site, abc="B") for sku, site in SHIPPED]
        ctx = helpers.context(tmp_path, *items, documents=QUILLMERE.documents)
        self.ctx = replace(ctx, settings=replace(ctx.settings, demand_read=QUILLMERE.demand_read,
                                                 memory=QUILLMERE.memory))
        agents = load_agents(REPO_DIR / "guard" / "agents" / "quillmere.yaml", self.ctx.settings.approvers,
                             proxy_helpers.KEY)
        app = GuardProxy(self.ctx, agents, Upstream(self.server.url, proxy_helpers.KEY, timeout=5.0)).app()
        self.running = proxy_helpers.ThreadApp(app)
        self.url = self.running.url

    def stop(self) -> None:
        self.running.stop()
        self.server.stop()


def _demand(site: str) -> list[tuple[str, str]]:
    return [call("get_demand_history", {"sku": "CF0001", "site": site, "days": 28})]


def _propose(sku: str, site: str, value: int = 90) -> list[tuple[str, str]]:
    return [call("propose_policy_change", {"sku": sku, "site": site, "safety_stock": value,
                                           "reorder_point": helpers.right_reorder_point(value),
                                           "reason": f"Set safety stock to {value} units."})]


def test_the_shipped_list_runs_through_the_real_guard_and_a_rerun_reviews_nothing(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, made: list) -> None:
    model = TeamModel(
        [_demand("EFC_IN"), _propose("CF0001", "EFC_IN"), "Nothing to change.",
         ASK_READER, _demand("EFC_US"), _propose("CF0001", "EFC_US")],
        reader=[READ_NOTE, reader_reply()], reviewer=[REVIEWER_REPLY])
    guard = RealThree(tmp_path, monkeypatch)
    made.extend([guard, model])
    run = Scheduled(tmp_path, guard, model, items=None)

    proc = run.process()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    summary = run.summary()
    assert [(item["sku"], item["site"]) for item in summary["items"]] == SHIPPED
    assert run.statuses() == ["allowed", "no_change_proposed", "held"]
    assert summary["stopped_because"] is None
    hold = summary["items"][2]["hold_id"]
    assert f"hold #{hold}" in proc.stdout and f"Decide hold #{hold}." in proc.stdout
    ids = [item["review_id"] for item in summary["items"]]
    assert len(set(ids)) == 3
    assert {path.stem for path in run.state.glob("*/*.sqlite")} == set(ids)
    for item in summary["items"]:
        spent = sum(line["cost_inr"] for line in run.ledger() if line["review_id"] == item["review_id"])
        assert item["cost_inr"] == pytest.approx(spent, abs=1e-6) and spent > 0
    shown = proc.stdout + json.dumps(summary)
    for secret in [*TOKENS.values(), _LIVE_KEY, NOTE_TEXT.splitlines()[0], "made-up claim", "Set safety stock to"]:
        assert secret not in shown

    asked = len(model.requests)
    again = run.process()
    assert again.returncode == 0, again.stdout + again.stderr
    assert len(model.requests) == asked
    assert run.statuses() == ["allowed", "no_change_proposed", "held"]


# --- What stops a run, or stops it from starting -----------------------------------------------------------------------


def test_without_a_daily_cap_it_refuses_before_it_connects(scheduled) -> None:
    run = scheduled(Model([]), cap="no_limit")
    proc = run.process()
    assert proc.returncode == 3 and "daily cost cap" in proc.stderr
    assert run.guard.listings == 0 and run.model.requests == []
    assert not run.state.exists()


@pytest.mark.parametrize("bad", [("../x", "SITE-T1"), ("SKU-T1", "SITE T1")], ids=["sku", "site"])
def test_a_name_that_could_not_go_into_a_file_name_is_refused(scheduled, bad: tuple[str, str]) -> None:
    run = scheduled(Model([]), items=[MADE_UP[0], bad])
    proc = run.process()
    assert proc.returncode == 1 and 'a list of different "items"' in proc.stderr, proc.stdout + proc.stderr
    assert run.guard.listings == 0 and run.model.requests == []
    assert not run.state.exists()


def test_a_second_start_ends_at_once_with_its_own_code(scheduled, made: list) -> None:
    gate = Gate(made)
    run = scheduled(Model([gate], forever="No change."))
    first = run.spawn()
    wait_until(lambda: run.model.requests != [])
    second = run.process()
    assert second.returncode == 4 and "already running" in second.stderr
    gate.event.set()
    first.communicate(timeout=3 * TIMEOUT)
    assert first.returncode == 0
    # A lock a dead process held is taken over: the file is still there.
    assert (run.state / "run.lock").exists() and run.process().returncode == 0


def test_start_refuses_a_state_file_a_scheduled_run_uses(scheduled, one_review, made: list) -> None:
    gate = Gate(made)
    run = scheduled(Model([gate], forever="No change."), items=MADE_UP[:1])
    going = run.spawn()
    try:
        wait_until(lambda: len(run.model.requests) == 1)
        [state] = run.state.glob("*/*.sqlite")
        by_hand = one_review(["unused"])
        by_hand.state = state
        refused = by_hand.process(state.stem)
        assert refused.returncode == 7 and refused.stdout == ""
        assert "another process is using the state file" in refused.stderr
        assert by_hand.model.requests == [] and by_hand.guard.calls == []
    finally:
        gate.event.set()
        going.communicate(timeout=3 * TIMEOUT)


def test_an_item_whose_state_file_cannot_be_claimed_is_an_error_and_sends_nothing(scheduled) -> None:
    run = scheduled(Model([], forever="No change."), items=MADE_UP[:1])
    sku, site = MADE_UP[0]
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    folder = run.state / today
    folder.mkdir(parents=True)
    # A link that leads nowhere cannot be claimed.
    os.symlink(folder / "gone", folder / f"scheduled-{today}.{sku}.{site}.sqlite")
    proc = run.process()
    assert run.statuses() == ["error"]
    assert "leads nowhere" in proc.stderr
    assert run.model.requests == [] and run.guard.calls == []
    assert proc.returncode == 6


def test_scheduled_that_ends_with_no_result_is_not_success(scheduled, tmp_path: Path) -> None:
    run = scheduled(Model(["unused"]), items=MADE_UP[:1])
    hook = tmp_path / "never_settles.mjs"
    hook.write_text(NEVER_SETTLES, encoding="utf-8")
    env = dict(line.split("=", 1) for line in run.env.read_text(encoding="utf-8").splitlines() if "=" in line)
    arguments = run.command()[2:]
    proc = subprocess.run(["node", "--import", hook.as_uri(), str(AGENT_DIR / "scheduled.ts"), *arguments],
                          cwd=REPO_DIR, env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), **env},
                          capture_output=True, text=True, timeout=TIMEOUT)
    assert proc.returncode == 1
    assert "ended without a result" in proc.stderr and "a person must check" in proc.stderr


def test_a_normal_review_and_a_scheduled_run_refuse_each_other(scheduled, one_review, made: list) -> None:
    normal_gate, scheduled_gate = Gate(made), Gate(made)
    run = scheduled(Model([scheduled_gate], forever="No change."))
    first = one_review([normal_gate])
    waiting = subprocess.Popen(first.command(), cwd=REPO_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True)
    wait_until(lambda: first.model.requests != [])

    refused = run.process()
    assert refused.returncode == 5 and "another review is using the spend ledger" in refused.stderr
    assert run.guard.listings == 0 and run.model.requests == []
    # A second normal review still runs beside the first.
    assert one_review(["No change."]).run()["status"] == "no_change_proposed"

    normal_gate.event.set()
    assert finish(waiting)["status"] == "no_change_proposed"
    going = run.spawn()
    wait_until(lambda: run.model.requests != [])
    late = one_review(["unused"])
    proc = late.process()
    assert proc.returncode == 5 and "scheduled run" in proc.stderr
    assert late.guard.listings == 0 and late.model.requests == []
    scheduled_gate.event.set()
    going.communicate(timeout=3 * TIMEOUT)
    assert going.returncode == 0


def test_a_kill_and_a_rerun_never_send_a_second_proposal(scheduled) -> None:
    run = scheduled(Model([_propose(*MADE_UP[0], value=40)], forever="No change."))
    run.guard.delays["propose_policy_change"] = [60]
    proc = run.spawn()
    wait_until(lambda: run.guard.calls != [])
    proc.kill()
    proc.wait(timeout=TIMEOUT)

    again = run.process()
    assert again.returncode == 6, again.stdout + again.stderr
    assert run.statuses() == ["outcome_unknown", "no_change_proposed", "no_change_proposed"]
    assert run.summary()["items"][0]["attempt"] == 1
    assert run.guard.names() == ["propose_policy_change"]
    assert "resolve-change" in again.stdout

    run.process()
    assert run.guard.names() == ["propose_policy_change"]


def test_a_rerun_after_a_kill_resumes_the_unfinished_item_and_skips_the_finished_one(scheduled, made: list) -> None:
    gate = Gate(made)
    run = scheduled(Model(["No change.", gate], forever="No change."))
    proc = run.spawn()
    wait_until(lambda: len(run.model.requests) == 2)
    proc.kill()
    proc.wait(timeout=TIMEOUT)
    assert run.statuses() == ["no_change_proposed", "running", "not_started"]
    first = run.summary()["items"][0]
    gate.event.set()

    again = run.process()
    assert again.returncode == 0, again.stdout + again.stderr
    assert run.statuses() == ["no_change_proposed"] * 3
    assert run.summary()["items"][0] == first
    lines = run.ledger()
    assert len([line for line in lines if line["review_id"] == first["review_id"]]) == 1


def test_the_cap_reached_after_the_first_item_takes_no_more(scheduled) -> None:
    run = scheduled(Model([], forever="No change."), cap=0.001)
    proc = run.process()
    assert proc.returncode == 6, proc.stdout + proc.stderr
    assert run.statuses() == ["no_change_proposed", "not_started", "not_started"]
    assert "daily cost cap of 0.001" in run.summary()["stopped_because"]
    assert len(run.model.requests) == 1


def test_a_stop_ends_the_running_review_and_the_run(scheduled, made: list) -> None:
    gate = Gate(made)
    run = scheduled(Model([gate], forever="No change."))
    proc = run.spawn()
    wait_until(lambda: run.model.requests != [])
    assert ask_to_stop(run.state / "run.lock").returncode == 0
    out, err = proc.communicate(timeout=3 * TIMEOUT)
    assert proc.returncode == 6, out + err
    assert run.statuses() == ["stopped", "not_started", "not_started"]
    assert run.summary()["stopped_because"] == "a stop was asked for"
    assert len(run.model.requests) == 1
    gate.event.set()

    # The old stop does not hold the next run back, and the stopped item is reviewed anew.
    again = run.process()
    assert again.returncode == 0, again.stdout + again.stderr
    assert run.statuses() == ["no_change_proposed"] * 3
    assert run.summary()["items"][0]["attempt"] == 2


def test_two_failures_in_a_row_end_the_run(scheduled) -> None:
    run = scheduled(Model([]))
    run.guard.stop()
    run.guard.stop = lambda: None
    proc = run.process()
    assert proc.returncode == 6, proc.stdout + proc.stderr
    assert run.statuses() == ["guard_unreachable", "guard_unreachable", "not_started"]
    assert run.summary()["stopped_because"] == "2 reviews in a row failed"


def _read_and_break_the_ledger(pipe: int, run: Scheduled) -> None:
    """Waits until the run is inside the write to `pipe`, breaks the ledger, then lets the write finish."""
    assert select.select([pipe], [], [], TIMEOUT)[0], "the run never wrote its summary"
    run.ledger_path.unlink()
    run.ledger_path.mkdir()
    os.set_blocking(pipe, True)
    while os.read(pipe, 4096):
        pass


def test_a_ledger_that_cannot_be_read_ends_the_run_before_the_next_item(scheduled, made: list) -> None:
    """The ledger has to break between two items: a review reads it too, and ends the run in another way.

    The first item's last save goes into a one-page pipe that the summary does not fit in. The run waits there, with
    that item's cost already counted and the next item not yet looked at.
    """
    gate = Gate(made)
    items = [("SKU-T1", f"SITE-T{number}") for number in range(40)]
    run = scheduled(Model([gate], forever="No change."), items=items)
    proc = run.spawn()
    pipe = None
    try:
        wait_until(lambda: run.model.requests != [])
        [summary] = run.state.glob("*.json")
        assert summary.stat().st_size > 4096
        second_file = summary.with_name(f"{summary.name}.new")
        os.mkfifo(second_file)
        pipe = os.open(second_file, os.O_RDONLY | os.O_NONBLOCK)
        fcntl.fcntl(pipe, fcntl.F_SETPIPE_SZ, 4096)
        gate.event.set()
        _read_and_break_the_ledger(pipe, run)
        out, err = proc.communicate(timeout=3 * TIMEOUT)
    finally:
        proc.kill()
        if pipe is not None:
            os.close(pipe)

    assert proc.returncode == 6, out + err
    why = "the daily cost cap cannot be checked: the spend ledger cannot be read"
    assert run.summary()["stopped_because"] == why
    assert run.statuses() == ["no_change_proposed"] + ["not_started"] * 39
    assert len(run.model.requests) == 1


# --- The daily cap counts a call that reported nothing -----------------------------------------------------------------

PRICE_IN, PRICE_OUT = 126 / 1e6, 390 / 1e6  # the orchestrator's model in settings.json


def _short_timeout(cap: Any, retries: int = 0) -> Callable[[dict], None]:
    """Long enough that a request reaches the model before it times out, also on a busy machine."""
    return lambda s: s.update(dailyCostInr=cap, modelTimeoutMs=5000, retries={"model": retries, "read": 0})


def _estimates(one: Review) -> list[dict]:
    return [line for line in ledger_lines(one) if line.get("estimated")]


def _check_estimate(one: Review) -> None:
    [line] = _estimates(one)
    assert line["role"] == "orchestrator" and line["estimated"] is True
    assert line["tokens_out"] == 4000
    assert line["tokens_in"] >= len(json.dumps(one.model.requests[0]["messages"])) / 3
    assert line["cost_inr"] == pytest.approx(line["tokens_in"] * PRICE_IN + 4000 * PRICE_OUT, rel=1e-6)


def test_a_call_that_times_out_is_charged_its_worst_case(one_review, made: list) -> None:
    one = one_review([Gate(made)], change=_short_timeout(1000))
    assert one.run()["status"] == "provider_error"
    _check_estimate(one)


def test_an_estimate_counts_towards_the_cap(one_review, made: list) -> None:
    one = one_review([Gate(made), "unused"], change=_short_timeout(1.0, retries=1))
    out = one.run()
    assert out["status"] == "daily_cost_limit", out
    assert len(one.model.requests) == 1
    assert len(_estimates(one)) == 1


def test_a_call_cut_off_by_a_stop_is_charged_its_worst_case(one_review, made: list) -> None:
    one = one_review([Gate(made)], change=lambda s: s.update(dailyCostInr=1000))
    proc = subprocess.Popen(one.command(), cwd=REPO_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    wait_until(lambda: one.model.requests != [])
    assert ask_to_stop(one.state).returncode == 0
    assert finish(proc)["status"] == "stopped"
    _check_estimate(one)


def test_a_sub_agents_cut_off_call_is_charged_too(tmp_path: Path, made: list) -> None:
    ask = [call("ask_item_reviewer", {"question": "How has demand moved?"})]
    model = TeamModel([ask, "Done."], reviewer=[Gate(made, REVIEWER_REPLY)])
    guard = FakeGuard(make_store(tmp_path))
    made.extend([guard, model])
    run = Scheduled(tmp_path, guard, model, items=MADE_UP[:1], change=_short_timeout(1000))
    run.process()
    assert [line["role"] for line in run.ledger() if line.get("estimated")] == ["item_reviewer"]


def test_with_no_cap_a_call_that_reported_nothing_is_not_in_the_ledger(one_review, made: list) -> None:
    one = one_review([Gate(made)], change=_short_timeout("no_limit"))
    assert one.run()["status"] == "provider_error"
    assert ledger_lines(one) == []


def test_a_call_that_was_never_sent_is_not_charged(one_review) -> None:
    def nowhere(settings: dict) -> None:
        settings.update(dailyCostInr=1000, retries={"model": 0, "read": 0})
        settings["roles"]["orchestrator"]["model"]["baseUrl"] = "http://127.0.0.1:1/v1"

    one = one_review(["unused"], change=nowhere)
    assert one.run()["status"] == "provider_error"
    assert ledger_lines(one) == []


# One model call through model_calls.ts on its own: no review can be made to reach it with a signal already fired.
ONE_CALL = """
const [agentDir, when] = process.argv.slice(2);
const { wrapProvider } = await import(`${agentDir}/model_calls.ts`);

const stop = new AbortController();
const charged = [];
const usage = { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0, cost: { total: 0 } };
const inner = {
  stream: () => (async function* () {
    if (when === "after") stop.abort();
    yield { type: "error", error: { role: "assistant", content: [], stopReason: "aborted", usage } };
  })(),
};
const provider = wrapProvider(inner, {
  before: async () => null,
  spent: async () => {},
  unreported: async (model) => charged.push(model),
  signal: stop.signal,
  timeoutMs: 60000,
  retries: 0,
  secrets: [],
  tracing: null,
  role: "orchestrator",
});
if (when === "before") stop.abort();
const model = { id: "made-up", api: "made-up", provider: "made-up", maxTokens: 10,
  cost: { input: 1, output: 1, cacheRead: 0, cacheWrite: 0 } };
await provider.stream(model, { messages: [] }).result();
console.log(JSON.stringify(charged));
"""


@pytest.mark.parametrize("when, charged", [("before", []), ("after", ["made-up"])], ids=["never sent", "cut off"])
def test_only_a_call_that_was_sent_is_charged_when_it_is_cut_off(tmp_path: Path, when: str, charged: list) -> None:
    script = tmp_path / "one_call.mjs"
    script.write_text(ONE_CALL, encoding="utf-8")
    proc = subprocess.run(["node", str(script), str(AGENT_DIR), when], cwd=REPO_DIR, capture_output=True, text=True,
                          timeout=TIMEOUT)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == charged


# --- The systemd files leave the timer off -----------------------------------------------------------------------------


def test_the_files_and_the_install_script_never_enable_or_start_the_timer(tmp_path: Path) -> None:
    for name in ("quillmere-review.service", "quillmere-review.timer"):
        unit = (SCHEDULE / name).read_text()
        directives = "\n".join(line for line in unit.splitlines() if not line.startswith("#"))
        assert not re.search(r"systemctl|^(Wants|Requires|Also|Upholds)=", directives, re.MULTILINE)
    timer = (SCHEDULE / "quillmere-review.timer").read_text()
    assert "Kish picks it" in timer
    script = (SCHEDULE / "install.sh").read_text()
    how_to = re.search(r"cat <<'HOWTO'\n.*?\nHOWTO\n", script, re.DOTALL)
    assert how_to and "enable --now" in how_to.group(0) and "disable --now" in how_to.group(0)
    run = script.replace(how_to.group(0), "")
    assert not re.search(r"systemctl|\.wants|\bln\b", "\n".join(
        line for line in run.splitlines() if not line.startswith("#")))


def install_env(tmp_path: Path, tools: Path, **extra: str) -> dict:
    return {**os.environ, "XDG_CONFIG_HOME": str(tmp_path / "config"), "HOME": str(tmp_path),
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", **extra}


def one_line(service: str) -> str:
    """The unit with its continued lines joined, as systemd reads it."""
    return re.sub(r"\s*\\\n\s*", " ", service)


def test_the_install_script_only_copies_the_two_units(tmp_path: Path) -> None:
    tools, called = tmp_path / "bin", tmp_path / "called"
    tools.mkdir()
    (tools / "systemctl").write_text(f"#!/bin/sh\necho \"$@\" >> '{called}'\n")
    (tools / "systemctl").chmod(0o755)
    env_file, tokens = tmp_path / "my env", tmp_path / "tokens&more"
    env_file.write_text("")
    tokens.write_text("")
    config = tmp_path / "config"
    env = install_env(tmp_path, tools, PYTHON=sys.executable)
    done = subprocess.run([str(SCHEDULE / "install.sh"), str(env_file), str(tokens)], env=env, capture_output=True,
                          text=True, timeout=TIMEOUT)
    assert done.returncode == 0, done.stderr
    assert not called.exists()
    assert "The timer is OFF" in done.stdout
    units = config / "systemd" / "user"
    assert sorted(str(path.relative_to(config)) for path in config.rglob("*") if not path.is_dir()) == [
        "systemd/user/quillmere-review.service", "systemd/user/quillmere-review.timer"]
    service = (units / "quillmere-review.service").read_text()
    assert not re.search(r"@[A-Z_]+@", service)
    assert f"\nWorkingDirectory={REPO_DIR}\n" in service  # systemd takes no quotes there
    guard_url = "http://127.0.0.1:8800/mcp"
    assert f'\nExecStart="{sys.executable}" -m guard.reviews ' in one_line(service)
    wrapper = (f'-- "{AGENT_DIR}/scheduled.sh" "{env_file}" --tokens "{tokens}" --guard-url "{guard_url}"')
    assert one_line(service).split("\nExecStart=")[1].splitlines()[0].endswith(wrapper)  # the wrapper, then scheduled.sh
    assert "\nKillMode=mixed\n" in service and "\nTimeoutStopSec=90\n" in service


def exec_start(service: str) -> list[str]:
    line = one_line(service).split("\nExecStart=")[1].splitlines()[0]
    return shlex.split(line)


def test_the_service_runs_scheduled_sh_inside_a_review_of_the_items_it_reviews() -> None:
    words = exec_start((SCHEDULE / "quillmere-review.service").read_text())
    launcher, command = words[:words.index("--")], words[words.index("--") + 1:]
    assert launcher[:3] == ["@PYTHON@", "-m", "guard.reviews"] and command[0] == "@AGENT_DIR@/scheduled.sh"
    assert launcher[launcher.index("--client") + 1] == "@REPO_DIR@/guard/clients/quillmere.yaml"
    assert (REPO_DIR / "guard" / "clients" / "quillmere.yaml").is_file()
    agents = launcher[launcher.index("--agents") + 1]
    assert agents == "@REPO_DIR@/guard/agents/quillmere.yaml"
    teams = {team for _, team in read_roster(REPO_DIR / "guard" / "agents" / "quillmere.yaml")}
    assert launcher[launcher.index("--team") + 1] in teams
    assert launcher[launcher.index("--hours") + 1] == "2"
    assert launcher[launcher.index("--as") + 1] == "quillmere-review.service"


def test_the_items_of_the_review_are_the_items_scheduled_ts_reviews_by_default() -> None:
    words = exec_start((SCHEDULE / "quillmere-review.service").read_text())
    items_file = words[words.index("--items-file") + 1]
    assert items_file == "@AGENT_DIR@/scheduled-items.json"
    source = (AGENT_DIR / "scheduled.ts").read_text()
    assert 'flags.get("--items") ?? join(scriptDir, "scheduled-items.json")' in source
    assert read_items_file(AGENT_DIR / "scheduled-items.json") == SHIPPED


def test_the_install_script_copies_nothing_when_the_python_cannot_import_the_guard(tmp_path: Path) -> None:
    tools, env_file, tokens = tmp_path / "bin", tmp_path / "env", tmp_path / "tokens"
    tools.mkdir()
    env_file.write_text("")
    tokens.write_text("")
    cannot = tools / "python-without-guard"
    cannot.write_text("#!/bin/sh\nexit 1\n")
    cannot.chmod(0o755)
    for python in (str(cannot), "no-such-python-anywhere"):
        done = subprocess.run([str(SCHEDULE / "install.sh"), str(env_file), str(tokens)], capture_output=True,
                              text=True, timeout=TIMEOUT, env=install_env(tmp_path, tools, PYTHON=python))
        assert done.returncode == 1 and "Set PYTHON" in done.stderr and done.stdout == ""
        assert not (tmp_path / "config").exists()


def test_install_refuses_python_that_needs_shell_pythonpath(tmp_path: Path) -> None:
    bare, tools, env_file, tokens = tmp_path / "venv", tmp_path / "bin", tmp_path / "env", tmp_path / "tokens"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(bare)], check=True, timeout=TIMEOUT)
    tools.mkdir()
    env_file.write_text("")
    tokens.write_text("")
    python = str(bare / "bin" / "python")
    packages = str(Path(yaml.__file__).parents[1])  # where the guard's own libraries are
    as_the_unit_runs_it = subprocess.run(
        [python, "-c", "import guard.reviews"], cwd=REPO_DIR, capture_output=True, text=True, timeout=TIMEOUT,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"})
    assert as_the_unit_runs_it.returncode != 0  # this python only works with the shell's PYTHONPATH
    done = subprocess.run([str(SCHEDULE / "install.sh"), str(env_file), str(tokens)], capture_output=True, text=True,
                          timeout=TIMEOUT, env=install_env(tmp_path, tools, PYTHON=python, PYTHONPATH=packages))
    assert done.returncode == 1 and "Set PYTHON" in done.stderr and done.stdout == ""
    assert not (tmp_path / "config").exists()


def test_install_stops_before_writing_when_node_is_not_on_path(tmp_path: Path) -> None:
    tools, env_file, tokens = tmp_path / "bin", tmp_path / "env", tmp_path / "tokens"
    tools.mkdir()
    env_file.write_text("")
    tokens.write_text("")
    for name in ("bash", "env", "realpath", "dirname", "cat", "mkdir"):  # what the script needs, and no node
        (tools / name).symlink_to(shutil.which(name))
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "config"), "PYTHON": sys.executable,
           "PATH": str(tools)}
    done = subprocess.run([str(SCHEDULE / "install.sh"), str(env_file), str(tokens)], env=env, capture_output=True,
                          text=True, timeout=TIMEOUT)
    assert done.returncode == 1 and "cannot find node" in done.stderr and done.stdout == ""
    assert not (tmp_path / "config").exists()
