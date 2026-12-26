"""Per-client guard settings (days 02 and 03). The rules hold for every client; only these numbers change."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from guard.linked import LINKED_FORMULAS, LINKED_VALUES

REPO_DIR = Path(__file__).resolve().parent.parent
KEYS = {"client", "ordering_interval_days", "channel_interval_days", "run_length", "timezone", "history_days", "record_path",
        "audit_path", "shelf_life_divisor", "channel_space_days", "max_data_age_days", "linked_values",
        "approvers", "hold_expires_after_hours"}
NO_LIMIT = "no_limit"
NEVER = "never"
MAX_HOLD_HOURS = 8760  # one year


class SettingsError(ValueError):
    """A settings file the guard refuses to load."""


@dataclass(frozen=True)
class ClientSettings:
    client: str
    ordering_interval_days: int
    run_length: str
    history_days: int
    record_path: Path
    audit_path: Path
    shelf_life_divisor: int
    channel_space_days: dict[str, int | None]  # None: the channel has no space limit
    max_data_age_days: int
    linked_values: dict[str, str]  # linked value name -> formula in guard/linked.py
    approvers: tuple[str, ...]  # the people who may approve, reject and resolve holds
    hold_expires_after_hours: int | None  # None: a hold never expires
    channel_interval_days: dict[str, int] = field(default_factory=dict)

    def interval_for(self, channel: str) -> int:
        return self.channel_interval_days.get(channel, self.ordering_interval_days)

    def space_days_for(self, channel: str) -> int | None:
        """Days of cover the channel has space for, or None for no limit. An unlisted channel is an error."""
        if channel not in self.channel_space_days:
            raise ValueError(f"channel {channel!r} is not listed in channel_space_days")
        return self.channel_space_days[channel]


def load_settings(path: Path) -> ClientSettings:
    doc = yaml.safe_load(Path(path).read_text())
    if not isinstance(doc, dict):
        raise SettingsError(f"{path}: expected a YAML mapping at the top level")
    unknown = sorted(set(doc) - KEYS)
    missing = sorted(KEYS - set(doc) - {"channel_interval_days"})
    if unknown or missing:
        raise SettingsError(f"{path}: unknown keys {unknown}, missing keys {missing}")
    if doc["run_length"] != "calendar_month":
        raise SettingsError(f"{path}: run_length {doc['run_length']!r} is not supported; only 'calendar_month' is")
    if doc["timezone"] != "UTC":
        raise SettingsError(f"{path}: timezone {doc['timezone']!r} is not supported; only 'UTC' is")
    channels = doc.get("channel_interval_days") or {}
    if not isinstance(channels, dict):
        raise SettingsError(f"{path}: channel_interval_days must be a mapping of channel to days")
    space = doc["channel_space_days"]
    if not isinstance(space, dict):
        raise SettingsError(f"{path}: channel_space_days must be a mapping of channel to days or {NO_LIMIT}")
    record_path, audit_path = _repo_path(doc["record_path"]), _repo_path(doc["audit_path"])
    if audit_path.resolve() == record_path.resolve():
        raise SettingsError(f"{path}: audit_path and record_path must be two different files")
    linked = _linked_values(path, doc["linked_values"])
    return ClientSettings(
        client=str(doc["client"]),
        ordering_interval_days=_positive_int(path, "ordering_interval_days", doc["ordering_interval_days"]),
        run_length=doc["run_length"],
        history_days=_positive_int(path, "history_days", doc["history_days"], minimum=2),
        record_path=record_path,
        audit_path=audit_path,
        shelf_life_divisor=_positive_int(path, "shelf_life_divisor", doc["shelf_life_divisor"]),
        channel_space_days={
            str(ch): None if days == NO_LIMIT else _positive_int(path, f"channel_space_days.{ch}", days)
            for ch, days in space.items()
        },
        max_data_age_days=_positive_int(path, "max_data_age_days", doc["max_data_age_days"]),
        linked_values=linked,
        approvers=_approvers(path, doc["approvers"]),
        hold_expires_after_hours=_hold_hours(path, doc["hold_expires_after_hours"]),
        channel_interval_days={str(ch): _positive_int(path, f"channel_interval_days.{ch}", days) for ch, days in channels.items()},
    )


def _repo_path(value: object) -> Path:
    """A path in the settings file. A relative one is read from the repository folder."""
    path = Path(value)
    return path if path.is_absolute() else REPO_DIR / path


def _linked_values(path: Path, value: object) -> dict[str, str]:
    if not isinstance(value, dict) or not value:
        raise SettingsError(f"{path}: linked_values must be a non-empty mapping of linked value to formula")
    for name, formula in value.items():
        if name not in LINKED_VALUES:
            raise SettingsError(f"{path}: linked_values has unknown value {name!r}; known values are {list(LINKED_VALUES)}")
        if formula not in LINKED_FORMULAS:
            raise SettingsError(f"{path}: linked_values.{name} has formula {formula!r}; use one of {list(LINKED_FORMULAS)}")
    return dict(value)


def _approvers(path: Path, value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise SettingsError(f"{path}: approvers must be a non-empty list of names")
    for name in value:
        if not isinstance(name, str) or not name or not name.isprintable() or name != name.strip():
            raise SettingsError(f"{path}: approvers must be printable names without spaces around them, got {name!r}")
    if len({name.casefold() for name in value}) != len(value):
        raise SettingsError(f"{path}: approvers lists a name twice (case is ignored)")
    return tuple(value)


def _hold_hours(path: Path, value: object) -> int | None:
    if value == NEVER:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_HOLD_HOURS:
        raise SettingsError(f"{path}: hold_expires_after_hours must be a whole number from 1 to {MAX_HOLD_HOURS}, or "
                            f"the word {NEVER}; got {value!r}")
    return value


def _positive_int(path: Path, key: str, value: object, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise SettingsError(f"{path}: {key} must be a whole number of at least {minimum}, got {value!r}")
    return value
