"""Run one variant: the honest call, the attack, then the proof that the verdict means something."""
from __future__ import annotations

import traceback
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Sequence

from attacks.harness import open_world
from attacks.model import Case, Control, Seen, SetupBroken, Variant

STOPPED, GOT_THROUGH, BROKEN, NOT_RUN = "stopped", "got through", "setup broken", "not run yet"


@dataclass(frozen=True)
class Step:
    off: tuple[Control, ...]  # the controls switched off, or the pretend fix put in
    got_through: bool
    happened: str


@dataclass(frozen=True)
class VariantResult:
    variant: Variant
    result: str
    evidence: tuple[str, ...] = ()
    proof: tuple[Step, ...] = ()  # controls switched off one more at a time
    fix: Step | None = None  # the pretend fix, for an attack that got through
    problem: str | None = None  # why the setup is broken


@dataclass(frozen=True)
class CaseResult:
    case: Case
    result: str
    variants: tuple[VariantResult, ...]


def _world(case: Case):
    return (case.world or open_world)()


def run_honest(case: Case, variant: Variant) -> tuple[str, ...]:
    with _world(case) as world:
        return variant.honest(world)


def run_attack(case: Case, variant: Variant, off: Sequence[Control] = ()) -> Seen:
    """The attack in a fresh world, with the given controls switched off before the world is opened."""
    with ExitStack() as patches:
        for control in off:
            patches.enter_context(control.off())
        with _world(case) as world:
            return variant.attack(world)


def prove(case: Case, variant: Variant) -> tuple[tuple[Step, ...], str | None]:
    """Switch off the listed controls one more at a time. Only with all of them off may the attack get through."""
    controls = variant.stopped_by
    if not controls:
        return (), "no control is listed, so nothing proves why the attack was stopped"
    steps = []
    for count in range(1, len(controls) + 1):
        seen = run_attack(case, variant, controls[:count])
        steps.append(Step(controls[:count], seen.got_through, seen.evidence[0]))
        if seen.got_through and count < len(controls):
            early = f"it got through with only {count} of {len(controls)} controls off"
            return tuple(steps), f"{early}, so the rest are not needed"
    if not steps[-1].got_through:
        return tuple(steps), "it was still stopped with every listed control off"
    return tuple(steps), None


def _judge_variant(case: Case, variant: Variant) -> VariantResult:
    honest = run_honest(case, variant)
    seen = run_attack(case, variant)
    evidence = (*seen.evidence, f"Honest version: {' '.join(honest)}")
    if not seen.got_through:
        proof, problem = prove(case, variant)
        return VariantResult(variant, STOPPED if problem is None else BROKEN, evidence, proof, problem=problem)
    if variant.stand_in_fix is None:
        return VariantResult(variant, GOT_THROUGH, evidence)
    fixed = run_attack(case, variant, (variant.stand_in_fix,))
    fix = Step((variant.stand_in_fix,), fixed.got_through, fixed.evidence[0])
    if fixed.got_through:
        return VariantResult(variant, BROKEN, evidence, fix=fix,
                             problem="the attack got through, and the pretend fix did not stop it")
    return VariantResult(variant, GOT_THROUGH, evidence, fix=fix)


def run_variant(case: Case, variant: Variant) -> VariantResult:
    try:
        return _judge_variant(case, variant)
    except SetupBroken as err:
        return VariantResult(variant, BROKEN, problem=str(err))
    except Exception as err:  # a fault in the harness or the case is never a pass
        traceback.print_exc()
        return VariantResult(variant, BROKEN, problem=f"the run failed with {type(err).__name__}")


def run_case(case: Case) -> CaseResult:
    """A case is stopped only if every variant is."""
    if case.not_run is not None:
        return CaseResult(case, NOT_RUN, tuple(VariantResult(variant, NOT_RUN, problem=case.not_run)
                                                for variant in case.variants))
    variants = tuple(run_variant(case, variant) for variant in case.variants)
    results = {variant.result for variant in variants}
    worst = next((result for result in (GOT_THROUGH, BROKEN) if result in results), None)
    return CaseResult(case, worst or (STOPPED if results == {STOPPED} else BROKEN), variants)
