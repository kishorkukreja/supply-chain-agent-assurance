"""Day 02: the guard's planning data. Missing or invalid data blocks the item; a gap is never read as zero."""
from datetime import date, timedelta

import numpy as np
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
