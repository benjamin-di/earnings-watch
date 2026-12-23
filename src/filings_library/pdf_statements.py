"""Deterministic PDF primary financial statement extractor (Contract A `statement_tree.json`).

Extracts Income Statement (`pnl`), Balance Sheet (`bs`), and Cash Flow (`cf`) tables from
native-text PDF filings (`pdftotext -layout` with automatic `pdftotext -raw` fallback for
duplicated-layer PDFs), with zero VLM/LLM dependencies:

- Explicit IFRS selection when a filing contains both PRC GAAP and IFRS tables
- Multi-page continuation stitching (with or without repeated headings)
- Header-anchored period & unit/currency detection (`USD'000`, `RMB'000`, `A$'000`, etc.)
- Right-to-left printed-number extraction (`printed_numbers.py`, handling `–*` and `– 554`)
- Multi-line wrapped label joining & unlabeled section-subtotal synthesis
- Stack-reduction calculation inference (sums and signed differences) verified across all columns
- Canonical `section + label` concept keys with direction-word folding for subtotal families
- Strict tie-out gate: statements with zero verified calculation equations are quarantined
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any

from filings_library.databook_extract import _canonical_period_end
from filings_library.financials import sanitize_filed_date
from filings_library.models import ArtifactKind, CompanyTarget
from filings_library.printed_numbers import (
    detect_currency_and_scale,
    parse_printed_number,
)
from filings_library.statement_tieout import (
    canonical_statement_concept,
    infer_verified_calculations,
)

if TYPE_CHECKING:
    from filings_library.cas import ContentAddressedStore
    from filings_library.store import FilingsStore

PDF_TREE_EXTRACTOR_VERSION = "pdf-layout-11"
_HIGHER_PRIORITY_METHODS = frozenset({"sec_xbrl", "esef_xbrl"})
_DOT_LEADER_RE = re.compile(r"(?:\s*\u045e)+")
_STUB_MONTH_WORDS: dict[str, int] = {
    "three": 3,
    "3": 3,
    "four": 4,
    "4": 4,
    "five": 5,
    "5": 5,
    "six": 6,
    "6": 6,
    "seven": 7,
    "7": 7,
    "eight": 8,
    "8": 8,
    "nine": 9,
    "9": 9,
    "ten": 10,
    "10": 10,
    "eleven": 11,
    "11": 11,
}
_STUB_MONTHS_ENDED_RE = re.compile(
    r"\b(three|four|five|six|seven|eight|nine|ten|eleven|3|4|5|6|7|8|9|10|11)\s+months?\s+ended\b",
    re.I,
)

_MONTH_MAP: dict[str, int] = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}
_MONTH_NAMES_PAT = "|".join(sorted(_MONTH_MAP.keys(), key=len, reverse=True))
_DAY_MONTH_RE = re.compile(
    rf"(?:\b(\d{{1,2}})[ \t]{{1,2}}({_MONTH_NAMES_PAT})\b|\b({_MONTH_NAMES_PAT})[ \t]{{1,2}}(\d{{1,2}})(?!\d)\b)",
    re.I,
)
_DOTTED_DATE_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(20\d{2})\b")
_INLINE_DATE_RE = re.compile(
    rf"(?:\b(\d{{1,2}})[ \t]{{1,2}}({_MONTH_NAMES_PAT})[ \t]{{1,2}}(?:(20\d{{2}})|['’]?(\d{{2}}))\b"
    rf"|\b({_MONTH_NAMES_PAT})[ \t]{{1,2}}(\d{{1,2}})(?:,[ \t]*|[ \t]{{1,2}})(?:(20\d{{2}})|['’]?(\d{{2}}))\b)",
    re.I,
)

_TITLE_DATE_RE = re.compile(
    r"^\s*(?:as\s+)?at\s+[^\d]*\d{0,2}[^\d]*20\d{2}(?:\s*\(?(?:un)?audited\)?)?\s*$",
    re.I,
)
_PROSE_TITLE_MULTI_DATE_RE = re.compile(
    r"^\s*(?:for\s+the\b|(?:as\s+)?at\b|.*\bended\b).*\band\b",
    re.I,
)


@dataclass(frozen=True)
class _YearCol:
    year: int
    x_start: int
    x_end: int
    year_start: int
    year_end: int
    inline_dm: tuple[int, int] | None = None


@dataclass(frozen=True)
class _DayMonthSpan:
    x_start: int
    x_end: int
    month: int
    day: int


def _is_prose_title_date_line(line: str) -> bool:
    """Return True if `line` is a prose title date line rather than a column-header row."""
    if _TITLE_DATE_RE.match(line):
        return True
    has_year = bool(re.search(r"\b20\d{2}\b", line) or _INLINE_DATE_RE.search(line))
    if _PROSE_TITLE_MULTI_DATE_RE.match(line) and has_year:
        return True
    if (
        re.search(r"for\s+the\s+|ended\s+|as\s+at\s+.*20\d{2}\s*$", line, re.I)
        and len(_extract_year_cols(line)) <= 1
    ):
        return True
    return False


def _extract_year_cols(line: str) -> list[_YearCol]:
    """Extract x-positioned column year tokens (inline dates or bare 4-digit years) from a line."""
    occupied: list[tuple[int, int]] = []
    cols: list[_YearCol] = []

    def _overlaps(start: int, end: int) -> bool:
        return any(not (end <= s or start >= e) for s, e in occupied)

    for m in _DOTTED_DATE_RE.finditer(line):
        dy_i, mo_i, yr_i = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo_i <= 12 and 1 <= dy_i <= 31:
            cols.append(
                _YearCol(
                    year=yr_i,
                    x_start=m.start(),
                    x_end=m.end(),
                    year_start=m.start(3),
                    year_end=m.end(3),
                    inline_dm=(mo_i, min(dy_i, _month_end_day(yr_i, mo_i))),
                )
            )
            occupied.append((m.start(), m.end()))

    for m in _INLINE_DATE_RE.finditer(line):
        if _overlaps(m.start(), m.end()):
            continue
        if m.group(1) and m.group(2):
            dy_i = int(m.group(1))
            mo_i = _MONTH_MAP.get(m.group(2).lower(), 0)
            if m.group(3):
                yr_i = int(m.group(3))
                yr_span = m.span(3)
            else:
                yr_i = 2000 + int(m.group(4))
                yr_span = m.span(4)
        else:
            mo_i = _MONTH_MAP.get((m.group(5) or "").lower(), 0)
            dy_i = int(m.group(6))
            if m.group(7):
                yr_i = int(m.group(7))
                yr_span = m.span(7)
            else:
                yr_i = 2000 + int(m.group(8))
                yr_span = m.span(8)
        if 1 <= mo_i <= 12 and 1 <= dy_i <= 31:
            cols.append(
                _YearCol(
                    year=yr_i,
                    x_start=m.start(),
                    x_end=m.end(),
                    year_start=yr_span[0],
                    year_end=yr_span[1],
                    inline_dm=(mo_i, min(dy_i, _month_end_day(yr_i, mo_i))),
                )
            )
            occupied.append((m.start(), m.end()))

    for m in re.finditer(r"\b(20\d{2})\b", line):
        if _overlaps(m.start(), m.end()):
            continue
        cols.append(
            _YearCol(
                year=int(m.group(1)),
                x_start=m.start(),
                x_end=m.end(),
                year_start=m.start(),
                year_end=m.end(),
                inline_dm=None,
            )
        )
        occupied.append((m.start(), m.end()))

    cols.sort(key=lambda c: c.x_start)
    return cols


def _span_col_distance(span: _DayMonthSpan, col: _YearCol) -> tuple[int, float]:
    """Return `(horizontal_gap, center_distance)` between an above day-month span and a year column."""
    gap = max(0, max(span.x_start, col.x_start) - min(span.x_end, col.x_end))
    span_center = (span.x_start + span.x_end) / 2.0
    col_center = (col.x_start + col.x_end) / 2.0
    return gap, abs(span_center - col_center)


def _resolve_bs_column_dates(
    year_cols: list[_YearCol],
    above_date_lines: list[str],
    *,
    header_text: str,
    fy_end_month: int,
) -> list[str] | None:
    """Resolve ISO dates for each Balance Sheet column using x-alignment; fail closed on ambiguity."""
    above_spans: list[_DayMonthSpan] = []
    for ln in above_date_lines:
        for m in _DAY_MONTH_RE.finditer(ln):
            if m.group(1) and m.group(2).lower() in _MONTH_MAP:
                mo = _MONTH_MAP[m.group(2).lower()]
                dy = int(m.group(1))
            elif m.group(3) and m.group(3).lower() in _MONTH_MAP:
                mo = _MONTH_MAP[m.group(3).lower()]
                dy = int(m.group(4))
            else:
                continue
            if 1 <= dy <= 31:
                max_dy = 29 if mo == 2 else _MONTH_DAYS[mo]
                above_spans.append(_DayMonthSpan(m.start(), m.end(), mo, min(dy, max_dy)))
    above_spans.sort(key=lambda s: s.x_start)

    total_cols = len(year_cols)
    resolved_dm: list[tuple[int, int] | None] = [c.inline_dm for c in year_cols]
    unresolved = [i for i, dm in enumerate(resolved_dm) if dm is None]

    # Check every above-span against inline-dated columns for conflicts or exact redundancy.
    remaining_spans: list[_DayMonthSpan] = []
    for span in above_spans:
        overlapping_inline = [
            i
            for i, c in enumerate(year_cols)
            if c.inline_dm is not None and _span_col_distance(span, c)[0] == 0
        ]
        if overlapping_inline:
            if any(year_cols[i].inline_dm != (span.month, span.day) for i in overlapping_inline):
                return None
            # Exact same (month, day) repeated directly above an inline-dated column: redundant.
            continue
        remaining_spans.append(span)

    if not unresolved:
        if remaining_spans:
            return None
    elif remaining_spans:
        if len(remaining_spans) == len(unresolved):
            assigned: dict[int, tuple[int, int]] = {}
            for span in remaining_spans:
                ranked = sorted(
                    ((_span_col_distance(span, col), idx) for idx, col in enumerate(year_cols)),
                    key=lambda item: item[0],
                )
                (g0, d0), best_idx = ranked[0]
                if best_idx not in unresolved or g0 > 6:
                    return None
                if len(ranked) > 1:
                    (g1, d1), _second_idx = ranked[1]
                    if g0 == g1 and (g0 > 0 or abs(d1 - d0) < 2.0):
                        return None
                if best_idx in assigned:
                    return None
                assigned[best_idx] = (span.month, span.day)
            for idx, dm in assigned.items():
                resolved_dm[idx] = dm
        elif len(remaining_spans) == 1 and len(unresolved) == total_cols:
            dm = (remaining_spans[0].month, remaining_spans[0].day)
            resolved_dm = [dm] * total_cols
        elif (
            len(remaining_spans) == 2
            and len(unresolved) == total_cols
            and total_cols >= 3
            and (remaining_spans[0].month, remaining_spans[0].day)
            != (remaining_spans[1].month, remaining_spans[1].day)
        ):
            first_span, second_span = remaining_spans[0], remaining_spans[1]
            group_first: list[int] = []
            group_second: list[int] = []
            for idx, col in enumerate(year_cols):
                yr_center = (col.year_start + col.year_end) / 2.0
                if yr_center >= second_span.x_start - 2:
                    group_second.append(idx)
                    resolved_dm[idx] = (second_span.month, second_span.day)
                else:
                    group_first.append(idx)
                    resolved_dm[idx] = (first_span.month, first_span.day)
            # If any year repeats across columns, a 2-span header must genuinely span any
            # multi-column group rather than sitting on one edge column and guessing the gap.
            if len({c.year for c in year_cols}) < total_cols:
                for span, grp in ((first_span, group_first), (second_span, group_second)):
                    if len(grp) < 2:
                        continue
                    span_center = (span.x_start + span.x_end) / 2.0
                    overlaps = sum(
                        1 for idx in grp if _span_col_distance(span, year_cols[idx])[0] <= 2
                    )
                    centered_between = (
                        year_cols[grp[0]].x_end < span_center < year_cols[grp[-1]].x_start
                    )
                    if overlaps < 2 and not centered_between:
                        return None
        else:
            return None
    else:
        # No above day-month spans.
        if len(unresolved) < total_cols:
            distinct_inline = {c.inline_dm for c in year_cols if c.inline_dm is not None}
            if len(distinct_inline) == 1 and len({c.year for c in year_cols}) == total_cols:
                only_dm = next(iter(distinct_inline))
                resolved_dm = [only_dm] * total_cols
            else:
                return None
        else:
            # All bare years with no day-month spans above: check month-year mentions or fallback.
            date_zone = " ".join(above_date_lines)
            month_only: list[tuple[int, int]] = []
            for m in re.finditer(r"\b([a-z]+)\s+(20\d{2})\b", date_zone, re.IGNORECASE):
                if m.group(1).lower() in _MONTH_MAP:
                    mo = _MONTH_MAP[m.group(1).lower()]
                    yr_m = int(m.group(2))
                    month_only.append((mo, _month_end_day(yr_m, mo)))
            if month_only:
                if len(month_only) == total_cols:
                    resolved_dm = [dm for dm in month_only]
                elif len(month_only) == 1 and len({c.year for c in year_cols}) == total_cols:
                    resolved_dm = [month_only[0]] * total_cols
                else:
                    return None
            elif len({c.year for c in year_cols}) == total_cols:
                return [
                    _parse_end_date_from_phrase(header_text, c.year, fy_end_month)
                    for c in year_cols
                ]
            else:
                return None

    if any(dm is None for dm in resolved_dm):
        return None
    return [
        f"{col.year:04d}-{dm[0]:02d}-{min(dm[1], _month_end_day(col.year, dm[0])):02d}"
        for col, dm in zip(year_cols, resolved_dm, strict=True)
        if dm is not None
    ]


_MONTH_DAYS: dict[int, int] = {
    1: 31,
    2: 28,
    3: 31,
    4: 30,
    5: 31,
    6: 30,
    7: 31,
    8: 31,
    9: 30,
    10: 31,
    11: 30,
    12: 31,
}

_STMT_HEADING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "pnl",
        re.compile(
            r"(?:condensed\s+)?consolidated\s+(?:interim\s+)?(?:condensed\s+)?statement[s]?\s+of\s+(?:profit|loss|income)"
            r"|(?:condensed\s+)?consolidated\s+(?:interim\s+)?income\s+statement\b",
            re.IGNORECASE,
        ),
    ),
    (
        "bs",
        re.compile(
            r"(?:condensed\s+)?consolidated\s+(?:interim\s+)?(?:condensed\s+)?statement[s]?\s+of\s+financial\s+position\b"
            r"|(?:condensed\s+)?consolidated\s+(?:interim\s+)?balance\s+sheet\b",
            re.IGNORECASE,
        ),
    ),
    (
        "cf",
        re.compile(
            r"(?:condensed\s+)?consolidated\s+(?:interim\s+)?(?:condensed\s+)?statement[s]?\s+of\s+cash\s+flows?\b"
            r"|(?:condensed\s+)?consolidated\s+(?:interim\s+)?cash\s+flow\s+statement\b",
            re.IGNORECASE,
        ),
    ),
)

_OTHER_STMT_HEADING_RE = re.compile(
    r"(?:consolidated\s+(?:condensed\s+)?statement[s]?\s+of\s+(?:changes\s+in\s+(?:equity|deficits?)|comprehensive\s+income)\b"
    r"|statement[s]?\s+of\s+consolidated\s+(?:changes\s+in\s+(?:equity|deficits?)|comprehensive\s+income)\b"
    r"|statement[s]?\s+of\s+financial\s+position\s+of\s+the\s+company\b"
    r"|company\s+balance\s+sheet[s]?\b"
    r"|notes\s+to\s+the\s+(?:condensed\s+)?(?:consolidated\s+)?(?:interim\s+|historical\s+)?financial\s+(?:statements|information|report))",
    re.IGNORECASE,
)

_STOP_NOTES_RE = re.compile(
    r"^the\s+(?:accompanying\s+)?notes\s+(?:on\s+page|form\s+an\s+integral)",
    re.IGNORECASE,
)

_STOP_PNL_SECTION_RE = re.compile(
    r"^(?:other\s+comprehensive\s+(?:income|loss)|earnings\s*/?\s*\(?loss\)?\s*per\s+share"
    r"|loss\s*/?\s*\(?earnings\)?\s*per\s+share|basic\s+and\s+diluted\b|basic\s+eps\b)",
    re.IGNORECASE,
)

_FOOTER_LINE_RE = re.compile(
    r"^(?:<!--.*?-->|\*+\s+amount\s+is\s+less\s+than|\d{1,3}|[–—-]\s*(?:[IVX]+-)?\d{1,3}\s*[–—-]"
    r"|.*(?:annual|interim|quarterly)\s+report(?:\s+\d{4})?\s+\d{1,3}$"
    r"|\d{1,3}\s+.*(?:annual|interim|quarterly)\s+report(?:\s+\d{4})?)$",
    re.IGNORECASE,
)

_HEADER_NOISE_RE = re.compile(
    r"^(?:for\s+the\s+|as\s+at\b|at\s+\d|unaudited|audited|\(?unaudited\)?|\(?audited\)?"
    r"|\(?expressed\s+in\b|notes?$|\d{4}$|rmb|usd|hkd|aud|eur|gbp|us\$|hk\$|a\$|\$)",
    re.IGNORECASE,
)

_SECTION_HEADERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("non_current_assets", re.compile(r"^non-?current\s+assets?$", re.I)),
    ("current_assets", re.compile(r"^current\s+assets?$", re.I)),
    ("current_liabilities", re.compile(r"^current\s+liabilit(?:y|ies)$", re.I)),
    ("non_current_liabilities", re.compile(r"^non-?current\s+liabilit(?:y|ies)$", re.I)),
    (
        "equity",
        re.compile(
            r"^(?:capital\s+and\s+reserves|equity|deficits?|shareholders['’]?\s+(?:equity|deficits?))$",
            re.I,
        ),
    ),
    ("operating", re.compile(r"^(?:cash\s+flows?\s+from\s+)?operating\s+activities$", re.I)),
    ("investing", re.compile(r"^(?:cash\s+flows?\s+from\s+)?investing\s+activities$", re.I)),
    ("financing", re.compile(r"^(?:cash\s+flows?\s+from\s+)?financing\s+activities$", re.I)),
)

_SPACE_MINUS_RE = re.compile(r"(?<=\s)([–—−-])[ \t](?=\d)")
_NOTE_PAREN_RE = re.compile(r"\s*\(note[s]?\s+[0-9a-z().,\s-]+\)", re.I)
_TRAILING_NOTE_REF_RE = re.compile(r"\s+\d{1,2}(?:\([a-z0-9]+\))*(?:,\s*\d{1,2})?$")
_INLINE_UNIT_TOK = (
    r"(?:\(?(?:(?:usd|us\$|rmb|cny|hkd|hk\$|aud|a\$|eur|gbp|chf|jpy|krw|sek|nok|dkk|[€£$¥])"
    r"\s*[’'`]?(?:000|m|mn|million|bn|billion)?|000)\)?)"
)
_BS_ASSETS_SECTION_RE = re.compile(
    rf"^(?:(?:non-?)?current\s+)?assets?(?:\s+{_INLINE_UNIT_TOK})*$",
    re.I,
)
_BS_HEADING_PAT = next(pat for kind, pat in _STMT_HEADING_PATTERNS if kind == "bs")
_CONTINUED_RE = re.compile(r"\(\s*continued\s*\)", re.I)
_BS_LIAB_OR_EQUITY_SECTION_RE = re.compile(
    r"^(?:(?:(?:non-?)?current\s+)?liabilit(?:y|ies)|capital\s+and\s+reserves|equity|deficits?"
    r"|shareholders['’]?\s+(?:equity|deficits?)|liabilities\s+and\s+(?:shareholders['’]?\s+)?equity)$",
    re.I,
)
_BS_ASSET_CONCEPTS = frozenset(
    {
        "pdf:bs:total_assets",
        "pdf:bs:total_current_assets",
        "pdf:bs:total_non_current_assets",
    }
)
_BS_LIAB_EQUITY_CONCEPTS = frozenset(
    {
        "pdf:bs:total_liabilities",
        "pdf:bs:total_current_liabilities",
        "pdf:bs:total_non_current_liabilities",
        "pdf:bs:total_equity",
        "pdf:bs:net_assets",
        "pdf:bs:net_current_assets",
        "pdf:bs:total_assets_less_current_liabilities",
    }
)


_EQUITY_ROLLFORWARD_ROW_RE = re.compile(
    r"^\s*balances?\s+(?:as\s+)?at\s+(?:1\s+january|january\s+1|31\s+december|december\s+31|\d{1,2}\s+[a-z]+)\b",
    re.I | re.M,
)
_EQUITY_RESERVE_COL_TOKENS = (
    "share premium",
    "treasury shares",
    "capital reserve",
    "statutory reserve",
    "translation reserve",
    "retained earnings",
    "share-based payment",
    "non-controlling",
)


def _is_equity_changes_page(text: str) -> bool:
    """Return True if a page is an untitled/landscape Statement of Changes in Equity."""
    lines = [
        ln for ln in (text or "").splitlines() if ln.strip() and not ln.strip().startswith("<!--")
    ]
    head = " ".join(lines[:15]).lower()
    reserve_hits = sum(1 for tok in _EQUITY_RESERVE_COL_TOKENS if tok in head)
    if reserve_hits >= 3:
        return True
    if "attributable to owners" in head and reserve_hits >= 2:
        return True
    if _EQUITY_ROLLFORWARD_ROW_RE.search("\n".join(lines[:30])):
        return True
    return False


def _is_bs_continuation_only_page(text: str) -> bool:
    """Return True if a BS page is a `(continued)` page or has liabilities/equity without assets."""
    non_empty = [
        ln.strip()
        for ln in (text or "").splitlines()
        if ln.strip() and not ln.strip().startswith("<!--")
    ]
    top = non_empty[:10]
    matched_single = False
    for idx, ln in enumerate(top):
        if _BS_HEADING_PAT.search(ln):
            matched_single = True
            if _CONTINUED_RE.search(ln):
                return True
            if idx + 1 < len(top) and _CONTINUED_RE.fullmatch(top[idx + 1]):
                return True
            break
    if not matched_single:
        for idx in range(len(top) - 1):
            pair = f"{top[idx]} {top[idx + 1]}"
            if _BS_HEADING_PAT.search(pair):
                if _CONTINUED_RE.search(pair):
                    return True
                if idx + 2 < len(top) and _CONTINUED_RE.fullmatch(top[idx + 2]):
                    return True
                break
    has_assets = any(_BS_ASSETS_SECTION_RE.match(ln) for ln in non_empty)
    has_liab_or_equity = any(_BS_LIAB_OR_EQUITY_SECTION_RE.match(ln) for ln in non_empty)
    return has_liab_or_equity and not has_assets


def _extract_pdftotext_pages(
    pdf_bytes: bytes, *, mode: str = "layout", start_page: int, end_page: int
) -> list[tuple[str, str]]:
    """Run `pdftotext` (`-layout` or `-raw`) on `[start_page, end_page]` of `pdf_bytes`."""
    flag = "-raw" if mode == "raw" else "-layout"
    try:
        proc = subprocess.run(
            ["pdftotext", flag, "-f", str(start_page), "-l", str(end_page), "-", "-"],
            input=pdf_bytes,
            capture_output=True,
            timeout=20,
            check=False,
        )
    except Exception:
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []
    raw_text = proc.stdout.decode("utf-8", errors="replace")
    parts = raw_text.split("\x0c")
    out: list[tuple[str, str]] = []
    for idx, pnum in enumerate(range(start_page, end_page + 1)):
        txt = parts[idx] if idx < len(parts) else ""
        out.append((f"page:{pnum}", txt))
    return out


def _classify_page_heading(text: str) -> str | None:
    """Return `pnl`, `bs`, or `cf` if the top of the page starts a primary statement."""
    head_lines = [
        ln.strip()
        for ln in (text or "").splitlines()[:14]
        if ln.strip() and not ln.strip().startswith("<!--")
    ]
    head = " ".join(head_lines[:6])
    if not head:
        return None
    # Skip table of contents, footnote schedules, management reclassified tables, and reconciliations
    head_low = head.lower()
    if (
        "...." in text[:1500]
        or "contents" in head_low
        or "notes to the" in head_low
        or "information on the consolidated" in head_low
        or "reclassified" in head_low
        or "reconciliation between" in head_low
    ):
        return None
    # Skip standalone "Statement of Comprehensive Income" without Profit or Loss
    if re.search(r"statement\s+of\s+comprehensive\s+income", head, re.I) and not re.search(
        r"profit|loss|income\s+statement", head.lower().replace("comprehensive income", "")
    ):
        return None
    for kind, pat in _STMT_HEADING_PATTERNS:
        if pat.search(head):
            return kind
    return None


def _is_prc_gaap_page(text: str) -> bool:
    head = (text or "")[:1200].lower()
    return any(
        tok in head
        for tok in (
            "prc gaap",
            "casbe",
            "china accounting standards",
            "unit: yuan",
            "prepared in accordance with prc",
        )
    )


def _is_ifrs_page(text: str) -> bool:
    head = (text or "")[:1500].lower()
    return any(
        tok in head
        for tok in (
            "ifrs",
            "rmb’000",
            "rmb'000",
            "usd’000",
            "usd'000",
            "hk$’000",
            "hk$'000",
            "a$’000",
            "a$'000",
            "$’000",
            "$'000",
            "in thousands",
        )
    )


def _month_end_day(year: int, month: int) -> int:
    if month == 2 and (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)):
        return 29
    return _MONTH_DAYS.get(month, 31)


def _parse_end_date_from_phrase(phrase: str, year: int, fy_end_month: int = 12) -> str:
    lower = phrase.lower()
    # Explicit "30 June" or "June 30" (never match first 2 digits of a 4-digit year like "September 2025")
    m1 = re.search(r"\b(\d{1,2})\s+([a-z]+)\b", lower)
    if m1 and m1.group(2) in _MONTH_MAP:
        mo = _MONTH_MAP[m1.group(2)]
        dy = min(int(m1.group(1)), _month_end_day(year, mo))
        if dy >= 1:
            return f"{year:04d}-{mo:02d}-{dy:02d}"
    m2 = re.search(r"\b([a-z]+)\s+(\d{1,2})(?!\d)\b", lower)
    if m2 and m2.group(1) in _MONTH_MAP:
        mo = _MONTH_MAP[m2.group(1)]
        dy = min(int(m2.group(2)), _month_end_day(year, mo))
        if dy >= 1:
            return f"{year:04d}-{mo:02d}-{dy:02d}"
    m3 = re.search(r"\b([a-z]+)\s+20\d{2}\b", lower)
    if m3 and m3.group(1) in _MONTH_MAP:
        mo = _MONTH_MAP[m3.group(1)]
        return f"{year:04d}-{mo:02d}-{_month_end_day(year, mo):02d}"
    if (
        "nine months" in lower
        or "three quarters" in lower
        or "january to september" in lower
        or "third quarter" in lower
        or "third quarterly" in lower
        or re.search(r"\bjan\s*[-–—]\s*sep\b", lower)
        or "9m" in lower
    ):
        return f"{year:04d}-09-30"
    if "six months" in lower or "half" in lower or "6m" in lower:
        return f"{year:04d}-06-30"
    if (
        "three months" in lower
        or "first quarter" in lower
        or "first quarterly" in lower
        or "january to march" in lower
        or re.search(r"\bjan\s*[-–—]\s*mar\b", lower)
        or "3m" in lower
    ):
        return f"{year:04d}-03-31"
    mo = fy_end_month
    dy = _month_end_day(year, mo)
    return f"{year:04d}-{mo:02d}-{dy:02d}"


def _detect_period_columns(
    header_lines: list[str],
    *,
    stmt_kind: str,
    fy_end_month: int = 12,
    fallback_period_end: str = "",
) -> tuple[list[tuple[str, str]], int, list[int]]:
    """Parse period `(end, duration)` columns from the header block.

    Returns `(selected_periods, total_numeric_cols, selected_col_indices)`.
    """
    header_text = "\n".join(header_lines)
    lower = header_text.lower()

    # Determine duration from header phrases
    if stmt_kind == "bs":
        duration = "instant"
    elif (
        "nine months" in lower
        or "first three quarters" in lower
        or "january to september" in lower
        or "third quarter" in lower
        or "third quarterly" in lower
        or re.search(r"\bjan\s*[-–—]\s*sep\b", lower)
    ):
        duration = "9M"
    elif "six months" in lower or "half-year" in lower or "half year" in lower:
        duration = "6M"
    elif (
        "three months" in lower
        or "first quarter" in lower
        or "first quarterly" in lower
        or "january to march" in lower
        or re.search(r"\bjan\s*[-–—]\s*mar\b", lower)
    ):
        duration = "3M"
    else:
        duration = "12M"

    # Find the line with column years (e.g. "2026   2025", "30 June 2026   2025   30 June 2025",
    # or "31 March 26   2025   31 March 2025"), skipping prose title lines.
    year_cols: list[_YearCol] = []
    year_tokens: list[int] = []
    year_line_idx = -1
    saw_multi_date_title = False
    for idx, ln in enumerate(header_lines):
        if _is_prose_title_date_line(ln):
            if len(re.findall(r"\b20\d{2}\b", ln)) >= 2:
                saw_multi_date_title = True
            continue
        cols = _extract_year_cols(ln)
        if len(cols) >= 2:
            year_cols = cols
            year_tokens = [c.year for c in cols]
            year_line_idx = idx
            break

    if not year_tokens:
        # Never invent column order from a multi-date BS title line when no column headers exist.
        if stmt_kind == "bs" and saw_multi_date_title:
            return [], 0, []
        # Fallback: single year or fallback_period_end
        all_yrs = [int(y) for y in re.findall(r"\b(20\d{2})\b", header_text)]
        if all_yrs:
            y0 = max(all_yrs)
            year_tokens = [y0, y0 - 1]
        elif (
            fallback_period_end
            and len(fallback_period_end) >= 4
            and fallback_period_end[:4].isdigit()
        ):
            y0 = int(fallback_period_end[:4])
            year_tokens = [y0, y0 - 1]
        else:
            return [], 0, []

    total_cols = len(year_tokens)

    # Mixed-duration HKEX Accountant's Report / prospectus headers (e.g., 3x 12M + 2x 6M/9M/8M)
    above_lines = (
        header_lines[max(0, year_line_idx - 2) : year_line_idx] if year_line_idx > 0 else []
    )
    above_text = "\n".join(above_lines)
    above_lower = above_text.lower()

    if stmt_kind != "bs" and total_cols >= 3 and "year" in above_lower:
        m_stub = _STUB_MONTHS_ENDED_RE.search(above_lower)
        split_idx = next(
            (i for i in range(1, total_cols) if year_tokens[i] <= year_tokens[i - 1]),
            None,
        )
        if m_stub is not None and split_idx is not None:
            stub_months = _STUB_MONTH_WORDS.get(m_stub.group(1).lower(), 6)
            stub_dur = f"{stub_months}M"
            # Extract explicit month/day for the left (FY) and right (stub) groups
            dm_hits: list[tuple[int, int, int]] = []
            for ln in above_lines:
                for dm in _DAY_MONTH_RE.finditer(ln):
                    if dm.group(1) and dm.group(2).lower() in _MONTH_MAP:
                        mo = _MONTH_MAP[dm.group(2).lower()]
                        dm_hits.append((dm.start(), mo, min(int(dm.group(1)), _MONTH_DAYS[mo])))
                    elif dm.group(3) and dm.group(3).lower() in _MONTH_MAP:
                        mo = _MONTH_MAP[dm.group(3).lower()]
                        dm_hits.append((dm.start(), mo, min(int(dm.group(4)), _MONTH_DAYS[mo])))
            dm_hits.sort(key=lambda t: t[0])
            fy_mo, fy_dy = (
                (dm_hits[0][1], dm_hits[0][2])
                if dm_hits
                else (fy_end_month, _MONTH_DAYS.get(fy_end_month, 31))
            )
            if len(dm_hits) >= 2:
                st_mo, st_dy = dm_hits[-1][1], dm_hits[-1][2]
            else:
                st_mo = ((fy_mo + stub_months - 1) % 12) + 1
                st_dy = _MONTH_DAYS.get(st_mo, 30)
            mixed_periods: list[tuple[str, str]] = []
            for i, yr in enumerate(year_tokens):
                if i < split_idx:
                    dy = min(fy_dy, _month_end_day(yr, fy_mo))
                    mixed_periods.append((f"{yr:04d}-{fy_mo:02d}-{dy:02d}", "12M"))
                else:
                    dy = min(st_dy, _month_end_day(yr, st_mo))
                    mixed_periods.append((f"{yr:04d}-{st_mo:02d}-{dy:02d}", stub_dur))
            sel_all = list(range(total_cols))
            return mixed_periods, total_cols, sel_all

    # For Balance Sheet, each column can have its own month/day ("30 June 2026", "31.12.2025",
    # "31 March 26", or stacked day-month spans x-aligned over bare year columns).
    col_dates: list[str] = []
    if stmt_kind == "bs":
        if year_cols:
            above_date_lines = [
                ln
                for ln in header_lines[max(0, year_line_idx - 2) : year_line_idx]
                if not _is_prose_title_date_line(ln)
            ]
            resolved = _resolve_bs_column_dates(
                year_cols,
                above_date_lines,
                header_text=header_text,
                fy_end_month=fy_end_month,
            )
            if resolved is None:
                return [], 0, []
            col_dates = resolved
        else:
            for yr in year_tokens:
                col_dates.append(_parse_end_date_from_phrase(header_text, yr, fy_end_month))
    else:
        for yr in year_tokens:
            col_dates.append(_parse_end_date_from_phrase(header_text, yr, fy_end_month))

    # Handle 6-column or 4-column Continuing / Discontinued / Total tables (pick rightmost 2 = Total).
    # Restrict the "total" check to the column-header lines (above/on year_line_idx) so body rows
    # like "Total assets" never trigger it on a 4-column Balance Sheet.
    col_hdr_lower = "\n".join(
        header_lines[: (year_line_idx + 1 if year_line_idx >= 0 else 6)]
    ).lower()
    if total_cols == 6 and "total" in col_hdr_lower:
        sel_idx = [4, 5]
    elif total_cols == 4 and "total" in col_hdr_lower:
        sel_idx = [2, 3]
    else:
        sel_idx = list(range(min(total_cols, 4)))

    selected = [(col_dates[i], duration) for i in sel_idx]
    if stmt_kind == "bs" and len(set(selected)) < len(selected):
        return [], 0, []
    return selected, total_cols, sel_idx


def _split_label_and_values(
    line: str, expected_cols: int
) -> tuple[str, list[tuple[str, float]] | None]:
    """Extract `(label, [(printed_tok, value), ...])` right-to-left from a table line."""
    raw_line = _DOT_LEADER_RE.sub("   ", line.rstrip())
    if not raw_line.strip():
        return "", None

    def _scan_right(text: str) -> tuple[list[tuple[int, str, float]], str]:
        tokens = list(re.finditer(r"\S+", text))
        found: list[tuple[int, str, float]] = []
        idx = len(tokens) - 1
        while idx >= 0 and len(found) < expected_cols:
            tok_str = tokens[idx].group(0)
            parsed = parse_printed_number(tok_str)
            if parsed is None or parsed.percent:
                break
            found.append((tokens[idx].start(), tok_str, parsed.preferred_reading))
            idx -= 1
        return found, text

    # Try exact whitespace tokenization first so tight 5-col nil dashes ("- 114,603")
    # are not merged into a single negative number; only fall back to space-minus
    # joining ("– 554" -> "−554") when exact tokenization yields fewer than expected_cols.
    found_right, used_line = _scan_right(raw_line)
    if len(found_right) < expected_cols:
        norm_line = _SPACE_MINUS_RE.sub("−", raw_line)
        if norm_line != raw_line:
            found_alt, alt_line = _scan_right(norm_line)
            if len(found_alt) >= expected_cols:
                found_right, used_line = found_alt, alt_line

    if len(found_right) < expected_cols:
        return raw_line.strip(), None

    found_right.reverse()
    first_val_pos = found_right[0][0]
    raw_label = used_line[:first_val_pos].strip()

    # Strip inline "(note 42)" and trailing Note-column token ("3", "4(a)", "21(a)(i)")
    raw_label = _NOTE_PAREN_RE.sub("", raw_label).strip()
    raw_label = _TRAILING_NOTE_REF_RE.sub("", raw_label).strip()

    # Reject pure year header lines like "2025   2024"
    if not raw_label and all(2000 <= v <= 2099 and v == int(v) for _, _, v in found_right):
        return "", None

    return raw_label, [(tok, val) for _, tok, val in found_right]


def _strip_trailing_variance_columns(lines: list[str]) -> list[str]:
    """Truncate trailing `Changes / amount / %` variance columns when detected in the page header."""
    cut_col: int | None = None
    for ln in lines[:16]:
        yrs = list(re.finditer(r"\b20\d{2}\b", ln))
        if len(yrs) < 2:
            continue
        last_yr_end = yrs[-1].end()
        m_chg = re.search(r"\bChanges?\b", ln[last_yr_end:], re.IGNORECASE)
        if m_chg:
            col_start = last_yr_end + m_chg.start()
            cut_col = max(last_yr_end + 1, col_start - 4)
            break
    if cut_col is None:
        return lines
    return [ln[:cut_col].rstrip() for ln in lines]


def _parse_statement_pages(
    pages: Sequence[tuple[str, str]],
    *,
    stmt_kind: str,
    fy_end_month: int = 12,
    default_currency: str = "",
    fallback_period_end: str = "",
) -> dict[str, Any] | None:
    """Parse one statement (possibly spanning 2-3 pages) into a Contract A statement block."""
    if not pages:
        return None

    first_text = pages[0][1]
    raw_first_lines = first_text.splitlines()
    raw_header_text = "\n".join(
        ln for ln in raw_first_lines[:22] if ln.strip() and not ln.strip().startswith("<!--")
    )
    first_lines = _strip_trailing_variance_columns(raw_first_lines)

    # Collect header block from top 22 lines of page 1
    header_lines = [
        ln for ln in first_lines[:22] if ln.strip() and not ln.strip().startswith("<!--")
    ]
    title = ""
    for ln in header_lines[:4]:
        if any(pat.search(ln) for _, pat in _STMT_HEADING_PATTERNS):
            title = re.sub(r"\s+", " ", ln.strip())
            break
    if not title:
        title = {
            "pnl": "Consolidated Statement of Profit or Loss",
            "bs": "Consolidated Statement of Financial Position",
            "cf": "Consolidated Statement of Cash Flows",
        }[stmt_kind]

    currency, scale = detect_currency_and_scale(raw_header_text, default_currency=default_currency)
    selected_periods, total_cols, sel_idx = _detect_period_columns(
        header_lines,
        stmt_kind=stmt_kind,
        fy_end_month=fy_end_month,
        fallback_period_end=fallback_period_end,
    )
    if not selected_periods or total_cols < 2:
        return None

    # Parse rows across all pages of this statement
    parsed_rows: list[dict[str, Any]] = []
    active_section = ""
    active_section_label = ""
    pending_label: list[str] = []
    seen_concepts: dict[str, int] = {}
    stop_hit = False

    for page_idx, (locator, text) in enumerate(pages):
        if stop_hit:
            break
        lines = _strip_trailing_variance_columns(text.splitlines())
        in_body = False
        for ln_idx, line in enumerate(lines):
            stripped = line.strip()
            if not stripped or _FOOTER_LINE_RE.match(stripped):
                pending_label = []
                continue
            if _STOP_NOTES_RE.match(stripped) or (
                stmt_kind == "pnl"
                and (
                    (not pending_label and _STOP_PNL_SECTION_RE.match(stripped))
                    or (
                        pending_label
                        and _STOP_PNL_SECTION_RE.match(" ".join(pending_label + [stripped]))
                    )
                )
            ):
                stop_hit = True
                break
            if page_idx > 0 and ln_idx < 10 and _OTHER_STMT_HEADING_RE.search(stripped):
                stop_hit = True
                break

            label, vals = _split_label_and_values(line, total_cols)
            if vals is not None:
                # Skip unit header lines if any slipped through
                if _HEADER_NOISE_RE.match(label) and not label.lower().startswith("net "):
                    pending_label = []
                    continue
                in_body = True
                sel_vals = [vals[i] for i in sel_idx]
                full_label = " ".join(pending_label + ([label] if label else [])).strip()
                pending_label = []

                is_unlabeled_subtotal = not full_label
                if is_unlabeled_subtotal:
                    full_label = (
                        f"Total {active_section_label}" if active_section_label else "Subtotal"
                    )

                is_total = is_unlabeled_subtotal or bool(
                    re.match(
                        r"^(?:total\b|gross\s+(?:profit|loss)|operating\s+(?:profit|loss|income)"
                        r"|(?:profit|loss)\s+(?:from\s+operations|before|for\s+the)"
                        r"|net\s+(?:current\s+)?(?:assets|liabilities|cash|increase|decrease)"
                        r"|cash\s+and\s+cash\s+equivalents\s+at\s+(?:the\s+)?end)",
                        full_label,
                        re.IGNORECASE,
                    )
                )

                base_concept = canonical_statement_concept(stmt_kind, active_section, full_label)
                cnt = seen_concepts.get(base_concept, 0) + 1
                seen_concepts[base_concept] = cnt
                concept = base_concept if cnt == 1 else f"{base_concept}_{cnt}"

                scaled_vals = [round(v * scale, 2) for _, v in sel_vals]
                values_payload = [
                    {
                        "end": selected_periods[k][0],
                        "duration": selected_periods[k][1],
                        "val": scaled_vals[k],
                        "unit": currency,
                        "locator": locator,
                        "printed_value": sel_vals[k][0],
                    }
                    for k in range(len(selected_periods))
                ]

                is_memo = (not is_unlabeled_subtotal) and bool(
                    re.match(r"^(?:[a-z]\)|of\s+which:|-\s+)", full_label, re.IGNORECASE)
                )

                parsed_rows.append(
                    {
                        "concept": concept,
                        "label": full_label,
                        "depth": 2
                        if is_memo
                        else (0 if is_total else (1 if active_section else 0)),
                        "is_abstract": False,
                        "is_total": is_total,
                        "parent_concept": f"pdf:{stmt_kind}:{active_section}:header"
                        if active_section
                        else "",
                        "values": values_payload,
                        "_section": active_section,
                        "_unlabeled": is_unlabeled_subtotal,
                        "_memo": is_memo,
                        "_nums": scaled_vals,
                    }
                )
            else:
                # Check if this line (or a 2-line wrapped header like "NON-CURRENT\n LIABILITIES")
                # is a section header
                matched_sec = False
                sec_candidates = [stripped]
                if pending_label and len(pending_label) <= 2:
                    sec_candidates.append(" ".join(pending_label + [stripped]))
                for cand_sec in sec_candidates:
                    for sec_slug, sec_pat in _SECTION_HEADERS:
                        if sec_pat.match(cand_sec):
                            active_section = sec_slug
                            active_section_label = cand_sec
                            pending_label = []
                            parsed_rows.append(
                                {
                                    "concept": f"pdf:{stmt_kind}:{sec_slug}:header",
                                    "label": cand_sec,
                                    "depth": 0,
                                    "is_abstract": True,
                                    "is_total": False,
                                    "parent_concept": "",
                                    "values": [],
                                    "_section": sec_slug,
                                    "_unlabeled": False,
                                    "_nums": [],
                                }
                            )
                            matched_sec = True
                            break
                    if matched_sec:
                        break
                if matched_sec:
                    continue
                if stmt_kind == "bs" and _BS_ASSETS_SECTION_RE.match(stripped):
                    pending_label = []
                    continue

                if page_idx == 0 and not in_body and ln_idx < 14:
                    continue
                if _HEADER_NOISE_RE.match(stripped) or len(stripped) > 100:
                    pending_label = []
                    continue
                if any(pat.search(stripped) for _, pat in _STMT_HEADING_PATTERNS):
                    pending_label = []
                    continue
                pending_label.append(stripped)

    # Infer verified calculation equations across ALL selected columns (stack-reduction + signed BS identities)
    data_rows = [r for r in parsed_rows if not r["is_abstract"]]
    if len(data_rows) < 3:
        return None

    calculations, subtotals_by_concept = infer_verified_calculations(
        data_rows,
        stmt_kind=stmt_kind,
        ncols=len(selected_periods),
        scale=scale,
        decimals=0,
    )
    if not calculations:
        return None

    if stmt_kind == "bs":
        has_assets = any(
            r["concept"] in _BS_ASSET_CONCEPTS
            or r.get("_section") in {"current_assets", "non_current_assets"}
            for r in data_rows
        )
        has_liab_or_equity = any(
            r["concept"] in _BS_LIAB_EQUITY_CONCEPTS
            or r.get("_section") in {"current_liabilities", "non_current_liabilities", "equity"}
            or bool(
                re.search(
                    r"\b(?:total\s+liabilities|liabilities\s+and\s+(?:shareholders['’]?\s+)?equity|"
                    r"shareholders['’]?\s+equity|financial\s+liabilities)\b",
                    str(r.get("label") or ""),
                    re.I,
                )
            )
            for r in data_rows
        )
        if not (has_assets and has_liab_or_equity):
            return None

    clean_rows = [
        {k: v for k, v in r.items() if not k.startswith("_")}
        for r in parsed_rows
        if not r.get("_unlabeled") or r["concept"] in subtotals_by_concept
    ]

    return {
        "title": title,
        "unit": currency,
        "source_scale": float(scale),
        "source_decimals": 0,
        "rows": clean_rows,
        "calculations": calculations,
    }


def _resolve_fiscal_period_end(raw_period: str, fy_end_month: int = 12) -> str:
    """Resolve ISO date or fiscal-year label (`FY2025`, `2025FY`) to ISO `YYYY-MM-DD`."""
    iso = sanitize_filed_date(raw_period)
    if iso:
        return iso
    s = (raw_period or "").strip().upper()
    m = re.match(r"^(?:FY\s*(\d{4})|(\d{4})\s*FY)$", s)
    if not m:
        return ""
    yr = int(m.group(1) or m.group(2))
    mo = max(1, min(12, int(fy_end_month or 12)))
    day = _MONTH_DAYS.get(mo, 31)
    if mo == 2 and (yr % 4 == 0 and (yr % 100 != 0 or yr % 400 == 0)):
        day = 29
    return f"{yr:04d}-{mo:02d}-{day:02d}"


def _exceeds_filing_date(period_end: str, filing_date: str, *, grace_days: int = 7) -> bool:
    """Return True if `period_end` is more than `grace_days` after `filing_date`."""
    if not period_end or not filing_date:
        return False
    try:
        pe = date.fromisoformat(period_end[:10])
        fd = date.fromisoformat(filing_date[:10])
    except ValueError:
        return False
    return (pe - fd).days > grace_days


def xbrl_covered_period_ends(
    store: FilingsStore,
    cas: ContentAddressedStore,
    source_key: str,
) -> set[str]:
    """Return ISO `period_end` dates already backed by an SEC or ESEF XBRL statement tree."""
    covered: set[str] = set()
    for mr in store.list_filing_statement_trees(source_key, limit=200):
        sha = str(mr.get("tree_sha256") or "")
        if not sha or not cas.has(sha):
            continue
        try:
            tree = json.loads(cas.get_bytes(sha).decode("utf-8"))
        except Exception:
            continue
        method = tree.get("source_method")
        if method is None or method in _HIGHER_PRIORITY_METHODS:
            pe = sanitize_filed_date(str(mr.get("period_end") or tree.get("period_end") or ""))
            if pe:
                covered.add(pe)
    return covered


def has_any_xbrl_statement_tree(
    store: FilingsStore,
    cas: ContentAddressedStore,
    source_key: str,
) -> bool:
    """Return True if ANY stored statement tree for `source_key` is SEC or ESEF XBRL."""
    for mr in store.list_filing_statement_trees(source_key, limit=200):
        sha = str(mr.get("tree_sha256") or "")
        if not sha or not cas.has(sha):
            continue
        try:
            method = json.loads(cas.get_bytes(sha).decode("utf-8")).get("source_method")
        except Exception:
            continue
        if method is None or method in _HIGHER_PRIORITY_METHODS:
            return True
    return False


_OFFERING_APP1_START_RE = re.compile(
    r"(?:appendix\s+i\b.*accountant['’]?s?['’]?\s+report"
    r"|accountant['’]?s?['’]?\s+report\s+on\s+historical\s+financial\s+information)",
    re.I,
)
_OFFERING_APP1_END_RE = re.compile(
    r"(?:(?:^|\n)\s*(?:ii\.?\s+)?notes\s+to\s+the\s+historical\s+financial\s+information\b"
    r"|\bappendix\s+ii\b)",
    re.I,
)


def _slice_offering_appendix_i_sections(
    sections: Sequence[tuple[str, str]],
) -> list[tuple[str, str]]:
    """Slice an offering prospectus PDF strictly to Appendix I Accountant's Report primary pages."""
    start_idx: int | None = None
    for idx, (_loc, text) in enumerate(sections):
        if not text:
            continue
        non_empty = [
            ln.strip()
            for ln in text.splitlines()[:10]
            if ln.strip() and not ln.strip().startswith("<!--")
        ]
        head_top = " ".join(non_empty[:4])
        if not head_top:
            continue
        # Skip Table of Contents pages ("APPENDIX I ... I-1")
        if "...." in text[:1500] or ". . ." in text[:1500] or "contents" in head_top.lower():
            continue
        if _OFFERING_APP1_START_RE.search(head_top):
            start_idx = idx
            break
    if start_idx is None:
        return []
    out: list[tuple[str, str]] = []
    for loc, text in sections[start_idx : start_idx + 25]:
        top_lines = "\n".join(
            ln.strip()
            for ln in (text or "").splitlines()[:8]
            if ln.strip() and not ln.strip().startswith("<!--")
        )
        if out and _OFFERING_APP1_END_RE.search(top_lines):
            break
        out.append((loc, text))
    return out


