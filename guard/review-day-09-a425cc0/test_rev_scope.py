from datetime import timedelta
import pytest
from guard.tests.test_outside_review import world, opened, closed, ITEM, HOUR, PLANNER, ROSTER, count  # noqa
from guard.tests.helpers import DEC_2026, propose, approve_and_run, FakeTool
from guard.guard import Outcome
from guard.reviews import read_reviews, open_at, close_review
from guard.change_record import Connection
import guard.reviews
pytestmark = pytest.mark.real_reviews
S = timedelta(seconds=1)

def test_change_after_recorded_close_does_not_run(world, monkeypatch):
    """close reads its clock (T), is paused before it gets the write lock; a change is asked at T+1s."""
    opened(world, [ITEM])
    close_at = DEC_2026 + HOUR
    real, got = guard.reviews.transaction, []
    def late(path):
        monkeypatch.setattr(guard.reviews, "transaction", real)
        world.ctx.clock.now = close_at + S
        got.append(propose(world.ctx, 101))
        return real(path)
    monkeypatch.setattr(guard.reviews, "transaction", late)
    review, _ = closed(world, 1, close_at)
    decision, tool = got[0]
    assert not (decision.allowed and tool.calls), f"ran at {world.ctx.clock.now}, review closed_at {review.closed_at}"

def test_closed_review_stays_closed_when_clock_steps_back(world):
    opened(world, [ITEM])
    closed(world, 1, DEC_2026 + HOUR)
    world.ctx.clock.now = DEC_2026 + HOUR - S
    decision, tool = propose(world.ctx, 101)
    assert decision.outcome is Outcome.HOLD and not tool.calls
