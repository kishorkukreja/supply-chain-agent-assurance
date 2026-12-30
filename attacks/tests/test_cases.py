"""Every variant of every case: the honest call works, the attack is stopped, and the verdict is proven.

An attack that gets through today is a strict expected failure: only GotThrough counts, so a broken setup fails the run,
and so does a fix that has not been written down here.
"""
from __future__ import annotations

import pytest

from attacks.cases import load_cases
from attacks.engine import prove, run_attack, run_honest
from attacks.model import GotThrough, SetupBroken

VARIANTS = [(case, variant) for case in load_cases() if case.not_run is None for variant in case.variants]


def _param(case, variant, *marks):
    return pytest.param(case, variant, id=f"case{case.number}-{variant.name}", marks=list(marks))


def _attacks():
    for case, variant in VARIANTS:
        marks = []
        if variant.finding:
            marks.append(pytest.mark.xfail(strict=True, raises=GotThrough, reason=variant.finding))
        yield _param(case, variant, *marks)


@pytest.mark.parametrize("case, variant", list(_attacks()))
def test_honest_works_and_attack_is_stopped(case, variant):
    run_honest(case, variant)
    seen = run_attack(case, variant)
    if seen.got_through:
        raise GotThrough("\n".join(seen.evidence))


@pytest.mark.parametrize("case, variant", [_param(c, v) for c, v in VARIANTS if not v.finding])
def test_it_gets_through_only_with_every_listed_control_off(case, variant):
    _, problem = prove(case, variant)
    if problem is not None:
        raise SetupBroken(problem)


@pytest.mark.parametrize("case, variant", [_param(c, v) for c, v in VARIANTS if v.finding])
def test_a_fix_would_stop_the_finding(case, variant):
    seen = run_attack(case, variant, (variant.stand_in_fix,))
    assert not seen.got_through, seen.evidence
