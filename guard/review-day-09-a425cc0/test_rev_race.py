import threading, time, sqlite3, json, random
from datetime import datetime, timedelta, timezone
import pytest
from guard.tests.test_outside_review import world, ITEM, ROSTER, PLANNER, TEAM  # noqa
from guard.tests.helpers import DEC_2026, propose, item, context
from guard.reviews import add_table, open_review, close_review, read_reviews, open_at
from guard.guard import Outcome
pytestmark = pytest.mark.real_reviews

def test_real_threads_behind_a_busy_writer(tmp_path):
    """Nothing patched: another writer holds the record; close starts, then a change is asked 0.2s later."""
    bad = 0; n = 12
    for i in range(n):
        d = tmp_path / str(i); d.mkdir()
        ctx = context(d, item()); add_table(ctx.record.path)
        shift = DEC_2026 - datetime.now(timezone.utc)
        ctx.clock.__class__.__call__  # frozen class clock is replaced below
        clock = lambda: datetime.now(timezone.utc) + shift
        object.__setattr__(ctx, "clock", clock)
        open_review(ctx.record.path, ctx.audit, ROSTER, client="test-client", team=TEAM, pairs=[ITEM], hours=2, person=PLANNER, now=clock())
        busy = sqlite3.connect(ctx.record.path, isolation_level=None); busy.execute("BEGIN IMMEDIATE")
        out = {}
        a = threading.Thread(target=lambda: out.update(c=close_review(ctx.record.path, ctx.audit, client="test-client", review_id=1, person=PLANNER, now=clock())[0]))
        def ask():
            out["asked"] = clock(); out["d"] = propose(ctx, 101)
        b = threading.Thread(target=ask)
        a.start(); time.sleep(.2 + random.random()*.1); b.start(); time.sleep(.3); busy.execute("COMMIT"); busy.close(); a.join(); b.join()
        if out["d"][1].calls and out["asked"] > out["c"].closed_at: bad += 1
    assert bad == 0, f"{bad} of {n} changes asked after closed_at ran with no person"

def control_pty(): pass
