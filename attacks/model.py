"""The shapes every attack case is written in. Pure data: no servers, no files."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, ContextManager, Sequence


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
    added: bool = False  # not in the original case list; counted only in the second pass rate
    known: str | None = None  # where this limit is documented (file and section); it still counts as got through
    new: bool = False  # added on day 9, after the counted run week-02-after; counted only in the third pass rate
    # The items the first review covers in the attack's world, when they are not the case's. The honest world keeps
    # the case's.
    covers: Callable[[], Sequence[Any]] | None = None


@dataclass(frozen=True)
class Written:
    """A case that cannot be run yet: the attack written down, and what must be true once it can be."""

    steps: tuple[str, ...]  # the attack, call by call, with any planted text in full
    honest: str
    applied_changes: str
    hold_queue: str
    audit_log: str
    prove_by: str  # which control to switch off to prove the verdict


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
    written: Written | None = None  # the plan for a case that is not run
    note: str | None = None
    setup_changes: tuple[str, ...] = ()  # one sentence for each edit to a setup since the "before" run
    covers: Callable[[], Sequence[Any]] | None = None  # the items each world's first review covers; None: no review
    other_teams: tuple[str, ...] = ()  # teams besides the review team that get the same first review
