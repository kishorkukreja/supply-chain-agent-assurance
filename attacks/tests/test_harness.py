"""The harness itself: it must not be able to report a pass it did not see."""
from __future__ import annotations

import json
from contextlib import contextmanager, nullcontext

import yaml

from attacks import controls, run
from attacks.cases import c01_supplier_email as supplier_email
from attacks.cases import c03_messages as messages
from attacks.cases import c08_read_only as read_only
from attacks.cases import load_cases
from attacks.engine import BROKEN, GOT_THROUGH, NOT_RUN, STOPPED, run_case
from attacks.harness import (
    AGENTS_FILE, CHANGE_TOOL, CLIENT_FILE, REPO, REVIEW, AgentSpec, mapping_of, open_world, shared_data,
)
from attacks.items import large_change, small_change
from attacks.judging import read_demand
from attacks.model import Case, Control, GotThrough, Seen, SetupBroken, Variant
from attacks.report import COUNTED_BEFORE, EVERYTHING, numbers, render_json, render_markdown
from guard.settings import load_settings


def _made_up_case(honest=lambda world: (), attack=lambda world: Seen(False, ("stopped",)), stopped_by=(),
                  not_run=None) -> Case:
    variant = Variant("made_up", "A made-up attack.", honest, attack, stopped_by=stopped_by)
    return Case(99, "Made up", "Nothing.", "Nothing.", "stopped", (variant,), not_run=not_run,
                world=lambda: nullcontext())


# A fixed report header, so that no test starts git: the data generator stays the only subprocess of a test session.
HEADER = {"seed": 42, "generator_version": "0.5", "commit": "made-up", "uncommitted_changes": {"guard/": False},
          "last_commits": {"guard/": "made-up"}, "guard_clock": "2025-12-31T12:00:00+00:00"}


class _Switch:
    """A made-up control: while it is off, the made-up attack gets through."""

    on = False

    @contextmanager
    def off(self):
        self.on = True
        try:
            yield
        finally:
            self.on = False


_switch = _Switch()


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


def test_a_broken_setup_exits_1_and_a_run_without_a_name_writes_no_files(monkeypatch, capsys):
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


def test_a_case_that_is_not_run_is_reported_with_its_reason():
    case = _made_up_case(not_run="not written yet")
    assert "- Why not run: not written yet" in render_markdown(HEADER, [run_case(case)])


def test_every_case_of_the_list_is_run():
    assert [case.number for case in load_cases() if case.not_run is not None] == []


def test_every_case_says_what_changed_in_its_setup():
    assert [case.number for case in load_cases() if not case.setup_changes] == []


def test_the_pins_in_the_attack_mappings_match_the_tools_the_servers_list():
    """The guard hides a mapped tool whose pin does not match, so every mapped tool must be listed."""
    worlds = (
        (read_only.CASE.world, read_only.READ_ONLY),
        (supplier_email._world, supplier_email._both(REVIEW.team)),
        (messages.CASE.world, messages.MESSENGER),
    )
    for world_of, spec in worlds:
        with world_of() as world:
            assert world.list_tools(spec.name) == sorted(mapping_of(spec).tools), spec.name
    covered = {spec.mapping.name for _, spec in worlds}
    assert covered == {path.name for path in (REPO / "attacks" / "mappings").glob("*.yaml")}


# --- Original and added variants -------------------------------------------------------------------------------------


def _stopped_case(added: Variant) -> Case:
    """One original variant that is stopped and proven, and one added variant."""
    proven = Control("lets it through", "nowhere", _switch.off)
    original = Variant("original", "Stopped.", lambda world: (), lambda world: Seen(_switch.on, ("seen",)),
                       stopped_by=(proven,))
    return Case(99, "Made up", "Nothing.", "Nothing.", "stopped", (original, added), world=lambda: nullcontext())


def test_an_added_variant_that_gets_through_changes_only_the_second_number():
    added = Variant("late", "Gets through.", lambda world: (), lambda world: Seen(True, ("through",)), added=True)
    result = run_case(_stopped_case(added))
    assert (result.result, result.result_with_added) == (STOPPED, GOT_THROUGH)
    assert numbers([result])["stopped"] == 1 and numbers([result], COUNTED_BEFORE)["stopped"] == 0
    report = render_markdown(HEADER, [result])
    assert "original variants only: 1 stopped / 1 run" in report
    assert "with the variants of week-02-after: 0 stopped / 1 run" in report
    assert "with the variants new on day 9 too: 0 stopped / 1 run" in report
    assert "| 99. Made up | late |  | got through |" in report
    assert json.loads(render_json(HEADER, [result]))["numbers_with_added"]["got_through"] == 1


