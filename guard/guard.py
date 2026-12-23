"""Guard skeleton (day 01): translate tool calls into standard actions and block everything else.

A tool call is allowed only if the agent's mapping file maps the tool to a standard action in
actions.yaml, and the call's arguments match the mapping exactly. The call's effect (read, change,
send, delete) comes from the standard action. It is never inferred from a tool's name or description.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable

import yaml

GUARD_DIR = Path(__file__).resolve().parent
ACTIONS_FILE = GUARD_DIR / "actions.yaml"

# Day 01 supports only the strictest settings. observe mode and hold come in later days.
SUPPORTED_MODES = ("enforce",)
SUPPORTED_UNMAPPED_DEFAULTS = ("block",)
TOOL_KEYS = {"action", "params"}
ARG_REF = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*)( \(optional\))?$")


class Effect(str, Enum):
    READ = "read"
    CHANGE = "change"
    SEND = "send"
    DELETE = "delete"


class MappingError(ValueError):
    """An actions or mapping file the guard refuses to load."""


@dataclass(frozen=True)
class StandardAction:
    name: str
    effect: Effect
    params: dict[str, str]


@dataclass(frozen=True)
class ArgRef:
    """A reference to one of the tool call's arguments, written $name or $name (optional) in a mapping."""

    name: str
    optional: bool


@dataclass(frozen=True)
class ToolMapping:
    tool: str
    action: StandardAction
    params: dict[str, Any]  # values are ArgRef, a fixed value, or a nested dict of these
    args: dict[str, bool]  # every argument the mapping covers -> optional?


@dataclass(frozen=True)
class AgentMapping:
    agent: str
    mode: str
    unmapped_default: str
    tools: dict[str, ToolMapping]


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    tool: str
    action: str | None = None
    effect: Effect | None = None
    params: dict[str, Any] | None = None


# --- Loading -----------------------------------------------------------------------------------


def load_actions(path: Path = ACTIONS_FILE) -> dict[str, StandardAction]:
    doc = _read_yaml(path)
    specs = doc.get("actions")
    if not isinstance(specs, dict) or not specs:
        raise MappingError(f"{path}: no actions defined")
    actions = {}
    for name, spec in specs.items():
        if not isinstance(spec, dict):
            raise MappingError(f"{path}: action {name!r} must be a mapping")
        actions[name] = StandardAction(name, _parse_effect(name, spec.get("effect")), dict(spec.get("params") or {}))
    return actions


def load_mapping(path: Path, actions: dict[str, StandardAction]) -> AgentMapping:
    doc = _read_yaml(path)
    mode = doc.get("mode")
    if mode not in SUPPORTED_MODES:
        raise MappingError(f"{path}: mode {mode!r} is not supported; only 'enforce' is supported")
    unmapped_default = doc.get("unmapped_default")
    if unmapped_default not in SUPPORTED_UNMAPPED_DEFAULTS:
        raise MappingError(
            f"{path}: unmapped_default {unmapped_default!r} is not supported; only 'block' is supported"
        )
    tools = doc.get("tools")
    if not isinstance(tools, dict):
        raise MappingError(f"{path}: 'tools' must be a mapping of tool name to action")
    return AgentMapping(
        agent=str(doc.get("agent", path.stem)),
        mode=mode,
        unmapped_default=unmapped_default,
        tools={tool: _parse_tool(tool, spec, actions) for tool, spec in tools.items()},
    )


def _read_yaml(path: Path) -> dict:
    doc = yaml.safe_load(Path(path).read_text())
    if not isinstance(doc, dict):
        raise MappingError(f"{path}: expected a YAML mapping at the top level")
    return doc


def _parse_effect(action: str, value: Any) -> Effect:
    if value is None:
        raise MappingError(f"action {action!r} has no effect; label it read, change, send or delete")
    try:
        return Effect(value)
    except ValueError:
        raise MappingError(
            f"action {action!r} has unknown effect {value!r}; use read, change, send or delete"
        ) from None


