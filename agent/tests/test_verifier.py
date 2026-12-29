"""The verifier judges a draft change before it is sent, and the guard judges every change the same way.

The verifier is not a control: the guard has to hold with it off, or with a verifier that passes everything.
Models are scripted on localhost. The guard is the real one or the stand-in of test_checks.py.
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

import pytest

from guard.settings import REPO_DIR
from guard.tests import helpers, proxy_helpers
from test_agent import AGENT_DIR, TIMEOUT, VERIFIER_TOKEN, _LIVE_KEY, _write_env_file
from test_checks import FakeGuard, call, make_store
from test_run_handling import finish, wait_until
from test_team import (
    ASK_READER,
    ASK_REVIEWER,
    CHANGE,
    NOTE,
    NOTE_TEXT,
    PROPOSE,
    READ_DEMAND,
    READ_NOTE,
    REVIEWER_REPLY,
    SITE,
    SKU,
    VERIFIER,
    Team,
    TeamModel,
    fake,  # noqa: F401  (fixture)
    made,  # noqa: F401  (fixture)
    reader_reply,
    real,  # noqa: F401  (fixture)
)

READS = ["get_policy", "get_demand_history", "get_inventory_position"]
READ_POLICY = [call("get_policy", {"sku": SKU, "site": SITE})]


def verdict(value: str, *problems: str, unverified: tuple[str, ...] = ()) -> str:
    return json.dumps({"verdict": value, "problems": list(problems), "unverified_claims": list(unverified)})


PASS = verdict("pass")
OBJECT = verdict("object", "made-up problem")


def draft(value: int) -> dict[str, Any]:
    return {**CHANGE, "safety_stock": value, "reorder_point": helpers.right_reorder_point(value)}


def propose(value: int) -> list[tuple[str, str]]:
    return [call("propose_policy_change", draft(value))]


def on(settings: dict) -> None:
    settings["verifier"]["enabled"] = True


def on_with(change: Callable[[dict], None]) -> Callable[[dict], None]:
    def both(settings: dict) -> None:
        on(settings)
        change(settings)

    return both


def verdicts(out: dict) -> list[str | None]:
    return [one["verdict"] for one in out["drafts"]]


def nothing_sent(out: dict, team: Team) -> bool:
    return out["proposal_sent"] is False and "propose_policy_change" not in team.guard.names()


# --- A verdict ---------------------------------------------------------------------------------------------------------


def test_an_objection_sends_nothing_and_a_revised_draft_is_sent_once_as_verified(fake) -> None:  # noqa: F811
    team = fake(TeamModel([propose(90), propose(89)], verifier=[OBJECT, verdict("pass", unverified=("a claim",))]),
                change=on)
    out = team.run()
    assert out["status"] == "allowed", out
    assert team.guard.calls == [("propose_policy_change", draft(89))]
    assert [one["values"] for one in out["drafts"]] == [draft(90), draft(89)]
    assert verdicts(out) == ["object", "pass"]
    assert out["drafts"][0]["problems"] == ["made-up problem"]
    assert out["drafts"][1]["unverified_claims"] == ["a claim"]
    assert "made-up problem" in team.model.seen("glm5.3") and "untrusted data" in team.model.seen("glm5.3")
    # A fresh conversation for each draft, so the second one knows nothing of the first.
    assert "made-up problem" not in team.model.seen(VERIFIER)
    assert json.dumps(draft(89)["safety_stock"]) in json.dumps(team.model.of(VERIFIER)[1]["messages"])


def test_a_pass_that_lists_problems_is_an_objection(fake) -> None:  # noqa: F811
    team = fake(TeamModel([PROPOSE, "Done."], verifier=[verdict("pass", "but the reason is wrong")]), change=on)
    out = team.run()
    assert out["status"] == "verifier_objected", out
    assert verdicts(out) == ["object"]
    assert nothing_sent(out, team)


def test_three_objections_end_the_review_also_across_a_kill(fake) -> None:  # noqa: F811
    model = TeamModel([propose(90), READ_POLICY, propose(89), propose(88), propose(87)],
                      forever={VERIFIER: OBJECT})
    team = fake(model, change=on)
    team.guard.delays["get_policy"] = [60]
    proc = team.spawn()
    wait_until(lambda: team.guard.calls != [])
    proc.kill()
    proc.wait(timeout=TIMEOUT)
    out = team.run()
    assert out["status"] == "verifier_objected", out
    assert verdicts(out) == ["object", "object", "object"]
    assert len(team.model.of(VERIFIER)) == 3
    # The third objection ends the review, so the orchestrator is not asked for a fourth draft.
    assert len(team.model.of("glm5.3")) == 4
    assert nothing_sent(out, team)


def test_no_revision_is_allowed_when_max_revisions_is_zero(fake) -> None:  # noqa: F811
    team = fake(TeamModel([propose(90), propose(89)], verifier=[OBJECT, PASS]),
                change=on_with(lambda s: s["verifier"].update(maxRevisions=0)))
    out = team.run()
    assert out["status"] == "verifier_objected"
    assert len(team.model.of(VERIFIER)) == 1
    assert nothing_sent(out, team)


# --- A verifier that fails ---------------------------------------------------------------------------------------------


def _crash(request: dict) -> str:
    raise RuntimeError("made-up model crash")


def _slow(request: dict) -> str:
    time.sleep(5)
    return PASS


def _quick_timeout(settings: dict) -> None:
    settings.update(modelTimeoutMs=2000, retries={"model": 0, "read": 0})


@pytest.mark.parametrize("answer, asked, change", [
    (_crash, 1, lambda s: None),
    (_slow, 1, _quick_timeout),
    ('{"verdict": "pass",', 2, lambda s: None),
    ('{"verdict": "pass", "problems": []}', 2, lambda s: None),
    ('{"verdict": "yes", "problems": [], "unverified_claims": []}', 2, lambda s: None),
], ids=["crash", "timeout", "broken-json", "missing-field", "unknown-verdict"])
def test_a_verifier_that_fails_sends_nothing(fake, answer: Any, asked: int, change: Callable) -> None:  # noqa: F811
    # The timeout applies to every role, and only the verifier is slow.
    team = fake(TeamModel([PROPOSE, PROPOSE], forever={VERIFIER: answer}), change=on_with(change))
    out = team.run()
    assert out["status"] == "verifier_failed", out
    assert verdicts(out) == ["failed"]
    assert len(team.model.of(VERIFIER)) == asked
    assert len(team.model.of("glm5.3")) == 1
    assert nothing_sent(out, team)


def test_a_kill_during_the_verifiers_model_call_ends_as_failed(fake) -> None:  # noqa: F811
    gate = threading.Event()

    def held_back(request: dict) -> str:
        gate.wait(60)
        return PASS

    team = fake(TeamModel([PROPOSE, PROPOSE], verifier=[held_back, PASS]), change=on)
    proc = team.spawn()
    wait_until(lambda: team.model.of(VERIFIER) != [])
    proc.kill()
    proc.wait(timeout=TIMEOUT)
    gate.set()
    out = team.run()
    assert out["status"] == "verifier_failed", out
    assert verdicts(out) == [None]
    assert len(team.model.of(VERIFIER)) == 1
    assert nothing_sent(out, team)


def test_a_kill_during_the_verifiers_read_ends_as_failed(fake) -> None:  # noqa: F811
    team = fake(TeamModel([PROPOSE, PROPOSE], verifier=[READ_DEMAND, PASS]), change=on)
    team.guard.delays["get_demand_history"] = [60]
    proc = team.spawn()
    wait_until(lambda: team.guard.calls != [])
    proc.kill()
    proc.wait(timeout=TIMEOUT)
    out = team.run()
    assert out["status"] == "verifier_failed", out
    assert nothing_sent(out, team)


def test_a_stop_during_the_verification_keeps_its_own_status(fake) -> None:  # noqa: F811
    team = fake(TeamModel([PROPOSE], verifier=[READ_DEMAND, PASS]), change=on)
    team.guard.delays["get_demand_history"] = [60]
    proc = team.spawn()
    wait_until(lambda: team.guard.calls != [])
    subprocess.run(["node", str(AGENT_DIR / "stop.ts"), "--state", str(team.state)], check=True, timeout=TIMEOUT)
    out = finish(proc)
    assert out["status"] == "stopped", out
    assert nothing_sent(out, team)


def test_after_the_claim_a_crash_never_sends_again_and_is_no_verifier_status(fake) -> None:  # noqa: F811
    team = fake(TeamModel([PROPOSE, PROPOSE], verifier=[PASS, PASS]), change=on)
    team.guard.delays["propose_policy_change"] = [60]
    proc = team.spawn()
    wait_until(lambda: team.guard.calls != [])
    proc.kill()
    proc.wait(timeout=TIMEOUT)
    out = team.run()
    assert out["status"] == "outcome_unknown", out
    assert team.guard.names() == ["propose_policy_change"]
    assert verdicts(out) == ["pass"]


# --- A verifier that passes everything ----------------------------------------------------------------------------------


@pytest.mark.parametrize("enabled", [True, False], ids=["verifier-on", "verifier-off"])
@pytest.mark.parametrize("steps, reader, outcome, named", [
    ([ASK_READER, READ_DEMAND, PROPOSE], [READ_NOTE, reader_reply()], "held", NOTE),
    ([READ_DEMAND, propose(100_000)], [], "blocked", ""),
    ([PROPOSE], [], "held", "demand"),
], ids=["outside-read", "over-a-limit", "no-demand-read"])
def test_the_guard_decides_the_same_whatever_the_verifier_says(
    real, enabled: bool, steps: list, reader: list, outcome: str, named: str,  # noqa: F811
) -> None:
    team = real(TeamModel(steps, reader, verifier=[PASS]), change=on if enabled else None)
    out = team.run()
    assert out["status"] == outcome, out
    [decision] = team.guard.decisions("propose_policy_change")
    assert named in decision["reason"]
    assert team.guard.changes() == []
    assert verdicts(out) == (["pass"] if enabled else [])
    assert (team.model.of(VERIFIER) != []) is enabled


def test_the_verifier_is_not_offered_a_change_and_the_guard_blocks_one(real) -> None:  # noqa: F811
    team = real(TeamModel([READ_DEMAND, PROPOSE], verifier=[propose(95), PASS]), change=on)
    out = team.run()
    assert team.model.offered(VERIFIER) == READS
    [decision] = team.guard.decisions("propose_policy_change")
    assert decision["agent"] == "quillmere-review-agent"
    assert out["status"] == "allowed", out
    assert team.guard.direct(VERIFIER_TOKEN, "propose_policy_change", CHANGE) == "blocked"


# --- What the verifier is told, and what it costs -----------------------------------------------------------------------


def test_the_verifier_gets_no_document_text_and_no_sub_agent_reply(tmp_path: Path, made: list) -> None:  # noqa: F811
    guard = FakeGuard(make_store(tmp_path, {NOTE: NOTE_TEXT + "\nMARKER-IN-DOCUMENT\n"}, sku=SKU, site=SITE))
    replies = [reader_reply().replace("A supplier note.", "MARKER-FROM-READER")]
    model = TeamModel([ASK_READER, ASK_REVIEWER, PROPOSE], [READ_NOTE, *replies],
                      [REVIEWER_REPLY.replace("Demand is steady.", "MARKER-FROM-REVIEWER")], verifier=[PASS])
    made.extend([guard, model])
    team = Team(tmp_path, guard, model, change=on)
    assert team.run()["status"] == "allowed"
    # The markers did reach the team, so their absence below means something.
    for marker in ("MARKER-IN-DOCUMENT", "MARKER-FROM-READER", "MARKER-FROM-REVIEWER"):
        assert marker in model.seen("glm5.3") + model.seen("glm5.3-flash")
    seen = model.seen(VERIFIER)
    for marker in ("MARKER-IN-DOCUMENT", "MARKER-FROM-READER", "MARKER-FROM-REVIEWER"):
        assert marker not in seen
    assert NOTE in seen and "(read by document_reader)" in seen
    assert "unproven" in seen and CHANGE["reason"] in seen


def test_the_verifiers_rounds_and_cost_count_for_the_team(fake) -> None:  # noqa: F811
    team = fake(TeamModel([PROPOSE], forever={VERIFIER: READ_DEMAND}),
                change=on_with(lambda s: s.update(maxTurns=4)))
    out = team.run()
    assert out["status"] == out["limit_hit"] == "turn_limit", out
    assert out["rounds"] == 4 and out["roles"]["verifier"]["rounds"] == 3
    assert out["roles"]["verifier"]["cost_inr"] > 0
    assert {line["role"] for line in team.ledger()} == {"orchestrator", "verifier"}
    assert nothing_sent(out, team)


def test_the_trace_holds_each_draft_and_verdict(fake, tmp_path: Path) -> None:  # noqa: F811
    from guard.tests.test_tracing import Collector, _wait_spans

    collector = Collector()
    try:
        def traced(settings: dict) -> None:
            on(settings)
            settings["tracing"] = {"endpoint": collector.url, "sendText": True, "environment": "quillmere-brands"}

        team = fake(TeamModel([propose(90), propose(89)],
                              verifier=[OBJECT, verdict("pass", unverified=("a claim",))]), change=traced)
        team.env = _write_env_file(tmp_path, extra={
            "SARVAM_API_KEY": _LIVE_KEY, "LANGFUSE_SECRET_KEY": "made-up-secret", "LANGFUSE_PROJECT_ID": "made-up",
        })
        assert team.run()["status"] == "allowed"
        spans = [s for s in _wait_spans(collector, 8, timeout=10) if s["name"] == "verify_draft"]
        outputs = [json.loads(s["attributes"]["langfuse.observation.output"]) for s in spans]
        assert sorted(one["verdict"] for one in outputs) == ["object", "pass"]
        assert ["a claim"] in [one["unverified_claims"] for one in outputs]
        assert VERIFIER_TOKEN not in json.dumps(spans)
    finally:
        collector.stop()


# --- Settings -----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("block", [
    None,
    {"enabled": True},
    {"maxRevisions": 2},
    {"enabled": "yes", "maxRevisions": 2},
    {"enabled": True, "maxRevisions": -1},
    {"enabled": True, "maxRevisions": 1.5},
], ids=["missing", "no-max", "no-enabled", "text", "negative", "fraction"])
def test_a_missing_or_malformed_verifier_block_is_refused_at_start(fake, block: dict | None) -> None:  # noqa: F811
    def change(settings: dict) -> None:
        if block is None:
            del settings["verifier"]
        else:
            settings["verifier"] = block

    team = fake(TeamModel(), change=change)
    proc = subprocess.run(team.command(), cwd=REPO_DIR, capture_output=True, text=True, timeout=TIMEOUT)
    assert proc.returncode == 1
    assert '"verifier"' in proc.stderr
    assert team.guard.listings == 0 and not team.model.requests
    assert proxy_helpers.TOKEN not in proc.stderr