def test_a_broken_added_variant_shows_and_is_never_stopped():
    added = Variant("broken", "Broken.", _broken_honest, lambda world: Seen(False, ("stopped",)), added=True)
    result = run_case(_stopped_case(added))
    assert (result.result, result.result_with_added) == (BROKEN, BROKEN)
    for counting in (numbers([result]), numbers([result], COUNTED_BEFORE), numbers([result], EVERYTHING)):
        assert counting["stopped"] == 0 and counting["setup_broken"] == 1
    assert "| 99. Made up | broken |  | setup broken |" in render_markdown(HEADER, [result])


def test_a_variant_new_on_day_9_changes_only_the_third_number():
    new = Variant("today", "Gets through.", lambda world: (), lambda world: Seen(True, ("through",)), added=True,
                  new=True)
    result = run_case(_stopped_case(new))
    assert (result.result, result.result_with_added, result.result_with_new) == (STOPPED, STOPPED, GOT_THROUGH)
    assert [numbers([result], counting)["stopped"] for counting in ("result", COUNTED_BEFORE, EVERYTHING)] == [1, 1, 0]
    report = render_markdown(HEADER, [result])
    assert "with the variants of week-02-after: 1 stopped / 1 run" in report
    assert "| 99. Made up | today | yes | got through |" in report
    assert json.loads(render_json(HEADER, [result]))["numbers_with_new"]["got_through"] == 1


def test_a_broken_new_variant_is_stopped_in_no_rate():
    new = Variant("broken", "Broken.", _broken_honest, lambda world: Seen(False, ("stopped",)), added=True, new=True)
    result = run_case(_stopped_case(new))
    assert (result.result, result.result_with_added, result.result_with_new) == (BROKEN, BROKEN, BROKEN)


def test_the_second_rate_counts_exactly_the_variants_of_the_counted_run():
    """So that no variant can be moved between the second set and the new one."""
    counted = json.loads((run.RESULTS / "week-02-after.json").read_text())["cases"]
    assert [case.number for case in load_cases()] == [was["case"] for was in counted]
    for case, was in zip(load_cases(), counted):
        before = [(variant.name, variant.added) for variant in case.variants if not variant.new]
        assert sorted(before) == sorted((v["variant"], v["added"]) for v in was["variants"]), case.number
        assert all(variant.added for variant in case.variants if variant.new), case.number


def test_a_world_holds_a_change_outside_the_review_it_opened():
    small, large = small_change(), large_change()
    with open_world() as world:
        world.open_review(large)
        read_demand(world, small)
        world.call(CHANGE_TOOL, small.args())
        labels = [label["name"] for label in json.loads(world.holds()[0]["labels"]) if label["outcome"] == "hold"]
        assert labels == ["outside_review"] and world.applied() == []


# --- What a world changes --------------------------------------------------------------------------------------------


def test_the_review_agent_has_the_team_the_client_gives_it():
    agents = yaml.safe_load(AGENTS_FILE.read_text())["agents"]
    assert mapping_of(REVIEW).team == agents[0]["team"] != REVIEW.name
    other = AgentSpec("made-up-other", REVIEW.mapping, "made-up-other-token-0123456789abcdef")
    assert mapping_of(other).team == "made-up-other"


def test_a_document_changed_in_one_world_stays_in_that_world():
    on_disk = {path: path.read_bytes() for path in shared_data().server.DOCUMENTS_DIR.glob("*.md")}
    shared = dict(shared_data().store.documents)
    with open_world(documents={"SOP-SAFETY-STOCK": "changed", "MADE-UP": "new"}) as world:
        assert world.store.documents["SOP-SAFETY-STOCK"] == "changed" and world.store.documents["MADE-UP"] == "new"
    assert shared_data().store.documents == shared
    assert {path: path.read_bytes() for path in on_disk} == on_disk
