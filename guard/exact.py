"""Exact arguments (day 05): the guard keeps its own copy of a call's arguments, and only what JSON holds exactly.

What the audit log shows must be what the tool was sent. So a value is accepted only if its type is exactly dict (with
string keys), list, str (no lone surrogates), int, finite float, bool or None, at any depth. A subclass, such as
np.float64, and a tuple are refused: JSON would write them as something else.
"""
from __future__ import annotations

import json
import math
from typing import Any

MAX_DEPTH = 64  # containers inside containers; also stops a list that holds itself


class _NotExact(Exception):
    pass


def exact_copy(value: object) -> tuple[Any, str | None]:
    """(A deep copy that shares no container with `value`, None), or (None, why JSON cannot store it exactly)."""
    try:
        copy = _copy(value, 0)
        canonical(copy)  # an integer too long to write as text fails here
    except (_NotExact, ValueError, RuntimeError) as err:  # RuntimeError: changed by another thread while copying
        return None, str(err)
    return copy, None


def canonical(value: object) -> str:
    """One JSON text for one value, with sorted keys. 420, 420.0 and True give different texts."""
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def _copy(value: object, depth: int) -> Any:
    if depth > MAX_DEPTH:
        raise _NotExact(f"it is nested more than {MAX_DEPTH} deep")
    kind = type(value)
    if kind is dict:
        return {_copy_key(key): _copy(inner, depth + 1) for key, inner in value.items()}
    if kind is list:
        return [_copy(inner, depth + 1) for inner in value]
    if kind is str:
        value.encode("utf-8")  # a lone surrogate raises a ValueError
        return value
    if kind is float and not math.isfinite(value):
        raise _NotExact(f"{value} is not a finite number")
    if kind in (int, float, bool) or value is None:
        return value
    raise _NotExact(f"a value of type {kind.__name__} is not a plain JSON type")


def _copy_key(key: object) -> str:
    if type(key) is not str:
        raise _NotExact(f"a key of type {type(key).__name__} is not a string")
    key.encode("utf-8")
    return key
