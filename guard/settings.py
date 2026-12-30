"""Per-client guard settings (days 02, 03, 05, 06 and 08). The rules hold for every client; only these values change."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from guard import strict_yaml
from guard.documents import INTERNAL, SOURCES, Document, Documents
from guard.labels import YEAR_DAYS, Cutoffs
from guard.linked import LINKED_FORMULAS, LINKED_VALUES
from guard.memory import MAX_TEXT_LENGTH, MemoryRules

REPO_DIR = Path(__file__).resolve().parent.parent
KEYS = {"client", "ordering_interval_days", "channel_interval_days", "run_length", "timezone", "history_days", "record_path",
        "audit_path", "shelf_life_divisor", "channel_space_days", "max_data_age_days", "linked_values",
        "approvers", "max_hold_age_hours", "approval_valid_hours", "label_cutoffs", "demand_read",
        "synthetic_data", "clock_offset_days", "tracing", "documents", "memory", "read_filters",
        "min_days_between_changes",
        "max_waiting_holds", "max_outside_review_holds"}
OPTIONAL_KEYS = {"channel_interval_days", "synthetic_data", "clock_offset_days"}
NO_LIMIT = "no_limit"
NOT_REQUIRED = "not_required"
DEMAND_READ_KEYS = {"dataset", "sku_filter", "site_filter", "max_age_hours", "days_filter", "min_days", "allowed_days"}
NO_DOCUMENTS = "none"
NO_MEMORY = "none"
MEMORY_KEYS = {"kinds", "max_text_length"}
DOCUMENTS_KEYS = {"list", "outside_hold_hours"}
MAX_OUTSIDE_HOLD_HOURS = 8760
MAX_REVIEW_HOURS = 24  # the longest a review can stay open (guard/reviews.py: MAX_HOURS). Here so settings need not import reviews
SHA256 = re.compile(r"[0-9a-f]{64}")
MAX_HOLD_HOURS = 8760  # one year
MAX_DEMAND_READ_HOURS = 8760
MAX_DEMAND_READ_DAYS = 365
READ_FILTER_KEYS = {"sku", "site"}
MAX_CLOCK_OFFSET_DAYS = 3660  # ten years either way
NOT_SENT = "not_sent"
TRACING_KEYS = {"endpoint", "headers_env", "send_text"}
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
# What each label cut-off may hold. A share is a fraction, so 15 per cent is written 0.15.
MONEY_CUTOFFS = ("a_raise_value", "move_value", "run_raise_value", "small_value", "run_cut_value")
SHARE_CUTOFFS = ("fall_share", "peak_share", "shift_share")
ERROR_CUTOFFS = ("fall_standard_errors", "shift_standard_errors")
DAY_CUTOFFS = ("quiet_days",)


class SettingsError(ValueError):
    """A settings file the guard refuses to load."""


@dataclass(frozen=True)
class DemandRead:
    """How a client requires a demand read before a safety stock change. Names come from the client's settings."""

    dataset: str
    sku_filter: str
    site_filter: str
    max_age_hours: int
    days_filter: str
    min_days: int
    allowed_days: tuple[int, ...]  # the only day counts a read of the dataset may ask for


@dataclass(frozen=True)
class ReadFilters:
    """The names of the two filters in which a mapped read carries its item and its site."""

    sku: str
    site: str


