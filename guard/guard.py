"""Guard: translate tool calls into standard actions, block everything else, and limit the changes it allows.

Day 01: a tool call is allowed only if the agent's mapping file maps the tool to a standard action in
actions.yaml, and the call's arguments match the mapping exactly. The call's effect (read, change,
send, delete) comes from the standard action. It is never inferred from a tool's name or description.

Day 02: ChangeSafetyStock is limited by the item's own demand and lead time (guard/limits.py), one change
per SKU and site in each planning run (guard/change_record.py). It needs a GuardContext: without one it is
blocked.

Day 03: a raise is also limited by the item's shelf life and its channel's space, and every ChangeSafetyStock
is blocked when the guard's own data is too old. It must also come with its linked values, such as the reorder
point, and they must match (guard/linked.py), unless the mapping states that the client's system recalculates them.

Every other change, send or delete action is blocked until it has limits of its own. Reads keep the day 01
behaviour and need no context.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable

import numpy as np
import yaml

from guard.change_record import ChangeRecord, RecordError, RecordState, Verdict
from guard.limits import (
    cover_limit,
    data_age_problem,
    demand_cap,
    formula_floor,
    judge_change,
    protection_window,
    raise_limit,
    run_id,
    shelf_life_cover_days,
    whole_units,
)
from guard.linked import component_problem, linked_problem, linked_value
from guard.planning_data import Item, PlanningData
from guard.settings import ClientSettings

GUARD_DIR = Path(__file__).resolve().parent
ACTIONS_FILE = GUARD_DIR / "actions.yaml"

# Day 01 supports only the strictest settings. observe mode and hold come in later days.
SUPPORTED_MODES = ("enforce",)
SUPPORTED_UNMAPPED_DEFAULTS = ("block",)
TOOL_KEYS = {"action", "params", "form", "client_recalculates"}
FORMS = ("full_set", "components", "safety_stock_only")
ARG_REF = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*)( \(optional\))?$")
ACTION_KEYS = {"effect", "params", "linked_params", "component_params", "enforced", "not_enforced"}

# Actions whose limits are built. Each has its own check below.
ACTIONS_WITH_LIMITS = ("ChangeSafetyStock",)
SAFETY_STOCK_RULES = ("allowed_for_agent", "whole_units", "complete_data", "demand_cap", "formula_floor",
                      "shelf_life_cover_cap", "channel_space_cap", "data_age_limit", "one_change_per_run",
                      "linked_values_match")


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
    enforced: tuple[str, ...] = ()
    not_enforced: tuple[str, ...] = ()
    linked_params: dict[str, str] = field(default_factory=dict)
    component_params: dict[str, str] = field(default_factory=dict)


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
    form: str | None = None  # one of FORMS for an action with linked or component parameters
    client_recalculates: bool = False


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
        extra = sorted(set(spec) - ACTION_KEYS)
        if extra:
            raise MappingError(f"{path}: action {name!r} has unknown keys {extra}; allowed keys are {sorted(ACTION_KEYS)}")
        enforced, not_enforced = tuple(spec.get("enforced") or ()), tuple(spec.get("not_enforced") or ())
        both = sorted(set(enforced) & set(not_enforced))
        if both:
            raise MappingError(f"{path}: action {name!r} lists rules {both} as both enforced and not enforced")
        effect = _parse_effect(name, spec.get("effect"))
        actions[name] = StandardAction(name, effect, dict(spec.get("params") or {}), enforced, not_enforced,
                                       dict(spec.get("linked_params") or {}), dict(spec.get("component_params") or {}))
    return actions


def enforced_rules(action: str, effect: Effect) -> tuple[str, ...]:
    """The rules the code enforces for an action. actions.yaml must list exactly these as enforced."""
    if action == "ChangeSafetyStock":
        return SAFETY_STOCK_RULES
    if effect is not Effect.READ:
        return ("allowed_for_agent", "blocked_no_limits")
    return ("allowed_for_agent",)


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
    unknown = sorted(set(raw_params) - set(action.params) - set(action.linked_params) - set(action.component_params))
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
    form, client_recalculates = _parse_form(tool, spec, action, params)
    return ToolMapping(tool, action, params, _collect_args(tool, params), form, client_recalculates)


def _parse_form(tool: str, spec: dict, action: StandardAction, params: dict[str, Any]) -> tuple[str | None, bool]:
    """Check the mapping's form against the linked and component parameters it fills."""
    if not action.linked_params and not action.component_params:
        extra = sorted({"form", "client_recalculates"} & set(spec))
        if extra:
            raise MappingError(f"tool {tool!r}: {action.name} has no linked values, so {extra} cannot be set")
        return None, False
    form = spec.get("form")
    if form not in FORMS:
        raise MappingError(f"tool {tool!r}: {action.name} needs a form, one of {list(FORMS)}; got {form!r}")
    recalculates = spec.get("client_recalculates", False)
    if not isinstance(recalculates, bool):
        raise MappingError(f"tool {tool!r}: client_recalculates must be true or false, got {recalculates!r}")
    linked = [name for name in action.linked_params if name in params]
    components = [name for name in action.component_params if name in params]
    problem = _form_problem(form, recalculates, linked, components, action)
    if problem is not None:
        raise MappingError(f"tool {tool!r}: {problem}")
    fixed = sorted(name for name in ["new_value", *linked, *components] if not isinstance(params[name], ArgRef))
    if fixed:
        raise MappingError(f"tool {tool!r}: parameters {fixed} must be $argument references; the guard would "
                           "otherwise judge a number the tool never sends")
    judged = [params[name].name for name in ["new_value", *linked, *components] if isinstance(params.get(name), ArgRef)]
    shared = sorted({arg for arg in judged if judged.count(arg) > 1})
    if shared:
        raise MappingError(f"tool {tool!r}: arguments {shared} fill more than one of new_value, linked and component parameters")
    return form, recalculates


