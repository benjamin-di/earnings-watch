"""Canonical fiscal-period normalization and expected-vs-actual filings reconciliation."""

from __future__ import annotations

import calendar
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

_ISO_DATE_RE = re.compile(r"^(20\d{2})-(\d{2})-(\d{2})$")
_CANONICAL_PERIOD_RE = re.compile(r"^(20\d{2})(FY|Q[1-4]|H[12])$")

_MONTH_MAP = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_PROSE_ENDED_RE = re.compile(
    r"(?:(six|three|nine|twelve)\s+months|year|half[- ]?year)\s+ended\s+(?:\d{1,2}\s+)?"
    r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"(?:\s+\d{1,2})?,?\s+(20\d{2})",
    re.I,
)
_INTERIM_YEAR_RE = re.compile(
    r"\b(20\d{2})\s+(?:interim|half[- ]?year)\s+(?:report|results|financial)\b"
    r"|\b(?:interim|half[- ]?year)\s+(?:report|results)\s+(?:for\s+)?(20\d{2})\b",
    re.I,
)
_ANNUAL_YEAR_RE = re.compile(
    r"\b(20\d{2})\s+(?:annual|full[- ]?year)\s+(?:report|results|financial|accounts|review)\b"
    r"|\b(?:annual|full[- ]?year)\s+(?:report|results|accounts)\s+(?:for\s+)?(20\d{2})\b"
    r"|\b(?:q4|h2)\s+(20\d{2})\s+annual\s+report\b",
    re.I,
)

# Valid 2-digit fiscal year suffix (2015..2039) not followed by form suffixes (-K/-Q/-F) or a month name
_YR2_OR_4 = r"(20\d{2}|(?:1[5-9]|2\d|3\d)(?!-(?:[KF]|Q)\b|\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)))"


def _yr4(raw: str) -> str:
    return raw if len(raw) == 4 else f"20{raw}"


_TOKEN_PATTERNS: tuple[tuple[re.Pattern[str], Any], ...] = (
    # "FY2025 Q3" / "FY2025-Q3" / "FY26-Q1" / "FY 2026 H1" MUST match before bare "FY2025"
    (
        re.compile(rf"\bFY\s*{_YR2_OR_4}[\s/_-]*F?Q([1-4])\b", re.I),
        lambda m: f"{_yr4(m.group(1))}Q{m.group(2)}",
    ),
    (
        re.compile(rf"\bFY\s*{_YR2_OR_4}[\s/_-]*H([12])\b", re.I),
        lambda m: f"{_yr4(m.group(1))}H{m.group(2)}",
    ),
    (
        re.compile(r"\b(20\d{2})[\s/_-]*F?Q([1-4])\b", re.I),
        lambda m: f"{m.group(1)}Q{m.group(2)}",
    ),
    (
        re.compile(rf"\bF?Q([1-4])\s*(?:FY\s*)?{_YR2_OR_4}\b", re.I),
        lambda m: f"{_yr4(m.group(2))}Q{m.group(1)}",
    ),
    (
        re.compile(r"\b([1-4])Q(1[5-9]|2\d|3\d)\b", re.I),
        lambda m: f"20{m.group(2)}Q{m.group(1)}",
    ),
    (
        re.compile(r"\b(20\d{2})[\s/_-]*H([12])\b", re.I),
        lambda m: f"{m.group(1)}H{m.group(2)}",
    ),
    (
        re.compile(rf"\b([12])H\s*(?:FY\s*)?{_YR2_OR_4}\b", re.I),
        lambda m: f"{_yr4(m.group(2))}H{m.group(1)}",
    ),
    (
        re.compile(rf"\bH([12])\s*(?:FY\s*)?{_YR2_OR_4}\b", re.I),
        lambda m: f"{_yr4(m.group(2))}H{m.group(1)}",
    ),
    (
        re.compile(rf"\b(3M|6M|9M)\s*{_YR2_OR_4}\b", re.I),
        lambda m: f"{_yr4(m.group(2))}" + {"3M": "Q1", "6M": "H1", "9M": "Q3"}[m.group(1).upper()],
    ),
    (
        re.compile(rf"\bFY\s*{_YR2_OR_4}\b", re.I),
        lambda m: f"{_yr4(m.group(1))}FY",
    ),
)


def is_valid_canonical_period(period: str | None) -> bool:
    return bool(period and _CANONICAL_PERIOD_RE.match(period.strip()))


