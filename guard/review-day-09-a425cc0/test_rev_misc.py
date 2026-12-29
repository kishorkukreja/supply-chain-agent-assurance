"""Attacks expected to fail."""
import json, sqlite3
from datetime import timedelta
import pytest
from guard.tests.test_outside_review import world, opened, closed, ITEM, HOUR, PLANNER, ROSTER, count, status_of  # noqa
from guard.tests.helpers import DEC_2026, propose, approve_and_run, FakeTool, APPROVERS, MAPPING
from guard.approvals import approve, details
from guard.approved import run_approved
from guard.guard import Outcome
pytestmark = pytest.mark.real_reviews

def test_big_review(world):
    opened(world, [(f"S{i}", "X") for i in range(20000)])
    d, t = propose(world.ctx, 101)
    assert d.outcome is Outcome.HOLD and not t.calls

@pytest.mark.parametrize("sql", ["DROP TABLE reviews", "UPDATE meta SET value='2' WHERE key='reviews_schema_version'",
  "UPDATE reviews SET pairs='[]'", "UPDATE reviews SET expires_at='x'", "UPDATE reviews SET pairs=X'00'", "UPDATE reviews SET closed_by='a'"])
def test_approved_run_with_damaged_record(world, sql):
    opened(world, [("SKU2", "SITE1")])
    d, t = propose(world.ctx, 101)
    ctx = world.ctx
    approve(ctx.settings, ctx.holds, ctx.audit, 1, APPROVERS[0], ctx.clock())
    with sqlite3.connect(world.path) as c: c.execute(sql)
    sent = json.loads(sqlite3.connect(world.path).execute("select args from holds").fetchone()[0])
    r, _ = run_approved(MAPPING, 1, "propose_policy_change", sent, t, ctx)
    assert r.outcome is Outcome.BLOCK and not t.calls and count(world, "changes") == 0
    d, t = propose(ctx, 102)
    assert d.outcome is Outcome.BLOCK and not t.calls

def test_limit_first(world):
    d, t = propose(world.ctx, 10**6)
    assert d.outcome is Outcome.BLOCK

def test_audit_unwritable(world):
    p = world.ctx.audit.path; opened(world, [ITEM]); p.rename(p.with_suffix(".x"))
    for f in (lambda: opened(world, [("A", "B")]), lambda: closed(world, 1, DEC_2026 + HOUR)):
        with pytest.raises(Exception): f()
    c = sqlite3.connect(world.path)
    assert c.execute("select count(*), max(closed_at) from reviews").fetchone() == (1, None)