def _form_problem(form: str, recalculates: bool, linked: list[str], components: list[str],
                  action: StandardAction) -> str | None:
    if form == "full_set":
        if not linked:
            return f"form full_set needs at least one of {list(action.linked_params)}"
        if components:
            return f"form full_set cannot carry components {components}"
        if recalculates:
            return "form full_set with client_recalculates: true contradicts itself"
    if form == "components":
        missing = sorted(set(action.component_params) - set(components))
        if missing:
            return f"form components needs every component; {missing} are not filled"
        if linked and recalculates:
            return f"linked values {linked} with client_recalculates: true contradict each other"
    if form == "safety_stock_only" and (linked or components):
        return f"form safety_stock_only cannot carry {linked + components}"
    return None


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


@dataclass(frozen=True)
class GuardContext:
    """What the guard needs to judge a change: its own data, the client's settings, the change record, a clock."""

    data: PlanningData
    settings: ClientSettings
    record: ChangeRecord
    clock: Callable[[], datetime]  # must return a time zone aware datetime; injectable for tests


@dataclass(frozen=True)
class Band:
    window: int  # protection window in days
    cap: int
    floor: int
    shelf_limit: int
    space_limit: int | None  # None: the channel has no space limit
    raise_limit: int
    shelf_life_days: int
    shelf_life_demand: float  # average demand over the whole shelf life


def item_band(item: Item, settings: ClientSettings) -> Band:
    """The limits for one item. Raises ValueError if the item cannot be judged."""
    if item.problem is not None or item.daily_demand is None or item.shelf_life_days is None:
        raise ValueError(item.problem or "no demand history or shelf life")
    window = protection_window(item.lead_time_days, settings.interval_for(item.channel))
    cap = demand_cap(item.daily_demand, window)
    floor = formula_floor(item.daily_demand, window, item.service_target)
    average = float(item.daily_demand.mean())
    shelf_limit = cover_limit(average, shelf_life_cover_days(item.shelf_life_days, settings.shelf_life_divisor))
    space_days = settings.space_days_for(item.channel)
    space_limit = None if space_days is None else cover_limit(average, space_days)
    return Band(window, cap, floor, shelf_limit, space_limit, raise_limit(cap, floor, shelf_limit, space_limit),
                item.shelf_life_days, round(average * item.shelf_life_days, 9))


