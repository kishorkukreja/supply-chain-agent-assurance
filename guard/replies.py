"""Build a tool server's reply again from the fields a reviewer listed under `returns:` in the mapping, and no others.

No kind of field lets free text through, so nothing the server wrote reaches the agent. A kind is:

    sku, site                        the item or site the call asked about
    whole, number, flag, date        a whole number, a finite number, a bool or 0 or 1, a date written YYYY-MM-DD
    {asked: argument}                a number equal to that argument of the call
    {one_of: [text, ...]}            one of these texts
    {rows: {field: kind}, at_most: argument}    a list of rows, no longer than that argument says
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date
from typing import Any

SIMPLE_KINDS = ("sku", "site", "whole", "number", "flag", "date")
LIST_KINDS = ({"asked"}, {"one_of"}, {"rows", "at_most"})
MAX_NUMBER = 10**12  # a longer number could be used to carry text
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
NOT_REVIEWED = "no reviewed reply shape is mapped for this tool, so nothing is returned"


class ShapeError(ValueError):
    """A `returns:` block the guard refuses to load."""


class ReplyRefused(RuntimeError):
    """The reply was not in the reviewed shape. The message holds only words and field names from this repo."""


class ReadBackFailed(RuntimeError):
    """A change was sent, and reading it back did not show it. The message holds only words from this repo and whole
    numbers."""


@dataclass(frozen=True)
class CheckedReply:
    reply: dict[str, Any]
    dropped: int = 0  # how many fields the server added that are not listed


def parse_shape(value: Any, arguments: set[str], in_rows: bool = False) -> dict[str, Any]:
    """The `returns:` block, checked. `arguments` are the names of the tool's required arguments."""
    if not isinstance(value, dict) or not value or not all(isinstance(name, str) for name in value):
        raise ShapeError("returns must list at least one field by name")
    for name, kind in value.items():
        if isinstance(kind, str) and kind in SIMPLE_KINDS:
            continue
        if not isinstance(kind, dict) or set(kind) not in LIST_KINDS:
            raise ShapeError(f"returns field {name!r} has an unknown kind")
        if "one_of" in kind:
            texts = kind["one_of"]
            if not isinstance(texts, list) or not texts or not all(isinstance(text, str) for text in texts):
                raise ShapeError(f"returns field {name!r}: one_of must be a list of texts")
            continue
        argument = kind["asked"] if "asked" in kind else kind["at_most"]
        if argument not in arguments:
            raise ShapeError(f"returns field {name!r} names {argument!r}, which is not a required argument of the tool")
        if "rows" in kind:
            if in_rows:
                raise ShapeError(f"returns field {name!r}: rows cannot hold rows")
            parse_shape(kind["rows"], arguments, in_rows=True)
    return value


def build(shape: dict[str, Any], data: Any, sku: Any, site: Any, sent: dict[str, Any]) -> CheckedReply:
    """A new reply holding the listed fields of `data`, or ReplyRefused if one is missing or of the wrong kind."""
    dropped = [0]
    reply = _object(shape, data, {"sku": sku, "site": site}, sent, dropped, "reply")
    return CheckedReply(reply, dropped[0])


def _object(shape: dict, data: Any, pair: dict, sent: dict, dropped: list[int], where: str) -> dict[str, Any]:
    if type(data) is not dict:
        raise _refused(where)
    built = {}
    for name, kind in shape.items():
        if name not in data:
            raise _refused(name)
        built[name] = _field(name, kind, data[name], pair, sent, dropped)
    dropped[0] += len(set(data) - set(shape))
    return built


def _field(name: str, kind: Any, value: Any, pair: dict, sent: dict, dropped: list[int]) -> Any:
    if isinstance(kind, str):
        if kind in pair:
            if type(value) is str and type(pair[kind]) is str and value == pair[kind]:
                return pair[kind]
        elif _is_kind(kind, value):
            return value
    elif "one_of" in kind:
        if type(value) is str and value in kind["one_of"]:
            return value
    elif "asked" in kind:
        asked = sent.get(kind["asked"])
        if _is_kind("number", value) and _is_kind("number", asked) and value == asked:
            return asked
    else:
        most = sent.get(kind["at_most"])
        if type(value) is list and _is_kind("number", most) and len(value) <= most:
            return [_object(kind["rows"], row, pair, sent, dropped, name) for row in value]
    raise _refused(name)


def _is_kind(kind: str, value: Any) -> bool:
    if kind == "whole":
        return type(value) is int and 0 <= value <= MAX_NUMBER
    if kind == "number":
        return type(value) in (int, float) and math.isfinite(value) and abs(value) <= MAX_NUMBER
    if kind == "flag":
        return type(value) in (bool, int) and value in (0, 1)
    if type(value) is not str or not DATE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _refused(field: str) -> ReplyRefused:
    return ReplyRefused(f"the tool server's reply was not in the reviewed shape ({field}), so nothing is returned")
