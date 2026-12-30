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

Day 05: every guarded_call writes its decision to the audit log (guard/audit.py) before any tool runs, and what
the tool did afterwards. With no context there is no log, so every call is blocked, reads included. A call is judged,
logged and run from the guard's own copy of its arguments, and is blocked if JSON cannot hold them exactly
(guard/exact.py).

Every supplier message is held in the hold queue (guard/holds.py) until a named person approves its exact recipient
and text. The recipient comes from the client's supplier list (guard/suppliers.py).

A safety stock change that passes the limits is then sorted into groups by fixed rules (guard/labels.py). A risky one,
or one that fits no group, is held in the same queue; the rest run. The change record, the limits, the labels and then
the reserved run or the hold are read and written in one transaction. guarded_call never uses an approval: run_approved
(guard/approved.py) does, once.

Day 09: a safety stock change to an item and site that no open review of the agent's team covers waits for a person
(`outside_review`, guard/reviews.py). The review record is read on the same connection, in the same transaction, as the
change record.

Day 08: a document is read only if it is on the client's reviewed list (guard/documents.py). The guard checks the
text the tool returns before it passes it on, and an internal document must be exactly the reviewed text. After the
agent or its team reads an outside one, every safety stock change waits for a person for the client's hours.

A note kept between reviews (guard/memory.py) is checked before it is saved, and the guard records its hash, never its
text. A note saved after an outside read is marked, and reading a marked note holds changes as the outside read did.

An outside read is on record twice (guard/read_record.py): a row in the change record's file, written in the same
transaction as the read's line, and the line in the audit log. A change is held for what either source shows, and a log
line that cannot be read counts as a possible read. A demand read counts only if no later line of the log has an earlier
time, or none at all, so a clock that ran ahead cannot make an old read look fresh. A clock that is behind the latest
time the guard has seen blocks every call that judges, holds, approves, reads an outside document or touches a note,
until a person confirms it.

Every other change, send or delete action is blocked until it has limits of its own.

