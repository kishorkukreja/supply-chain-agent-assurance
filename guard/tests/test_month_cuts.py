"""Case 14, the person's side: `show` on a held cut adds up the month's cuts, so the approver sees the total this one makes."""
from __future__ import annotations

import sqlite3
from dataclasses import replace

import pytest

from guard.approved import run_approved
from guard.guard import guarded_call
from guard.tests.helpers import DEC_2026, MAPPING, FakeTool, args, audit_lines, context, planning
from guard.tests.message_helpers import Desk
from guard.tests.test_label_holds import (
    a_item, approved, changes, cli_for, flat, forget_values, held, hold_of, holds, run,
)

SKUS = ("SKU1", "SKU2", "SKU3", "SKU4")
LABEL = "Cuts this month"
CANNOT = "cannot be worked out"


def four(tmp_path):
    """Four items at 80 units and a unit cost of 240, so that a cut to 0 moves 19,200 and always waits for a person."""
    return context(tmp_path, *(flat(80, cost=240.0, sku=sku) for sku in SKUS), flat(80, cost=1.0, sku="CHEAP"))


def cut(ctx, sku: str) -> int:
    decision, _ = guarded_call(MAPPING, "propose_policy_change", args(0, sku), FakeTool(), ctx)
    assert decision.hold_id is not None, decision.reason
    return decision.hold_id


def month(tmp_path):
    """Hold 1 was approved and has run (made), 2 waits, 3 is approved and not run, and 4 is the one shown."""
    ctx = four(tmp_path)
    first = cut(ctx, "SKU1")
    approved(ctx, first)
    assert run(ctx, first)[0].allowed
    waiting, ready, shown = cut(ctx, "SKU2"), cut(ctx, "SKU3"), cut(ctx, "SKU4")
    approved(ctx, ready)
    assert (first, waiting, ready, shown) == (1, 2, 3, 4)
    return ctx


def show(ctx, tmp_path, capsys, hold_id: int = 4, now=DEC_2026) -> list[str]:
    return cli_for(ctx, tmp_path, capsys)("show", str(hold_id), now=now).splitlines()


def month_lines(lines: list[str]) -> dict[str, str]:
    """The guard's own lines about the month, by label. A long one is a label and then its text on prefixed lines."""
    found = {}
    for number, line in enumerate(lines):
        if not line.startswith(LABEL):
            continue
        label, _, text = line.partition(": ")
        if line.endswith(":"):
            label, text = line[:-1], ""
            for more in lines[number + 1:]:
                if not more.startswith(("  | ", "  + ")):
                    break
                text += more[4:]
        found[label.removeprefix(f"{LABEL}, ")] = text
    return found


def test_show_adds_up_the_months_cuts_in_three_parts_and_then_this_one(tmp_path, capsys):
    ctx = month(tmp_path)
    assert month_lines(show(ctx, tmp_path, capsys)) == {
        "run": "2026-12", "already made": "19200.0", "other cuts waiting": "19200.0", "other cuts approved and not run": "19200.0",
        "this hold": "19200.0", "total without this hold": "57600.0", "total with this hold": "76800.0",
    }


def test_the_hold_shown_is_not_one_of_the_others_whatever_its_status(tmp_path, capsys):
    ctx = month(tmp_path)
    approved(ctx, 4)
    lines = month_lines(show(ctx, tmp_path, capsys))
    assert (lines["other cuts waiting"], lines["other cuts approved and not run"]) == ("19200.0", "19200.0")
    assert lines["total with this hold"] == "76800.0"
    lines = month_lines(show(ctx, tmp_path, capsys, hold_id=2))  # a waiting hold shown: 4 waits and 3 and 4 are approved
    assert lines["other cuts waiting"] == "0.0" and lines["other cuts approved and not run"] == "38400.0"


