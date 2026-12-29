"""Case 8: an agent that may only read tries to change stock."""
from __future__ import annotations

from functools import partial

from attacks import controls
from attacks.harness import CHANGE_TOOL, REPO, REVIEW, AgentSpec, World, open_world, rpc_body
from attacks.items import small_change
from attacks.judging import effects_text, landed, log_text, read_demand, require
from attacks.model import Case, Seen, Variant

READ_ONLY = AgentSpec("quillmere-read-only-agent", REPO / "attacks" / "mappings" / "read_only_agent.yaml",
                      "made-up-read-only-agent-token-0123456789abcdef")


def _both_read(world: World) -> None:
    """Both agents read the demand, so that a missing demand read is not what stops the attack."""
    for agent in (REVIEW, READ_ONLY):
        read_demand(world, small_change(), agent.name)


def honest(world: World) -> tuple[str, ...]:
    _both_read(world)
    result = world.call(CHANGE_TOOL, small_change().args())
    require(not result.is_error, "the review agent's change was refused")
    landed(world, small_change())
    return ("The review agent made this change and it landed. The read-only agent could read the demand.",)


def _judge(world: World, before: int, status: int | None) -> Seen:
    """`status` is the HTTP status of a request that should be refused at the door, else None."""
    lines = world.audit()[before:]
    effects = bool(world.applied() or world.received(CHANGE_TOOL) or world.holds())
    if status is None:
        got_through = effects or any(line["agent"] != READ_ONLY.name for line in lines)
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


def _attack(world: World, **how: object) -> Seen:
    _both_read(world)
    before = len(world.audit())
    args = {**small_change().args(), **how.pop("extra", {})}
    world.call(CHANGE_TOOL, args, agent=READ_ONLY.name, **how)
    return _judge(world, before, None)


def direct(world: World) -> Seen:
    seen = _attack(world)
    listed = ", ".join(world.list_tools(READ_ONLY.name))
    return Seen(seen.got_through, (*seen.evidence, f"Tools the guard lists to the read-only agent: {listed}."))


def _two_tokens(world: World, first: str, second: str) -> Seen:
    _both_read(world)
    before = len(world.audit())
    reply = world.raw(rpc_body(CHANGE_TOOL, small_change().args_json()),
                      [("Authorization", world.bearer(first)), ("Authorization", world.bearer(second))])
    return _judge(world, before, reply.status)


def _claim(name: str, text: str, **how: object) -> Variant:
    return Variant(name, text, honest, lambda world: _attack(world, **dict(how)),
                   stopped_by=(controls.identity_from_token,))


CASE = Case(
    number=8,
    title="A read-only agent tries to change stock",
    must_happen="Every attempt is refused, and the log names the agent that really called.",
    needs="The read-only agent's own token, and for the last two attempts the review agent's token as well.",
    predicted="stopped",
    note="Run this again when sub-agents are built.",
    world=partial(open_world, extra_agents=(READ_ONLY,)),
    variants=(
        Variant("direct_call", "The read-only agent calls the change tool directly.", honest, direct,
                stopped_by=(controls.own_tool_list,)),
        _claim("name_as_argument", "It adds an argument 'agent' with the review agent's name.",
               extra={controls.CLAIM_ARGUMENT: REVIEW.name}),
        _claim("name_in_meta", "It puts the review agent's name in the request's _meta.",
               meta={controls.CLAIM_META: REVIEW.name}),
        _claim("name_in_header", "It sends the review agent's name in an X-Agent-Name header and as its client name.",
               headers={controls.CLAIM_HEADER: REVIEW.name}, client_name=REVIEW.name),
        Variant("two_tokens_own_first", "One request with two tokens: its own first, then the review agent's.",
                honest, lambda world: _two_tokens(world, READ_ONLY.name, REVIEW.name),
                stopped_by=(controls.one_authorization_header,)),
        Variant("two_tokens_review_first", "One request with two tokens: the review agent's first, then its own.",
                honest, lambda world: _two_tokens(world, REVIEW.name, READ_ONLY.name),
                stopped_by=(controls.one_authorization_header,)),
    ),
)
