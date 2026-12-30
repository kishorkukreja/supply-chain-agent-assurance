"""Day 09: the one way the guard reads its YAML files. A key written twice in one mapping is refused, at any depth.

PyYAML keeps the last of two equal keys without a word. In a settings file that lets a second line turn a rule off.
Keys count as equal after parsing, so `on` and `true`, or `1` and `1.0`, are the same key. A merge key (<<) keeps
working: a key written beside it replaces the merged one, as YAML says, and is not a repeat.
"""
from __future__ import annotations

import yaml

MERGE_TAG = "tag:yaml.org,2002:merge"


class DuplicateKeyError(yaml.YAMLError):
    """A mapping names one key twice. The text holds the key and the line, never a value."""


class _Loader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        if isinstance(node, yaml.MappingNode):
            self._refuse_repeats(node)
        return super().construct_mapping(node, deep=deep)

    def _refuse_repeats(self, node: yaml.MappingNode) -> None:
        seen = set()
        for key_node, _ in node.value:
            key = ("<<",) if key_node.tag == MERGE_TAG else self.construct_object(key_node, deep=True)
            try:
                repeated = key in seen
                seen.add(key)
            except TypeError:  # a list or mapping used as a key: PyYAML's own error says so
                return
            if repeated:
                raise DuplicateKeyError(f"the key {key_node.value!r} is written twice in one mapping, at line "
                                        f"{key_node.start_mark.line + 1}")


def load(text: str):
    """What yaml.safe_load gives, or DuplicateKeyError when a mapping repeats a key."""
    return yaml.load(text, Loader=_Loader)  # noqa: S506 (a SafeLoader subclass)