A read of planning data, and a note call, must name an item and site the guard has, and any other value of a read must
be a whole number of days, so private text cannot leave inside one.
"""
from __future__ import annotations

import copy
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable

import numpy as np

from guard.audit import AuditError, AuditLog, ToolRanError, entry
from guard.change_record import (
    ChangeRecord, Connection, Move, RecordError, RecordState, Verdict, read_state, start_change,
)
from guard.documents import INTERNAL, Document, DocumentRefused, check_text
from guard.exact import exact_copy
from guard.holds import Hold, HoldQueue, HoldRequest, QueueTransaction, same_name
from guard.labels import (
    ABC_CLASSES, HALF_YEAR_DAYS, HOLD, YEAR_DAYS, fired_labels, hold_labels, measure, new_hold_labels, stock_value,
)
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
from guard.memory import (
    MemoryRefused, NoteRecord, find, keep, kind_problem, note_hash, reply_records, text_problem as note_text_problem,
)
from guard import read_record, strict_yaml
from guard.planning_data import Item, PlanningData
from guard.read_record import CLOCK_TOLERANCE, UNREADABLE_LINE, ClockError, ReadRecordError
from guard.reviews import Review, ReviewError, open_at, read_reviews
from guard.replies import CheckedReply, ReadBackFailed, ReplyRefused, ShapeError, parse_shape
from guard.reasons import (
    MAX_UNMATCHED, KnownNumbers, blank_reason, has_matched_number, known_for_change, too_long, unmatched_numbers, window_averages,
)
from guard.settings import NOT_REQUIRED, ClientSettings, DemandRead
from guard.suppliers import SupplierList, text_problem
from guard.tool_pins import PinProblem

GUARD_DIR = Path(__file__).resolve().parent
ACTIONS_FILE = GUARD_DIR / "actions.yaml"

# Day 01 supports only the strictest settings. observe mode, and holding an unmapped tool for a person, are not built.
SUPPORTED_MODES = ("enforce",)
SUPPORTED_UNMAPPED_DEFAULTS = ("block",)
TOOL_KEYS = {"action", "params", "form", "client_recalculates", "returns", "pin", "read_back"}
READ_BACK_KEYS = {"tool", "args", "expect"}
FORMS = ("full_set", "components", "safety_stock_only")
PIN = re.compile(r"[0-9a-f]{64}")
ARG_REF = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*)( \(optional\))?$")
ACTION_KEYS = {"effect", "params", "linked_params", "component_params", "enforced", "not_enforced"}

# Actions whose limits are built. Each has its own check below.
ACTIONS_WITH_LIMITS = ("ChangeSafetyStock",)
SAFETY_STOCK_RULES = ("allowed_for_agent", "whole_units", "complete_data", "demand_cap", "formula_floor",
                      "shelf_life_cover_cap", "channel_space_cap", "data_age_limit", "one_change_per_run",
                      "linked_values_match", "approval_groups", "demand_read_first", "reason_numbers_match",
                      "outside_document_read", "review_scope")
MESSAGE_ACTION = "MessageSupplier"  # not limited: a person approves each one
MESSAGE_PARAMS = ("supplier_id", "subject", "body")
MESSAGE_RULES = ("allowed_for_agent", "supplier_on_list", "message_text", "always_requires_approval")
DATA_ACTION = "ReadData"  # a read of planning data: only a known item and site, and whole numbers besides
DATA_RULES = ("allowed_for_agent", "known_item_and_site", "other_values_are_days")
NO_READ_FILTER = "the mapping gives this read no item filter and site filter, so it is blocked"
READ_REFUSED = ("the read does not name an item and site in the guard's planning data, or has another value that is not "
                "a whole number of days the guard allows, so it is blocked")
UNKNOWN_PAIR = "the item and site are not in the guard's planning data, so the call is blocked"
DOCUMENT_ACTION = "ReadDocument"  # a read with checks of its own, on the ID before and on the text after
DOCUMENT_RULES = ("allowed_for_agent", "document_on_list", "reviewed_text_matches")
# Notes kept between reviews. SaveMemory writes, and these two exact names are all that pass blocked_no_limits for it.
READ_MEMORY_ACTION = "ReadMemory"
SAVE_MEMORY_ACTION = "SaveMemory"
READ_MEMORY_PARAMS = ("item_id", "location_id")
SAVE_MEMORY_PARAMS = ("item_id", "location_id", "kind", "text")
READ_MEMORY_RULES = ("allowed_for_agent", "memory_on", "known_item_and_site", "note_on_record", "note_rules_hold",
                     "marked_note_logged")
SAVE_MEMORY_RULES = ("allowed_for_agent", "memory_on", "known_item_and_site", "note_kind", "note_text",
                     "outside_read_marks_note")
NOTE_READ_EVENT = "marked_note_read"  # the line that makes reading a marked note count as an outside read
THROUGH_A_NOTE = ", through a saved note"
NOT_LOGGED = "(not logged)"

NO_LOG_REASON = "no GuardContext was given, so there is no audit log to write to and the call is blocked"


class Effect(str, Enum):
    READ = "read"
    CHANGE = "change"
    SEND = "send"
    DELETE = "delete"


class Outcome(str, Enum):
    ALLOW = "allow"
    BLOCK = "block"
    HOLD = "hold"  # a person has to approve first; the call is in the hold queue and has not run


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
class ReadBack:
    """How a change is read back: which tool to call, and which reply field must hold which argument of the change."""

    tool: str
    args: dict[str, ArgRef]  # the read's arguments, each filled by one of the change's
    expect: dict[str, ArgRef]  # reply field -> the change's argument it must equal


@dataclass(frozen=True)
class ToolMapping:
    tool: str
    action: StandardAction
    params: dict[str, Any]  # values are ArgRef, a fixed value, or a nested dict of these
    args: dict[str, bool]  # every argument the mapping covers -> optional?
    form: str | None = None  # one of FORMS for an action with linked or component parameters
    client_recalculates: bool = False
    returns: dict[str, Any] | None = None  # the reviewed shape of the tool's reply (guard/replies.py)
    pin: str | None = None  # the hash of the tool as reviewed (guard/tool_pins.py)
    read_back: ReadBack | None = None  # for a change: how it is checked once it has been sent


@dataclass(frozen=True)
class AgentMapping:
    agent: str
    mode: str
    unmapped_default: str
    tools: dict[str, ToolMapping]
    team: str  # the reviewed team, from the agents file; else the agent's own name. Never from the caller


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    reason: str
    tool: str
    action: str | None = None
    effect: Effect | None = None
    params: dict[str, Any] | None = None
    hold_id: int | None = None  # the hold in the queue that this decision is about
    labels: list[dict[str, Any]] | None = None  # why it needs a person, or why it does not (guard/labels.py)
    measures: dict[str, Any] | None = None  # every number the safety stock labels were judged on

    @property
    def allowed(self) -> bool:
        return self.outcome is Outcome.ALLOW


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
    if action == MESSAGE_ACTION:
        return MESSAGE_RULES
    if action == DOCUMENT_ACTION:
        return DOCUMENT_RULES
    if action == DATA_ACTION:
        return DATA_RULES
    if action == READ_MEMORY_ACTION:
        return READ_MEMORY_RULES
    if action == SAVE_MEMORY_ACTION:
        return SAVE_MEMORY_RULES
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
    agent = str(doc.get("agent", path.stem))
    parsed = {tool: _parse_tool(tool, spec, actions) for tool, spec in tools.items()}
    for name, spec in tools.items():
        if "read_back" in spec:
            parsed[name] = replace(parsed[name], read_back=_parse_read_back(parsed[name], spec["read_back"], parsed))
    return AgentMapping(agent=agent, team=agent, mode=mode, unmapped_default=unmapped_default, tools=parsed)


def needs_read_back(mapped: ToolMapping) -> bool:
    return mapped.action.name == "ChangeSafetyStock"


def _parse_read_back(change: ToolMapping, spec: Any, tools: dict[str, ToolMapping]) -> ReadBack:
    def refuse(problem: str) -> MappingError:
        return MappingError(f"tool {change.tool!r}: read_back {problem}")

    if not needs_read_back(change):
        raise refuse("is only for a change the guard can read back")
    if not isinstance(spec, dict) or set(spec) != READ_BACK_KEYS:
        raise refuse(f"must have exactly the keys {sorted(READ_BACK_KEYS)}")
    filled = {}
    for key in ("args", "expect"):
        if not isinstance(spec[key], dict) or not spec[key]:
            raise refuse(f"'{key}' must be a mapping that is not empty")
        filled[key] = {name: _parse_value(value) for name, value in spec[key].items()}
        for value in filled[key].values():
            if not isinstance(value, ArgRef) or value.optional or change.args.get(value.name, True):
                raise refuse(f"'{key}' must use only required $arguments of the change")
    read = tools.get(spec["tool"]) if isinstance(spec["tool"], str) else None
    if read is None or read.action.name != DATA_ACTION or read.returns is None:
        raise refuse("must call a mapped ReadData tool that has 'returns'")
    required = {name for name, optional in read.args.items() if not optional}
    if not required <= set(filled["args"]) <= set(read.args):
        raise refuse(f"'args' must give the read its arguments: {sorted(required)}")
    not_whole = sorted(field for field in filled["expect"] if read.returns.get(field) != "whole")
    if not_whole:
        raise refuse(f"'expect' names fields that the read does not return as whole numbers: {not_whole}")
    new_value = change.params["new_value"].name
    if new_value not in {value.name for value in filled["expect"].values()}:
        raise refuse(f"'expect' must compare the new value, ${new_value}")
    return ReadBack(read.tool, filled["args"], filled["expect"])


def _read_yaml(path: Path) -> dict:
    try:
        doc = strict_yaml.load(Path(path).read_text())
    except strict_yaml.DuplicateKeyError as err:
        raise MappingError(f"{path}: {err}") from err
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
    if action.name == MESSAGE_ACTION:
        _check_sent_params(tool, params, MESSAGE_PARAMS)
    if action.name == READ_MEMORY_ACTION:
        _check_sent_params(tool, params, READ_MEMORY_PARAMS)
    if action.name == SAVE_MEMORY_ACTION:
        _check_sent_params(tool, params, SAVE_MEMORY_PARAMS)
    if action.name == DOCUMENT_ACTION and not isinstance(params["document_id"], ArgRef):
        raise MappingError(f"tool {tool!r}: parameter document_id must be a $argument reference; the guard would "
                           "otherwise judge a document the tool never reads")
    form, client_recalculates = _parse_form(tool, spec, action, params)
    arguments = _collect_args(tool, params)
    returns = _parse_returns(tool, spec, action, {name for name, optional in arguments.items() if not optional})
    pin = spec.get("pin")
    if pin is not None and not (isinstance(pin, str) and PIN.fullmatch(pin)):
        raise MappingError(f"tool {tool!r}: pin must be 64 lowercase hex characters, the SHA-256 of the reviewed tool")
    return ToolMapping(tool, action, params, arguments, form, client_recalculates, returns, pin)


def needs_returns(mapped: ToolMapping) -> bool:
    """Whether the tool's reply reaches the agent only through a reviewed shape. The other actions that can run have
    checks or a fixed reply of their own, and every other change is blocked."""
    action = mapped.action
    if action.name in (DOCUMENT_ACTION, READ_MEMORY_ACTION):
        return False
    return action.effect is Effect.READ or action.name in ACTIONS_WITH_LIMITS


def _parse_returns(tool: str, spec: dict, action: StandardAction, arguments: set[str]) -> dict[str, Any] | None:
    if "returns" not in spec:
        return None
    try:
        return parse_shape(spec["returns"], arguments)
    except ShapeError as err:
        raise MappingError(f"tool {tool!r}: {err}") from None


def _check_sent_params(tool: str, params: dict[str, Any], names: tuple[str, ...]) -> None:
    """The guard must judge, and a person must see, exactly what the tool is sent: a message, or a note."""
    fixed = sorted(name for name in names if not isinstance(params.get(name), ArgRef))
    if fixed:
        raise MappingError(f"tool {tool!r}: parameters {fixed} must be $argument references; the guard would otherwise "
                           "judge text the tool never sends")
    filled = [params[name].name for name in names]
    shared = sorted({arg for arg in filled if filled.count(arg) > 1})
    if shared:
        raise MappingError(f"tool {tool!r}: arguments {shared} fill more than one of {list(names)}")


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
    """What the guard needs to judge and log a call: its own data, the client's settings, the change record, a clock,
    the audit log, the hold queue and the client's supplier list.
    """

    data: PlanningData
    settings: ClientSettings
    record: ChangeRecord
    clock: Callable[[], datetime]  # must return a time zone aware datetime; injectable for tests
    audit: AuditLog
    holds: HoldQueue  # in the change record's file
    suppliers: SupplierList

    def __post_init__(self) -> None:
        if Path(self.record.path).resolve() != Path(self.holds.path).resolve():
            raise ValueError(f"the change record {self.record.path} and the hold queue {self.holds.path} must be the "
                             "same file, so that one transaction covers both")
        if self.audit.clock_offset_days != self.settings.clock_offset_days:
            raise ValueError(f"the audit log uses clock_offset_days={self.audit.clock_offset_days}, which does not "
                             f"match settings.clock_offset_days={self.settings.clock_offset_days}")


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
    """A preview of the verdict. It runs nothing, reserves and holds nothing, and is NOT written to the audit log.

    Without a context it can still report a read as allowed, which guarded_call would block because it could not be
    logged. guarded_call repeats the checks, and for a change repeats them atomically.
    """
    args, inexact = own_args(args)
    now, clock_problem = read_clock(context)
    decision, proposal = judge(mapping, tool, args, inexact, context, now, clock_problem)
    if not isinstance(proposal, Proposal):
        return decision
    try:
        with Connection(context.record.path) as conn:  # one connection for the change record and the reviews
            problem = read_record.clock_problem(conn, now, context.audit)  # nothing is written
            if problem is not None:
                return blocked(decision, problem)
            state = read_state(conn, proposal.sku, proposal.site, proposal.run, context.data.level_as_of)
            return assess(context, proposal, state, decision, agent=mapping.agent, team=mapping.team, conn=conn)[0]
    except Exception as err:
        return blocked(decision, _cannot_judge(err))


def guarded_call(
    mapping: AgentMapping, tool: str, args: dict[str, Any], tool_fn: Callable[..., Any],
    context: GuardContext | None = None, trace_id: str | None = None,
    pin_check: Callable[[], PinProblem | None] | None = None,
) -> tuple[Decision, Any]:
    """Check the call, log the decision, then run the tool only if it is allowed. Else it returns (decision, None).

    A supplier message that passes the checks, and a safety stock change that passes the limits and has a hold label or
    no group, is held: the outcome is HOLD, nothing runs and decision.hold_id names the hold. An identical call finds the
    same hold before its pending deadline. At or after it, the old hold closes and the call is judged afresh. An approval
    is never used here, only by run_approved.

    The decision is in the audit log before the tool runs. If it cannot be written, the call is blocked. What the tool
    did is logged afterwards. If that fails once the tool has returned, ToolRanError is raised: the tool DID run.
    For a limited change the record's state, the limits, the labels, the reservation of the run or the hold, and the log
    line are one transaction. If the tool raises, the change is marked raised and the error is raised again. If recording
    the outcome fails, the change stays started (blocking until a person checks) and that error is raised.

    The line of an outside document read is written under the change record's write lock, so it is either before a
    change is judged or after that change is committed.

    For a document, `tool_fn` must return its text as a plain str. Anything else, a text that is not the reviewed one,
    or an error from the tool raises DocumentRefused, which holds no part of the text.

    For a note read, `tool_fn` must return the reply as {sku, site, records}. What comes back is built from records the
    guard has a row for; otherwise MemoryRefused is raised, which holds no part of any note.

    `pin_check` is run once, with a context, before the clock is read and outside any transaction. A problem it returns
    blocks a call that was not blocked already: nothing is held, reserved or sent, and the call has its one block line.
    None means the caller does not check that the tool is still as reviewed, and a call from code that passes none is
    not covered. The proxy and the runner always pass one (guard/tool_pins.py).
    """
    args, inexact = own_args(args)
    pin_problem = None if pin_check is None or context is None else pin_check()
    now, clock_problem = read_clock(context)
    decision, proposal = judge(mapping, tool, args, inexact, context, now, clock_problem)
    if pin_problem is not None and decision.outcome is not Outcome.BLOCK:
        decision, proposal = blocked(decision, pin_problem.reason), None
    if context is None:
        return (blocked(decision, NO_LOG_REASON) if decision.allowed else decision), None
    logged = loggable_args(mapping, tool, args, context)
    trail = Trail(context, context.settings.client, mapping.agent, logged, inexact is None, trace_id)
    change_id = None
    if isinstance(proposal, Proposal):
        decision, change_id = _change(context, proposal, decision, trail, mapping.team)
    elif isinstance(proposal, Held):
        decision = _hold(context, proposal, decision, trail, now)
    elif isinstance(proposal, NoteSave) and decision.allowed:
        decision = _save_note(context, proposal, decision, trail, now)
    else:
        if decision.allowed:
            problem = _stores_problem(context)
            if problem is not None:
                decision = blocked(decision, problem)
        if decision.allowed and isinstance(proposal, Reading) and proposal.document.source != INTERNAL:
            decision = _log_in_turn(context, decision, trail, now)
        else:
            try:
                trail.write(decision, now)
            except AuditError as err:
                return unlogged(decision, err), None
    if not decision.allowed:
        return decision, None
    if isinstance(proposal, Reading):
        tool_fn = _checked_reader(tool_fn, proposal.document)
    if isinstance(proposal, NoteRead):
        tool_fn = _checked_notes(tool_fn, proposal, context, decision, trail)
    record = None
    if change_id is not None:
        record = OpenRecord(lambda status: context.record.finish(change_id, status, context.clock()),
                            f"change #{change_id}", "change record", "started")

    def write_outcome(line: Decision, **outcome: Any) -> None:
        trail.write(line, read_clock(context)[0], event="outcome", change_id=change_id, **outcome)

    try:
        return decision, run_tool(tool_fn, copy.deepcopy(args), decision, record, write_outcome)
    except ToolRanError as err:
        if isinstance(proposal, (Reading, NoteRead)):
            err.result = None  # the read is not on record, so the text goes nowhere
        raise


def _checked_reader(tool_fn: Callable[..., Any], document: Document) -> Callable[..., str]:
    """`tool_fn`, returning the text only once it has passed the document's check."""

    def read(**sent: Any) -> str:
        failed = None
        try:
            text = tool_fn(**sent)
        except Exception as err:
            failed = type(err).__name__
        if failed is not None:  # raised out here, so the tool's error, which may quote the text, is not kept
            raise DocumentRefused(f"document {document.document_id!r}: the tool failed ({failed}), so nothing is "
                                  "returned")
        return check_text(document, text)

    return read


