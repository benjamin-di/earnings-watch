"""Deterministic PDF quarterly/interim bank equity evidence extraction.

Extracts validated group-level equity bridges from stored non-OCR PDF page sections
for two accounting patterns:

- ``statutory``: self-contained consolidated balance sheet with explicit total equity,
  non-controlling interests, AT1 / other equity instruments, ordinary/owners' equity,
  and standalone intangible assets across both current and FY comparative columns.
- ``owners``: consolidated balance sheet owners' equity breakdown (ordinary shareholders'
  interests + other owners' interests = owners' equity) reconciled against a same-document
  tangible equity / TNAV reconciliation table on both current and FY comparative columns.

No issuer-name, date, page-number, or figure hardcoding is used. Every emitted record
must pass same-document date/header, group-scope, completeness, arithmetic, and
contradiction checks.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from filings_library.pdf_statements import (
    _DAY_MONTH_RE,
    _MONTH_DAYS,
    _MONTH_MAP,
    _OTHER_STMT_HEADING_RE,
    _STOP_NOTES_RE,
    _TITLE_DATE_RE,
    _classify_page_heading,
    _is_bs_continuation_only_page,
    _is_equity_changes_page,
    _month_end_day,
    _split_label_and_values,
)
from filings_library.printed_numbers import detect_currency_and_scale, parse_printed_number

# ---------------------------------------------------------------------------
# Scope, heading, and label patterns (general accounting terminology only)
# ---------------------------------------------------------------------------

_BS_CONSOLIDATED_HEADING_RE = re.compile(
    r"(?:(?:interim|condensed)\s+)*consolidated\s+(?:(?:interim|condensed)\s+)*"
    r"(?:statement[s]?\s+of\s+financial\s+position|balance\s+sheet)\b",
    re.I,
)

_SCOPE_REJECT_RE = re.compile(
    r"\b(?:underlying\s+basis|reclassified|management\s+basis|pro[\s-]?forma|illustrative"
    r"|company\s+balance\s+sheet|statement[s]?\s+of\s+financial\s+position\s+of\s+the\s+company"
    r"|parent\s+company|separate\s+(?:balance\s+sheet|statement|financial)"
    r"|standalone|stand-alone|bank[\s-]?only|sub[\s-]?group|ring[\s-]?fenced|solo\s+basis"
    r"|reconciliation\s+between|regulatory\s+capital|prudential\s+metrics"
    r"|capital\s+adequacy|pillar\s*3)\b",
    re.I,
)

_REGULATORY_CONTEXT_RE = re.compile(
    r"\b(?:capital\s+and\s+leverage\s+ratios|pra\s+rules|prudential\s+metrics"
    r"|cet1\s+capital|total\s+regulatory\s+adjustments|pillar\s*3|capital\s+adequacy\s+ratios)\b",
    re.I,
)

_ASSETS_SEC_RE = re.compile(r"^(?:(?:non-?)?current\s+)?assets?(?:\s+\S+)*$", re.I)
_LIAB_SEC_RE = re.compile(r"^(?:(?:non-?)?current\s+)?liabilit(?:y|ies)$", re.I)
_EQUITY_SEC_RE = re.compile(
    r"^(?:capital\s+and\s+reserves|equity|shareholders['’]?\s+equity|owners['’]?\s+equity)$",
    re.I,
)

_TOTAL_ASSETS_RE = re.compile(r"^total\s+assets$", re.I)
_TOTAL_LIAB_RE = re.compile(r"^total\s+liabilities$", re.I)
_TOTAL_LIAB_EQ_RE = re.compile(
    r"^total\s+liabilities\s+and\s+(?:shareholders['’]?\s+|owners['’]?\s+)?equity$",
    re.I,
)

_INTANG_EXCLUDE_RE = re.compile(
    r"\b(?:other\s+assets|including\s+intangible|excl|amortis|amortiz|impairment"
    r"|deferred|right-of-use|property|tangible)\b",
    re.I,
)
_INTANG_COMBINED_RE = re.compile(
    r"^(?:goodwill\s+and\s+(?:other\s+)?intangible\s+assets?"
    r"|intangible\s+assets?\s+and\s+goodwill"
    r"|intangible\s+assets?)$",
    re.I,
)
_GOODWILL_ONLY_RE = re.compile(r"^goodwill$", re.I)
_OTHER_INTANG_RE = re.compile(r"^other\s+intangible\s+assets?$", re.I)

_TOTAL_EQUITY_RE = re.compile(
    r"^(?:total\s+equity|total\s+shareholders['’]?\s+equity\s+and\s+non-?controlling\s+interests?)$",
    re.I,
)
_NCI_RE = re.compile(r"^(?:non-?controlling\s+interests?|minority\s+interests?)$", re.I)
_AT1_RE = re.compile(
    r"^(?:other\s+equity\s+instruments?|other\s+owners['’]?\s+interests?"
    r"|other\s+equity\s+interests?"
    r"|additional\s+tier\s+1(?:\s+(?:instruments?|capital|notes?|securities|equity))?"
    r"|perpetual\s+(?:capital|subordinated|tier\s+1)\s*(?:instruments?|notes?|securities)?)$",
    re.I,
)
_ORDINARY_EQUITY_RE = re.compile(
    r"^(?:ordinary\s+shareholders['’]?\s+(?:interests?|equity)"
    r"|common\s+(?:shareholders['’]?\s+)?equity"
    r"|equity\s+attributable\s+to\s+ordinary\s+shareholders)$",
    re.I,
)
_OWNERS_EQUITY_RE = re.compile(
    r"^(?:owners['’]?\s+equity"
    r"|(?:total\s+)?equity\s+attributable\s+to\s+(?:the\s+)?(?:owners|shareholders|equity\s+holders)"
    r"\s+of\s+the\s+(?:company|parent|bank|group)"
    r"|(?:total\s+)?shareholders['’]?\s+equity"
    r"|total\s+equity\s+excluding\s+non-?controlling\s+interests?)$",
    re.I,
)

# TNAV / tangible equity reconciliation row patterns
_TRAILING_UNIT_PAREN_RE = re.compile(r"\s*\([^)]*\)\s*$")
_TNAV_ORDINARY_RE = re.compile(
    r"^(?:ordinary\s+shareholders['’]?\s+(?:interests?|equity)"
    r"|common\s+(?:shareholders['’]?\s+)?equity"
    r"|equity\s+attributable\s+to\s+(?:ordinary\s+)?(?:owners|shareholders)(?:\s+of\s+the\s+\w+)?"
    r"|(?:total\s+)?shareholders['’]?\s+equity)$",
    re.I,
)
_TNAV_INTANG_RE = re.compile(
    r"^(?:less\s*:?\s*)?(?:goodwill\s+and\s+(?:other\s+)?)?intangible\s+assets?$",
    re.I,
)
_TNAV_TANGIBLE_RE = re.compile(
    r"^tangible\s+(?:ordinary\s+)?(?:shareholders['’]?\s+)?(?:equity|book\s+value|net\s+asset\s+value)$",
    re.I,
)
_TNAV_SECTION_HINT_RE = re.compile(
    r"\b(?:tangible\s+net\s+asset|tnav|tangible\s+equity|tangible\s+book\s+value)\b",
    re.I,
)
_NUMBERED_SUBTABLE_RE = re.compile(r"^\d+\.\s+\S")

_DOTTED_DATE_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(20\d{2})\b")
_MONTH_YEAR_RE = re.compile(
    rf"\b({'|'.join(sorted(_MONTH_MAP.keys(), key=len, reverse=True))})\s+(20\d{{2}})\b",
    re.I,
)
_EXPLICIT_UNIT_CURRENCY_RE: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:\bEUR|€)\s*[’'`]?(?:000|m|mn|million|bn|billion)?\b|€", re.I), "EUR"),
    (re.compile(r"(?:\bGBP|£)\s*[’'`]?(?:000|m|mn|million|bn|billion)?\b|£", re.I), "GBP"),
    (re.compile(r"\b(?:USD|US\$)\s*[’'`]?(?:000|m|mn|million|bn|billion)?\b", re.I), "USD"),
    (re.compile(r"\b(?:CHF)\s*[’'`]?(?:000|m|mn|million|bn|billion)?\b", re.I), "CHF"),
    (re.compile(r"\b(?:SEK)\s*[’'`]?(?:000|m|mn|million|bn|billion)?\b", re.I), "SEK"),
    (re.compile(r"\b(?:NOK)\s*[’'`]?(?:000|m|mn|million|bn|billion)?\b", re.I), "NOK"),
    (re.compile(r"\b(?:DKK)\s*[’'`]?(?:000|m|mn|million|bn|billion)?\b", re.I), "DKK"),
    (re.compile(r"\b(?:HKD|HK\$)\s*[’'`]?(?:000|m|mn|million|bn|billion)?\b", re.I), "HKD"),
    (re.compile(r"\b(?:AUD|A\$)\s*[’'`]?(?:000|m|mn|million|bn|billion)?\b", re.I), "AUD"),
    (re.compile(r"\b(?:RMB|CNY)\s*[’'`]?(?:000|m|mn|million|bn|billion)?\b", re.I), "CNY"),
)


@dataclass(frozen=True)
class _BsCandidate:
    locator: str
    currency: str
    scale: float
    col_dates: tuple[str, ...]
    cur_idx: int
    fy_idx: int
    rows: dict[str, tuple[float, ...]]


@dataclass(frozen=True)
class _TnavCandidate:
    locator: str
    currency: str
    scale: float
    by_date: dict[str, dict[str, float]]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _rounding_tol(scale: float, *, terms: int = 3) -> float:
    """Displayed rounding tolerance in base units (half-ULP per term, at least 1e-6)."""
    return max(0.5 * float(scale) * max(1, terms), 1e-6)


def _strip_unit_parens(label: str) -> str:
    cleaned = _TRAILING_UNIT_PAREN_RE.sub("", label.strip()).strip()
    return re.sub(r"\s+", " ", cleaned)


def _detect_conflicting_currencies(text: str) -> set[str]:
    found: set[str] = set()
    for pat, ccy in _EXPLICIT_UNIT_CURRENCY_RE:
        if pat.search(text):
            found.add(ccy)
    return found


def _parse_column_dates(header_lines: Sequence[str]) -> list[str] | None:
    """Strictly parse explicit column balance-sheet dates from a table header block.

    Returns a list of distinct ISO ``YYYY-MM-DD`` strings, or ``None`` if dates are
    missing, ambiguous, or duplicated.
    """
    year_tokens: list[int] = []
    year_matches: list[re.Match[str]] = []
    year_line_idx = -1
    for idx, ln in enumerate(header_lines):
        ms = list(re.finditer(r"\b(20\d{2})\b", ln))
        if re.search(r"for\s+the\s+|ended\s+|as\s+at\s+.*20\d{2}\s*$", ln, re.I) and (
            len(ms) == 1 or re.search(r"\band\b", ln, re.I)
        ):
            continue
        if len(ms) >= 2:
            year_matches = ms
            year_tokens = [int(m.group(1)) for m in ms]
            year_line_idx = idx
            break

    if len(year_tokens) < 2:
        return None

    date_lines = list(header_lines[max(0, year_line_idx - 2) : year_line_idx + 1])
    columns_only = [ln for ln in date_lines if not _TITLE_DATE_RE.match(ln)]
    if any(_DAY_MONTH_RE.search(ln) or _DOTTED_DATE_RE.search(ln) for ln in columns_only):
        date_lines = columns_only
    date_zone = " ".join(date_lines)

    col_dates: list[str] = []
    dotted = list(_DOTTED_DATE_RE.finditer(date_zone))
    if len(dotted) == len(year_tokens):
        for dm in dotted:
            dy_i, mo_i, yr_i = int(dm.group(1)), int(dm.group(2)), int(dm.group(3))
            if not (1 <= mo_i <= 12):
                return None
            max_dy = _month_end_day(yr_i, mo_i)
            if not (1 <= dy_i <= max_dy):
                return None
            col_dates.append(f"{yr_i:04d}-{mo_i:02d}-{dy_i:02d}")
    else:
        day_months: list[tuple[int, int]] = []
        day_months_x: list[tuple[int, int, int]] = []
        for ln in date_lines:
            for m in _DAY_MONTH_RE.finditer(ln):
                if m.group(1) and m.group(2).lower() in _MONTH_MAP:
                    mo = _MONTH_MAP[m.group(2).lower()]
                    dy = int(m.group(1))
                    if 1 <= dy <= _MONTH_DAYS[mo]:
                        day_months.append((mo, dy))
                        day_months_x.append((m.start(), mo, dy))
                elif m.group(3) and m.group(3).lower() in _MONTH_MAP:
                    mo = _MONTH_MAP[m.group(3).lower()]
                    dy = int(m.group(4))
                    if 1 <= dy <= _MONTH_DAYS[mo]:
                        day_months.append((mo, dy))
                        day_months_x.append((m.start(), mo, dy))
        if not day_months:
            for m in _MONTH_YEAR_RE.finditer(date_zone):
                mo = _MONTH_MAP[m.group(1).lower()]
                yr_m = int(m.group(2))
                day_months.append((mo, _month_end_day(yr_m, mo)))

        if not day_months:
            return None

        if (
            len(year_tokens) >= 3
            and len(day_months_x) == 2
            and (day_months_x[0][1], day_months_x[0][2]) != (day_months_x[1][1], day_months_x[1][2])
        ):
            day_months_x.sort(key=lambda t: t[0])
            first_mo, first_dy = day_months_x[0][1], day_months_x[0][2]
            second_x, second_mo, second_dy = day_months_x[1]
            for m_yr, yr in zip(year_matches, year_tokens, strict=True):
                yr_center = (m_yr.start() + m_yr.end()) / 2.0
                if yr_center >= second_x - 2:
                    mo, dy = second_mo, min(second_dy, _month_end_day(yr, second_mo))
                else:
                    mo, dy = first_mo, min(first_dy, _month_end_day(yr, first_mo))
                col_dates.append(f"{yr:04d}-{mo:02d}-{dy:02d}")
        elif len(day_months) == len(year_tokens):
            for (mo, dy), yr in zip(day_months, year_tokens, strict=True):
                col_dates.append(f"{yr:04d}-{mo:02d}-{min(dy, _month_end_day(yr, mo)):02d}")
        elif len(day_months) == 1:
            mo, dy = day_months[0]
            for yr in year_tokens:
                col_dates.append(f"{yr:04d}-{mo:02d}-{min(dy, _month_end_day(yr, mo)):02d}")
        else:
            return None

    # Validate ISO dates and reject duplicates
    try:
        parsed = [date.fromisoformat(d) for d in col_dates]
    except ValueError:
        return None
    if len(set(parsed)) != len(parsed):
        return None
    return col_dates


def _select_current_and_fy_indices(col_dates: Sequence[str]) -> tuple[int, int] | None:
    """Return ``(current_idx, fy_idx)`` requiring a prior-year FY comparative column."""
    if len(col_dates) < 2:
        return None
    parsed = [date.fromisoformat(d) for d in col_dates]
    cur_idx = max(range(len(parsed)), key=lambda i: parsed[i])
    cur_date = parsed[cur_idx]

    # Prefer immediately preceding calendar year-end (YYYY-12-31)
    fy_candidates = [
        i
        for i, dt in enumerate(parsed)
        if i != cur_idx and dt.year == cur_date.year - 1 and dt.month == 12 and dt.day == 31
    ]
    if not fy_candidates:
        # Allow earlier calendar year-end if present
        fy_candidates = [
            i
            for i, dt in enumerate(parsed)
            if i != cur_idx and dt.year < cur_date.year and dt.month == 12 and dt.day == 31
        ]
    if not fy_candidates:
        return None
    fy_idx = max(fy_candidates, key=lambda i: parsed[i])
    return cur_idx, fy_idx


def _is_valid_group_bs_start(text: str) -> bool:
    if _classify_page_heading(text) != "bs":
        return False
    if _is_bs_continuation_only_page(text):
        return False
    non_empty = [
        ln.strip()
        for ln in (text or "").splitlines()[:14]
        if ln.strip() and not ln.strip().startswith("<!--")
    ]
    head = " ".join(non_empty[:6])
    if not _BS_CONSOLIDATED_HEADING_RE.search(head):
        return False
    if _SCOPE_REJECT_RE.search(head):
        return False
    return True


def _extract_bs_candidates(sections: Sequence[tuple[str, str]]) -> list[_BsCandidate]:
    out: list[_BsCandidate] = []
    n_secs = len(sections)
    for idx, (loc, text) in enumerate(sections):
        if not _is_valid_group_bs_start(text):
            continue
        end_idx = idx
        for nxt in range(idx + 1, min(idx + 3, n_secs)):
            nxt_text = sections[nxt][1]
            nxt_kind = _classify_page_heading(nxt_text)
            if nxt_kind is not None and nxt_kind != "bs":
                break
            if _OTHER_STMT_HEADING_RE.search("\n".join(nxt_text.splitlines()[:8])):
                break
            if _is_equity_changes_page(nxt_text):
                break
            if nxt_kind == "bs":
                end_idx = nxt
                continue
            num_lines = sum(
                1 for ln in nxt_text.splitlines() if _split_label_and_values(ln, 2)[1] is not None
            )
            if num_lines >= 3:
                end_idx = nxt
            else:
                break

        pages = list(sections[idx : end_idx + 1])
        first_lines = [
            ln
            for ln in pages[0][1].splitlines()[:22]
            if ln.strip() and not ln.strip().startswith("<!--")
        ]
        header_text = "\n".join(first_lines)
        if _SCOPE_REJECT_RE.search(header_text):
            continue
        ccys = _detect_conflicting_currencies(header_text)
        if len(ccys) > 1:
            continue
        currency, scale = detect_currency_and_scale(header_text)
        if not currency or scale <= 0:
            continue

        col_dates = _parse_column_dates(first_lines)
        if not col_dates:
            continue
        idx_pair = _select_current_and_fy_indices(col_dates)
        if idx_pair is None:
            continue
        cur_idx, fy_idx = idx_pair
        total_cols = len(col_dates)

        # Parse rows across the BS pages
        rows: dict[str, tuple[float, ...]] = {}
        goodwill_vals: tuple[float, ...] | None = None
        other_intang_vals: tuple[float, ...] | None = None
        section = "assets"
        pending: list[str] = []
        stop_hit = False
        has_conflict = False

        for page_i, (_ploc, ptext) in enumerate(pages):
            if stop_hit:
                break
            for ln_i, raw_ln in enumerate(ptext.splitlines()):
                stripped = raw_ln.strip()
                if not stripped or stripped.startswith("<!--"):
                    pending = []
                    continue
                if _STOP_NOTES_RE.match(stripped):
                    stop_hit = True
                    break
                if page_i > 0 and ln_i < 10 and _OTHER_STMT_HEADING_RE.search(stripped):
                    stop_hit = True
                    break

                label, vals = _split_label_and_values(raw_ln, total_cols)
                if vals is None:
                    if _EQUITY_SEC_RE.match(stripped):
                        section = "equity"
                        pending = []
                    elif _LIAB_SEC_RE.match(stripped):
                        section = "liabilities"
                        pending = []
                    elif _ASSETS_SEC_RE.match(stripped) and section == "assets":
                        pending = []
                    elif page_i == 0 and ln_i < 12:
                        continue
                    elif len(stripped) <= 100 and not _BS_CONSOLIDATED_HEADING_RE.search(stripped):
                        pending.append(stripped)
                    else:
                        pending = []
                    continue

                full_label = re.sub(
                    r"\s+", " ", " ".join(pending + ([label] if label else []))
                ).strip()
                pending = []
                if not full_label:
                    continue

                scaled = tuple(v * scale for _, v in vals)

                def _record(key: str, values: tuple[float, ...]) -> None:
                    nonlocal has_conflict
                    if key in rows:
                        if any(
                            abs(a - b) > _rounding_tol(scale)
                            for a, b in zip(rows[key], values, strict=True)
                        ):
                            has_conflict = True
                    else:
                        rows[key] = values

                if _TOTAL_ASSETS_RE.match(full_label):
                    _record("total_assets", scaled)
                    continue
                if _TOTAL_LIAB_RE.match(full_label):
                    _record("total_liabilities", scaled)
                    continue
                if _TOTAL_LIAB_EQ_RE.match(full_label):
                    _record("total_liabilities_and_equity", scaled)
                    continue

                if section == "assets" and not _INTANG_EXCLUDE_RE.search(full_label):
                    if _INTANG_COMBINED_RE.match(full_label):
                        _record("intangibles", scaled)
                        continue
                    if _GOODWILL_ONLY_RE.match(full_label):
                        goodwill_vals = scaled
                        continue
                    if _OTHER_INTANG_RE.match(full_label):
                        other_intang_vals = scaled
                        continue

                if section == "equity" or any(
                    pat.match(full_label)
                    for pat in (
                        _TOTAL_EQUITY_RE,
                        _NCI_RE,
                        _AT1_RE,
                        _ORDINARY_EQUITY_RE,
                        _OWNERS_EQUITY_RE,
                    )
                ):
                    if _TOTAL_EQUITY_RE.match(full_label):
                        _record("total_equity", scaled)
                    elif _NCI_RE.match(full_label):
                        _record("nci", scaled)
                    elif _AT1_RE.match(full_label):
                        _record("at1_equity", scaled)
                    elif _ORDINARY_EQUITY_RE.match(full_label):
                        _record("ordinary_equity", scaled)
                    elif _OWNERS_EQUITY_RE.match(full_label):
                        _record("owners_equity", scaled)

        if has_conflict:
            continue

        if (
            "intangibles" not in rows
            and goodwill_vals is not None
            and other_intang_vals is not None
        ):
            rows["intangibles"] = tuple(
                g + o for g, o in zip(goodwill_vals, other_intang_vals, strict=True)
            )

        # Verify balance sheet accounting identity when totals are present
        tol = _rounding_tol(scale)
        if "total_assets" in rows and "total_liabilities" in rows and "total_equity" in rows:
            ok_bs = True
            for c in (cur_idx, fy_idx):
                ta = rows["total_assets"][c]
                tl = rows["total_liabilities"][c]
                te = rows["total_equity"][c]
                if abs(ta - (tl + te)) > tol:
                    ok_bs = False
                    break
                if "total_liabilities_and_equity" in rows:
                    if abs(rows["total_liabilities_and_equity"][c] - ta) > tol:
                        ok_bs = False
                        break
            if not ok_bs:
                continue

        out.append(
            _BsCandidate(
                locator=loc,
                currency=currency,
                scale=float(scale),
                col_dates=tuple(col_dates),
                cur_idx=cur_idx,
                fy_idx=fy_idx,
                rows=rows,
            )
        )
    return out


def _extract_tnav_candidates(sections: Sequence[tuple[str, str]]) -> list[_TnavCandidate]:
    """Extract same-document TNAV / tangible equity reconciliation subtables."""
    out: list[_TnavCandidate] = []
    for loc, text in sections:
        if not text:
            continue
        if _REGULATORY_CONTEXT_RE.search(text):
            continue
        lines = text.splitlines()
        # Locate every tangible-equity row on the page as an anchor for its subtable
        tangible_line_indices = [
            i
            for i, ln in enumerate(lines)
            if _TNAV_TANGIBLE_RE.match(_strip_unit_parens(ln.split("  ")[0]))
            and "per " not in ln.lower()
            and "pence" not in ln.lower()
            and "%" not in ln
        ]
        seen_windows: set[tuple[int, int]] = set()
        for t_idx in tangible_line_indices:
            # Find start of this subtable (walk upward up to 16 lines)
            win_start = max(0, t_idx - 16)
            for back in range(t_idx - 1, max(-1, t_idx - 17), -1):
                s = lines[back].strip()
                if _NUMBERED_SUBTABLE_RE.match(s):
                    win_start = back
                    break
            win_end = min(len(lines), t_idx + 4)
            if (win_start, win_end) in seen_windows:
                continue
            seen_windows.add((win_start, win_end))

            window_lines = [
                ln
                for ln in lines[win_start:win_end]
                if ln.strip() and not ln.strip().startswith("<!--")
            ]
            window_text = "\n".join(window_lines)
            if _SCOPE_REJECT_RE.search(window_text) or _REGULATORY_CONTEXT_RE.search(window_text):
                continue
            if not _TNAV_SECTION_HINT_RE.search(window_text):
                continue

            # Find the row index of the first data row (ordinary / intangibles / tangible)
            first_data_i = len(window_lines)
            for wi, ln in enumerate(window_lines):
                lbl_guess = _strip_unit_parens(ln.split("  ")[0])
                if (
                    _TNAV_ORDINARY_RE.match(lbl_guess)
                    or _TNAV_INTANG_RE.match(lbl_guess)
                    or _TNAV_TANGIBLE_RE.match(lbl_guess)
                ):
                    first_data_i = wi
                    break
            header_lines = window_lines[:first_data_i]
            col_dates = _parse_column_dates(header_lines)
            if not col_dates:
                continue
            total_cols = len(col_dates)

            ord_vals: list[tuple[str, float]] | None = None
            intang_vals: list[tuple[str, float]] | None = None
            tang_vals: list[tuple[str, float]] | None = None
            matched_raw_labels: list[str] = []

            for ln in window_lines[first_data_i:]:
                if "per " in ln.lower() or "pence" in ln.lower():
                    continue
                label, vals = _split_label_and_values(ln, total_cols)
                if vals is None or not label:
                    continue
                base_lbl = _strip_unit_parens(label)
                if ord_vals is None and _TNAV_ORDINARY_RE.match(base_lbl):
                    ord_vals = vals
                    matched_raw_labels.append(label)
                elif (
                    intang_vals is None
                    and not _INTANG_EXCLUDE_RE.search(base_lbl)
                    and _TNAV_INTANG_RE.match(base_lbl)
                ):
                    intang_vals = vals
                    matched_raw_labels.append(label)
                elif tang_vals is None and _TNAV_TANGIBLE_RE.match(base_lbl):
                    tang_vals = vals
                    matched_raw_labels.append(label)

            if ord_vals is None or intang_vals is None or tang_vals is None:
                continue

            # Detect currency & scale across header + matched row labels, rejecting conflicts
            unit_sources = ["\n".join(header_lines), *matched_raw_labels]
            ccys: set[str] = set()
            scales: set[float] = set()
            for src in unit_sources:
                ccys.update(_detect_conflicting_currencies(src))
                c_det, s_det = detect_currency_and_scale(src)
                if c_det:
                    ccys.add(c_det)
                if s_det != 1.0:
                    scales.add(float(s_det))
            if len(ccys) != 1 or len(scales) > 1:
                continue
            currency = next(iter(ccys))
            scale = next(iter(scales)) if scales else 1.0
            tol = _rounding_tol(scale)

            by_date: dict[str, dict[str, float]] = {}
            valid = True
            for c_idx, iso_date in enumerate(col_dates):
                ord_v = ord_vals[c_idx][1] * scale
                intang_tok, intang_num = intang_vals[c_idx]
                if intang_tok.strip().startswith("+"):
                    valid = False
                    break
                parsed_intang = parse_printed_number(intang_tok)
                if parsed_intang is None:
                    valid = False
                    break
                intang_v = abs(intang_num) * scale
                tang_v = tang_vals[c_idx][1] * scale
                if ord_v <= 0 or intang_v < 0 or tang_v <= 0:
                    valid = False
                    break
                if abs((ord_v - intang_v) - tang_v) > tol:
                    valid = False
                    break
                by_date[iso_date] = {
                    "ordinary": ord_v,
                    "intangibles": intang_v,
                    "tangible": tang_v,
                }
            if not valid or len(by_date) < 2:
                continue
            out.append(
                _TnavCandidate(
                    locator=loc,
                    currency=currency,
                    scale=scale,
                    by_date=by_date,
                )
            )
    return out


def _build_statutory_items(bs: _BsCandidate) -> list[dict[str, Any]]:
    req = ("total_equity", "nci", "at1_equity", "intangibles")
    if not all(k in bs.rows for k in req):
        return []
    tol = _rounding_tol(bs.scale)
    items: list[dict[str, Any]] = []
    for col_idx in (bs.cur_idx, bs.fy_idx):
        total_eq = bs.rows["total_equity"][col_idx]
        nci = bs.rows["nci"][col_idx]
        at1 = bs.rows["at1_equity"][col_idx]
        intang = bs.rows["intangibles"][col_idx]
        if total_eq <= 0 or at1 < 0 or intang < 0:
            return []

        derived_bv = total_eq - nci - at1
        if "ordinary_equity" in bs.rows:
            printed_ord = bs.rows["ordinary_equity"][col_idx]
            if abs(printed_ord - derived_bv) > tol:
                return []
            book_value = printed_ord
        elif "owners_equity" in bs.rows:
            printed_own = bs.rows["owners_equity"][col_idx]
            if abs(printed_own - derived_bv) <= tol:
                book_value = printed_own
            elif abs(printed_own - (total_eq - nci)) <= tol:
                book_value = derived_bv
            else:
                return []
        else:
            book_value = derived_bv

        if book_value <= 0 or abs((total_eq - nci - at1) - book_value) > tol:
            return []
        tbv = book_value - intang
        if tbv <= 0:
            return []

        items.append(
            {
                "kind": "statutory",
                "period_end": bs.col_dates[col_idx],
                "currency": bs.currency,
                "scale": bs.scale,
                "total_equity": total_eq,
                "nci": nci,
                "at1_equity": at1,
                "book_value": book_value,
                "intangibles": intang,
                "tangible_book_value": tbv,
                "locator": bs.locator,
            }
        )
    return items


def _build_owners_items(bs: _BsCandidate, tnav: _TnavCandidate) -> list[dict[str, Any]]:
    if bs.currency != tnav.currency:
        return []
    if "ordinary_equity" not in bs.rows or "at1_equity" not in bs.rows:
        return []

    has_total = "total_equity" in bs.rows
    has_nci = "nci" in bs.rows
    if has_total != has_nci:
        return []

    cur_end = bs.col_dates[bs.cur_idx]
    fy_end = bs.col_dates[bs.fy_idx]
    if cur_end not in tnav.by_date or fy_end not in tnav.by_date:
        return []

    tol_bs = _rounding_tol(bs.scale)
    tol_match = max(tol_bs, _rounding_tol(tnav.scale))
    locator = bs.locator if bs.locator == tnav.locator else f"{bs.locator},{tnav.locator}"

    items: list[dict[str, Any]] = []
    for col_idx in (bs.cur_idx, bs.fy_idx):
        end = bs.col_dates[col_idx]
        ord_eq = bs.rows["ordinary_equity"][col_idx]
        at1 = bs.rows["at1_equity"][col_idx]
        if ord_eq <= 0 or at1 < 0:
            return []

        if "owners_equity" in bs.rows:
            owners_eq = bs.rows["owners_equity"][col_idx]
        elif has_total and has_nci:
            owners_eq = bs.rows["total_equity"][col_idx] - bs.rows["nci"][col_idx]
        else:
            return []

        if abs((ord_eq + at1) - owners_eq) > tol_bs:
            return []

        total_eq: float | None = None
        nci: float | None = None
        if has_total and has_nci:
            total_eq = bs.rows["total_equity"][col_idx]
            nci = bs.rows["nci"][col_idx]
            if total_eq <= 0 or abs((owners_eq + nci) - total_eq) > tol_bs:
                return []

        t_col = tnav.by_date[end]
        if abs(ord_eq - t_col["ordinary"]) > tol_match:
            return []

        intang = t_col["intangibles"]
        tbv = t_col["tangible"]
        if intang < 0 or tbv <= 0 or abs((ord_eq - intang) - tbv) > tol_match:
            return []

        items.append(
            {
                "kind": "owners",
                "period_end": end,
                "currency": bs.currency,
                "scale": bs.scale,
                "total_equity": total_eq,
                "nci": nci,
                "at1_equity": at1,
                "book_value": ord_eq,
                "intangibles": intang,
                "tangible_book_value": tbv,
                "locator": locator,
            }
        )
    return items


def _items_agree(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a["currency"] != b["currency"]:
        return False
    tol = max(_rounding_tol(float(a["scale"])), _rounding_tol(float(b["scale"])))
    for key in ("at1_equity", "book_value", "intangibles", "tangible_book_value"):
        if abs(float(a[key]) - float(b[key])) > tol:
            return False
    for opt_key in ("total_equity", "nci"):
        va, vb = a[opt_key], b[opt_key]
        if va is not None and vb is not None and abs(float(va) - float(vb)) > tol:
            return False
    return True


def equity_evidence(sections: Sequence[tuple[str, str]]) -> list[dict[str, Any]]:
    """Extract validated ``statutory`` and ``owners`` equity evidence from PDF sections.

    Args:
        sections: Ordered ``(locator, markdown)`` pairs from stored non-OCR PDF pages.

    Returns:
        List of validated evidence dicts (one per matched current and FY column for each
        applicable pattern), or ``[]`` when incomplete or contradictory.
    """
    if not sections:
        return []

    bs_candidates = _extract_bs_candidates(sections)
    if not bs_candidates:
        return []
    tnav_candidates = _extract_tnav_candidates(sections)

    by_kind: dict[str, list[dict[str, Any]]] = {"statutory": [], "owners": []}
    for bs in bs_candidates:
        stat_items = _build_statutory_items(bs)
        if stat_items:
            by_kind["statutory"].extend(stat_items)
        for tnav in tnav_candidates:
            own_items = _build_owners_items(bs, tnav)
            if own_items:
                by_kind["owners"].extend(own_items)

    # Deduplicate and reject contradictions within each pattern
    resolved: dict[str, dict[str, dict[str, Any]]] = {}
    for kind, items in by_kind.items():
        if not items:
            continue
        by_end: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            by_end.setdefault(str(item["period_end"]), []).append(item)
        contradicted = False
        chosen: dict[str, dict[str, Any]] = {}
        for end, group in by_end.items():
            ref = group[0]
            if any(not _items_agree(ref, other) for other in group[1:]):
                contradicted = True
                break
            # Prefer finest scale if multiple identical tables exist
            chosen[end] = min(group, key=lambda it: float(it["scale"]))
        if not contradicted and len(chosen) >= 2:
            resolved[kind] = chosen

    # Cross-pattern contradiction check on shared period_ends
    if "statutory" in resolved and "owners" in resolved:
        shared_ends = set(resolved["statutory"]) & set(resolved["owners"])
        if any(
            not _items_agree(resolved["statutory"][end], resolved["owners"][end])
            for end in shared_ends
        ):
            return []

    result: list[dict[str, Any]] = []
    for kind in ("statutory", "owners"):
        if kind not in resolved:
            continue
        for end in sorted(resolved[kind].keys(), reverse=True):
            result.append(resolved[kind][end])
    return result


__all__ = ["equity_evidence"]
