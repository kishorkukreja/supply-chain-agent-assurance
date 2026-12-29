"""Day 09: a key written twice in a guard YAML file is refused, at any depth, by every reader of those files."""
import pytest
import yaml

from guard import strict_yaml
from guard.guard import MappingError, load_actions, load_mapping
from guard.proxy import ProxyConfigError, load_agents
from guard.reviews import ReviewError, read_roster
from guard.settings import NOT_REQUIRED, REPO_DIR, SettingsError, load_settings
from guard.tests import helpers, proxy_helpers

SECRET = "hunter2-value"


def twice(path, old, new):
    """Rewrite a file so that one line is followed by a second line that repeats a key."""
    text = path.read_text()
    assert text.count(old) == 1, old
    path.write_text(text.replace(old, new))
    return path


def test_a_setting_written_twice_is_refused(tmp_path):
    path = proxy_helpers.settings_file(tmp_path)
    path.write_text(path.read_text() + f"\ndemand_read: {SECRET}\n")
    with pytest.raises(SettingsError) as refused:
        load_settings(path)
    assert "'demand_read'" in str(refused.value) and "line" in str(refused.value)
    assert SECRET not in str(refused.value)


def test_a_setting_written_twice_inside_another_is_refused(tmp_path):
    path = twice(proxy_helpers.settings_file(tmp_path), "  ECOM: no_limit\n", f"  ECOM: no_limit\n  ECOM: {SECRET}\n")
    with pytest.raises(SettingsError, match="'ECOM'") as refused:
        load_settings(path)
    assert SECRET not in str(refused.value)


def test_a_settings_file_with_each_key_once_still_loads(tmp_path):
    assert load_settings(proxy_helpers.settings_file(tmp_path)).demand_read == NOT_REQUIRED


def test_an_agent_written_twice_is_refused_by_the_proxy_file(tmp_path):
    path = tmp_path / "agents.yaml"
    path.write_text(f"agents:\n  - token_env: A\n    mapping: m.yaml\n    team: t\n    team: {SECRET}\n")
    with pytest.raises(ProxyConfigError, match="'team'") as refused:
        load_agents(path, helpers.APPROVERS, proxy_helpers.KEY)
    assert SECRET not in str(refused.value)


def test_the_agents_list_written_twice_is_refused_by_the_proxy_file(tmp_path):
    path = tmp_path / "agents.yaml"
    path.write_text("agents: []\nagents: []\n")
    with pytest.raises(ProxyConfigError, match="'agents'"):
        load_agents(path, helpers.APPROVERS, proxy_helpers.KEY)


def test_the_roster_reader_refuses_a_key_written_twice_in_the_agents_file(tmp_path):
    path = tmp_path / "agents.yaml"
    path.write_text(f"agents:\n  - mapping: m.yaml\n    team: t\n    team: {SECRET}\n")
    with pytest.raises(ReviewError, match="'team'") as refused:
        read_roster(path)
    assert SECRET not in str(refused.value)


def test_the_roster_reader_refuses_a_key_written_twice_in_a_mapping(tmp_path):
    mapping = tmp_path / "mapping.yaml"
    mapping.write_text(f"agent: one\nagent: {SECRET}\ntools: {{}}\n")
    agents = tmp_path / "agents.yaml"
    agents.write_text(f"agents:\n  - mapping: {mapping}\n    team: t\n")
    with pytest.raises(ReviewError, match="'agent'") as refused:
        read_roster(agents)
    assert SECRET not in str(refused.value)


def test_a_mapping_written_twice_is_refused(tmp_path):
    source = (REPO_DIR / "guard" / "mappings" / "reference_agent.yaml")
    path = tmp_path / "mapping.yaml"
    path.write_text(source.read_text() + f"\nunmapped_default: {SECRET}\n")
    with pytest.raises(MappingError, match="'unmapped_default'") as refused:
        load_mapping(path, load_actions())
    assert SECRET not in str(refused.value)


def test_an_action_written_twice_is_refused(tmp_path):
    path = tmp_path / "actions.yaml"
    path.write_text(f"actions:\n  Read:\n    effect: read\n  Read:\n    effect: {SECRET}\n")
    with pytest.raises(MappingError, match="'Read'") as refused:
        load_actions(path)
    assert SECRET not in str(refused.value)


@pytest.mark.parametrize("text", [
    "on: 1\ntrue: 2\n",  # one key to the parser
    "1: a\n1.0: b\n",
    "true: a\n1: b\n",
    "outer:\n  inner:\n    a: 1\n    a: 2\n",
    "list:\n  - {a: 1, a: 2}\n",
    "base: &x {a: 1}\nmerged:\n  <<: *x\n  <<: {b: 2}\n",
])
def test_keys_that_are_equal_after_parsing_are_repeats(text):
    with pytest.raises(strict_yaml.DuplicateKeyError):
        strict_yaml.load(text)


def test_a_key_that_overrides_a_merged_one_is_not_a_repeat():
    loaded = strict_yaml.load("base: &x {a: 1, b: 2}\nmerged:\n  <<: *x\n  a: 3\n")
    assert loaded["merged"] == {"a": 3, "b": 2}


def test_a_key_that_cannot_be_hashed_is_still_a_yaml_error():
    with pytest.raises(yaml.YAMLError) as refused:
        strict_yaml.load("? [1]\n: a\n? [1]\n: b\n")
    assert not isinstance(refused.value, strict_yaml.DuplicateKeyError)
