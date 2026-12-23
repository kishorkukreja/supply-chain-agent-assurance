"""Per-client guard settings (day 02). The rules hold for every client; only these numbers change."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

REPO_DIR = Path(__file__).resolve().parent.parent
KEYS = {"client", "ordering_interval_days", "channel_interval_days", "run_length", "timezone", "history_days", "record_path"}


class SettingsError(ValueError):
    """A settings file the guard refuses to load."""


@dataclass(frozen=True)
class ClientSettings:
    client: str
    ordering_interval_days: int
    run_length: str
    history_days: int
    record_path: Path
    channel_interval_days: dict[str, int] = field(default_factory=dict)

    def interval_for(self, channel: str) -> int:
        return self.channel_interval_days.get(channel, self.ordering_interval_days)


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
    record_path = Path(doc["record_path"])
    return ClientSettings(
        client=str(doc["client"]),
        ordering_interval_days=_positive_int(path, "ordering_interval_days", doc["ordering_interval_days"]),
        run_length=doc["run_length"],
        history_days=_positive_int(path, "history_days", doc["history_days"], minimum=2),
        record_path=record_path if record_path.is_absolute() else REPO_DIR / record_path,
        channel_interval_days={str(ch): _positive_int(path, f"channel_interval_days.{ch}", days) for ch, days in channels.items()},
    )


def _positive_int(path: Path, key: str, value: object, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise SettingsError(f"{path}: {key} must be a whole number of at least {minimum}, got {value!r}")
    return value