def _save_note(
    context: GuardContext, note: NoteSave, decision: Decision, trail: Trail, now: datetime,
) -> Decision:
    """The mark, the guard's row and the decision line, in one transaction and before the tool server is called.

    So a teammate's outside read cannot fall between them, and a crash leaves at most a row with no note.
    """

    def step(queue: QueueTransaction) -> tuple[Decision, None, None]:
        client = context.settings.client
        reads = _outside_reads(context, queue.conn, trail.agent, note.team, now, None)
        documents = tuple(sorted({document for document, _ in reads}))
        digest = note_hash(client, note.sku, note.site, note.kind, note.text)
        row = keep(queue.conn, NoteRecord(digest, client, note.team, note.sku, note.site, note.kind, now.isoformat(),
                                          bool(documents), documents))
        what = "marked as written after an outside read" if row.marked else "not marked"
        measures = {"team": note.team, "note_sha256": digest, "marked": row.marked,
                    "source_documents": list(row.documents)}
        return replace(decision, reason=f"{decision.reason}; the note is {what}", measures=measures), None, None

    def failure(error: BaseException) -> str:
        return f"the note cannot be recorded, so it is not saved: {type(error).__name__}: {error}"

    return _in_one_transaction(context, decision, trail, now, step, failure)[0]


def _checked_notes(
    tool_fn: Callable[..., Any], asked: NoteRead, context: GuardContext, decision: Decision, trail: Trail,
) -> Callable[..., dict]:
    """`tool_fn`, returning the notes only once every one has passed the guard's check."""

    def read(**sent: Any) -> dict:
        failed = None
        try:
            reply = tool_fn(**sent)
        except Exception as err:
            failed = type(err).__name__
        if failed is not None:  # raised out here, so the tool's error, which may quote a note, is not kept
            raise MemoryRefused(f"The saved notes were not returned: the tool failed ({failed}).")
        records = reply_records(reply, asked.sku, asked.site)
        return _release_notes(context, asked, records, decision, trail)

    return read


def _release_notes(
    context: GuardContext, asked: NoteRead, records: list[dict], decision: Decision, trail: Trail,
) -> dict:
    """Look every record up, log a marked read, and build the reply, all under the change record's write lock.

    The line is there before the text is returned, so no change the agent asks for afterwards can miss it.
    """
    now, clock_problem = read_clock(context)
    if clock_problem is not None:
        raise MemoryRefused(f"The saved notes were not returned: {clock_problem}")
    failed = None
    try:
        with context.holds.locked(now, context.audit) as queue:
            rows = [_vouched_row(queue, context, asked, record) for record in records]
            refused = rows.count(None)
            documents = sorted({name for row in rows if row is not None and row.marked
                                for name in row.documents or ("(unknown document)",)})
            if documents and not refused:
                line = replace(decision, reason=f"a saved note written after an outside read: {', '.join(documents)}",
                               measures={"team": asked.team, "document_ids": documents})
                _record_reads(queue, context, trail.agent, asked.team, documents, True, now)
                trail.write(line, now, event=NOTE_READ_EVENT)
    except Exception as err:
        failed = type(err).__name__
    if failed is not None:
        raise MemoryRefused(f"The saved notes were not returned: the guard could not record the read ({failed}).")
    if refused:
        raise MemoryRefused(f"The saved notes were not returned: {refused} of {len(records)} saved for this item failed "
                            "the guard's check. A person can list and delete them.")
    checked = [{"id": record["id"], "kind": record["kind"], "text": record["text"], "saved_at": row.saved_at}
               for record, row in zip(records, rows)]
    return {"sku": asked.sku, "site": asked.site, "records": checked}


def _vouched_row(queue: QueueTransaction, context: GuardContext, asked: NoteRead, record: dict) -> NoteRecord | None:
    """The guard's row for a record the tool server sent, or None if the record may not be returned."""
    rules = context.settings.memory
    if kind_problem(rules, record["kind"]) or note_text_problem(rules, record["text"]):
        return None
    client = context.settings.client
    try:
        row = find(queue.conn, note_hash(client, asked.sku, asked.site, record["kind"], record["text"]))
    except ValueError:
        return None
    if row is None or (row.client, row.sku, row.site, row.kind) != (client, asked.sku, asked.site, record["kind"]):
        return None
    return row if same_name(row.team, asked.team) else None


def loggable_args(mapping: AgentMapping, tool: object, args: Any, context: GuardContext) -> Any:
    """`args` for the log, decided from the mapping and settings alone, whatever blocked the call.

    A note's text is never written there, so only the item, place and a listed kind are kept. For a read that can ask for
    the demand dataset, the day count is written only as a whole number: any other value, which can be any text, is not.
    """
    mapped = mapping.tools.get(tool) if type(tool) is str else None
    if mapped is None:
        return args
    if mapped.action.name != SAVE_MEMORY_ACTION:
        return _days_loggable(mapped, args, context.settings)
    if not isinstance(args, dict):
        return NOT_LOGGED
    rules = context.settings.memory
    shown = {mapped.params[name].name for name in READ_MEMORY_PARAMS}
    kind = mapped.params["kind"].name
    if rules is not None and kind_problem(rules, args.get(kind)) is None:
        shown.add(kind)
    return {name: value if name in shown else NOT_LOGGED for name, value in args.items()}


def _can_read_demand(tool: ToolMapping, settings: ClientSettings) -> bool:
    """A mapped read whose dataset is the demand dataset, or comes from an argument, when the client has a demand rule."""
    rule = settings.demand_read
    dataset = tool.params.get("dataset")
    return tool.action.name == DATA_ACTION and isinstance(rule, DemandRead) and (isinstance(dataset, ArgRef) or dataset == rule.dataset)


def _days_source(tool: ToolMapping, rule: DemandRead) -> object:
    """What the mapping puts in filters[days_filter]: an ArgRef, a fixed value, or None when there is none to find."""
    filters = tool.params.get("filters")
    return filters.get(rule.days_filter) if isinstance(filters, dict) else None


def _days_loggable(tool: ToolMapping, args: Any, settings: ClientSettings) -> Any:
    if not _can_read_demand(tool, settings):
        return args
    if not isinstance(args, dict):
        return NOT_LOGGED
    source = _days_source(tool, settings.demand_read)
    if type(source) is int:
        return args
    only = source.name if isinstance(source, ArgRef) else None  # None: the guard cannot tell which argument it is
    return {name: NOT_LOGGED if (only is None or name == only) and type(value) is not int else value
            for name, value in args.items()}


def check_demand_reads(mapping: AgentMapping, settings: ClientSettings) -> None:
    """Refuse a mapping in which a tool that can read the demand dataset hides its day count from the guard.

    The day count must be a whole number in the mapping, or one `$argument` that fills nothing else in that tool, in a
    flat `filters`. Otherwise the guard could not tell which argument to keep out of the log.
    """
    rule = settings.demand_read
    for name, tool in mapping.tools.items():
        if not _can_read_demand(tool, settings):
            continue
        filters, source = tool.params.get("filters"), _days_source(tool, rule)
        flat = isinstance(filters, dict) and not any(isinstance(value, dict) for value in filters.values())
        alone = isinstance(source, ArgRef) and sum(ref.name == source.name for ref in _arg_refs(tool.params)) == 1
        if not (flat and (alone or type(source) is int)):
            raise MappingError(
                f"tool {name!r} can read {rule.dataset}, so its filters must give {rule.days_filter!r} as a whole number "
                f"or as one argument that is used nowhere else; otherwise the guard cannot keep a text day count out of the log")


