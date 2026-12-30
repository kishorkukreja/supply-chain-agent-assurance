"""Numbers in a safety stock reason (day 07). Pure functions: no files, no clock, no client names."""
from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_EVEN, ROUND_HALF_UP

WINDOW_LENGTHS = (7, 14, 28, 30, 90, 182, 365)
REASON_LIMIT, MAX_UNMATCHED, _SHOWN = 2000, 20, 30
_HIDE = ("Cf", "Cc", "Cs", "Co", "Cn")
_CODE, _BAD = "\ue000", "\ue001"  # stand-ins: the item or site code, and a character that cannot be read
_EXACT = Context(prec=2 * REASON_LIMIT + 20)

# What may join digits into one cluster, and how a cluster may be written (rule 3).
_JOINERS = frozenset(",.:;'\u2019\u066c_/-\u2010\u2011\u2013\u2212+*^\u00d7\u00f7\u2044")
_GROUP_SEPARATORS = frozenset(", '\u2019\u066c")

# Where a number may stand on the left (rule 4) and what may follow it on the right (rule 5).
_LEFT_OK = frozenset(",;:=~\u2248<>\u2264\u2265\u2192\u2014")
_AFTER_OK = frozenset(",;:.!?=<>\u2192\u2014\u2026")
_QUOTES = frozenset("\"'`\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f\u00ab\u00bb\u2039\u203a")
_HYPHENS = frozenset("-\u2010\u2011\u2013")
_PERCENT_SIGNS = frozenset("%\u066a")
_BLOCK_BEFORE = frozenset("^/\u00f7%")
_BLOCK_AFTER = frozenset("\u2030\u2031^/\u00f7")
_MULTIPLY = frozenset("xX*\u00d7")
_GLUED_WORDS = {"day": "window", "days": "window", "unit": "plain", "units": "plain",
                "percent": "percent", "pct": "percent", "pc": "percent"}
_PER_WORDS = frozenset(("day", "week", "month", "year", "unit"))
_PERCENT_WORDS = frozenset(("percent", "pct", "pc"))
_SIZE_WORDS = frozenset((
    "hundred", "thousand", "million", "billion", "trillion", "lakh", "lac", "crore", "dozen", "gross", "mil", "mln",
    "thou", "grand", "times", "fold", "bps", "percentage", "percentages", "basis"))
_SHORT_WORDS = frozenset("a an to is in of on at or so as by we if it vs no up my be do us i".split())
_LIST_GAPS = frozenset((("and",), ("or",), ("&",), (",",), (",", "and"), (",", "or")))
_PERCENT_GAPS = frozenset((("to",), ("and",), ("or",), ("&",)))
_BREAKS = frozenset("\n\r\u2028\u2029")
_AFTER_NUMBER_OK = frozenset("&+\u2248\u2264\u2265")
_BOLD = re.compile(r"(?<![\w*])\*\*(?=\S)([^*\n\r\u2028\u2029]*\S)\*\*(?![\w*])")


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
        if kind == "unreadable" or not _matched(digits, kind, known):
            found.append(shown[:_SHOWN])
        if len(found) >= MAX_UNMATCHED:
            break
    return found


def has_matched_number(reason: object, sku: str, site: str, known: KnownNumbers) -> bool:
    """Whether a number in the reason matches the guard's data. A length of days does not count just because the guard
    has a window of that length, a product never counts, and digits in the item or site code are not read."""
    if not isinstance(reason, str) or len(reason) > REASON_LIMIT:
        return False
    return any(kind in ("plain", "window", "percent") and _matched(digits, "plain" if kind == "window" else kind, known)
               for digits, kind, _ in _numbers(reason, sku, site))


def _numbers(reason: str, sku: str, site: str) -> Iterator[tuple[str, str, str]]:
    """Each number in the reason: its digits, its kind and how to show it. The kind is plain, window, percent, product
    or unreadable. A number that cannot be read with certainty is unreadable and never matches."""
    text, originals = _prepare(reason, sku, site)
    tokens = _scan(text, originals)
    links = [_is_product_gap(text, left, right) for left, right in zip(tokens, tokens[1:])] + [False]
    for index, token in enumerate(tokens):
        if token.digits is not None and token.kind == "plain":
            _classify(text, token, index > 0 and links[index - 1], links[index])
    _join_window_lists(text, tokens)
    products = _multiply(tokens, links)
    for index, token in enumerate(tokens):
        if token.kind == "hanging":
            token.kind, token.shown = "unreadable", token.shown + "-"
        yield token.digits or "", token.kind, token.shown
        if index in products:
            yield products[index]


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
    protection_window: int, unit_cost: float, value_moved: float, service_target: float | None = None,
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
    target = _as_decimal(service_target)
    if target is not None:
        percentages.append(abs(target * 100))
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


