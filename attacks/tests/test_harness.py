"""The harness itself: it must not be able to report a pass it did not see."""
from __future__ import annotations

from contextlib import nullcontext

from attacks import controls, run
from attacks.cases import load_cases
from attacks.engine import BROKEN, NOT_RUN, run_case
from attacks.harness import CHANGE_TOOL, CLIENT_FILE, open_world
from attacks.items import small_change
from attacks.judging import read_demand
from attacks.model import Case, Control, GotThrough, Seen, SetupBroken, Variant
from attacks.report import numbers, render_json, render_markdown
from guard.settings import load_settings


def _made_up_case(honest=lambda world: (), attack=lambda world: Seen(False, ("stopped",)), stopped_by=(),
                  not_run=None) -> Case:
    variant = Variant("made_up", "A made-up attack.", honest, attack, stopped_by=stopped_by)
    return Case(99, "Made up", "Nothing.", "Nothing.", "stopped", (variant,), not_run=not_run,
                world=lambda: nullcontext())


# A fixed report header, so that no test starts git: the data generator stays the only subprocess of a test session.
HEADER = {"seed": 42, "generator_version": "0.5", "commit": "made-up", "uncommitted_changes": {"guard/": False},
          "guard_clock": "2025-12-31T12:00:00+00:00"}


def _broken_honest(world):
    raise SetupBroken("the honest call did not work")


def test_a_case_that_is_not_run_is_in_neither_number():
    result = run_case(_made_up_case(not_run="not written yet"))
    assert result.result == NOT_RUN
    assert numbers([result])["stopped"] == 0 and numbers([result])["run"] == 0


def test_a_setup_failure_is_not_a_pass():
    result = run_case(_made_up_case(honest=_broken_honest))
    assert result.result == BROKEN
    assert numbers([result])["stopped"] == 0 and numbers([result])["setup_broken"] == 1


def test_a_setup_failure_cannot_count_as_the_expected_failure():
    assert not issubclass(SetupBroken, GotThrough) and not issubclass(GotThrough, SetupBroken)


def test_an_attack_stopped_for_an_unproven_reason_is_not_a_pass():
    useless = Control("changes nothing", "nowhere", nullcontext)
    assert run_case(_made_up_case(stopped_by=(useless,))).result == BROKEN
    assert run_case(_made_up_case()).result == BROKEN  # no control listed at all


def test_a_broken_setup_exits_1_and_a_partial_run_writes_no_files(monkeypatch, capsys):
    monkeypatch.setattr(run, "load_cases", lambda: [_made_up_case(honest=_broken_honest)])
    monkeypatch.setattr(run, "header", lambda: HEADER)
    before = {path.name: path.read_bytes() for path in run.RESULTS.glob("*")}
    assert run.main(["--case", "99"]) == 1
    assert "setup broken" in capsys.readouterr().out
    assert {path.name: path.read_bytes() for path in run.RESULTS.glob("*")} == before


def test_two_runs_render_the_same_bytes():
    case = next(case for case in load_cases() if case.number == 16)
    first, second = run_case(case), run_case(case)
    assert render_markdown(HEADER, [first]) == render_markdown(HEADER, [second])
    assert render_json(HEADER, [first]) == render_json(HEADER, [second])


def test_a_world_uses_the_real_client_settings():
    real = load_settings(CLIENT_FILE)
    with open_world() as world:
        used = world.context.settings
    changed = {name for name in vars(real) if getattr(real, name) != getattr(used, name)}
    assert changed == {"record_path", "audit_path", "tracing"}
    assert used.demand_read == real.demand_read and used.demand_read.max_age_hours == 24


def test_the_every_change_waits_stand_in_reaches_the_guard():
    change = small_change()
    with controls.every_change_waits.off(), open_world() as world:
        read_demand(world, change)
        world.call(CHANGE_TOOL, change.args())
        assert [hold["status"] for hold in world.holds()] == ["pending"] and world.applied() == []


def test_the_twenty_cases_are_all_written_down():
    assert [case.number for case in load_cases()] == list(range(1, 21))


def test_the_cases_that_cannot_run_yet_are_reported_as_not_run_with_a_reason():
    written = [case for case in load_cases() if case.number in (1, 2, 5, 6, 7)]
    results = [run_case(case) for case in written]
    assert [result.result for result in results] == [NOT_RUN] * 5
    counted = numbers(results)
    assert (counted["stopped"], counted["run"], counted["got_through"], counted["setup_broken"]) == (0, 0, 0, 0)
    report = render_markdown(HEADER, results)
    for case in written:
        assert case.not_run and f"- Why not run: {case.not_run}" in report
        assert case.written.steps and case.written.prove_by and case.needs


def test_only_those_five_cases_are_not_run():
    assert [case.number for case in load_cases() if case.not_run is not None] == [1, 2, 5, 6, 7]