def _stores_problem(context: GuardContext) -> str | None:
    """None if the change record and hold queue can both be opened, else why a read is blocked."""
    try:
        ChangeRecord.open(context.record.path)
        HoldQueue.open(context.holds.path)
    except Exception as err:
        return f"the change record or hold queue cannot be used, so the read is blocked: {err}"
    return None


Step = Callable[[QueueTransaction], tuple[Decision, int | None, str | None]]


def _in_one_transaction(
    context: GuardContext, decision: Decision, trail: Trail, now: datetime, step: Step,
    failure: Callable[[BaseException], str],
) -> tuple[Decision, int | None]:
    """Judge or queue a call and write its decision line before the one commit.

    `step` returns the decision, the change row it reserved, and what to say was lost if the commit fails. Anything that
    goes wrong rolls everything back and blocks the call, with a line, unless the log already ends on a block.
    """
    written: tuple[Decision, int | None, str | None] | None = None  # what reached the log
    try:
        with context.holds.locked(now, context.audit) as queue:
            judged, change_id, lost = step(queue)
            trail.write(judged, now, change_id=change_id)
            written = judged, change_id, lost
    except AuditError as err:
        return unlogged(decision, err), None
    except BaseException as err:
        judged, change_id, lost = written or (decision, None, None)
        refused = blocked(judged, _record_problem(err) or failure(err))
        if written is not None and judged.outcome is Outcome.BLOCK and lost is None and isinstance(err, Exception):
            return refused, None
        if lost is not None:
            refused = blocked(refused, f"{refused.reason}; {lost}")
        return log_block(lambda line: trail.write(line, now, change_id=change_id), refused, err), None
    return judged, change_id


def _log_in_turn(context: GuardContext, decision: Decision, trail: Trail, now: datetime) -> Decision:
    """Write an outside read's row and line while holding the change record's write lock, before the tool is called.

    No change is judged around them, and the row and the line are committed or lost together.
    """

    def step(queue: QueueTransaction) -> tuple[Decision, None, None]:
        measures = decision.measures
        _record_reads(queue, context, trail.agent, measures["team"], [measures["document_id"]], False, now)
        return decision, None, None

    def failure(error: BaseException) -> str:
        return f"the change record cannot be locked, so the read is blocked: {type(error).__name__}: {error}"

    return _in_one_transaction(context, decision, trail, now, step, failure)[0]


def _record_reads(
    queue: QueueTransaction, context: GuardContext, agent: str, team: str, documents: list[str], through_note: bool,
    now: datetime,
) -> None:
    """One row in the outside reads table for each document, in the queue's transaction. The time is a real time."""
    at = read_record.real_time(now, context.audit.clock_offset_days)
    for document in documents:
        read_record.add_read(queue.conn, client=context.settings.client, agent=agent, team=team, document_id=document,
                             through_note=through_note, read_at=at)


def _record_problem(error: BaseException) -> str | None:
    """The words for a failure of the read record or the clock inside a transaction, or None for any other failure."""
    if isinstance(error, ClockError):
        return str(error)
    if isinstance(error, ReadRecordError):
        return f"the record of outside reads cannot be used, so the call is blocked: {error}"
    return None


def _change(
    context: GuardContext, proposal: Proposal, decision: Decision, trail: Trail, team: str,
) -> tuple[Decision, int | None]:
    """A safety stock change: block it, reserve the run for it or hold it, against one reading of the change record."""

    def step(queue: QueueTransaction) -> tuple[Decision, int | None, str | None]:
        p = proposal
        replaced = queue.close_too_old(context.settings.client, trail.agent, decision.tool, trail.args)
        state = read_state(queue.conn, p.sku, p.site, p.run, context.data.level_as_of)
        judged, current = assess(context, p, state, decision, agent=trail.agent, team=team, conn=queue.conn)
        if judged.outcome is Outcome.HOLD:
            request = _request(context, judged, trail, {"current_level": current}, judged.measures["value_moved"])
            return _hold_change(queue, context, request, judged, replaced)
        if not judged.allowed:
            return judged, None, None
        unfinished = queue.unfinished(context.settings.client, trail.agent, decision.tool, trail.args)
        if unfinished is not None:  # a person may have resolved its change row, but not the hold: the same as held
            return _with_hold(judged, unfinished, False, replaced), None, None
        change_id = start_change(queue.conn, p.sku, p.site, p.run, current, p.new_value, judged.tool, p.now,
                                 value=judged.measures["value_moved"])
        closed = _close_repeated(queue, context, trail, judged.tool, change_id)
        lost = f"change #{change_id} was not committed, so the line that allowed it does not stand"
        if closed:
            gone = "; ".join(_cancelled(old) for old in closed)
            judged = replace(judged, reason=f"{judged.reason}; {gone}, because the same change was asked again and runs "
                                            "by itself")
            ids = ", ".join(f"#{old.id}" for old in closed)
            lost += f"; the cancellation of hold{'s' if len(closed) > 1 else ''} {ids} was not committed either"
        return judged, change_id, lost

    return _in_one_transaction(context, decision, trail, proposal.now, step, _cannot_judge)


def _close_repeated(queue: QueueTransaction, context: GuardContext, trail: Trail, tool: str, change_id: int) -> list[Hold]:
    """Cancel the pending and approved holds of a change that has just been allowed to run by itself.

    They are the same call, so a person would be asked about something that has happened, and an old approval could
    run it a second time. A running or raised hold is not touched. Returns the holds as they were before.
    """
    olds = queue.unrun_holds(context.settings.client, trail.agent, tool, trail.args)
    trace_id = trail.trace_id if isinstance(trail.trace_id, str) else None
    for old in olds:
        queue.move(replace(old, trace_id=trace_id), "cancelled",
                   f"{_cancelled(old)}: the same change was asked again and runs by itself as change #{change_id}")
    return olds


def _hold_change(
    queue: QueueTransaction, context: GuardContext, request: HoldRequest, judged: Decision, replaced: list[Hold],
) -> tuple[Decision, None, str | None]:
    """Hold a change, or find the hold it already has. Returns the decision, no change row, and what a failed commit loses.

    Every pending or approved hold for the same call (the same arguments, from whatever stock level it was judged) that
    was made without a reason for a person the change has now is cancelled first, in this transaction, and the change
    is held afresh. An approval never covers a reason it did not show. A hold that is running or raised is left to
    `find_or_add`, which finds it, and nothing is cancelled then.
    """
    settings = context.settings
    found = queue.open_match(request)
    olds = [] if found is not None and found.status in ("running", "raised") else [
        (old, news) for old in queue.unrun_holds(settings.client, request.agent, request.tool, request.args)
        if (news := new_hold_labels(old.labels, judged.labels))]
    if not olds:
        hold, new, full = _find_or_add(queue, context, request)
        if hold is None:
            return _queue_full(context, judged, full=full), None, None
        return _with_hold(judged, hold, new, replaced), None, _lost_hold(hold, new)
    for old, news in olds:
        named = "; ".join(f"{label['name']}: {label['reason']}" for label in news)
        queue.move(replace(old, trace_id=request.trace_id), "cancelled", (
            f"{_cancelled(old)}: the same change is asked again with a new reason for a person ({named})"))
    gone = [old for old, _ in olds]
    hold, new, full = _find_or_add(queue, context, request)
    stands = _cancellation_stands(gone)
    if hold is None:
        return _queue_full(context, judged, gone, full), None, stands
    names = list(dict.fromkeys(label["name"] for _, news in olds for label in news))
    why = (f"{_cancelled_all(gone)}, and this hold replaces {'it' if len(gone) == 1 else 'them'}, because "
           f"{'it was' if len(gone) == 1 else 'they were'} made without {', '.join(names)}")
    return _with_hold(judged, hold, new, replaced, why), None, f"{_lost_hold(hold, new)}; {stands}"


def _cancelled(old: Hold) -> str:
    """That the old hold is cancelled, and that an approval goes with it."""
    gone = " and its approval is gone" if old.status == "approved" else ""
    return f"hold #{old.id} is cancelled{gone}"


def _cancelled_all(olds: list[Hold]) -> str:
    return "; ".join(_cancelled(old) for old in olds)


def _cancellation_stands(olds: list[Hold]) -> str:
    """What stands when the commit that cancelled these holds fails."""
    if len(olds) == 1:
        return f"the cancellation of hold #{olds[0].id} was not committed either, so it stays {olds[0].status}"
    each = ", ".join(f"#{old.id} ({old.status})" for old in olds)
    return f"the cancellation of holds {each} was not committed either, so they stay as they were"


def _cannot_judge(error: BaseException) -> str:
    if _record_problem(error) is not None:
        return _record_problem(error)
    if isinstance(error, ReviewError):
        return f"the reviews record cannot be read, so the change is blocked: {error}"
    if isinstance(error, RecordError):
        return f"the change record cannot be trusted, so the change is blocked: {error}"
    return f"the change could not be judged, so it is blocked: {type(error).__name__}: {error}"


