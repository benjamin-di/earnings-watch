"""Deterministic grammar for numeric values printed in financial statements.

Pure Python, zero external dependencies. Handles accounting parentheses `(1,234)`,
leading minus/en-dash including space-separated negatives (`– 554`), nil dashes
(`-`, `–`, `—`) with optional trailing footnote markers (`–*`), thousand/decimal
separator disambiguation, and currency/scale header detection.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

PRINTED_NIL_VALUES = frozenset({"-", "–", "—", "−"})

REPORTING_CURRENCY_TOKENS: dict[str, tuple[str, ...]] = {
    "EUR": ("EUR", "€"),
    "USD": ("USD", "US$", "$"),
    "GBP": ("GBP", "£"),
    "HKD": ("HKD", "HK$"),
    "AUD": ("AUD", "A$"),
    "CNY": ("RMB", "CNY", "¥"),
    "JPY": ("JPY",),
    "CHF": ("CHF",),
    "KRW": ("KRW", "₩"),
    "SEK": ("SEK", "kr"),
    "NOK": ("NOK",),
    "DKK": ("DKK",),
}

_CURRENCY_TOKEN_PATTERN = (
    "(?:"
    + "|".join(
        re.escape(token)
        for token in sorted(
            {token for tokens in REPORTING_CURRENCY_TOKENS.values() for token in tokens},
            key=lambda token: (-len(token), token),
        )
    )
    + ")"
)

_PRINTED_NUMBER_PATTERN = re.compile(
    rf"^[\s\u00a0]*(?P<currency_outer>{_CURRENCY_TOKEN_PATTERN})?[\s\u00a0]*"
    r"(?P<open>\()?[\s\u00a0]*"
    rf"(?P<currency_before>{_CURRENCY_TOKEN_PATTERN})?[\s\u00a0]*"
    r"(?P<sign>[+−–—-])?[\s\u00a0]*"
    r"(?P<number>(?:\d{1,3}(?:[ ,.'\u00a0]\d{3})+|\d+)(?:[.,]\d+)?)"
    rf"[\s\u00a0]*(?P<currency_after>{_CURRENCY_TOKEN_PATTERN})?"
    r"[\s\u00a0]*(?P<suffix>k|thousand|m|mn|million|bn|billion)?"
    r"[\s\u00a0]*(?P<percent>%)?"
    r"[\s\u00a0]*(?P<close>\))?[\s\u00a0]*$",
    re.IGNORECASE,
)

_PRINTED_VALUE_FOOTNOTE_SUFFIX = re.compile(
    r"(?:[\u00b9\u00b2\u00b3\u00b0\u2070\u2074-\u2079]+"
    r"(?:\s*[,;]\s*[\u00b9\u00b2\u00b3\u2070\u2074-\u2079]+)*"
    r"|\s+\[\d+\]|[*†‡]+)\s*$"
)

_SUFFIX_SCALES: dict[str, float] = {
    "k": 1_000.0,
    "thousand": 1_000.0,
    "m": 1_000_000.0,
    "mn": 1_000_000.0,
    "million": 1_000_000.0,
    "bn": 1_000_000_000.0,
    "billion": 1_000_000_000.0,
}

_UNIT_HEADER_PATTERNS: tuple[tuple[re.Pattern[str], str, float], ...] = (
    (re.compile(r"\b(?:USD|US\$)\s*[’'`]?\s*000\b", re.I), "USD", 1_000.0),
    (re.compile(r"\b(?:RMB|CNY)\s*[’'`]?\s*000\b", re.I), "CNY", 1_000.0),
    (re.compile(r"\b(?:HKD|HK\$)\s*[’'`]?\s*000\b", re.I), "HKD", 1_000.0),
    (re.compile(r"\b(?:AUD|A\$)\s*[’'`]?\s*000\b", re.I), "AUD", 1_000.0),
    (re.compile(r"(?:\bEUR|€)\s*[’'`]?\s*000\b", re.I), "EUR", 1_000.0),
    (re.compile(r"(?:\bGBP|£)\s*[’'`]?\s*000\b", re.I), "GBP", 1_000.0),
    (re.compile(r"(?:^|\s)\$\s*[’'`]?\s*000\b", re.I), "", 1_000.0),
    (re.compile(r"\b(?:USD|US\$)\s*(?:m|mn|million)\b", re.I), "USD", 1_000_000.0),
    (re.compile(r"\b(?:RMB|CNY)\s*(?:m|mn|million)\b", re.I), "CNY", 1_000_000.0),
    (re.compile(r"(?:\bEUR|€)\s*(?:m|mn|million)\b", re.I), "EUR", 1_000_000.0),
    (re.compile(r"\b(?:AUD|A\$)\s*(?:m|mn|million)\b", re.I), "AUD", 1_000_000.0),
    (re.compile(r"(?:\bGBP|£)\s*(?:m|mn|million)\b", re.I), "GBP", 1_000_000.0),
)


@dataclass(frozen=True)
class PrintedNumber:
    """Parsed numeric cell with literal token provenance."""

    preferred_reading: float
    readings: tuple[float, ...]
    explicit_sign: bool
    percent: bool
    parenthesized: bool = False
    nil: bool = False
    decimals: int = 0
    footnote: bool = False


def _integer_digits(text: str) -> tuple[str, str | None] | None:
    if text.isdigit():
        return text, None
    parts = re.split(r"[ ,.'\u00a0]", text)
    if not (
        len(parts) > 1
        and 1 <= len(parts[0]) <= 3
        and parts[0].isdigit()
        and all(part.isdigit() and len(part) == 3 for part in parts[1:])
    ):
        return None
    separators = {char for char in text if char in " ,.'\u00a0"}
    if len(separators) != 1:
        return None
    return "".join(parts), next(iter(separators))


def parse_printed_number(value: str) -> PrintedNumber | None:
    """Parse a single printed financial table cell into a `PrintedNumber`, or `None`."""
    if not value:
        return None
    normalized = value.strip()
    normalized, footnote_count = _PRINTED_VALUE_FOOTNOTE_SUFFIX.subn("", normalized)
    normalized = normalized.strip()
    if normalized in PRINTED_NIL_VALUES:
        return PrintedNumber(
            preferred_reading=0.0,
            readings=(0.0,),
            explicit_sign=False,
            percent=False,
            nil=True,
            footnote=bool(footnote_count),
        )

    match = _PRINTED_NUMBER_PATTERN.fullmatch(normalized)
    if match is None or bool(match.group("open")) != bool(match.group("close")):
        return None

    sign_tok = match.group("sign")
    parenthesized = bool(match.group("open"))
    if parenthesized and sign_tok is not None:
        return None
    magnitude = match.group("number")
    if re.fullmatch(r"0{2,}", magnitude):
        return None

    unsigned: set[float] = set()
    grouped = _integer_digits(magnitude)
    if grouped is not None:
        unsigned.add(float(grouped[0]))

    decimal_readings: dict[str, tuple[float, int]] = {}
    for decimal in (".", ","):
        if decimal not in magnitude:
            continue
        integral, _sep, fractional = magnitude.rpartition(decimal)
        integral_parsed = _integer_digits(integral)
        if integral_parsed is None or not fractional.isdigit():
            continue
        integral_digits, grouping_separator = integral_parsed
        if grouping_separator is not None and grouping_separator == decimal:
            continue
        reading = float(f"{integral_digits}.{fractional}")
        unsigned.add(reading)
        decimal_readings[decimal] = (reading, len(fractional))

    if not unsigned:
        return None

    decimals = 0
    if "." in decimal_readings:
        preferred_unsigned, decimals = decimal_readings["."]
    elif grouped is not None:
        preferred_unsigned = float(grouped[0])
    elif "," in decimal_readings:
        preferred_unsigned, decimals = decimal_readings[","]
    else:
        preferred_unsigned = next(iter(unsigned))

    negative = parenthesized or (sign_tok in {"-", "−", "–", "—"})

    def _signed(num: float) -> float:
        return -num if negative else num

    readings = {_signed(num) for num in unsigned}
    suffix = match.group("suffix")
    if suffix is not None:
        scale = _SUFFIX_SCALES[suffix.lower()]
        readings.update(r * scale for r in tuple(readings))
    percent = bool(match.group("percent"))
    if percent:
        readings.update(r / 100.0 for r in tuple(readings))

    return PrintedNumber(
        preferred_reading=_signed(preferred_unsigned),
        readings=tuple(sorted(readings)),
        explicit_sign=parenthesized or sign_tok is not None,
        percent=percent,
        parenthesized=parenthesized,
        decimals=decimals,
        footnote=bool(footnote_count),
    )


def source_precision(source_scale: float, decimals: int = 0) -> float:
    """Return half-ULP rounding precision in base currency units."""
    return float(source_scale) * (10.0 ** (-max(0, int(decimals)))) / 2.0


def detect_currency_and_scale(header_text: str, *, default_currency: str = "") -> tuple[str, float]:
    """Detect `(currency, source_scale)` from a statement header block."""
    text = header_text or ""
    currency = ""
    scale = 1.0
    for pat, ccy, sc in _UNIT_HEADER_PATTERNS:
        if pat.search(text):
            if ccy:
                currency = ccy
            scale = sc
            break

    lower = text.lower()
    if not currency:
        if "korean won" in lower or re.search(r"\bkrw\b", lower) or "₩" in text:
            currency = "KRW"
        elif (
            "expressed in rmb" in lower
            or "in rmb" in lower
            or "renminbi" in lower
            or re.search(r"\b(?:rmb|cny)\b", lower)
        ):
            currency = "CNY"
        elif "us$" in lower or "u.s. dollar" in lower or re.search(r"\busd\b", lower):
            currency = "USD"
        elif "hk$" in lower or re.search(r"\bhkd\b", lower):
            currency = "HKD"
        elif "australian dollar" in lower or "a$" in lower or re.search(r"\baud\b", lower):
            currency = "AUD"
        elif "euro" in lower or "€" in text or re.search(r"\beur\b", lower):
            currency = "EUR"
        elif "sterling" in lower or "£" in text or re.search(r"\bgbp\b", lower):
            currency = "GBP"

    if scale == 1.0:
        # Ignore "except share amounts which are in thousands" qualifiers when detecting monetary scale
        scale_text = re.sub(r"\bexcept\b[^)\n]*", "", lower)
        if re.search(r"\b(?:in\s+)?billions?\b", scale_text):
            scale = 1_000_000_000.0
        elif re.search(r"\b(?:in\s+)?millions?\b", scale_text):
            scale = 1_000_000.0
        elif re.search(r"\b(?:in\s+)?thousands?\b|\b000\b", scale_text):
            scale = 1_000.0

    return currency or default_currency, scale
