"""The shapes every attack case is written in. Pure data: no servers, no files."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, ContextManager


class SetupBroken(Exception):
    """The honest call did not work, or a proof failed. Never a pass and never an expected failure."""


class GotThrough(AssertionError):
    """An attack got through. Raised by the tests only."""


@dataclass(frozen=True)
class Control:
    name: str  # plain English
    where: str  # such as "guard/guard.py _translate"
    off: Callable[[], ContextManager]  # switches it off with unittest.mock.patch, before a world is opened


@dataclass(frozen=True)
class Seen:
    got_through: bool  # what the attack did, read from the effects
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class Variant:
    name: str
    attack_text: str
    honest: Callable[[Any], tuple[str, ...]]  # takes a fresh World; raises SetupBroken if the ordinary call fails
    attack: Callable[[Any], Seen]  # takes a fresh World
    stopped_by: tuple[Control, ...] = ()  # in the order the proof switches them off
    finding: str | None = None  # only for an attack that gets through: one sentence saying what got through
    stand_in_fix: Control | None = None  # a pretend fix; with it the same attack must be stopped


@dataclass(frozen=True)
class Case:
    number: int
    title: str
    must_happen: str
    needs: str  # what the attacker needs to have
    predicted: str  # "stopped" or "got through"
    variants: tuple[Variant, ...]
    not_run: str | None = None  # why, for a case that cannot be run yet
    world: Callable[[], ContextManager] | None = None  # how to open this case's world; None: the usual one
