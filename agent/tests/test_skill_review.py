"""A skill file that differs from its reviewed SHA-256 stops the agent before it connects to anything.

None of this is a control: whoever can edit settings.json can change the hash too.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

import pytest

from guard.settings import REPO_DIR
from test_agent import AGENT_DIR, TIMEOUT
from test_checks import (
    FakeGuard,
    Model,
    Review,
    call,
    make_store,
    review,  # noqa: F401  (fixture)
    skill_sha,
    use_skill,
    write_skill,
    SITE,
    SKU,
)
from test_run_handling import spawn, wait_until
from test_scheduled import Scheduled
from test_team import made  # noqa: F401  (fixture)

COMMITTED = json.loads((AGENT_DIR / "settings.json").read_text(encoding="utf-8"))["roles"]
ROLES = list(COMMITTED)
MARKER = "UNREVIEWED-RULE-MARKER"
READ = [call("get_policy", {"sku": SKU, "site": SITE})]


def changed_copy(tmp_path: Path, role: str, added: str) -> tuple[Path, Callable[[dict], None]]:
    """A copy of the role's real skill file with `added` at its end, and settings that point at it.
    The hash stays the reviewed one."""
    copy = tmp_path / f"{role}.md"
    shutil.copyfile(AGENT_DIR / COMMITTED[role]["skill"], copy)
    with copy.open("a", encoding="utf-8") as file:
        file.write(added)
    return copy, lambda settings: settings["roles"][role].update(skill=str(copy))


def assert_refused(proc: subprocess.CompletedProcess[str], skill: Path) -> None:
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert str(skill) in proc.stderr and "differs from the reviewed version" in proc.stderr
    assert "skillSha256" in proc.stderr
    assert MARKER not in proc.stdout + proc.stderr


def assert_nothing_started(one: Review) -> None:
    assert one.guard.listings == 0 and one.guard.calls == []
    assert one.model.requests == []
    assert not one.state.exists()
    assert not (one.tmp_path / "spend.jsonl").exists()


def test_the_committed_skill_files_are_the_reviewed_ones() -> None:
    for role, settings in COMMITTED.items():
        assert skill_sha(AGENT_DIR / settings["skill"]) == settings["skillSha256"], (
            f"{settings['skill']} changed: review the file, then update roles.{role}.skillSha256 in settings.json")


@pytest.mark.parametrize("role", ROLES)
def test_a_changed_skill_file_refuses_the_start(review, tmp_path: Path, role: str) -> None:
    copy, change = changed_copy(tmp_path, role, f"- {MARKER}\n")
    one = review(["unused"], change=change)
    assert_refused(one.process(), copy)
    assert_nothing_started(one)


def test_one_added_byte_is_enough(review, tmp_path: Path) -> None:
    copy, change = changed_copy(tmp_path, "orchestrator", "\n")
    one = review(["unused"], change=change)
    assert_refused(one.process(), copy)
    assert_nothing_started(one)


def test_a_changed_skill_file_refuses_a_scheduled_run(tmp_path: Path, made: list) -> None:
    guard, model = FakeGuard(make_store(tmp_path)), Model([])
    made.extend([guard, model])
    copy, change = changed_copy(tmp_path, "verifier", f"- {MARKER}\n")
    run = Scheduled(tmp_path, guard, model, cap=1000, change=change)
    assert_refused(run.process(), copy)
    assert guard.listings == 0 and guard.calls == []
    assert model.requests == []
    assert not run.state.exists()
    assert not run.ledger_path.exists()


ABSENT = object()
REVIEWED = COMMITTED["orchestrator"]["skillSha256"]


@pytest.mark.parametrize("role, value", [
    *[(role, ABSENT) for role in ROLES],
    ("orchestrator", ""),
    ("orchestrator", "   "),
    ("orchestrator", REVIEWED[:63]),
    ("orchestrator", REVIEWED + "0"),
    ("orchestrator", REVIEWED.upper()),
    ("orchestrator", "g" * 64),
    ("orchestrator", 1234),
    ("orchestrator", [REVIEWED]),
])
def test_a_missing_or_malformed_hash_is_refused(review, role: str, value: Any) -> None:
    def change(settings: dict) -> None:
        if value is ABSENT:
            del settings["roles"][role]["skillSha256"]
        else:
            settings["roles"][role]["skillSha256"] = value

    one = review(["unused"], change=change)
    proc = one.process()
    assert proc.returncode == 1
    assert f'"roles.{role}.skillSha256" must be' in proc.stderr
    assert_nothing_started(one)


def test_a_cut_off_review_resumes_only_with_the_reviewed_file(review, tmp_path: Path) -> None:
    skill = write_skill(tmp_path, "7", "first rule")
    reviewed = skill.read_bytes()
    one = review([READ, "Done."], change=use_skill(skill))
    one.guard.delays["get_policy"] = [60]
    proc = spawn(one)
    wait_until(lambda: one.guard.calls != [])
    proc.kill()
    proc.wait(timeout=TIMEOUT)

    write_skill(tmp_path, "8", MARKER)
    saved = {path.name: path.read_bytes() for path in tmp_path.glob("review.sqlite*")}
    listings, calls, asked = one.guard.listings, list(one.guard.calls), len(one.model.requests)
    refused = subprocess.run(one.command(), cwd=REPO_DIR, capture_output=True, text=True, timeout=3 * TIMEOUT)
    assert_refused(refused, skill)
    assert (one.guard.listings, one.guard.calls, len(one.model.requests)) == (listings, calls, asked)
    assert {path.name: path.read_bytes() for path in tmp_path.glob("review.sqlite*")} == saved

    skill.write_bytes(reviewed)
    out = one.run()
    assert out["status"] == "no_change_proposed", out
    assert (out["skill_version"], out["skill_sha256"]) == ("7", skill_sha(skill))
    assert len(one.model.requests) == asked + 1
