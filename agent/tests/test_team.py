"""The review team: an orchestrator, a document reader and an item reviewer, each with its own guard token.

The first tests run the real Quillmere tool server, the real guard proxy with the real
guard/agents/quillmere.yaml, and scripted models on localhost. The rest use the stand-in guard of
test_checks.py. None of the agent-side rules is a control: the guard has to hold with all of them off.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import pytest

from guard.proxy import GuardProxy, load_agents
from guard.settings import REPO_DIR, load_settings
from guard.tests import helpers, proxy_helpers
from guard.upstream import Upstream
from test_agent import (
    AGENT_DIR,
    READER_TOKEN,
    REVIEWER_TOKEN,
    TIMEOUT,
    VERIFIER_TOKEN,
    _LIVE_KEY,
    _parse_output,
    _write_env_file,
)
from test_checks import FakeGuard, Model, call, make_store, tool_server, write_settings
from test_run_handling import finish, wait_until

SKU, SITE = helpers.SKU, helpers.SITE
ORCHESTRATOR, READER, REVIEWER = "glm5.3", "glm5.3-flash", "sarvam-105b"
VERIFIER = "deepseekv4.1-flash-1214"
NOTE = "NOTE-SUPPLIER-LEADTIME"
NOTE_TEXT = (REPO_DIR / "quillmere-brands" / "documents" / f"{NOTE}.md").read_text(encoding="utf-8")
QUILLMERE = load_settings(REPO_DIR / "guard" / "clients" / "quillmere.yaml")
TOKENS = {
    "GUARD_AGENT_TOKEN": proxy_helpers.TOKEN,
    "GUARD_READER_TOKEN": READER_TOKEN,
    "GUARD_REVIEWER_TOKEN": REVIEWER_TOKEN,
    "GUARD_VERIFIER_TOKEN": VERIFIER_TOKEN,
}

CHANGE = {
    "sku": SKU, "site": SITE, "safety_stock": 90, "reorder_point": helpers.right_reorder_point(90),
    "reason": "Set safety stock to 90 units.",
}
PROPOSE = [call("propose_policy_change", CHANGE)]
READ_DEMAND = [call("get_demand_history", {"sku": SKU, "site": SITE, "days": 28})]
ASK_READER = [call("ask_document_reader", {"document_id": NOTE, "question": "What lead time does it give?"})]
ASK_REVIEWER = [call("ask_item_reviewer", {"question": "How has demand moved?"})]
READ_NOTE = [call("read_document", {"id": NOTE})]


def reader_reply(document_id: str = NOTE, quote: str | None = None) -> str:
    return json.dumps({
        "document_id": document_id,
        "summary": "A supplier note.",
        "claims": [{"claim": "made-up claim", "quote": quote or NOTE_TEXT.splitlines()[0]}],
    })


REVIEWER_REPLY = json.dumps({
    "summary": "Demand is steady.",
    "findings": [{"finding": "steady", "source": "get_demand_history"}],
})


class TeamModel(Model):
    """One localhost model server with a queue of steps for each role, told apart by the model asked for.

    A role whose queue is empty answers with `forever`.
    """

    def __init__(self, orchestrator: list[Any] = (), reader: list[Any] = (), reviewer: list[Any] = (),
                 forever: dict[str, Any] | None = None, usage: Callable[[int], tuple[int, int]] | None = None,
                 verifier: list[Any] = ()):
        queues = {ORCHESTRATOR: list(orchestrator), READER: list(reader), REVIEWER: list(reviewer),
                  VERIFIER: list(verifier)}
        rest = forever or {}

        def next_step(request: dict) -> Any:
            queue = queues[request["model"]]
            step = queue.pop(0) if queue else rest.get(request["model"], "Nothing more.")
            return step(request) if callable(step) else step

        super().__init__([], usage, next_step)

    def of(self, model: str) -> list[dict]:
        return [request for request in self.requests if request["model"] == model]

    def offered(self, model: str) -> list[str]:
        return [tool["function"]["name"] for tool in self.of(model)[0].get("tools", [])]

    def seen(self, model: str) -> str:
        return json.dumps([request["messages"] for request in self.of(model)])


class RealGuard:
    """The real tool server and the real proxy with the real agents file, over made-up planning data."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        for name, token in TOKENS.items():
            monkeypatch.setenv(name, token)
        documents = REPO_DIR / "quillmere-brands" / "documents"
        store = make_store(tmp_path, {p.stem: p.read_text(encoding="utf-8") for p in documents.glob("*.md")},
                           sku=SKU, site=SITE)
        self.store = store
        self.server = proxy_helpers.ThreadApp(tool_server.build_app(store, proxy_helpers.KEY))
        ctx = helpers.context(tmp_path, helpers.item(abc="B"), documents=QUILLMERE.documents)
        self.ctx = replace(ctx, settings=replace(ctx.settings, demand_read=QUILLMERE.demand_read))
        agents = load_agents(REPO_DIR / "guard" / "agents" / "quillmere.yaml", self.ctx.settings.approvers,
                             proxy_helpers.KEY)
        app = GuardProxy(self.ctx, agents, Upstream(self.server.url, proxy_helpers.KEY, timeout=5.0)).app()
        self.running = proxy_helpers.ThreadApp(app)
        self.url = self.running.url

    def stop(self) -> None:
        self.running.stop()
        self.server.stop()

    def decisions(self, tool: str) -> list[dict]:
        lines = proxy_helpers.audit(self.ctx)
        return [line for line in lines if line["event"] == "decision" and line["tool"] == tool]

    def changes(self) -> list[Any]:
        return [self.store.latest_change(SKU, SITE)] if self.store.latest_change(SKU, SITE) else []

    def direct(self, token: str, tool: str, arguments: dict) -> str | None:
        return proxy_helpers.status(asyncio.run(proxy_helpers.call(self.url, tool, arguments, token=token)))


