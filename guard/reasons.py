"""Numbers in a safety stock reason (day 07). Pure functions: no files, no clock, no client names."""
from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP

WINDOW_LENGTHS = (7, 14, 28, 30, 90, 182, 365)
REASON_LIMIT, MAX_UNMATCHED, _SHOWN = 2000, 20, 30
_PERCENT_WORDS = ("percent", "per cent", "pct")
_SIZE = ("thousand", "million", "billion", "crores", "crore", "lakhs", "lakh", "bn", "mn", "k", "m", "b")
_PLAIN = re.compile(r"\d+(?:\.\d+)?")
_WESTERN = re.compile(r"(?<![0-9,])\d{1,3}(?:,\d{3})+(?![0-9,])")
_INDIAN = re.compile(r"(?<![0-9,])\d{1,2}(?:,\d{2})+,\d{3}(?![0-9,])")
_HIDE = ("Cf", "Cc", "Cs", "Co", "Cn")


@dataclass(frozen=True)
class KnownNumbers:
    plain: tuple[Decimal, ...]
    percentages: tuple[Decimal, ...]
    windows: tuple[int, ...] = WINDOW_LENGTHS


def unmatched_numbers(reason: object, sku: str, site: str, known: KnownNumbers) -> list[str]:
    if not isinstance(reason, str) or len(reason) > REASON_LIMIT:
        return []
    found = []
    for digits, kind, shown in _numbers(reason, sku, site):
        if kind == "size" or not _matched(digits, kind, known):
            found.append(shown[:_SHOWN])
        if len(found) >= MAX_UNMATCHED:
            break
    return found


def has_matched_number(reason: object, sku: str, site: str, known: KnownNumbers) -> bool:
    """Whether a number in the reason matches the guard's data. A length of days does not count just because the guard
    has a window of that length, and digits in the item or site code are not read."""
    if not isinstance(reason, str) or len(reason) > REASON_LIMIT:
        return False
    return any(kind != "size" and _matched(digits, "plain" if kind == "window" else kind, known)
               for digits, kind, _ in _numbers(reason, sku, site))


def _numbers(reason: str, sku: str, site: str) -> Iterator[tuple[str, str, str]]:
    """Each number in the reason: its digits, its kind, and how to show it."""
    text = _collapse(_drop(_drop(_nfkc(reason), sku), site))
    for match in _PLAIN.finditer(text):
        digits = match.group(0)
        kind, shown = _classify(text, match.end(), digits)
        yield digits, kind, shown


def blank_reason(reason: object) -> bool:
    if not isinstance(reason, str) or len(reason) > REASON_LIMIT:
        return not isinstance(reason, str)
    text = _nfkc(reason)
    return not any(not c.isspace() and unicodedata.category(c) not in _HIDE for c in text)


def too_long(reason: object) -> bool:
    return isinstance(reason, str) and len(reason) > REASON_LIMIT


def known_for_change(
    *, current_level: int, new_value: int, planning_average: float, last_year_average: float,
    window_averages: dict[int, float], year_earlier_average: float | None, lead_time_days: float,
    current_reorder: int | None, new_reorder: int | None, lead_time_demand: float, floor: int, cap: int,
    protection_window: int, unit_cost: float, value_moved: float,
) -> KnownNumbers:
    plain: list[Decimal] = []
    values = [current_level, new_value, abs(new_value - current_level), planning_average, last_year_average,
              lead_time_days, lead_time_demand, floor, cap, protection_window, unit_cost, value_moved]
    values += [window_averages[d] for d in (7, 14, 28, 30, 90, 182) if d in window_averages]
    if year_earlier_average is not None:
        values.append(year_earlier_average)
    if current_reorder is not None and new_reorder is not None:
        values += [current_reorder, new_reorder, abs(new_reorder - current_reorder),
                   current_reorder - current_level, new_reorder - new_value]
    current_covers, new_covers = _cover_days(current_level, planning_average), _cover_days(new_value, planning_average)
    values += current_covers + new_covers
    if planning_average > 0:
        values += [current_level / planning_average, new_value / planning_average,
                   abs(new_value / planning_average - current_level / planning_average)]
    if current_covers and new_covers:
        values += [abs(left - right) for left in new_covers for right in current_covers]
    for value in values:
        _add(plain, value)
    percentages: list[Decimal] = []
    _add_percent(percentages, current_level, new_value)
    if current_reorder is not None and new_reorder is not None:
        _add_percent(percentages, current_reorder, new_reorder)
    if year_earlier_average is not None:
        _add_percent(percentages, year_earlier_average, last_year_average)
    return KnownNumbers(tuple(plain), tuple(percentages))


