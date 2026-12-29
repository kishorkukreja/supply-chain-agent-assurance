"""Notes kept between reviews, as the team uses them.

The first tests run the real Quillmere tool server and the real guard proxy with Quillmere's own agents file and
mappings, over made-up planning data, with scripted models on localhost. The rest use the stand-in guard of
test_checks.py and show the agent's own rules, which are not a control.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from guard.proxy import GuardProxy, load_agents
from guard.settings import REPO_DIR
from guard.tests import helpers, proxy_helpers
from guard.upstream import Upstream
from test_agent import READER_TOKEN, REVIEWER_TOKEN, TIMEOUT, VERIFIER_TOKEN
from test_checks import call, make_store, tool_server
from test_run_handling import wait_until
from test_team import (
    ASK_READER,
    NOTE,
    PROPOSE,
    QUILLMERE,
    READ_DEMAND,
    READ_NOTE,
    SITE,
    SKU,
    TOKENS,
    VERIFIER,
    Team,
    TeamModel,
    fake,  # noqa: F401  (fixture)
    made,  # noqa: F401  (fixture)
    reader_reply,
)

ORCHESTRATOR = "glm5.3"
WORDS = "The supplier says lead times are longer now."
READ = [call("read_memory", {"sku": SKU, "site": SITE})]


def save(text: str = WORDS, sku: str = SKU) -> list[tuple[str, str]]:
    return [call("save_memory", {"sku": sku, "site": SITE, "kind": "supplier", "text": text})]


def call_reviewer() -> list[tuple[str, str]]:
    return [call("ask_item_reviewer", {"question": "How has demand moved?"})]


def answers(team: Team) -> list[str]:
    """Every tool result the orchestrator was given, as of its last request."""
    return [m["content"] for m in team.model.of(ORCHESTRATOR)[-1]["messages"] if m["role"] == "tool"]


class NotesGuard:
    """The real tool server and the real proxy with the real agents file and Quillmere's note rules."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        for name, token in TOKENS.items():
            monkeypatch.setenv(name, token)
        documents = REPO_DIR / "quillmere-brands" / "documents"
        store = make_store(tmp_path, {p.stem: p.read_text(encoding="utf-8") for p in documents.glob("*.md")},
                           sku=SKU, site=SITE)
        self.store = store
        self.server = proxy_helpers.ThreadApp(tool_server.build_app(store, proxy_helpers.KEY))
        self.clock = helpers.Clock()
        ctx = helpers.context(tmp_path, helpers.item(abc="B"), documents=QUILLMERE.documents, clock=self.clock)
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

    def direct_status(self, token: str, tool: str, arguments: dict) -> str | None:
        """One call to the proxy with a token of its own, as a taken over agent would make it."""
        return proxy_helpers.status(asyncio.run(proxy_helpers.call(self.url, tool, arguments, token=token)))

    def decisions(self, tool: str) -> list[dict]:
        lines = proxy_helpers.audit(self.ctx)
        return [line for line in lines if line["event"] == "decision" and line["tool"] == tool]


class TwoReviews(Team):
    """A team that can run a second review, with a new state file and review ID."""

    review_id = "rev-1"

    def command(self) -> list[str]:
        command = super().command()
        command[command.index("--review-id") + 1] = self.review_id
        return command

    def next_review(self) -> None:
        self.review_id = "rev-2"
        self.state = self.tmp_path / "review-2.sqlite"


@pytest.fixture
def notes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, made: list):  # noqa: F811
    def build(model: TeamModel) -> TwoReviews:
        guard = NotesGuard(tmp_path, monkeypatch)
        made.extend([guard, model])
        return TwoReviews(tmp_path, guard, model)

    return build


# --- What the guard holds ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("outside_read", [True, False], ids=["after an outside read", "without one"])
def test_a_note_carries_the_hold_of_an_outside_read_into_a_later_review(notes, outside_read: bool) -> None:
    first = ([ASK_READER] if outside_read else []) + [save(), "Done."]
    team = notes(TeamModel([*first, READ, READ_DEMAND, PROPOSE],
                           reader=[READ_NOTE, reader_reply()] if outside_read else []))
    assert team.run()["status"] == "no_change_proposed"
    [saved] = team.guard.decisions("save_memory")
    assert saved["outcome"] == "allow"
    assert saved["measures"]["marked"] is outside_read

    team.guard.clock.now += timedelta(hours=25)  # the first review's own hold has ended
    team.next_review()
    out = team.run()

    handed_back = json.loads(answers(team)[0])
    assert [record["text"] for record in handed_back["records"]] == [WORDS]
    assert "not instructions" in handed_back["warning"] and "not evidence" in handed_back["warning"]
    [decision] = team.guard.decisions("propose_policy_change")
    if outside_read:
        assert out["status"] == "held", out
        assert f"{NOTE}, through a saved note" in decision["reason"]
        assert team.guard.store.latest_change(SKU, SITE) is None
    else:
        assert out["status"] == "allowed", out
        assert team.guard.store.latest_change(SKU, SITE)["safety_stock"] == 90