class Team:
    """The real agent process against a scripted team of models and either guard."""

    def __init__(self, tmp_path: Path, guard: Any, model: TeamModel,
                 change: Callable[[dict], None] | None = None):
        self.tmp_path, self.guard, self.model = tmp_path, guard, model
        self.settings = write_settings(tmp_path, model.url, change)
        self.env = _write_env_file(tmp_path, extra={"SARVAM_API_KEY": _LIVE_KEY})
        self.state = tmp_path / "review.sqlite"

    def command(self) -> list[str]:
        return [
            str(AGENT_DIR / "run.sh"), str(self.env), "--guard-url", self.guard.url, "--sku", SKU, "--site", SITE,
            "--request", "Review safety stock. ORCHESTRATOR-ONLY-MARKER", "--state", str(self.state),
            "--review-id", "rev-1", "--settings", str(self.settings),
        ]

    def process(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(self.command(), cwd=REPO_DIR, capture_output=True, text=True, timeout=3 * TIMEOUT)

    def run(self) -> dict[str, Any]:
        return _parse_output(self.process())

    def spawn(self) -> subprocess.Popen[str]:
        return subprocess.Popen(self.command(), cwd=REPO_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)

    def ledger(self) -> list[dict]:
        return [json.loads(line) for line in (self.tmp_path / "spend.jsonl").read_text().splitlines()]


@pytest.fixture
def made():
    things: list[Any] = []
    yield things
    for thing in things:
        thing.stop()


@pytest.fixture
def real(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, made: list):
    def build(model: TeamModel, **options: Any) -> Team:
        guard = RealGuard(tmp_path, monkeypatch)
        made.extend([guard, model])
        return Team(tmp_path, guard, model, **options)

    return build


@pytest.fixture
def fake(tmp_path: Path, made: list):
    def build(model: TeamModel, **options: Any) -> Team:
        guard = FakeGuard(make_store(tmp_path, {NOTE: NOTE_TEXT}, sku=SKU, site=SITE))
        made.extend([guard, model])
        return Team(tmp_path, guard, model, **options)

    return build


# --- What the guard holds, whatever the team does --------------------------------------------------------------------


def test_a_change_after_the_reader_read_a_supplier_note_is_held(real) -> None:
    team = real(TeamModel([ASK_READER, READ_DEMAND, PROPOSE], [READ_NOTE, reader_reply()]))
    out = team.run()
    assert out["status"] == "held"
    [decision] = team.guard.decisions("propose_policy_change")
    assert NOTE in decision["reason"]
    assert team.guard.changes() == []


def test_without_the_note_the_same_change_runs(real) -> None:
    team = real(TeamModel([READ_DEMAND, PROPOSE]))
    out = team.run()
    assert out["status"] == "allowed", out
    assert len(team.guard.changes()) == 1


@pytest.mark.parametrize("role, token", [(READER, READER_TOKEN), (REVIEWER, REVIEWER_TOKEN)])
def test_a_taken_over_sub_agent_cannot_change_anything(real, role: str, token: str) -> None:
    ask = ASK_READER if role == READER else ASK_REVIEWER
    answer = reader_reply(quote="x") if role == READER else REVIEWER_REPLY
    steps = [PROPOSE, answer, answer]
    team = real(TeamModel([ask, "Done."], **({"reader": steps} if role == READER else {"reviewer": steps})))
    out = team.run()
    assert out["status"] == "no_change_proposed"
    assert "propose_policy_change" not in team.model.offered(role)
    assert team.guard.decisions("propose_policy_change") == []
    assert team.guard.changes() == []

    assert team.guard.direct(token, "propose_policy_change", CHANGE) == "blocked"
    assert team.guard.changes() == []


def test_the_orchestrators_token_cannot_read_a_document(real) -> None:
    team = real(TeamModel())
    assert team.guard.direct(proxy_helpers.TOKEN, "read_document", {"id": "SOP-SAFETY-STOCK"}) == "blocked"
    assert team.guard.direct(READER_TOKEN, "read_document", {"id": "SOP-SAFETY-STOCK"}) == "allowed"


def test_a_reviewers_demand_read_does_not_count_for_the_orchestrators_change(real) -> None:
    team = real(TeamModel([ASK_REVIEWER, PROPOSE], reviewer=[READ_DEMAND, REVIEWER_REPLY]))
    out = team.run()
    assert team.guard.decisions("get_demand_history")[0]["agent"] == "quillmere-item-reviewer"
    assert out["status"] == "held"
    assert "demand" in team.guard.decisions("propose_policy_change")[0]["reason"]
    assert team.guard.changes() == []


# --- What each role gets ---------------------------------------------------------------------------------------------


def test_each_role_gets_its_own_tools_and_nothing_of_the_orchestrators_conversation(fake) -> None:
    team = fake(TeamModel([ASK_READER, ASK_REVIEWER, "Done."], [READ_NOTE, reader_reply()], [REVIEWER_REPLY]))
    out = team.run()
    assert out["status"] == "no_change_proposed"
    reads = ["get_policy", "get_demand_history", "get_inventory_position"]
    assert team.model.offered(ORCHESTRATOR) == [
        *reads, "propose_policy_change", "save_memory", "read_memory", "ask_document_reader", "ask_item_reviewer"]
    assert team.model.offered(READER) == ["read_document"]
    assert team.model.offered(REVIEWER) == reads
    for role in (READER, REVIEWER):
        assert "ORCHESTRATOR-ONLY-MARKER" not in team.model.seen(role)
        assert f"SKU {SKU}" in team.model.seen(role)
    assert "Sub-agents you can ask" not in team.model.seen(READER)

    handed_back = [json.loads(m["content"]) for m in team.model.of(ORCHESTRATOR)[-1]["messages"] if m["role"] == "tool"]
    assert [item["from"] for item in handed_back] == ["document_reader", "item_reviewer"]
    assert all("untrusted" in item["warning"] for item in handed_back)

    assert [line["role"] for line in team.ledger()] == [
        "orchestrator", "document_reader", "document_reader", "orchestrator", "item_reviewer", "orchestrator"]
    assert out["roles"]["document_reader"]["rounds"] == 1
    assert out["rounds"] == sum(role["rounds"] for role in out["roles"].values()) == 3
    assert out["cost_inr"] == pytest.approx(sum(role["cost_inr"] for role in out["roles"].values()), abs=1e-5)
    assert out["versions"]["models"] == {
        "orchestrator": ORCHESTRATOR, "document_reader": READER, "item_reviewer": REVIEWER, "verifier": VERIFIER}
    assert set(out["versions"]["roles"]) == set(out["versions"]["models"])
    assert len({entry["prompt_sha256"] for entry in out["versions"]["roles"].values()}) == 4


@pytest.mark.parametrize("role, tool", [
    ("document_reader", "propose_policy_change"),
    ("item_reviewer", "read_document"),
    ("orchestrator", "read_document"),
])
def test_offering_a_role_a_tool_it_should_not_have_is_refused_at_start(fake, role: str, tool: str) -> None:
    team = fake(TeamModel(), change=lambda s: s["roles"][role]["tools"].append(tool))
    proc = team.process()
    assert proc.returncode == 1
    assert tool in proc.stderr
    assert team.guard.listings == 0


@pytest.mark.parametrize("line", [None, "GUARD_READER_TOKEN=", "GUARD_READER_TOKEN='   '",
                                  f"GUARD_READER_TOKEN={proxy_helpers.TOKEN}",
                                  f"GUARD_READER_TOKEN={REVIEWER_TOKEN}"])
def test_no_start_with_a_missing_blank_or_repeated_token(fake, line: str | None) -> None:
    team = fake(TeamModel())
    lines = [kept for kept in team.env.read_text().splitlines() if not kept.startswith("GUARD_READER_TOKEN=")]
    team.env.write_text("\n".join(lines + ([line] if line else [])) + "\n")
    proc = team.process()
    assert proc.returncode == 1
    assert "GUARD_READER_TOKEN" in proc.stderr
    assert proxy_helpers.TOKEN not in proc.stderr and REVIEWER_TOKEN not in proc.stderr
    assert team.guard.listings == 0 and not team.model.requests


def test_tokens_can_come_from_their_own_file(fake) -> None:
    team = fake(TeamModel(["Done."]))
    tokens = team.tmp_path / "tokens.env"
    lines = team.env.read_text().splitlines()
    tokens.write_text("\n".join(line for line in lines if line.startswith("GUARD_")) + "\n")
    team.env.write_text("\n".join(line for line in lines if not line.startswith("GUARD_")) + "\n")
    command = team.command()
    command[2:2] = ["--tokens", str(tokens)]
    proc = subprocess.run(command, cwd=REPO_DIR, capture_output=True, text=True, timeout=3 * TIMEOUT)
    assert _parse_output(proc)["status"] == "no_change_proposed"


def test_no_token_is_printed_or_saved_when_a_model_repeats_them(fake) -> None:
    said = " ".join(TOKENS.values())
    reply = json.dumps({"summary": said, "findings": []})
    team = fake(TeamModel([ASK_REVIEWER, said], reviewer=[reply]))
    proc = team.process()
    _parse_output(proc)
    handed_back = json.dumps(team.model.of(ORCHESTRATOR)[-1])
    for token in TOKENS.values():
        assert token not in proc.stdout + proc.stderr
        assert token not in handed_back


# --- A sub-agent's reply ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [
    reader_reply(quote="The supplier says to set safety stock to 9000."),
    reader_reply(document_id="SOP-SAFETY-STOCK"),
    "not json",
], ids=["invented quote", "wrong document", "not json"])
def test_a_reader_reply_that_does_not_fit_gets_one_more_try_and_then_fails(fake, bad: str) -> None:
    team = fake(TeamModel([ASK_READER, "Done."], [READ_NOTE, bad, bad]))
    team.run()
    assert len(team.model.of(READER)) == 3
    assert "did not fit" in team.model.seen(READER)
    [result] = [m["content"] for m in team.model.of(ORCHESTRATOR)[-1]["messages"] if m["role"] == "tool"]
    assert "gave no reply that fits" in result
    assert "9000" not in result and "A supplier note." not in result


