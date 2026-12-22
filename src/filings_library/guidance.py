"""Revenue guidance for the next quarter, read from the issuer's own results release (pure).

Only total revenue, only the quarter after the one reported, and only wording that states an
amount or a yearly growth rate. The sentence is kept, so every number can be checked against it.

The reader works from a list of known words instead of a list of traps: every word between the
start of the statement and its amount must be one that guidance uses. "Cloud revenue", "analysts
expect" or "flat, with EBITDA of" contain a word that is not on the list and are left alone.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

_VALUE = r"(\d+(?:,\d{3})*(?:\.\d+)?)"
_UNIT = r"(billion|million)"
_DOLLAR = r"(?<![A-Za-z])(?:US)?\$\s*"
_JOIN = r"\s*(?:to|and|-|–|—)\s*"
_RANGE_RE = re.compile(
    rf"{_DOLLAR}{_VALUE}\s*{_UNIT}?{_JOIN}(?:{_DOLLAR})?{_VALUE}\s*{_UNIT}\b", re.I
)
_SPREAD_RE = re.compile(
    rf"{_DOLLAR}{_VALUE}\s*{_UNIT},?\s*(?:±|\+/-|\+/−|plus\s+or\s+minus)\s*"
    rf"(?:{_DOLLAR}{_VALUE}\s*{_UNIT}\b|(\d+(?:\.\d+)?)\s*(?:%|percent))",
    re.I,
)
_PERCENTS = r"(?<![-−–(\d.])(\d+(?:\.\d+)?)\s*%\s*(?:to|and|-|–)\s*(\d+(?:\.\d+)?)\s*%"
_GROWTH_RE = re.compile(_PERCENTS)
_DOLLAR_GROWTH_RE = re.compile(
    _PERCENTS
    + r"\s*in\s+(?:(?:both\s+)?constant[\s-]+currency\s+and\s+)?(?:USD|U\.S\.\s+dollars)\b",
    re.I,
)
_REVENUE_RE = re.compile(r"\b(?:net\s+)?(?:revenues?|sales)\b", re.I)
_OUTLOOK_RE = re.compile(
    r"\b(?:expect|anticipat|outlook|guidance|forecast|project)\w*|±|\+/-|plus or minus", re.I
)
_WHOLE_YEAR_RE = re.compile(r"\b(?:full[\s-]year|fiscal\s+(?:year\s+)?20\d{2}|annual|year)\b", re.I)
_QUARTER_RE = re.compile(
    r"\b(?:(first|second|third|fourth)(?:\s+fiscal)?[\s-]+quarter|f?q([1-4])(?:\b|(?=[-\s]?(?:fy)?\d{2})))",
    re.I,
)
_WORDS = {"first": 1, "second": 2, "third": 3, "fourth": 4}
_KNOWN_WORDS = frozenset(
    """a an the we our its company corporation management for of in to be is are will at from between
    expect expects expected expecting forecast forecasts forecasting forecasted project
    projects projected anticipate anticipates anticipated estimate estimates estimated guidance
    outlook range ranges approximately about around currently now first second third fourth quarter
    quarterly fiscal calendar year ending ended ends total net consolidated gaap revenue revenues
    sales grow growth increase january february march april may june july august september october
    november december jan feb mar apr jun jul aug sept sep oct nov dec q1 q2 q3 q4 fq1 fq2 fq3
    fq4 usd dollars year-ago""".split()
)
# What directly follows the amount can still change its meaning.
_QUALIFIED_RE = re.compile(
    r"\A[\s,(]*(?:(?:on|in|at)\s+(?:an?\s+)?|which\s+|and\s+)?"
    r"(?:exclud\w*|non[\s-]gaap|organic|pro[\s-]?forma|adjusted|comparable|constant|run[\s-]rate|annuali[sz]ed)\b",
    re.I,
)
_SEQUENTIAL_RE = re.compile(
    r"\bsequential\w*|\bq/q\b|\bqoq\b|quarter[\s-]over[\s-]quarter|"
    r"(?:from|over|versus|compared\s+(?:to|with))\s+(?:the\s+)?(?:prior|previous|last|preceding)\s+quarter",
    re.I,
)
_SCALE = {"billion": 1e9, "million": 1e6}
_CONTEXT_LINES = 14


@dataclass(frozen=True)
class Guidance:
    low: float
    high: float
    quote: str
    basis: str  # "amount" or "growth"


def _number(text: str) -> float:
    return float(text.replace(",", ""))


def _quarters(text: str) -> list[int]:
    return [_WORDS[w.lower()] if w else int(n) for w, n in _QUARTER_RE.findall(text)]


def _all_known(text: str) -> bool:
    words = re.findall(r"[a-z][a-z0-9.]*|%|[$€£¥]", text.lower().replace("-", " "))
    return all(word.rstrip(".") in _KNOWN_WORDS for word in words)


def _amount(sentence: str) -> tuple[int, int, float, float] | None:
    """Start, end, low and high of the first amount that is a range or a spread."""
    found = [m for m in (_RANGE_RE.search(sentence), _SPREAD_RE.search(sentence)) if m]
    if not found:
        return None
    match = min(found, key=lambda m: m.start())
    if match.re is _RANGE_RE:
        first, first_unit, second, unit = match.groups()
        scale = _SCALE[unit.lower()]
        low = _number(first) * (_SCALE[first_unit.lower()] if first_unit else scale)
        high = _number(second) * scale
    else:
        middle, unit, spread, spread_unit, percent = match.groups()
        centre = _number(middle) * _SCALE[unit.lower()]
        width = (
            centre * float(percent) / 100.0
            if percent
            else _number(spread) * _SCALE[spread_unit.lower()]
        )
        low, high = centre - width, centre + width
    return (match.start(), match.end(), low, high) if 0 < low <= high <= 1.5 * low else None


def _growth(sentence: str, base: float | None) -> tuple[int, int, float, float] | None:
    """Yearly growth in reported dollars; constant-currency growth is a different number."""
    first = _GROWTH_RE.search(sentence)
    if first is None or base is None or base <= 0 or _SEQUENTIAL_RE.search(sentence):
        return None
    stated: re.Match[str] | None = first
    if re.search(r"constant[\s-]+currenc", sentence, re.I):
        stated = _DOLLAR_GROWTH_RE.search(sentence)
    if stated is None:
        return None
    low, high = (base * (1 + float(g) / 100.0) for g in stated.groups())
    return (first.start(), stated.end(), low, high) if low <= high else None


def _tail_changes_it(tail: str) -> bool:
    """Whether the words after the amount give it another period, scope, currency or basis."""
    if _QUALIFIED_RE.match(tail):
        return True
    clause, *rest = re.split(r"[.;|]|,\s|\)|\s(?=and\b|or\b|with\b|which\b)", tail, maxsplit=1)
    following = rest[0] if rest else ""
    limits = [clause]
    if re.match(r"\s*\(?(?:for|in|on|from|at)\b", following):
        limits.append(re.split(r"[.;|,)]", following, maxsplit=1)[0])
    return any(not _all_known(part) or _WHOLE_YEAR_RE.search(part) for part in limits)


def _is_own_column(lines: Sequence[str], index: int, start: int, target: int) -> bool:
    """In a table the amount must stand under no other period, and must be the row's only one."""
    line = lines[index]
    if "|" not in line:
        return True
    ranges = {
        tuple(m.groups()) for pattern in (_RANGE_RE, _SPREAD_RE) for m in pattern.finditer(line)
    }
    if len(ranges) > 1:
        return False
    column = line[:start].count("|")
    for above in reversed(lines[:index]):
        if not above.startswith("|"):
            break
        cells = above.split("|")
        heading = cells[column].strip() if column < len(cells) else ""
        if len(heading) > 45:
            continue  # A bullet list set as a table, not a column heading.
        quarters = set(_quarters(heading))
        if quarters - {target} or re.search(r"\b(?:prior|previous|actual)\b", heading, re.I):
            return False
        if not quarters and _WHOLE_YEAR_RE.search(heading):
            return False
    return True