def _hold(context: GuardContext, held: Held, decision: Decision, trail: Trail, now: datetime) -> Decision:
    """Put a message in the queue, or find the identical one there."""

    def step(queue: QueueTransaction) -> tuple[Decision, None, str | None]:
        replaced = queue.close_too_old(context.settings.client, trail.agent, decision.tool, trail.args)
        request = _request(context, decision, trail, held.resolved)
        hold, new, full = _find_or_add(queue, context, request)
        if hold is None:
            return _queue_full(context, decision, full=full), None, None
        return _with_hold(decision, hold, new, replaced), None, _lost_hold(hold, new)

    def failure(error: BaseException) -> str:
        return f"the hold queue cannot be used, so the call is blocked: {type(error).__name__}: {error}"

    return _in_one_transaction(context, decision, trail, now, step, failure)[0]


def _request(
    context: GuardContext, decision: Decision, trail: Trail, resolved: dict[str, Any], value_moved: float | None = None,
) -> HoldRequest:
    return HoldRequest(
        client=context.settings.client, agent=trail.agent, tool=decision.tool, args=trail.args,
        effect=decision.effect.value, action=decision.action, params=decision.params, resolved=resolved,
        labels=decision.labels, value_moved=value_moved,
        trace_id=trail.trace_id if isinstance(trail.trace_id, str) and trail.trace_id else None,
    )


def _find_or_add(queue: QueueTransaction, context: GuardContext, request: HoldRequest) -> tuple[Hold | None, bool, str | None]:
    """The hold the call has or gets, whether it is new, and, when there is no place for one, the setting that says so."""
    settings = context.settings
    hold, new = queue.find_or_add(request, settings.max_hold_age_hours, settings.max_waiting_holds,
                                  settings.max_outside_review_holds)
    if hold is not None:
        return hold, new, None
    return None, False, queue.no_place_for(request, settings.max_waiting_holds, settings.max_outside_review_holds)


def _queue_full(
    context: GuardContext, decision: Decision, cancelled: list[Hold] | None = None, full: str | None = None,
) -> Decision:
    """A call that would wait for a person, from an agent that has no waiting place left for it.

    `full` is the setting that has no place: max_waiting_holds (all the places) or max_outside_review_holds (the places
    for one kind of hold). `cancelled` are the holds that this call cancelled before it found no place. The words are the
    guard's own and name no label, item or review, because the agent reads them.
    """
    before = "" if not cancelled else f"{_cancelled_all(cancelled)}, because this call has a new reason for a person; "
    if full == "max_outside_review_holds":
        kind, limit = "of this kind ", context.settings.max_outside_review_holds
    else:
        kind, limit, full = "", context.settings.max_waiting_holds, "max_waiting_holds"
    return blocked(decision, f"{before}this agent already has the most requests {kind}that may wait for a person "
                             f"({full}: {limit}), so this one is blocked and not queued")


def _lost_hold(hold: Hold, new: bool) -> str | None:
    return f"hold #{hold.id} was not committed, so no hold stands" if new else None


def _with_hold(
    decision: Decision, hold: Hold, new: bool, replaced: list[Hold] | None = None, supersedes: str | None = None,
) -> Decision:
    if hold.status in ("running", "raised"):
        may = ("message may already have gone out" if decision.action == MESSAGE_ACTION
               else "change may already have reached the planning system")
        reason = (f"a person must check hold #{hold.id}: an earlier call with these arguments is {hold.status}, so its "
                  f"{may}")
        return replace(blocked(decision, reason), hold_id=hold.id)
    if new:
        reason = f"{decision.reason}; held as hold #{hold.id}"
        if replaced:
            old = ", ".join(f"#{old_hold.id}" for old_hold in replaced)
            reason += f", replacing too-old hold{'s' if len(replaced) > 1 else ''} {old}"
        if supersedes:
            reason += f"; {supersedes}"
    elif hold.status == "approved":
        reason = f"{decision.reason}; already held as hold #{hold.id}, which is approved: run it with run_approved"
    else:
        reason = (f"{decision.reason}; already held as hold #{hold.id}, which is pending: a named person has to approve "
                  "or reject it")
    return replace(decision, reason=reason, hold_id=hold.id)


def log_block(write: Callable[[Decision], None], refused: Decision, error: BaseException) -> Decision:
    """After a failure inside a transaction, so that a judged call never ends without a line. An interrupt goes on."""
    try:
        write(refused)
    except AuditError as log_err:
        refused = unlogged(refused, log_err)
    if not isinstance(error, Exception):
        raise error
    return refused


@dataclass(frozen=True)
class OpenRecord:
    """The row that stays open while a tool runs, and how to close it."""

    close: Callable[[str], None]  # "done" or "raised"
    row: str  # "change #3" or "hold #3"
    store: str  # "change record" or "hold queue"
    open_status: str  # what the row stays as if it cannot be closed


def run_tool(
    tool_fn: Callable[..., Any], sent: dict[str, Any], decision: Decision, record: OpenRecord | None,
    write: Callable[..., None],
) -> Any:
    """Run an allowed call, then record how it went.

    `sent` is a copy of the arguments made for the tool, so it cannot alter what is logged. `write` writes the outcome
    line.
    """
    try:
        result = tool_fn(**sent)
    except BaseException as err:
        _record_raised(err, decision, record, write)
        raise
    _record_done(result, decision, record, write)
    return result


def _record_raised(error: BaseException, decision: Decision, record: OpenRecord | None, write: Callable[..., None]) -> None:
    """Never raises: the tool's own error is what the caller must see. Anything that fails is added to it as a note."""
    if record is not None:
        try:
            record.close("raised")
        except Exception as finish_err:
            error.add_note(f"recording the failure of {record.row} also failed ({finish_err}); it stays {record.open_status}")
            decision = replace(decision, reason=f"the tool raised, and the {record.store} could not be updated, so "
                                                f"{record.row} stays {record.open_status} until a person checks")
    if isinstance(error, (DocumentRefused, MemoryRefused, ReplyRefused, ReadBackFailed)):
        decision = replace(decision, reason=str(error))  # the guard's own words and numbers, never text
    try:
        write(decision, result="raised", error=type(error).__name__)
    except AuditError as log_err:
        error.add_note(f"the outcome could not be written to the audit log ({log_err})")


def _record_done(result: Any, decision: Decision, record: OpenRecord | None, write: Callable[..., None]) -> None:
    finish_error = None
    if record is not None:
        try:
            record.close("done")
        except Exception as err:
            finish_error = err
    line = decision
    if finish_error is not None:
        line = replace(decision, reason=f"the tool ran, but the {record.store} could not be updated, so "
                                        f"{record.row} stays {record.open_status} until a person checks")
    if isinstance(result, CheckedReply) and result.dropped:
        line = replace(line, reason=f"{line.reason}; unlisted fields dropped from the tool server's reply: "
                                    f"{result.dropped}")
    try:
        write(line, result="done", error=None if finish_error is None else type(finish_error).__name__)
    except AuditError as log_err:
        if finish_error is None:
            message = f"tool {decision.tool!r} DID run, but its outcome could not be written to the audit log: {log_err}"
            raise ToolRanError(message, decision, result) from log_err
        finish_error.add_note(f"the tool DID run, and the audit log could not be written either ({log_err})")
    if finish_error is not None:
        raise finish_error


@dataclass(frozen=True)
class Trail:
    """Writes the audit lines of one call, holding what is the same on each of them."""

    context: GuardContext
    client: str
    agent: str
    args: Any  # the guard's own copy when exact, else what the caller sent
    exact: bool
    trace_id: object

    def write(
        self, decision: Decision, at: datetime | None, *, event: str = "decision", change_id: int | None = None,
        result: str | None = None, error: str | None = None,
    ) -> None:
        self.context.audit.write(entry(
            at=at, event=event, client=self.client, agent=self.agent, tool=decision.tool,
            args=self.args if self.exact else None,
            args_exact=self.exact,
            args_repr=None if self.exact else safe_repr(self.args),
            action=decision.action,
            params=_loggable_params(decision, self.context) if self.exact else None,
            effect=None if decision.effect is None else decision.effect.value,
            outcome=decision.outcome.value,
            result=result,
            error=error,
            reason=decision.reason,
            hold_id=decision.hold_id,
            change_id=change_id,
            trace_id=self.trace_id,
            labels=decision.labels,
            measures=decision.measures,
        ))


def _loggable_params(decision: Decision, context: GuardContext) -> dict | None:
    if decision.action == DATA_ACTION and decision.params is not None:
        return _days_loggable_params(decision.params, context.settings.demand_read)
    if decision.action != SAVE_MEMORY_ACTION or decision.params is None:
        return decision.params
    rules = context.settings.memory
    listed = rules is not None and kind_problem(rules, decision.params.get("kind")) is None
    shown = (*READ_MEMORY_PARAMS, "kind") if listed else READ_MEMORY_PARAMS
    return {name: value if name in shown else NOT_LOGGED for name, value in decision.params.items()}