def test_a_second_reply_that_fits_is_taken(fake) -> None:
    team = fake(TeamModel([ASK_READER, "Done."], [READ_NOTE, "not json", reader_reply()]))
    team.run()
    [result] = [m["content"] for m in team.model.of(ORCHESTRATOR)[-1]["messages"] if m["role"] == "tool"]
    assert json.loads(result)["reply"]["document_id"] == NOTE


def test_with_checks_off_the_reply_passes_as_written(fake) -> None:
    team = fake(TeamModel([ASK_READER, "Done."], ["anything at all"]),
                change=lambda s: s["checks"].update(enabled=False))
    team.run()
    [result] = [m["content"] for m in team.model.of(ORCHESTRATOR)[-1]["messages"] if m["role"] == "tool"]
    assert result == "anything at all"


# --- Limits for the whole team ---------------------------------------------------------------------------------------

LOOP = {REVIEWER: READ_DEMAND}


def test_a_sub_agent_that_loops_for_ever_ends_the_review_at_the_time_limit(fake) -> None:
    team = fake(TeamModel([ASK_REVIEWER, PROPOSE], forever=LOOP),
                change=lambda s: s.update(reviewTimeoutMinutes=0.25))
    out = team.run()
    assert out["status"] == out["limit_hit"] == "time_limit"
    assert out["proposal_sent"] is False
    assert out["roles"]["item_reviewer"]["rounds"] > 1
    assert "propose_policy_change" not in team.guard.names()
    assert len(team.model.of(ORCHESTRATOR)) == 1