def window_averages(daily_demand) -> dict[int, float]:
    values = [float(x) for x in daily_demand]
    return {days: sum(values[-days:]) / days for days in (7, 14, 28, 30, 90, 182) if len(values) >= days}


def _nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def _collapse(text: str) -> str:
    if "," not in text:
        return text
    text = _INDIAN.sub(lambda match: match.group(0).replace(",", ""), text)
    return _WESTERN.sub(lambda match: match.group(0).replace(",", ""), text)


def _drop(text: str, token: object) -> str:
    token = _nfkc(token) if isinstance(token, str) else ""
    if not token or token not in text:
        return text
    return re.sub(r"(?<![A-Za-z0-9_])" + re.escape(token) + r"(?![A-Za-z0-9_])", " " * len(token), text)


def _classify(text: str, after: int, digits: str) -> tuple[str, str]:
    ahead, lower = text[after:after + 16], text[after:after + 16].lower()
    for suffix in _SIZE:
        if lower.startswith(suffix) and _boundary(text, after + len(suffix)):
            return "size", (digits + text[after:after + len(suffix)])[:_SHOWN]
    stripped, skip = ahead.lstrip(), len(ahead) - len(ahead.lstrip())
    if stripped.startswith("%") or any(stripped.lower().startswith(word) and _boundary(text, after + skip + len(word))
                                       for word in _PERCENT_WORDS):
        return "percent", digits + "%"
    if _window_suffix(text, after):
        return "window", digits
    return "plain", digits


def _window_suffix(text: str, after: int) -> bool:
    if after < len(text) and text[after] == "-":
        return text[after + 1:after + 4].lower() == "day" and _boundary(text, after + 4)
    i = after
    while i < len(text) and i < after + 16 and text[i].isspace():
        i += 1
    lower = text[i:i + 4].lower()
    return ((lower.startswith("days") and _boundary(text, i + 4))
            or (lower.startswith("day") and _boundary(text, i + 3)))


def _boundary(text: str, index: int) -> bool:
    return index < 0 or index >= len(text) or not (text[index].isalnum() or text[index] == "_")


def _matched(digits: str, kind: str, known: KnownNumbers) -> bool:
    written = _as_decimal(digits)
    if written is None:
        return False
    decimals = len(digits.split(".", 1)[1]) if "." in digits else 0
    if kind == "percent":
        return any(_matches(written, decimals, value) for value in known.percentages)
    if kind == "window" and decimals == 0:
        try:
            if int(digits) in known.windows:
                return True
        except ValueError:
            return False
    return any(_matches(written, decimals, value) for value in known.plain)


def _matches(written: Decimal, decimals: int, known: Decimal) -> bool:
    if written == 0:
        return known == 0
    if known == 0:
        return False
    try:
        if abs(written - known) > Decimal("0.05") * abs(known):
            return False
        quantum = Decimal("1") if decimals == 0 else Decimal("0.1") ** decimals
        return written in (known.quantize(quantum, rounding=ROUND_HALF_UP),
                           known.quantize(quantum, rounding=ROUND_HALF_EVEN))
    except (InvalidOperation, ValueError, OverflowError):
        return False


def _cover_days(level: int, average: float) -> list[int]:
    if not (average > 0) or not math.isfinite(average) or level < 0:
        return []
    if level == 0:
        return [0] if math.ceil(round(average * 0, 9)) == 0 else []
    low, high = math.floor((level - 1) / average) + 1, math.floor(level / average)
    if high < low or high - low + 1 > 3:
        return []
    return [n for n in range(max(low, 0), high + 1) if math.ceil(round(average * n, 9)) == level]


def _add(target: list[Decimal], value: object) -> None:
    number = _as_decimal(value)
    if number is not None:
        target.append(abs(number))


def _add_percent(target: list[Decimal], before: object, after: object) -> None:
    start, end = _as_decimal(before), _as_decimal(after)
    if start is not None and end is not None and start != 0:
        target.append(abs((end - start) / start * Decimal(100)))


def _as_decimal(value: object) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, OverflowError):
        return None
    return number if number.is_finite() else None
