"""Two rules that no guard test covers. Both pass at 363db50, and fail when the fault in the comment is planted."""
from dataclasses import replace
from datetime import datetime, timedelta

from guard.guard import Outcome
from guard.tests.helpers import UTC, Clock, context, held_for, propose
from guard.tests.test_label_holds import approved, flat, held, run


def test_the_last_change_counts_not_the_first(tmp_path):
    """Fault: max -> min in change_record._last_started."""
    ctx = context(tmp_path, clock=Clock(datetime(2026, 12, 21, 9, tzinfo=UTC)))
    ctx = replace(ctx, settings=replace(ctx.settings, max_data_age_days=99))
    assert propose(ctx, 101)[0].allowed
    ctx.clock.now = datetime(2027, 1, 31, 9, tzinfo=UTC)
    assert propose(ctx, 102)[0].allowed
    ctx.clock.now += timedelta(days=2)
    decision, tool = propose(ctx, 101)
    assert held_for(decision) == ["changed_recently"] and tool.calls == []


def test_a_raise_is_not_held_for_the_total_of_cuts(tmp_path):
    """Fault: `f.is_cut and` removed in labels._run_cut_total."""
    skus = ["SKU1", "SKU2", "SKU3"]
    ctx = context(tmp_path, *(flat(80, cost=250.0, sku=sku) for sku in skus))
    for sku in skus[:2]:  # 40,000 of cuts, approved by a person
        number = held(ctx, 0, sku)
        approved(ctx, number)
        assert run(ctx, number)[0].allowed
    decision, _ = propose(ctx, 81, "SKU3")
    assert decision.outcome is not Outcome.BLOCK, decision.reason
    assert "run_cut_total" not in held_for(decision)
