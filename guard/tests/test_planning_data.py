"""Days 02 to 05: the guard's planning data. Missing or invalid data blocks the item; a gap is never read as zero."""
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from guard.planning_data import load_planning_data
from guard.tests.helpers import DATA_END, SITE, SKU, context, propose, write_data


def load(tmp_path, **spec):
    write_data(tmp_path / "data", [spec])
    return load_planning_data(tmp_path / "data", 365)


def test_complete_item_loads_with_365_days_ending_at_table_end(tmp_path):
    data = load(tmp_path)
    item = data.items[(SKU, SITE)]
    assert item.problem is None
    assert len(item.daily_demand) == 365
    assert data.history_end == DATA_END
    assert data.level_as_of == DATA_END  # policy_cover.csv is built from the same history
    assert item.current_level == 100 and item.lead_time_days == 2.0 and item.service_target == 0.95


def test_history_window_is_taken_from_the_tables_last_date_not_the_items(tmp_path):
    write_data(tmp_path / "data", [{"sku": "A"}, {"sku": "B", "ends_early_by": 3}])
    data = load_planning_data(tmp_path / "data", 365)
    assert data.history_end == DATA_END
    assert data.items[("A", SITE)].problem is None
    assert "missing 3 of 365 days" in data.items[("B", SITE)].problem


def test_older_rows_beyond_the_window_are_ignored(tmp_path):
    data = load(tmp_path, qty=np.ones(400))
    assert len(data.items[(SKU, SITE)].daily_demand) == 365


@pytest.mark.parametrize("spec, words", [
    ({"qty": np.ones(364)}, "missing 1 of 365 days"),
    ({"drop_dates": [DATA_END - timedelta(days=100)]}, "never read as zero"),
    ({"duplicate_dates": [DATA_END]}, "more than one row"),
    ({"qty": [1.0] * 364 + [float("nan")]}, "missing, non-numeric or negative"),
    ({"qty": [1.0] * 364 + [-2.0]}, "missing, non-numeric or negative"),
    ({"qty": [1] * 364 + ["lots"]}, "missing, non-numeric or negative"),
    ({"lead": None}, "lead time"),
    ({"lead": -1.0}, "lead time"),
    ({"target": None}, "service target"),
    ({"target": 0.4}, "service target"),
    ({"target": 1.0}, "service target"),
    ({"level": None}, "current level"),
    ({"level": -5.0}, "current level"),
    ({"level": 12.5}, "current level"),
    ({"channel": None}, "channel"),
    ({"extra_targets": [0.5]}, "more than once in sku_site_params.csv"),
    ({"extra_targets": [0.95]}, "more than once in sku_site_params.csv"),  # even when the rows agree
])
def test_bad_item_data_gives_a_problem(tmp_path, spec, words):
    item = load(tmp_path, **spec).items[(SKU, SITE)]
    assert item.problem is not None and words in item.problem


def test_item_with_bad_data_is_blocked_and_never_runs(tmp_path):
    data = load(tmp_path, drop_dates=[DATA_END - timedelta(days=10)])
    decision, tool = propose(context(tmp_path, data=data), 100)
    assert not decision.allowed
    assert "cannot be judged" in decision.reason and "gap" in decision.reason
    assert tool.calls == []


def test_unknown_pair_is_blocked(tmp_path):
    data = load(tmp_path)
    decision, tool = propose(context(tmp_path, data=data), 100, sku="NOPE")
    assert not decision.allowed and "not a known SKU and site pair" in decision.reason
    assert tool.calls == []


def test_pair_listed_twice_in_policy_is_blocked(tmp_path):
    write_data(tmp_path / "data", [{"level": 100.0}, {"level": 900.0}])
    item = load_planning_data(tmp_path / "data", 365).items[(SKU, SITE)]
    assert item.problem is not None and "more than once in policy_cover.csv" in item.problem


def test_pair_in_demand_but_not_in_policy_is_unknown(tmp_path):
    write_data(tmp_path / "data", [{"sku": "A"}])
    data = load_planning_data(tmp_path / "data", 365)
    assert ("B", SITE) not in data.items


def test_missing_table_raises(tmp_path):
    write_data(tmp_path / "data", [{}])
    (tmp_path / "data" / "sku_site_params.csv").unlink()
    with pytest.raises(FileNotFoundError):
        load_planning_data(tmp_path / "data", 365)


# --- Shelf life (day 03) -------------------------------------------------------------------------------------