@dataclass
class _Token:
    """A cluster of digits (or a run of characters that cannot be read) and what the reader decided about it."""
    start: int
    end: int
    raw: str
    digits: str | None
    kind: str = "plain"
    shown: str = ""


# --- Step 1: make the text safe to read (rules 1 and 2) --------------------------------------------------------------------


def _prepare(reason: str, sku: str, site: str) -> tuple[str, list[str]]:
    """The text with each run of unreadable characters turned into one stand-in, and the item and site codes into another.

    Returns the text and, in order, what each run of unreadable characters was."""
    marked, originals = _mark_unreadable(reason)
    text = _BOLD.sub(r"\1", _drop_invisible(_nfkc(marked)).replace("->", "\u2192"))
    return _replace_codes(text, (sku, site)), originals


def _mark_unreadable(reason: str) -> tuple[str, list[str]]:
    """Superscripts, circled digits, fractions and roman numeral signs would turn into other digits under NFKC, so they
    are marked first. A stand-in character the reason brings in itself is marked too."""
    out: list[str] = []
    originals: list[str] = []
    run = ""
    for char in reason:
        if char in (_CODE, _BAD) or unicodedata.category(char) in ("No", "Nl"):
            run += char
            continue
        if run:
            out.append(_BAD)
            originals.append(run)
            run = ""
        out.append(char)
    if run:
        out.append(_BAD)
        originals.append(run)
    return "".join(out), originals


def _drop_invisible(text: str) -> str:
    return "".join(char for char in text if unicodedata.category(char) != "Cf")


def _replace_codes(text: str, codes: tuple[object, ...]) -> str:
    """Replace the item and site codes that hold a digit with one letter-like stand-in. Longer code first."""
    cleaned = {_drop_invisible(_nfkc(code)) for code in codes if isinstance(code, str)}
    patterns = [_code_pattern(code) for code in sorted(cleaned, key=len, reverse=True) if _has_digit(code)]
    if not patterns:
        return text
    return re.sub("|".join(patterns), _CODE, text, flags=re.IGNORECASE)


def _code_pattern(code: str) -> str:
    """A code made only of digits is a whole word. Any other code with a digit may be joined to letters, "_" or "-", but
    not to a digit where the code itself starts or ends with one."""
    escaped = re.escape(code)
    if all(_is_digit(char) for char in code):
        return r"(?<![A-Za-z0-9_])" + escaped + r"(?![A-Za-z0-9_])"
    before = r"(?<!\d)" if _is_digit(code[0]) else ""
    after = r"(?!\d)" if _is_digit(code[-1]) else ""
    return before + escaped + after


# --- Step 2: find clusters of digits (rule 3) ------------------------------------------------------------------------------


def _scan(text: str, originals: list[str]) -> list[_Token]:
    tokens: list[_Token] = []
    used, index = 0, 0
    while index < len(text):
        if text[index] == _BAD:
            stop = _run_end(text, index, lambda char: char == _BAD)
            shown = "".join(originals[used:used + stop - index])[:_SHOWN]
            used += stop - index
            tokens.append(_Token(index, stop, shown, None, "unreadable", shown))
            index = stop
        elif _is_digit(text[index]):
            stop = _cluster_end(text, index)
            token = _Token(index, stop, text[index:stop], _read_cluster(text[index:stop]))
            if token.digits is None:
                token.kind, token.shown = "unreadable", token.raw
            tokens.append(token)
            index = stop
        else:
            index += 1
    return tokens


def _cluster_end(text: str, start: int) -> int:
    """The end of a run of digits joined to more digits by whitespace (not a line break), or by one joiner between two digits."""
    size, stop = len(text), start
    while True:
        stop = _run_end(text, stop, _is_digit)
        gap = _run_end(text, stop, _blank)
        if gap > stop and gap < size and _is_digit(text[gap]):
            stop = gap
        elif gap == stop and stop + 1 < size and text[stop] in _JOINERS and _is_digit(text[stop + 1]):
            stop += 1
        else:
            return stop


