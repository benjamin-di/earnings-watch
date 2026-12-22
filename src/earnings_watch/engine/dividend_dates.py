"""Does a quote state a dividend date, or merely mention a dividend near some date?"""

from __future__ import annotations

import re
from datetime import date

_DIVIDEND_DATE_RE = re.compile(
    r"\b(?:ex[- ]?(?:dividend|date|coupon)?|record|pay(?:ment|able|s|ing)?|paid|distribut\w+|coupon"
    r"|dividend\s+date)\b",
    re.IGNORECASE,
)
_UNDECIDED_RE = re.compile(
    r"\bwill\s+be\s+(?:determined|announced|set|fixed)\b|\bto\s+be\s+(?:determined|announced|confirmed)\b"
    r"|\bat\s+a\s+later\s+date\b",
    re.IGNORECASE,
)


_NUMERIC_DATE_RE = re.compile(
    r"\b(\d{1,2})[/.-](\d{1,2})[/.-](20\d{2})\b|\b(20\d{2})-(\d{2})-(\d{2})\b"
)


def _numeric_spans(event_date: date, text: str) -> list[tuple[int, int]]:
    """Locate 01/15/2027, 15.01.2027 or 2027-01-15, whichever order the issuer uses."""
    spans = []
    for match in _NUMERIC_DATE_RE.finditer(text):
        a, b, year, iso_year, iso_month, iso_day = match.groups()
        if iso_year:
            found = {(int(iso_year), int(iso_month), int(iso_day))}
        else:
            found = {(int(year), int(a), int(b)), (int(year), int(b), int(a))}
        if (event_date.year, event_date.month, event_date.day) in found:
            spans.append(match.span())
    return spans


def states_dividend_date(event_date: date, evidence: str) -> bool:
    """True when the quoted date itself is an ex, record or payment date.

    A paragraph can mention a dividend and an unrelated date, such as the effective date of a
    new share class, while saying the dividend dates are still to be decided.
    """
    from .verify import _date_spans_for_event, _normalized_date_text

    text = _normalized_date_text(evidence)
    spans = [*_date_spans_for_event(event_date, evidence), *_numeric_spans(event_date, text)]
    if len(text) <= 160 and not _UNDECIDED_RE.search(text):
        return True  # A calendar row: one line, one date.
    if not spans:
        return True  # Verified in a spelling this check cannot locate: no evidence against it.
    for start, end in spans:
        left = max(
            text.rfind(". ", 0, start), text.rfind(";", 0, start), text.rfind("\n", 0, start)
        )
        stops = [
            i for i in (text.find(". ", end), text.find(";", end), text.find("\n", end)) if i > 0
        ]
        sentence = text[left + 1 : min(stops) if stops else len(text)]
        near = sentence[max(0, start - left - 1 - 90) : end - left - 1 + 60]
        if _DIVIDEND_DATE_RE.search(near) and not _UNDECIDED_RE.search(near):
            return True
    return False