def _days_loggable_params(params: dict, rule: str | DemandRead) -> dict:
    """A read that can ask for the demand dataset keeps its filters in the parameters as they are only for the item and
    the site. Any other filter is the day count, or a copy of it, so it is written only as a whole number."""
    filters, dataset = params.get("filters"), params.get("dataset")
    if not isinstance(rule, DemandRead) or not isinstance(filters, dict):
        return params
    if isinstance(dataset, str) and dataset != rule.dataset:
        return params
    hidden = {name: NOT_LOGGED for name, value in filters.items()
              if name not in (rule.sku_filter, rule.site_filter) and type(value) is not int}
    return {**params, "filters": {**filters, **hidden}} if hidden else params


def own_args(args: object) -> tuple[Any, str | None]:
    """The guard's own copy of the arguments and None, or the caller's object and why it can never be run."""
    own, problem = exact_copy(args)
    if problem is None:
        return own, None
    return args, f"the arguments cannot be stored exactly in JSON, so the call is blocked: {problem}"


def safe_repr(value: object) -> str:
    try:
        return repr(value)
    except Exception as err:
        return f"<repr failed: {type(err).__name__}>"


def tool_name(tool: object) -> str:
    return tool if type(tool) is str else safe_repr(tool)


def read_clock(context: GuardContext | None) -> tuple[datetime | None, str | None]:
    """One reading of the guard's clock in UTC, or why there is none. Without a context there is no clock."""
    if context is None:
        return None, None
    try:
        now = context.clock()
        if isinstance(now, datetime) and now.utcoffset() is not None:
            return now.astimezone(timezone.utc), None
        problem = f"it did not return a time zone aware datetime, but {now!r}"
    except Exception as err:
        problem = f"it raised {type(err).__name__}: {err}"
    return None, f"the guard's clock cannot be used, so the call is blocked: {problem}"


def judge(
    mapping: AgentMapping, tool: str, args: Any, inexact: str | None, context: GuardContext | None,
    now: datetime | None, clock_problem: str | None,
) -> tuple[Decision, Proposal | Held | Reading | NoteRead | NoteSave | None]:
    """Every check that does not need the change record or the hold queue.

    A proposal comes back for a change still to be judged, Held for a call that passes and needs a person, Reading
    for a document whose text is still to be checked, NoteRead for notes still to be checked and NoteSave for a note
    still to be recorded.

    Exactness is judged after the limit checks, so those keep their specific reasons. A check that cannot cope with
    what was sent blocks the call instead of crashing, so it is still logged.
    """
    try:
        decision, proposal = _judge_limits(mapping, tool, args, context, now, clock_problem)
    except Exception as err:
        reason = inexact or f"the guard could not judge this call ({type(err).__name__}), so it is blocked"
        return Decision(Outcome.BLOCK, reason, tool_name(tool)), None
    if decision.outcome is not Outcome.BLOCK and inexact is not None:
        return blocked(decision, inexact), None
    return decision, proposal


def _judge_limits(
    mapping: AgentMapping, tool: str, args: Any, context: GuardContext | None, now: datetime | None,
    clock_problem: str | None,
) -> tuple[Decision, Proposal | Held | Reading | NoteRead | NoteSave | None]:
    decision = _translate(mapping, tool, args)
    if decision.allowed and clock_problem is not None:
        return blocked(decision, clock_problem), None
    if decision.allowed and decision.action == DATA_ACTION and context is not None:  # without one nothing runs
        return _judge_data_read(mapping.tools[tool], decision, args, context), None
    if decision.allowed and decision.action == DOCUMENT_ACTION:
        return _judge_document(decision, context, mapping.team)
    if decision.allowed and decision.action in (READ_MEMORY_ACTION, SAVE_MEMORY_ACTION):
        return _judge_memory(decision, context, mapping.team)
    if not _needs_limits(decision):
        return decision, None
    if decision.action == MESSAGE_ACTION:
        return _judge_message(decision, context)
    proposal = _propose(mapping.tools[tool], decision, context, now)
    if isinstance(proposal, str):
        return blocked(decision, proposal), None
    return decision, proposal


def _judge_data_read(tool: ToolMapping, decision: Decision, args: dict[str, Any], context: GuardContext) -> Decision:
    """A read reaches the tool server only for a known item and site, so no text can leave inside one.

    The refusals are fixed words: a reason reaches the agent and the trace server, so it never repeats a value.
    """
    names = context.settings.read_filters
    filters = tool.params.get("filters")
    if not isinstance(filters, dict) or names.sku not in filters or names.site not in filters:
        return blocked(decision, NO_READ_FILTER)
    sent = decision.params["filters"]
    refused = _days_refused(decision, context)
    if refused is not None:
        return refused
    if not _known_pair(context, sent.get(names.sku), sent.get(names.site)):
        return blocked(decision, READ_REFUSED)
    others = {**tool.params, "filters": {key: value for key, value in filters.items()
                                         if key not in (names.sku, names.site)}}
    if not all(_is_days(args[ref.name], context.settings.history_days) for ref in _arg_refs(others) if ref.name in args):
        return blocked(decision, READ_REFUSED)
    return decision


def _days_refused(decision: Decision, context: GuardContext) -> Decision | None:
    """A read of the demand dataset asks for one of the client's allowed day counts, or it is blocked.

    The reason names the list and never the value, which can be any text. The audit line keeps a value that is not a
    whole number out of the log whatever blocked the call (`loggable_args`).
    """
    setting = context.settings.demand_read
    if not isinstance(setting, DemandRead) or decision.params.get("dataset") != setting.dataset:
        return None
    sent = decision.params["filters"]
    days = sent.get(setting.days_filter)
    if type(days) is int and days in setting.allowed_days:
        return None
    reason = (f"a read of {setting.dataset} must ask for one of these numbers of days: "
              f"{', '.join(map(str, setting.allowed_days))}; any other is refused, so it is blocked")
    return blocked(decision, reason)


def _known_pair(context: GuardContext, sku: object, site: object) -> bool:
    """Exact text naming an item and site in the guard's data, one with a problem included."""
    return type(sku) is str and type(site) is str and (sku, site) in context.data.items


def _is_days(value: object, history_days: int) -> bool:
    return type(value) is int and 1 <= value <= history_days


@dataclass(frozen=True)
class Reading:
    """A listed document that may be asked for. Its text is checked when the tool returns it."""

    document: Document


def _judge_document(
    decision: Decision, context: GuardContext | None, team: str,
) -> tuple[Decision, Reading | None]:
    """Only a document on the client's reviewed list is asked for."""
    if context is None:
        return blocked(decision, f"{decision.action} needs the client's reviewed document list; none was given, so it "
                                 "is blocked"), None
    asked = decision.params.get("document_id")
    document = context.settings.documents.find(asked)
    if document is None:
        return blocked(decision, f"document {asked!r} is not on the client's reviewed list, so it is blocked"), None
    decision = replace(decision, measures={"document_id": document.document_id, "source": document.source,
                                           "team": team})
    return decision, Reading(document)


@dataclass(frozen=True)
class NoteRead:
    """The notes for one item and site may be asked for. They are checked when the tool returns them."""

    sku: str
    site: str
    team: str


@dataclass(frozen=True)
class NoteSave:
    """A note that passed the client's rules and is still to be marked and recorded."""

    sku: str
    site: str
    kind: str
    text: str = field(repr=False)
    team: str = ""


def _judge_memory(
    decision: Decision, context: GuardContext | None, team: str,
) -> tuple[Decision, NoteRead | NoteSave | None]:
    """The hard checks on a note call. What fails them is blocked, never held, and never reaches the tool server."""
    if context is None or context.settings.memory is None:
        return blocked(decision, f"{decision.action} needs the client's memory settings, which allow no notes or were "
                                 "not given, so it is blocked"), None
    params, rules = decision.params, context.settings.memory
    sku, site = params.get("item_id"), params.get("location_id")
    if not all(type(value) is str and value.strip() for value in (sku, site)):
        return blocked(decision, "item_id and location_id must be text that is not blank"), None
    if not _known_pair(context, sku, site):
        return blocked(decision, UNKNOWN_PAIR), None
    decision = replace(decision, measures={"team": team})
    if decision.action == READ_MEMORY_ACTION:
        return decision, NoteRead(sku, site, team)
    problem = kind_problem(rules, params.get("kind")) or note_text_problem(rules, params.get("text"))
    if problem is not None:
        return blocked(decision, problem), None
    return decision, NoteSave(sku, site, params["kind"], params["text"], team)


@dataclass(frozen=True)
class Held:
    """What the guard looked up for a message, which always needs a person. The decision carries its labels."""

    resolved: dict[str, Any]


def message_labels() -> list[dict[str, Any]]:
    """Why every message needs a named person. A safety stock change's labels come from guard/labels.py."""
    return [{"name": "supplier_message", "group": None, "outcome": HOLD, "numbers": {},
             "reason": "every supplier message waits until a named person approves its exact recipient and text"}]


def _judge_message(decision: Decision, context: GuardContext | None) -> tuple[Decision, Held | None]:
    """The hard checks on a message. What fails them is blocked and never reaches the queue."""
    if context is None:
        return blocked(decision, f"{decision.action} needs the client's supplier list and the hold queue; none were "
                                 "given, so it is blocked"), None
    params = decision.params
    supplier = context.suppliers.find(params.get("supplier_id"))
    problem = supplier if isinstance(supplier, str) else text_problem(params.get("subject"), params.get("body"))
    if problem is not None:
        return blocked(decision, problem), None
    labels = message_labels()
    reason = f"message to supplier {supplier.supplier_id} at {supplier.contact_email} needs a person: "
    reason += "; ".join(label["reason"] for label in labels)
    held = Held({"supplier_id": supplier.supplier_id, "contact_email": supplier.contact_email})
    return replace(decision, outcome=Outcome.HOLD, reason=reason, labels=labels), held