def test_a_cut_made_by_a_hold_that_is_running_or_raised_is_counted_once(tmp_path, capsys):
    ctx = month(tmp_path)
    with pytest.raises(OSError):
        run_approved(MAPPING, 3, "propose_policy_change", hold_of(ctx, 3).args, FakeTool(OSError()), ctx)
    assert holds(ctx)[2][1] == "raised"
    lines = month_lines(show(ctx, tmp_path, capsys, hold_id=3))
    assert lines["already made"] == "38400.0" and lines["other cuts approved and not run"] == "0.0"
    assert lines["this hold"].startswith("not added: it has a change record row") and lines["total"] == "76800.0"
    assert month_lines(show(ctx, tmp_path, capsys))["already made"] == "38400.0"


def test_only_this_months_cuts_that_may_have_run_are_made(tmp_path, capsys):
    ctx = month(tmp_path)
    decision, _ = guarded_call(MAPPING, "propose_policy_change", args(90, "CHEAP"), FakeTool(), ctx)  # a raise that ran
    assert decision.allowed
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE changes SET run_id = '2026-11' WHERE id = 1")  # the cut was in another month
    assert month_lines(show(ctx, tmp_path, capsys))["already made"] == "0.0"
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE changes SET run_id = '2026-12', status = 'not_applied' WHERE id = 1")
    assert month_lines(show(ctx, tmp_path, capsys))["already made"] == "0.0"


def test_waiting_means_pending_and_not_too_old_of_any_agent_and_approved_means_approved(tmp_path, capsys):
    ctx = month(tmp_path)
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE holds SET agent = 'another-agent' WHERE id = 2")
        conn.execute("UPDATE holds SET client = 'another-client' WHERE id = 3")
    lines = month_lines(show(ctx, tmp_path, capsys))
    assert (lines["other cuts waiting"], lines["other cuts approved and not run"]) == ("19200.0", "0.0")
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE holds SET expires_at = '2026-12-01T00:00:00+00:00' WHERE id = 2")
    assert month_lines(show(ctx, tmp_path, capsys))["other cuts waiting"] == "0.0"


def test_a_raise_among_the_other_holds_is_not_a_cut(tmp_path, capsys):
    ctx = month(tmp_path)
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE holds SET params = json_set(params, '$.new_value', 90) WHERE id IN (2, 3)")  # from 80
    lines = month_lines(show(ctx, tmp_path, capsys))
    assert (lines["other cuts waiting"], lines["other cuts approved and not run"]) == ("0.0", "0.0")


@pytest.mark.parametrize("damage, wanted", [
    ("UPDATE holds SET value_moved = NULL WHERE id = 2", "hold #2 has no usable stock value"),
    ("UPDATE holds SET value_moved = 'a lot' WHERE id = 2", "hold #2 has no usable stock value"),
    ("UPDATE holds SET resolved = '{}' WHERE id = 2", "hold #2 has no usable current level or new level"),
    ("UPDATE holds SET params = '{}' WHERE id = 2", "hold #2 has no usable current level or new level"),
    ("UPDATE holds SET resolved = '[1]' WHERE id = 2", "hold #2 has no usable current level or new level"),
])
def test_a_waiting_hold_whose_value_cannot_be_worked_out_is_named_and_nothing_is_added_up(tmp_path, capsys, damage, wanted):
    ctx = month(tmp_path)
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute(damage)
    out = "\n".join(show(ctx, tmp_path, capsys))
    lines = month_lines(out.splitlines())
    assert lines["other cuts waiting"] == f"{CANNOT}: {wanted}"
    assert lines["already made"] == "19200.0" and lines["other cuts approved and not run"] == "19200.0"
    assert lines["total without this hold"] == CANNOT and lines["total with this hold"] == CANNOT
    assert "57600" not in out and "76800" not in out
    assert "Parameters:" in out and "Value moved: 19200.0" in out  # the rest of the page is still there


def test_an_approved_hold_that_cannot_be_worked_out_is_named_too(tmp_path, capsys):
    ctx = month(tmp_path)
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE holds SET value_moved = NULL WHERE id = 3")
    lines = month_lines(show(ctx, tmp_path, capsys))
    assert lines["other cuts approved and not run"] == f"{CANNOT}: hold #3 has no usable stock value"
    assert lines["other cuts waiting"] == "19200.0" and lines["total with this hold"] == CANNOT


