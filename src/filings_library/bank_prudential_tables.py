"""Structured table & issuer-identity helpers for prudential capital reconciliation."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

_MONTHS: dict[str, int] = {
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

_LEGAL_SUFFIX_TOKENS = frozenset(
    {
        "plc",
        "ltd",
        "limited",
        "sa",
        "ag",
        "se",
        "nv",
        "spa",
        "gmbh",
        "inc",
        "corp",
        "corporation",
        "holdings",
        "holding",
        "group",
        "the",
    }
)

_EXPLICIT_SUBSIDIARY_TITLE = re.compile(
    r"\b(?:bank[- ]only|standalone|solo\b|solo[- ]consolidated|sub[- ]consolidated|"
    r"subsidiary|individual basis|prudential conglomerate|informs about|capital securities)\b",
    re.IGNORECASE,
)
_COUNTRY_BANK_SUBSIDIARY = re.compile(
    r"\bbank\s+(?P<country>uk|ireland|poland|france|germany|spain|italy|europe|usa|us|international|suisse|switzerland)\b",
    re.IGNORECASE,
)
_BANK_ENTITY_SUFFIX = re.compile(
    r"\bbank\s+(?:plc|p\.l\.c\.|ltd|limited|s\.a\.|ag|se|n\.v\.|s\.p\.a\.|gmbh|inc|group)\b",
    re.IGNORECASE,
)
NON_GROUP_SCOPE = re.compile(
    r"\b(?:solo basis|individual basis|bank[- ]only|standalone basis|(?:sub|solo)[- ]consolidated)\b",
    re.IGNORECASE,
)
_CONSOLIDATED_MARKER = re.compile(
    r"\b(?:consolidated|group|plc\s+q[1-4]|plc\s+h[12]|plc\s+pillar)\b",
    re.IGNORECASE,
)

_PIPE_DATE_CELL = re.compile(r"^(\d{2})[./](\d{2})[./](20\d{2}|\d{2})(?:\s*(\d+(?:,\d+)*))?$")
_PIPE_Q_CELL = re.compile(r"^Q([1-4])\s+(\d{2})(?:\s*(\d+(?:,\d+)*))?$")
_PIPE_MON_DATE_CELL = re.compile(
    r"^([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(20\d{2})(?:\s*(\d+(?:,\d+)*))?$"
)

_DATE_DMY_SEP = re.compile(r"\b(\d{2})[./\s](\d{2})[./\s](20\d{2}|\d{2})\b")
_PCT_TOKEN = re.compile(r"\b(\d{1,2}\.\d{1,3})\s*%")
_AMT_DEC_TOKEN = re.compile(
    r"(?<![\w.,])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d+|\d+)(?![\d.,]|\s*%)"
)
_FUTURE_EFFECTIVE = re.compile(
    r"\b(?:starting\s+from|effective\s+(?:from|as\s+of)?|apply\s+from|applicable\s+from|"
    r"as\s+(?:of|from)\s+1\s+jan(?:uary)?)\s+(?:\d{1,2}\s+[a-z]+\s+)?(?P<yr>20\d{2})\b",
    re.IGNORECASE,
)


def _norm(text: str) -> str:
    return (
        text.replace("\u0399", "I")
        .replace("\u03b9", "i")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\xa0", " ")
    )


def _core_tokens(name: str) -> list[str]:
    cleaned = re.sub(r"[^a-z0-9]+", " ", _norm(name).lower()).strip()
    return [t for t in cleaned.split() if t and t not in _LEGAL_SUFFIX_TOKENS]


def is_subsidiary_document(title: str, company_name: str, source_key: str) -> bool:
    """Return True if document title identifies a subsidiary rather than the parent group."""
    t_norm = _norm(title)
    if _EXPLICIT_SUBSIDIARY_TITLE.search(t_norm):
        return True

    comp_low = _norm(company_name).lower()
    for m in _COUNTRY_BANK_SUBSIDIARY.finditer(t_norm):
        if m.group("country").lower() not in comp_low:
            return True

    if company_name:
        comp_tokens = _core_tokens(company_name)
        issuer_has_bank = "bank" in comp_tokens or "bank" in re.split(
            r"[^a-z0-9]+", source_key.lower()
        )
        t_low = t_norm.lower()
        if not issuer_has_bank:
            if _BANK_ENTITY_SUFFIX.search(t_norm):
                return True
            if comp_tokens and re.search(rf"\b{re.escape(comp_tokens[0])}\s+bank\b", t_low):
                return True
        elif ("holdings" in comp_low or "holding" in comp_low) and not re.search(
            r"\b(?:holdings?|group|consolidated)\b", t_low
        ):
            if _BANK_ENTITY_SUFFIX.search(t_norm):
                return True
    return False


def is_group_km1_header(
    title: str,
    header_snippet: str,
    company_name: str,
    form_family: str,
    cover_text: str = "",
) -> bool:
    """Confirm a KM1 section belongs to the parent group using document-internal evidence."""
    if _CONSOLIDATED_MARKER.search(header_snippet):
        return True
    if cover_text and _CONSOLIDATED_MARKER.search(cover_text[:600]):
        return True
    if company_name:
        tokens = _core_tokens(company_name)
        if tokens:
            doc_body = f"{_norm(header_snippet)} {_norm(cover_text[:600])}".lower()
            if all(re.search(rf"\b{re.escape(tok)}\b", doc_body) for tok in tokens[:2]):
                return True
    if form_family == "current_report" and _CONSOLIDATED_MARKER.search(title) and not cover_text:
        return True
    return False


def has_sub_consolidated_marker(sections: Sequence[Any]) -> bool:
    """Return True if any KM1 section in the document declares sub-/solo-consolidated scope."""
    for sec in sections:
        md = getattr(sec, "markdown", "") or ""
        low = md.lower()
        if "km1" in low and NON_GROUP_SCOPE.search(low):
            return True
    return False


def _detect_page_currency(text: str) -> str | None:
    low = _norm(text).lower()
    if re.search(r"(?:€|\beur\b|\beuro\b)", low):
        return "EUR"
    if re.search(r"(?:£|\bgbp\b|\bpounds?\b)", low):
        return "GBP"
    if re.search(r"(?:\$|\busd\b|\bdollars?\b)", low):
        return "USD"
    return None


@dataclass(frozen=True)
class ConsolidatedRequirements:
    locator: str
    cet1_req_pct: float
    tier1_req_pct: float
    total_cap_req_pct: float


@dataclass(frozen=True)
class OwnFundsSnapshot:
    document_id: str
    locator: str
    currency: str | None
    cet1_capital: float
    tier1_capital: float
    total_capital: float
    rwa: float
    cet1_ratio_pct: float
    tier1_ratio_pct: float
    total_capital_ratio_pct: float


@dataclass(frozen=True)
class CapitalRequirementsTable:
    document_id: str
    locator: str
    cet1_ratio_pct: float
    tier1_ratio_pct: float
    total_capital_ratio_pct: float
    cet1_req_pct: float
    tier1_req_pct: float
    total_capital_req_pct: float
    scope: str  # "pro_forma" | "reported"
    includes_quarter_profit: bool
    approx_headroom_bps: int | None
    basis: str


def parse_dated_three_tier_requirements(
    locator: str,
    markdown: str,
    target_end: str,
) -> ConsolidatedRequirements | None:
    """Parse consolidated dated three-tier requirements list (CET1, Tier 1, Total Capital)."""
    norm = _norm(markdown)
    low = norm.lower()
    if "cet1" not in low or "total capital" not in low:
        return None
    if NON_GROUP_SCOPE.search(low):
        return None

    when = date.fromisoformat(target_end)
    month_full = when.strftime("%B").lower()
    day = when.day
    year = when.year
    date_pat = (
        rf"(?:as\s+at|as\s+of|at|for)\s+"
        rf"(?:0?{day}\s+{month_full}\s+{year}|{month_full}\s+0?{day},?\s+{year}|"
        rf"{day:02d}[./\s]{when.month:02d}[./\s]{year}|{target_end})"
    )
    rx = re.compile(
        rf"(?P<lead>[^\n.]*\b(?:consolidated|group)\b[^\n.]*{date_pat}[^\n:]*:)"
        rf"\s*(?:[-*•]\s*)?(?P<cet1>\d{{1,2}}\.\d{{1,3}})%\s+cet\s*1(?:\s+capital)?\s+ratio\s*[;,]?"
        rf"\s*(?:[-*•]\s*)?(?P<t1>\d{{1,2}}\.\d{{1,3}})%\s+tier\s*1(?:\s+capital)?\s+ratio\s*[;,]?"
        rf"\s*(?:[-*•]\s*)?(?P<tc>\d{{1,2}}\.\d{{1,3}})%\s+total\s+capital\s+ratio",
        re.IGNORECASE,
    )
    flat = " ".join(norm.split())
    hits: set[tuple[float, float, float]] = set()
    for m in rx.finditer(flat):
        lead = m.group("lead")
        fut = _FUTURE_EFFECTIVE.search(lead)
        if fut and int(fut.group("yr")) != year:
            continue
        c_min = float(m.group("cet1"))
        t1_min = float(m.group("t1"))
        tc_min = float(m.group("tc"))
        if not (0.0 < c_min < t1_min < tc_min < 50.0):
            continue
        if (t1_min - c_min) < 1.45 or (tc_min - t1_min) < 1.95:
            continue
        hits.add((c_min, t1_min, tc_min))

    if len(hits) != 1:
        return None
    c_min, t1_min, tc_min = next(iter(hits))
    return ConsolidatedRequirements(
        locator=locator,
        cet1_req_pct=c_min,
        tier1_req_pct=t1_min,
        total_cap_req_pct=tc_min,
    )


def parse_own_funds_table(
    doc_id: str,
    locator: str,
    markdown: str,
    target_end: str,
    expected_currency: str,
) -> OwnFundsSnapshot | None:
    """Parse a dated Own Funds / RWA / Capital Ratios table and verify full tier arithmetic."""
    norm = _norm(markdown)
    low = norm.lower()
    if "own funds" not in low or "capital ratios" not in low:
        return None
    if NON_GROUP_SCOPE.search(low):
        return None

    page_ccy = _detect_page_currency(norm)
    if expected_currency and page_ccy and page_ccy != expected_currency.upper():
        return None

    when = date.fromisoformat(target_end)
    lines = norm.splitlines()
    col_line_idx = -1
    target_col_idx = -1
    for idx, line in enumerate(lines):
        matches = list(_DATE_DMY_SEP.finditer(line))
        if len(matches) < 2:
            continue
        for c_idx, m in enumerate(matches):
            dd, mm, yr = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if yr < 100:
                yr += 2000
            if (yr, mm, dd) == (when.year, when.month, when.day):
                col_line_idx = idx
                target_col_idx = c_idx
                break
        if col_line_idx >= 0:
            break

    if col_line_idx < 0 or target_col_idx < 0:
        return None

    body = lines[col_line_idx + 1 :]

    def _row_val(pattern: str, *, percent: bool) -> float | None:
        rx = re.compile(pattern, re.IGNORECASE)
        for ln in body:
            m = rx.search(ln)
            if not m:
                continue
            tail = ln[m.end() :]
            toks = _PCT_TOKEN.findall(tail) if percent else _AMT_DEC_TOKEN.findall(tail)
            if len(toks) > target_col_idx:
                return float(toks[target_col_idx].replace(",", ""))
        return None

    cet1_cap = _row_val(r"^\s*Common Equity Tier\s*1\s*\(CET\s*1\)", percent=False)
    t1_cap = _row_val(r"^\s*Tier\s*1\s*(?:\(T1\))?\b", percent=False)
    tc_cap = _row_val(r"^\s*Total\s+capital\s*(?:\(TC\))?\b", percent=False)
    rwa = _row_val(r"^\s*Total\s+risk[- ]weighted\s+(?:assets|exposure\s+amount)\b", percent=False)
    cet1_pct = _row_val(r"^\s*CET\s*1\s+(?:capital\s+)?ratio\b", percent=True)
    t1_pct = _row_val(r"^\s*Tier\s*1\s+(?:capital\s+)?ratio\b", percent=True)
    tc_pct = _row_val(r"^\s*Total\s+capital\s+ratio\b", percent=True)

    if None in (cet1_cap, t1_cap, tc_cap, rwa, cet1_pct, t1_pct, tc_pct):
        return None
    assert (
        cet1_cap is not None
        and t1_cap is not None
        and tc_cap is not None
        and rwa is not None
        and cet1_pct is not None
        and t1_pct is not None
        and tc_pct is not None
    )
    if rwa <= 0 or cet1_cap <= 0 or not (cet1_cap <= t1_cap <= tc_cap):
        return None
    # Strict arithmetic verification on all three tiers
    if (
        abs((cet1_cap / rwa) * 100.0 - cet1_pct) > 0.06
        or abs((t1_cap / rwa) * 100.0 - t1_pct) > 0.06
        or abs((tc_cap / rwa) * 100.0 - tc_pct) > 0.06
    ):
        return None

    return OwnFundsSnapshot(
        document_id=doc_id,
        locator=locator,
        currency=page_ccy,
        cet1_capital=cet1_cap,
        tier1_capital=t1_cap,
        total_capital=tc_cap,
        rwa=rwa,
        cet1_ratio_pct=cet1_pct,
        tier1_ratio_pct=t1_pct,
        total_capital_ratio_pct=tc_pct,
    )


def parse_capital_requirements_table(
    doc_id: str,
    locator: str,
    markdown: str,
    target_end: str,
    expected_currency: str,
) -> CapitalRequirementsTable | None:
    """Parse a dated Group solvency table with a Requirements column (CET1, Tier 1, Total Capital)."""
    norm = _norm(markdown)
    low = norm.lower()
    if "requirements" not in low or "cet1" not in low or "total capital" not in low:
        return None
    if NON_GROUP_SCOPE.search(low):
        return None
    if not re.search(r"\b(?:group|consolidated)\b", low):
        return None

    page_ccy = _detect_page_currency(norm)
    if expected_currency and page_ccy and page_ccy != expected_currency.upper():
        return None

    when = date.fromisoformat(target_end)
    lines = norm.splitlines()

    # Locate header row with date columns + Requirements column
    header_idx = -1
    target_col_idx = -1
    req_col_idx = -1
    n_cols = 0
    for idx, line in enumerate(lines):
        req_m = re.search(r"\bRequirements?\b", line, re.IGNORECASE)
        if not req_m:
            continue
        date_ms = [m for m in _DATE_DMY_SEP.finditer(line) if m.end() < req_m.start()]
        if not date_ms:
            continue
        found_target = -1
        for c_i, m in enumerate(date_ms):
            dd, mm, yr = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if yr < 100:
                yr += 2000
            if (yr, mm, dd) > (when.year, when.month, when.day):
                return None
            if (yr, mm, dd) == (when.year, when.month, when.day):
                if found_target >= 0:
                    return None
                found_target = c_i
        if found_target >= 0:
            # Only a bare, contemporaneous requirements column is supported.
            # A separate date or footnote can change when it takes effect.
            if line[req_m.end() :].strip() or _DATE_DMY_SEP.sub("", line[: req_m.start()]).strip():
                return None
            header_idx = idx
            target_col_idx = found_target
            req_col_idx = len(date_ms)
            n_cols = len(date_ms) + 1
            break

    if header_idx < 0:
        return None

    # Split footnotes from body
    fn_start = len(lines)
    for idx in range(header_idx + 1, len(lines)):
        if re.match(r"^\s*1\s+[A-Z]", lines[idx]) or re.match(r"^\s*1\.\s+[A-Z]", lines[idx]):
            fn_start = idx
            break
    body_lines = lines[header_idx + 1 : fn_start]
    pre_body_text = " ".join(lines[:header_idx])
    fn_text = " ".join(lines[fn_start:])

    def _extract_pair(pattern: str) -> tuple[float, float] | None:
        rx = re.compile(pattern, re.IGNORECASE)
        for ln in body_lines:
            m = rx.search(ln)
            if not m:
                continue
            tail = ln[m.end() :]
            toks = _PCT_TOKEN.findall(tail)
            if len(toks) == n_cols:
                return float(toks[target_col_idx]), float(toks[req_col_idx])
        return None

    cet1_pair = _extract_pair(r"^\s*CET\s*1(?:\s+ratio)?(?:\s*\(\d+\))?\b")
    t1_pair = _extract_pair(r"^\s*Tier\s*1(?:\s+ratio)?(?:\s*\(\d+\))?\b")
    tc_pair = _extract_pair(r"^\s*Total\s+Capital(?:\s+ratio)?(?:\s*\(\d+\))?\b")
    if not (cet1_pair and t1_pair and tc_pair):
        return None

    cet1_act, cet1_req = cet1_pair
    t1_act, t1_req = t1_pair
    tc_act, tc_req = tc_pair

    if not (0.0 < cet1_act <= t1_act <= tc_act < 100.0):
        return None
    if not (0.0 < cet1_req < t1_req < tc_req < 50.0):
        return None
    if (t1_req - cet1_req) < 1.45 or (tc_req - t1_req) < 1.95:
        return None

    # Parse footnotes for pro-forma / quarter-profit scope (ignore future-year footnotes)
    # Focus on footnote 1 (or any footnote not introducing a future effective year)
    fn_chunks = re.split(r"(?=\b[1-9]\s+[A-Z]|\b[1-9]\.\s+[A-Z])", fn_text)
    current_fn_text = " ".join(
        chunk
        for chunk in fn_chunks
        if not (
            (fut := _FUTURE_EFFECTIVE.search(chunk)) is not None
            and int(fut.group("yr")) != when.year
        )
    )
    cur_fn_low = current_fn_text.lower()
    basis_text = " ".join([*body_lines, current_fn_text])
    # Consume "fully phased-in" first so the same phrase cannot also
    # count as a transitional basis. Separate conflicting labels remain visible.
    basis_text, fully = re.subn(
        r"\bfully[- ](?:loaded|implemented|phased[- ]in)\b", "", basis_text, flags=re.I
    )
    phased = re.search(
        r"\b(?:transitional|phased[- ]in|including Basel [IV]+ phasing)\b", basis_text, re.I
    )
    if phased and fully:
        return None
    basis = "phased_in" if phased else "fully_implemented" if fully else "reported"
    is_pro_forma = bool(re.search(r"\bpro[- ]?forma\b", cur_fn_low))
    incl_q_profit = bool(
        re.search(
            r"\bincluding\s+(?:q[1-4]\s*\d{2}\s+results|quarterly\s+profits?|quarter\s+profit|interim\s+profits?)\b",
            cur_fn_low,
        )
    )
    # Extract optional issuer approximate headroom from main body above table (never future year)
    approx_bps: int | None = None
    approx_rx = re.compile(
        r"\b(?:around|approximately|approx\.?|~)\s*(\d{2,4})\s*(?:basis\s+points|bps)\d?\s+"
        r"above\s+(?:the\s+)?regulatory\s+requirement",
        re.IGNORECASE,
    )
    for m in approx_rx.finditer(pre_body_text):
        snippet = pre_body_text[max(0, m.start() - 120) : min(len(pre_body_text), m.end() + 60)]
        fut = _FUTURE_EFFECTIVE.search(snippet)
        if fut and int(fut.group("yr")) != when.year:
            continue
        approx_bps = int(m.group(1))
        break

    return CapitalRequirementsTable(
        document_id=doc_id,
        locator=locator,
        cet1_ratio_pct=cet1_act,
        tier1_ratio_pct=t1_act,
        total_capital_ratio_pct=tc_act,
        cet1_req_pct=cet1_req,
        tier1_req_pct=t1_req,
        total_capital_req_pct=tc_req,
        scope="pro_forma" if (is_pro_forma or incl_q_profit) else "reported",
        includes_quarter_profit=incl_q_profit,
        approx_headroom_bps=approx_bps,
        basis=basis,
    )


def parse_pipe_km1_table(
    lines: list[str],
    target_end: str,
) -> tuple[list[tuple[bool, str | None]], dict[str, str], dict[str, list[float]]] | None:
    """Parse a Markdown pipe-delimited KM1 table (e.g., native XLSX extractor output)."""
    when = date.fromisoformat(target_end)
    q_map = {(3, 31): 1, (6, 30): 2, (9, 30): 3, (12, 31): 4}
    target_q = q_map.get((when.month, when.day))
    target_yy = f"{when.year % 100:02d}"

    pipe_rows: list[list[str]] = []
    for raw in lines:
        s = raw.strip()
        if s.startswith("|") and s.endswith("|"):
            cells = [c.strip() for c in s[1:-1].split("|")]
            if all(re.match(r"^:?-{2,}:?$", c) or c == "" for c in cells):
                continue
            pipe_rows.append(cells)

    if len(pipe_rows) < 8:
        return None

    # Find date header row
    header_row_idx = -1
    data_col_indices: list[int] = []
    col_specs: list[tuple[bool, str | None]] = []
    for r_idx, cells in enumerate(pipe_rows):
        found_cols: list[tuple[int, bool, str | None]] = []
        for c_idx, cell in enumerate(cells):
            m = _PIPE_DATE_CELL.match(cell)
            if m:
                dd, mm, yr = int(m.group(1)), int(m.group(2)), int(m.group(3))
                if yr < 100:
                    yr += 2000
                found_cols.append(
                    (c_idx, (yr, mm, dd) == (when.year, when.month, when.day), m.group(4))
                )
                continue
            mq = _PIPE_Q_CELL.match(cell)
            if mq and target_q is not None:
                found_cols.append(
                    (c_idx, int(mq.group(1)) == target_q and mq.group(2) == target_yy, mq.group(3))
                )
                continue
            mm_d = _PIPE_MON_DATE_CELL.match(cell)
            if mm_d:
                mon = _MONTHS.get(mm_d.group(1).lower())
                if mon is not None:
                    found_cols.append(
                        (
                            c_idx,
                            (int(mm_d.group(3)), mon, int(mm_d.group(2)))
                            == (when.year, when.month, when.day),
                            mm_d.group(4),
                        )
                    )
        if len(found_cols) >= 2:
            header_row_idx = r_idx
            data_col_indices = [x[0] for x in found_cols]
            col_specs = [(x[1], x[2]) for x in found_cols]
            break

    if header_row_idx < 0 or not any(is_t for is_t, _ in col_specs):
        return None

    # Parse footnotes from rows after "Notes:" or numbered note rows
    footnotes: dict[str, str] = {}
    in_notes = False
    body_rows: list[list[str]] = []
    for cells in pipe_rows[header_row_idx + 1 :]:
        first_non_empty = next((c for c in cells if c), "")
        if re.match(r"^Notes?:?$", first_non_empty, re.IGNORECASE):
            in_notes = True
            continue
        if in_notes:
            m_note = re.match(r"^(\d{1,2})\.\s+(.+)$", first_non_empty)
            if m_note:
                footnotes[m_note.group(1)] = m_note.group(2).strip()
            continue
        body_rows.append(cells)

    row_patterns: dict[str, re.Pattern[str]] = {
        "cet1_cap": re.compile(r"^1\s+Common Equity Tier\s*1\s*\(CET\s*1\)\s*capital\b", re.I),
        "t1_cap": re.compile(r"^2\s+Tier\s*1\s*(?:\(T1\)\s*)?capital\b", re.I),
        "tc_cap": re.compile(r"^3\s+Total\s+capital\d?\b", re.I),
        "rwa": re.compile(r"^4\s+Total\s+risk(?:-weighted)?\s+exposure\s+amount\b", re.I),
        "cet1_pct": re.compile(r"^5\s+Common Equity Tier\s*1\s+ratio\s*\(%\)", re.I),
        "t1_pct": re.compile(r"^6\s+Tier\s*1\s+ratio\s*\(%\)", re.I),
        "tc_pct": re.compile(r"^7\s+Total\s+capital\s+ratio\s*\(%\)", re.I),
        "p2r": re.compile(r"^EU\s*7d\b.*(?:excessive|leverage)", re.I),
        "p2r_cet1": re.compile(r"^(?:EU\s*7e|UK\s*7a)\b.*CET\s*1", re.I),
        "p2r_t1": re.compile(r"^EU\s*7f\b.*Tier\s*1", re.I),
        "p2r_at1": re.compile(r"^UK\s*7b\b.*AT1", re.I),
        "p2r_t2": re.compile(r"^UK\s*7c\b.*T2", re.I),
        "tscr": re.compile(r"^(?:EU\s*7g|UK\s*7d)\b.*Total SREP own funds requirements", re.I),
        "cbr": re.compile(r"^11\s+Combined buffer requirement\s*\(%\)", re.I),
        "ocr": re.compile(r"^(?:EU|UK)\s*11a\b.*Overall capital requirements", re.I),
        "avail": re.compile(
            r"^12\s+CET\s*1\s+available after meeting the total SREP own funds", re.I
        ),
    }

    extracted: dict[str, list[float]] = {}
    first_data_col = min(data_col_indices)
    for cells in body_rows:
        if len(cells) <= max(data_col_indices):
            continue
        label_str = " ".join(c for c in cells[:first_data_col] if c).strip()
        if not label_str:
            continue
        for key, rx in row_patterns.items():
            if not rx.search(label_str):
                continue
            if key in extracted:
                return None
            vals: list[float] = []
            ok = True
            for c_idx in data_col_indices:
                raw_val = cells[c_idx].removesuffix("%").strip()
                if not re.fullmatch(r"(?:\d{1,3}(?:,\d{3})+|\d{1,15})(?:\.\d+)?", raw_val):
                    ok = False
                    break
                vals.append(float(raw_val.replace(",", "")))
            if ok and len(vals) == len(data_col_indices):
                extracted[key] = vals
            break

    # Detect whether ratios are stored as decimal fractions (e.g., 0.125 -> 12.5%)
    pct_keys = (
        "cet1_pct",
        "t1_pct",
        "tc_pct",
        "p2r",
        "p2r_cet1",
        "p2r_t1",
        "p2r_at1",
        "p2r_t2",
        "tscr",
        "cbr",
        "ocr",
        "avail",
    )
    if "cet1_pct" in extracted and all(0.0 < v < 1.0 for v in extracted["cet1_pct"]):
        for k in pct_keys:
            if k in extracted:
                extracted[k] = [v * 100.0 for v in extracted[k]]

    return col_specs, footnotes, extracted
