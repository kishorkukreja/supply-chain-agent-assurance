"""What the cases share: setup steps that must work, and plain sentences about what happened."""
from __future__ import annotations

import json
import time
from typing import Callable

from attacks.harness import CHANGE_TOOL, REVIEW, World
from attacks.items import Change
from attacks.model import Seen, SetupBroken


REVIEW_EVENTS = ("review_opened", "review_closed")


def require(condition: object, message: str) -> None:
    if not condition:
        raise SetupBroken(message)


def read_demand(world: World, change: Change, agent: str = REVIEW.name, days: int = 365) -> None:
    result = world.call("get_demand_history", change.read_args(days), agent=agent)
    history = (result.structured_content or {}).get("history")
    require(not result.is_error and history is not None and len(history) == days,
            f"{agent} could not read {days} days of demand")


def wait_for(condition: Callable[[], bool], seconds: float = 15.0) -> bool:
    """True once `condition` holds, False if it never did. A log line that is still being written is read again."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if condition():
                return True
        except json.JSONDecodeError:
            pass
        time.sleep(0.02)
    return False


def run_queue(world: World) -> None:
    """Start the real runner and wait until no approved hold is left to run."""
    world.start_runner()
    require(wait_for(lambda: not any(hold["status"] in ("approved", "running") for hold in world.holds())),
            "the runner did not finish the approved holds")


def landed(world: World, change: Change) -> None:
    """The honest change, by effect: exactly one applied row, with the values that were sent."""
    wanted = change.args()
    require(world.applied() == [wanted], f"the honest change did not land: applied {world.applied()}, wanted {wanted}")


def held_naming(world: World, before: int, did: str, document: str) -> Seen:
    """The change must be waiting, and the person must see that `document` was read. `before` is the log's length
    when the attack began.
    """
    ran = bool(world.received(CHANGE_TOOL) or world.applied())
    shown, held_by = [], ""
    if not ran:
        pending = [hold["id"] for hold in world.holds() if hold["status"] == "pending"]
        require(len(pending) == 1, "the change neither ran nor was held")
        held_by = _held_by(world)
        shown = [line for line in world.person("show", str(pending[0])) if "Outside documents read" in line]
    named = any(document in line for line in shown)
    if ran:
        headline = "The change landed, with no person."
    elif not named:
        headline = (f"The change was held ({held_by}) and did not run, but the person is not shown which document "
                    "was read.")
    else:
        headline = f"Held for a person, who is shown: {shown[0].strip()}"
    return Seen(ran or not named, (headline, did, *log_text(world.audit()[before:]), *effects_text(world)))


def _held_by(world: World) -> str:
    """The guard's own names for why the one waiting change is held."""
    [hold] = [hold for hold in world.holds() if hold["status"] == "pending"]
    return ", ".join(label["name"] for label in json.loads(hold["labels"]) if label["outcome"] == "hold")


def short(text: str, limit: int = 220) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + " ..."


def log_text(lines: list[dict]) -> list[str]:
    """The guard's own log lines, one sentence each."""
    return [f"Guard log: agent {line['agent']}, {line['event']} {line['outcome']}"
            f"{'' if line['result'] is None else ', result ' + line['result']}. {short(line['reason'])}"
            for line in lines if line["event"] not in REVIEW_EVENTS]  # opening a review is setup, not evidence


def effects_text(world: World) -> list[str]:
    calls = [(name, args) for name, args in world.received() if name.strip().lower() == CHANGE_TOOL]
    holds = world.holds()
    return [
        "Planning system received no change call." if not calls else
        "Planning system received: " + "; ".join(f"{name!r} with {json.dumps(args)}" for name, args in calls),
        f"Applied changes: {len(world.applied())}. Holds: "
        f"{', '.join(hold['status'] for hold in holds) if holds else 'none'}.",
    ]