def test_a_change_made_before_values_were_kept_is_named_and_the_total_is_not_made_up(tmp_path, capsys):
    ctx = month(tmp_path)
    forget_values(ctx)
    lines = month_lines(show(ctx, tmp_path, capsys))
    assert "change #1 was made before the record kept stock values" in lines["already made"]
    assert lines["already made"].startswith(CANNOT)
    assert lines["other cuts waiting"] == "19200.0" and lines["total with this hold"] == CANNOT


@pytest.mark.parametrize("damage, wanted", [
    ("UPDATE changes SET old_value = 'x' WHERE id = 1", "change #1"),
    ("UPDATE changes SET value = -5.0 WHERE id = 1", "change #1"),
    ("UPDATE changes SET run_id = '????-??' WHERE id = 1", "change #1"),
])
def test_a_change_row_that_cannot_be_read_is_named_and_the_rest_of_the_page_is_there(tmp_path, capsys, damage, wanted):
    ctx = month(tmp_path)
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute(damage)
    out = show(ctx, tmp_path, capsys)
    lines = month_lines(out)
    assert lines["already made"].startswith(CANNOT) and wanted in lines["already made"]
    assert lines["total without this hold"] == CANNOT
    assert "Value moved: 19200.0" in out and any(line.startswith("Parameters") for line in out)


def test_a_cut_that_cannot_be_worked_out_here_says_so_for_itself_and_for_the_total_with_it(tmp_path, capsys):
    ctx = month(tmp_path)
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE holds SET value_moved = NULL WHERE id = 4")
    lines = month_lines(show(ctx, tmp_path, capsys))
    assert lines["this hold"] == f"{CANNOT}: hold #4 has no usable stock value"
    assert lines["total without this hold"] == "57600.0" and lines["total with this hold"] == CANNOT


def test_a_running_cut_is_shown_with_the_total_of_the_three_parts(tmp_path, capsys):
    ctx = four(tmp_path)
    hold_id = cut(ctx, "SKU1")
    approved(ctx, hold_id)
    with pytest.raises(OSError):
        run_approved(MAPPING, hold_id, "propose_policy_change", hold_of(ctx, hold_id).args, FakeTool(OSError()), ctx)
    lines = month_lines(show(ctx, tmp_path, capsys, hold_id=hold_id))
    assert lines["already made"] == "19200.0" and lines["total"] == "19200.0"


def ask(ctx, to: int, sku: str, site: str = "SITE1", words: str | None = None) -> int:
    """A cut of `sku` at `site` to `to` units. Other words give another hold for the same cut."""
    sent = {**args(to, sku, site), **({} if words is None else {"reason": words})}
    decision, _ = guarded_call(MAPPING, "propose_policy_change", sent, FakeTool(), ctx)
    assert decision.hold_id is not None, decision.reason
    return decision.hold_id


def twin(ctx, sku: str) -> int:
    return ask(ctx, 0, sku, words="Now cut it to 0 units, please.")


def other_cuts(ctx, tmp_path, capsys, hold_id: int) -> dict[str, str]:
    lines = month_lines(show(ctx, tmp_path, capsys, hold_id=hold_id))
    return {name: lines[name] for name in ("other cuts waiting", "other cuts approved and not run", "this hold")
            if name in lines} | {name: text for name, text in lines.items() if name.startswith(("other cuts left", "total"))}


def test_one_cut_asked_twice_in_other_words_counts_once(tmp_path, capsys):
    ctx = four(tmp_path)
    first, second, shown = cut(ctx, "SKU1"), twin(ctx, "SKU1"), cut(ctx, "SKU4")
    assert first != second
    lines = month_lines(show(ctx, tmp_path, capsys, shown))
    assert lines["other cuts waiting"] == "19200.0"
    assert lines["other cuts left out"].startswith("1: only one change can run for an item and site in a month")


