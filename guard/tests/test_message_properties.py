"""Day 05 property: over any order of events, a message goes out only on a matching, unexpired, unused approval, and
one that may go out does. The model below is written from the rules, not from the queue's code.
"""
import tempfile
from collections import Counter
from datetime import timedelta
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from guard.approved import run_approved
from guard.change_record import RecordError
from guard.guard import Outcome
from guard.holds import HoldError
from guard.tests.helpers import DEC_2026, FakeTool, context
from guard.tests.message_helpers import HOUR, MICRO, TOOL, Desk, message, message_mapping

PENDING, APPROVAL = 24 * HOUR, 30 * HOUR  # how long a hold waits for an answer, and then to be run
WAITING, OPEN = ("pending", "approved"), ("pending", "approved", "running", "raised")

VARIANTS = st.tuples(st.sampled_from(["SUP1", "SUP2"]), st.sampled_from(["first text", "second text"]))
PICK = st.integers(0, 7)  # which hold: see pick_hold
PROPOSE = st.tuples(st.just("propose"), VARIANTS)
APPROVE = st.tuples(st.just("approve"), PICK)
RUN = st.tuples(st.just("run"), PICK, st.sampled_from(["same"] * 6 + ["supplier", "subject", "body", "agent"]),
                st.sampled_from(["returns"] * 3 + ["raises", "stuck"]))
SEND = st.tuples(st.just("run"), PICK, st.just("same"), st.sampled_from(["returns"] * 3 + ["raises", "stuck"]))
STEPS = st.lists(st.one_of(
    PROPOSE, APPROVE, APPROVE, RUN, RUN, SEND, SEND,
    st.tuples(st.just("reject"), PICK),
    st.tuples(st.just("resolve"), PICK, st.booleans()),
    st.tuples(st.just("wait"), st.sampled_from([timedelta(minutes=1), 12 * HOUR, "just before", "at", "after"]), PICK),
    st.tuples(st.just("supplier"), st.sampled_from(["SUP1", "SUP2"]), st.booleans()),
), min_size=6, max_size=24)


class Model:
    def __init__(self):
        self.now, self.holds, self.listed = DEC_2026, {}, {"SUP1", "SUP2"}

    def sweep(self):
        for hold in self.holds.values():
            if hold["status"] == "approved" and hold["expires"] <= self.now:
                hold["status"] = "expired"

    def too_old(self, hold):
        return hold["status"] == "pending" and hold["expires"] <= self.now


def pick_hold(model: Model, pick: int, wanted: str) -> int:
    """Usually a hold in the wanted state, so that runs happen. 6 and 7 take any hold, in whatever state it is."""
    ready = [number for number, hold in model.holds.items() if hold["status"] == wanted]
    numbers = ready if ready and pick < 6 else list(model.holds)
    return numbers[pick % len(numbers)] if numbers else 1