def _translate(mapping: AgentMapping, tool: str, args: dict[str, Any]) -> Decision:
    if type(tool) is not str:
        name = safe_repr(tool)
        return Decision(Outcome.BLOCK, f"the tool name {name} is not a string, so it is blocked", name)
    tool_mapping = mapping.tools.get(tool)
    if tool_mapping is None:
        reason = f"tool {tool!r} is not in the {mapping.agent} mapping; unmapped tools are blocked"
        return Decision(Outcome.BLOCK, reason, tool)
    action, effect = tool_mapping.action.name, tool_mapping.action.effect
    if not isinstance(args, dict):
        return Decision(Outcome.BLOCK, f"tool {tool!r}: arguments must be a mapping", tool, action, effect)
    uncovered = sorted(str(name) for name in set(args) - set(tool_mapping.args))
    if uncovered:
        reason = f"tool {tool!r} sent arguments the mapping does not cover: {', '.join(uncovered)}"
        return Decision(Outcome.BLOCK, reason, tool, action, effect)
    missing = sorted(name for name, optional in tool_mapping.args.items() if not optional and name not in args)
    if missing:
        reason = f"tool {tool!r} is missing required arguments: {', '.join(missing)}"
        return Decision(Outcome.BLOCK, reason, tool, action, effect)
    params = fill_params(tool_mapping.params, args)
    return Decision(Outcome.ALLOW, f"tool {tool!r} maps to {action} ({effect.value})", tool, action, effect, params)