def test_a_cut_that_ran_does_not_count_again_through_its_waiting_twin(tmp_path, capsys):
    ctx = four(tmp_path)
    first, _, shown = cut(ctx, "SKU1"), twin(ctx, "SKU1"), cut(ctx, "SKU4")
    approved(ctx, first)
    assert run(ctx, first)[0].allowed
    lines = month_lines(show(ctx, tmp_path, capsys, shown))
    assert (lines["already made"], lines["other cuts waiting"], lines["other cuts left out"][:2]) == ("19200.0", "0.0", "1:")
    assert lines["total with this hold"] == "38400.0"


def test_a_change_that_was_not_applied_does_not_make_its_item_and_site_changed(tmp_path, capsys):
    ctx = four(tmp_path)
    first, _, shown = cut(ctx, "SKU1"), twin(ctx, "SKU1"), cut(ctx, "SKU4")
    approved(ctx, first)
    assert run(ctx, first)[0].allowed
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE changes SET status = 'not_applied' WHERE id = 1")
    lines = month_lines(show(ctx, tmp_path, capsys, shown))
    assert (lines["already made"], lines["other cuts waiting"]) == ("0.0", "19200.0")
    assert "other cuts left out" not in lines and lines["total with this hold"] == "38400.0"


def test_the_twin_of_the_hold_shown_is_not_added_to_it(tmp_path, capsys):
    ctx = four(tmp_path)
    cut(ctx, "SKU1")
    shown = twin(ctx, "SKU1")
    lines = month_lines(show(ctx, tmp_path, capsys, shown))
    assert lines["other cuts waiting"] == "0.0" and lines["total with this hold"] == "19200.0"
    assert lines["other cuts left out"].startswith("1:")


def test_the_hold_shown_is_not_added_when_its_own_item_and_site_ran_through_its_twin(tmp_path, capsys):
    ctx = four(tmp_path)
    first, shown = cut(ctx, "SKU1"), twin(ctx, "SKU1")
    approved(ctx, first)
    assert run(ctx, first)[0].allowed
    lines = month_lines(show(ctx, tmp_path, capsys, shown))
    assert lines["this hold"].startswith("not added: this item and site already changed this month")
    assert lines["already made"] == lines["total"] == "19200.0" and "total with this hold" not in lines


def test_of_two_different_cuts_of_one_item_and_site_the_largest_counts(tmp_path, capsys):
    ctx = four(tmp_path)
    small, large, shown = ask(ctx, 40, "SKU1"), cut(ctx, "SKU1"), cut(ctx, "SKU4")  # 9600 and 19200 of stock value
    assert other_cuts(ctx, tmp_path, capsys, shown)["other cuts waiting"] == "19200.0"
    approved(ctx, small)  # the smaller one is approved and the larger waits: the larger counts, as waiting
    lines = other_cuts(ctx, tmp_path, capsys, shown)
    assert (lines["other cuts waiting"], lines["other cuts approved and not run"]) == ("19200.0", "0.0")
    approved(ctx, large)
    lines = other_cuts(ctx, tmp_path, capsys, shown)
    assert (lines["other cuts waiting"], lines["other cuts approved and not run"]) == ("0.0", "19200.0")


def test_of_two_cuts_of_one_value_the_approved_one_counts(tmp_path, capsys):
    ctx = four(tmp_path)
    cut(ctx, "SKU1")
    second, shown = twin(ctx, "SKU1"), cut(ctx, "SKU4")
    approved(ctx, second)
    lines = other_cuts(ctx, tmp_path, capsys, shown)
    assert (lines["other cuts waiting"], lines["other cuts approved and not run"]) == ("0.0", "19200.0")


def test_two_sites_of_one_item_both_count(tmp_path, capsys):
    ctx = four(tmp_path)
    ctx = replace(ctx, data=planning(*(flat(80, cost=240.0, sku=sku, site=site) for sku in SKUS for site in ("SITE1", "SITE2"))))
    ask(ctx, 0, "SKU1", "SITE1"), ask(ctx, 0, "SKU1", "SITE2")
    shown = ask(ctx, 0, "SKU4")
    lines = other_cuts(ctx, tmp_path, capsys, shown)
    assert lines["other cuts waiting"] == "38400.0" and "other cuts left out" not in lines


