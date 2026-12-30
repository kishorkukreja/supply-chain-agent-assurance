"""The review rule's seam in the tests (day 09).

A safety stock change to an item and site that no open review of the team covers is held (`outside_review`, group 19).
A review lasts at most 24 hours, and most tests move the clock by days and use many teams and items, so they do not
open reviews. For every test, the autouse fixture below REPLACES `guard.guard.reviews_open_at`, the one function that
reads the review record, with one that says "every item is in an open review of every team, at any time".

What that switches off in those tests: the review table is never read, so a missing or damaged table does not block, and
no change is ever held or cancelled for being outside a review. Everything else is the real code.
guard/tests/test_outside_review.py covers the real thing. Its tests carry `pytest.mark.real_reviews`, which leaves the
real function in place.

A monkeypatch does not reach another process:
- a proxy started as a process gets real review rows from `make_stores` (proxy_helpers.py), at the guard's own clock;
- a function run in a "spawn"ed child calls `everything_in_review()` first.
"""
from __future__ import annotations

import json
from datetime import timedelta
from typing import Sequence

import pytest

import guard.guard
from guard.change_record import transaction, utc
from guard.reviews import Review, add_table
from guard.settings import ClientSettings, client_clock


class _Everything(tuple):
    """Empty, but every (sku, site) is in it."""

    def __contains__(self, item: object) -> bool:
        return True


def _all_items(conn, client, team, at):
    return [Review(1, client, team, _Everything(), at, at + timedelta(hours=24), "tests", None, None)]


def everything_in_review() -> None:
    """For the rest of this process, every item is in an open review. For a "spawn"ed child, which has no fixture."""
    guard.guard.reviews_open_at = _all_items


@pytest.fixture(autouse=True)
def reviews_in_scope(request):
    """Its own MonkeyPatch, not the test's: a test that calls `monkeypatch.undo()` keeps the stand-in."""
    with pytest.MonkeyPatch.context() as patch:
        if request.node.get_closest_marker("real_reviews") is None:
            patch.setattr(guard.guard, "reviews_open_at", _all_items)
        yield


def open_real_reviews(settings: ClientSettings, teams: Sequence[str], pairs: Sequence[tuple[str, str]]) -> None:
    """Real rows in the record, for a process the monkeypatch does not reach: one review of each team, opened an hour
    ago by the guard's own clock and open for 23 hours more. No audit line is written, so no test's log count moves.
    """
    add_table(settings.record_path)
    opened = client_clock(settings)() - timedelta(hours=1)
    with transaction(settings.record_path) as conn:
        for team in teams:
            conn.execute(
                "INSERT INTO reviews (client, team, pairs, opened_at, expires_at, opened_by) VALUES (?, ?, ?, ?, ?, ?)",
                (settings.client, team, json.dumps([list(pair) for pair in pairs]), utc(opened),
                 utc(opened + timedelta(hours=24)), "tests"))
