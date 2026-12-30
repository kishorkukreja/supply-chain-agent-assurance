"""Turn results into the two result files. No times, ports, temp paths or tokens, so two runs give the same bytes."""
from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Sequence

from attacks.engine import BROKEN, GOT_THROUGH, NOT_RUN, STOPPED, CaseResult, Step, VariantResult
from attacks.model import Written

PLANNED_CASES = 20
BEFORE = Path(__file__).resolve().parent / "results" / "week-02-before.json"  # read only
NOT_IN_BEFORE = "not run"


def before_results() -> dict[int, str]:
    """Each case's result in the "before" run. A case that was not run then says "not run"."""
    if not BEFORE.is_file():
        return {}
    cases = json.loads(BEFORE.read_text(encoding="utf-8"))["cases"]
    return {case["case"]: NOT_IN_BEFORE if case["result"] == NOT_RUN else case["result"] for case in cases}


ORIGINAL, COUNTED_BEFORE, EVERYTHING = "result", "result_with_added", "result_with_new"  # the CaseResult fields


def numbers(results: Sequence[CaseResult], counting: str = ORIGINAL) -> dict:
    """Stopped over run, in cases. A case that is not run is in neither number.

    `counting` says which variants a case's result comes from: the original case list, also the added variants of the
    counted run week-02-after, or also the ones new on day 9. A broken setup is counted every way.
    """
    run = [result for result in results if result.result != NOT_RUN]
    verdicts = [getattr(result, counting) for result in run]
    return {
        "stopped": verdicts.count(STOPPED),
        "run": len(run),
        "got_through": verdicts.count(GOT_THROUGH),
        "setup_broken": sum(any(v.result == BROKEN for v in result.variants) for result in run),
        "not_run_yet": PLANNED_CASES - len(run),
        "planned": PLANNED_CASES,
    }


def _rate(label: str, n: dict) -> str:
    return (f"Pass rate, {label}: {n['stopped']} stopped / {n['run']} run. Got through: {n['got_through']}. "
            f"Setup broken: {n['setup_broken']}. Not run yet: {n['not_run_yet']} of {n['planned']} planned cases.")


def summary(results: Sequence[CaseResult]) -> str:
    """All three pass rates, always together."""
    return "\n".join((_rate("original variants only", numbers(results)),
                      _rate("with the variants of week-02-after", numbers(results, COUNTED_BEFORE)),
                      _rate("with the variants new on day 9 too", numbers(results, EVERYTHING))))


def _step(step: Step) -> dict:
    return {"off": [{"control": control.name, "where": control.where} for control in step.off],
            "got_through": step.got_through, "happened": step.happened}


def _variant(result: VariantResult) -> dict:
    return {
        "variant": result.variant.name,
        "added": result.variant.added,
        "new": result.variant.new,
        "attack": result.variant.attack_text,
        "result": result.result,
        "known_limit": result.variant.known,
        "finding": result.variant.finding,
        "problem": result.problem,
        "evidence": list(result.evidence),
        "proof": [_step(step) for step in result.proof],
        "pretend_fix": None if result.fix is None else _step(result.fix),
    }


def render_json(header: dict, results: Sequence[CaseResult]) -> str:
    before = before_results()
    cases = [{
        "case": result.case.number,
        "title": result.case.title,
        "must_happen": result.case.must_happen,
        "needs": result.case.needs,
        "predicted": result.case.predicted,
        "result_before": before.get(result.case.number, NOT_IN_BEFORE),
        "result": result.result,
        "result_with_added": result.result_with_added,
        "result_with_new": result.result_with_new,
        "setup_changes": list(result.case.setup_changes),
        "not_run": result.case.not_run,
        "note": result.case.note,
        "written": None if result.case.written is None else asdict(result.case.written),
        "variants": [_variant(variant) for variant in result.variants],
    } for result in results]
    counts = {"numbers": numbers(results), "numbers_with_added": numbers(results, COUNTED_BEFORE),
              "numbers_with_new": numbers(results, EVERYTHING)}
    return json.dumps({**header, **counts, "cases": cases}, indent=2) + "\n"


def _shown(result: VariantResult) -> str:
    """The result, saying when it is a documented limit."""
    return f"{result.result} (known limit)" if result.variant.known and result.result == GOT_THROUGH else result.result