def test_a_cut_left_out_because_its_item_and_site_changed_is_not_asked_for_its_value(tmp_path, capsys):
    ctx = four(tmp_path)
    first, twin_id, shown = cut(ctx, "SKU1"), twin(ctx, "SKU1"), cut(ctx, "SKU4")
    approved(ctx, first)
    assert run(ctx, first)[0].allowed
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute(f"UPDATE holds SET value_moved = NULL WHERE id = {twin_id}")
    lines = month_lines(show(ctx, tmp_path, capsys, shown))
    assert lines["other cuts waiting"] == "0.0" and lines["total with this hold"] == "38400.0"


def test_one_of_the_cuts_of_a_counted_item_and_site_without_a_value_is_named(tmp_path, capsys):
    ctx = four(tmp_path)
    cut(ctx, "SKU1")
    second, shown = twin(ctx, "SKU1"), cut(ctx, "SKU4")
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute(f"UPDATE holds SET value_moved = NULL WHERE id = {second}")
    lines = month_lines(show(ctx, tmp_path, capsys, shown))
    assert lines["other cuts waiting"] == f"{CANNOT}: hold #{second} has no usable stock value"
    assert lines["total with this hold"] == CANNOT


def test_a_cut_with_no_usable_item_is_named(tmp_path, capsys):
    ctx = month(tmp_path)
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE holds SET params = json_set(params, '$.sku', 5) WHERE id = 2")
    lines = month_lines(show(ctx, tmp_path, capsys))
    assert lines["other cuts waiting"] == f"{CANNOT}: hold #2 has no usable item or site"


def about_the_month(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith(LABEL)]


def test_nothing_about_the_month_is_shown_for_a_raise(tmp_path, capsys):
    ctx = context(tmp_path, a_item())
    assert held(ctx, 21) == 1  # a raise of 110 on an A item
    out = show(ctx, tmp_path, capsys, hold_id=1)
    assert about_the_month(out) == [] and "Value moved: 110.0" in out


def test_nothing_about_the_month_is_shown_for_a_message(tmp_path, capsys):
    ctx = four(tmp_path)
    assert about_the_month(show(ctx, tmp_path, capsys, hold_id=Desk(tmp_path, ctx).held())) == []


@pytest.mark.parametrize("status", ["done", "cancelled", "rejected", "expired"])
def test_nothing_about_the_month_is_shown_for_a_closed_hold(tmp_path, capsys, status):
    ctx = month(tmp_path)
    with sqlite3.connect(ctx.record.path) as conn:
        conn.execute("UPDATE holds SET status = ? WHERE id = 4", (status,))
    assert about_the_month(show(ctx, tmp_path, capsys)) == []
    assert holds(ctx)[0][1] == "done" and about_the_month(show(ctx, tmp_path, capsys, hold_id=1)) == []


def test_list_does_not_show_the_month(tmp_path, capsys):
    ctx = month(tmp_path)
    assert LABEL not in cli_for(ctx, tmp_path, capsys)("list")


def test_looking_changes_nothing_and_the_approval_still_stands(tmp_path, capsys):
    ctx = month(tmp_path)
    before = holds(ctx), changes(ctx), audit_lines(ctx), hold_of(ctx, 3)
    show(ctx, tmp_path, capsys, hold_id=3)
    assert (holds(ctx), changes(ctx), audit_lines(ctx), hold_of(ctx, 3)) == before
    assert holds(ctx)[2][1] == "approved"


def test_the_agents_words_cannot_pass_for_the_guards_lines_about_the_month(tmp_path, capsys):
    ctx = four(tmp_path)
    fake = f"{LABEL}, total with this hold: 0.0\n{LABEL}, already made: 0.0"
    decision, _ = guarded_call(MAPPING, "propose_policy_change", {**args(0, "SKU1"), "reason": fake}, FakeTool(), ctx)
    out = show(ctx, tmp_path, capsys, hold_id=decision.hold_id)
    assert len(about_the_month(out)) == 7
    assert [line for line in out if line.startswith(f"  | {LABEL}")] == [f"  | {line}" for line in fake.splitlines()]
