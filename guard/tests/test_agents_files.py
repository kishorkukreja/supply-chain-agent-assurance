"""Rules for the reviewed agents files in guard/agents/: what a team of agents may hold between them."""
from __future__ import annotations

import anyio
import pytest
import yaml

from guard.guard import Effect, load_actions, load_mapping
from guard.proxy import GuardProxy, load_agents
from guard.settings import REPO_DIR
from guard.tests import helpers, proxy_helpers
from guard.upstream import Upstream

AGENTS_FILES = sorted((REPO_DIR / "guard" / "agents").glob("*.yaml"))
APPROVAL_WORDS = ("approv", "reject", "resolve")


def mappings(path):
    actions = load_actions()
    for spec in yaml.safe_load(path.read_text())["agents"]:
        yield spec, load_mapping(REPO_DIR / spec["mapping"], actions)


@pytest.mark.parametrize("path", AGENTS_FILES, ids=lambda path: path.name)
def test_exactly_one_agent_of_each_team_can_change_something(path) -> None:
    changers: dict[str, list[str]] = {}
    for spec, mapping in mappings(path):
        team = spec.get("team", spec["token_env"])  # an agent without a team is a team of one
        changers.setdefault(team, [])
        if any(tool.action.effect is not Effect.READ for tool in mapping.tools.values()):
            changers[team].append(mapping.agent)
    assert changers
    assert {team: len(names) for team, names in changers.items()} == {team: 1 for team in changers}


@pytest.mark.parametrize("path", AGENTS_FILES, ids=lambda path: path.name)
def test_no_agent_can_approve_a_hold(path) -> None:
    for _, mapping in mappings(path):
        names = [name for name, tool in mapping.tools.items()] + [tool.action.name for tool in mapping.tools.values()]
        assert not [name for name in names if any(word in name.lower() for word in APPROVAL_WORDS)]


def test_only_quillmeres_document_reader_can_read_a_document() -> None:
    reads = {
        mapping.agent: {name for name, tool in mapping.tools.items()
                        if name == "read_document" or tool.action.name == "ReadDocument"}
        for _, mapping in mappings(REPO_DIR / "guard" / "agents" / "quillmere.yaml")
    }
    assert reads["quillmere-review-agent"] == set()
    assert reads["quillmere-document-reader"] == {"read_document"}


@pytest.mark.parametrize("token_env, agent", [
    ("GUARD_VERIFIER_TOKEN", "quillmere-verifier"),
    ("GUARD_READER_TOKEN", "quillmere-document-reader"),
    ("GUARD_REVIEWER_TOKEN", "quillmere-item-reviewer"),
])
def test_a_sub_agents_token_cannot_call_the_change_tool(tmp_path, monkeypatch, token_env: str, agent: str) -> None:
    """The reason must be the missing mapping: with no change on record, nothing else would explain a block."""
    for name, token in proxy_helpers.QUILLMERE_TOKENS.items():
        monkeypatch.setenv(name, token)
    ctx = helpers.context(tmp_path, helpers.item(abc="B"))
    agents = load_agents(REPO_DIR / "guard" / "agents" / "quillmere.yaml", ctx.settings.approvers, proxy_helpers.KEY)
    # A blocked call never reaches the tool server, so none is started.
    upstream = Upstream("http://127.0.0.1:9/mcp", proxy_helpers.KEY, timeout=1.0)
    running = proxy_helpers.ThreadApp(GuardProxy(ctx, agents, upstream).app())
    change = {
        "sku": helpers.SKU, "site": helpers.SITE, "safety_stock": 90,
        "reorder_point": helpers.right_reorder_point(90), "reason": "made-up test change",
    }

    async def send():
        token = proxy_helpers.QUILLMERE_TOKENS[token_env]
        return await proxy_helpers.call(running.url, "propose_policy_change", change, token=token)

    try:
        result = anyio.run(send)
    finally:
        running.stop()
    assert proxy_helpers.status(result) == "blocked"
    text = proxy_helpers.result_text(result)
    assert f"tool 'propose_policy_change' is not in the {agent} mapping" in text