def play(desk: Desk, other_agent, steps, seen: Counter) -> None:
    model = Model()
    for kind, *values in steps:
        desk.ctx.clock.now = model.now
        calls = len(desk.tool.calls)
        expected_call = None
        if kind == "propose":
            supplier, body = values[0]
            decision = desk.propose(message(supplier=supplier, body=body))
            if supplier not in model.listed:
                assert (decision.outcome, decision.hold_id) == (Outcome.BLOCK, None)
            else:
                model.sweep()
                found = [n for n, h in model.holds.items() if h["key"] == values[0] and h["status"] in OPEN]
                for number in found:
                    if model.too_old(model.holds[number]):
                        model.holds[number]["status"] = "expired"
                found = [n for n, h in model.holds.items() if h["key"] == values[0] and h["status"] in OPEN]
                if not found:
                    number = len(model.holds) + 1
                    model.holds[number] = {"key": values[0], "status": "pending", "expires": model.now + PENDING,
                                           "sent": 0}
                    assert (decision.outcome, decision.hold_id) == (Outcome.HOLD, number)
                else:
                    waiting = model.holds[found[0]]["status"] in WAITING
                    want = Outcome.HOLD if waiting else Outcome.BLOCK
                    assert (decision.outcome, decision.hold_id) == (want, found[0])
        elif kind == "wait":
            amount, pick = values
            if isinstance(amount, timedelta):
                model.now += amount
            elif model.holds:
                deadline = model.holds[pick % len(model.holds) + 1]["expires"]
                offset = {"just before": -MICRO, "at": timedelta(0), "after": MICRO}[amount]
                model.now = max(model.now, deadline + offset)
        elif kind == "supplier":
            name, present = values
            model.listed = model.listed | {name} if present else model.listed - {name}
            desk.suppliers(*(f"{name},True,planning@{name.lower()}.example" for name in sorted(model.listed)))
        else:
            model.sweep()
            wanted = {"approve": "pending", "run": "approved", "resolve": "raised", "reject": "approved"}[kind]
            number = pick_hold(model, values[0], wanted)
            hold = model.holds.get(number)
            status = None if hold is None else hold["status"]
            if kind in ("approve", "reject", "resolve"):
                allowed_from = {"approve": ("pending",), "reject": WAITING, "resolve": ("running", "raised")}[kind]
                try:
                    if kind == "resolve":
                        desk.resolve(number, values[1])
                    else:
                        getattr(desk, kind)(number)
                except HoldError:
                    if kind == "approve" and hold is not None and model.too_old(hold):
                        hold["status"] = "expired"  # the refused approval still closes it
                    else:
                        assert status not in allowed_from
                else:
                    assert status in allowed_from
                    if kind == "approve":
                        hold["expires"] = model.now + APPROVAL
                    hold["status"] = {"approve": "approved", "reject": "rejected"}.get(kind) or (
                        "applied" if values[1] else "not_applied")
            else:
                expected_call = run_step(desk, other_agent, model, number, values[1], values[2])
        new_calls = desk.tool.calls[calls:]
        assert new_calls == ([] if expected_call is None else [expected_call])
        assert desk.rows() == [(n, h["status"]) for n, h in sorted(model.holds.items())]
        assert all(h["sent"] <= 1 for h in model.holds.values())
        seen.update([kind if expected_call is None else "sent"])


def run_step(desk, other_agent, model, number, change, ending):
    """Run hold `number` and update the model. Returns what the tool should have been sent, or None."""
    hold = model.holds.get(number)
    supplier, body = hold["key"] if hold else ("SUP1", "first text")
    sent = message(supplier=supplier, body=body)
    if change in sent:
        sent[change] = {"supplier": "SUP2" if supplier == "SUP1" else "SUP1", "subject": "new", "body": "new"}[change]
    runs = False
    if hold is not None and hold["status"] == "approved" and change != "agent":
        if change != "same" or supplier not in model.listed:
            hold["status"] = "cancelled"
        else:
            runs = True
            hold["sent"] += 1
            hold["status"] = {"returns": "done", "raises": "raised", "stuck": "running"}[ending]

    def tool(**kwargs):
        desk.tool(**kwargs)
        if ending == "raises":
            raise TimeoutError("no answer")

    def stuck(*args):
        raise RecordError("disk full")

    if ending == "stuck":
        desk.ctx.holds.finish = stuck
    mapping = other_agent if change == "agent" else desk.mapping
    try:
        decision, _ = run_approved(mapping, number, TOOL, sent, tool, desk.ctx)
        assert decision.allowed is runs, decision.reason
    except (TimeoutError, RecordError):
        assert runs and ending != "returns"
    finally:
        vars(desk.ctx.holds).pop("finish", None)
    return sent if runs else None


def test_a_message_only_goes_out_on_a_good_approval():
    seen = Counter()

    @settings(max_examples=100, deadline=None, derandomize=True)
    @given(STEPS)
    def check(steps):
        with tempfile.TemporaryDirectory() as folder:
            desk = Desk(Path(folder), context(Path(folder), approval_hours=30))
            desk.tool = FakeTool()
            desk.suppliers("SUP1,True,planning@sup1.example", "SUP2,True,planning@sup2.example")
            elsewhere = Path(folder) / "other"
            elsewhere.mkdir()
            # Every example starts with one approved hold, so that the run rules are exercised often.
            first = [("propose", ("SUP1", "first text")), ("approve", 0)]
            play(desk, message_mapping(elsewhere, agent="other-agent"), first + steps, seen)

    check()
    assert seen["sent"] >= 20, seen  # the property is not passing by never sending