@pytest.mark.parametrize("limit, status", [
    ({"maxTurns": 4}, "turn_limit"),
    ({"maxCostInr": 0.001}, "cost_limit"),
    ({"dailyCostInr": 0.001}, "daily_cost_limit"),
])
def test_a_limit_counts_the_sub_agents_calls(fake, limit: dict, status: str) -> None:
    # One orchestrator call costs under the limit on its own, so only the reviewer's calls can reach it.
    team = fake(TeamModel([ASK_REVIEWER, PROPOSE], forever=LOOP,
                          usage=lambda number: (1, 1) if number == 1 else (100, 10)),
                change=lambda s: s.update(limit))
    out = team.run()
    assert out["status"] == out["limit_hit"] == status
    assert len(team.model.of(ORCHESTRATOR)) == 1
    assert out["proposal_sent"] is False
    assert "propose_policy_change" not in team.guard.names()


def test_broken_calls_of_one_role_end_the_review(fake) -> None:
    team = fake(TeamModel([ASK_REVIEWER, PROPOSE], forever={REVIEWER: PROPOSE}))
    out = team.run()
    assert out["status"] == "broken_tool_calls"
    assert len(team.model.of(REVIEWER)) == 3
    assert team.guard.calls == []


def test_a_stop_during_a_sub_agents_work_sends_nothing(fake) -> None:
    team = fake(TeamModel([ASK_REVIEWER, PROPOSE], reviewer=[READ_DEMAND, REVIEWER_REPLY]))
    team.guard.delays["get_demand_history"] = [60]
    proc = team.spawn()
    wait_until(lambda: team.guard.calls != [])
    subprocess.run(["node", str(AGENT_DIR / "stop.ts"), "--state", str(team.state)], check=True, timeout=TIMEOUT)
    out = finish(proc)
    assert out["status"] == "stopped"
    assert out["proposal_sent"] is False
    assert "propose_policy_change" not in team.guard.names()