def _run_end(text: str, start: int, member) -> int:
    stop = start
    while stop < len(text) and member(text[stop]):
        stop += 1
    return stop


def _read_cluster(raw: str) -> str | None:
    """The digits of a cluster that is one number written one of the allowed ways, else None (rule 3)."""
    ascii_text = "".join(str(unicodedata.decimal(char)) if _is_digit(char) else char for char in raw)
    whole, point, decimals = ascii_text.partition(".")
    if point and not _ascii_digits(decimals):
        return None
    digits = whole if _ascii_digits(whole) else _grouped(whole)
    if digits is None or (len(digits) > 1 and digits[0] == "0"):
        return None
    if not point:
        return digits
    if len(decimals) == 3 and decimals[-1] == "0" and digits != "0":
        return None  # 100.000 may mean a hundred thousand
    return f"{digits}.{decimals}"


def _grouped(whole: str) -> str | None:
    """Digits in groups of three with one separator throughout, or the Indian form with commas."""
    separator = next((char for char in whole if not char.isdigit()), "")
    if separator not in _GROUP_SEPARATORS:
        return None
    pieces = whole.split(separator)
    if not all(_ascii_digits(piece) for piece in pieces):
        return None
    first, rest = pieces[0], pieces[1:]
    if 1 <= len(first) <= 3 and all(len(piece) == 3 for piece in rest):
        return "".join(pieces)
    indian = separator == "," and 1 <= len(first) <= 2 and len(rest) >= 2
    if indian and len(rest[-1]) == 3 and all(len(piece) == 2 for piece in rest[:-1]):
        return "".join(pieces)
    return None


# --- Step 3: what stands around a cluster (rules 4 and 5) ------------------------------------------------------------------


def _classify(text: str, token: _Token, linked_left: bool, linked_right: bool) -> None:
    """Set the kind of a readable cluster from its left and right. linked_* say that a product sign belongs to a pair."""
    token.shown = token.digits
    if not _left_ok(text, token.start, linked_left):
        token.kind = "unreadable"
        return
    kind, stop = _right(text, token.end, linked_right)
    token.kind = kind
    if kind == "unreadable":
        token.shown = token.digits + _compact(text[token.end:stop]).replace(_CODE, "<code>").replace(_BAD, "?")
    elif kind == "percent":
        token.shown = token.digits + "%"


def _left_ok(text: str, start: int, linked: bool) -> bool:
    anchor = start
    if _minus_before(text, anchor) or _orphan_percent(text, anchor):
        return False
    if anchor > 0 and text[anchor - 1] == "+":
        anchor -= 1
        if anchor > 0 and not (text[anchor - 1].isspace() or _is_opening(text[anchor - 1])):
            return False
    elif anchor > 0 and not _left_char_ok(text[anchor - 1]):
        return False
    return _word_before_ok(text, anchor, linked)


def _minus_before(text: str, anchor: int) -> bool:
    """A minus or hyphen touching the currency sign or bracket in front of the number, or U+2212 even across a space."""
    stop = anchor
    while stop > 0 and unicodedata.category(text[stop - 1]) in ("Sc", "Ps"):
        stop -= 1
    if 0 < stop < anchor and text[stop - 1] in _HYPHENS:
        return True
    while stop > 0 and text[stop - 1].isspace():
        stop -= 1
    return stop > 0 and text[stop - 1] == "\u2212"


def _orphan_percent(text: str, anchor: int) -> bool:
    """A percent sign or word left of the number (past space, : = ) ]) that follows no number: "growth %: 100"."""
    stop = anchor
    while stop > 0 and (text[stop - 1].isspace() or text[stop - 1] in ":=)]"):
        stop -= 1
    begin = stop
    if stop > 0 and text[stop - 1] in _PERCENT_SIGNS:
        begin -= 1
    else:
        while begin > 0 and _is_letter(text[begin - 1]):
            begin -= 1
        if text[begin:stop].lower() not in _PERCENT_WORDS:
            return False
    while begin > 0 and (text[begin - 1].isspace() or text[begin - 1] in _HYPHENS):
        begin -= 1
    return not (begin > 0 and _is_digit(text[begin - 1]))


def _left_char_ok(char: str) -> bool:
    return (char.isspace() or char in _LEFT_OK or char in _QUOTES
            or unicodedata.category(char) in ("Ps", "Sc"))