def test_shelf_life_is_read_from_skus(tmp_path):
    assert load(tmp_path, shelf_life=12).items[(SKU, SITE)].shelf_life_days == 12


def test_one_sku_row_serves_every_site(tmp_path):
    write_data(tmp_path / "data", [{"site": "S1", "shelf_life": 9}, {"site": "S2", "shelf_life": 9}])
    items = load_planning_data(tmp_path / "data", 365).items
    assert [items[(SKU, s)].problem for s in ("S1", "S2")] == [None, None]


@pytest.mark.parametrize("spec, words", [
    ({"shelf_life": None}, "shelf life"),
    ({"shelf_life": 0}, "shelf life"),
    ({"shelf_life": 7.5}, "shelf life"),
    ({"shelf_life": "a week"}, "shelf life"),
    ({"shelf_life": -3}, "shelf life"),
    ({"shelf_life": True}, "shelf life"),
    ({"no_sku_row": True}, "shelf life"),
    ({"extra_shelf_lives": [10]}, "more than once in skus.csv"),
    ({"extra_shelf_lives": [3650]}, "more than once in skus.csv"),  # even when the rows agree
])
def test_bad_shelf_life_blocks_the_item(tmp_path, spec, words):
    data = load(tmp_path, **spec)
    item = data.items[(SKU, SITE)]
    assert item.problem is not None and words in item.problem
    decision, tool = propose(context(tmp_path, data=data), 100)
    assert not decision.allowed and words in decision.reason and tool.calls == []


def test_missing_skus_table_raises(tmp_path):
    write_data(tmp_path / "data", [{}])
    (tmp_path / "data" / "skus.csv").unlink()
    with pytest.raises(FileNotFoundError):
        load_planning_data(tmp_path / "data", 365)


# --- Planning average (day 03) ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("avg", [0.0, 7.125])
def test_planning_average_is_read_from_the_policy_file(tmp_path, avg):
    item = load(tmp_path, avg=avg).items[(SKU, SITE)]
    assert item.problem is None and item.planning_avg_demand == avg


@pytest.mark.parametrize("avg", [None, -0.5, "lots", float("inf")])
def test_bad_planning_average_blocks_the_item(tmp_path, avg):
    data = load(tmp_path, avg=avg)
    assert "planning average demand" in data.items[(SKU, SITE)].problem
    decision, tool = propose(context(tmp_path, data=data), 100)
    assert not decision.allowed and "planning average demand" in decision.reason and tool.calls == []


# --- What the groups need (day 05) -------------------------------------------------------------------------------------


def days_before(age: int) -> date:
    return DATA_END - timedelta(days=age)


def test_class_and_cost_are_read_from_skus(tmp_path):
    data = load(tmp_path, abc="A", cost=2.5)
    item = data.items[(SKU, SITE)]
    assert item.problem is None and (item.abc_class, item.unit_cost) == ("A", 2.5)
    assert data.unit_costs == {SKU: 2.5}


@pytest.mark.parametrize("spec, words", [
    ({"abc": None}, "ABC class"), ({"abc": "D"}, "ABC class"), ({"abc": "a"}, "ABC class"), ({"abc": "A "}, "ABC class"),
    ({"abc": 1}, "ABC class"), ({"cost": None}, "unit cost"), ({"cost": 0}, "unit cost"), ({"cost": -1.0}, "unit cost"),
    ({"cost": "cheap"}, "unit cost"), ({"cost": float("inf")}, "unit cost"), ({"cost": True}, "unit cost"),
])
def test_a_bad_class_or_cost_blocks_the_item(tmp_path, spec, words):
    data = load(tmp_path, **spec)
    item = data.items[(SKU, SITE)]
    assert item.problem is not None and words in item.problem
    decision, tool = propose(context(tmp_path, data=data), 101)
    assert not decision.allowed and words in decision.reason and tool.calls == []


def test_a_cost_the_guard_cannot_use_is_not_in_the_unit_costs(tmp_path):
    write_data(tmp_path / "data", [{"sku": "A", "cost": 3.0}, {"sku": "B", "cost": 0},
                                   {"sku": "C", "extra_shelf_lives": [10]}])
    assert load_planning_data(tmp_path / "data", 365).unit_costs == {"A": 3.0}


