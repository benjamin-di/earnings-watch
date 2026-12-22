"""Pure layout rules for issuer spreadsheets: units, percent formats, durations and sheet scope.

Spreadsheets mix units inside one sheet, repeat every line per division, and put change columns
next to period columns. Each rule here reads an explicit signal the issuer wrote (a unit caption,
an Excel number format, a "three months ended" caption) instead of guessing from magnitude.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Literal

SheetScope = Literal["group", "neutral", "segment"]

_CCY = r"(?:€|£|\$|us\$|eur(?:o|os)?|gbp|usd|chf|aud|a\$|hk\$|hkd|rmb|cny|sek|dkk|nok|pln)"
_UNIT_PATTERNS: tuple[tuple[int, re.Pattern[str]], ...] = (
    (
        1_000_000_000,
        re.compile(rf"\bbillions?\b|{_CCY}\s*bn\d*\b|\bbn\d*\b"),
    ),
    (
        1_000_000,
        re.compile(
            rf"\bmillions?\b|{_CCY}\s*(?:mln|mio|mn|mm|m)\d*\b|\b(?:mln|mio)\b"
            rf"|\bm\s*{_CCY}|\bin m\b|,\s*m$"
        ),
    ),
    (
        1_000,
        re.compile(rf"\bthousands?\b|{_CCY}\s*(?:k|000s?)\b|{_CCY}\s*'000\b|\bk\s*(?:€|£|\$)"),
    ),
)
_CHANGE_RE = re.compile(
    r"\bvs\b|\bversus\b|\bchange\b|\bchng\b|\bchg\b|\bvar\b|\bvariation\b|\bdelta\b"
    r"|\byoy\b|\bqoq\b|\by/y\b|\bq/q\b|\by-o-y\b|\bq-o-q\b|δ|%|\bincrease\b|\bdecrease\b"
)
_DURATION_WORDS = {
    "three": 3,
    "six": 6,
    "nine": 9,
    "twelve": 12,
    "3": 3,
    "6": 6,
    "9": 9,
    "12": 12,
}
_MONTHS_ENDED_RE = re.compile(r"\b(three|six|nine|twelve|3|6|9|12)[\s-]*months?\b")
_YTD_MONTHS_RE = re.compile(r"\bytd\s*-?\s*(3|6|9|12)\s*m\b")
_HALF_YEAR_RE = re.compile(r"\bhalf[\s-]*years?\b")
_QUARTER_ENDED_RE = re.compile(r"\bquarters?\s+ended\b|\bquarterly\b")
_YEAR_ENDED_RE = re.compile(r"\b(?:fiscal\s+)?years?\s+ended\b|\bfull\s+year\b")

_GROUP_NAME_RE = re.compile(
    r"\bgroup\b|\bgroupe\b|\bconsolidated\b|\bcons(?:o|income)?\b|_cons\b"
    r"|\bincome statement\b|\bstat\.? income\b|\bprofit (?:and|&) loss\b|\bp&l\b|\bpl breakdown\b"
    r"|\bstatements? of (?:operations|income|cash flows?)\b|\bcash flows?\b"
    r"|\bbalance ?sheets?\b|\bsummary\b|\bfinancial highlights\b|\bkey financials\b"
    r"|\bcapital\b|\bregulatory\b|\bsolvency\b|\bliabilities\b|\bassets\b"
)
_SEGMENT_NAME_RE = re.compile(
    r"\bsegments?\b|\bdivisions?\b|\bdivisional\b|\bretail\b|\bprivate bank\w*\b|\bwealth\b"
    r"|\bcorporate bank\b|\bcorporate (?:&|and) other\b|\bcorporate cent(?:er|re)\b"
    r"|\bcommercial (?:&|and)\b|\binvestment bank\w*\b|\basset management\b|\bcentral items\b"
    r"|\bhead office\b|\bconsumer\b|\bnon-?core\b|\bbusiness bank\w*\b|\buk corporate\b"
    r"|\bcyseg\b"
)
_ADJUSTED_NAME_RE = re.compile(r"\bnon-?gaap\b|\badjusted\b|\breconciliation\b|\bpro-?forma\b")
_SEGMENT_TITLE_RE = re.compile(
    r"\bsegment(?:al)? (?:performance|report\w*|results?)\b|\bby (?:business|segment|division)\b"
)


def unit_in_text(text: str) -> int | None:
    """Return the scale of the first unit caption in normalized `text`, or None."""
    best: tuple[int, int] | None = None
    for scale, pattern in _UNIT_PATTERNS:
        match = pattern.search(text)
        if match is not None and (best is None or match.start() < best[0]):
            best = (match.start(), scale)
    return best[1] if best is not None else None


def is_change_header(text: str) -> bool:
    """True when a header describes a movement between periods, not a period."""
    return bool(_CHANGE_RE.search(text))


def _bare_number_format(number_format: object) -> str:
    """First section of an Excel number format without quoted or escaped literals."""
    raw = str(number_format or "")
    raw = re.sub(r'"[^"]*"', "", raw)
    raw = re.sub(r"\\.", "", raw)
    raw = re.sub(r"_.", "", raw)
    return raw.split(";", 1)[0]


def format_is_percent(number_format: object) -> bool:
    """True when Excel itself multiplies the stored value by 100 for display."""
    return "%" in _bare_number_format(number_format)


def format_display_divisor(number_format: object) -> int:
    """Return 1000**n for the trailing thousands separators that scale the displayed value."""
    bare = _bare_number_format(number_format)
    match = re.search(r"[0#?](,+)(?![0#?,])", bare)
    return 1000 ** len(match.group(1)) if match is not None else 1


def duration_from_context(text: str) -> int | None:
    """Months covered according to a caption such as 'Three months ended' or 'YTD - 9M'."""
    match = _YTD_MONTHS_RE.search(text)
    if match is not None:
        return int(match.group(1))
    match = _MONTHS_ENDED_RE.search(text)
    if match is not None:
        return _DURATION_WORDS[match.group(1)]
    if _HALF_YEAR_RE.search(text):
        return 6
    if _QUARTER_ENDED_RE.search(text):
        return 3
    if _YEAR_ENDED_RE.search(text):
        return 12
    return None


def classify_sheet_scope(name: str, title_rows: Sequence[str] = ()) -> SheetScope:
    """Decide whether a sheet reports the whole group, one division, or does not say."""
    if _SEGMENT_NAME_RE.search(name):
        return "segment"
    if any(_SEGMENT_TITLE_RE.search(t) for t in title_rows):
        return "segment"
    if _ADJUSTED_NAME_RE.search(name):
        return "neutral"
    return "group" if _GROUP_NAME_RE.search(name) else "neutral"