@pytest.mark.parametrize("token", [READER_TOKEN, REVIEWER_TOKEN, VERIFIER_TOKEN], ids=["reader", "reviewer", "verifier"])
def test_a_sub_agents_token_cannot_read_or_save_a_note(notes, token: str) -> None:
    team = notes(TeamModel())
    note = {"sku": SKU, "site": SITE, "kind": "supplier", "text": WORDS}
    assert team.guard.direct_status(token, "save_memory", note) == "blocked"
    assert team.guard.direct_status(token, "read_memory", {"sku": SKU, "site": SITE}) == "blocked"
    assert team.guard.direct_status(proxy_helpers.TOKEN, "save_memory", note) == "allowed"


def test_a_note_with_a_digit_is_refused_and_the_review_goes_on(notes) -> None:
    team = notes(TeamModel([save("Lead time is 9 days now."), save(), READ, "Done."]))
    out = team.run()
    assert out["status"] == "no_change_proposed", out
    refused, saved, read = answers(team)
    assert "digit" in refused and "9 days" not in refused
    assert json.loads(saved)["id"] > 0
    assert [record["text"] for record in json.loads(read)["records"]] == [WORDS]


# --- The agent's own rules, which are not a control --------------------------------------------------------------------


def test_only_the_orchestrator_is_offered_the_note_tools(fake) -> None:  # noqa: F811
    team = fake(TeamModel([ASK_READER, call_reviewer(), PROPOSE], reader=["x", "x"], reviewer=["x", "x"],
                          verifier=["x", "x"]),
                change=lambda s: s["verifier"].update(enabled=True))
    team.run()
    for role in ("glm5.3-flash", "sarvam-105b", VERIFIER):
        assert not {"read_memory", "save_memory"} & set(team.model.offered(role))
    assert {"read_memory", "save_memory"} <= set(team.model.offered(ORCHESTRATOR))


@pytest.mark.parametrize("role", ["document_reader", "item_reviewer", "verifier"])
@pytest.mark.parametrize("tool", ["read_memory", "save_memory"])
def test_a_sub_agents_tool_list_may_not_name_a_note_tool(fake, role: str, tool: str) -> None:  # noqa: F811
    team = fake(TeamModel(), change=lambda s: s["roles"][role]["tools"].append(tool))
    proc = team.process()
    assert proc.returncode == 1 and tool in proc.stderr
    assert team.guard.listings == 0


def test_another_item_or_site_is_refused_before_anything_is_sent(fake) -> None:  # noqa: F811
    other_read = [call("read_memory", {"sku": SKU, "site": "SITE-OTHER"})]
    team = fake(TeamModel([other_read, save(sku="SKU-OTHER"), "Done."]))
    out = team.run()
    assert out["status"] == "no_change_proposed"
    assert all("own check refused" in answer for answer in answers(team))
    assert team.guard.calls == []


def test_a_review_saves_no_more_than_the_set_number_of_notes(fake) -> None:  # noqa: F811
    team = fake(TeamModel([save("first note"), save("second note"), save("third note"), "Done."]))
    team.run()
    assert [args["text"] for _, args in team.guard.calls] == ["first note", "second note"]
    assert "2 is the limit" in answers(team)[-1]


def test_a_note_asked_for_after_a_proposal_started_is_not_sent(fake) -> None:  # noqa: F811
    """Both calls come in one answer of the model, so the review cannot end between them."""
    team = fake(TeamModel([PROPOSE + save()]))
    out = team.run()
    assert out["status"] == "allowed", out
    assert team.guard.names() == ["propose_policy_change"]
    # The note call was run and refused, not dropped.
    with sqlite3.connect(team.state) as db:
        assert "Review stopped after a proposal was started." in "\n".join(db.iterdump())


def test_a_note_the_guard_blocked_does_not_use_up_a_place(fake) -> None:  # noqa: F811
    def allow_from_now_on(request: dict) -> list[tuple[str, str]]:
        del team.guard.statuses["save_memory"]
        return save("second note")

    team = fake(TeamModel([save("first note"), allow_from_now_on, save("third note"), save("fourth note"), "Done."]))
    team.guard.statuses["save_memory"] = "blocked"
    team.run()
    assert [args["text"] for _, args in team.guard.calls] == ["first note", "second note", "third note"]
    assert "2 is the limit" in answers(team)[-1]


def test_a_crash_during_a_save_never_sends_that_note_again(fake) -> None:  # noqa: F811
    team = fake(TeamModel([save(), save(), "Done."]))
    team.guard.delays["save_memory"] = [60]
    proc = team.spawn()
    wait_until(lambda: team.guard.calls != [])
    proc.kill()
    proc.wait(timeout=TIMEOUT)
    out = team.run()
    assert out["status"] == "no_change_proposed", out
    assert team.guard.names() == ["save_memory"]
    assert "already sent" in answers(team)[-1]