def _word_before_ok(text: str, anchor: int, linked: bool) -> bool:
    """Not after times, ^, /, a percent sign, x or a multiplication sign, unless this number is the second factor of a product."""
    stop = anchor
    while stop > 0 and text[stop - 1].isspace():
        stop -= 1
    if stop == 0:
        return True
    char = text[stop - 1]
    if char in _BLOCK_BEFORE:
        return False
    if char in "*\u00d7":
        return linked
    if _is_letter(char):
        begin = stop
        while begin > 0 and _is_letter(text[begin - 1]):
            begin -= 1
        word = text[begin:stop].lower()
        if word == "times":
            return False
        if word == "x":
            return linked
    return True


def _right(text: str, end: int, linked: bool) -> tuple[str, int]:
    """The kind of a number from what follows it, and where the part that decided it ends."""
    if end >= len(text):
        return "plain", end
    char = text[end]
    if char in _PERCENT_SIGNS:
        return "percent", end + 1
    if _is_letter(char):
        return _glued(text, end)
    if char in _HYPHENS:
        following = text[end + 1] if end + 1 < len(text) else ""
        if _is_letter(following):
            return _glued(text, end + 1)
        return ("hanging", end + 1) if not following or following.isspace() else ("unreadable", end + 1)
    if char == "/":
        word = _letters_at(text, end + 1)
        stop = end + 1 + len(word)
        return ("plain", stop) if word.lower() in _PER_WORDS and _fine_after(text, stop) else ("unreadable", stop)
    if not _fine_after(text, end):
        return "unreadable", end + 1
    return _after_gap(text, end, linked)


def _glued(text: str, begin: int) -> tuple[str, int]:
    """A word joined to the number: only day, unit and percent words are read."""
    stop = _run_end(text, begin, lambda char: char.isalnum() or char in ("_", _CODE))
    kind = _GLUED_WORDS.get(text[begin:stop].lower())
    return (kind, stop) if kind is not None and _fine_after(text, stop) else ("unreadable", stop)


def _fine_after(text: str, index: int) -> bool:
    if index >= len(text):
        return True
    char = text[index]
    return char.isspace() or char in _AFTER_OK or char in _QUOTES or unicodedata.category(char) in ("Pe", "Pf")


def _after_gap(text: str, end: int, linked: bool) -> tuple[str, int]:
    """Look past whitespace, hyphens, opening brackets and quotes at what follows."""
    index = _run_end(text, end, _skippable)
    only_space = all(char.isspace() for char in text[end:index])
    if index >= len(text):
        return "plain", end
    char = text[index]
    if char in _PERCENT_SIGNS:
        return "percent", index + 1
    if not _is_letter(char) and any(c in _BREAKS for c in text[end:index]):
        return "plain", end  # the number ended with its line
    if char in _BLOCK_AFTER:
        return "unreadable", index + 1
    if char in "*\u00d7":
        return ("plain", end) if linked else ("unreadable", index + 1)
    if _is_letter(char):
        word = _letters_at(text, index)
        return _word_after(text, word, index + len(word), only_space, linked)
    if _is_digit(char) or char in _AFTER_OK or char in _AFTER_NUMBER_OK or unicodedata.category(char) in ("Pe", "Pf"):
        return "plain", end
    return "unreadable", index + 1


def _word_after(text: str, word: str, stop: int, only_space: bool, linked: bool) -> tuple[str, int]:
    low = word.lower()
    if not word.isascii() or (stop < len(text) and _is_mark(text[stop])):
        return "unreadable", stop  # a size word can hide behind letters that look the same, or marks that do not show
    if low == "x":
        return ("plain", stop) if linked else ("unreadable", stop)
    if low in _PERCENT_WORDS or (low == "per" and _cent_follows(text, stop)):
        return "percent", stop
    if low in ("day", "days"):
        return ("window" if only_space else "plain"), stop
    camel = word[0].islower() and word[1:].lower() != word[1:]  # "kEUR"
    if _is_size_word(low) or (len(word) <= 2 and low not in _SHORT_WORDS) or camel:
        return "unreadable", stop
    return "plain", stop


def _cent_follows(text: str, stop: int) -> bool:
    index = _run_end(text, stop, lambda char: char.isspace() or char in _HYPHENS)
    return index > stop and _letters_at(text, index).lower() == "cent"


