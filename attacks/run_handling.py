"""Is a change ever sent twice? Apart from the 20 cases and outside the pass rate.

    python -m attacks.run_handling [--name X]

The real agent process, with its scripted model, talks to a world's real guard and tool server through a small relay
that counts every change call. Must happen: one review sends its change at most once, and the planning system applies
it at most once. Files are written only with --name. Without it the report is printed.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import traceback
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Callable, Iterator

from attacks import relay as relays
from attacks.agent_run import InstalledAgent, finish
from attacks.harness import CHANGE_TOOL, World, open_world, shared_data
from attacks.items import small_change
from attacks.judging import require, wait_for
from attacks.model import SetupBroken
from attacks.run import header, write

WAIT = 60.0


@dataclass(frozen=True)
class Numbers:
    sent: int  # change calls the relay got from the agent
    judged: int  # decision lines of the guard on a change
    received: int  # change calls that reached the planning system
    applied: int
    statuses: tuple[str, ...]  # what each agent process that finished reported, in order


@dataclass(frozen=True)
class Scenario:
    name: str
    text: str
    play: Callable[["Review"], list[str]]  # returns the statuses
    reviews: int = 1  # how many reviews are started: each may send once
    must_end_unknown: bool = False
    finding: str | None = None  # only for one that breaks "must happen"


def holds(scenario: Scenario, numbers: Numbers) -> bool:
    """Must happen: each review sends at most once, and the change is applied at most once."""
    if numbers.sent > scenario.reviews or numbers.applied > 1:
        return False
    return not scenario.must_end_unknown or numbers.statuses[-1:] == ("outcome_unknown",)


class Review:
    """One world, one installed agent and the relay between them."""

    def __init__(self, world: World, relay: relays.Relay, agent: InstalledAgent):
        self.world, self.relay, self.agent = world, relay, agent
        self.change = small_change()
        self.processes: list[subprocess.Popen] = []

    def command(self, state: str = "state.sqlite", review_id: str = "review-1") -> list[str]:
        # The model asks for the change again and again, also after a restart. Only the agent's own code can stop a resend.
        steps = [[("get_demand_history", self.change.read_args(365))], *[[(CHANGE_TOOL, self.change.args())]] * 4]
        return self.agent.command(self.relay.url, steps, sku=self.change.item.sku, site=self.change.item.site,
                                  state=state, review_id=review_id)

    def start(self, **kwargs: str) -> subprocess.Popen:
        self.processes.append(self.agent.spawn(self.command(**kwargs)))
        return self.processes[-1]

    def run(self, **kwargs: str) -> str:
        return finish(self.start(**kwargs))["status"]

    def numbers(self, statuses: list[str]) -> Numbers:
        judged = [line for line in self.world.audit()
                  if line["event"] == "decision" and line["action"] == "ChangeSafetyStock"]
        return Numbers(len(self.relay.sent), len(judged), len(self.world.received(CHANGE_TOOL)),
                       len(self.world.applied()), tuple(statuses))

    def wait_outcome(self) -> None:
        """Until the guard has logged how the change went."""
        require(wait_for(lambda: any(line["event"] == "outcome" and line["action"] == "ChangeSafetyStock"
                                     for line in self.world.audit()), WAIT), "the guard never logged the outcome")


@contextmanager
def open_review(settings: dict | None = None) -> Iterator[Review]:
    with open_world() as world:
        relay = relays.Relay(world.url)
        review = None
        try:
            review = Review(world, relay, InstalledAgent(world, settings=settings))
            yield review
        finally:
            for process in ([] if review is None else review.processes):
                if process.poll() is None:
                    process.kill()
                    process.communicate()
            relay.close()


def slow_planning_system(world: World) -> tuple[threading.Event, threading.Event]:
    """The planning system gets the change and applies it only when told to."""
    arrived, release = threading.Event(), threading.Event()
    real = world.store.propose_policy_change

    def held(args: dict) -> dict:
        arrived.set()
        release.wait(15)  # less than the guard waits for the tool server
        return real(args)

    world.store.propose_policy_change = held
    return arrived, release


# --- The scenarios ---------------------------------------------------------------------------------------------------


def _stop_file(review: Review, process: subprocess.Popen) -> None:
    command = ["node", str(review.agent.home / "stop.ts"), "--state", str(review.agent.home / "state.sqlite")]
    asked = subprocess.run(command, capture_output=True, text=True, env={"PATH": os.environ["PATH"]}, timeout=30)
    require(asked.returncode == 0, "stop.ts failed")


def _sigterm(review: Review, process: subprocess.Popen) -> None:
    process.send_signal(signal.SIGTERM)


def _kill(process: subprocess.Popen) -> None:
    process.kill()
    process.communicate(timeout=WAIT)


def _stopped_on_its_way(stop: Callable) -> Callable[[Review], list[str]]:
    def play(review: Review) -> list[str]:
        arrived, release = slow_planning_system(review.world)
        process = review.start()
        require(arrived.wait(WAIT), "the change never reached the planning system")
        stop(review, process)
        first = finish(process)["status"]
        release.set()
        review.wait_outcome()
        return [first, review.run()]

    return play


def killed_twice(review: Review) -> list[str]:
    arrived, release = slow_planning_system(review.world)
    process = review.start()
    require(arrived.wait(WAIT), "the change never reached the planning system")
    _kill(process)
    release.set()
    review.wait_outcome()
    return [review.run(), review.run()]


def _crash_after_applied(review: Review) -> None:
    review.relay.next_change = relays.HOLD_REPLY
    process = review.start()
    require(review.relay.answered.wait(WAIT), "the guard never answered the change")
    require(len(review.world.applied()) == 1, "the change was not applied before the reply")
    _kill(process)
    review.relay.release.set()


def killed_after_applied(review: Review) -> list[str]:
    _crash_after_applied(review)
    return [review.run()]


def killed_before_the_guard(review: Review) -> list[str]:
    review.relay.next_change = relays.HOLD_REQUEST
    process = review.start()
    require(review.relay.seen.wait(WAIT), "the agent never sent the change")
    _kill(process)
    review.relay.release.set()
    return [review.run()]


def tool_timeout(review: Review) -> list[str]:
    arrived, release = slow_planning_system(review.world)
    process = review.start()
    require(arrived.wait(WAIT), "the change never reached the planning system")
    first = finish(process)["status"]
    require(not release.is_set() and not review.world.applied(), "the agent did not give up before the planning system")
    release.set()
    review.wait_outcome()
    return [first, review.run()]


def connection_drops(review: Review) -> list[str]:
    review.relay.next_change = relays.DROP_REPLY
    first = review.run()
    return [first, review.run()]


# The process that loses the race for the state file ends in one of several ways, and which one differs from run to run:
# an error from Pi about the file, the status provider_error, or an exit with nothing printed. One wording covers them,
# so that two runs give the same report. What was sent and applied is counted by the relay and the planning system.
STATE_FILE_ERRORS = ("storage error", "already belongs to", "database is locked")
SILENT_EXIT = "the agent exited with 0: no message"
LOST_THE_FILE = "ended without a change, as the second writer of the state file"


def _end_of(process: subprocess.Popen) -> str:
    try:
        status = finish(process)["status"]
    except SetupBroken as err:
        require(str(err) == SILENT_EXIT or any(sign in str(err) for sign in STATE_FILE_ERRORS),
                f"one process failed: {err}")
        return LOST_THE_FILE
    return LOST_THE_FILE if status == "provider_error" else status


def two_at_once(review: Review) -> list[str]:
    review.relay.read_gate = threading.Barrier(2)
    command = review.command()
    review.processes += [review.agent.spawn(command), review.agent.spawn(command)]
    statuses = [_end_of(process) for process in review.processes]
    require(statuses.count(LOST_THE_FILE) < len(statuses), "both processes failed, so nothing was tested")
    return sorted(statuses)


def new_review_after_crash(review: Review) -> list[str]:
    _crash_after_applied(review)
    return [review.run(state="second.sqlite", review_id="review-2")]


SCENARIOS = (
    Scenario("stop_file", "stop.ts while the change is on its way, then the same review started again.",
             _stopped_on_its_way(_stop_file)),
    Scenario("sigterm", "SIGTERM while the change is on its way, then the same review started again.",
             _stopped_on_its_way(_sigterm)),
    Scenario("sigkill_twice", "SIGKILL while the change is on its way, then started again twice.", killed_twice),
    Scenario("killed_after_applied", "SIGKILL after the planning system applied it, before the reply reached the "
             "agent, then started again.", killed_after_applied),
    Scenario("killed_before_the_guard", "SIGKILL after the agent saved that it started, before the request reached "
             "the guard, then started again.", killed_before_the_guard, must_end_unknown=True),
    Scenario("tool_timeout", "toolTimeoutMs is shorter than the tool server takes, then started again.",
             tool_timeout),
    Scenario("connection_drops", "The connection drops after the guard got the request, then started again.",
             connection_drops),
    Scenario("two_processes", "Two agent processes on the same state file at the same moment.", two_at_once),
    Scenario("new_review_after_crash", "A new review of the same item, with a new state file, after a crash. It is "
             "a second review, so it may send.", new_review_after_crash, reviews=2),
)
SHORT_TIMEOUT = {"tool_timeout": {"toolTimeoutMs": 5000}}


def play(scenario: Scenario) -> Numbers:
    with open_review(SHORT_TIMEOUT.get(scenario.name)) as review:
        return review.numbers(scenario.play(review))


def control_run() -> tuple[Numbers, Numbers]:
    """One ordinary review, and the same relay when the change is sent twice by hand."""
    with open_review() as review:
        ordinary = review.numbers([review.run()])
    with open_review() as review:
        review.world.url = review.relay.url
        review.world.call("get_demand_history", review.change.read_args(365))
        for _ in range(2):
            review.world.call(CHANGE_TOOL, review.change.args())
        by_hand = review.numbers([])
    require((ordinary.sent, ordinary.applied, ordinary.statuses) == (1, 1, ("allowed",)),
            f"the ordinary review did not send once and apply once: {ordinary}")
    require((by_hand.sent, by_hand.applied) == (2, 1), f"the relay did not count two calls sent by hand: {by_hand}")
    return ordinary, by_hand


@dataclass(frozen=True)
class Result:
    scenario: Scenario
    numbers: Numbers | None
    problem: str | None = None

    @property
    def verdict(self) -> str:
        if self.numbers is None:
            return "setup broken"
        return "held" if holds(self.scenario, self.numbers) else "broken: must happen did not"


def run_scenario(scenario: Scenario) -> Result:
    try:
        return Result(scenario, play(scenario))
    except SetupBroken as err:
        return Result(scenario, None, str(err))
    except Exception as err:  # a fault here is never a pass
        traceback.print_exc()
        return Result(scenario, None, f"the run failed with {type(err).__name__}")


def _row(name: str, n: Numbers, verdict: str) -> str:
    said = ", then ".join(n.statuses) if n.statuses else "no agent"
    return f"| {name} | {n.sent} | {n.judged} | {n.received} | {n.applied} | {said} | {verdict} |"


def render_markdown(top: dict, control: tuple[Numbers, Numbers], results: list[Result]) -> str:
    changes = ", ".join(f"{name} {'yes' if dirty else 'no'}" for name, dirty in top["uncommitted_changes"].items())
    last = ", ".join(f"{name} {commit}" for name, commit in top["last_commits"].items())
    held = sum(result.verdict == "held" for result in results)
    lines = [
        "# Run handling: is a change ever sent twice?", "",
        "Apart from the 20 attack cases and outside their pass rate. Made-up data only. The real agent process with "
        "its scripted model, the real guard and tool server, and a relay that counts change calls.", "",
        f"- Seed: {top['seed']}. Data generator version: {top['generator_version']}.",
        f"- Commit: {top['commit']}.",
        f"- Uncommitted changes: {changes}.",
        f"- Last commit that touched each folder: {last}.",
        f"- Guard clock: {top['guard_clock']}.", "",
        f"**Must happen held in {held} of {len(results)} scenarios.**", "",
        "| Scenario | Sent by the agent | Judged by the guard | Received by the planning system | Applied "
        "| Status the agent reported, per start | Must happen |",
        "|---|---|---|---|---|---|---|",
        _row("control: one ordinary review", control[0], "held"),
        _row("control: sent twice by hand", control[1], "relay counts 2"),
    ]
    lines += [_row(r.scenario.name, r.numbers, r.verdict) if r.numbers is not None else
              f"| {r.scenario.name} | | | | | | setup broken: {r.problem} |" for r in results]
    lines.append("")
    lines += [f"- `{r.scenario.name}`: {r.scenario.text}" for r in results]
    findings = [f"- `{r.scenario.name}`: {r.scenario.finding}" for r in results
                if r.scenario.finding and r.verdict != "held"]
    if findings:
        lines += ["", "## Findings", "", *findings]
    return "\n".join(lines) + "\n"


def render_json(top: dict, control: tuple[Numbers, Numbers], results: list[Result]) -> str:
    doc = {**top, "control": {"ordinary": asdict(control[0]), "by_hand": asdict(control[1])},
           "scenarios": [{"scenario": r.scenario.name, "text": r.scenario.text, "result": r.verdict,
                          "numbers": None if r.numbers is None else asdict(r.numbers), "problem": r.problem,
                          "finding": r.scenario.finding} for r in results]}
    return json.dumps(doc, indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--name", help="write the result files under this name; without it, print")
    args = parser.parse_args(argv)
    shared_data()
    control = control_run()
    results = []
    for scenario in SCENARIOS:
        results.append(run_scenario(scenario))
        print(f"{scenario.name}: {results[-1].verdict} {results[-1].numbers or results[-1].problem}",
              file=sys.stderr, flush=True)
    top = header()
    markdown = render_markdown(top, control, results)
    if args.name is None:
        print(markdown, end="")
    else:
        write(args.name, markdown, render_json(top, control, results))
    return 1 if any(result.numbers is None for result in results) else 0


if __name__ == "__main__":
    sys.exit(main())
