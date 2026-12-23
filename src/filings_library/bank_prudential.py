"""Reconcile prudential capital scope (regulatory vs pro forma vs N/A) and tier-validated MDA."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from filings_library.bank_prudential_tables import (
    NON_GROUP_SCOPE,
    CapitalRequirementsTable,
    ConsolidatedRequirements,
    OwnFundsSnapshot,
    has_sub_consolidated_marker,
    is_group_km1_header,
    is_subsidiary_document,
    parse_capital_requirements_table,
    parse_dated_three_tier_requirements,
    parse_own_funds_table,
    parse_pipe_km1_table,
)
from filings_library.store import FilingsStore

# Exact SQL for documents inspected by `prudential_inputs` (also used for snapshot invalidation).
PRUDENTIAL_REPORTS = """SELECT d.document_id, d.form_family, d.form_type, d.fiscal_period, d.filing_date,
    d.period_end, d.title,
    (SELECT MAX(s.id) FROM sections s WHERE s.document_id = d.document_id) AS revision
    FROM documents d
    WHERE d.source_key = ?
      AND (
        d.fiscal_period GLOB '????Q[1234]'
        OR d.fiscal_period GLOB '????FY'
        OR (d.form_family = 'interim_report' AND (d.fiscal_period IS NULL OR d.fiscal_period = ''))
      )
      AND (
        (d.form_family IN ('results_release', 'presentation', 'interim_report')
            AND d.source_mime = 'application/pdf')
        OR (d.form_family = 'current_report'
            AND d.source_mime IN (
                'application/pdf',
                'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
            AND (lower(d.title) LIKE '%pillar%' OR lower(d.title) LIKE '%prudential%'))
        OR (d.adapter = 'sec_edgar' AND d.form_type IN ('6-K', '20-F', '10-Q', '10-K')
            AND d.source_bytes >= 100000)
      )
    ORDER BY d.fiscal_period DESC, d.filing_date DESC, d.document_id
    LIMIT 48"""

_MONTHS = {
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

_NOT_APPLICABLE = re.compile(
    r"\bthe\s+(?:company|group|holding company)\s+is\s+not\s+subject\s+to\s+"
    r"(?:specific\s+|externally\s+imposed\s+)?(?:regulatory\s+)?capital\s+requirements\b",
    re.IGNORECASE,
)
_SREP_THREE_TIER = re.compile(
    r"\bsrep\s*(?:\([^)]+\)\s*)?for\s+(?:(?P<month>[a-z]+)\s+)?(?P<year>20\d{2})\s*"
    r"\(\s*cet1\s+(?P<cet1>\d{1,2}\.\d{1,3})%\s*,\s*(?:t1|tier\s*1)\s+(?P<t1>\d{1,2}\.\d{1,3})%"
    r"\s*(?:,|and)\s*total(?:\s+capital)?\s+(?P<tc>\d{1,2}\.\d{1,3})%\s*\)",
    re.IGNORECASE,
)
_MDA_TRIGGER_DATED = re.compile(
    r"(?:\b(?P<year1>20\d{2})\s+mda\s+trigger\s+(?:of|at)\s+(?P<req1>\d{1,2}\.\d{1,3})%"
    r"|\bmda\s+trigger\s+(?:for\s+)?(?P<year2>20\d{2})\s+(?:of|at)\s+(?P<req2>\d{1,2}\.\d{1,3})%)",
    re.IGNORECASE,
)
_P2R_PROSE = re.compile(r"\bp2r\s+(?:at|of)\s+(?P<p2r>\d{1,2}\.\d{1,3})%", re.IGNORECASE)
_ACTUAL_CET1_PROSE = re.compile(
    r"\bcet1\s+ratio\s+(?:of\s+)?(?P<cet1>\d{1,2}\.\d{1,3})%",
    re.IGNORECASE,
)
_TARGET_PREFIX = re.compile(
    r"\b(?:target|minimum|floor|requirement|excess\s+capital\s+distribution|above|below|pro[- ]?forma)\b|[><]",
    re.IGNORECASE,
)
_KM1_HEADER = re.compile(
    r"(?:\b(?:(?:eu|uk)\s+)?km1\s*[-–—]\s*key\s+metrics\b"
    r"|\bkey\s+metrics\s+template\s*\(\s*(?:eu|uk)\s+km1\b)",
    re.IGNORECASE,
)
_KM1_Q_COL = re.compile(r"\bQ([1-4])\s+(\d{2})(?:\s+(\d+))?(?=\s|$)")
_KM1_DATE_COL = re.compile(r"\b(\d{2})[./](\d{2})[./](20\d{2}|\d{2})\b")
_KM1_MON_DAY_COL = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2}),")
_KM1_MON_FULL_COL = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(20\d{2})\b")
_KM1_YEAR_COL = re.compile(r"\b(20\d{2})\b")
_NUM_TOKEN = re.compile(r"(?<!\w)(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?")
_PCT_TOKEN = re.compile(r"\b(\d{1,2}\.\d{1,3})\s*%")
_PLAIN_PCT_TOKEN = re.compile(r"(?<!\w)(\d{1,2}\.\d{1,3})(?!\w)")
_AMT_TOKEN = re.compile(r"\b(\d{1,3}(?:,\d{3})+|\d+)(?!\s*%|\.\d)")
_FOOTNOTE_PF_CET1 = re.compile(
    r"\bincluding\s+(?:the\s+)?(?:quarterly|q[1-4]|interim)\s+(?:profits?|results|earnings)"
    r"[^.]{0,500}?\bcet\s*1\s+ratio\b[^.]{0,80}?\b(\d{1,2}\.\d{1,2})\s*%",
    re.IGNORECASE,
)
_REGULATORY_FOOTNOTE = re.compile(
    r"\b(?:permission\s+received\s+from\s+ecb|ecb\s+(?:permission|approval)|"
    r"decision\s+ecb/2015/656|art(?:icle)?\.?\s*26\(2\)|"
    r"not\s+incorporating|excluding\s+(?:unaudited|unapproved|third\s+quarter|q[1-4]|interim))\b",
    re.IGNORECASE,
)
_PRO_FORMA_FOOTNOTE = re.compile(
    r"\b(?:pro[- ]?forma|unaudited|unapproved)\b",
    re.IGNORECASE,
)
_INCL_PROFIT_FOOTNOTE = re.compile(
    r"\bincluding\s+(?:\d+%\s+of\s+(?:the\s+)?)?(?:accumulated\s+positive\s+)?"
    r"(?:profit|net\s+income|earnings)\b",
    re.IGNORECASE,
)


def _norm_text(text: str) -> str:
    return (
        text.replace("\u0399", "I")
        .replace("\u03b9", "i")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\xa0", " ")
    )


def _expected_fiscal_periods(target_end: str) -> set[str]:
    try:
        when = date.fromisoformat(target_end)
    except ValueError:
        return set()
    year = when.year
    if (when.month, when.day) == (3, 31):
        return {f"{year}Q1"}
    if (when.month, when.day) == (6, 30):
        return {f"{year}Q2"}
    if (when.month, when.day) == (9, 30):
        return {f"{year}Q3"}
    if (when.month, when.day) == (12, 31):
        return {f"{year}Q4", f"{year}FY"}
    return set()


def _quarter_of(target_end: str) -> tuple[int, int] | None:
    try:
        when = date.fromisoformat(target_end)
    except ValueError:
        return None
    mapping = {(3, 31): 1, (6, 30): 2, (9, 30): 3, (12, 31): 4}
    q = mapping.get((when.month, when.day))
    return (when.year, q) if q is not None else None


def _page_confirms_date(text: str, target_end: str) -> bool:
    when = date.fromisoformat(target_end)
    low = _norm_text(text).lower()
    month_full = when.strftime("%B").lower()
    month_abbr = when.strftime("%b").lower()
    day = when.day
    year = when.year
    yy = f"{year % 100:02d}"
    patterns = (
        f"{month_full} {day}, {year}",
        f"{month_abbr} {day}, {year}",
        f"{day} {month_full} {year}",
        f"{day:02d} {month_full} {year}",
        f"{day:02d}.{when.month:02d}.{year}",
        f"{day:02d}.{when.month:02d}.{yy}",
        f"{day:02d} {when.month:02d} {year}",
        f"{when.month:02d}/{day:02d}/{year}",
        f"{day:02d}/{when.month:02d}/{year}",
        f"{day} {month_abbr}. {yy}",
        f"{day} {month_abbr} {yy}",
        f"{day} {month_abbr}. {year}",
        f"{day} {month_abbr} {year}",
        target_end,
    )
    return any(p in low for p in patterns)


def _detect_currency_scale(text: str) -> tuple[str, float] | None:
    low = _norm_text(text).lower()
    if re.search(
        r"(?:€\s*m(?:io|illion|ln)?\.?(?![a-z])|eur\s*m(?:io|illion|ln)?\b|"
        r"millions?\s+(?:of\s+)?(?:eur|euro)\b|in\s+(?:eur|€)\s*m(?:io|illion|\.)?)",
        low,
    ):
        return ("EUR", 1_000_000.0)
    if re.search(
        r"(?:£\s*m(?:io|illion|ln)?\.?(?![a-z])|gbp\s*m(?:io|illion|ln)?\b|"
        r"millions?\s+(?:of\s+)?(?:gbp|pounds?)\b)",
        low,
    ):
        return ("GBP", 1_000_000.0)
    if re.search(
        r"(?:\$\s*m(?:io|illion|ln)?\.?(?![a-z])|usd\s*m(?:io|illion|ln)?\b|"
        r"millions?\s+(?:of\s+)?(?:usd|dollars?)\b)",
        low,
    ):
        return ("USD", 1_000_000.0)
    if re.search(r"(?:€\s*ths|eur\s*thousand|thousands?\s+(?:of\s+)?(?:eur|euro)\b)", low):
        return ("EUR", 1_000.0)
    return None


@dataclass(frozen=True)
class _Km1Column:
    scope: str  # "regulatory" | "pro_forma" | "reported"
    footnote_num: str | None
    footnote_text: str
    cet1_capital: float
    tier1_capital: float | None
    total_capital: float | None
    rwa: float
    cet1_ratio_pct: float
    tier1_ratio_pct: float | None
    total_capital_ratio_pct: float | None
    p2r_pct: float | None
    p2r_cet1_pct: float | None
    p2r_t1_pct: float | None
    total_srep_pct: float | None
    cbr_pct: float | None
    overall_capital_req_pct: float | None
    cet1_avail_after_srep_pct: float | None
    p2r_at1_pct: float | None = None
    p2r_t2_pct: float | None = None
    footnote_pro_forma_cet1_pct: float | None = None


@dataclass(frozen=True)
class _Km1Result:
    document_id: str
    locator: str
    currency: str
    regulatory: _Km1Column | None
    pro_forma: _Km1Column | None


@dataclass(frozen=True)
class _SolvencyBlock:
    document_id: str
    locator: str
    currency: str
    basis: str  # "phased_in" | "fully_implemented"
    scope: str  # "regulatory" | "pro_forma" | "reported"
    estimated: bool
    cet1_capital: float
    tier1_capital: float
    total_capital: float
    rwa: float
    cet1_ratio_pct: float
    tier1_ratio_pct: float
    total_capital_ratio_pct: float


@dataclass(frozen=True)
class _MdaCandidate:
    document_id: str
    locator: str
    period_end: str
    ratio_pct: float
    requirement_pct: float
    headroom_bps: int
    at1_gap_bps: int
    basis: str
    method: str  # "calculated" | "reported"
    verification_status: str  # "verified" | "unverified"
    detail: str


def _parse_footnotes(lines: list[str]) -> dict[str, str]:
    notes: dict[str, str] = {}
    current: str | None = None
    for raw in lines:
        line = _norm_text(raw).strip()
        if not line:
            continue
        m = re.match(r"^(\d{1,2})\.\s+(.+)$", line)
        if m:
            current = m.group(1)
            notes[current] = m.group(2).strip()
        elif current is not None and not re.match(r"^\d{1,3}$", line):
            notes[current] = f"{notes[current]} {line}".strip()
    return notes


def _parse_km1_page(
    doc_id: str,
    locator: str,
    title: str,
    markdown: str,
    target_end: str,
    expected_currency: str,
    *,
    company_name: str = "",
    form_family: str = "",
    cover_text: str = "",
) -> _Km1Result | None:
    norm = _norm_text(markdown)
    if not _KM1_HEADER.search(norm):
        return None
    header_snippet = norm[:900]
    if NON_GROUP_SCOPE.search(header_snippet) or is_subsidiary_document(
        header_snippet, company_name, ""
    ):
        return None
    if not is_group_km1_header(title, header_snippet, company_name, form_family, cover_text):
        return None
    if not _page_confirms_date(norm, target_end):
        return None

    ccy_scale = _detect_currency_scale(norm[:1500])
    if ccy_scale is None:
        return None
    currency, scale = ccy_scale
    if expected_currency and currency != expected_currency.upper():
        return None

    yq = _quarter_of(target_end)
    if yq is None:
        return None
    target_year, target_q = yq
    target_yy = f"{target_year % 100:02d}"
    when = date.fromisoformat(target_end)

    lines = norm.splitlines()
    col_specs: list[tuple[bool, str | None]] = []
    footnotes: dict[str, str] = {}
    row_map: dict[str, list[float] | None] = {}

    pipe_parsed = parse_pipe_km1_table(lines, target_end)
    if pipe_parsed is not None:
        col_specs, footnotes, raw_rows = pipe_parsed
        row_map = {k: v for k, v in raw_rows.items()}
    else:
        col_line_idx = -1
        for idx, line in enumerate(lines):
            q_matches = list(_KM1_Q_COL.finditer(line))
            if len(q_matches) >= 2:
                col_line_idx = idx
                col_specs = [
                    (
                        int(m.group(1)) == target_q and m.group(2) == target_yy,
                        m.group(3),
                    )
                    for m in q_matches
                ]
                break
            d_matches = list(_KM1_DATE_COL.finditer(line))
            if len(d_matches) >= 2:
                col_line_idx = idx
                specs: list[tuple[bool, str | None]] = []
                for m in d_matches:
                    dd, mm, yr = int(m.group(1)), int(m.group(2)), int(m.group(3))
                    if yr < 100:
                        yr += 2000
                    specs.append(((yr, mm, dd) == (when.year, when.month, when.day), None))
                col_specs = specs
                break
            mf_matches = list(_KM1_MON_FULL_COL.finditer(line))
            if len(mf_matches) >= 2:
                specs_mf: list[tuple[bool, str | None]] = []
                for m in mf_matches:
                    mon = _MONTHS.get(m.group(1).lower())
                    if mon is None:
                        continue
                    specs_mf.append(
                        (
                            (int(m.group(3)), mon, int(m.group(2)))
                            == (when.year, when.month, when.day),
                            None,
                        )
                    )
                if len(specs_mf) >= 2:
                    col_line_idx = idx
                    col_specs = specs_mf
                    break
            md_matches = list(_KM1_MON_DAY_COL.finditer(line))
            if len(md_matches) >= 2 and idx + 1 < len(lines):
                yr_matches = list(_KM1_YEAR_COL.finditer(lines[idx + 1]))
                if len(yr_matches) == len(md_matches):
                    specs_2l: list[tuple[bool, str | None]] = []
                    for m_md, m_yr in zip(md_matches, yr_matches, strict=True):
                        mon = _MONTHS.get(m_md.group(1).lower())
                        if mon is None:
                            continue
                        specs_2l.append(
                            (
                                (int(m_yr.group(1)), mon, int(m_md.group(2)))
                                == (when.year, when.month, when.day),
                                None,
                            )
                        )
                    if len(specs_2l) == len(md_matches):
                        col_line_idx = idx + 1
                        col_specs = specs_2l
                        break

        n_cols = len(col_specs)
        if col_line_idx < 0 or not any(is_t for is_t, _ in col_specs):
            return None

        table_lines = lines[col_line_idx + 1 :]
        footnote_start = len(table_lines)
        for idx, line in enumerate(table_lines):
            if re.match(r"^\s*1\.\s+\S", line):
                footnote_start = idx
                break
        footnotes = _parse_footnotes(table_lines[footnote_start:])
        body_lines = table_lines[:footnote_start]

        def _extract_row_numbers(
            row_pattern: str,
            *,
            percent: bool,
        ) -> list[float] | None:
            rx = re.compile(row_pattern, re.IGNORECASE)
            for idx, line in enumerate(body_lines):
                m = rx.search(line)
                if not m:
                    continue
                tail = line[m.end() :]
                if percent:
                    toks = _PCT_TOKEN.findall(tail) or _PLAIN_PCT_TOKEN.findall(tail)
                else:
                    toks = _AMT_TOKEN.findall(tail)
                if len(toks) != n_cols and idx + 1 < len(body_lines):
                    tail2 = f"{tail} {body_lines[idx + 1]}"
                    if percent:
                        toks2 = _PCT_TOKEN.findall(tail2) or _PLAIN_PCT_TOKEN.findall(tail2)
                    else:
                        toks2 = _AMT_TOKEN.findall(tail2)
                    if len(toks2) == n_cols:
                        toks = toks2
                if len(toks) == n_cols:
                    return [float(t.replace(",", "")) for t in toks]
            return None

        row_map = {
            "cet1_cap": _extract_row_numbers(
                r"^\s*1\s+Common Equity Tier\s*1\s*\(CET\s*1\)\s*capital\b", percent=False
            ),
            "t1_cap": _extract_row_numbers(
                r"^\s*2\s+Tier\s*1\s*(?:\(T1\)\s*)?capital\b", percent=False
            ),
            "tc_cap": _extract_row_numbers(r"^\s*3\s+Total\s+capital\d?\b", percent=False),
            "rwa": _extract_row_numbers(
                r"^\s*4\s+Total\s+risk(?:-weighted)?\s+exposure\s+amount\b", percent=False
            ),
            "cet1_pct": _extract_row_numbers(
                r"^\s*5\s+Common Equity Tier\s*1\s+ratio\s*\(%\)", percent=True
            ),
            "t1_pct": _extract_row_numbers(r"^\s*6\s+Tier\s*1\s+ratio\s*\(%\)", percent=True),
            "tc_pct": _extract_row_numbers(
                r"^\s*7\s+Total\s+capital\s+ratio\s*\(%\)", percent=True
            ),
            "p2r": _extract_row_numbers(r"^\s*EU\s*7d\b.*?(?:excessive|leverage)", percent=True),
            "p2r_cet1": _extract_row_numbers(r"^\s*(?:EU\s*7e|UK\s*7a)\b.*CET\s*1", percent=True),
            "p2r_t1": _extract_row_numbers(r"^\s*EU\s*7f\b.*Tier\s*1", percent=True),
            "p2r_at1": _extract_row_numbers(r"^\s*UK\s*7b\b.*AT1", percent=True),
            "p2r_t2": _extract_row_numbers(r"^\s*UK\s*7c\b.*T2", percent=True),
            "tscr": _extract_row_numbers(
                r"^\s*(?:EU\s*7g|UK\s*7d)\b.*Total SREP own funds requirements", percent=True
            ),
            "cbr": _extract_row_numbers(
                r"^\s*11\s+Combined buffer requirement\s*\(%\)", percent=True
            ),
            "ocr": _extract_row_numbers(
                r"^\s*(?:EU|UK)\s*11a\b.*Overall capital requirements", percent=True
            ),
            "avail": _extract_row_numbers(
                r"^\s*12\s+CET\s*1\s+available after meeting the total SREP own funds",
                percent=True,
            ),
        }

    target_indices = [i for i, (is_t, _) in enumerate(col_specs) if is_t]
    if not target_indices:
        return None

    row_cet1_cap = row_map.get("cet1_cap")
    row_t1_cap = row_map.get("t1_cap")
    row_tc_cap = row_map.get("tc_cap")
    row_rwa = row_map.get("rwa")
    row_cet1_pct = row_map.get("cet1_pct")
    row_t1_pct = row_map.get("t1_pct")
    row_tc_pct = row_map.get("tc_pct")
    row_p2r = row_map.get("p2r")
    row_p2r_cet1 = row_map.get("p2r_cet1")
    row_p2r_t1 = row_map.get("p2r_t1")
    row_p2r_at1 = row_map.get("p2r_at1")
    row_p2r_t2 = row_map.get("p2r_t2")
    row_tscr = row_map.get("tscr")
    row_cbr = row_map.get("cbr")
    row_ocr = row_map.get("ocr")
    row_avail = row_map.get("avail")

    if row_cet1_cap is None or row_rwa is None or row_cet1_pct is None:
        return None

    parsed_cols: list[_Km1Column] = []
    for col_i in target_indices:
        cet1_cap = row_cet1_cap[col_i] * scale
        rwa = row_rwa[col_i] * scale
        cet1_pct = row_cet1_pct[col_i]
        if rwa <= 0 or cet1_cap <= 0:
            return None
        # Arithmetic verification: CET1 / RWA must match printed CET1 ratio within rounding
        if abs((cet1_cap / rwa) * 100.0 - cet1_pct) > 0.06:
            return None

        t1_cap = row_t1_cap[col_i] * scale if row_t1_cap is not None else None
        tc_cap = row_tc_cap[col_i] * scale if row_tc_cap is not None else None
        t1_pct = row_t1_pct[col_i] if row_t1_pct is not None else None
        tc_pct = row_tc_pct[col_i] if row_tc_pct is not None else None

        if t1_cap is not None and t1_pct is not None:
            if abs((t1_cap / rwa) * 100.0 - t1_pct) > 0.06:
                return None
        if tc_cap is not None and tc_pct is not None:
            if abs((tc_cap / rwa) * 100.0 - tc_pct) > 0.06:
                return None

        fn_num = col_specs[col_i][1]
        if fn_num:
            fn_keys = [k.strip() for k in fn_num.split(",") if k.strip()]
            fn_text = " ".join(footnotes.get(k, "") for k in fn_keys).strip()
        else:
            fn_text = ""

        if _PRO_FORMA_FOOTNOTE.search(fn_text):
            scope = "pro_forma"
        elif _REGULATORY_FOOTNOTE.search(fn_text):
            scope = "regulatory"
        else:
            scope = "reported"

        fn_pf_cet1: float | None = None
        if scope != "pro_forma" and fn_text:
            m_pf = _FOOTNOTE_PF_CET1.search(fn_text)
            if m_pf:
                fn_pf_cet1 = float(m_pf.group(1))

        parsed_cols.append(
            _Km1Column(
                scope=scope,
                footnote_num=fn_num,
                footnote_text=fn_text,
                cet1_capital=cet1_cap,
                tier1_capital=t1_cap,
                total_capital=tc_cap,
                rwa=rwa,
                cet1_ratio_pct=cet1_pct,
                tier1_ratio_pct=t1_pct,
                total_capital_ratio_pct=tc_pct,
                p2r_pct=row_p2r[col_i] if row_p2r is not None else None,
                p2r_cet1_pct=row_p2r_cet1[col_i] if row_p2r_cet1 is not None else None,
                p2r_t1_pct=row_p2r_t1[col_i] if row_p2r_t1 is not None else None,
                p2r_at1_pct=row_p2r_at1[col_i] if row_p2r_at1 is not None else None,
                p2r_t2_pct=row_p2r_t2[col_i] if row_p2r_t2 is not None else None,
                total_srep_pct=row_tscr[col_i] if row_tscr is not None else None,
                cbr_pct=row_cbr[col_i] if row_cbr is not None else None,
                overall_capital_req_pct=row_ocr[col_i] if row_ocr is not None else None,
                cet1_avail_after_srep_pct=row_avail[col_i] if row_avail is not None else None,
                footnote_pro_forma_cet1_pct=fn_pf_cet1,
            )
        )

    # Disambiguate sibling same-quarter columns: if one explicitly cites ECB permission / regulatory
    # approval and another includes period profit without approval, classify the latter as pro_forma.
    reg_cols = [c for c in parsed_cols if c.scope == "regulatory"]
    pf_cols = [c for c in parsed_cols if c.scope == "pro_forma"]
    other_cols = [c for c in parsed_cols if c.scope == "reported"]

    if reg_cols and other_cols:
        remaining_other: list[_Km1Column] = []
        for col in other_cols:
            if _INCL_PROFIT_FOOTNOTE.search(col.footnote_text):
                pf_cols.append(_Km1Column(**{**col.__dict__, "scope": "pro_forma"}))
            else:
                remaining_other.append(col)
        other_cols = remaining_other
    elif len(parsed_cols) == 1 and other_cols:
        # Single-column KM1 table on consolidated Pillar III is regulatory by definition
        reg_cols = [_Km1Column(**{**other_cols[0].__dict__, "scope": "regulatory"})]
        other_cols = []

    if len(reg_cols) > 1 or len(pf_cols) > 1 or (not reg_cols and not pf_cols):
        return None

    return _Km1Result(
        document_id=doc_id,
        locator=locator,
        currency=currency,
        regulatory=reg_cols[0] if reg_cols else None,
        pro_forma=pf_cols[0] if pf_cols else None,
    )


def _km1_mda_candidate(
    km1: _Km1Result,
    col: _Km1Column,
    period_end: str,
    basis: str,
) -> _MdaCandidate | None:
    if (
        col.cet1_avail_after_srep_pct is None
        or col.cbr_pct is None
        or col.p2r_cet1_pct is None
        or col.overall_capital_req_pct is None
        or col.total_capital_ratio_pct is None
    ):
        return None
    if col.total_srep_pct is not None:
        if abs((col.total_srep_pct + col.cbr_pct) - col.overall_capital_req_pct) > 0.02:
            return None
        if col.p2r_pct is not None and abs((8.0 + col.p2r_pct) - col.total_srep_pct) > 0.05:
            return None
        if (
            col.p2r_at1_pct is not None
            and col.p2r_t2_pct is not None
            and abs(
                (8.0 + col.p2r_cet1_pct + col.p2r_at1_pct + col.p2r_t2_pct) - col.total_srep_pct
            )
            > 0.12
        ):
            return None

    cet1_ocr_exact = 4.50 + col.p2r_cet1_pct + col.cbr_pct
    cet1_ocr = round(cet1_ocr_exact, 2)
    headroom_from_row12 = round((col.cet1_avail_after_srep_pct - col.cbr_pct) * 100)
    gross_cet1_bps = round((col.cet1_ratio_pct - cet1_ocr_exact) * 100)

    tier_headrooms = [
        gross_cet1_bps,
        round((col.total_capital_ratio_pct - col.overall_capital_req_pct) * 100),
    ]
    effective_p2r_t1 = (
        col.p2r_t1_pct
        if col.p2r_t1_pct is not None
        else (col.p2r_cet1_pct + col.p2r_at1_pct if col.p2r_at1_pct is not None else None)
    )
    if col.tier1_ratio_pct is not None and effective_p2r_t1 is not None:
        t1_ocr_exact = 6.00 + effective_p2r_t1 + col.cbr_pct
        tier_headrooms.append(round((col.tier1_ratio_pct - t1_ocr_exact) * 100))

    min_tier_bps = min(tier_headrooms)
    # Cross-check EU/UK KM1 row 12 - row 11 against minimum tier headroom (fail closed on discrepancy)
    if abs(headroom_from_row12 - min_tier_bps) > 2:
        return None
    if headroom_from_row12 < 0:
        return None

    at1_gap_bps = max(0, gross_cet1_bps - headroom_from_row12)
    detail = (
        f"KM1 CET1 available after SREP ({col.cet1_avail_after_srep_pct:.2f}%) minus "
        f"combined buffer ({col.cbr_pct:.2f}%) = {headroom_from_row12} bps "
        f"(total capital {col.total_capital_ratio_pct:.2f}% vs {col.overall_capital_req_pct:.2f}% OCR; "
        f"{at1_gap_bps} bps non-CET1 shortfall vs {cet1_ocr:.2f}% CET1 OCR)"
    )
    return _MdaCandidate(
        document_id=km1.document_id,
        locator=km1.locator,
        period_end=period_end,
        ratio_pct=round(col.cet1_ratio_pct, 2),
        requirement_pct=cet1_ocr,
        headroom_bps=headroom_from_row12,
        at1_gap_bps=at1_gap_bps,
        basis=basis,
        method="calculated",
        verification_status="verified",
        detail=detail,
    )


def _parse_solvency_blocks(
    doc_id: str,
    locator: str,
    markdown: str,
    target_end: str,
    expected_currency: str,
) -> list[_SolvencyBlock]:
    norm = _norm_text(markdown)
    if "solvency ratios" not in norm.lower():
        return []
    when = date.fromisoformat(target_end)
    lines = norm.splitlines()
    starts = [i for i, ln in enumerate(lines) if re.match(r"^\s*SOLVENCY\s+RATIOS\s*$", ln)]
    if not starts:
        return []

    blocks: list[_SolvencyBlock] = []
    for pos, start_idx in enumerate(starts):
        end_idx = starts[pos + 1] if pos + 1 < len(starts) else len(lines)
        pre_context = " ".join(lines[max(0, start_idx - 4) : start_idx]).lower()
        block_lines = lines[start_idx:end_idx]
        block_text = "\n".join(block_lines)
        ccy_scale = _detect_currency_scale(block_text[:400])
        if ccy_scale is None:
            continue
        currency, scale = ccy_scale
        if expected_currency and currency != expected_currency.upper():
            continue

        # Find date header line and FULLY/PHASED sub-header line
        date_line_idx = -1
        dates_found: list[tuple[int, int, int]] = []
        date_rx = re.compile(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(\d{2,4})\b")
        for i, ln in enumerate(block_lines[:10]):
            ms = list(date_rx.finditer(ln))
            if ms:
                parsed_dates: list[tuple[int, int, int]] = []
                for m in ms:
                    mon = _MONTHS.get(m.group(2).lower())
                    if mon is None:
                        continue
                    yr = int(m.group(3))
                    if yr < 100:
                        yr += 2000
                    parsed_dates.append((yr, mon, int(m.group(1))))
                if parsed_dates:
                    date_line_idx = i
                    dates_found = parsed_dates
                    break
        if date_line_idx < 0:
            continue

        basis_line_idx = -1
        bases_found: list[str] = []
        for i in range(date_line_idx + 1, min(date_line_idx + 5, len(block_lines))):
            basis_toks = re.findall(r"\b(FULLY|PHASED)\b", block_lines[i], re.IGNORECASE)
            if basis_toks:
                basis_line_idx = i
                bases_found = [
                    "fully_implemented" if b.upper() == "FULLY" else "phased_in" for b in basis_toks
                ]
                break
        if basis_line_idx < 0 or len(bases_found) % len(dates_found) != 0:
            continue

        per_date = len(bases_found) // len(dates_found)
        col_meta: list[tuple[bool, str]] = []
        for d_idx, d_tuple in enumerate(dates_found):
            is_target = d_tuple == (when.year, when.month, when.day)
            for offset in range(per_date):
                col_meta.append((is_target, bases_found[d_idx * per_date + offset]))
        n_cols = len(col_meta)
        body = block_lines[basis_line_idx + 1 :]

        def _row(pat: str, *, pct: bool) -> list[float] | None:
            rx = re.compile(pat, re.IGNORECASE)
            for ln in body:
                m = rx.search(ln)
                if not m:
                    continue
                tail = ln[m.end() :]
                toks = _PCT_TOKEN.findall(tail) if pct else _AMT_TOKEN.findall(tail)
                if len(toks) == n_cols:
                    return [float(t.replace(",", "")) for t in toks]
            return None

        r_cet1_cap = _row(r"Common Equity Tier 1\s*\(CET1\)", pct=False)
        r_t1_cap = _row(r"^\s*Tier 1\b", pct=False)
        r_tc_cap = _row(r"^\s*Total Capital\b", pct=False)
        r_rwa = _row(r"Risk weighted assets\b", pct=False)
        r_cet1_pct = _row(r"^\s*CET1\b", pct=True)
        r_t1_pct = _row(r"^\s*Tier 1\b", pct=True)
        r_tc_pct = _row(r"^\s*Total capital\b", pct=True)

        if not all((r_cet1_cap, r_t1_cap, r_tc_cap, r_rwa, r_cet1_pct, r_t1_pct, r_tc_pct)):
            continue
        assert (
            r_cet1_cap is not None
            and r_t1_cap is not None
            and r_tc_cap is not None
            and r_rwa is not None
            and r_cet1_pct is not None
            and r_t1_pct is not None
            and r_tc_pct is not None
        )

        block_low = block_text.lower()
        combined_ctx = f"{pre_context} {block_low}"
        estimated = "estimated" in combined_ctx
        if "not incorporating" in pre_context or "excluding" in pre_context:
            scope = "regulatory"
        elif _INCL_PROFIT_FOOTNOTE.search(block_low):
            scope = "pro_forma"
        else:
            scope = "reported"

        for col_i, (is_target, col_basis) in enumerate(col_meta):
            if not is_target:
                continue
            cet1_c = r_cet1_cap[col_i] * scale
            t1_c = r_t1_cap[col_i] * scale
            tc_c = r_tc_cap[col_i] * scale
            rwa_v = r_rwa[col_i] * scale
            cet1_p = r_cet1_pct[col_i]
            t1_p = r_t1_pct[col_i]
            tc_p = r_tc_pct[col_i]
            if rwa_v <= 0:
                continue
            if (
                abs((cet1_c / rwa_v) * 100.0 - cet1_p) > 0.12
                or abs((t1_c / rwa_v) * 100.0 - t1_p) > 0.12
                or abs((tc_c / rwa_v) * 100.0 - tc_p) > 0.12
            ):
                continue
            blocks.append(
                _SolvencyBlock(
                    document_id=doc_id,
                    locator=locator,
                    currency=currency,
                    basis=col_basis,
                    scope=scope,
                    estimated=estimated,
                    cet1_capital=cet1_c,
                    tier1_capital=t1_c,
                    total_capital=tc_c,
                    rwa=rwa_v,
                    cet1_ratio_pct=cet1_p,
                    tier1_ratio_pct=t1_p,
                    total_capital_ratio_pct=tc_p,
                )
            )
    return blocks


def _same_date_tier_ratios(
    store: FilingsStore,
    source_key: str,
    period_end: str,
    basis: str,
) -> tuple[float | None, float | None]:
    """Return same-date (tier1_ratio_pct, total_capital_ratio_pct) on compatible basis."""
    obs = store.list_financial_observations(source_key)
    compatible = (
        {basis} if basis in ("phased_in", "fully_implemented") else {"reported", "phased_in"}
    )
    best: dict[str, tuple[int, float]] = {}
    for row in obs:
        if str(row.get("statement") or "") != "capital":
            continue
        if str(row.get("period_end") or "").strip()[:10] != period_end:
            continue
        mk = str(row.get("metric_key") or "")
        if mk not in ("tier1_ratio", "total_capital_ratio"):
            continue
        row_basis = str(row.get("basis") or "reported")
        if row_basis not in compatible:
            continue
        raw = row.get("value")
        if raw is None:
            continue
        val = float(raw)
        pct = val * 100.0 if val <= 1.0 else val
        if not (0.0 < pct < 100.0):
            continue
        rank = 2 if row.get("verification_status") == "verified" else 1
        prev = best.get(mk)
        if prev is None or rank > prev[0]:
            best[mk] = (rank, pct)
    t1 = best["tier1_ratio"][1] if "tier1_ratio" in best else None
    tc = best["total_capital_ratio"][1] if "total_capital_ratio" in best else None
    return t1, tc


def _parse_dated_mda_trigger(
    doc_id: str,
    locator: str,
    markdown: str,
    target_end: str,
    existing_ratio_pct: float,
    existing_basis: str,
    tier1_pct: float | None,
    total_cap_pct: float | None,
) -> _MdaCandidate | None:
    norm = _norm_text(markdown)
    if NON_GROUP_SCOPE.search(norm):
        return None
    flat = " ".join(norm.split())
    target_year = date.fromisoformat(target_end).year

    trig_matches = list(_MDA_TRIGGER_DATED.finditer(flat))
    if not trig_matches:
        return None
    valid_trigs: set[float] = set()
    for m in trig_matches:
        yr = int(m.group("year1") or m.group("year2"))
        req = float(m.group("req1") or m.group("req2"))
        if yr == target_year and 0.0 < req < 50.0:
            valid_trigs.add(req)
    if len(valid_trigs) != 1:
        return None
    mda_trigger = next(iter(valid_trigs))

    # Confirm the page's actual (non-target) CET1 ratio matches existing inputs
    actual_ratios: set[float] = set()
    for m in _ACTUAL_CET1_PROSE.finditer(flat):
        prefix = flat[max(0, m.start() - 35) : m.start()]
        if _TARGET_PREFIX.search(prefix):
            continue
        actual_ratios.add(float(m.group("cet1")))
    if not any(abs(r - existing_ratio_pct) <= 0.05 for r in actual_ratios):
        return None

    # Require P2R + validated Tier 1 and Total Capital ratios so we never emit unsafe gross headroom
    p2r_matches = {float(m.group("p2r")) for m in _P2R_PROSE.finditer(flat)}
    if len(p2r_matches) != 1:
        return None
    p2r = next(iter(p2r_matches))
    if tier1_pct is None or total_cap_pct is None:
        return None

    # CRD V Art. 104a(4) minimum AT1 & T2 buckets (1.50% + 18.75% P2R; 2.00% + 25.00% P2R)
    at1_bucket = 1.50 + 0.1875 * p2r
    t2_bucket = 2.00 + 0.25 * p2r
    actual_at1 = tier1_pct - existing_ratio_pct
    actual_t2 = total_cap_pct - tier1_pct
    if actual_at1 + 1e-6 < at1_bucket or actual_t2 + 1e-6 < t2_bucket:
        return None

    headroom_bps = round((existing_ratio_pct - mda_trigger) * 100)
    if headroom_bps <= 0:
        return None

    detail = (
        f"CET1 {existing_ratio_pct:.2f}% vs {target_year} MDA trigger {mda_trigger:.2f}% = "
        f"{headroom_bps} bps (tiers validated: AT1 {actual_at1:.2f}% >= {at1_bucket:.2f}%, "
        f"T2 {actual_t2:.2f}% >= {t2_bucket:.2f}% at P2R {p2r:.2f}%)"
    )
    return _MdaCandidate(
        document_id=doc_id,
        locator=locator,
        period_end=target_end,
        ratio_pct=existing_ratio_pct,
        requirement_pct=round(mda_trigger, 2),
        headroom_bps=headroom_bps,
        at1_gap_bps=0,
        basis=existing_basis,
        method="calculated",
        verification_status="unverified",
        detail=detail,
    )


def _apply_mda_candidate(inputs: dict[str, Any], cand: _MdaCandidate) -> None:
    inputs["cet1_mda_requirement_pct"] = cand.requirement_pct
    inputs["cet1_mda_headroom_bps"] = cand.headroom_bps
    inputs["cet1_mda_headroom_verification_status"] = cand.verification_status
    inputs["cet1_mda_evidence"] = {
        "document_id": cand.document_id,
        "locator": cand.locator,
        "period_end": cand.period_end,
        "ratio_pct": cand.ratio_pct,
        "requirement_pct": cand.requirement_pct,
        "headroom_bps": cand.headroom_bps,
        "at1_gap_bps": cand.at1_gap_bps,
        "scope": "group",
        "basis": cand.basis,
        "method": cand.method,
        "detail": cand.detail,
    }


def _clear_mda(inputs: dict[str, Any]) -> None:
    inputs["cet1_mda_requirement_pct"] = None
    inputs["cet1_mda_headroom_bps"] = None
    inputs["cet1_mda_headroom_verification_status"] = None
    inputs["cet1_mda_evidence"] = None


def prudential_inputs(
    store: FilingsStore,
    source_key: str,
    inputs: dict[str, Any],
) -> None:
    """Reconcile prudential scope and MDA headroom on final bank `valuation_inputs`."""
    if inputs.get("template") != "bank":
        return

    ratio_end = str(inputs.get("cet1_ratio_period_end") or "").strip()
    bs_end = str(inputs.get("bs_period_end") or "").strip()
    target_end = ratio_end or bs_end
    expected_fps = _expected_fiscal_periods(target_end)
    if not expected_fps:
        return
    today = date.today().isoformat()
    if target_end > today:
        return

    existing_ratio = inputs.get("cet1_ratio_pct")
    existing_basis = str(inputs.get("cet1_ratio_basis") or "reported")
    expected_currency = str(inputs.get("currency") or "").upper()

    # Preserve and enrich existing reported MDA evidence if already attached by attach_disclosures
    existing_mda_ev = inputs.get("cet1_mda_evidence")
    if isinstance(existing_mda_ev, dict):
        existing_mda_ev.setdefault("method", "reported")
        existing_mda_ev.setdefault(
            "detail",
            f"Reported group MDA headroom {existing_mda_ev.get('headroom_bps')} bps "
            f"vs {existing_mda_ev.get('requirement_pct')}% requirement",
        )

    company = store.get_company(source_key)
    company_name = company.name if company is not None else ""

    docs = list(store.conn.execute(PRUDENTIAL_REPORTS, (source_key,)))
    eligible_docs = []
    for doc in docs:
        fp = str(doc["fiscal_period"] or "").strip()
        ff = str(doc["form_family"] or "")
        if fp:
            if fp not in expected_fps:
                continue
        elif ff != "interim_report":
            continue
        if not doc["revision"]:
            continue
        filed = str(doc["filing_date"] or "")
        if filed != "undated" and not (target_end <= filed <= today):
            continue
        title = str(doc["title"] or "")
        if is_subsidiary_document(title, company_name, source_key):
            continue
        eligible_docs.append(doc)

    # 1. Check for explicit holding-company "not subject to regulatory capital requirements"
    if existing_ratio is None:
        na_hits: list[tuple[str, str]] = []
        for doc in eligible_docs:
            doc_id = str(doc["document_id"])
            for sec in store.get_sections(doc_id):
                if sec.ocr_used or not sec.markdown:
                    continue
                if _NOT_APPLICABLE.search(_norm_text(sec.markdown)):
                    na_hits.append((doc_id, sec.locator))
                    break
        if na_hits:
            doc_id, locator = na_hits[0]
            inputs["cet1_scope"] = "not_applicable"
            inputs["cet1_scope_evidence"] = {
                "document_id": doc_id,
                "locator": locator,
                "period_end": target_end,
                "scope": "not_applicable",
                "detail": "Holding company is not subject to specific regulatory capital requirements (regulated subsidiaries comply with local rules)",
            }
        return

    existing_ratio_f = float(existing_ratio)
    km1_results: list[_Km1Result] = []
    mda_candidates: list[_MdaCandidate] = []
    srep_minima_by_doc: dict[str, tuple[str, float, float, float]] = {}
    solvency_by_doc: dict[str, list[_SolvencyBlock]] = {}
    cons_req_by_doc: dict[str, list[ConsolidatedRequirements]] = {}
    own_funds_by_doc: dict[str, list[OwnFundsSnapshot]] = {}
    cap_req_tables: list[CapitalRequirementsTable] = []
    target_date = date.fromisoformat(target_end)

    t1_obs, tc_obs = _same_date_tier_ratios(store, source_key, target_end, existing_basis)

    for doc in eligible_docs:
        doc_id = str(doc["document_id"])
        title = str(doc["title"] or "")
        ff = str(doc["form_family"] or "")
        fp = str(doc["fiscal_period"] or "").strip()
        sections = [s for s in store.get_sections(doc_id) if not s.ocr_used and s.markdown]
        if not sections:
            continue
        cover_text = sections[0].markdown
        # Reject undated/null-fiscal_period interim reports unless cover confirms target_end
        if not fp and not _page_confirms_date(cover_text, target_end):
            continue
        # Reject documents whose own cover page declares a subsidiary entity
        cover_head = " ".join(cover_text.splitlines()[:8])
        if is_subsidiary_document(cover_head, company_name, source_key):
            continue
        doc_has_subcon = has_sub_consolidated_marker(sections)

        for sec in sections:
            md = sec.markdown
            low = md.lower()

            # A. EU/UK KM1 Pillar III table (PDF or native XLSX)
            if "km1" in low and not doc_has_subcon:
                km1 = _parse_km1_page(
                    doc_id,
                    sec.locator,
                    title,
                    md,
                    target_end,
                    expected_currency,
                    company_name=company_name,
                    form_family=ff,
                    cover_text=cover_text,
                )
                if km1 is not None:
                    km1_results.append(km1)

            # B. SREP three-tier minima prose (exact month/year match; never future year)
            if "srep" in low:
                flat = " ".join(_norm_text(md).split())
                for m in _SREP_THREE_TIER.finditer(flat):
                    yr = int(m.group("year"))
                    mon_str = (m.group("month") or "").lower()
                    mon_num = _MONTHS.get(mon_str) if mon_str else target_date.month
                    if yr != target_date.year or mon_num != target_date.month:
                        continue
                    c_min, t1_min, tc_min = (
                        float(m.group("cet1")),
                        float(m.group("t1")),
                        float(m.group("tc")),
                    )
                    if 0.0 < c_min < t1_min < tc_min < 50.0:
                        srep_minima_by_doc.setdefault(doc_id, (sec.locator, c_min, t1_min, tc_min))

            # B2. Dated consolidated three-tier requirements list (e.g., interim report)
            if (
                "cet1" in low
                and "total capital" in low
                and ("consolidated" in low or "group" in low)
            ):
                creq = parse_dated_three_tier_requirements(sec.locator, md, target_end)
                if creq is not None:
                    cons_req_by_doc.setdefault(doc_id, []).append(creq)

            # B3. Dated Own Funds / RWA / Capital Ratios table (full tier arithmetic)
            if "own funds" in low and "capital ratios" in low:
                of_snap = parse_own_funds_table(
                    doc_id, sec.locator, md, target_end, expected_currency
                )
                if of_snap is not None:
                    own_funds_by_doc.setdefault(doc_id, []).append(of_snap)

            # B4. Dated Group solvency table with Requirements column (e.g., results release)
            if "requirements" in low and "cet1" in low and "total capital" in low:
                crt = parse_capital_requirements_table(
                    doc_id, sec.locator, md, target_end, expected_currency
                )
                if crt is not None:
                    cap_req_tables.append(crt)

            # C. Solvency ratios tables (e.g., incl. vs ex-Q3-earnings estimated tables)
            if "solvency ratios" in low:
                blocks = _parse_solvency_blocks(
                    doc_id, sec.locator, md, target_end, expected_currency
                )
                if blocks:
                    solvency_by_doc.setdefault(doc_id, []).extend(blocks)

            # D. Dated MDA trigger + P2R prose (validated against same-date Tier 1 & Total Capital)
            if "mda" in low and "trigger" in low:
                trig = _parse_dated_mda_trigger(
                    doc_id,
                    sec.locator,
                    md,
                    target_end,
                    existing_ratio_f,
                    existing_basis,
                    t1_obs,
                    tc_obs,
                )
                if trig is not None:
                    mda_candidates.append(trig)

    # --- Apply EU/UK KM1 reconciliation (prefer regulatory over pro forma) ---
    reg_km1s = [k for k in km1_results if k.regulatory is not None]
    if reg_km1s:
        # Equal CET1 percentages do not establish equal scope or requirements.
        if len({(k.regulatory, k.pro_forma) for k in reg_km1s}) == 1:
            km1 = reg_km1s[0]
            reg = km1.regulatory
            assert reg is not None
            pf = km1.pro_forma
            # Verify existing ratio aligns with regulatory or pro forma ratio (fail closed on contradiction)
            matches_reg = abs(existing_ratio_f - reg.cet1_ratio_pct) <= 0.0500001
            matches_pf = (
                pf is not None and abs(existing_ratio_f - pf.cet1_ratio_pct) <= 0.0500001
            ) or (
                reg.footnote_pro_forma_cet1_pct is not None
                and abs(existing_ratio_f - reg.footnote_pro_forma_cet1_pct) <= 0.0500001
            )
            # Refine a rounded, verified observation only on the identical
            # denominator and capital. A nearby ratio alone cannot establish scope.
            verified = inputs.get("cet1_ratio_verification_status") == "verified"
            same_amounts = (
                inputs.get("cet1_verification_method") == "arithmetic"
                and bs_end == ratio_end == target_end
                and inputs.get("cet1_capital") == reg.cet1_capital
                and inputs.get("rwa") == reg.rwa
            )
            coarse = existing_ratio_f == round(existing_ratio_f, 1)
            if matches_reg and round(existing_ratio_f, 2) != round(reg.cet1_ratio_pct, 2):
                matches_reg = coarse and (not verified or same_amounts)
            if matches_reg or matches_pf:
                prior_ratio = existing_ratio_f
                reg_rounded = round(reg.cet1_ratio_pct, 2)
                refine_rounded_reg = (
                    matches_reg
                    and coarse
                    and (not verified or same_amounts)
                    and abs(reg_rounded - existing_ratio_f) > 1e-6
                )
                if not matches_reg or refine_rounded_reg:
                    if not matches_reg:
                        # Neither the old spread nor its Tier 1/total-capital inputs have
                        # been shown to share this regulatory perimeter.
                        _clear_mda(inputs)
                        existing_mda_ev = None
                        mda_candidates.clear()
                        t1_obs = tc_obs = None
                    inputs["cet1_ratio_pct"] = reg_rounded
                    if bs_end == target_end:
                        inputs["cet1_capital"] = reg.cet1_capital
                        inputs["rwa"] = reg.rwa
                        inputs["latest_cet1_capital"] = None
                        inputs["latest_cet1_period"] = None
                    elif inputs.get("latest_cet1_capital") is not None and inputs.get(
                        "latest_cet1_period"
                    ) == inputs.get("cet1_ratio_period"):
                        inputs["latest_cet1_capital"] = reg.cet1_capital
                    by_basis = inputs.get("cet1_ratios_by_basis")
                    if isinstance(by_basis, dict) and existing_basis in by_basis:
                        by_basis[existing_basis] = reg_rounded
                    inputs["cet1_ratio_verification_status"] = "verified"
                    inputs["cet1_verification_method"] = "arithmetic"
                    existing_ratio_f = reg_rounded

                detail = (
                    f"KM1 regulatory CET1 {reg.cet1_ratio_pct:.2f}% "
                    f"({reg.cet1_capital / 1e6:,.0f} / {reg.rwa / 1e6:,.0f} {km1.currency}m)"
                )
                if pf is not None:
                    detail += (
                        f" vs pro forma {pf.cet1_ratio_pct:.2f}% "
                        f"({pf.cet1_capital / 1e6:,.0f} / {pf.rwa / 1e6:,.0f} {km1.currency}m)"
                    )
                scope_ev: dict[str, Any] = {
                    "document_id": km1.document_id,
                    "locator": km1.locator,
                    "period_end": target_end,
                    "scope": "regulatory",
                    "regulatory_ratio_pct": reg.cet1_ratio_pct,
                    "regulatory_cet1_capital": reg.cet1_capital,
                    "regulatory_rwa": reg.rwa,
                    "prior_reported_ratio_pct": prior_ratio,
                    "detail": detail,
                }
                if pf is not None:
                    scope_ev["pro_forma_ratio_pct"] = pf.cet1_ratio_pct
                    scope_ev["pro_forma_cet1_capital"] = pf.cet1_capital
                    scope_ev["pro_forma_rwa"] = pf.rwa
                inputs["cet1_scope"] = "regulatory"
                inputs["cet1_scope_evidence"] = scope_ev

                km1_mda = _km1_mda_candidate(km1, reg, target_end, existing_basis)
                if km1_mda is not None:
                    mda_candidates.append(km1_mda)

    # --- Apply dated consolidated 3-tier requirements + verified Own Funds table ---
    for doc_id, reqs in cons_req_by_doc.items():
        distinct_reqs = {(r.cet1_req_pct, r.tier1_req_pct, r.total_cap_req_pct) for r in reqs}
        if len(distinct_reqs) != 1:
            continue
        req = reqs[0]
        snaps = [
            s
            for s in own_funds_by_doc.get(doc_id, [])
            if abs(s.cet1_ratio_pct - existing_ratio_f) <= 0.0500001
        ]
        distinct_snaps = {
            (s.cet1_ratio_pct, s.tier1_ratio_pct, s.total_capital_ratio_pct) for s in snaps
        }
        if len(distinct_snaps) != 1:
            continue
        snap = snaps[0]
        cet1_hr = round((snap.cet1_ratio_pct - req.cet1_req_pct) * 100)
        t1_hr = round((snap.tier1_ratio_pct - req.tier1_req_pct) * 100)
        tc_hr = round((snap.total_capital_ratio_pct - req.total_cap_req_pct) * 100)
        headroom_bps = min(cet1_hr, t1_hr, tc_hr)
        if headroom_bps >= 0:
            at1_gap_bps = max(0, cet1_hr - headroom_bps)
            mda_candidates.append(
                _MdaCandidate(
                    document_id=doc_id,
                    locator=req.locator,
                    period_end=target_end,
                    ratio_pct=snap.cet1_ratio_pct,
                    requirement_pct=round(req.cet1_req_pct, 2),
                    headroom_bps=headroom_bps,
                    at1_gap_bps=at1_gap_bps,
                    basis=existing_basis,
                    method="calculated",
                    verification_status="verified",
                    detail=(
                        f"Consolidated requirements (CET1 {req.cet1_req_pct:.2f}%, "
                        f"T1 {req.tier1_req_pct:.2f}%, Total {req.total_cap_req_pct:.2f}%) "
                        f"vs verified ratios ({snap.cet1_ratio_pct:.2f}%/"
                        f"{snap.tier1_ratio_pct:.2f}%/{snap.total_capital_ratio_pct:.2f}%, "
                        f"{snap.locator}) -> binding headroom {headroom_bps} bps "
                        f"(non-CET1 shortfall {at1_gap_bps} bps)"
                    ),
                )
            )

    # --- Apply dated Group solvency table with Requirements column ---
    if not reg_km1s and cap_req_tables:
        matching_crt = [
            t
            for t in cap_req_tables
            if abs(t.cet1_ratio_pct - existing_ratio_f) <= 0.05
            and existing_basis in ("reported", t.basis)
        ]
        if len(matching_crt) > 1:
            _clear_mda(inputs)
            matching_crt.clear()
        for crt in matching_crt:
            cet1_hr = round((crt.cet1_ratio_pct - crt.cet1_req_pct) * 100)
            t1_hr = round((crt.tier1_ratio_pct - crt.tier1_req_pct) * 100)
            tc_hr = round((crt.total_capital_ratio_pct - crt.total_capital_req_pct) * 100)
            headroom_bps = min(cet1_hr, t1_hr, tc_hr)
            if headroom_bps < 0:
                continue
            at1_gap_bps = max(0, cet1_hr - headroom_bps)
            scope_label = (
                "pro forma including quarter profit"
                if crt.scope == "pro_forma" and crt.includes_quarter_profit
                else ("pro forma" if crt.scope == "pro_forma" else "reported")
            )
            approx_note = (
                f"; issuer reports ~{crt.approx_headroom_bps} bps approx"
                if crt.approx_headroom_bps is not None
                else ""
            )
            detail = (
                f"Group solvency ({scope_label}): CET1 {crt.cet1_ratio_pct:.1f}% vs "
                f"{crt.cet1_req_pct:.2f}% req, T1 {crt.tier1_ratio_pct:.1f}% vs "
                f"{crt.tier1_req_pct:.2f}%, Total {crt.total_capital_ratio_pct:.1f}% vs "
                f"{crt.total_capital_req_pct:.2f}% -> binding headroom {headroom_bps} bps"
                f"{approx_note}"
            )
            if inputs.get("cet1_scope") is None and crt.scope == "pro_forma":
                inputs["cet1_scope"] = "pro_forma"
                inputs["cet1_scope_evidence"] = {
                    "document_id": crt.document_id,
                    "locator": crt.locator,
                    "period_end": target_end,
                    "scope": "pro_forma",
                    "detail": f"CET1 {crt.cet1_ratio_pct:.1f}% ({scope_label})",
                }
            mda_candidates.append(
                _MdaCandidate(
                    document_id=crt.document_id,
                    locator=crt.locator,
                    period_end=target_end,
                    ratio_pct=crt.cet1_ratio_pct,
                    requirement_pct=round(crt.cet1_req_pct, 2),
                    headroom_bps=headroom_bps,
                    at1_gap_bps=at1_gap_bps,
                    basis=crt.basis,
                    method="calculated",
                    verification_status="unverified",
                    detail=detail,
                )
            )

    # --- Apply SREP three-tier minima + Solvency Ratios tables ---
    for doc_id, (srep_loc, c_min, t1_min, tc_min) in srep_minima_by_doc.items():
        blocks = [
            b
            for b in solvency_by_doc.get(doc_id, [])
            if b.basis == existing_basis and abs(b.cet1_ratio_pct - existing_ratio_f) <= 0.05
        ]
        chosen: _SolvencyBlock | None = None
        alt_pf: _SolvencyBlock | None = None
        if blocks:
            reg_b = [b for b in blocks if b.scope == "regulatory"]
            pf_b = [b for b in blocks if b.scope == "pro_forma"]
            if len(reg_b) == 1:
                chosen = reg_b[0]
                alt_pf = pf_b[0] if len(pf_b) == 1 else None
            elif len(blocks) == 1:
                chosen = blocks[0]

        if chosen is not None:
            if inputs.get("cet1_scope") is None:
                detail = (
                    f"{'Estimated ' if chosen.estimated else ''}{chosen.scope} CET1 "
                    f"{chosen.cet1_ratio_pct:.1f}% ({chosen.cet1_capital / 1e6:,.0f} / "
                    f"{chosen.rwa / 1e6:,.0f} {chosen.currency}m)"
                )
                if alt_pf is not None:
                    detail += (
                        f" vs incl. interim earnings {alt_pf.cet1_ratio_pct:.1f}% "
                        f"({alt_pf.cet1_capital / 1e6:,.0f} / {alt_pf.rwa / 1e6:,.0f} {alt_pf.currency}m)"
                    )
                inputs["cet1_scope"] = chosen.scope
                inputs["cet1_scope_evidence"] = {
                    "document_id": chosen.document_id,
                    "locator": chosen.locator,
                    "period_end": target_end,
                    "scope": chosen.scope,
                    "estimated": chosen.estimated,
                    "detail": detail,
                }
            if (
                bs_end == target_end
                and inputs.get("cet1_capital") is None
                and inputs.get("rwa") is None
            ):
                inputs["cet1_capital"] = chosen.cet1_capital
                inputs["rwa"] = chosen.rwa
                inputs["latest_cet1_capital"] = None
                inputs["latest_cet1_period"] = None

            cet1_hr = round((chosen.cet1_ratio_pct - c_min) * 100)
            t1_hr = round((chosen.tier1_ratio_pct - t1_min) * 100)
            tc_hr = round((chosen.total_capital_ratio_pct - tc_min) * 100)
            headroom_bps = min(cet1_hr, t1_hr, tc_hr)
            if headroom_bps >= 0:
                at1_gap_bps = max(0, cet1_hr - headroom_bps)
                mda_candidates.append(
                    _MdaCandidate(
                        document_id=doc_id,
                        locator=srep_loc,
                        period_end=target_end,
                        ratio_pct=chosen.cet1_ratio_pct,
                        requirement_pct=round(c_min, 2),
                        headroom_bps=headroom_bps,
                        at1_gap_bps=at1_gap_bps,
                        basis=existing_basis,
                        method="calculated",
                        verification_status="unverified",
                        detail=(
                            f"SREP minima (CET1 {c_min:.2f}%, T1 {t1_min:.2f}%, Total {tc_min:.2f}%) "
                            f"vs {'estimated ' if chosen.estimated else ''}ratios "
                            f"({chosen.cet1_ratio_pct:.1f}%/{chosen.tier1_ratio_pct:.1f}%/{chosen.total_capital_ratio_pct:.1f}%) "
                            f"-> binding headroom {headroom_bps} bps (AT1/T2 gap {at1_gap_bps} bps)"
                        ),
                    )
                )
        elif t1_obs is not None and tc_obs is not None:
            cet1_hr = round((existing_ratio_f - c_min) * 100)
            t1_hr = round((t1_obs - t1_min) * 100)
            tc_hr = round((tc_obs - tc_min) * 100)
            headroom_bps = min(cet1_hr, t1_hr, tc_hr)
            if headroom_bps >= 0:
                at1_gap_bps = max(0, cet1_hr - headroom_bps)
                mda_candidates.append(
                    _MdaCandidate(
                        document_id=doc_id,
                        locator=srep_loc,
                        period_end=target_end,
                        ratio_pct=existing_ratio_f,
                        requirement_pct=round(c_min, 2),
                        headroom_bps=headroom_bps,
                        at1_gap_bps=at1_gap_bps,
                        basis=existing_basis,
                        method="calculated",
                        verification_status="unverified",
                        detail=(
                            f"SREP minima (CET1 {c_min:.2f}%, T1 {t1_min:.2f}%, Total {tc_min:.2f}%) "
                            f"-> binding headroom {headroom_bps} bps (AT1/T2 gap {at1_gap_bps} bps)"
                        ),
                    )
                )

    # --- Reconcile MDA candidates (preserve existing reported evidence, fail closed on conflict) ---
    if mda_candidates:
        distinct = {
            (round(c.requirement_pct, 2), c.headroom_bps, c.at1_gap_bps) for c in mda_candidates
        }
        if len(distinct) > 1:
            _clear_mda(inputs)
        else:
            cand = mda_candidates[0]
            if isinstance(existing_mda_ev, dict):
                ex_req = existing_mda_ev.get("requirement_pct")
                ex_bps = existing_mda_ev.get("headroom_bps")
                if (
                    ex_req is not None
                    and ex_bps is not None
                    and (
                        abs(float(ex_req) - cand.requirement_pct) > 0.02
                        or abs(int(ex_bps) - cand.headroom_bps) > 2
                    )
                ):
                    _clear_mda(inputs)
            elif inputs.get("cet1_mda_headroom_bps") is None:
                _apply_mda_candidate(inputs, cand)
            elif (
                cand.verification_status == "verified"
                and inputs.get("cet1_mda_headroom_verification_status") != "verified"
            ):
                # Arithmetically verified Pillar 3 KM1 / full-tier proof supersedes an
                # unverified, evidence-less naive gross subtraction (e.g., forward prose SREP).
                _apply_mda_candidate(inputs, cand)
            else:
                ex_req = inputs.get("cet1_mda_requirement_pct")
                ex_bps = inputs.get("cet1_mda_headroom_bps")
                if (
                    ex_req is not None
                    and ex_bps is not None
                    and abs(float(ex_req) - cand.requirement_pct) <= 0.02
                    and abs(int(ex_bps) - cand.headroom_bps) <= 2
                ):
                    _apply_mda_candidate(inputs, cand)
                else:
                    _clear_mda(inputs)

    if inputs.get("cet1_scope") is None and inputs.get("cet1_ratio_pct") is not None:
        inputs["cet1_scope"] = "reported"