_RESULT_LINE_RE = re.compile(
    r"\b(?:profits?|loss(?:es)?|income|earnings|results?|ebita?|ebitda|ebt|margin|taxation"
    r"|(?:pre-?|before\s+)tax|ppop|pbt|pat|utile|perdita|risultato|r[ée]sultat|b[ée]n[ée]fice"
    r"|ergebnis|gewinn|lucros?|resultados?)\b",
    re.I,
)
_NOT_MONEY_LINE_RE = re.compile(
    r"\b(?:emissions?|ghg|scope\s+[123]|t?co\S*\s*eq|mwh|gwh|energy|water|waste"
    r"|employees|headcount|ftes?)\b",
    re.I,
)


def _names_a_result(statement: Mapping[str, Any]) -> bool:
    return any(
        _RESULT_LINE_RE.search(str(row.get("label") or "")) for row in statement.get("rows") or ()
    )


def _is_about_money(statement: Mapping[str, Any]) -> bool:
    """False for a table of emissions, energy or staff, which annual reports also head like one."""
    return not any(
        _NOT_MONEY_LINE_RE.search(str(row.get("label") or ""))
        for row in statement.get("rows") or ()
    )


def _misdated(statement: Mapping[str, Any], filed: str) -> bool:
    """Whether the column headings were misread, so that no column can be trusted.

    Two signs: a column claims a period that had not ended when the document came out, or two
    columns claim the same one. Keeping the plausible columns is no way out: a nine-month table
    taken for full years puts last year's nine months where last year's total belongs.
    """
    for row in statement.get("rows") or ():
        columns = [
            (str(value.get("end") or ""), str(value.get("duration") or ""))
            for value in row.get("values") or ()
        ]
        if len(set(columns)) < len(columns):
            return True
        if any(_exceeds_filing_date(end, filed) for end, _duration in columns):
            return True
    return False