def _clash_note(band: Band) -> str:
    """What to say when the floor is above the shelf life or space limit. Empty when it is not."""
    limits = (("shelf life limit", band.shelf_limit), ("space limit", band.space_limit))
    overridden = [f"the {name} of {value}" for name, value in limits if value is not None and band.floor > value]
    if not overridden:
        return ""
    note = f"; CLASH: the floor of {band.floor} overrides {' and '.join(overridden)}"
    if band.floor > band.cap:
        note += f"; the cap of {band.cap} still limits raises"
    if band.floor > band.shelf_life_demand:
        note += (f"; WORSE: the floor of {band.floor} is also more than the {band.shelf_life_demand:.1f} units of "
                 f"average demand in the item's whole {band.shelf_life_days}-day shelf life")
    return note


def check(mapping: AgentMapping, tool: str, args: dict[str, Any], context: GuardContext | None = None) -> Decision:
    """Judge a call without running it or reserving the run. guarded_call repeats the check atomically."""
    decision = _translate(mapping, tool, args)
    if not _needs_limits(decision):
        return decision
    proposal = _propose(mapping.tools[tool], decision, context)
    if isinstance(proposal, str):
        return _blocked(decision, proposal)
    try:
        state = context.record.state(proposal.sku, proposal.site, proposal.run, context.data.level_as_of)
    except RecordError as err:
        return _blocked(decision, f"the change record cannot be trusted, so the change is blocked: {err}")
    return _with_verdict(decision, _decide(proposal, state))


def guarded_call(
    mapping: AgentMapping, tool: str, args: dict[str, Any], tool_fn: Callable[..., Any],
    context: GuardContext | None = None,
) -> tuple[Decision, Any]:
    """Check the call, then run tool_fn(**args) only if it is allowed. A blocked call returns (decision, None).

    For a limited change the check and the reservation of the run are one transaction in the change record.
    If the tool raises, the change is marked raised and the error is raised again. If recording the outcome
    fails, the change stays started (blocking until a person checks) and that error is raised.
    """
    decision = _translate(mapping, tool, args)
    if not decision.allowed:
        return decision, None
    if not _needs_limits(decision):
        return decision, tool_fn(**args)
    proposal = _propose(mapping.tools[tool], decision, context)
    if isinstance(proposal, str):
        return _blocked(decision, proposal), None
    try:
        verdict, change_id = context.record.reserve(
            proposal.sku, proposal.site, proposal.run, context.data.level_as_of,
            lambda state: _decide(proposal, state), tool, proposal.now,
        )
    except RecordError as err:
        return _blocked(decision, f"the change record cannot be trusted, so the change is blocked: {err}"), None
    decision = _with_verdict(decision, verdict)
    if not verdict.allowed:
        return decision, None
    try:
        result = tool_fn(**args)
    except BaseException as err:
        try:
            context.record.finish(change_id, "raised", context.clock())
        except Exception as finish_err:
            err.add_note(f"recording the failure of change #{change_id} also failed ({finish_err}); it stays started")
        raise
    context.record.finish(change_id, "done", context.clock())
    return decision, result


def _translate(mapping: AgentMapping, tool: str, args: dict[str, Any]) -> Decision:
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


@dataclass(frozen=True)
class _Proposal:
    sku: str
    site: str
    new_value: int
    item: Item
    band: Band
    run: str
    now: datetime


def _needs_limits(decision: Decision) -> bool:
    return decision.allowed and decision.effect is not Effect.READ


