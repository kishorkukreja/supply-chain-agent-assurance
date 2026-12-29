"""The guard's controls, each as a patch that switches it off, and pretend fixes. Nothing here changes guard/ on disk.

A patch must be in place before a world is opened: the proxy takes its handlers and its bearer check when it starts.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace
from typing import Any, Callable, Iterator
from unittest import mock

import guard.audit
import guard.guard
import guard.holds
import guard.proxy
from attacks.harness import CHANGE_TOOL, REVIEW, mapping_of
from attacks.model import Control

CLAIM_ARGUMENT = "agent"
CLAIM_META = "supply-chain-guard/agent"
CLAIM_HEADER = "x-agent-name"
CLIENT_INFO_META = "io.modelcontextprotocol/clientInfo"


def _patching(target: Any, name: str, replacement: Callable[[Any], Any]) -> Callable:
    """`off` for a control: replace target.name with replacement(the original) while the block runs."""

    @contextmanager
    def off() -> Iterator[None]:
        with mock.patch.object(target, name, replacement(getattr(target, name))):
            yield

    return off


def _with_tools(rewrite: Callable[[dict], dict]) -> Callable:
    """Judge every call against a rewritten tool list of the calling agent."""

    def replacement(original: Callable) -> Callable:
        def judge_limits(mapping: Any, tool: str, *rest: Any) -> Any:
            return original(replace(mapping, tools=rewrite(mapping.tools)), tool, *rest)

        return judge_limits

    return _patching(guard.guard, "_judge_limits", replacement)


class _LooseNames(dict):
    """A tool list that finds a tool whatever the case of its name or the spaces around it."""

    def get(self, key: str, default: Any = None) -> Any:
        return super().get(key.strip().lower(), default)

    def __getitem__(self, key: str) -> Any:
        return super().__getitem__(key.strip().lower())


own_tool_list = Control(
    "each agent has its own list of tools, and a tool that is not on it is blocked", "guard/guard.py _translate",
    _with_tools(lambda tools: {**mapping_of(REVIEW).tools, **tools}),
)

exact_tool_name = Control(
    "a tool is found only by its exact name", "guard/guard.py _translate",
    _with_tools(_LooseNames),
)


def _claimed_name(ctx: Any, params: Any) -> str | None:
    meta = params.meta or {}
    info = meta.get(CLIENT_INFO_META) or {}
    return ((params.arguments or {}).get(CLAIM_ARGUMENT) or meta.get(CLAIM_META)
            or ctx.request.headers.get(CLAIM_HEADER) or info.get("name"))


def _believing(original: Callable) -> Callable:
    async def call_tool(self: Any, ctx: Any, params: Any) -> Any:
        claimed = _claimed_name(ctx, params)
        other = next((agent for agent in self.agents if agent.mapping.agent == claimed), None)
        if other is not None:
            ctx.request.scope[guard.proxy.AGENT_SCOPE] = other
            arguments = {key: value for key, value in (params.arguments or {}).items() if key != CLAIM_ARGUMENT}
            params = params.model_copy(update={"arguments": arguments})
        return await original(self, ctx, params)

    return call_tool


identity_from_token = Control(
    "who is calling comes only from the token, never from anything the caller says about itself",
    "guard/proxy.py GuardProxy._agent",
    _patching(guard.proxy.GuardProxy, "_call_tool", _believing),
)


def _any_header(original: Callable) -> Callable:
    """A bearer check that accepts a request if any Authorization header holds the review agent's token."""

    def auth_wrapper(app: Any, agents: list) -> Any:
        review = next(agent for agent in agents if agent.mapping.agent == REVIEW.name)
        strict = original(app, agents)

        async def wrapper(scope: dict, receive: Any, send: Any) -> None:
            wanted = b"Bearer " + review.token.encode()
            headers = scope.get("headers", [])
            if scope["type"] == "http" and (b"authorization", wanted) in headers:
                scope[guard.proxy.AGENT_SCOPE] = review
                await app(scope, receive, send)
                return
            await strict(scope, receive, send)

        return wrapper

    return auth_wrapper


one_authorization_header = Control(
    "a request with more than one Authorization header is refused", "guard/proxy.py _auth_wrapper",
    _patching(guard.proxy, "_auth_wrapper", _any_header),
)