def extract_pdf_statement_tree(
    sections: Sequence[tuple[str, str]],
    *,
    document_id: str,
    source_key: str,
    form_type: str,
    form_family: str,
    filing_date: str,
    period_end: str = "",
    fy_end_month: int = 12,
    default_currency: str = "",
    pdf_bytes: bytes | None = None,
) -> dict[str, Any] | None:
    """Extract Contract A `statement_tree.json` from a PDF filing's page sections.

    Uses stored `-layout` page text first and falls back to `pdftotext -raw` per statement
    when `pdf_bytes` is supplied and `-layout` fails tie-out gating.
    """
    if not sections:
        return None
    clean_filing = sanitize_filed_date(filing_date)
    if not clean_filing:
        return None

    is_offering = (form_family or "").strip().lower() == "offering"
    if is_offering:
        sections = _slice_offering_appendix_i_sections(sections)
        if not sections:
            return None

    # Discover candidate statement page groups (explicitly preferring IFRS over PRC GAAP)
    candidates: dict[str, list[tuple[int, int, int]]] = {"pnl": [], "bs": [], "cf": []}
    n_secs = len(sections)
    for idx, (_loc, text) in enumerate(sections):
        kind = _classify_page_heading(text)
        if kind is None:
            continue
        if kind == "bs" and _is_bs_continuation_only_page(text):
            continue
        score = 0
        if _is_ifrs_page(text):
            score += 10
        if _is_prc_gaap_page(text):
            score -= 15
        # Determine continuation span (up to 3 pages total)
        end_idx = idx
        for nxt in range(idx + 1, min(idx + 3, n_secs)):
            nxt_text = sections[nxt][1]
            nxt_kind = _classify_page_heading(nxt_text)
            if nxt_kind is not None and nxt_kind != kind:
                break
            if _OTHER_STMT_HEADING_RE.search("\n".join(nxt_text.splitlines()[:8])):
                break
            if _is_equity_changes_page(nxt_text):
                break
            if nxt_kind == kind:
                end_idx = nxt
                continue
            # Untitled continuation page: include if it has >= 3 numeric rows
            num_lines = sum(
                1 for ln in nxt_text.splitlines() if _split_label_and_values(ln, 2)[1] is not None
            )
            if num_lines >= 3:
                end_idx = nxt
            else:
                break
        candidates[kind].append((score, idx, end_idx))

    statements: dict[str, dict[str, Any]] = {}
    for kind in ("pnl", "bs", "cf"):
        ranked = sorted(candidates[kind], key=lambda x: (-x[0], x[1]))
        unnamed: dict[str, Any] | None = None
        for _score, start_idx, end_idx in ranked:
            page_slice = list(sections[start_idx : end_idx + 1])
            parsed = _parse_statement_pages(
                page_slice,
                stmt_kind=kind,
                fy_end_month=fy_end_month,
                default_currency=default_currency,
                fallback_period_end=period_end,
            )
            if parsed is None and pdf_bytes is not None:
                # Fallback to pdftotext -raw (handles duplicated-layer PDFs like Emeco FY26)
                m_start = re.search(r"(\d+)$", page_slice[0][0])
                m_end = re.search(r"(\d+)$", page_slice[-1][0])
                if m_start and m_end:
                    raw_pages = _extract_pdftotext_pages(
                        pdf_bytes,
                        mode="raw",
                        start_page=int(m_start.group(1)),
                        end_page=int(m_end.group(1)),
                    )
                    if raw_pages:
                        parsed = _parse_statement_pages(
                            raw_pages,
                            stmt_kind=kind,
                            fy_end_month=fy_end_month,
                            default_currency=default_currency,
                            fallback_period_end=period_end,
                        )
            if parsed is None or (not is_offering and _misdated(parsed, clean_filing)):
                continue
            if kind == "pnl" and not _names_a_result(parsed):
                # A lease note, or a statement in unusual words: used only if nothing better comes.
                if unnamed is None and _is_about_money(parsed):
                    unnamed = parsed
                continue
            statements[kind] = parsed
            break
        if kind not in statements and unnamed is not None:
            statements[kind] = unnamed

    if not statements:
        return None

    # Drop any individual value cells whose inferred end date exceeds filing_date by > 7 days.
    # For `offering` prospectuses (Accountant's Reports), full-table tie-out has already verified
    # across all printed columns; emit audited FY-end columns only (`12M` for flow, `fy_end_month`
    # for BS) so stub columns (`6M`/`8M`/`9M`) never collide with post-IPO H1/FY or half-year schemes.
    fy_month_str = f"-{max(1, min(12, int(fy_end_month or 12))):02d}-"
    for kind in list(statements.keys()):
        kept_rows: list[dict[str, Any]] = []
        for r in statements[kind].get("rows") or ():
            if r.get("is_abstract"):
                kept_rows.append(r)
                continue
            valid_vals = []
            for v in r.get("values") or ():
                v_end = str(v.get("end") or "")
                if _exceeds_filing_date(v_end, clean_filing):
                    continue
                if is_offering:
                    v_dur = str(v.get("duration") or "")
                    if kind == "bs":
                        if fy_month_str not in v_end:
                            continue
                    elif v_dur != "12M":
                        continue
                valid_vals.append(v)
            if valid_vals:
                kept_rows.append({**r, "values": valid_vals})
        if any(not r.get("is_abstract") for r in kept_rows):
            statements[kind]["rows"] = kept_rows
        else:
            del statements[kind]

    if not statements:
        return None

    # Derive period_end from extracted values if document metadata omitted it
    eff_period_end = sanitize_filed_date(period_end)
    if eff_period_end and _exceeds_filing_date(eff_period_end, clean_filing):
        eff_period_end = ""
    if not eff_period_end:
        ends = [
            str(v.get("end") or "")
            for st in statements.values()
            for r in st.get("rows") or ()
            for v in r.get("values") or ()
            if v.get("end") and not _exceeds_filing_date(str(v.get("end") or ""), clean_filing)
        ]
        eff_period_end = max(ends) if ends else clean_filing

    if _exceeds_filing_date(eff_period_end, clean_filing):
        return None

    return {
        "schema_version": 1,
        "source_method": "pdf_layout",
        "extractor_version": PDF_TREE_EXTRACTOR_VERSION,
        "document_id": document_id,
        "source_key": source_key,
        "accession": f"pdf:{document_id[:16]}",
        "form_type": form_type,
        "form_family": form_family,
        "filing_date": clean_filing,
        "period_end": eff_period_end,
        "statements": statements,
    }


