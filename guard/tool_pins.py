"""Hide a tool that the tool server now describes differently from what was reviewed.

A pin is the SHA-256 of the tool's name, description and input schema, written under `pin:` in the mapping. Those three
are what an agent is given from the tool server.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

CHANGED = "the tool differs from what was reviewed, so it is hidden"
TWICE = "the tool server lists this tool name more than once, so it is hidden"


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