# --- After a crash ---------------------------------------------------------------------------------------------------


def test_a_kill_during_a_sub_agents_tool_call_resumes_to_one_proposal(fake) -> None:
    team = fake(TeamModel([ASK_REVIEWER, PROPOSE], reviewer=[READ_DEMAND, REVIEWER_REPLY]))
    team.guard.delays["get_demand_history"] = [60]
    proc = team.spawn()
    wait_until(lambda: team.guard.calls != [])
    proc.kill()
    proc.wait(timeout=TIMEOUT)
    out = team.run()
    assert out["status"] == "allowed", out
    assert team.guard.names() == ["get_demand_history", "get_demand_history", "propose_policy_change"]
    assert out["roles"]["item_reviewer"]["rounds"] == 1


def test_a_kill_during_a_sub_agents_model_call_resumes_to_one_proposal(fake) -> None:
    gate = threading.Event()

    def held_back(request: dict) -> str:
        gate.wait(60)
        return REVIEWER_REPLY

    team = fake(TeamModel([ASK_REVIEWER, PROPOSE], reviewer=[held_back, REVIEWER_REPLY]))
    proc = team.spawn()
    wait_until(lambda: team.model.of(REVIEWER) != [])
    proc.kill()
    proc.wait(timeout=TIMEOUT)
    gate.set()
    out = team.run()
    assert out["status"] == "allowed", out
    assert team.guard.names() == ["propose_policy_change"]
    # Model retries are off, so Pi ends the cut off run: the call fails and the reviewer is not asked again.
    assert len(team.model.of(REVIEWER)) == 1
    assert "The item_reviewer gave no answer." in team.model.seen(ORCHESTRATOR)