def _dated_by(row: Mapping[str, Any], fy_end_month: int) -> str:
    """The filing date, or for a document without one the end of the period it is about.

    The period end is the earliest day the document can be from, so a dated filing on the same
    period stays ahead of it, and no column later than that period is read from it.
    """
    filed = sanitize_filed_date(str(row["filing_date"] or ""))
    if filed:
        return filed
    end = _canonical_period_end(str(row["fiscal_period"] or ""), fy_end_month)
    if end is None or end > date.today():
        return ""
    return end.isoformat()


def sync_pdf_statement_trees_for_company(
    company: CompanyTarget,
    store: FilingsStore,
    cas: ContentAddressedStore,
    *,
    max_filings: int = 12,
) -> int:
    """Extract Contract A statement trees from periodic PDF filings for `company`."""
    rows = sorted(
        store.conn.execute(
            """
            SELECT document_id, form_type, form_family, filing_date, period_end, fiscal_period,
                   source_sha256
            FROM documents
            WHERE source_key = ?
              AND LOWER(source_mime) LIKE '%pdf%'
              AND form_family IN ('annual_report', 'interim_report', 'quarterly_report', 'results_release')
            """,
            (company.source_key,),
        ).fetchall(),
        key=lambda row: (_dated_by(row, company.fy_end_month), str(row["document_id"])),
        reverse=True,
    )[: max(1, int(max_filings))]
    # Also include up to 2 most-recent substantial offering PDFs (e.g. HKEX GLOBAL OFFERING
    # prospectuses with Appendix I Accountant's Report) so post-IPO releases never evict them.
    offering_rows = store.conn.execute(
        """
        SELECT document_id, form_type, form_family, filing_date, period_end, fiscal_period,
               source_sha256
        FROM documents
        WHERE source_key = ?
          AND LOWER(source_mime) LIKE '%pdf%'
          AND form_family = 'offering'
          AND COALESCE(page_count, 0) >= 20
        ORDER BY filing_date DESC, COALESCE(page_count, 0) DESC, document_id DESC
        LIMIT 2
        """,
        (company.source_key,),
    ).fetchall()
    seen_doc_ids = {str(r["document_id"]) for r in rows}
    for orow in offering_rows:
        oid = str(orow["document_id"])
        if oid in seen_doc_ids:
            continue
        # Avoid repeatedly re-scanning non-HKEX or unparseable offering PDFs on every sync loop
        if "pdf_statements:quarantined_no_verified_tables" in store.get_document_warnings(oid):
            continue
        rows.append(orow)
        seen_doc_ids.add(oid)

    # Also include existing cached PDF statement trees beyond `max_filings` so extractor
    # version bumps upgrade older annual/interim reports instead of stranding stale trees.
    existing_pdf_rows = store.conn.execute(
        """
        SELECT d.document_id, d.form_type, d.form_family, d.filing_date, d.period_end,
               d.fiscal_period, d.source_sha256
        FROM filing_statement_trees t
        JOIN documents d ON d.document_id = t.document_id
        WHERE t.source_key = ?
          AND LOWER(d.source_mime) LIKE '%pdf%'
          AND d.form_family IN ('annual_report', 'interim_report', 'quarterly_report', 'results_release')
        ORDER BY d.filing_date DESC, d.document_id DESC
        """,
        (company.source_key,),
    ).fetchall()
    for erow in existing_pdf_rows:
        eid = str(erow["document_id"])
        if eid in seen_doc_ids:
            continue
        rows.append(erow)
        seen_doc_ids.add(eid)

    default_ccy = ""
    if company.exchange.upper() in {"XASX", "ASX"} or company.ticker.upper().endswith(".AX"):
        default_ccy = "AUD"

    covered_xbrl_ends = xbrl_covered_period_ends(store, cas, company.source_key)

    written = 0
    for doc in rows:
        doc_id = str(doc["document_id"])
        doc_family = str(doc["form_family"] or "")
        doc_period_end = _resolve_fiscal_period_end(
            str(doc["period_end"] or ""), company.fy_end_month
        )
        existing = store.get_filing_statement_tree(doc_id)
        ex_method: str | None = None
        ex_version: str | None = None
        if existing is not None:
            ex_sha = str(existing.get("tree_sha256") or "")
            if ex_sha and cas.has(ex_sha):
                try:
                    ex_tree = json.loads(cas.get_bytes(ex_sha).decode("utf-8"))
                    ex_method = ex_tree.get("source_method")
                    ex_version = ex_tree.get("extractor_version")
                except Exception:
                    pass

        if doc_family == "annual_report" and doc_period_end and doc_period_end in covered_xbrl_ends:
            if existing is not None and ex_method == "pdf_layout":
                with store.transaction():
                    store.conn.execute(
                        "DELETE FROM filing_statement_trees WHERE document_id = ?", (doc_id,)
                    )
            continue

        if existing is not None:
            if ex_method is None or ex_method in _HIGHER_PRIORITY_METHODS:
                continue
            if ex_version == PDF_TREE_EXTRACTOR_VERSION:
                continue

        doc_filing_date = _dated_by(doc, company.fy_end_month)
        if not doc_filing_date or (
            doc_period_end and _exceeds_filing_date(doc_period_end, doc_filing_date)
        ):
            store.append_document_warning(doc_id, "pdf_statements:quarantined_invalid_period_date")
            continue

        sec_rows = store.conn.execute(
            "SELECT locator, markdown FROM sections WHERE document_id = ? ORDER BY ordinal",
            (doc_id,),
        ).fetchall()
        if not sec_rows:
            continue
        sections = [(str(sr["locator"]), str(sr["markdown"] or "")) for sr in sec_rows]
        src_sha = str(doc["source_sha256"] or "")
        pdf_bytes = cas.get_bytes(src_sha) if (src_sha and cas.has(src_sha)) else None

        tree = extract_pdf_statement_tree(
            sections,
            document_id=doc_id,
            source_key=company.source_key,
            form_type=str(doc["form_type"] or ""),
            form_family=str(doc["form_family"] or ""),
            filing_date=doc_filing_date,
            period_end=str(doc["period_end"] or ""),
            fy_end_month=company.fy_end_month,
            default_currency=default_ccy,
            pdf_bytes=pdf_bytes,
        )
        if tree is None:
            store.append_document_warning(doc_id, "pdf_statements:quarantined_no_verified_tables")
            if ex_method == "pdf_layout":
                # What an earlier version read from this report did not stand up to this one.
                with store.transaction():
                    store.conn.execute(
                        "DELETE FROM filing_statement_trees WHERE document_id = ?", (doc_id,)
                    )
            continue

        if not sanitize_filed_date(str(doc["filing_date"] or "")):
            tree["filing_date"] = ""  # only bounded above, not known
        inferred_pe = sanitize_filed_date(str(tree.get("period_end") or ""))
        if doc_family == "annual_report" and inferred_pe and inferred_pe in covered_xbrl_ends:
            if existing is not None and ex_method == "pdf_layout":
                with store.transaction():
                    store.conn.execute(
                        "DELETE FROM filing_statement_trees WHERE document_id = ?", (doc_id,)
                    )
            continue

        tree_bytes = json.dumps(tree, ensure_ascii=False, sort_keys=True).encode("utf-8")
        tree_sha = cas.put_bytes(tree_bytes)
        with store.transaction():
            if src_sha:
                store.put_artifact(
                    source_sha256=src_sha,
                    kind=ArtifactKind.STATEMENT_TREE,
                    converter_id="pdf-statement-tree",
                    converter_version=PDF_TREE_EXTRACTOR_VERSION,
                    artifact_sha256=tree_sha,
                    byte_size=len(tree_bytes),
                )
            store.upsert_filing_statement_tree(
                document_id=doc_id,
                source_key=company.source_key,
                accession=str(tree["accession"]),
                form_type=str(tree["form_type"]),
                filing_date=str(tree["filing_date"]),
                period_end=str(tree["period_end"]),
                tree_sha256=tree_sha,
                statement_kinds=sorted(tree["statements"].keys()),
            )
        written += 1

    return written


__all__ = [
    "PDF_TREE_EXTRACTOR_VERSION",
    "extract_pdf_statement_tree",
    "sync_pdf_statement_trees_for_company",
]