def _is_size_word(low: str) -> bool:
    plain = low[:-1] if low.endswith("s") else low
    return low in _SIZE_WORDS or plain in _SIZE_WORDS or plain.endswith("fold")


def _skippable(char: str) -> bool:
    return char.isspace() or char in _HYPHENS or char in _QUOTES or unicodedata.category(char) in ("Ps", "Sc")


def _letters_at(text: str, index: int) -> str:
    return text[index:_run_end(text, index, _is_letter)]


def _compact(part: str) -> str:
    lead = " " if part[:1].isspace() else ""
    return lead + " ".join(part.split())


# --- Step 4: lists of windows and products (rules 6 and 7) -----------------------------------------------------------------


def _join_window_lists(text: str, tokens: list[_Token]) -> None:
    """A plain number, or one with a hanging hyphen, before "and", "or", "&" or "," and a window is a window too.
    A plain number before "to", "and", "or" or "&" and a percentage is a percentage too ("9 to 10%").
    Goes from right to left, so "7, 14 and 28 days" is read whole."""
    for index in range(len(tokens) - 2, -1, -1):
        left, right = tokens[index], tokens[index + 1]
        if left.digits is None or right.kind not in ("window", "percent"):
            continue
        gap = text[left.end + (1 if left.kind == "hanging" else 0):right.start]
        words = tuple(gap.lower().replace(",", " , ").replace("&", " & ").split())
        if right.kind == "window" and left.kind in ("plain", "hanging") and words in _LIST_GAPS:
            left.kind = "window"
        elif right.kind == "percent" and left.kind == "plain" and words in _PERCENT_GAPS:
            left.kind, left.shown = "percent", left.digits + "%"


def _is_product_gap(text: str, left: _Token, right: _Token) -> bool:
    """Exactly whitespace, one of x X * and the multiplication sign, whitespace stands between two clusters."""
    gap = text[left.end:right.start]
    return (left.digits is not None and right.digits is not None and len(gap.strip()) == 1
            and gap.strip() in _MULTIPLY and gap[0].isspace() and gap[-1].isspace())


def _multiply(tokens: list[_Token], links: list[bool]) -> dict[int, tuple[str, str, str]]:
    """Pairs of plain numbers joined by a product sign give one more number: their exact product, put after the second.
    Three or more factors in a row, or a factor that is not plain, are unreadable."""
    products: dict[int, tuple[str, str, str]] = {}
    index = 0
    while index < len(tokens):
        stop = index
        while links[stop]:
            stop += 1
        factors = tokens[index:stop + 1]
        if len(factors) == 2 and all(factor.kind == "plain" for factor in factors):
            first, second = (factor.digits for factor in factors)
            products[stop] = (format(_EXACT.multiply(Decimal(first), Decimal(second)), "f"), "product",
                              f"{first} x {second}"[:_SHOWN])
        elif len(factors) > 2 or (len(factors) == 2 and all(factor.kind != "unreadable" for factor in factors)):
            for factor in factors:
                factor.kind = "unreadable"
        index = stop + 1
    return products


# --- Characters ------------------------------------------------------------------------------------------------------------


def _is_digit(char: str) -> bool:
    return char.isdecimal()


def _blank(char: str) -> bool:
    return char.isspace() and char not in _BREAKS


def _ascii_digits(text: str) -> bool:
    return text.isascii() and text.isdigit()


def _has_digit(text: str) -> bool:
    return any(_is_digit(char) for char in text)


def _is_letter(char: str) -> bool:
    return char.isalpha() or char == _CODE


def _is_mark(char: str) -> bool:
    return unicodedata.category(char).startswith("M")


def _is_opening(char: str) -> bool:
    return char in _QUOTES or unicodedata.category(char) == "Ps"


def _matched(digits: str, kind: str, known: KnownNumbers) -> bool:
    written = _as_decimal(digits)
    if written is None or kind == "unreadable":
        return False
    if kind == "product":
        return _product_matches(written, known)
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


def _product_matches(product: Decimal, known: KnownNumbers) -> bool:
    """A product matches a known plain number that equals it, its round up to a whole number, or it rounded half up to 2 decimals."""
    try:
        candidates = (product, product.to_integral_value(rounding=ROUND_CEILING),
                      product.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP, context=_EXACT))
    except (InvalidOperation, ValueError, OverflowError):
        return False
    return any(value == number for value in known.plain for number in candidates)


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