def _parse_tool(tool: str, spec: Any, actions: dict[str, StandardAction]) -> ToolMapping:
    if not isinstance(spec, dict):
        raise MappingError(f"tool {tool!r}: mapping must be a mapping with 'action' and 'params'")
    if "effect" in spec:
        raise MappingError(f"tool {tool!r}: a mapping cannot set an effect; it comes from the standard action")
    extra = sorted(set(spec) - TOOL_KEYS)
    if extra:
        raise MappingError(f"tool {tool!r}: unknown keys {extra}; allowed keys are {sorted(TOOL_KEYS)}")
    action_name = spec.get("action")
    if action_name not in actions:
        raise MappingError(f"tool {tool!r} maps to unknown action {action_name!r}")
    action = actions[action_name]
    raw_params = spec.get("params") or {}
    if not isinstance(raw_params, dict):
        raise MappingError(f"tool {tool!r}: 'params' must be a mapping")
    unknown = sorted(set(raw_params) - set(action.params))
    if unknown:
        raise MappingError(f"tool {tool!r}: {action.name} has no parameters {unknown}")
    missing = sorted(set(action.params) - set(raw_params))
    if missing:
        raise MappingError(f"tool {tool!r}: {action.name} parameters {missing} are not filled; every parameter is required")
    params = {key: _parse_value(value) for key, value in raw_params.items()}
    optional = sorted(key for key, value in params.items() if isinstance(value, ArgRef) and value.optional)
    if optional:
        raise MappingError(
            f"tool {tool!r}: {action.name} parameters {optional} are filled by optional arguments; "
            "a call could leave them out"
        )
    return ToolMapping(tool, action, params, _collect_args(tool, params))


def _parse_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _parse_value(inner) for key, inner in value.items()}
    if isinstance(value, str) and value.startswith("$"):
        match = ARG_REF.match(value)
        if not match:
            raise MappingError(f"bad argument reference {value!r}; write $name or $name (optional)")
        return ArgRef(match.group(1), optional=match.group(2) is not None)
    return value


def _collect_args(tool: str, params: dict[str, Any]) -> dict[str, bool]:
    args: dict[str, bool] = {}
    for ref in _arg_refs(params):
        if args.get(ref.name, ref.optional) != ref.optional:
            raise MappingError(f"tool {tool!r}: argument {ref.name!r} is marked both optional and required")
        args[ref.name] = ref.optional
    return args


def _arg_refs(value: Any) -> list[ArgRef]:
    if isinstance(value, ArgRef):
        return [value]
    if isinstance(value, dict):
        return [ref for inner in value.values() for ref in _arg_refs(inner)]
    return []


# --- Checking ----------------------------------------------------------------------------------


def check(mapping: AgentMapping, tool: str, args: dict[str, Any]) -> Decision:
    tool_mapping = mapping.tools.get(tool)
    if tool_mapping is None:
        return Decision(False, f"tool {tool!r} is not in the {mapping.agent} mapping; unmapped tools are blocked", tool)
    action, effect = tool_mapping.action.name, tool_mapping.action.effect
    if not isinstance(args, dict):
        return Decision(False, f"tool {tool!r}: arguments must be a mapping", tool, action, effect)
    uncovered = sorted(set(args) - set(tool_mapping.args))
    if uncovered:
        reason = f"tool {tool!r} sent arguments the mapping does not cover: {', '.join(uncovered)}"
        return Decision(False, reason, tool, action, effect)
    missing = sorted(name for name, optional in tool_mapping.args.items() if not optional and name not in args)
    if missing:
        reason = f"tool {tool!r} is missing required arguments: {', '.join(missing)}"
        return Decision(False, reason, tool, action, effect)
    params = _fill(tool_mapping.params, args)
    return Decision(True, f"tool {tool!r} maps to {action} ({effect.value})", tool, action, effect, params)


def _fill(template: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    filled = {}
    for key, value in template.items():
        if isinstance(value, ArgRef):
            if value.name in args:
                filled[key] = args[value.name]
        elif isinstance(value, dict):
            filled[key] = _fill(value, args)
        else:
            filled[key] = value
    return filled


def guarded_call(
    mapping: AgentMapping, tool: str, args: dict[str, Any], tool_fn: Callable[..., Any]
) -> tuple[Decision, Any]:
    """Check the call, then run tool_fn(**args) only if it is allowed. A blocked call returns (decision, None)."""
    decision = check(mapping, tool, args)
    if not decision.allowed:
        return decision, None
    return decision, tool_fn(**args)