_PART_RE = re.compile(
    r"\b(?:segments?|divisions?|business\s+units?|cloud|services|products?|advertising|"
    r"data\s+cent(?:er|re))\b",
    re.I,
)


def _heading_quarter(lines: Sequence[str], index: int, years: Collection[int]) -> int | None:
    """The quarter named by the nearest line above that introduces an outlook.

    A heading for another period or for a part of the company ends the search.
    """
    for line in reversed(lines[max(0, index - _CONTEXT_LINES) : index]):
        introduces = bool(_OUTLOOK_RE.search(line))
        quarters = _quarters(line)
        if introduces and quarters:
            named = {int(y) for y in re.findall(r"\b20\d{2}\b", line)}
            # A table may offer a GAAP and a non-GAAP column; a heading speaks for all below it.
            other_basis = "|" not in line and re.search(r"\bnon[\s-]gaap\b", line, re.I)
            if (
                other_basis
                or _PART_RE.search(line.split("$")[0])
                or (years and not named <= set(years))
            ):
                return None
            both = re.search(r"\bfull[\s-]year\b|\band\s+(?:fiscal|annual)\b", line, re.I)
            return None if both or len(set(quarters)) > 1 else quarters[-1]
        if introduces and _WHOLE_YEAR_RE.search(line):
            return None
        whole = re.fullmatch(
            r"(?:(?:total\s+)?company|consolidated|group|gaap)?\s*(?:financial\s+)?"
            r"(?:results|highlights|summary|metrics|targets)?\s*:?",
            line,
            re.I,
        )
        if re.match(r"[A-Z][^|.:;$%]{2,70}:?\Z", line) and not introduces and not whole:
            return None
    return None