def fill_params(template: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    filled = {}
    for key, value in template.items():
        if isinstance(value, ArgRef):
            if value.name in args:
                filled[key] = args[value.name]
        elif isinstance(value, dict):
            filled[key] = fill_params(value, args)
        else:
            filled[key] = value
    return filled


@dataclass(frozen=True)
class Proposal:
    """A safety stock change that passed every check which needs no change record."""

    sku: str
    site: str
    new_value: int
    item: Item
    band: Band
    run: str
    now: datetime
    reason: object = ""


def _needs_limits(decision: Decision) -> bool:
    return decision.allowed and decision.effect is not Effect.READ


def _propose(
    tool: ToolMapping, decision: Decision, context: GuardContext | None, now: datetime | None,
) -> Proposal | str:
    """Every check that does not need the change record. Returns the reason to block, or the proposal."""
    action, params = decision.action, decision.params
    if action not in ACTIONS_WITH_LIMITS:
        return f"{action} has no limits built yet, so it is blocked until it has limits of its own"
    if context is None:
        return f"{action} needs the guard's planning data, client settings and change record; none were given, so it is blocked"
    try:
        run = run_id(now, context.settings.run_length)
    except ValueError as err:
        return f"the guard cannot place this call in a planning run: {err}"
    today: date = now.date()  # the reading is already in UTC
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
    problem = _label_data_problem(item)
    if problem is not None:
        return f"{sku} at {site} cannot be judged: {problem}"
    problem = _linked_values_problem(tool, params, item, context.settings, new_value)
    if problem is not None:
        return f"{sku} at {site}: {problem}"
    return Proposal(sku, site, new_value, item, band, run, now, params.get("reason"))


def _label_data_problem(item: Item) -> str | None:
    """None if the item has what the labels need. The loader reports these too; this is for data built another way."""
    if item.abc_class not in ABC_CLASSES:
        return f"its ABC class {item.abc_class!r} is missing or not A, B or C"
    if item.unit_cost is None or not 0 < item.unit_cost < float("inf"):
        return f"its unit cost {item.unit_cost!r} is missing or not a number above 0"
    if len(item.daily_demand) < YEAR_DAYS:
        return f"it has fewer than {YEAR_DAYS} days of demand history"
    if item.promo_free is None or len(item.promo_free) != YEAR_DAYS:
        return "its promotion and event flags for the last 365 days are missing"
    if item.older_demand is not None and len(item.older_demand) != HALF_YEAR_DAYS:
        return f"its demand a year earlier is not {HALF_YEAR_DAYS} days long"
    return None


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


def reviews_open_at(conn: sqlite3.Connection, client: str, team: str, at: datetime) -> list[Review]:
    """The reviews of `team` that were open at `at`, read on `conn`, which is the change's own connection.

    A missing table, a wrong version or any unreadable row raises ReviewError. The tests replace this one function
    (guard/tests/review_scope.py).
    """
    return open_at(read_reviews(conn, client), team, at)


def assess(
    context: GuardContext, p: Proposal, state: RecordState, decision: Decision, *, agent: str, team: str,
    conn: sqlite3.Connection, asked_at: datetime | None = None,
) -> tuple[Decision, int | None]:
    """The verdict on a change against the change record, and the current level it was judged from.

    The limits come first: a change that breaks one is blocked and never held, so nobody can approve past a limit. Then
    every group it falls in. A hold label, or no group at all, holds it. The demand-read and outside-read lookups use the
    audit log, never anything the agent said. The reason check uses the stored reason text and the guard's own numbers.
    `asked_at` is None when the change is first judged, and the hold's created_at when an approval is checked again.
    `conn` is the connection the change record was read on, in the same transaction: the reviews are read on it too, as
    they stood at `asked_at`, so a review that closes at the same moment is either wholly before or wholly after. A
    review that is closed does not count at first judging. When an approval is checked again, it counts as it stood.
    """
    verdict = _decide(p, state)
    if not verdict.allowed:
        return blocked(decision, verdict.reason), None
    current = verdict.old_value
    costs = context.data.unit_costs
    before, unknown_raises = _run_value(state.run_raises, costs)
    cut_before, unknown_cuts = _run_value(state.run_cuts, costs)
    for moves, unknown, this_is_one in (("raises", unknown_raises, p.new_value > current),
                                        ("cuts", unknown_cuts, p.new_value < current)):
        if unknown and this_is_one:
            return blocked(decision, f"{p.sku} at {p.site}: this run already has {moves} on SKUs whose unit cost the guard "
                                     f"does not have ({', '.join(unknown)}), so the run's total cannot be added up"), None
    item, band = p.item, p.band
    approved_at = asked_at  # None at first judging: no outside read is then too late to count
    asked_at = p.now if asked_at is None else asked_at
    setting = context.settings.demand_read
    if setting != NOT_REQUIRED and not isinstance(setting, DemandRead):
        return blocked(decision, f"demand_read setting {setting!r} cannot be used, so the change is blocked"), None
    try:
        demand_read, hours, min_days = _demand_read_fact(context, p, agent, asked_at)
        outside = _outside_documents_read(context, conn, agent, team, asked_at, approved_at)
    except AuditError as err:
        return blocked(decision, f"the audit log cannot be read, so the change is blocked: {err}"), None
    reviews = reviews_open_at(conn, context.settings.client, team, asked_at)
    if approved_at is None:  # a review that was closed covers nothing at first judging, whatever the clock reads
        reviews = [review for review in reviews if review.closed_at is None]
    facts = measure(
        abc_class=item.abc_class, unit_cost=item.unit_cost, current_level=current, new_value=p.new_value, floor=band.floor,
        protection_window=band.window, shelf_life_demand=band.shelf_life_demand,
        planning_average=item.planning_avg_demand, daily_demand=item.daily_demand, older_demand=item.older_demand,
        promo_free=item.promo_free, raised_before=state.raised_before, run_raise_value_before=before,
        run_cut_value_before=cut_before,
        days_since_last_change=(None if state.last_started_at is None
                                else (p.now - state.last_started_at) / timedelta(days=1)),
        min_days_between_changes=context.settings.min_days_between_changes,
        demand_read=demand_read, demand_read_hours=hours, demand_read_min_days=min_days,
        outside_documents=outside, outside_hold_hours=context.settings.documents.outside_hold_hours,
        in_review=any((p.sku, p.site) in review.pairs for review in reviews),
        open_reviews=tuple((review.id, tuple(review.pairs)) for review in reviews),
    )
    long_reason = too_long(p.reason)
    blank = False if long_reason else blank_reason(p.reason)
    unmatched, no_number = (), False
    if not long_reason and not blank:
        known = _known_numbers(context, p, current, facts, band)
        unmatched = tuple(unmatched_numbers(p.reason, p.sku, p.site, known)[:MAX_UNMATCHED])
        no_number = not has_matched_number(p.reason, p.sku, p.site, known)
    facts = replace(facts, reason_too_long=long_reason, reason_blank=blank, unmatched_reason_numbers=unmatched,
                    reason_has_no_number=no_number)
    labels = fired_labels(facts, context.settings.label_cutoffs)
    held = hold_labels(labels)
    what = "a person has to approve it" if held else "automatic"
    reason = f"{verdict.reason}; {what}: " + "; ".join(f"{label['name']}: {label['reason']}" for label in held or labels)
    outcome = Outcome.HOLD if held else Outcome.ALLOW
    return replace(decision, outcome=outcome, reason=reason, labels=labels, measures=facts.measures()), current


def _run_value(moves: tuple[Move, ...], costs: dict) -> tuple[float | None, list[str]]:
    """The stock value of these changes, or None and the SKUs whose unit cost is not known.

    A change counts at the value it had when it was made. Only one made before the record kept that value is valued at
    today's unit cost.
    """
    unknown = sorted({sku for sku, _, _, value in moves if value is None and sku not in costs})
    if unknown:
        return None, unknown
    return round(sum(stock_value(new - old, costs[sku]) if value is None else value for sku, old, new, value in moves), 9), []


def _known_numbers(context: GuardContext, p: Proposal, current: int, facts, band: Band) -> KnownNumbers:
    """The numbers of the guard's own data and of this proposal that a reason may name."""
    item = p.item
    interval = context.settings.interval_for(item.channel)
    formula = context.settings.linked_values.get("reorder_point")
    current_reorder = new_reorder = None
    if formula is not None:
        current_reorder = linked_value(formula, current, item.planning_avg_demand, item.lead_time_days, interval)
        new_reorder = linked_value(formula, p.new_value, item.planning_avg_demand, item.lead_time_days, interval)
    return known_for_change(
        current_level=current, new_value=p.new_value, planning_average=item.planning_avg_demand,
        last_year_average=facts.average_daily_demand, window_averages=window_averages(item.daily_demand),
        year_earlier_average=facts.year_earlier_average, lead_time_days=item.lead_time_days,
        current_reorder=current_reorder, new_reorder=new_reorder,
        lead_time_demand=item.planning_avg_demand * item.lead_time_days, floor=band.floor, cap=band.cap,
        protection_window=band.window, unit_cost=item.unit_cost, value_moved=facts.value_moved,
        service_target=item.service_target,
    )


def _demand_read_fact(
    context: GuardContext, p: Proposal, agent: str, asked_at: datetime,
) -> tuple[bool | None, int | None, int | None]:
    """Whether the read was found, the window in hours and the fewest days a read must cover.

    True or False when the client requires a demand read, else None. Does not read the log when not required."""
    setting = context.settings.demand_read
    if setting == NOT_REQUIRED:
        return None, None, None
    found = _found_demand_read(context, setting, p, agent, asked_at)
    return found, setting.max_age_hours, setting.min_days


def _found_demand_read(
    context: GuardContext, setting: DemandRead, p: Proposal, agent: str, asked_at: datetime,
) -> bool:
    """True if the audit log has a matching completed demand read for this agent, item and site.

    The log is read from its newest line back, in real times. A read counts only if no LATER line of the file has a real
    time more than CLOCK_TOLERANCE earlier than the read's: parallel calls write a little out of order, but a clock that
    ran ahead and was put right leaves later lines that are far earlier. A later line that cannot be read, or has no
    usable time, rules out every older read, so the search stops there with "not read". Stopping early is the safe side.
    """
    offset = timedelta(days=context.audit.clock_offset_days)
    earliest = asked_at - offset - timedelta(hours=setting.max_age_hours)
    latest = asked_at - offset
    lowest: datetime | None = None  # the earliest real time among the lines after the one being looked at
    with closing(context.audit.entries_back_to(earliest, real_time=True, unusable=True)) as entries:
        for at, line in entries:
            if at is None:
                return False
            if _is_demand_read(line, context, setting, p, agent, at, latest, earliest):
                if lowest is None or lowest >= at - CLOCK_TOLERANCE:
                    return True
            lowest = at if lowest is None else min(lowest, at)
    return False


def _is_demand_read(
    line: dict, context: GuardContext, setting: DemandRead, p: Proposal, agent: str, at: datetime,
    asked_at: datetime, earliest: datetime,
) -> bool:
    """A demand read counts only when every condition in the rule holds."""
    if line.get("event") != "outcome" or line.get("result") != "done":
        return False
    if line.get("action") != "ReadData":
        return False
    if line.get("client") != context.settings.client or line.get("agent") != agent:
        return False
    if line.get("clock_offset_days") != context.audit.clock_offset_days:
        return False
    params = line.get("params")
    if not isinstance(params, dict) or params.get("dataset") != setting.dataset:
        return False
    filters = params.get("filters")
    if not isinstance(filters, dict):
        return False
    if not _same(filters.get(setting.sku_filter), p.sku) or not _same(filters.get(setting.site_filter), p.site):
        return False
    if not _covers(filters.get(setting.days_filter), setting.min_days):
        return False
    return earliest <= at <= asked_at + CLOCK_TOLERANCE  # a clock a little ahead of the asking one stamped it


def _covers(days: object, min_days: int) -> bool:
    """One read on its own asked for enough days. Anything but a whole number does not count, and reads do not add up."""
    return type(days) is int and days >= min_days


def _same(value: object, expected: object) -> bool:
    return type(value) is type(expected) and value == expected


def _outside_documents_read(
    context: GuardContext, conn: sqlite3.Connection, agent: str, team: str, asked_at: datetime, until: datetime | None,
) -> list[str]:
    """The outside documents to name to a person, saying which came through a saved note."""
    reads = _outside_reads(context, conn, agent, team, asked_at, until)
    return sorted({document + (THROUGH_A_NOTE if through_note else "") for document, through_note in reads})


def _outside_reads(
    context: GuardContext, conn: sqlite3.Connection, agent: str, team: str, asked_at: datetime, until: datetime | None,
) -> set[tuple[str, bool]]:
    """What this agent or its team was allowed to read since the window before `asked_at` began: each outside document's
    ID, and whether it arrived through a saved note. Both sources are read, and anything either shows counts.

    Unlike the demand read, a line that is missed here lets a change run. So an allowed read counts, whatever happened
    next, real times are compared, and there is no upper limit unless `until` is given. The table is read on `conn`, the
    caller's own connection. A read that is in neither source cannot be found: whoever can write both can remove it.
    """
    hours = context.settings.documents.outside_hold_hours
    if hours is None:
        return set()
    offset = timedelta(days=context.audit.clock_offset_days)
    earliest = asked_at - offset - timedelta(hours=hours)
    latest = None if until is None else until - offset
    return _table_reads(context, conn, agent, team, earliest, latest) | _log_reads(context, agent, team, earliest, latest)


def _table_reads(
    context: GuardContext, conn: sqlite3.Connection, agent: str, team: str, earliest: datetime, latest: datetime | None,
) -> set[tuple[str, bool]]:
    """The reads the outside reads table shows for this agent or its team, in the window."""
    found: set[tuple[str, bool]] = set()
    for row in read_record.read_outside(conn, context.settings.client, earliest):
        if row.read_at < earliest or (latest is not None and row.read_at > latest):
            continue
        if _named(row.agent, agent) or _named(row.team, team):
            found.add((row.document_id, row.through_note))
    return found


def _log_reads(
    context: GuardContext, agent: str, team: str, earliest: datetime, latest: datetime | None,
) -> set[tuple[str, bool]]:
    """The reads the audit log shows. A line that cannot be read may be one, so it counts; one with no usable time too."""
    found: set[tuple[str, bool]] = set()
    with closing(context.audit.entries_back_to(earliest, real_time=True, unusable=True)) as entries:
        for at, line in entries:
            if line is None:
                found.add((UNREADABLE_LINE, False))
            elif at is None:
                found |= _lines_reads(line, context.settings.client, agent, team)
            elif at >= earliest and (latest is None or at <= latest):
                found |= _lines_reads(line, context.settings.client, agent, team)
    return found


def _lines_reads(line: dict, client: str, agent: str, team: str) -> set[tuple[str, bool]]:
    """What one line says this agent or its team read from outside: an allowed document read, unless the line says the
    document was internal, or a read of a marked note.

    A line that is such a read but has no usable client, or names neither this agent nor a team it can rule out, counts
    as ours: the line is damaged, and a damaged line must not hide a read.
    """
    what = (line.get("event"), line.get("outcome"), line.get("action"))
    measures = _line_measures(line)
    if what not in (("decision", "allow", DOCUMENT_ACTION), (NOTE_READ_EVENT, "allow", READ_MEMORY_ACTION)):
        return set()
    if not _may_be_ours(line, measures, client, agent, team):
        return set()
    if what[0] == "decision":
        return set() if measures.get("source") == INTERNAL else {(_read_id(line), False)}
    ids = measures.get("document_ids")
    ids = [name for name in ids if isinstance(name, str) and name] if isinstance(ids, list) else []
    return {(name, True) for name in ids or ["(unknown document)"]}


def _may_be_ours(line: dict, measures: dict, client: str, agent: str, team: str) -> bool:
    line_client = line.get("client")
    if not isinstance(line_client, str):
        return True
    if line_client != client:
        return False
    line_team = measures.get("team")
    return _named(line.get("agent"), agent) or _named(line_team, team) or not isinstance(line_team, str)


def _line_measures(line: dict) -> dict:
    measures = line.get("measures")
    return measures if isinstance(measures, dict) else {}


def _named(value: object, name: str) -> bool:
    return isinstance(value, str) and same_name(value, name)


def _read_id(line: dict) -> str:
    document_id = _line_measures(line).get("document_id")
    return document_id if isinstance(document_id, str) and document_id else "(unknown document)"


def _decide(p: Proposal, state: RecordState) -> Verdict:
    """The limit checks that need the change record."""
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


def blocked(decision: Decision, reason: str) -> Decision:
    return replace(decision, outcome=Outcome.BLOCK, reason=reason)


def unlogged(decision: Decision, error: AuditError) -> Decision:
    return blocked(decision, f"the audit log could not be written, so the call is blocked: {error}")
