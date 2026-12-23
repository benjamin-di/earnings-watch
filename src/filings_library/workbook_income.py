"""Fail-closed group ordinary LTM income extractor for stored workbook markdown sections.

Reads only stored spreadsheet ``sections.markdown`` from ``FilingsStore`` (never fetches),
prioritizing four consecutive group ordinary earnings quarters from the latest aligned
workbook, with same-workbook YTD/FY validation, explicit unit/currency verification, and
optional independently reconciled prior-year opening equity.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from filings_library.databook_layout import (
    classify_sheet_scope,
    duration_from_context,
    is_change_header,
    unit_in_text,
)
from filings_library.store import FilingsStore

# Keep bank_snapshot._data_version() and eligible workbook documents in lockstep.
WORKBOOKS = """SELECT d.document_id, d.form_family, d.form_type, d.fiscal_period, d.filing_date,
    (SELECT MAX(s.id) FROM sections s WHERE s.document_id=d.document_id
        AND s.locator LIKE 'section:sheet-%') AS revision
    FROM documents d WHERE d.source_key=?
      AND d.source_mime IN (
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        'application/vnd.ms-excel'
      )
    ORDER BY d.fiscal_period DESC, d.filing_date DESC, d.document_id LIMIT 24"""

_QUARTER_ENDS: tuple[str, str, str, str] = ("03-31", "06-30", "09-30", "12-31")
_QUARTER_END_RE = re.compile(r"^(\d{4})-(03-31|06-30|09-30|12-31)$")
_FISCAL_PERIOD_RE = re.compile(r"^(\d{4})(Q[1-4]|H[12]|FY)$")

_CURRENCY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("EUR", re.compile(r"€|\beur(?:o|os)?\b", re.IGNORECASE)),
    ("GBP", re.compile(r"£|\bgbp\b|\bsterling\b", re.IGNORECASE)),
    ("USD", re.compile(r"\bus\$|\busd\b|\bdollars?\b|\$", re.IGNORECASE)),
    ("CHF", re.compile(r"\bchf\b", re.IGNORECASE)),
    ("SEK", re.compile(r"\bsek\b", re.IGNORECASE)),
    ("DKK", re.compile(r"\bdkk\b", re.IGNORECASE)),
    ("NOK", re.compile(r"\bnok\b", re.IGNORECASE)),
    ("PLN", re.compile(r"\bpln\b", re.IGNORECASE)),
)

_NON_GROUP_SCOPE_RE = re.compile(
    r"\b(?:standalone|parent\s+only|bank\s+only|company\s+only|entity\s+only|"
    r"subsidiar(?:y|ies)|sub[- ]?group|by\s+division|by\s+segment|segment(?:al)?\s+performance)\b",
    re.IGNORECASE,
)
_SEGMENT_SHEET_EXTRA_RE = re.compile(
    r"\b(?:italy|germany|austria|cee|russia|gcc|hungary|slovenia|croatia|romania|bulgaria|"
    r"bosnia|serbia|czech|slovakia|poland|spain|france|uk\b|us\s+consumer|central\s+functions?)\b",
    re.IGNORECASE,
)
_INCOME_SHEET_EXCLUDE_RE = re.compile(
    r"\b(?:index|contents?|cover|frontpage|notes?|disclaimer|per\s+share|shares?\b|"
    r"capital\s+(?:ratios?|position|structure)|leverage|rwas?\b|asset\s+quality|"
    r"loans?\b|deposits?\b|margins?\b|funding|liquidity|branches|fees?\b|llr\b|"
    r"rorwa\b|tnav\b|socie\b|sustainability|regulatory|alternative\s+performance|"
    r"assets\s+held\s+for\s+sale|measurement\s+uncertainty|assets$|liabilities$)\b",
    re.IGNORECASE,
)
_BS_ONLY_SHEET_RE = re.compile(r"\bbalance\s+sheet\b", re.IGNORECASE)
_PL_HINT_RE = re.compile(
    r"\b(?:income\s+statement|statement\s+of\s+income|consincome|p&l|p\s+l|profit\s*(?:&|and)\s*loss|"
    r"group\s+qrtly|group\s+ph|non[- ]?gaap)\b",
    re.IGNORECASE,
)
_SECTION_BREAK_RE = re.compile(
    r"\b(?:performance\s+measures?|key\s+metrics|ratios?\b|balance\s+sheet|"
    r"volumes?\b|funding\s+and\s+liquidity|capital\s+management|net\s+assets|"
    r"other\s+figures|earnings\s+per\s+share|operating\s+structure|book\s+value\s+per)\b",
    re.IGNORECASE,
)

# Row-level classification regexes
_TRAILING_MARKERS_RE = re.compile(r"(?:\*+|\s*\(\d+\)|\s+\d+(?:,\d+)*|:)+\s*$")
_INLINE_FOOTNOTE_DIGIT_RE = re.compile(r"(?:(?<=[a-z]{3})|(?<=\)))\d+(?:,\d+)*$", re.IGNORECASE)
_ROW_APM_OR_NON_ORDINARY_RE = re.compile(
    r"\b(?:adjusted|underlying|core\b|recurring|normali[sz]ed|pro[- ]?forma|non[- ]?gaap|"
    r"management\s+basis|before\s+tax|pre[- ]?tax|operating\s+profit|before\s+impairment|"
    r"per\s+share|\beps\b|ratio|return\s+on|\brote\b|\broe\b|margin|average|discontinued|"
    r"after\s+at1[- ]?coupon\s+adjustment)\b",
    re.IGNORECASE,
)
_TOTAL_PROFIT_RE = re.compile(
    r"^(?:net\s+)?profit\s*(?:\(\s*loss\s*\))?(?:\s+(?:after\s+tax|for\s+the\s+period))?$|"
    r"^profit\s+after\s+tax$|^net\s+income(?:\s*\(\s*loss\s*\))?$",
    re.IGNORECASE,
)
_NCI_RE = re.compile(
    r"^(?:(?:net\s+)?(?:profit|income)\s*(?:\(\s*loss\s*\))?\s+attributable\s+to\s+)?"
    r"(?:non[- ]?controlling\s+interests?|minorit(?:y|ies)(?:\s+interests?)?)$",
    re.IGNORECASE,
)
_PARENT_INCL_AT1_RE = re.compile(
    r"^(?:net\s+)?(?:profit|income)\s*(?:\(\s*loss\s*\))?\s+attributable\s+to\s+.*"
    r"\band\s+(?:additional\s+equity|other\s+equity|at1|perpetual|hybrid)",
    re.IGNORECASE,
)
_PARENT_PRE_PPA_RE = re.compile(r"\b(?:before\s+ppa|pre[- ]?ppa)\b", re.IGNORECASE)
_PPA_RE = re.compile(
    r"^(?:purchase\s+price\s+allocation(?:\s*\(ppa\))?|ppa(?:\s*\(purchase\s+price\s+allocation\))?)$",
    re.IGNORECASE,
)
_GOODWILL_IMP_RE = re.compile(r"^goodwill\s+impairment$", re.IGNORECASE)
_AT1_COUPON_OR_OTHER_EQ_RE = re.compile(
    r"^(?:(?:net\s+)?(?:profit|income)\s*(?:\(\s*loss\s*\))?\s+attributable\s+to\s+)?"
    r"(?:additional\s+equity\s+components?|other\s+equity\s+(?:instrument\s+)?holders?|"
    r"paid[- ]?in\s+equity\s+holders?)$|"
    r"^(?:at1|additional\s+tier\s*1|cashes)\s+(?:coupons?|distributions?|dividends?)$",
    re.IGNORECASE,
)
_EXPLICIT_ORDINARY_LABEL_RE = re.compile(
    r"^(?:ordinary|common)\s+shareholders$|"
    r"^(?:net\s+)?(?:profit|income)\s*(?:\(\s*loss\s*\))?\s+attributable\s+to\s+"
    r"(?:the\s+)?(?:ordinary|common)\s+(?:shareholders|stockholders|equity\s+holders)"
    r"(?:\s+of\s+the\s+(?:parent|company|group))?$",
    re.IGNORECASE,
)
_ORDINARY_DIRECT_RE = re.compile(
    r"^attributable\s+profit(?:\s*\(\s*loss\s*\))?$|"
    r"^ordinary\s+shareholders$|"
    r"^(?:net\s+)?(?:profit|income)\s*(?:\(\s*loss\s*\))?\s+attributable\s+to\s+"
    r"(?:ordinary\s+shareholders|(?:the\s+)?(?:parent|group|company)\s+shareholders|"
    r"shareholders\s+of\s+the\s+parent|owners\s+of\s+the\s+parent|"
    r"[a-z0-9 &.'-]+\s+shareholders)$",
    re.IGNORECASE,
)
_STATED_PARENT_RE = re.compile(
    r"^stated\s+net\s+profit(?:\s*\(\s*loss\s*\))?$|"
    r"^parent\s+company'?s\s+net\s+profit\s*(?:\(\s*loss\s*\))?\s+for\s+the\s+period$|"
    r"^net\s+profit\s*(?:\(\s*loss\s*\))?\s+attributable\s+to\s+(?:the\s+)?(?:parent|group)$",
    re.IGNORECASE,
)
_AFTER_COUPONS_RE = re.compile(
    r"^net\s+profit\s+after\s+at1(?:\s*/\s*cashes)?$",
    re.IGNORECASE,
)
_DTA_OR_APM_BRIDGE_RE = re.compile(
    r"\b(?:dta|tax\s+loss\s+carry\s+forward|sustainability\s+test|non[- ]?recurring|"
    r"one[- ]?off|special\s+items?)\b",
    re.IGNORECASE,
)

# Period header parsing regexes
_YEAR_ONLY_RE = re.compile(r"^(19\d{2}|20\d{2})$")
_Q_WITH_YEAR_RE = re.compile(
    r"^(?:q([1-4])\s*[-'/°]?\s*(\d{2,4})|([1-4])\s*°?\s*q\s*[-'/]?\s*(\d{2,4}))(?:\s+restated)?$",
    re.IGNORECASE,
)
_Q_ONLY_RE = re.compile(r"^(?:q([1-4])|([1-4])\s*°?\s*q)(?:\s+restated)?$", re.IGNORECASE)
_YTD_WITH_YEAR_RE = re.compile(
    r"^(?:(6|9)\s*m\s*[-'/]?\s*(\d{2,4})|h1\s*[-'/]?\s*(\d{2,4})|1h\s*[-'/]?\s*(\d{2,4})|"
    r"hy\s*[-'/]?\s*(\d{2,4})|q([1-3])\s+ytd\s+(\d{2,4}))(?:\s+restated)?$",
    re.IGNORECASE,
)
_YTD_ONLY_RE = re.compile(
    r"^(?:(6|9)\s*m|h1|1h|hy|q([1-3])\s+ytd)(?:\s+restated)?$",
    re.IGNORECASE,
)
_FY_WITH_YEAR_RE = re.compile(
    r"^(?:fy|12m|full\s+year)\s*[-'/]?\s*(\d{2,4})(?:\s+restated)?$",
    re.IGNORECASE,
)
_FY_ONLY_RE = re.compile(r"^(?:fy|12m|full\s+year)(?:\s+restated)?$", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_DMY_DATE_RE = re.compile(r"\b(\d{1,2})[./\s](\d{2})[./\s](\d{2,4})\b")
_MONTH_MAP = {
    "march": 3,
    "mar": 3,
    "june": 6,
    "jun": 6,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "december": 12,
    "dec": 12,
}
_DM_WORD_RE = re.compile(
    r"\b(30|31)\s+(march|mar|june|jun|september|sep|sept|december|dec)(?:\s+(\d{4}))?\b",
    re.IGNORECASE,
)
_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:,\d{3})*|\d+)(?:\.\d+)?(?:e[+-]?\d+)?$", re.IGNORECASE)

# Equity / BS reconciliation regexes (for rollforward scale anchor and optional opening equity)
_EQUITY_SHEET_HINT_RE = re.compile(r"\b(?:equity|tangible|book\s+value)\b", re.IGNORECASE)
_EQUITY_ROW_EXCLUDE_RE = re.compile(
    r"\b(?:for\s+(?:net\s+)?rote\b|rote\s+calculation|avg\b|average\b|pro[- ]?forma\b|"
    r"per\s+share\b|bvps\b|tbvps\b|ratio\b|cet1\b|tier\s*1\b|rwa\b|dividend|buyback)\b",
    re.IGNORECASE,
)
_EQ_TOTAL_RE = re.compile(
    r"^(?:total\s+)?(?:group\s+)?shareholders'?\s+equity(?:\s+attributable\s+to\s+.*)?$|"
    r"^(?:total\s+)?group\s+net\s+equity$",
    re.IGNORECASE,
)
_EQ_GOODWILL_RE = re.compile(r"^goodwill$", re.IGNORECASE)
_EQ_OTHER_INTANG_RE = re.compile(
    r"^(?:other\s+)?intangibles?(?:\s+assets?)?(?:\s+other\s+than\s+goodwill)?$",
    re.IGNORECASE,
)
_EQ_COMBINED_INTANG_RE = re.compile(
    r"^goodwill\s+(?:and|&)\s+(?:other\s+)?intangibles?(?:\s+assets?)?$",
    re.IGNORECASE,
)
_EQ_HFS_INTANG_RE = re.compile(
    r"^(?:hfs|held\s+for\s+sale)\s+intangibles?(?:\s+assets?)?$",
    re.IGNORECASE,
)
_EQ_AT1_RE = re.compile(
    r"^(?:at1|additional\s+tier\s*1)(?:\s+(?:instruments?|capital|equity|principal))?$|"
    r"^other\s+equity\s+instruments?$",
    re.IGNORECASE,
)
_EQ_TBV_RE = re.compile(
    r"^(?:group\s+)?tangible\s+(?:(?:shareholders'?\s+|common\s+)?equity|book\s+value)"
    r"(?:\s+attributable\s+to\s+ordinary\s+shareholders.*)?$",
    re.IGNORECASE,
)
_ROLLFWD_DATE_EQ_RE = re.compile(
    r"shareholders'?\s+equity\s+as\s+at\s+(30|31)\s+(march|june|september|december)\s+(\d{4})",
    re.IGNORECASE,
)
_ACCOUNTING_STD_RE = re.compile(
    r"\b(?:ifrs\s*\d+|ias\s*\d+|us\s*gaap|local\s*gaap|gaap|pro[- ]?forma|as\s+reported)\b",
    re.IGNORECASE,
)
_RESTATED_MARKER_RE = re.compile(
    r"\b(?:restated|rideterminato|re[- ]?presented|represented)\b",
    re.IGNORECASE,
)
_BS_COMMON_EQ_COMPONENT_RE = re.compile(
    r"^(?:valuation\s+reserves?|accumulated\s+other\s+comprehensive\s+income|\baoci\b|"
    r"reserves?|retained\s+earnings|revenue\s+reserves?|other\s+reserves?|"
    r"share\s+premium(?:\s+reserves?)?|additional\s+paid[- ]?in\s+capital|"
    r"(?:ordinary\s+|common\s+)?share\s+capital|common\s+stock|"
    r"treasury\s+shares?(?:\s*\(-\))?|own\s+shares?(?:\s*\(-\))?|"
    r"(?:net\s+)?profit\s*(?:\(\s*loss\s*\))?\s+for\s+the\s+period|"
    r"(?:net\s+)?income\s*(?:\(\s*loss\s*\))?\s+for\s+the\s+period|"
    r"interim\s+dividends?(?:\s*\(-\))?)$",
    re.IGNORECASE,
)
_BS_AT1_OR_NON_COMMON_EQ_RE = re.compile(
    r"\b(?:equity\s+instruments?|at1|additional\s+tier\s*1|other\s+equity|"
    r"hybrid|perpetual|redeemable\s+shares?|preference\s+shares?|preferred\s+stock|"
    r"paid[- ]?in\s+equity|cashes)\b",
    re.IGNORECASE,
)
_BS_EQ_CAPITAL_RE = re.compile(
    r"^(?:(?:ordinary\s+|common\s+)?share\s+capital|common\s+stock)$",
    re.IGNORECASE,
)
_BS_EQ_RESERVES_RE = re.compile(
    r"^(?:reserves?|retained\s+earnings|revenue\s+reserves?|other\s+reserves?)$",
    re.IGNORECASE,
)
_BS_EQ_PROFIT_RE = re.compile(
    r"^(?:net\s+)?(?:profit|income)\s*(?:\(\s*loss\s*\))?\s+for\s+the\s+period$",
    re.IGNORECASE,
)
_PROSE_CCY_UNIT_RE = re.compile(
    r"(?:€|£|\$|eur|gbp|usd)\s*[\d,]+(?:\.\d+)?\s*(million|billion|thousand|mln|mio|bn)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _PeriodCol:
    col_idx: int
    kind: str  # "quarter" | "ytd" | "fy" | "instant"
    period_end: str
    year: int
    quarter: int
    months: int
    restated: bool = False
    accounting_basis: str = ""


@dataclass(frozen=True)
class _IncomeCandidate:
    locator: str
    sheet_title: str
    quarters: dict[str, float]  # period_end -> raw value (in sheet raw units)
    ytd_values: dict[str, float]  # period_end -> raw YTD value
    fy_values: dict[int, float]  # year -> raw FY value
    fy_check_quarters: dict[str, float]  # additional prior-year quarters for FY tie-out
    prior_ytd_values: dict[str, float]  # e.g. 9M prior year for FY tie-out
    stated_ytd_for_anchor: float | None  # raw YTD of stated profit (for rollforward scale tie-out)
    caption_unit: int | None
    declared_currency: str
    has_at1_bridge: bool
    is_direct_ordinary: bool
    is_explicit_ordinary: bool
    basis_note: str
    precision_hint: float  # estimated raw rounding unit (e.g. 1.0 for integers, 0.1 for 1dp)


@dataclass(frozen=True)
class _YtdAnchor:
    locator: str
    period_end: str
    value: float
    unit: int | None
    currency: str
    is_stated_before_coupons: bool


@dataclass(frozen=True)
class _RollforwardAnchor:
    locator: str
    period_end: str
    net_profit: float | None
    closing_equity: float | None
    has_at1_coupons: bool
    unit: int
    currency: str


def _parse_quarter_end(end: str) -> tuple[int, int] | None:
    m = _QUARTER_END_RE.match(end.strip())
    if not m:
        return None
    year = int(m.group(1))
    if not (1990 <= year <= 2100):
        return None
    q = _QUARTER_ENDS.index(m.group(2)) + 1
    return year, q


def _quarter_end_iso(year: int, quarter: int) -> str:
    return f"{year}-{_QUARTER_ENDS[quarter - 1]}"


def _consecutive_four_quarters(year: int, quarter: int) -> list[str]:
    out: list[str] = []
    y, q = year, quarter
    for _ in range(4):
        out.append(_quarter_end_iso(y, q))
        q -= 1
        if q == 0:
            q = 4
            y -= 1
    out.reverse()
    return out


def _ytd_quarters(year: int, quarter: int) -> list[str]:
    return [_quarter_end_iso(year, q) for q in range(1, quarter + 1)]


def _fiscal_period_end(fp: str | None) -> str | None:
    if not fp:
        return None
    m = _FISCAL_PERIOD_RE.match(fp.strip())
    if not m:
        return None
    year = int(m.group(1))
    tag = m.group(2)
    if tag == "FY":
        return f"{year}-12-31"
    if tag == "H1":
        return f"{year}-06-30"
    if tag == "H2":
        return f"{year}-12-31"
    return _quarter_end_iso(year, int(tag[1]))


def _norm_text(raw: str) -> str:
    return " ".join(raw.replace("\u2019", "'").replace("\u2018", "'").strip().lower().split())


def _clean_label(raw: str) -> tuple[str, str]:
    """Return `(cleaned_lower_label, footnote_stars)`."""
    s = raw.replace("\u2019", "'").replace("\u2018", "'").strip()
    star_m = re.search(r"(\*+)\s*$", s)
    stars = star_m.group(1) if star_m else ""
    s = _TRAILING_MARKERS_RE.sub("", s).strip()
    s = _INLINE_FOOTNOTE_DIGIT_RE.sub("", s).strip()
    s = re.sub(r"^[a-z]\)\s+", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"^-\s+", "", s).strip()
    return " ".join(s.lower().split()), stars


def _detect_currency(text: str) -> str:
    for code, pat in _CURRENCY_PATTERNS:
        if pat.search(text):
            return code
    return ""


def _parse_number(raw: str) -> float | None:
    s = raw.strip()
    if not s or s in ("-", "—", "–", "n/a", "n.m.", "n/m", "nm"):
        return None
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1].strip()
    s = s.replace(" ", "")
    if not _NUM_RE.match(s):
        return None
    try:
        val = float(s.replace(",", ""))
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return -val if neg else val


def _parse_markdown_grid(markdown: str) -> list[list[str]]:
    rows: list[list[str]] = []
    for line in markdown.splitlines():
        s = line.strip()
        if not (s.startswith("|") and s.endswith("|")):
            continue
        inner = s[1:-1].replace(r"\|", "\x00")
        cells = [c.replace("\x00", "|").strip() for c in inner.split("|")]
        if cells and all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
            continue
        rows.append(cells)
    if not rows:
        return []
    width = max(len(r) for r in rows)
    return [r + [""] * (width - len(r)) for r in rows]


def _expand_year(raw_y: str) -> int:
    y = int(raw_y)
    return 2000 + y if y < 100 else y


def _date_to_quarter_end(year: int, month: int, day: int) -> tuple[str, int] | None:
    expected = {3: 31, 6: 30, 9: 30, 12: 31}.get(month)
    if expected is None or day != expected or not (1990 <= year <= 2100):
        return None
    q = month // 3
    return _quarter_end_iso(year, q), q


def _extract_basis_markers(raw: str) -> tuple[bool, str, str]:
    """Return `(restated, accounting_basis, cleaned_text)` from a column header or sub-header."""
    s = _norm_text(raw)
    restated = bool(_RESTATED_MARKER_RE.search(s)) or s.endswith("*")
    std_matches = _ACCOUNTING_STD_RE.findall(s)
    accounting_basis = " ".join(" ".join(m.lower().split()) for m in std_matches)
    s_clean = re.sub(r"\s*\*\s*$", "", s)
    s_clean = _RESTATED_MARKER_RE.sub("", s_clean)
    s_clean = _ACCOUNTING_STD_RE.sub("", s_clean)
    s_clean = re.sub(r"\(\s*\)", "", s_clean)
    s_clean = " ".join(s_clean.split()).strip(" -/")
    return restated, accounting_basis, s_clean


def _parse_period_token(
    raw: str,
    *,
    inherited_year: int | None,
    inherited_months: int | None,
    is_instant_sheet: bool = False,
) -> tuple[str, str, int, int, int, bool, str] | None:
    """Parse a column header into `(kind, period_end, year, quarter, months, restated, basis)`."""
    s = _norm_text(raw)
    if not s or is_change_header(s):
        return None
    if re.search(r"\b(?:budget|target|plan|guidance|consensus|forecast|est)\b", s):
        return None
    restated, accounting_basis, s_clean = _extract_basis_markers(raw)
    s_clean = re.sub(r"^as\s+at\s+", "", s_clean).strip()
    if not s_clean:
        return None

    local_months = duration_from_context(s_clean) or inherited_months

    # 1. Explicit ISO date (e.g. 2026-09-30 00:00:00)
    m_iso = _ISO_DATE_RE.search(s_clean)
    if m_iso:
        parsed = _date_to_quarter_end(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        if parsed is None:
            return None
        pe, q = parsed
        year = int(m_iso.group(1))
        if is_instant_sheet:
            return "instant", pe, year, q, 0, restated, accounting_basis
        if local_months == 3:
            return "quarter", pe, year, q, 3, restated, accounting_basis
        if local_months == 12:
            return "fy", pe, year, 4, 12, restated, accounting_basis
        if local_months in (6, 9):
            return "ytd", pe, year, q, local_months, restated, accounting_basis
        # Bare date on a P&L sheet: treat as YTD/FY (never as a standalone quarter)
        return ("fy" if q == 4 else "ytd"), pe, year, q, q * 3, restated, accounting_basis

    # 2. DMY date (e.g. 30.09.26, 30 09 2025)
    m_dmy = _DMY_DATE_RE.search(s_clean)
    if m_dmy:
        day, month, year = int(m_dmy.group(1)), int(m_dmy.group(2)), _expand_year(m_dmy.group(3))
        parsed = _date_to_quarter_end(year, month, day)
        if parsed is None:
            return None
        pe, q = parsed
        if is_instant_sheet:
            return "instant", pe, year, q, 0, restated, accounting_basis
        if local_months == 3:
            return "quarter", pe, year, q, 3, restated, accounting_basis
        if local_months == 12:
            return "fy", pe, year, 4, 12, restated, accounting_basis
        if local_months in (6, 9):
            return "ytd", pe, year, q, local_months, restated, accounting_basis
        return ("fy" if q == 4 else "ytd"), pe, year, q, q * 3, restated, accounting_basis

    # 3. Day + Month name (e.g. 30 September 2025 or 30 September with inherited year)
    m_dmw = _DM_WORD_RE.search(s_clean)
    if m_dmw:
        day = int(m_dmw.group(1))
        month = _MONTH_MAP[m_dmw.group(2)]
        year = int(m_dmw.group(3)) if m_dmw.group(3) else (inherited_year or 0)
        if not year:
            return None
        parsed = _date_to_quarter_end(year, month, day)
        if parsed is None:
            return None
        pe, q = parsed
        if is_instant_sheet:
            return "instant", pe, year, q, 0, restated, accounting_basis
        if local_months == 3:
            return "quarter", pe, year, q, 3, restated, accounting_basis
        return ("fy" if q == 4 else "ytd"), pe, year, q, q * 3, restated, accounting_basis

    # 4. Quarter with year (Q326, Q3 2026, 3°Q 2026, 3Q26)
    m_qy = _Q_WITH_YEAR_RE.match(s_clean)
    if m_qy:
        q = int(m_qy.group(1) or m_qy.group(3))
        year = _expand_year(m_qy.group(2) or m_qy.group(4))
        pe = _quarter_end_iso(year, q)
        return (
            ("instant" if is_instant_sheet else "quarter"),
            pe,
            year,
            q,
            3,
            restated,
            accounting_basis,
        )

    # 5. YTD with year (9M26, 9M 2026, H1 2026, Q3 YTD 2026)
    m_ytdy = _YTD_WITH_YEAR_RE.match(s_clean)
    if m_ytdy:
        if m_ytdy.group(1):
            months = int(m_ytdy.group(1))
            year = _expand_year(m_ytdy.group(2))
            q = months // 3
        elif m_ytdy.group(6):
            q = int(m_ytdy.group(6))
            months = q * 3
            year = _expand_year(m_ytdy.group(7))
        else:
            months = 6
            q = 2
            year = _expand_year(m_ytdy.group(3) or m_ytdy.group(4) or m_ytdy.group(5))
        pe = _quarter_end_iso(year, q)
        return (
            ("instant" if is_instant_sheet else "ytd"),
            pe,
            year,
            q,
            months,
            restated,
            accounting_basis,
        )

    # 6. FY with year (FY 2025, FY25, 12M 2025)
    m_fyy = _FY_WITH_YEAR_RE.match(s_clean)
    if m_fyy:
        year = _expand_year(m_fyy.group(1))
        pe = _quarter_end_iso(year, 4)
        return (
            ("instant" if is_instant_sheet else "fy"),
            pe,
            year,
            4,
            12,
            restated,
            accounting_basis,
        )

    # 7. Year-less tokens (require inherited_year)
    if inherited_year is None:
        return None

    m_q = _Q_ONLY_RE.match(s_clean)
    if m_q:
        q = int(m_q.group(1) or m_q.group(2))
        pe = _quarter_end_iso(inherited_year, q)
        return (
            ("instant" if is_instant_sheet else "quarter"),
            pe,
            inherited_year,
            q,
            3,
            restated,
            accounting_basis,
        )

    m_ytd = _YTD_ONLY_RE.match(s_clean)
    if m_ytd:
        if m_ytd.group(1):
            months = int(m_ytd.group(1))
            q = months // 3
        elif m_ytd.group(2):
            q = int(m_ytd.group(2))
            months = q * 3
        else:
            months = 6
            q = 2
        pe = _quarter_end_iso(inherited_year, q)
        return (
            ("instant" if is_instant_sheet else "ytd"),
            pe,
            inherited_year,
            q,
            months,
            restated,
            accounting_basis,
        )

    if _FY_ONLY_RE.match(s_clean):
        pe = _quarter_end_iso(inherited_year, 4)
        return (
            ("instant" if is_instant_sheet else "fy"),
            pe,
            inherited_year,
            4,
            12,
            restated,
            accounting_basis,
        )

    return None


def _row_has_data_numbers(row: Sequence[str], start_col: int = 1) -> bool:
    for cell in row[start_col:]:
        v = _parse_number(cell)
        if v is not None and not (1990 <= v <= 2100 and float(int(v)) == v):
            return True
    return False


def _find_header_bands(
    grid: list[list[str]],
    *,
    is_instant_sheet: bool = False,
) -> list[tuple[int, int, list[_PeriodCol]]]:
    """Return `(header_r_idx, body_start_r_idx, cols)` for each period header band in `grid`."""
    bands: list[tuple[int, int, list[_PeriodCol]]] = []
    n_rows = len(grid)
    r = 0
    while r < n_rows:
        row = grid[r]
        if _row_has_data_numbers(row):
            r += 1
            continue

        # Try single-row header first
        single_cols: list[_PeriodCol] = []
        for c_idx, cell in enumerate(row):
            if (
                c_idx == 0
                and not _ISO_DATE_RE.search(cell)
                and not _Q_WITH_YEAR_RE.match(_norm_text(cell))
            ):
                continue
            parsed = _parse_period_token(
                cell,
                inherited_year=None,
                inherited_months=None,
                is_instant_sheet=is_instant_sheet,
            )
            if parsed is not None:
                single_cols.append(_PeriodCol(c_idx, *parsed))

        # Try two-row header (row r provides year / duration span; row r+1 provides period tokens)
        two_cols: list[_PeriodCol] = []
        used_top_context = False
        if r + 1 < n_rows and not _row_has_data_numbers(grid[r + 1]):
            sub = grid[r + 1]
            cur_year: int | None = None
            cur_months: int | None = None
            for c_idx in range(len(row)):
                top_s = _norm_text(row[c_idx])
                sub_s = _norm_text(sub[c_idx])
                if _YEAR_ONLY_RE.match(top_s):
                    cur_year = int(top_s)
                    cur_months = None
                elif top_s:
                    dur = duration_from_context(top_s)
                    if dur is not None:
                        cur_months = dur
                        cur_year = None
                    elif not sub_s:
                        cur_year = None
                        cur_months = None
                elif not sub_s:
                    # Blank separator column resets inherited year/duration
                    cur_year = None
                    cur_months = None

                if not sub_s:
                    continue
                parsed = _parse_period_token(
                    sub[c_idx],
                    inherited_year=cur_year,
                    inherited_months=cur_months,
                    is_instant_sheet=is_instant_sheet,
                )
                if parsed is not None:
                    if cur_year is not None or cur_months is not None:
                        used_top_context = True
                    two_cols.append(_PeriodCol(c_idx, *parsed))

        if len(two_cols) >= 2 and used_top_context and len(two_cols) >= len(single_cols):
            # Guard: if row r itself had >= 2 dates AND row r+1 also had >= 2 dates
            # (e.g. a stale hidden row under the real header), keep row r and skip r+1 as header.
            if len(single_cols) >= 2 and all(
                c.kind in ("ytd", "fy", "instant") for c in single_cols
            ):
                bands.append((r, r + 1, single_cols))
                r += 2
                continue
            bands.append((r, r + 2, two_cols))
            r += 2
            continue
        if len(single_cols) >= 2:
            # Skip an immediately following stale date-header row (e.g. hidden prior-quarter row)
            if (
                len(two_cols) >= 2
                and all(c.kind in ("ytd", "fy", "instant") for c in single_cols)
                and all(c.kind in ("ytd", "fy", "instant") for c in two_cols)
            ):
                bands.append((r, r + 1, single_cols))
                r += 2
                continue
            bands.append((r, r + 1, single_cols))
            r += 1
            continue
        r += 1

    # Merge any per-column restatement or accounting-standard annotations from non-data sub-header rows.
    enriched: list[tuple[int, int, list[_PeriodCol]]] = []
    for idx, (header_r, body_start, cols) in enumerate(bands):
        band_end = bands[idx + 1][0] if idx + 1 < len(bands) else n_rows
        col_indices = {c.col_idx for c in cols}
        updated_cols = list(cols)
        for sub_r in range(body_start, min(band_end, body_start + 3)):
            sub_row = grid[sub_r]
            if any(c < len(sub_row) and _parse_number(sub_row[c]) is not None for c in col_indices):
                break
            next_cols: list[_PeriodCol] = []
            for col in updated_cols:
                cell = sub_row[col.col_idx] if col.col_idx < len(sub_row) else ""
                sub_restated, sub_basis, _ = _extract_basis_markers(cell)
                merged_restated = col.restated or sub_restated
                merged_basis = col.accounting_basis
                if sub_basis and sub_basis not in merged_basis:
                    merged_basis = f"{merged_basis} {sub_basis}".strip()
                next_cols.append(
                    _PeriodCol(
                        col_idx=col.col_idx,
                        kind=col.kind,
                        period_end=col.period_end,
                        year=col.year,
                        quarter=col.quarter,
                        months=col.months,
                        restated=merged_restated,
                        accounting_basis=merged_basis,
                    )
                )
            updated_cols = next_cols
        enriched.append((header_r, body_start, updated_cols))
    return enriched


def _detect_label_col(
    grid: list[list[str]], start_row: int, end_row: int, min_data_col: int
) -> int:
    max_c = min(4, max(1, min_data_col))
    best_c = 0
    best_hits = -1
    for c in range(max_c):
        hits = 0
        for row in grid[start_row:end_row]:
            s = row[c].strip()
            if len(s) >= 3 and _parse_number(s) is None:
                hits += 1
        if hits > best_hits:
            best_hits = hits
            best_c = c
    return best_c


def _extract_footnotes_apm_stars(grid: list[list[str]]) -> set[str]:
    """Find footnote star markers (e.g. '***') whose definition explicitly says 'adjusted for'."""
    apm_stars: set[str] = set()
    for row in grid:
        joined = " ".join(c for c in row if c)
        if "adjusted" not in joined.lower():
            continue
        for m in re.finditer(r"\((\*+)\)\s*([^|]+)", joined):
            if re.search(r"\badjusted\s+for\b", m.group(2), re.IGNORECASE):
                apm_stars.add(m.group(1))
    return apm_stars


def _estimate_precision(values: Sequence[float]) -> float:
    """Estimate printed precision unit (1.0 for integer tables, 0.1 for 1dp, etc.)."""
    has_frac = any(abs(v - round(v)) > 1e-6 for v in values)
    if not has_frac:
        return 1.0
    return 0.1


def _row_values_for_cols(row: Sequence[str], cols: Sequence[_PeriodCol]) -> dict[int, float]:
    out: dict[int, float] = {}
    for col in cols:
        if col.col_idx < len(row):
            v = _parse_number(row[col.col_idx])
            if v is not None:
                out[col.col_idx] = v
    return out


def _detect_band_unit_and_currency(
    grid: list[list[str]],
    header_r: int,
    body_start: int,
    body_end: int,
    cols: Sequence[_PeriodCol],
) -> tuple[int | None, str]:
    col_indices = {c.col_idx for c in cols}
    texts: list[str] = []
    # Scan caption rows above header, header row itself, and up to 2 sub-header rows before data
    for r in range(max(0, header_r - 3), min(body_end, body_start + 3)):
        row = grid[r]
        if r >= body_start and any(
            c < len(row) and _parse_number(row[c]) is not None for c in col_indices
        ):
            break
        for cell in row:
            if cell.strip():
                texts.append(cell.strip())

    unit: int | None = None
    ccy = ""
    for txt in texts:
        norm = _norm_text(txt)
        if unit is None:
            unit = unit_in_text(norm)
        if not ccy:
            ccy = _detect_currency(txt)
    return unit, ccy


def _extract_income_candidates_from_sheet(
    locator: str,
    sheet_title: str,
    markdown: str,
    *,
    required_quarters: Sequence[str],
    target_end: str,
) -> tuple[list[_IncomeCandidate], list[_YtdAnchor]]:
    """Extract candidate 4Q ordinary income series and sibling YTD anchors from one sheet."""
    norm_title = _norm_text(sheet_title)
    norm_loc = _norm_text(locator.removeprefix("section:sheet-").replace("-", " "))
    if _INCOME_SHEET_EXCLUDE_RE.search(norm_title) or _INCOME_SHEET_EXCLUDE_RE.search(norm_loc):
        return [], []
    if _BS_ONLY_SHEET_RE.search(norm_title) and not _PL_HINT_RE.search(norm_title):
        return [], []
    if _NON_GROUP_SCOPE_RE.search(norm_title) or _SEGMENT_SHEET_EXTRA_RE.search(norm_title):
        return [], []

    grid = _parse_markdown_grid(markdown)
    if len(grid) < 4:
        return [], []

    title_rows = [
        " ".join(_norm_text(c) for c in row if c.strip())
        for row in grid[:6]
        if any(c.strip() for c in row)
    ]
    scope = classify_sheet_scope(norm_title, title_rows)
    if scope == "segment":
        return [], []
    if any(_NON_GROUP_SCOPE_RE.search(tr) for tr in title_rows):
        return [], []

    # Require explicit group / consolidated / income-statement scope signal
    has_group_signal = scope == "group" or any(
        re.search(r"\b(?:group|consolidated)\b", tr) for tr in title_rows
    )
    if not has_group_signal:
        return [], []

    bands = _find_header_bands(grid, is_instant_sheet=False)
    if not bands:
        return [], []

    apm_stars = _extract_footnotes_apm_stars(grid)
    candidates: list[_IncomeCandidate] = []
    ytd_anchors: list[_YtdAnchor] = []
    req_set = set(required_quarters)

    for b_idx, (header_r, body_start, cols) in enumerate(bands):
        band_end = bands[b_idx + 1][0] if b_idx + 1 < len(bands) else len(grid)
        label_col = _detect_label_col(grid, body_start, band_end, min(c.col_idx for c in cols))
        caption_unit, declared_ccy = _detect_band_unit_and_currency(
            grid, header_r, body_start, band_end, cols
        )

        # Collect rows inside the income statement portion of this band
        total_profit_row: dict[int, float] | None = None
        nci_row: dict[int, float] | None = None
        parent_incl_at1_row: dict[int, float] | None = None
        parent_pre_ppa_row: dict[int, float] | None = None
        ppa_row: dict[int, float] | None = None
        gw_imp_row: dict[int, float] | None = None
        ordinary_direct_row: tuple[str, dict[int, float]] | None = None
        stated_parent_row: tuple[str, dict[int, float]] | None = None
        after_coupons_row: dict[int, float] | None = None
        coupon_rows: list[tuple[str, dict[int, float]]] = []
        intervening_apm = False
        in_attributable_block = False
        saw_profit_row = False
        duplicate_ordinary_conflict = False

        for r in range(body_start, band_end):
            row = grid[r]
            raw_lbl = row[label_col].strip() if label_col < len(row) else ""
            if not raw_lbl:
                continue
            cleaned, stars = _clean_label(raw_lbl)
            vals = _row_values_for_cols(row, cols)

            # Stop scanning income block when a non-P&L section starts (after we saw profit rows)
            if not vals:
                if saw_profit_row and _SECTION_BREAK_RE.search(cleaned):
                    break
                if cleaned == "attributable to":
                    in_attributable_block = True
                elif not saw_profit_row:
                    # Capture mid-sheet sub-block unit/currency (e.g. "Statement of income, in € bn")
                    sub_u = unit_in_text(_norm_text(raw_lbl))
                    sub_c = _detect_currency(raw_lbl)
                    if sub_u is not None and caption_unit is None:
                        caption_unit = sub_u
                    if sub_c and not declared_ccy:
                        declared_ccy = sub_c
                continue

            if stars and stars in apm_stars:
                intervening_apm = True
                continue
            if _DTA_OR_APM_BRIDGE_RE.search(cleaned):
                intervening_apm = True
                continue
            if _PARENT_PRE_PPA_RE.search(cleaned):
                parent_pre_ppa_row = vals
                saw_profit_row = True
                continue
            if _ROW_APM_OR_NON_ORDINARY_RE.search(cleaned):
                continue

            if _PARENT_INCL_AT1_RE.match(cleaned):
                parent_incl_at1_row = vals
                saw_profit_row = True
                continue
            if _PPA_RE.match(cleaned):
                ppa_row = vals
                continue
            if _GOODWILL_IMP_RE.match(cleaned):
                gw_imp_row = vals
                continue
            if _NCI_RE.match(cleaned):
                if nci_row is None:
                    nci_row = vals
                saw_profit_row = True
                continue
            if _AT1_COUPON_OR_OTHER_EQ_RE.match(cleaned):
                coupon_rows.append((cleaned, vals))
                saw_profit_row = True
                continue
            if _AFTER_COUPONS_RE.match(cleaned):
                after_coupons_row = vals
                continue
            if _STATED_PARENT_RE.match(cleaned):
                if stated_parent_row is None:
                    stated_parent_row = (cleaned, vals)
                saw_profit_row = True
                continue
            if _ORDINARY_DIRECT_RE.match(cleaned):
                if cleaned == "ordinary shareholders" and not in_attributable_block:
                    continue
                if ordinary_direct_row is not None:
                    duplicate_ordinary_conflict = True
                else:
                    ordinary_direct_row = (cleaned, vals)
                saw_profit_row = True
                continue
            if _TOTAL_PROFIT_RE.match(cleaned):
                # Do not overwrite an earlier total_profit with a post-attribution subtotal
                if total_profit_row is None and not in_attributable_block:
                    total_profit_row = vals
                saw_profit_row = True
                continue

        if duplicate_ordinary_conflict:
            continue

        # Emit sibling YTD anchors (for cross-sheet YTD validation & scale/currency anchoring)
        ytd_cols = [c for c in cols if c.kind == "ytd" and c.period_end == target_end]
        if len(ytd_cols) == 1:
            yc = ytd_cols[0].col_idx
            if ordinary_direct_row is not None and yc in ordinary_direct_row[1]:
                ytd_anchors.append(
                    _YtdAnchor(
                        locator=locator,
                        period_end=target_end,
                        value=ordinary_direct_row[1][yc],
                        unit=caption_unit,
                        currency=declared_ccy,
                        is_stated_before_coupons=False,
                    )
                )
            elif stated_parent_row is not None and yc in stated_parent_row[1]:
                ytd_anchors.append(
                    _YtdAnchor(
                        locator=locator,
                        period_end=target_end,
                        value=stated_parent_row[1][yc],
                        unit=caption_unit,
                        currency=declared_ccy,
                        is_stated_before_coupons=bool(coupon_rows),
                    )
                )

        # Build quarter column map and reject duplicate conflicting quarter columns
        q_cols_by_pe: dict[str, list[_PeriodCol]] = {}
        ytd_cols_by_pe: dict[str, list[_PeriodCol]] = {}
        fy_cols_by_year: dict[int, list[_PeriodCol]] = {}
        for col in cols:
            if col.kind == "quarter":
                q_cols_by_pe.setdefault(col.period_end, []).append(col)
            elif col.kind == "ytd":
                ytd_cols_by_pe.setdefault(col.period_end, []).append(col)
            elif col.kind == "fy":
                fy_cols_by_year.setdefault(col.year, []).append(col)

        if not req_set.issubset(q_cols_by_pe):
            continue

        # Reject mixed restated/unrestated or mixed accounting-standard columns WITHIN the
        # selected 4 quarters (historical quarters outside the 4Q window are allowed to differ).
        selected_q_cols = [c for pe in required_quarters for c in q_cols_by_pe[pe]]
        if len({c.restated for c in selected_q_cols}) > 1:
            continue
        if len({c.accounting_basis for c in selected_q_cols}) > 1:
            continue

        # Helper to read a column group while rejecting conflicting duplicates
        def _unique_col_val(
            row_map: dict[int, float], col_list: Sequence[_PeriodCol]
        ) -> float | None:
            vals_found = [row_map[c.col_idx] for c in col_list if c.col_idx in row_map]
            if not vals_found:
                return None
            if any(abs(v - vals_found[0]) > 1e-4 for v in vals_found[1:]):
                return None
            return vals_found[0]

        def _has_dup_conflict(row_map: dict[int, float], col_list: Sequence[_PeriodCol]) -> bool:
            vals_found = [row_map[c.col_idx] for c in col_list if c.col_idx in row_map]
            return len(vals_found) > 1 and any(
                abs(v - vals_found[0]) > 1e-4 for v in vals_found[1:]
            )

        # Resolve ordinary earnings series for this band
        resolved_col_vals: dict[int, float] | None = None
        stated_ytd_for_anchor: float | None = None
        has_at1_bridge = False
        is_direct = False
        is_explicit_ordinary = False
        basis_note = ""

        if ordinary_direct_row is not None:
            lbl, ord_map = ordinary_direct_row
            # Must verify attribution arithmetic on all 4 required quarters!
            ok = True
            for pe in required_quarters:
                if _has_dup_conflict(ord_map, q_cols_by_pe[pe]):
                    ok = False
                    break
                c_idx = q_cols_by_pe[pe][0].col_idx
                if c_idx not in ord_map:
                    ok = False
                    break
                ov = ord_map[c_idx]
                tol = max(1.5, 0.005 * abs(ov))
                reconciled = False
                # Check against parent_incl_at1 -/+ coupons
                if (
                    parent_incl_at1_row is not None
                    and c_idx in parent_incl_at1_row
                    and coupon_rows
                    and all(c_idx in r_map for _, r_map in coupon_rows)
                ):
                    p_val = parent_incl_at1_row[c_idx]
                    c_sum = sum(r_map[c_idx] for _, r_map in coupon_rows)
                    if abs((p_val + c_sum) - ov) <= tol or abs((p_val - c_sum) - ov) <= tol:
                        reconciled = True
                        has_at1_bridge = True
                # Check against total_profit -/+ nci -/+ coupons
                if not reconciled and total_profit_row is not None and c_idx in total_profit_row:
                    tp = total_profit_row[c_idx]
                    nci_v = nci_row.get(c_idx, 0.0) if nci_row is not None else 0.0
                    c_sum = (
                        sum(r_map[c_idx] for _, r_map in coupon_rows)
                        if coupon_rows and all(c_idx in r_map for _, r_map in coupon_rows)
                        else 0.0
                    )
                    # Check both deduction-negative and component-positive conventions
                    if (
                        abs((tp + nci_v + c_sum) - ov) <= tol
                        or abs((tp - nci_v - c_sum) - ov) <= tol
                    ):
                        reconciled = True
                        if coupon_rows:
                            has_at1_bridge = True
                if not reconciled:
                    ok = False
                    break
            if ok:
                resolved_col_vals = ord_map
                is_direct = True
                is_explicit_ordinary = bool(_EXPLICIT_ORDINARY_LABEL_RE.match(lbl))
                basis_note = f"direct ordinary row '{lbl}'"

        elif stated_parent_row is not None:
            lbl, st_map = stated_parent_row
            ok = True
            computed_map: dict[int, float] = {}

            # Verify PPA and NCI waterfall on all 4 required quarters
            for pe in required_quarters:
                if _has_dup_conflict(st_map, q_cols_by_pe[pe]):
                    ok = False
                    break
                c_idx = q_cols_by_pe[pe][0].col_idx
                if c_idx not in st_map:
                    ok = False
                    break
                sv = st_map[c_idx]
                tol = max(1.5, 0.005 * abs(sv))

                # If pre-PPA and PPA exist, stated_parent must equal pre-PPA +/- PPA (+/- gw_imp)
                if parent_pre_ppa_row is not None and c_idx in parent_pre_ppa_row:
                    pre = parent_pre_ppa_row[c_idx]
                    ppa_v = ppa_row.get(c_idx, 0.0) if ppa_row is not None else 0.0
                    gw_v = gw_imp_row.get(c_idx, 0.0) if gw_imp_row is not None else 0.0
                    if not (
                        abs((pre + ppa_v + gw_v) - sv) <= tol
                        or abs((pre - ppa_v - gw_v) - sv) <= tol
                    ):
                        ok = False
                        break
                    # Also verify total_profit +/- nci == pre-PPA
                    if (
                        total_profit_row is not None
                        and c_idx in total_profit_row
                        and nci_row is not None
                    ):
                        tp = total_profit_row[c_idx]
                        nci_v = nci_row.get(c_idx, 0.0)
                        if not (abs((tp + nci_v) - pre) <= tol or abs((tp - nci_v) - pre) <= tol):
                            ok = False
                            break
                elif (
                    total_profit_row is not None
                    and c_idx in total_profit_row
                    and nci_row is not None
                ):
                    tp = total_profit_row[c_idx]
                    nci_v = nci_row.get(c_idx, 0.0)
                    if not (abs((tp + nci_v) - sv) <= tol or abs((tp - nci_v) - sv) <= tol):
                        ok = False
                        break

            if ok and coupon_rows:
                # Deduct AT1 / Cashes coupons ONCE from stated_parent (never using intervening APM!)
                # Determine sign convention from material coupon values (>1% of max magnitude),
                # allowing tiny true-up entries (e.g. +0.01 vs -100000) without losing sign.
                all_c_vals = [
                    v for _, r_map in coupon_rows for v in r_map.values() if abs(v) > 1e-6
                ]
                if not all_c_vals:
                    coupon_sign = 1.0
                else:
                    max_abs = max(abs(v) for v in all_c_vals)
                    material_vals = [v for v in all_c_vals if abs(v) >= 0.01 * max_abs]
                    if all(v < 0 for v in material_vals):
                        coupon_sign = 1.0  # negative deductions -> add them
                    elif all(v > 0 for v in material_vals):
                        coupon_sign = -1.0  # positive magnitudes -> subtract them
                    else:
                        ok = False
                        coupon_sign = 0.0

                if ok:
                    for c_idx, sv in st_map.items():
                        if all(c_idx in r_map for _, r_map in coupon_rows):
                            c_adj = sum(coupon_sign * r_map[c_idx] for _, r_map in coupon_rows)
                            computed_map[c_idx] = sv + c_adj
                    # Sanity check: if after_coupons_row exists and there was NO intervening APM,
                    # computed_map must agree with after_coupons_row on required quarters.
                    if after_coupons_row is not None and not intervening_apm:
                        for pe in required_quarters:
                            c_idx = q_cols_by_pe[pe][0].col_idx
                            if c_idx in after_coupons_row and c_idx in computed_map:
                                if abs(computed_map[c_idx] - after_coupons_row[c_idx]) > max(
                                    1.5, 0.005 * abs(computed_map[c_idx])
                                ):
                                    ok = False
                                    break
                    if ok:
                        resolved_col_vals = computed_map
                        has_at1_bridge = True
                        names = " + ".join(n for n, _ in coupon_rows)
                        basis_note = f"stated parent '{lbl}' less {names}"
            elif ok:
                resolved_col_vals = st_map
                basis_note = f"post-PPA parent '{lbl}'"

            if ok and target_end in ytd_cols_by_pe:
                stated_ytd_for_anchor = _unique_col_val(st_map, ytd_cols_by_pe[target_end])

        if resolved_col_vals is None:
            continue

        # Extract the 4 required quarters
        quarters: dict[str, float] = {}
        missing_or_dup = False
        for pe in required_quarters:
            if _has_dup_conflict(resolved_col_vals, q_cols_by_pe[pe]):
                missing_or_dup = True
                break
            v = _unique_col_val(resolved_col_vals, q_cols_by_pe[pe])
            if v is None:
                missing_or_dup = True
                break
            quarters[pe] = v
        if missing_or_dup:
            continue

        ytd_values: dict[str, float] = {}
        for pe, clist in ytd_cols_by_pe.items():
            if not _has_dup_conflict(resolved_col_vals, clist):
                v = _unique_col_val(resolved_col_vals, clist)
                if v is not None:
                    ytd_values[pe] = v

        fy_values: dict[int, float] = {}
        for yr, clist in fy_cols_by_year.items():
            if not _has_dup_conflict(resolved_col_vals, clist):
                v = _unique_col_val(resolved_col_vals, clist)
                if v is not None:
                    fy_values[yr] = v

        fy_check_quarters: dict[str, float] = {}
        for pe, clist in q_cols_by_pe.items():
            if not _has_dup_conflict(resolved_col_vals, clist):
                v = _unique_col_val(resolved_col_vals, clist)
                if v is not None:
                    fy_check_quarters[pe] = v

        if stated_ytd_for_anchor is None and target_end in ytd_values:
            stated_ytd_for_anchor = ytd_values[target_end]

        candidates.append(
            _IncomeCandidate(
                locator=locator,
                sheet_title=sheet_title,
                quarters=quarters,
                ytd_values=ytd_values,
                fy_values=fy_values,
                fy_check_quarters=fy_check_quarters,
                prior_ytd_values={k: v for k, v in ytd_values.items() if k != target_end},
                stated_ytd_for_anchor=stated_ytd_for_anchor,
                caption_unit=caption_unit,
                declared_currency=declared_ccy,
                has_at1_bridge=has_at1_bridge,
                is_direct_ordinary=is_direct,
                is_explicit_ordinary=is_explicit_ordinary,
                basis_note=basis_note,
                precision_hint=_estimate_precision(list(quarters.values())),
            )
        )

    return candidates, ytd_anchors


def _extract_rollforward_anchors(
    sections: Sequence[tuple[str, str, str]],
    target_end: str,
) -> list[_RollforwardAnchor]:
    """Extract equity rollforward anchors (e.g. closing equity, net profit, AT1 coupons, €... million)."""
    anchors: list[_RollforwardAnchor] = []
    for locator, title, markdown in sections:
        if not _EQUITY_SHEET_HINT_RE.search(_norm_text(title)):
            continue
        grid = _parse_markdown_grid(markdown)
        if not grid:
            continue
        # Rollforward sits before any multi-period header band
        bands = _find_header_bands(grid, is_instant_sheet=True)
        stop_r = bands[0][0] if bands else len(grid)
        if stop_r < 3:
            continue

        top_rows = grid[:stop_r]
        unit: int | None = None
        ccy = ""
        prose_unit: int | None = None
        net_profit: float | None = None
        closing_eq: float | None = None
        closing_pe = ""
        has_at1_coupons = False

        for row in top_rows:
            joined = " ".join(c for c in row if c.strip())
            if not joined:
                continue
            norm_j = _norm_text(joined)
            if unit is None:
                unit = unit_in_text(norm_j)
            if not ccy:
                ccy = _detect_currency(joined)
            m_prose = _PROSE_CCY_UNIT_RE.search(joined)
            if m_prose and prose_unit is None:
                prose_unit = unit_in_text(_norm_text(m_prose.group(0)))

            # Find single numeric value in this rollforward row
            nums = [v for c in row if (v := _parse_number(c)) is not None]
            if len(nums) != 1:
                continue
            val = nums[0]
            lbl = " ".join(c for c in row if c.strip() and _parse_number(c) is None).strip()
            cleaned, _ = _clean_label(lbl)

            if re.search(r"coupon.*at1|at1.*coupon|cashes", cleaned) and abs(val) > 0:
                has_at1_coupons = True
            elif re.match(r"^net\s+profit\s*(?:\(\s*loss\s*\))?\s+for\s+the\s+period$", cleaned):
                net_profit = val
            else:
                m_dt = _ROLLFWD_DATE_EQ_RE.search(_norm_text(lbl))
                if m_dt:
                    parsed = _date_to_quarter_end(
                        int(m_dt.group(3)),
                        _MONTH_MAP[m_dt.group(2).lower()],
                        int(m_dt.group(1)),
                    )
                    if parsed and parsed[0] == target_end:
                        closing_pe = parsed[0]
                        closing_eq = val

        eff_unit = prose_unit or unit
        if (
            closing_pe == target_end
            and eff_unit is not None
            and (net_profit is not None or closing_eq is not None)
        ):
            anchors.append(
                _RollforwardAnchor(
                    locator=locator,
                    period_end=target_end,
                    net_profit=net_profit,
                    closing_equity=closing_eq,
                    has_at1_coupons=has_at1_coupons,
                    unit=eff_unit,
                    currency=ccy,
                )
            )
    return anchors


def _extract_opening_equity(
    sections: Sequence[tuple[str, str, str]],
    *,
    opening_end: str,
    target_end: str,
    currency: str,
    rollforwards: Sequence[_RollforwardAnchor],
) -> dict[str, Any] | None:
    """Independently reconcile prior-year opening book value and TBV between equity panel and BS."""
    # 1. Extract BS reference rows for opening_end and target_end
    bs_refs: list[tuple[str, dict[str, dict[str, float]], int | None, str]] = []
    for locator, title, markdown in sections:
        nt = _norm_text(title)
        if not _BS_ONLY_SHEET_RE.search(nt):
            continue
        if _NON_GROUP_SCOPE_RE.search(nt) or _SEGMENT_SHEET_EXTRA_RE.search(nt):
            continue
        grid = _parse_markdown_grid(markdown)
        bands = _find_header_bands(grid, is_instant_sheet=True)
        for b_idx, (hr, bs_start, cols) in enumerate(bands):
            bs_end = bands[b_idx + 1][0] if b_idx + 1 < len(bands) else len(grid)
            col_by_pe: dict[str, list[int]] = {}
            for c in cols:
                col_by_pe.setdefault(c.period_end, []).append(c.col_idx)
            if opening_end not in col_by_pe:
                continue
            label_col = _detect_label_col(grid, bs_start, bs_end, min(c.col_idx for c in cols))
            cap_unit, decl_ccy = _detect_band_unit_and_currency(grid, hr, bs_start, bs_end, cols)

            by_pe: dict[str, dict[str, float]] = {}
            for r in range(bs_start, bs_end):
                row = grid[r]
                raw_lbl = row[label_col].strip() if label_col < len(row) else ""
                if not raw_lbl:
                    continue
                cleaned, _ = _clean_label(raw_lbl)
                if not cleaned or "liabilit" in cleaned:
                    continue
                role: str | None = None
                if _EQ_TOTAL_RE.match(cleaned) and "tangible" not in cleaned:
                    role = "group_equity"
                elif _NCI_RE.match(cleaned):
                    role = "nci"
                elif _EQ_COMBINED_INTANG_RE.match(cleaned):
                    role = "combined_intangibles"
                elif _EQ_GOODWILL_RE.match(cleaned):
                    role = "goodwill"
                elif _EQ_OTHER_INTANG_RE.match(cleaned) and "hfs" not in cleaned:
                    role = "other_intangible"
                if role is None:
                    continue
                for pe in (opening_end, target_end):
                    c_list = col_by_pe.get(pe, ())
                    vals = [
                        v
                        for ci in c_list
                        if ci < len(row) and (v := _parse_number(row[ci])) is not None
                    ]
                    if vals and all(abs(v - vals[0]) <= 1e-4 for v in vals[1:]):
                        by_pe.setdefault(pe, {}).setdefault(role, vals[0])
            if opening_end in by_pe and "group_equity" in by_pe[opening_end]:
                bs_refs.append((locator, by_pe, cap_unit, decl_ccy))

    if not bs_refs:
        return None

    # Resolve BS raw scale via rollforward closing_equity anchor (or explicit BS unit if no 1000x shift)
    bs_loc, bs_by_pe, bs_cap_unit, bs_ccy = bs_refs[0]
    bs_scale: float | None = None
    if bs_ccy and bs_ccy != currency:
        return None
    for rf in rollforwards:
        if rf.closing_equity is not None and target_end in bs_by_pe:
            bs_eq_t = bs_by_pe[target_end].get("group_equity")
            if bs_eq_t and abs(rf.closing_equity) > 0:
                ratio = bs_eq_t / rf.closing_equity
                if abs(ratio - 1.0) <= 0.005:
                    bs_scale = float(rf.unit)
                elif abs(ratio - 1000.0) <= 5.0:
                    bs_scale = float(rf.unit) / 1000.0
                elif abs(ratio - 0.001) <= 0.00001:
                    bs_scale = float(rf.unit) * 1000.0
                break
    if bs_scale is None:
        if bs_cap_unit is not None and bs_ccy == currency:
            bs_scale = float(bs_cap_unit)
        else:
            return None

    bs_open = bs_by_pe[opening_end]
    bs_eq = bs_open["group_equity"] * bs_scale
    bs_nci = bs_open.get("nci", 0.0) * bs_scale
    bs_gw = bs_open["goodwill"] * bs_scale if "goodwill" in bs_open else None
    bs_other = bs_open["other_intangible"] * bs_scale if "other_intangible" in bs_open else None
    bs_comb = (
        bs_open["combined_intangibles"] * bs_scale if "combined_intangibles" in bs_open else None
    )
    if bs_comb is not None:
        bs_intang = bs_comb
    elif bs_gw is not None or bs_other is not None:
        bs_intang = (bs_gw or 0.0) + (bs_other or 0.0)
    else:
        return None

    # 2. Extract equity panel for opening_end and reconcile against BS
    verified_openings: list[dict[str, Any]] = []
    for locator, title, markdown in sections:
        nt = _norm_text(title)
        if not _EQUITY_SHEET_HINT_RE.search(nt):
            continue
        if _NON_GROUP_SCOPE_RE.search(nt) or _SEGMENT_SHEET_EXTRA_RE.search(nt):
            continue
        grid = _parse_markdown_grid(markdown)
        bands = _find_header_bands(grid, is_instant_sheet=True)
        for b_idx, (hr, body_start, cols) in enumerate(bands):
            body_end = bands[b_idx + 1][0] if b_idx + 1 < len(bands) else len(grid)
            panel_col_by_pe: dict[str, list[int]] = {}
            for c in cols:
                panel_col_by_pe.setdefault(c.period_end, []).append(c.col_idx)
            if opening_end not in panel_col_by_pe:
                continue
            label_col = _detect_label_col(grid, body_start, body_end, min(c.col_idx for c in cols))
            cap_unit, decl_ccy = _detect_band_unit_and_currency(
                grid, hr, body_start, body_end, cols
            )
            if decl_ccy and decl_ccy != currency:
                continue

            panel_rows: dict[str, dict[str, float]] = {}
            dup_role = False
            for r in range(body_start, body_end):
                row = grid[r]
                raw_lbl = row[label_col].strip() if label_col < len(row) else ""
                if not raw_lbl:
                    continue
                cleaned, _ = _clean_label(raw_lbl)
                if not cleaned or _EQUITY_ROW_EXCLUDE_RE.search(cleaned):
                    continue
                role = None
                if _EQ_HFS_INTANG_RE.match(cleaned):
                    role = "hfs_intangible"
                elif _EQ_COMBINED_INTANG_RE.match(cleaned):
                    role = "combined_intangibles"
                elif _EQ_GOODWILL_RE.match(cleaned):
                    role = "goodwill"
                elif _EQ_OTHER_INTANG_RE.match(cleaned):
                    role = "other_intangible"
                elif _EQ_AT1_RE.match(cleaned):
                    role = "at1"
                elif _EQ_TBV_RE.match(cleaned):
                    role = "tbv"
                elif _EQ_TOTAL_RE.match(cleaned) and "tangible" not in cleaned:
                    role = "total_equity"
                if role is None:
                    continue
                vals_by_pe: dict[str, float] = {}
                for pe in (opening_end, target_end):
                    c_list = panel_col_by_pe.get(pe, ())
                    vals = [
                        v
                        for ci in c_list
                        if ci < len(row) and (v := _parse_number(row[ci])) is not None
                    ]
                    if vals and all(abs(v - vals[0]) <= 1e-4 for v in vals[1:]):
                        vals_by_pe[pe] = vals[0]
                if not vals_by_pe:
                    continue
                if role in panel_rows:
                    dup_role = True
                    break
                panel_rows[role] = vals_by_pe

            if dup_role or not {"total_equity", "at1", "tbv"}.issubset(panel_rows):
                continue
            if not any(
                k in panel_rows for k in ("combined_intangibles", "goodwill", "other_intangible")
            ):
                continue
            if any(opening_end not in panel_rows[k] for k in ("total_equity", "at1", "tbv")):
                continue

            # Resolve panel scale against BS opening group equity (exact 1x or 1000x ratio)
            raw_eq_open = panel_rows["total_equity"][opening_end]
            if raw_eq_open <= 0:
                continue
            p_scale: float | None = None
            for cand_scale in (
                (float(cap_unit), float(cap_unit) / 1000.0)
                if cap_unit
                else (bs_scale, bs_scale / 1000.0)
            ):
                if cand_scale > 0 and abs(raw_eq_open * cand_scale - bs_eq) <= max(
                    1_500_000.0, 0.005 * bs_eq
                ):
                    p_scale = cand_scale
                    break
            if p_scale is None:
                continue

            p_eq = raw_eq_open * p_scale
            p_at1 = abs(panel_rows["at1"][opening_end]) * p_scale
            p_tbv = panel_rows["tbv"][opening_end] * p_scale
            p_hfs = abs(panel_rows.get("hfs_intangible", {}).get(opening_end, 0.0)) * p_scale
            p_gw = (
                abs(panel_rows["goodwill"][opening_end]) * p_scale
                if "goodwill" in panel_rows and opening_end in panel_rows["goodwill"]
                else None
            )
            p_oth = (
                abs(panel_rows["other_intangible"][opening_end]) * p_scale
                if "other_intangible" in panel_rows
                and opening_end in panel_rows["other_intangible"]
                else None
            )
            p_comb = (
                abs(panel_rows["combined_intangibles"][opening_end]) * p_scale
                if "combined_intangibles" in panel_rows
                and opening_end in panel_rows["combined_intangibles"]
                else None
            )

            # Enforce complete intangibles coverage against BS
            if bs_gw is not None and bs_other is not None:
                if p_comb is None and (p_gw is None or p_oth is None):
                    continue
            core_intang = p_comb if p_comb is not None else ((p_gw or 0.0) + (p_oth or 0.0))
            if not (0.0 <= p_at1 < p_eq) or p_tbv <= 0 or p_hfs >= 0.05 * p_eq:
                continue

            # 1. Internal panel arithmetic
            tol = max(2_000_000.0, 0.005 * bs_eq)
            if abs((p_eq - p_at1 - core_intang - p_hfs) - p_tbv) > tol:
                continue
            # 2. Must not include NCI
            if bs_nci > 2_000_000.0 and abs(p_eq - (bs_eq + bs_nci)) < abs(p_eq - bs_eq):
                continue
            # 3. Reconcile intangibles against BS
            if abs(core_intang - bs_intang) > tol:
                continue

            book_value = round(bs_eq - p_at1, 2)
            tangible_book_value = round(book_value - bs_intang - p_hfs, 2)
            if book_value <= 0 or tangible_book_value <= 0:
                continue
            if abs(tangible_book_value - p_tbv) > tol:
                continue

            verified_openings.append(
                {
                    "book_value": book_value,
                    "tangible_book_value": tangible_book_value,
                    "period_end": opening_end,
                    "currency": currency,
                    "locator": locator,
                }
            )

    if len(verified_openings) == 1:
        return verified_openings[0]
    if len(verified_openings) > 1:
        # Accept only if all agree
        first = verified_openings[0]
        if all(
            abs(o["book_value"] - first["book_value"]) <= 1e-2
            and abs(o["tangible_book_value"] - first["tangible_book_value"]) <= 1e-2
            for o in verified_openings[1:]
        ):
            return first
    return None


def _prove_zero_at1_from_balance_sheet(
    sections: Sequence[tuple[str, str, str]],
    *,
    required_quarters: Sequence[str],
    rollforwards: Sequence[_RollforwardAnchor],
) -> bool:
    """Prove zero AT1/hybrid equity in scope via a consolidated Balance Sheet equity tieout."""
    if any(rf.has_at1_coupons for rf in rollforwards):
        return False

    req_set = set(required_quarters)
    window_start = required_quarters[0]
    window_end = required_quarters[-1]

    # First, fail closed if any group equity or balance sheet section reports non-zero AT1/hybrid equity.
    for _locator, title, markdown in sections:
        nt = _norm_text(title)
        if not (_BS_ONLY_SHEET_RE.search(nt) or _EQUITY_SHEET_HINT_RE.search(nt)):
            continue
        if _NON_GROUP_SCOPE_RE.search(nt) or _SEGMENT_SHEET_EXTRA_RE.search(nt):
            continue
        grid = _parse_markdown_grid(markdown)
        bands = _find_header_bands(grid, is_instant_sheet=True)
        for b_idx, (_hr, body_start, cols) in enumerate(bands):
            body_end = bands[b_idx + 1][0] if b_idx + 1 < len(bands) else len(grid)
            in_scope_cols = [c.col_idx for c in cols if c.period_end in req_set]
            if not in_scope_cols:
                continue
            label_col = _detect_label_col(grid, body_start, body_end, min(c.col_idx for c in cols))
            for r in range(body_start, body_end):
                row = grid[r]
                raw_lbl = row[label_col].strip() if label_col < len(row) else ""
                if not raw_lbl:
                    continue
                cleaned, _ = _clean_label(raw_lbl)
                if _EQ_AT1_RE.match(cleaned) or _BS_AT1_OR_NON_COMMON_EQ_RE.search(cleaned):
                    for ci in in_scope_cols:
                        if ci < len(row):
                            v = _parse_number(row[ci])
                            if v is not None and abs(v) > 1e-6:
                                return False

    # Next, require a Consolidated Balance Sheet equity breakdown where common-equity-only components
    # reconcile exactly to Group net equity / Shareholders' equity across window_start..window_end.
    for _locator, title, markdown in sections:
        nt = _norm_text(title)
        if not _BS_ONLY_SHEET_RE.search(nt):
            continue
        if _NON_GROUP_SCOPE_RE.search(nt) or _SEGMENT_SHEET_EXTRA_RE.search(nt):
            continue
        grid = _parse_markdown_grid(markdown)
        if len(grid) < 4:
            continue
        title_rows = [
            " ".join(_norm_text(c) for c in row if c.strip())
            for row in grid[:6]
            if any(c.strip() for c in row)
        ]
        if any(_NON_GROUP_SCOPE_RE.search(tr) for tr in title_rows):
            continue
        if not any(re.search(r"\b(?:group|consolidated)\b", tr) for tr in title_rows):
            continue

        bands = _find_header_bands(grid, is_instant_sheet=True)
        for b_idx, (_hr, body_start, cols) in enumerate(bands):
            body_end = bands[b_idx + 1][0] if b_idx + 1 < len(bands) else len(grid)
            col_by_pe: dict[str, list[int]] = {}
            for c in cols:
                col_by_pe.setdefault(c.period_end, []).append(c.col_idx)
            if window_start not in col_by_pe or window_end not in col_by_pe:
                continue
            check_dates = [pe for pe in required_quarters if pe in col_by_pe]
            label_col = _detect_label_col(grid, body_start, body_end, min(c.col_idx for c in cols))

            def _read_row_pe(row: Sequence[str]) -> dict[str, float] | None:
                out: dict[str, float] = {}
                for pe in check_dates:
                    vals = [
                        v
                        for ci in col_by_pe[pe]
                        if ci < len(row) and (v := _parse_number(row[ci])) is not None
                    ]
                    if len(vals) > 1 and any(abs(v - vals[0]) > 1e-4 for v in vals[1:]):
                        return None
                    if vals:
                        out[pe] = vals[0]
                return out

            for r in range(body_start, body_end):
                row = grid[r]
                raw_lbl = row[label_col].strip() if label_col < len(row) else ""
                if not raw_lbl:
                    continue
                cleaned, _ = _clean_label(raw_lbl)
                if not (
                    _EQ_TOTAL_RE.match(cleaned)
                    and "tangible" not in cleaned
                    and "liabilit" not in cleaned
                ):
                    continue
                total_vals = _read_row_pe(row)
                if total_vals is None or not all(
                    pe in total_vals and total_vals[pe] > 0 for pe in check_dates
                ):
                    continue

                # Scan component rows immediately under total group equity
                components: list[dict[str, float]] = []
                has_capital = False
                has_reserves = False
                has_profit = False
                block_clean = True
                for sub_r in range(r + 1, body_end):
                    sub_row = grid[sub_r]
                    sub_raw = sub_row[label_col].strip() if label_col < len(sub_row) else ""
                    if not sub_raw:
                        continue
                    sub_clean, _ = _clean_label(sub_raw)
                    if (
                        _NCI_RE.match(sub_clean)
                        or "total liabilities" in sub_clean
                        or "total equity" in sub_clean
                        or _SECTION_BREAK_RE.search(sub_clean)
                    ):
                        break
                    sub_vals = _read_row_pe(sub_row)
                    if sub_vals is None:
                        block_clean = False
                        break
                    if _BS_AT1_OR_NON_COMMON_EQ_RE.search(sub_clean) or _EQ_AT1_RE.match(sub_clean):
                        if any(abs(v) > 1e-6 for v in sub_vals.values()):
                            block_clean = False
                            break
                        continue
                    if not sub_vals:
                        continue
                    if _BS_COMMON_EQ_COMPONENT_RE.match(sub_clean):
                        components.append(sub_vals)
                        if _BS_EQ_CAPITAL_RE.match(sub_clean):
                            has_capital = True
                        elif _BS_EQ_RESERVES_RE.match(sub_clean):
                            has_reserves = True
                        elif _BS_EQ_PROFIT_RE.match(sub_clean):
                            has_profit = True
                    else:
                        block_clean = False
                        break

                if not (block_clean and has_capital and has_reserves and has_profit):
                    continue
                if all(
                    abs(sum(comp.get(pe, 0.0) for comp in components) - total_vals[pe])
                    <= max(1.5, 0.002 * abs(total_vals[pe]))
                    for pe in check_dates
                ):
                    return True

    return False


def _resolve_workbook_candidate(
    doc_id: str,
    sections: Sequence[tuple[str, str, str]],
    *,
    end: str,
    year: int,
    quarter: int,
    currency: str,
) -> dict[str, Any] | None:
    required_quarters = _consecutive_four_quarters(year, quarter)
    ytd_qs = _ytd_quarters(year, quarter)

    all_candidates: list[_IncomeCandidate] = []
    ytd_anchors: list[_YtdAnchor] = []
    for locator, title, markdown in sections:
        cands, anchors = _extract_income_candidates_from_sheet(
            locator,
            title,
            markdown,
            required_quarters=required_quarters,
            target_end=end,
        )
        all_candidates.extend(cands)
        ytd_anchors.extend(anchors)

    if not all_candidates:
        return None

    rollforwards = _extract_rollforward_anchors(sections, end)
    zero_at1_proven = _prove_zero_at1_from_balance_sheet(
        sections,
        required_quarters=required_quarters,
        rollforwards=rollforwards,
    )
    workbook_ccys = {
        c
        for c in (
            *(cand.declared_currency for cand in all_candidates),
            *(a.currency for a in ytd_anchors),
            *(rf.currency for rf in rollforwards),
        )
        if c
    }
    if currency not in workbook_ccys:
        return None
    if len(workbook_ccys) > 1 and any(
        cand.declared_currency and cand.declared_currency != currency for cand in all_candidates
    ):
        all_candidates = [
            c for c in all_candidates if not c.declared_currency or c.declared_currency == currency
        ]
        if not all_candidates:
            return None

    validated: list[tuple[int, float, _IncomeCandidate, float, str]] = []
    for cand in all_candidates:
        if cand.declared_currency and cand.declared_currency != currency:
            continue

        # 1. Require explicit ordinary attribution, an AT1/coupon bridge, or proven zero AT1
        # via a consolidated Balance Sheet equity tieout.
        if any(rf.has_at1_coupons for rf in rollforwards) and not (
            cand.has_at1_bridge or cand.is_explicit_ordinary
        ):
            continue
        if not (cand.has_at1_bridge or cand.is_explicit_ordinary or zero_at1_proven):
            continue

        # 2. Same-sheet YTD validation
        ytd_sum = sum(cand.quarters[q] for q in ytd_qs)
        if quarter >= 2 and end in cand.ytd_values:
            ytd_printed = cand.ytd_values[end]
            ytd_tol = max(1.5 * cand.precision_hint * len(ytd_qs), 0.002 * abs(ytd_printed))
            if abs(ytd_sum - ytd_printed) > ytd_tol:
                continue

        # 3. Same-sheet prior-FY validation (when FY column and its constituents exist)
        prior_year = year - 1
        fy_ok = True
        if prior_year in cand.fy_values:
            fy_val = cand.fy_values[prior_year]
            fy_tol = max(2.0 * cand.precision_hint, 0.002 * abs(fy_val))
            prior_qs = [_quarter_end_iso(prior_year, q) for q in (1, 2, 3, 4)]
            if all(q in cand.fy_check_quarters for q in prior_qs):
                if abs(sum(cand.fy_check_quarters[q] for q in prior_qs) - fy_val) > fy_tol:
                    fy_ok = False
            elif (
                _quarter_end_iso(prior_year, 3) in cand.prior_ytd_values
                and _quarter_end_iso(prior_year, 4) in cand.fy_check_quarters
            ):
                comb = (
                    cand.prior_ytd_values[_quarter_end_iso(prior_year, 3)]
                    + cand.fy_check_quarters[_quarter_end_iso(prior_year, 4)]
                )
                if abs(comb - fy_val) > fy_tol:
                    fy_ok = False
        if not fy_ok:
            continue

        # 4. Resolve raw scale & cross-check against sibling YTD and rollforward anchors
        scale: float | None = None
        scale_proven_by = ""
        scale_conflict = False

        # 4a. Check rollforward net profit anchor (proves 1x or 1000x Excel display divisor!)
        if cand.stated_ytd_for_anchor is not None and abs(cand.stated_ytd_for_anchor) > 1e-6:
            for rf in rollforwards:
                if rf.currency and rf.currency != currency:
                    continue
                if rf.net_profit is None or abs(rf.net_profit) <= 1e-6:
                    continue
                ratio = cand.stated_ytd_for_anchor / rf.net_profit
                if abs(ratio - 1.0) <= 0.005:
                    scale = float(rf.unit)
                    scale_proven_by = f"rollforward {rf.locator} (1x)"
                elif abs(ratio - 1000.0) <= 5.0:
                    scale = float(rf.unit) / 1000.0
                    scale_proven_by = f"rollforward {rf.locator} (1000x raw-thousands)"
                else:
                    scale_conflict = True
                break

        if scale_conflict:
            continue

        # 4b. Check sibling YTD anchors (other sheets in the same workbook)
        sibling_anchors = [
            a
            for a in ytd_anchors
            if a.locator != cand.locator
            and (not a.currency or a.currency == currency)
            and a.period_end == end
        ]
        if quarter >= 2 and sibling_anchors:
            for anc in sibling_anchors:
                # Compare against ytd_sum (or stated_ytd_for_anchor when anchor is pre-coupon stated)
                ref_val = (
                    cand.stated_ytd_for_anchor
                    if (anc.is_stated_before_coupons and cand.stated_ytd_for_anchor is not None)
                    else ytd_sum
                )
                if ref_val is None or abs(anc.value) <= 1e-6:
                    continue
                ratio = ref_val / anc.value
                # Printed rounding tolerance (e.g. 0.1m on a 1,500.0m YTD figure)
                if abs(ratio - 1.0) <= 0.005 or abs(ref_val - anc.value) <= max(
                    1.5 * cand.precision_hint, 0.5
                ):
                    if anc.unit is not None:
                        if scale is not None and abs(scale - float(anc.unit)) > 1e-2:
                            scale_conflict = True
                            break
                        scale = float(anc.unit)
                        scale_proven_by = f"sibling YTD {anc.locator}"
                elif (
                    anc.unit is not None
                    and cand.caption_unit is not None
                    and anc.unit != cand.caption_unit
                ):
                    # Different unit scale on sibling (e.g. €bn summary vs €m waterfall):
                    # compare in base units within the coarser anchor's printed rounding precision.
                    cand_base_ytd = ref_val * float(scale or cand.caption_unit)
                    anc_base_ytd = anc.value * float(anc.unit)
                    coarse_prec = _estimate_precision([anc.value]) * float(anc.unit)
                    if abs(cand_base_ytd - anc_base_ytd) > max(
                        0.6 * coarse_prec, 0.005 * abs(cand_base_ytd)
                    ):
                        scale_conflict = True
                        break
                elif abs(ratio - 1000.0) <= 5.0 and anc.unit is not None:
                    derived = float(anc.unit) / 1000.0
                    if scale is not None and abs(scale - derived) > 1e-2:
                        scale_conflict = True
                        break
                    scale = derived
                    scale_proven_by = f"sibling YTD {anc.locator} (1000x)"
                else:
                    scale_conflict = True
                    break

        if scale_conflict:
            continue

        # 4c. Fall back to candidate's own explicit caption unit + currency
        if scale is None:
            if cand.caption_unit is not None and cand.declared_currency == currency:
                scale = float(cand.caption_unit)
                scale_proven_by = "sheet caption"
            else:
                continue

        # Score: prefer full AT1 bridge, higher precision (smaller unit), same-sheet YTD/FY checks
        score = 0
        if cand.has_at1_bridge:
            score += 20
        if cand.is_direct_ordinary:
            score += 5
        if end in cand.ytd_values or sibling_anchors:
            score += 10
        if prior_year in cand.fy_values:
            score += 5
        if scale <= 1_000_000.0:
            score += 10  # prefer €m/£m/€000 over rounded €bn/£bn

        total_base = round(sum(cand.quarters.values()) * scale, 2)
        validated.append((score, total_base, cand, scale, scale_proven_by))

    if not validated:
        return None

    # Sort by score descending; fail closed if top-tier candidates materially conflict
    validated.sort(key=lambda item: item[0], reverse=True)
    top_score = validated[0][0]
    top_tier = [item for item in validated if item[0] == top_score]
    if len(top_tier) > 1:
        vals = [item[1] for item in top_tier]
        if max(vals) - min(vals) > max(2_000_000.0, 0.005 * abs(vals[0])):
            return None

    _, total_base, winner, scale, scale_note = validated[0]
    q_list = ", ".join(f"{pe}={winner.quarters[pe]:g}" for pe in required_quarters)
    detail = (
        f"Group ordinary 4Q sum ({required_quarters[0]}..{required_quarters[-1]}) "
        f"via {winner.basis_note} [{q_list}] * {scale:g} ({scale_note})"
    )

    result: dict[str, Any] = {
        "value": total_base,
        "period_end": end,
        "currency": currency,
        "detail": detail,
        "document_id": doc_id,
        "locator": winner.locator,
    }

    opening = _extract_opening_equity(
        sections,
        opening_end=_quarter_end_iso(year - 1, quarter),
        target_end=end,
        currency=currency,
        rollforwards=rollforwards,
    )
    if opening is not None:
        result["opening"] = opening

    return result


def workbook_income(
    store: FilingsStore,
    source_key: str,
    end: str,
    currency: str,
) -> dict[str, Any] | None:
    """Extract validated 4-quarter group ordinary income ending at `end` from stored workbooks."""
    parsed_end = _parse_quarter_end(end)
    ccy = currency.strip().upper()
    if parsed_end is None or not ccy:
        return None
    year, quarter = parsed_end
    today = date.today().isoformat()
    if end > today:
        return None

    docs = store.conn.execute(WORKBOOKS, (source_key,)).fetchall()
    buckets: dict[str, list[Any]] = {}
    for doc in docs:
        if not doc["revision"]:
            continue
        filed = str(doc["filing_date"] or "")
        if filed and filed != "undated":
            if not (end <= filed <= today):
                continue
        fp_end = _fiscal_period_end(doc["fiscal_period"])
        if fp_end is not None and fp_end < end:
            continue
        bucket_key = fp_end or end
        buckets.setdefault(bucket_key, []).append(doc)

    for bucket_key in sorted(buckets, reverse=True):
        resolved_bucket: list[tuple[bool, str, str, dict[str, Any]]] = []
        for doc in buckets[bucket_key]:
            doc_id = str(doc["document_id"])
            sections = [
                (s.locator, s.title, s.markdown)
                for s in store.get_sections(doc_id)
                if not s.ocr_used and s.locator.startswith("section:sheet-") and s.markdown
            ]
            if not sections:
                continue

            resolved = _resolve_workbook_candidate(
                doc_id,
                sections,
                end=end,
                year=year,
                quarter=quarter,
                currency=ccy,
            )
            if resolved is not None:
                filed = str(doc["filing_date"] or "")
                is_dated = bool(filed and filed != "undated")
                resolved_bucket.append((is_dated, filed if is_dated else "", doc_id, resolved))

        if not resolved_bucket:
            continue
        if len(resolved_bucket) > 1:
            vals = [item[3]["value"] for item in resolved_bucket]
            if max(vals) - min(vals) > max(2_000_000.0, 0.005 * abs(vals[0])):
                return None
            # Prefer dated workbooks (latest filing_date) over undated when values agree.
            resolved_bucket.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
            winner = dict(resolved_bucket[0][3])
            openings = [item[3]["opening"] for item in resolved_bucket if "opening" in item[3]]
            if len(openings) > 1:
                first_open = openings[0]
                if any(
                    abs(o["book_value"] - first_open["book_value"]) > 1e-2
                    or abs(o["tangible_book_value"] - first_open["tangible_book_value"]) > 1e-2
                    for o in openings[1:]
                ):
                    winner.pop("opening", None)
            return winner
        return resolved_bucket[0][3]

    return None


__all__ = ["WORKBOOKS", "workbook_income"]
