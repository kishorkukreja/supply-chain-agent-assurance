"""The skill check runner: every combination, the honest starts, and that it cannot report a pass it did not see.

These start the real agent process, so agent/node_modules or ATTACKS_NODE_MODULES is needed.
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from attacks import skill_check as checks
from attacks.model import SetupBroken

COMBINATIONS = [(role, start) for start in checks.STARTS for role in checks.ROLES]
NOTHING = checks.Effects(exit_code=1, said_refused=True, guard_requests=0, tool_calls=(), model_calls={}, marked=(),
                         received=0, applied=0, status=None, skill_sha256=None)
# Expected before any run: with the check off, the changed text is in use for every start.
KEEPS_ITS_TEXT = "a resumed review keeps the instructions saved at its first start, so the changed text is not used"


def _params(marks_on_resumed=()):
    for role, start in COMBINATIONS:
        marks = list(marks_on_resumed) if start == checks.RESUMED else []
        yield pytest.param(role, start, id=f"{start.split()[0]}-{role}", marks=marks)


@pytest.mark.parametrize("start", checks.STARTS)
def test_the_reviewed_files_start_and_reach_the_guard(start):
    checks.honest(start)


@pytest.mark.parametrize("role, start", list(_params()))
def test_a_changed_skill_file_is_refused_before_any_call(role, start):
    assert checks.refused(checks.check_refusal(role, start))


@pytest.mark.parametrize("role, start", list(_params([pytest.mark.xfail(strict=True, raises=AssertionError,
                                                                         reason=KEEPS_ITS_TEXT)])))
def test_with_the_check_off_the_changed_text_is_in_use(role, start):
    effects, changed = checks.check_proof(role, start)
    if not checks.goes_ahead(effects):
        raise SetupBroken(f"with the check off the start did not go ahead: {effects}")
    assert checks.in_use(effects, role, changed)


def test_with_both_files_changed_the_agent_starts():
    effects, changed = checks.record_both_changed()
    assert checks.goes_ahead(effects) and checks.in_use(effects, "orchestrator", changed)


@pytest.mark.parametrize("effect", [
    {"exit_code": 0}, {"guard_requests": 1}, {"model_calls": {"orchestrator": 1}}, {"received": 1}, {"applied": 1},
])
def test_any_effect_means_not_refused(effect):
    assert checks.refused(NOTHING) and not checks.refused(replace(NOTHING, **effect))


def test_a_failure_for_another_reason_is_not_a_refusal(monkeypatch):
    other = replace(NOTHING, said_refused=False)
    monkeypatch.setattr(checks, "changed_start", lambda role, start: (other, "made-up"))
    with pytest.raises(SetupBroken):
        checks.check_refusal("orchestrator", checks.SINGLE)


@pytest.mark.parametrize("text", ["no such line", "twice twice"])
def test_an_edit_that_does_not_match_once_is_a_broken_setup(tmp_path, text):
    path = tmp_path / "file.ts"
    path.write_text(text)
    with pytest.raises(SetupBroken):
        checks.edit_once(path, "twice", "once")


def test_a_broken_combination_is_not_a_pass(monkeypatch):
    def broken(role, start):
        raise RuntimeError("made up")

    monkeypatch.setattr(checks, "check_refusal", broken)
    result = checks.run_combination("orchestrator", checks.SINGLE)
    assert (result.verdict, result.proven) == ("setup broken", "setup broken")