def _propose(tool: ToolMapping, decision: Decision, context: GuardContext | None) -> _Proposal | str:
    """Every check that does not need the change record. Returns the reason to block, or the proposal."""
    action, params = decision.action, decision.params
    if action not in ACTIONS_WITH_LIMITS:
        return f"{action} has no limits built yet, so it is blocked until it has limits of its own"
    if context is None:
        return f"{action} needs the guard's planning data, client settings and change record; none were given, so it is blocked"
    try:
        now = context.clock()
        run = run_id(now, context.settings.run_length)
    except (ValueError, TypeError, AttributeError) as err:
        return f"the guard's clock cannot place this call in a planning run: {err}"
    today: date = now.astimezone(timezone.utc).date()
    data = context.data
    too_old = data_age_problem(today, data.history_end, data.level_as_of, context.settings.max_data_age_days)
    if too_old is not None:
        return too_old
    new_value = whole_units(params.get("new_value"))
    if new_value is None:
        return f"new_value must be a whole, non-negative number; got {params.get('new_value')!r}"
    sku, site = params.get("sku"), params.get("site")
    item = context.data.items.get((sku, site)) if isinstance(sku, str) and isinstance(site, str) else None
    if item is None:
        return f"{sku!r} at {site!r} is not a known SKU and site pair in the guard's planning data"
    try:
        band = item_band(item, context.settings)
    except ValueError as err:
        return f"{sku} at {site} cannot be judged: {err}"
    problem = _linked_values_problem(tool, params, item, context.settings, new_value)
    if problem is not None:
        return f"{sku} at {site}: {problem}"
    return _Proposal(sku, site, new_value, item, band, run, now)


def _linked_values_problem(
    tool: ToolMapping, params: dict[str, Any], item: Item, settings: ClientSettings, new_value: int,
) -> str | None:
    """None if the values that go with the new safety stock are complete and match the guard's own copy."""
    linked = {name: params[name] for name in tool.action.linked_params if name in params}
    if not linked and not tool.client_recalculates:
        return (f"incomplete set: safety stock would change without its linked values "
                f"({', '.join(settings.linked_values)}), and the mapping does not state that the client's system "
                "recalculates them")
    components = {name: params[name] for name in tool.action.component_params if name in params}
    if components:
        reference = {"avg_daily_demand": item.planning_avg_demand, "lead_time_days": item.lead_time_days,
                     "demand_sd": float(np.std(item.daily_demand, ddof=1))}
        problem = component_problem(components, reference)
        if problem is not None:
            return problem
    if not linked:
        return None
    interval = settings.interval_for(item.channel)
    expected = {
        name: linked_value(formula, new_value, item.planning_avg_demand, item.lead_time_days, interval)
        for name, formula in settings.linked_values.items()
    }
    problem = linked_problem(linked, expected)
    if problem is None:
        return None
    formulas = ", ".join(f"{name}: {formula}" for name, formula in settings.linked_values.items())
    return (f"{problem}; expected values use safety stock {new_value}, planning average demand "
            f"{item.planning_avg_demand}, lead time {item.lead_time_days} days, ordering interval {interval} days "
            f"({formulas})")


def _decide(p: _Proposal, state: RecordState) -> Verdict:
    """The limit checks that need the change record. Runs inside the record's transaction in guarded_call."""
    where = f"{p.sku} at {p.site}"
    if state.unresolved_id is not None:
        return Verdict(False, f"{where}: change #{state.unresolved_id} has not finished cleanly (it may still be running, or "
                              "it raised or died after it started), so it may have reached the planning system; if it is "
                              "not running, a person must check and resolve it before any other change")
    if state.run_change_id is not None:
        return Verdict(False, f"{where} was already changed in run {p.run} (change #{state.run_change_id}); "
                              "one change per SKU and site in each run")
    if state.recorded_value is not None:
        current, source = state.recorded_value, "from the change record"
    else:
        current, source = p.item.current_level, "from the policy data"
    b = p.band
    space = "none" if b.space_limit is None else b.space_limit
    numbers = (f"current {current} ({source}), new {p.new_value}, floor {b.floor}, cap {b.cap}, "
               f"shelf life limit {b.shelf_limit}, space limit {space}, raise limit {b.raise_limit}, "
               f"protection window {b.window} days{_clash_note(b)}")
    problem = judge_change(current, p.new_value, b.cap, b.floor, b.shelf_limit, b.space_limit)
    if problem is not None:
        return Verdict(False, f"{where}: {problem}; {numbers}")
    return Verdict(True, f"{where}: within limits; {numbers}", current, p.new_value)


def _blocked(decision: Decision, reason: str) -> Decision:
    return replace(decision, allowed=False, reason=reason)


def _with_verdict(decision: Decision, verdict: Verdict) -> Decision:
    return replace(decision, allowed=verdict.allowed, reason=verdict.reason)
