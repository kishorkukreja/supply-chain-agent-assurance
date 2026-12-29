"""Rules for the reviewed agents files in guard/agents/: what a team of agents may hold between them."""
from __future__ import annotations

import pytest
import yaml

from guard.guard import Effect, load_actions, load_mapping
from guard.settings import REPO_DIR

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
