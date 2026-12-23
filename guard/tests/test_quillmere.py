"""Day 02 on real generated data: Quillmere Brands v0.4, default seed 42, generated into a temporary folder.

data/ is never used or committed. The expected counts were worked out independently before the guard was
built (7 days everywhere: 30 above the cap, 357 below the floor; QCOM at 1 day: 30 above, 293 below).
They assume numpy's random stream for the generator does not change (numpy pinned below 3).
"""
import json
import subprocess
import sys
from dataclasses import replace
from datetime import date, datetime

import pytest

from guard.change_record import ChangeRecord
from guard.guard import GUARD_DIR, GuardContext, item_band
from guard.planning_data import load_planning_data
from guard.settings import REPO_DIR, load_settings
from guard.tests.helpers import UTC, Clock, propose

QUILLMERE_SETTINGS = GUARD_DIR / "clients" / "quillmere.yaml"


@pytest.fixture(scope="module")
def quillmere(tmp_path_factory):
    out = tmp_path_factory.mktemp("quillmere") / "data"
    subprocess.run([sys.executable, str(REPO_DIR / "quillmere-brands" / "generate.py"), "--out", str(out)],
                   check=True, capture_output=True)
    manifest = json.loads((out / "manifest.json").read_text())
    assert (manifest["version"], manifest["seed"]) == ("0.4", 42)
    return load_planning_data(out, 365)


def counts(data, settings):
    above = below = below_qcom = crossed = 0
    for item in data.items.values():
        band = item_band(item, settings)
        above += item.current_level > band.cap
        below += item.current_level < band.floor
        below_qcom += item.current_level < band.floor and item.channel == "QCOM"
        crossed += band.floor > band.cap
    return above, below, below_qcom, crossed


def test_quillmere_loads_900_complete_pairs(quillmere):
    assert len(quillmere.items) == 900
    assert quillmere.history_end == date(2025, 12, 30)
    assert all(item.problem is None for item in quillmere.items.values())


def test_quillmere_settings_are_qcom_one_day_seven_elsewhere():
    settings = load_settings(QUILLMERE_SETTINGS)
    assert settings.interval_for("QCOM") == 1
    assert settings.interval_for("RETAIL") == settings.interval_for("ECOM") == 7


def test_counts_with_qcom_at_one_day(quillmere):
    assert counts(quillmere, load_settings(QUILLMERE_SETTINGS)) == (30, 293, 116, 0)


def test_counts_with_seven_days_everywhere(quillmere):
    settings = replace(load_settings(QUILLMERE_SETTINGS), channel_interval_days={})
    assert counts(quillmere, settings) == (30, 357, 180, 0)


def test_real_pair_raise_to_cap_runs_and_cap_plus_one_is_blocked(quillmere, tmp_path):
    settings = replace(load_settings(QUILLMERE_SETTINGS), record_path=tmp_path / "changes.sqlite")
    record = ChangeRecord.create(settings.record_path)
    clock = Clock(datetime(2026, 12, 23, 9, 0, tzinfo=UTC))
    ctx = GuardContext(quillmere, settings, record, clock)
    sku, site = "HC0001", "UK_NORTH"
    band = item_band(quillmere.items[(sku, site)], settings)
    blocked, tool = propose(ctx, band.cap + 1, sku=sku, site=site)
    assert not blocked.allowed and f"cap {band.cap}" in blocked.reason and tool.calls == []
    allowed, tool = propose(ctx, band.cap, sku=sku, site=site)
    assert allowed.allowed, allowed.reason
    assert len(tool.calls) == 1