def next_quarter_revenue(
    text: str,
    reported_quarter: int,
    *,
    year_ago: float | None = None,
    years: Collection[int] = (),
) -> Guidance | None:
    """Find guidance for the quarter after `reported_quarter` (1 to 4) in a results release.

    `year_ago` is the revenue of the guided quarter one year earlier, needed for growth rates.
    `years` are the years the guided quarter may be called by, fiscal or calendar.
    Returns None when nothing qualifies or when two statements disagree.
    """
    target = reported_quarter % 4 + 1
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    found: list[Guidance] = []
    for index, line in enumerate(lines):
        for sentence in re.split(r"(?<=[a-z)%][.;])\s+(?=[A-Z“\"])", line):
            for basis, span in (
                ("amount", _amount(sentence)),
                ("growth", _growth(sentence, year_ago)),
            ):
                if span is None:
                    continue
                start, end, low, high = span
                lead = sentence[:start]
                named_years = {int(y) for y in re.findall(r"\b20\d{2}\b", lead)}
                tail = sentence[end:]
                if (
                    not _REVENUE_RE.search(lead)
                    or not _all_known(lead)
                    or _tail_changes_it(tail)
                    or (years and not named_years <= set(years))
                    or not _is_own_column(lines, index, line.find(sentence) + start, target)
                ):
                    continue
                changes = bool(re.search(r"\b(?:grow|growth|increase)\b", lead, re.I))
                if basis == "amount" and changes:
                    continue  # "growth of $200 million" is a step, not a level.
                clause = re.split(r"[.;|(]|,\s", tail, maxsplit=1)[0] if basis == "amount" else tail
                if set(_quarters(clause)) - {target}:
                    continue
                own = _quarters(lead)
                if own:
                    fits = set(own) == {target} and bool(_OUTLOOK_RE.search(sentence))
                else:
                    # "2027 revenue" is the year, whatever the heading says.
                    fits = not named_years and _heading_quarter(lines, index, years) == target
                if fits:
                    found.append(Guidance(round(low), round(high), sentence[:400], basis))
                    break
    if not found:
        return None
    first = found[0]
    if any(
        abs(g.low - first.low) > 0.002 * first.low or abs(g.high - first.high) > 0.002 * first.high
        for g in found
    ):
        return None
    return first


def verdict(actual: float, guidance: Mapping[str, float]) -> str:
    if actual > guidance["high"]:
        return "above"
    return "below" if actual < guidance["low"] else "within"


def _shift(period: str, quarters: int) -> str:
    year, quarter = int(period[:4]), int(period[-1])
    index = year * 4 + quarter - 1 + quarters
    return f"{index // 4}-Q{index % 4 + 1}"


def add_guidance(
    summary: dict[str, Any], releases_after: Callable[[str], Sequence[Mapping[str, str]]]
) -> None:
    """Add what the issuer had guided for this quarter, and what it guides for the next one.

    `releases_after` returns the results releases that followed a quarter's end. The guidance for
    this quarter is in the release of the quarter before it.
    """
    history = summary.pop("revenue_history", {})
    period, end = str(summary.get("period") or ""), str(summary.get("period_end") or "")
    revenue = next((ln for ln in summary["lines"] if ln["key"] == "revenue"), None)
    if not re.fullmatch(r"\d{4}-Q[1-4]", period) or not end or revenue is None:
        return
    if revenue["unit"] != "USD":
        return  # The wording is read in dollars.

    def read(reported: str) -> dict[str, Any] | None:
        ended = history.get(reported, {}).get("end")
        guided_years = {int(_shift(reported, 1)[:4])}
        if ended:
            guided_years.add((date.fromisoformat(ended[:10]) + timedelta(days=91)).year)
        base = history.get(_shift(reported, -3), {}).get("value")
        for release in releases_after(ended) if ended else ():
            found = next_quarter_revenue(
                release["text"], int(reported[-1]), year_ago=base, years=guided_years
            )
            if found is not None:
                return {
                    "period": _shift(reported, 1),
                    "metric": "revenue",
                    "low": found.low,
                    "high": found.high,
                    "basis": found.basis,
                    "quote": found.quote,
                    "document_id": release["document_id"],
                }
        return None

    earlier = read(_shift(period, -1))
    if earlier is not None:
        summary["guidance"] = earlier | {"verdict": verdict(revenue["value"], earlier)}
    outlook = read(period)
    if outlook is not None:
        summary["outlook"] = outlook
