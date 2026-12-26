"""Day 05: only arguments that JSON holds exactly are accepted, and the guard gets a copy of its own."""
from enum import IntEnum

import numpy as np
import pytest

from guard.exact import MAX_DEPTH, canonical, exact_copy


class Level(IntEnum):
    HIGH = 3


class Text(str):
    pass


class Table(dict):
    pass


def nested(depth: int):
    value = []
    for _ in range(depth):
        value = [value]
    return value


def itself():
    value = []
    value.append(value)
    return value


def repr_or_name(value):
    """A test id: pytest's own cannot print a very long integer."""
    return "long int" if type(value) is int and value > 10**100 else None


@pytest.mark.parametrize("value", [
    {}, [], "", "naïve \U0001F600", 0, -7, 10**100, 420.0, -0.0, True, None,
    {"a": [1, 2.5, {"b": None, "c": "x"}]}, nested(MAX_DEPTH),
])
def test_plain_json_values_are_copied_as_they_are(value):
    copy, problem = exact_copy(value)
    assert problem is None
    assert copy == value and type(copy) is type(value)


def test_copy_shares_no_container_with_the_original():
    original = {"a": [{"b": [1]}]}
    copy, _ = exact_copy(original)
    original["a"][0]["b"].append(2)
    original["new"] = 1
    assert copy == {"a": [{"b": [1]}]}


@pytest.mark.parametrize("value, why", [
    (np.float64(420.0), "float64"), (np.int64(1), "int64"), (np.bool_(True), "bool"), (np.str_("x"), "str_"),
    (Level.HIGH, "Level"), (Text("x"), "Text"), (Table(), "Table"),
    ((1, 2), "tuple"), ({1}, "set"), (b"x", "bytes"), (object(), "object"),
    (float("nan"), "finite"), (float("inf"), "finite"), (float("-inf"), "finite"),
    ({1: "x"}, "key of type int"), ({Text("a"): 1}, "key of type Text"),
    ("\ud800", "surrogate"), ({"\udfff": 1}, "surrogate"), ("\ud83d\ude00", "surrogate"),
    (nested(MAX_DEPTH + 1), "deep"), (nested(100_000), "deep"), (itself(), "deep"),
    (10**5000, "digits"),
], ids=repr_or_name)
def test_anything_json_would_change_or_cannot_write_is_refused(value, why):
    for wrapped in (value, {"a": [value]}):
        copy, problem = exact_copy(wrapped)
        assert copy is None and why in problem


def test_canonical_text_tells_apart_values_that_compare_equal():
    assert len({canonical(value) for value in (420, 420.0, True, 1, 1.0, "1", None)}) == 7


def test_canonical_text_does_not_depend_on_key_order():
    assert canonical({"b": 1, "a": {"d": "é", "c": 2}}) == canonical({"a": {"c": 2, "d": "é"}, "b": 1})
    assert canonical({"b": [2, 1], "a": "é"}) == '{"a":"\\u00e9","b":[2,1]}'


def test_canonical_refuses_nan():
    with pytest.raises(ValueError):
        canonical(float("nan"))