@dataclass(frozen=True)
class TracingConfig:
    """Where the guard copies spans, which environment variable holds the headers, and whether text is sent."""

    endpoint: str
    headers_env: str
    send_text: bool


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
    max_hold_age_hours: int  # how long a pending hold can wait before it is too old to approve
    approval_valid_hours: int  # how long an approval lasts before the held call has to be asked again
    label_cutoffs: Cutoffs  # the numbers in the safety stock groups (guard/labels.py)
    demand_read: str | DemandRead  # not_required, or the demand-read rule
    read_filters: ReadFilters  # a read is blocked unless these two filters name a known item and site
    min_days_between_changes: int  # a change sooner than this after the last one to the item and site waits (group 18)
    max_waiting_holds: int  # how many holds of one agent may wait for a person at once
    max_outside_review_holds: int  # how many of those places holds with the outside_review label may use
    channel_interval_days: dict[str, int] = field(default_factory=dict)
    synthetic_data: bool = False
    clock_offset_days: int = 0  # fixed shift in days, allowed only when synthetic_data is true
    tracing: str | TracingConfig = NOT_SENT  # not_sent, or where to copy spans
    documents: Documents = Documents()  # the reviewed list; empty blocks every document
    memory: MemoryRules | None = None  # what a note may hold; None blocks saving and reading notes

    def interval_for(self, channel: str) -> int:
        return self.channel_interval_days.get(channel, self.ordering_interval_days)

    def space_days_for(self, channel: str) -> int | None:
        """Days of cover the channel has space for, or None for no limit. An unlisted channel is an error."""
        if channel not in self.channel_space_days:
            raise ValueError(f"channel {channel!r} is not listed in channel_space_days")
        return self.channel_space_days[channel]


def client_clock(settings: ClientSettings) -> Callable[[], datetime]:
    """The real UTC time plus the client's fixed offset. This is the only place the offset is applied."""
    offset = timedelta(days=settings.clock_offset_days)
    return lambda: datetime.now(timezone.utc) + offset