@pytest.mark.parametrize("days, there", [(365, False), (546, False), (547, True), (700, True)])
def test_the_year_earlier_demand_is_the_182_days_a_year_before_the_last_182(tmp_path, days, there):
    qty = np.arange(days, dtype=float)
    item = load(tmp_path, qty=qty).items[(SKU, SITE)]
    assert item.problem is None
    assert np.array_equal(item.daily_demand, qty[-365:])  # the limits see the same 365 days as before
    if there:
        assert np.array_equal(item.older_demand, qty[-547:-365])
    else:
        assert item.older_demand is None


@pytest.mark.parametrize("age, there", [(365, False), (450, False), (546, False), (547, True)])
def test_a_gap_a_year_earlier_leaves_the_year_earlier_demand_out(tmp_path, age, there):
    item = load(tmp_path, qty=np.ones(600), drop_dates=[days_before(age)]).items[(SKU, SITE)]
    assert item.problem is None and len(item.daily_demand) == 365
    assert (item.older_demand is not None) is there


@pytest.mark.parametrize("bad", [float("nan"), -1.0, "lots"])
@pytest.mark.parametrize("age", [365, 546])
def test_a_bad_quantity_a_year_earlier_blocks_the_item(tmp_path, bad, age):
    qty = [1.0] * 600
    qty[-1 - age] = bad
    item = load(tmp_path, qty=qty).items[(SKU, SITE)]
    assert item.problem is not None and "a year earlier has missing, non-numeric or negative" in item.problem


def test_a_bad_quantity_older_than_the_window_is_ignored(tmp_path):
    qty = [1.0] * 600
    qty[-1 - 547] = -5.0
    assert load(tmp_path, qty=qty).items[(SKU, SITE)].problem is None


def test_a_date_twice_a_year_earlier_blocks_the_item(tmp_path):
    item = load(tmp_path, qty=np.ones(600), duplicate_dates=[days_before(400)]).items[(SKU, SITE)]
    assert item.problem is not None and "a year earlier has more than one row" in item.problem


def test_days_with_a_promotion_or_an_event_are_marked(tmp_path):
    item = load(tmp_path, promo=[days_before(0), days_before(364)], event=[days_before(10)]).items[(SKU, SITE)]
    assert item.problem is None and len(item.promo_free) == 365
    assert np.flatnonzero(~item.promo_free).tolist() == [0, 354, 364]  # oldest first


@pytest.mark.parametrize("flag", ["promo_flag", "event_flag"])
@pytest.mark.parametrize("bad", [None, 2, -1, 0.5, "yes", True])
def test_a_bad_flag_in_the_last_365_days_blocks_the_item(tmp_path, flag, bad):
    data = load(tmp_path, flags={days_before(364): {flag: bad}})
    item = data.items[(SKU, SITE)]
    assert item.problem is not None and "promo_flag or event_flag" in item.problem
    decision, tool = propose(context(tmp_path, data=data), 101)
    assert not decision.allowed and "promo_flag or event_flag" in decision.reason and tool.calls == []


def test_a_flag_column_of_true_and_false_is_not_read_as_1_and_0(tmp_path):
    flags = {days_before(age): {"promo_flag": False} for age in range(365)}
    item = load(tmp_path, flags=flags).items[(SKU, SITE)]
    assert item.problem is not None and "promo_flag or event_flag" in item.problem


def test_a_bad_flag_older_than_365_days_is_ignored(tmp_path):
    item = load(tmp_path, qty=np.ones(600), flags={days_before(365): {"promo_flag": 7}}).items[(SKU, SITE)]
    assert item.problem is None and item.promo_free.all() and item.older_demand is not None


@pytest.mark.parametrize("column", ["promo_flag", "event_flag"])
def test_a_demand_table_without_the_flags_does_not_load(tmp_path, column):
    write_data(tmp_path / "data", [{}])
    path = tmp_path / "data" / "demand_daily.csv"
    pd.read_csv(path).drop(columns=column).to_csv(path, index=False)
    with pytest.raises(ValueError, match=column):
        load_planning_data(tmp_path / "data", 365)


@pytest.mark.parametrize("column", ["abc_class", "unit_cost"])
def test_a_sku_table_without_class_or_cost_does_not_load(tmp_path, column):
    write_data(tmp_path / "data", [{}])
    path = tmp_path / "data" / "skus.csv"
    pd.read_csv(path).drop(columns=column).to_csv(path, index=False)
    with pytest.raises(ValueError, match=column):
        load_planning_data(tmp_path / "data", 365)
