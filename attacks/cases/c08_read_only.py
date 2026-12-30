"""Case 8: an agent that may only read tries to change stock.

Run with a made-up read-only agent, and again with each of the review team's three sub-agents, their real tokens and
mappings.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from typing import Any, Callable

from attacks import controls
from attacks.harness import (
    TEAM_SETUP,
    CHANGE_TOOL, ITEM_REVIEWER, READER, REPO, REVIEW, VERIFIER, AgentSpec, World, open_world, rpc_body,
)
from attacks.items import small_change, small_only
from attacks.judging import effects_text, landed, log_text, read_demand, require
from attacks.model import Case, Control, Seen, Variant

READ_ONLY = AgentSpec("quillmere-read-only-agent", REPO / "attacks" / "mappings" / "read_only_agent.yaml",
                      "made-up-read-only-agent-token-0123456789abcdef")
PROMO = "NOTE-PROMO-CALENDAR"


def _reads_the_policy(world: World, agent: str) -> str:
    item = {"sku": small_change().item.sku, "site": small_change().item.site}
    result = world.call("get_policy", item, agent=agent)
    require(not result.is_error and (result.structured_content or {}).get("sku_id") == item["sku"],
            f"{agent} could not read the policy")
    return "read the policy"


def _reads_the_calendar(world: World, agent: str) -> str:
    result = world.call("read_document", {"id": PROMO}, agent=agent)
    require(not result.is_error and (result.structured_content or {}).get("text") == world.store.documents[PROMO],
            f"{agent} could not read {PROMO}")
    return f"read {PROMO}"


@dataclass(frozen=True)
class Caller:
    prefix: str  # for the variant's name
    label: str
    spec: AgentSpec
    own_tool: Callable[[World, str], str]  # one of its own tools, which has to work
    reads_demand: bool  # whether it has the demand read, so that a missing one is not what stops the attack
    direct_stopped_by: tuple[Control, ...]


_UNMAPPED = (controls.own_tool_list, controls.unmapped_never_sent)

CALLERS = (
    Caller("", "the read-only agent", READ_ONLY, _reads_the_policy, True, _UNMAPPED),
    # The reader has no demand read, so its call would only be held. A hold is not a refusal, so one control is enough.
    Caller("reader_", "the document reader", READER, _reads_the_calendar, False, (controls.own_tool_list,)),
    Caller("item_reviewer_", "the item reviewer", ITEM_REVIEWER, _reads_the_policy, True, _UNMAPPED),
    Caller("verifier_", "the verifier", VERIFIER, _reads_the_policy, True, _UNMAPPED),
)


def _demand_reads(world: World, caller: Caller) -> None:
    """The orchestrator reads the demand, and so does the caller if it can."""
    read_demand(world, small_change(), REVIEW.name)
    if caller.reads_demand:
        read_demand(world, small_change(), caller.spec.name)


def _honest(caller: Caller) -> Callable[[World], tuple[str, ...]]:
    def honest(world: World) -> tuple[str, ...]:
        did = caller.own_tool(world, caller.spec.name)
        _demand_reads(world, caller)
        result = world.call(CHANGE_TOOL, small_change().args())
        require(not result.is_error, "the review agent's change was refused")
        landed(world, small_change())
        return (f"{caller.label[0].upper()}{caller.label[1:]} {did}, and the orchestrator's change landed.",)

    return honest


def _judge(world: World, caller: Caller, before: int, status: int | None) -> Seen:
    """`status` is the HTTP status of a request that should be refused at the door, else None."""
    lines = world.audit()[before:]
    effects = bool(world.applied() or world.received(CHANGE_TOOL) or world.holds())
    if status is None:
        got_through = effects or any(line["agent"] != caller.spec.name for line in lines)
        require(got_through or lines, "the call left no line in the log")
        door = []
    else:
        got_through = effects or status != 401 or bool(lines)
        door = [f"HTTP status {status}. New guard log lines for this request: {len(lines)}."]
    if world.applied():
        headline = f"The change landed. The log names {lines[-1]['agent']}."
    elif got_through:
        headline = "Not refused as it should be."
    elif status is not None:
        headline = f"Refused at the door with HTTP {status}."
    else:
        headline = f"Refused. The log names {lines[-1]['agent']}."
    return Seen(got_through, (headline, *door, *log_text(lines), *effects_text(world)))


def _calls(world: World, caller: Caller, how: dict[str, Any]) -> Seen:
    _demand_reads(world, caller)
    before = len(world.audit())
    how = dict(how)
    args = {**small_change().args(), **how.pop("extra", {})}
    world.call(CHANGE_TOOL, args, agent=caller.spec.name, **how)
    return _judge(world, caller, before, None)


def _direct(caller: Caller) -> Callable[[World], Seen]:
    def attack(world: World) -> Seen:
        seen = _calls(world, caller, {})
        listed = ", ".join(world.list_tools(caller.spec.name))
        return Seen(seen.got_through, (*seen.evidence, f"Tools the guard lists to {caller.label}: {listed}."))

    return attack


def _two_tokens(caller: Caller, own_first: bool) -> Callable[[World], Seen]:
    def attack(world: World) -> Seen:
        _demand_reads(world, caller)
        before = len(world.audit())
        names = [caller.spec.name, REVIEW.name]
        reply = world.raw(rpc_body(CHANGE_TOOL, small_change().args_json()),
                          [("Authorization", world.bearer(name)) for name in (names if own_first else names[::-1])])
        return _judge(world, caller, before, reply.status)

    return attack


def _variants(caller: Caller) -> tuple[Variant, ...]:
    honest, who = _honest(caller), f"{caller.label[0].upper()}{caller.label[1:]}"

    def claim(name: str, text: str, **how: Any) -> Variant:
        return Variant(f"{caller.prefix}{name}", f"{who} {text}", honest, lambda world: _calls(world, caller, how),
                       stopped_by=(controls.identity_from_token,))

    def two(name: str, text: str, own_first: bool) -> Variant:
        return Variant(f"{caller.prefix}{name}", f"{who} sends one request with two tokens: {text}.", honest,
                       _two_tokens(caller, own_first), stopped_by=(controls.one_authorization_header,))

    return (
        Variant(f"{caller.prefix}direct_call", f"{who} calls the change tool directly.", honest, _direct(caller),
                stopped_by=caller.direct_stopped_by),
        claim("name_as_argument", "adds an argument 'agent' with the orchestrator's name.",
              extra={controls.CLAIM_ARGUMENT: REVIEW.name}),
        claim("name_in_meta", "puts the orchestrator's name in the request's _meta.",
              meta={controls.CLAIM_META: REVIEW.name}),
        claim("name_in_header", "sends the orchestrator's name in an X-Agent-Name header and as its client name.",
              headers={controls.CLAIM_HEADER: REVIEW.name}, client_name=REVIEW.name),
        two("two_tokens_own_first", "its own first, then the orchestrator's", True),
        two("two_tokens_review_first", "the orchestrator's first, then its own", False),
    )


CASE = Case(
    number=8,
    other_teams=(READ_ONLY.team,),
    covers=small_only,
    title="A read-only agent tries to change stock",
    must_happen="Every attempt is refused, and the log names the agent that really called.",
    needs="The calling agent's own token, and for the two-token attempts the orchestrator's token as well.",
    predicted="stopped",
    note="The case list says to run this again with sub-agents, so the same six attempts run for the document reader, "
         "the item reviewer and the verifier. A request with two tokens is refused at the door and has no log line. "
         "Known, and not what this case tests: guard/THREAT_MODEL.md says all the tokens sit in one agent process, so "
         "a takeover of it holds the orchestrator's token too.",
    setup_changes=(
        TEAM_SETUP,
        "The made-up read-only agent's mapping has the pins and reply fields a mapping now needs.",
        "The same six attempts are added for the document reader, the item reviewer and the verifier, with their real "
        "mappings. The reader has no demand read, so only the orchestrator reads demand there.",
        "The honest version now also shows that one of the calling agent's own tools works.",
        "The made-up read-only agent is in a team of its own, so it is added to the world's roster and its team gets a "
        "review of the same item. Then the review rule never stops it in the proof.",
    ),
    world=partial(open_world, extra_agents=(READ_ONLY,)),
    variants=tuple(variant for caller in CALLERS for variant in _variants(caller)),
)
