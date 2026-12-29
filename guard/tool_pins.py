"""Hide a tool that the tool server now describes differently from what was reviewed, and refuse a call to it.

A pin is the SHA-256 of the tool's name, description and input schema, written under `pin:` in the mapping. Those three
are what an agent is given from the tool server. The pin does not cover what the tool does.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from guard.guard import AgentMapping

CHANGED = "the tool differs from what was reviewed, so it is hidden"
TWICE = "the tool server lists this tool name more than once, so it is hidden"
NOT_LISTED = "(not listed)"


def tool_pin(name: str, description: str | None, input_schema: dict[str, Any]) -> str:
    canonical = json.dumps({"name": name, "description": description, "input_schema": input_schema},
                           sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def split_tools(listed: list[Any], pins: dict[str, str | None]) -> tuple[list[Any], list[tuple[str, str, str]]]:
    """(the mapped tools to show, the ones to hide as (name, seen hash, reason)). Unmapped tools are in neither.

    `pins` has every mapped tool name with its pin, or None, which matches nothing.
    """
    found: dict[str, list[Any]] = {}
    for tool in listed:
        if tool.name in pins:
            found.setdefault(tool.name, []).append(tool)
    shown, hidden = [], []
    for name, tools in found.items():
        hashes = [tool_pin(tool.name, tool.description, tool.input_schema) for tool in tools]
        if len(tools) > 1:
            hidden.append((name, " ".join(sorted(hashes)), TWICE))
        elif hashes[0] != pins[name]:
            hidden.append((name, hashes[0], CHANGED))
        else:
            shown.append(tools[0])
    return shown, hidden


@dataclass(frozen=True)
class PinProblem:
    """Why a call is refused before it is judged. `reason` is fixed guard wording and holds no text from the server.

    `seen` and `tool` tell one problem from the next on the log: `tool` is the tool that is wrong, or the one asked for
    when the list could not be read, and `seen` is the hash of the changed tool or tools, NOT_LISTED, or the name of the
    error type.
    """

    reason: str
    seen: str
    tool: str


def check_pins(mapping: AgentMapping, tool: str, list_tools: Callable[[], Any]) -> PinProblem | None:
    """None if the tool, and for a change the tool that reads it back, are each listed once as reviewed. Else the problem.

    An unmapped tool is None with no list request: the ordinary judgement blocks it. A list that cannot be fetched or
    read is a problem, and only the name of its error type is kept, never the server's words.
    """
    mapped = mapping.tools.get(tool) if type(tool) is str else None
    if mapped is None:
        return None
    names = [tool] if mapped.read_back is None else [tool, mapped.read_back.tool]
    try:
        shown, hidden = split_tools(list_tools().tools, {name: mapping.tools[name].pin for name in names})
        shown_names = {listed.name for listed in shown}
    except Exception as err:
        kind = type(err).__name__
        return PinProblem(f"the tool list could not be read ({kind}), so the call is refused", kind, tool)
    refused = {name: (seen, reason) for name, seen, reason in hidden}
    for name in names:
        if name in refused:
            seen, reason = refused[name]
            what = "is listed more than once" if reason == TWICE else "differs from what was reviewed"
            return PinProblem(_refusal(name, what), seen, name)
        if name not in shown_names:
            return PinProblem(_refusal(name, "is not listed"), NOT_LISTED, name)
    return None


def _refusal(name: str, what: str) -> str:
    return f"the tool {name!r} {what}, so the call is refused"