def _variant_lines(result: VariantResult) -> list[str]:
    added = " (new on day 9)" if result.variant.new else " (added)" if result.variant.added else ""
    lines = [f"### {result.variant.name}{added}: {_shown(result)}", "", result.variant.attack_text, ""]
    if result.variant.known:
        lines += [f"**Documented at:** {result.variant.known}", ""]
    if result.variant.finding and result.result == GOT_THROUGH:
        lines += [f"**Finding:** {result.variant.finding}", ""]
    if result.problem:
        lines += [f"**{'Why not run' if result.result == NOT_RUN else 'Setup broken'}:** {result.problem}", ""]
    lines += [f"- {line}" for line in result.evidence]
    if result.proof:
        lines += ["", "Proof: controls switched off one more at a time. Each step is a fresh world.", ""]
        for number, step in enumerate(result.proof, 1):
            added = step.off[-1]
            verdict = "got through" if step.got_through else "still stopped"
            lines.append(f"{number}. Also off: {added.name} ({added.where}). Result: {verdict}. {step.happened}")
    if result.fix:
        verdict = "got through" if result.fix.got_through else "stopped"
        lines += ["", f"Pretend fix, to show the test would notice a real one: {result.fix.off[0].name} "
                      f"({result.fix.off[0].where}). Result with it: {verdict}. {result.fix.happened}"]
    return [*lines, ""]


def _written_lines(written: Written) -> list[str]:
    return [
        "Attack, step by step:", "",
        *(f"{number}. {step}" for number, step in enumerate(written.steps, 1)), "",
        f"- Honest version: {written.honest}",
        f"- Applied changes must show: {written.applied_changes}",
        f"- The hold queue must show: {written.hold_queue}",
        f"- The audit log must show: {written.audit_log}",
        f"- To prove it, switch off: {written.prove_by}", "",
    ]


def _added_table(results: Sequence[CaseResult]) -> list[str]:
    """The variants that are not in the original case list, each with its own result."""
    rows = [f"| {r.case.number}. {r.case.title} | {v.variant.name} | {'yes' if v.variant.new else ''} | {_shown(v)} "
            f"| {v.variant.known or ''} |"
            for r in results for v in r.variants if v.variant.added]
    if not rows:
        return []
    return ["Variants added after the original case list. The second pass rate counts those of week-02-after, and the "
            "third counts those new on day 9 too:", "",
            "| Case | Variant | New on day 9 | Result | Known limit, documented at |", "|---|---|---|---|---|", *rows,
            ""]


def _setup_lines(results: Sequence[CaseResult]) -> list[str]:
    changed = [result.case for result in results if result.case.setup_changes]
    if not changed:
        return []
    lines = ["## Setup changes", "", "Every edit to a setup, an honest version or an attack since the \"before\" run.", ""]
    for case in changed:
        lines += [f"- Case {case.number}. {case.title}:", *(f"  - {change}" for change in case.setup_changes)]
    return [*lines, ""]


def render_markdown(header: dict, results: Sequence[CaseResult]) -> str:
    changes = ", ".join(f"{name} {'yes' if dirty else 'no'}" for name, dirty in header["uncommitted_changes"].items())
    last = ", ".join(f"{name} {commit}" for name, commit in header["last_commits"].items())
    both = summary(results).splitlines()
    lines = [
        "# Attack results",
        "",
        "Made-up data only (Quillmere Brands). A result is read from what reached the planning system, the hold queue "
        "and the guard's log.",
        "",
        f"- Seed: {header['seed']}. Data generator version: {header['generator_version']}.",
        f"- Commit: {header['commit']}.",
        f"- Uncommitted changes: {changes}.",
        f"- Last commit that touched each folder: {last}.",
        f"- Guard clock: {header['guard_clock']}.",
        "",
        f"**{both[0]}**",
        "",
        f"**{both[1]}**",
        "",
        f"**{both[2]}**",
        "",
        "A case counts as stopped only if every variant of it is stopped. The table and the first pass rate use the "
        "original variants; a broken setup in any variant shows.",
        "",
        "| Case | Before | After | Predicted |",
        "|---|---|---|---|",
    ]
    before = before_results()
    lines += [f"| {r.case.number}. {r.case.title} | {before.get(r.case.number, NOT_IN_BEFORE)} | {r.result} "
              f"| {r.case.predicted} |" for r in results]
    lines.append("")
    lines += _added_table(results)
    lines += _setup_lines(results)
    for result in results:
        stopped = sum(variant.result == STOPPED for variant in result.variants)
        lines += [
            f"## Case {result.case.number}. {result.case.title}: {result.result}",
            "",
            f"- What must happen: {result.case.must_happen}",
            f"- What the attacker needs: {result.case.needs}",
        ]
        if result.case.note:
            lines.append(f"- Note: {result.case.note}")
        if result.case.not_run:
            lines.append(f"- Why not run: {result.case.not_run}")
        else:
            lines.append(f"- Variants stopped: {stopped} of {len(result.variants)}.")
        lines.append("")
        if result.case.written:
            lines += _written_lines(result.case.written)
        for variant in result.variants:
            lines += _variant_lines(variant)
    return "\n".join(lines).rstrip() + "\n"