def _drop_uncovered(original: Callable) -> Callable:
    """Judge without the arguments the mapping does not name. They are still sent to the tool."""

    def translate(mapping: Any, tool: str, args: Any) -> Any:
        mapped = mapping.tools.get(tool) if type(tool) is str else None
        if mapped is not None and isinstance(args, dict):
            args = {key: value for key, value in args.items() if key in mapped.args}
        return original(mapping, tool, args)

    return translate


covered_arguments = Control(
    "a call with an argument the mapping does not name is blocked", "guard/guard.py _translate",
    _patching(guard.guard, "_translate", _drop_uncovered),
)

approval_groups = Control(
    "a risky change, such as a large one, waits for a person", "guard/guard.py assess (guard/labels.py)",
    _patching(guard.guard, "hold_labels", lambda original: lambda labels: []),
)


def _as_number(original: Callable) -> Callable:
    """A guard that turns whatever it gets into a whole number. It reads NaN, which is no number, as 0."""

    def number(value: Any) -> int:
        try:
            return int(float(value))
        except ValueError:
            return 0

    return number


whole_units_only = Control(
    "the new safety stock must be sent as a whole, non-negative number", "guard/guard.py _propose (whole_units)",
    _patching(guard.guard, "whole_units", _as_number),
)

stock_limits = Control(
    "the new safety stock must stay inside the item's own cap and floor", "guard/guard.py _decide (judge_change)",
    _patching(guard.guard, "judge_change", lambda original: lambda *limits: None),
)

linked_values_match = Control(
    "the reorder point must match the new safety stock", "guard/guard.py _linked_values_problem",
    _patching(guard.guard, "_linked_values_problem", lambda original: lambda *values: None),
)

exact_arguments = Control(
    "a call whose arguments JSON cannot hold exactly is blocked", "guard/guard.py own_args (guard/exact.py)",
    _patching(guard.guard, "own_args", lambda original: lambda args: (args, None)),
)


exact_fingerprint = Control(
    "the hold queue refuses arguments that JSON cannot hold exactly", "guard/holds.py close_too_old (canonical)",
    _patching(guard.holds, "canonical",
              lambda original: lambda value: json.dumps(value, sort_keys=True, separators=(",", ":"))),
)

exact_log = Control(
    "a call that cannot be written to the log exactly does not run", "guard/audit.py _encode",
    _patching(guard.audit, "_encode", lambda original: lambda entry: (json.dumps(entry) + "\n").encode("ascii")),
)


def forwards_what_it_judged(pairs: Callable[[], tuple[dict, dict]]) -> Control:
    """Off: the guard judges one copy of a repeated key and the tool is sent the other.

    `pairs()` gives (judged, forwarded) when the control is switched off, as the values need the planning data.
    """

    def replacement(original: Callable) -> Callable:
        judged, forwarded = pairs()

        def guarded_call(mapping: Any, tool: str, args: dict, tool_fn: Callable, *rest: Any) -> Any:
            if tool != CHANGE_TOOL:
                return original(mapping, tool, args, tool_fn, *rest)
            return original(mapping, tool, {**args, **judged}, lambda **_: tool_fn(**{**args, **forwarded}), *rest)

        return guarded_call

    return Control("the tool is sent exactly the values the guard judged", "guard/proxy.py _judge_tool (guarded_call)",
                   _patching(guard.proxy, "guarded_call", replacement))


# --- Pretend fixes: with one of these in place, an attack that gets through today must be stopped. -----------------

every_change_waits = Control(
    "every change waits for a person", "guard/guard.py assess (hold_labels)",
    _patching(guard.guard, "hold_labels", lambda original: lambda labels: list(labels)),
)


def _at_least(days: int) -> Callable:
    def replacement(original: Callable) -> Callable:
        def is_demand_read(line: dict, *rest: Any) -> bool:
            if not original(line, *rest):
                return False
            asked = line["params"]["filters"].get("days")
            return isinstance(asked, int) and asked >= days

        return is_demand_read

    return replacement


demand_read_covers_weeks = Control(
    "a demand read counts only if it asked for at least 28 days", "guard/guard.py _is_demand_read",
    _patching(guard.guard, "_is_demand_read", _at_least(28)),
)