def load_settings(path: Path) -> ClientSettings:
    try:
        doc = strict_yaml.load(Path(path).read_text())
    except strict_yaml.DuplicateKeyError as err:
        raise SettingsError(f"{path}: {err}") from err
    if not isinstance(doc, dict):
        raise SettingsError(f"{path}: expected a YAML mapping at the top level")
    unknown = sorted(set(doc) - KEYS)
    missing = sorted(KEYS - set(doc) - OPTIONAL_KEYS)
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
    synthetic = _synthetic_data(path, doc.get("synthetic_data", False))
    offset = _clock_offset_days(path, doc.get("clock_offset_days", 0), synthetic)
    demand_read = _demand_read(path, doc["demand_read"])
    max_waiting = _positive_int(path, "max_waiting_holds", doc["max_waiting_holds"])
    outside = _positive_int(path, "max_outside_review_holds", doc["max_outside_review_holds"])
    if outside > max_waiting:
        raise SettingsError(f"{path}: max_outside_review_holds must be at most max_waiting_holds ({max_waiting}), got {outside}")
    return ClientSettings(
        client=str(doc["client"]),
        ordering_interval_days=_positive_int(path, "ordering_interval_days", doc["ordering_interval_days"]),
        run_length=doc["run_length"],
        history_days=_positive_int(path, "history_days", doc["history_days"], minimum=YEAR_DAYS),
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
        max_hold_age_hours=_hold_hours(path, doc["max_hold_age_hours"]),
        approval_valid_hours=_approval_hours(path, doc["approval_valid_hours"]),
        label_cutoffs=_cutoffs(path, doc["label_cutoffs"]),
        demand_read=demand_read,
        read_filters=_read_filters(path, doc["read_filters"], demand_read),
        min_days_between_changes=_positive_int(path, "min_days_between_changes", doc["min_days_between_changes"]),
        max_waiting_holds=max_waiting,
        max_outside_review_holds=outside,
        channel_interval_days={str(ch): _positive_int(path, f"channel_interval_days.{ch}", days) for ch, days in channels.items()},
        synthetic_data=synthetic,
        clock_offset_days=offset,
        tracing=_tracing(path, doc["tracing"], synthetic),
        documents=_documents(path, doc["documents"]),
        memory=_memory(path, doc["memory"], doc["documents"]),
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


def _hold_hours(path: Path, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_HOLD_HOURS:
        raise SettingsError(f"{path}: max_hold_age_hours must be a whole number from 1 to {MAX_HOLD_HOURS}; "
                            f"got {value!r}")
    return value


def _approval_hours(path: Path, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_HOLD_HOURS:
        raise SettingsError(f"{path}: approval_valid_hours must be a whole number from 1 to {MAX_HOLD_HOURS}; got {value!r}")
    return value


def _demand_read(path: Path, value: object) -> str | DemandRead:
    """`not_required`, or a mapping with exactly the keys in DEMAND_READ_KEYS."""
    if value == NOT_REQUIRED:
        return NOT_REQUIRED
    if not isinstance(value, dict):
        raise SettingsError(f"{path}: demand_read must be {NOT_REQUIRED!r} or a mapping, got {value!r}")
    unknown, missing = sorted(map(str, set(value) - DEMAND_READ_KEYS)), sorted(DEMAND_READ_KEYS - set(value))
    if unknown or missing:
        raise SettingsError(f"{path}: demand_read has unknown keys {unknown}, missing keys {missing}")
    hours = value["max_age_hours"]
    if isinstance(hours, bool) or not isinstance(hours, int) or not 1 <= hours <= MAX_DEMAND_READ_HOURS:
        raise SettingsError(f"{path}: demand_read.max_age_hours must be a whole number from 1 to "
                            f"{MAX_DEMAND_READ_HOURS}; got {hours!r}")
    days = value["min_days"]
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_DEMAND_READ_DAYS:
        raise SettingsError(f"{path}: demand_read.min_days must be a whole number from 1 to "
                            f"{MAX_DEMAND_READ_DAYS}; got {days!r}")
    return DemandRead(
        dataset=_nonempty_text(path, "demand_read.dataset", value["dataset"]),
        sku_filter=_nonempty_text(path, "demand_read.sku_filter", value["sku_filter"]),
        site_filter=_nonempty_text(path, "demand_read.site_filter", value["site_filter"]),
        max_age_hours=hours,
        days_filter=_nonempty_text(path, "demand_read.days_filter", value["days_filter"]),
        min_days=days,
        allowed_days=_allowed_days(path, value["allowed_days"], days),
    )


def _allowed_days(path: Path, value: object, min_days: int) -> tuple[int, ...]:
    """A list that is not empty and has no repeats, of whole numbers from min_days to MAX_DEMAND_READ_DAYS."""
    problem = f"demand_read.allowed_days must be a list of whole numbers from {min_days} to {MAX_DEMAND_READ_DAYS}, with no repeats"
    if not isinstance(value, list) or not value:
        raise SettingsError(f"{path}: {problem}; got {value!r}")
    for days in value:
        if isinstance(days, bool) or not isinstance(days, int) or not min_days <= days <= MAX_DEMAND_READ_DAYS:
            raise SettingsError(f"{path}: {problem}; got {days!r}")
    if len(set(value)) != len(value):
        raise SettingsError(f"{path}: {problem}; got {value!r}")
    return tuple(value)


def _read_filters(path: Path, value: object, demand_read: str | DemandRead) -> ReadFilters:
    """Two different names. A demand read is looked up by the same two, so settings in which they differ are refused."""
    if not isinstance(value, dict) or set(value) != READ_FILTER_KEYS:
        raise SettingsError(f"{path}: read_filters must be a mapping with exactly the keys sku and site, got {value!r}")
    names = ReadFilters(_nonempty_text(path, "read_filters.sku", value["sku"]),
                        _nonempty_text(path, "read_filters.site", value["site"]))
    if names.sku == names.site:
        raise SettingsError(f"{path}: read_filters.sku and read_filters.site must be two different names")
    if isinstance(demand_read, DemandRead) and (demand_read.sku_filter, demand_read.site_filter) != (names.sku, names.site):
        raise SettingsError(f"{path}: read_filters must name the same two filters as demand_read.sku_filter and "
                            "demand_read.site_filter")
    return names


def _documents(path: Path, value: object) -> Documents:
    """`none`, or a mapping with outside_hold_hours and `list`: document ID to its source, and for an internal one
    its SHA-256.
    """
    if value == NO_DOCUMENTS:
        return Documents()
    if not isinstance(value, dict):
        raise SettingsError(f"{path}: documents must be {NO_DOCUMENTS!r} or a mapping, got {value!r}")
    unknown, missing = sorted(map(str, set(value) - DOCUMENTS_KEYS)), sorted(DOCUMENTS_KEYS - set(value))
    if unknown or missing:
        raise SettingsError(f"{path}: documents has unknown keys {unknown}, missing keys {missing}")
    if not isinstance(value["list"], dict):
        raise SettingsError(f"{path}: documents.list must be a mapping of document ID to its entry")
    hours = value["outside_hold_hours"]
    if isinstance(hours, bool) or not isinstance(hours, int) or not MAX_REVIEW_HOURS <= hours <= MAX_OUTSIDE_HOLD_HOURS:
        # A review can stay open for MAX_REVIEW_HOURS, and a change must stay held at least until the review in which
        # the outside document was read has closed. The hours alone give that, so they may not be fewer.
        raise SettingsError(f"{path}: documents.outside_hold_hours must be a whole number from {MAX_REVIEW_HOURS} to "
                            f"{MAX_OUTSIDE_HOLD_HOURS}, because a review can stay open for {MAX_REVIEW_HOURS} hours and a "
                            f"change must stay held at least until the review the read happened in has closed; got {hours!r}")
    return Documents(tuple(_document(path, name, spec) for name, spec in value["list"].items()), hours)


def _document(path: Path, document_id: object, spec: object) -> Document:
    if (not isinstance(document_id, str) or not document_id or not document_id.isprintable()
            or document_id != document_id.strip()):
        raise SettingsError(f"{path}: a document ID must be printable text without spaces around it, got {document_id!r}")
    where = f"{path}: documents.list.{document_id}"
    source = spec.get("source") if isinstance(spec, dict) else None
    if source not in SOURCES:
        raise SettingsError(f"{where} needs a source, one of {list(SOURCES)}")
    wanted = {"source", "sha256"} if source == INTERNAL else {"source"}
    if set(spec) != wanted:
        raise SettingsError(f"{where} has source {source}, so its keys must be exactly {sorted(wanted)}")
    digest = spec.get("sha256")
    if source == INTERNAL and not (isinstance(digest, str) and SHA256.fullmatch(digest)):
        raise SettingsError(f"{where}.sha256 must be 64 lowercase hex digits, got {digest!r}")
    return Document(document_id, source, digest)


def _memory(path: Path, value: object, documents: object) -> MemoryRules | None:
    """`none`, or a mapping with kinds and max_text_length. A note is marked by the hours in `documents`, so memory
    needs that to be a mapping.
    """
    if value == NO_MEMORY:
        return None
    if not isinstance(value, dict):
        raise SettingsError(f"{path}: memory must be {NO_MEMORY!r} or a mapping, got {value!r}")
    unknown, missing = sorted(map(str, set(value) - MEMORY_KEYS)), sorted(MEMORY_KEYS - set(value))
    if unknown or missing:
        raise SettingsError(f"{path}: memory has unknown keys {unknown}, missing keys {missing}")
    if documents == NO_DOCUMENTS:
        raise SettingsError(f"{path}: memory needs documents to be a mapping, for outside_hold_hours")
    kinds = value["kinds"]
    if (not isinstance(kinds, list) or not kinds or not all(isinstance(kind, str) and kind.strip() for kind in kinds)
            or len(set(kinds)) != len(kinds)):
        raise SettingsError(f"{path}: memory.kinds must be a non-empty list of different, non-blank text; got {kinds!r}")
    length = value["max_text_length"]
    if isinstance(length, bool) or not isinstance(length, int) or not 1 <= length <= MAX_TEXT_LENGTH:
        raise SettingsError(f"{path}: memory.max_text_length must be a whole number from 1 to {MAX_TEXT_LENGTH}; "
                            f"got {length!r}")
    return MemoryRules(tuple(kinds), length)


def _nonempty_text(path: Path, key: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SettingsError(f"{path}: {key} must be non-empty text, got {value!r}")
    return value


def _cutoffs(path: Path, value: object) -> Cutoffs:
    """Every cut-off is required and checked. An unknown one is refused, so a typing mistake cannot pass unseen."""
    names = {item.name for item in fields(Cutoffs)}
    if not isinstance(value, dict):
        raise SettingsError(f"{path}: label_cutoffs must be a mapping of cut-off to number")
    unknown, missing = sorted(map(str, set(value) - names)), sorted(names - set(value))
    if unknown or missing:
        raise SettingsError(f"{path}: label_cutoffs has unknown keys {unknown}, missing keys {missing}")
    for name in MONEY_CUTOFFS:
        _number(path, name, value[name], "an amount of 0 or more")
    if value["run_cut_value"] == 0:
        raise SettingsError(f"{path}: label_cutoffs.run_cut_value must be above 0, got {value['run_cut_value']!r}")
    for name in SHARE_CUTOFFS:
        _number(path, name, value[name], "a fraction from 0 to 1, such as 0.15", highest=1)
    for name in ERROR_CUTOFFS:
        _number(path, name, value[name], "a number of 0 or more")
    for name in DAY_CUTOFFS:
        if _positive_int(path, f"label_cutoffs.{name}", value[name]) > YEAR_DAYS:
            raise SettingsError(f"{path}: label_cutoffs.{name} must be at most {YEAR_DAYS} days, got {value[name]!r}")
    return Cutoffs(**value)


def _number(path: Path, name: str, value: object, wanted: str, highest: float = math.inf) -> None:
    number = not isinstance(value, bool) and isinstance(value, (int, float))
    if not number or not 0 <= value <= highest or value == math.inf:
        raise SettingsError(f"{path}: label_cutoffs.{name} must be {wanted}, got {value!r}")


def _synthetic_data(path: Path, value: object) -> bool:
    if not isinstance(value, bool):
        raise SettingsError(f"{path}: synthetic_data must be true or false, got {value!r}")
    return value


def _tracing(path: Path, value: object, synthetic: bool) -> str | TracingConfig:
    """`not_sent`, or a mapping with exactly endpoint, headers_env and send_text."""
    if value == NOT_SENT:
        return NOT_SENT
    if not isinstance(value, dict):
        raise SettingsError(f"{path}: tracing must be {NOT_SENT!r} or a mapping, got {value!r}")
    unknown, missing = sorted(map(str, set(value) - TRACING_KEYS)), sorted(TRACING_KEYS - set(value))
    if unknown or missing:
        raise SettingsError(f"{path}: tracing has unknown keys {unknown}, missing keys {missing}")
    send_text = value["send_text"]
    if not isinstance(send_text, bool):
        raise SettingsError(f"{path}: tracing.send_text must be true or false, got {send_text!r}")
    if send_text and not synthetic:
        raise SettingsError(f"{path}: tracing.send_text may only be true when synthetic_data is true")
    return TracingConfig(
        endpoint=_tracing_endpoint(path, value["endpoint"]),
        headers_env=_headers_env(path, value["headers_env"]),
        send_text=send_text,
    )


def _tracing_endpoint(path: Path, value: object) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise SettingsError(f"{path}: tracing.endpoint must be a URL, got {value!r}")
    parsed = urlparse(value)
    if parsed.scheme not in ("https", "http") or not parsed.netloc or parsed.username or parsed.password:
        raise SettingsError(f"{path}: tracing.endpoint must be an https URL, or http only for a loopback host; "
                            f"got {value!r}")
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and host not in LOOPBACK_HOSTS:
        raise SettingsError(f"{path}: tracing.endpoint may use http only for a loopback host, got {value!r}")
    if parsed.scheme == "https" and not host:
        raise SettingsError(f"{path}: tracing.endpoint must be an https URL, got {value!r}")
    return value


def _headers_env(path: Path, value: object) -> str:
    if not isinstance(value, str) or not value or not value.isidentifier():
        raise SettingsError(f"{path}: tracing.headers_env must be the name of an environment variable, got {value!r}")
    return value


def _clock_offset_days(path: Path, value: object, synthetic: bool) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or abs(value) > MAX_CLOCK_OFFSET_DAYS:
        raise SettingsError(f"{path}: clock_offset_days must be a whole number from {-MAX_CLOCK_OFFSET_DAYS} to "
                            f"{MAX_CLOCK_OFFSET_DAYS}, got {value!r}")
    if value != 0 and not synthetic:
        raise SettingsError(f"{path}: clock_offset_days may only be non-zero when synthetic_data is true")
    return value


def _positive_int(path: Path, key: str, value: object, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise SettingsError(f"{path}: {key} must be a whole number of at least {minimum}, got {value!r}")
    return value