def iso_date_to_fiscal_period(
    iso_date: str,
    *,
    form_family: str,
    fy_end_month: int = 12,
    period_scheme: str = "calendar-q",
) -> str | None:
    """Map a period-end ISO date (`YYYY-MM-DD`) to a canonical fiscal period key.

    Snaps 52/53-week fiscal period ends that spill into days 1..7 of the next
    calendar month back to the prior month before quarter/FY calculation.
    """
    m = _ISO_DATE_RE.match(iso_date.strip())
    if not m:
        return None
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (1 <= month <= 12) or not (1 <= day <= 31):
        return None
    # Snap 52/53-week early-month period ends (e.g. 2026-01-03 -> Dec 2025)
    if day <= 7:
        if month == 1:
            year -= 1
            month = 12
        else:
            month -= 1
    fy_m = fy_end_month if 1 <= fy_end_month <= 12 else 12
    # Elapsed months since the previous fiscal year end (1..12)
    elapsed = (month - fy_m - 1) % 12 + 1
    fiscal_year = year if month <= fy_m else year + 1
    if form_family == "annual_report" or (elapsed == 12 and form_family != "quarterly_report"):
        return f"{fiscal_year}FY"
    # An interim report of a quarterly reporter can also be on three or nine months.
    if period_scheme == "half-year" or (form_family == "interim_report" and elapsed not in (3, 9)):
        half = 1 if elapsed <= 6 else 2
        return f"{fiscal_year}H{half}" if half == 1 else f"{fiscal_year}FY"
    quarter = min(4, (elapsed - 1) // 3 + 1)
    return f"{fiscal_year}Q{quarter}"


# Bump when a rule changes: stored documents are then labelled again.
FISCAL_PERIOD_RULES = "3"
_NOT_A_PERIOD_RESULT_RE = re.compile(
    r"\bstress\s+test|\bmonthly\b|\btender\b|\bauction\b|\bbuy-?back", re.I
)


_ORDINAL_QUARTER_RE = re.compile(
    r"\b(?:(first|second|third|fourth)|([1-4])(?:st|nd|rd|th))[\s-]+(?:fiscal[\s-]+)?quarter\b\s*(?:of\s+)?"
    r"(?:fiscal\s+(?:year\s+)?)?",
    re.I,
)


def _quarter_number(match: re.Match[str]) -> int:
    word = (match.group(1) or "").lower()
    return ("first", "second", "third", "fourth").index(word) + 1 if word else int(match.group(2))


def _repeats_filing_date(period_end: str, filing_date: str | None) -> bool:
    try:
        gap = date.fromisoformat((filing_date or "")[:10]) - date.fromisoformat(period_end[:10])
    except ValueError:
        return False
    return abs(gap.days) <= 1


def _last_closed_quarter(filing_date: str, fy_end_month: int) -> date:
    """The newest fiscal quarter-end that a release of this day can report on."""
    latest = date.fromisoformat(filing_date[:10]) - timedelta(days=1)
    ends = (_add_months_end(latest.year, latest.month, -back) for back in range(4))
    return next(e for e in ends if e <= latest and (e.month - fy_end_month) % 3 == 0)


def normalize_fiscal_period(
    *,
    period_end: str | None = None,
    title: str | None = None,
    filing_date: str | None = None,
    form_family: str = "",
    fy_end_month: int = 12,
    period_scheme: str = "calendar-q",
) -> str | None:
    """Deterministically normalize a document's period into `YYYYFY`, `YYYYQ1..4`, or `YYYYH1..2`.

    The SEC index repeats the filing date when a filing states no period. A results release of
    that day reports on the period its title states, or else on the quarter closed before it, not
    on the running one.
    """
    raw_pe = (period_end or "").strip()
    if form_family == "results_release" and _repeats_filing_date(raw_pe, filing_date):
        if _NOT_A_PERIOD_RESULT_RE.search(title or ""):
            return None
        ordinal = _ORDINAL_QUARTER_RE.search(title or "")
        named = _ORDINAL_QUARTER_RE.sub(lambda m: f"Q{_quarter_number(m)} ", title or "")
        stated = normalize_fiscal_period(
            title=named, fy_end_month=fy_end_month, period_scheme=period_scheme
        )
        # "Third quarter ... FY2026" names a quarter even where only the year could be read.
        if stated is not None and not (ordinal and stated.endswith("FY")):
            quarterly = period_scheme != "half-year"
            return re.sub(r"H1\Z", "Q2", stated) if quarterly else stated
        closed = _last_closed_quarter(str(filing_date), fy_end_month)
        return iso_date_to_fiscal_period(
            closed.isoformat(),
            form_family=form_family,
            fy_end_month=fy_end_month,
            period_scheme=period_scheme,
        )
    if is_valid_canonical_period(raw_pe):
        return raw_pe

    if raw_pe and _ISO_DATE_RE.match(raw_pe):
        mapped = iso_date_to_fiscal_period(
            raw_pe,
            form_family=form_family,
            fy_end_month=fy_end_month,
            period_scheme=period_scheme,
        )
        if mapped:
            return mapped

    for text in (raw_pe, (title or "").strip()):
        if not text:
            continue

        # For annual reports, prioritize explicit Annual Report year before Q4/H2 tokens
        if form_family == "annual_report":
            ar_first = _ANNUAL_YEAR_RE.search(text)
            if ar_first:
                yr_str = ar_first.group(1) or ar_first.group(2) or ar_first.group(3)
                if yr_str:
                    return f"{yr_str}FY"

        for pat, fn in _TOKEN_PATTERNS:
            hit = pat.search(text)
            if hit:
                cand = str(fn(hit))
                if is_valid_canonical_period(cand):
                    return cand

        prose = _PROSE_ENDED_RE.search(text)
        if prose:
            span = (prose.group(1) or "").lower()
            month = _MONTH_MAP.get(prose.group(2).lower(), 0)
            yr = int(prose.group(3))
            if month:
                last_day = calendar.monthrange(yr, month)[1]
                inferred_fam = (
                    "interim_report"
                    if span == "six" or "half" in prose.group(0).lower()
                    else ("annual_report" if span in ("", "twelve") else "quarterly_report")
                )
                mapped = iso_date_to_fiscal_period(
                    f"{yr:04d}-{month:02d}-{last_day:02d}",
                    form_family=inferred_fam,
                    fy_end_month=fy_end_month,
                    period_scheme=period_scheme,
                )
                if mapped:
                    return mapped

        ar_hit = _ANNUAL_YEAR_RE.search(text)
        if ar_hit:
            yr_str = ar_hit.group(1) or ar_hit.group(2) or ar_hit.group(3)
            if yr_str:
                return f"{yr_str}FY"

        ir_hit = _INTERIM_YEAR_RE.search(text)
        if ir_hit:
            yr_str = ir_hit.group(1) or ir_hit.group(2)
            if yr_str:
                return f"{yr_str}H1"

    return None


@dataclass(frozen=True)
class ExpectedPeriod:
    fiscal_period: str
    period_end: date
    kind: str  # "annual" | "quarterly" | "half_year"
    due_date: date
    required_families: frozenset[str]


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _add_months_end(base_year: int, base_month: int, delta_months: int) -> date:
    total = base_year * 12 + (base_month - 1) + delta_months
    yr, mo0 = divmod(total, 12)
    return _month_end(yr, mo0 + 1)


# European banks publish some quarters only as a data supplement; that is still the results.
_RESULTS_FAMILIES = frozenset(
    {"quarterly_report", "interim_report", "results_release", "financial_statements", "databook"}
)


def expected_periods(
    *,
    fy_end_month: int = 12,
    period_scheme: str = "calendar-q",
    today: date | None = None,
    completed_fiscal_years: int = 2,
    earliest_filing_date: date | None = None,
    listed_on: date | None = None,
) -> list[ExpectedPeriod]:
    """Generate expected accounting periods over the last N completed fiscal years + YTD."""
    ref = today or date.today()
    fy_m = fy_end_month if 1 <= fy_end_month <= 12 else 12
    this_fy_end = _month_end(ref.year, fy_m)
    latest_completed_fy = ref.year if this_fy_end <= ref else ref.year - 1
    first_fy = latest_completed_fy - max(1, completed_fiscal_years) + 1
    last_fy = latest_completed_fy + 1

    periods: list[ExpectedPeriod] = []
    for fy in range(first_fy, last_fy + 1):
        fy_end = _month_end(fy, fy_m)
        if period_scheme == "half-year":
            h1_end = _add_months_end(fy, fy_m, -6)
            if h1_end <= ref:
                periods.append(
                    ExpectedPeriod(
                        fiscal_period=f"{fy}H1",
                        period_end=h1_end,
                        kind="half_year",
                        due_date=h1_end + timedelta(days=90),
                        required_families=_RESULTS_FAMILIES,
                    )
                )
        else:
            for q_idx, offset in ((1, -9), (2, -6), (3, -3)):
                q_end = _add_months_end(fy, fy_m, offset)
                if q_end <= ref:
                    periods.append(
                        ExpectedPeriod(
                            fiscal_period=f"{fy}Q{q_idx}",
                            period_end=q_end,
                            kind="quarterly",
                            due_date=q_end + timedelta(days=60),
                            required_families=_RESULTS_FAMILIES,
                        )
                    )
        if fy_end <= ref:
            periods.append(
                ExpectedPeriod(
                    fiscal_period=f"{fy}FY",
                    period_end=fy_end,
                    kind="annual",
                    due_date=fy_end + timedelta(days=120),
                    required_families=frozenset({"annual_report"}),
                )
            )

    if earliest_filing_date is not None:
        floor = earliest_filing_date - timedelta(days=400)
        periods = [p for p in periods if p.period_end >= floor]

    if listed_on is not None:
        # The prospectus covers everything before the listing; reporting duties start after it.
        periods = [p for p in periods if p.period_end >= listed_on]

    periods.sort(key=lambda p: p.period_end, reverse=True)
    return periods


def _verdict_active(verdict: Mapping[str, Any] | None, *, now_dt: datetime) -> bool:
    if not verdict:
        return False
    raw = verdict.get("next_retry_at")
    if not raw:
        return True
    try:
        dt = datetime.fromisoformat(str(raw))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt > now_dt
    except (ValueError, TypeError):
        return False


def reconcile_issuer_periods(
    docs: Sequence[Mapping[str, Any]],
    *,
    fy_end_month: int = 12,
    period_scheme: str = "calendar-q",
    today: date | None = None,
    completed_fiscal_years: int = 2,
    verdicts: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Reconcile stored documents against expected accounting periods for one issuer."""
    ref = today or date.today()
    now_dt = datetime(ref.year, ref.month, ref.day, tzinfo=timezone.utc)
    verdict_map = verdicts or {}

    fams_by_period: dict[str, set[str]] = {}
    earliest_date: date | None = None
    offering_dates: list[date] = []
    report_dates: list[date] = []
    unmatched_periodic = 0

    for doc in docs:
        fam = str(doc.get("form_family") or "")
        fd_raw = str(doc.get("filing_date") or "")
        if _ISO_DATE_RE.match(fd_raw):
            try:
                fd_dt = date.fromisoformat(fd_raw)
                if earliest_date is None or fd_dt < earliest_date:
                    earliest_date = fd_dt
                if fam == "offering":
                    offering_dates.append(fd_dt)
                elif fam in _RESULTS_FAMILIES or fam == "annual_report":
                    report_dates.append(fd_dt)
            except ValueError:
                pass
        fp = str(doc.get("fiscal_period") or "").strip() or normalize_fiscal_period(
            period_end=doc.get("period_end"),
            title=doc.get("title"),
            filing_date=fd_raw,
            form_family=fam,
            fy_end_month=fy_end_month,
            period_scheme=period_scheme,
        )
        if fp:
            fams_by_period.setdefault(fp, set()).add(fam)
            if fp.endswith("H1"):
                fams_by_period.setdefault(fp[:-2] + "Q2", set()).add(fam)
            elif fp.endswith("Q2"):
                fams_by_period.setdefault(fp[:-2] + "H1", set()).add(fam)
        elif fam in {
            "annual_report",
            "quarterly_report",
            "interim_report",
            "results_release",
            "presentation",
        }:
            unmatched_periodic += 1

    # An offering with no earlier periodic report is the IPO; later ones are follow-on issues.
    first_offering = min(offering_dates, default=None)
    newly_listed = first_offering is not None and not any(d < first_offering for d in report_dates)
    schedule = expected_periods(
        listed_on=first_offering if newly_listed else None,
        fy_end_month=fy_end_month,
        period_scheme=period_scheme,
        today=ref,
        completed_fiscal_years=completed_fiscal_years,
        earliest_filing_date=earliest_date if len(docs) <= 3 else None,
    )

    rows: list[dict[str, Any]] = []
    overdue_missing: list[dict[str, str]] = []
    complete_count = 0

    for exp in schedule:
        present_fams = fams_by_period.get(exp.fiscal_period, set())
        fulfilled = bool(present_fams & exp.required_families)
        slot_name = "annual_report" if exp.kind == "annual" else "periodic_results"
        verdict = verdict_map.get((exp.fiscal_period, slot_name))
        is_not_published = bool(
            verdict
            and verdict.get("status") == "not_published"
            and _verdict_active(verdict, now_dt=now_dt)
        )

        if fulfilled:
            status = "complete"
            complete_count += 1
        elif is_not_published:
            status = "not_published"
        elif ref > exp.due_date:
            status = "overdue_missing"
            overdue_missing.append(
                {
                    "fiscal_period": exp.fiscal_period,
                    "period_end": exp.period_end.isoformat(),
                    "slot": slot_name,
                    "due_date": exp.due_date.isoformat(),
                }
            )
        else:
            status = "expected_soon"

        rows.append(
            {
                "fiscal_period": exp.fiscal_period,
                "period_end": exp.period_end.isoformat(),
                "kind": exp.kind,
                "due_date": exp.due_date.isoformat(),
                "status": status,
                "families_present": sorted(present_fams),
            }
        )

    return {
        "expected_count": len(schedule),
        "complete_count": complete_count,
        "overdue_count": len(overdue_missing),
        "overdue_missing": overdue_missing,
        "unmatched_periodic_docs": unmatched_periodic,
        "periods": rows,
    }
