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
from collections.abc import Sequence
from datetime import date
from typing import TYPE_CHECKING, Any

from filings_library.financials import sanitize_filed_date
from filings_library.models import ArtifactKind, CompanyTarget
from filings_library.printed_numbers import (
    detect_currency_and_scale,
    parse_printed_number,
)
from filings_library.statement_tieout import infer_verified_calculations

if TYPE_CHECKING:
    from filings_library.cas import ContentAddressedStore
    from filings_library.store import FilingsStore

PDF_TREE_EXTRACTOR_VERSION = "pdf-layout-3"
_HIGHER_PRIORITY_METHODS = frozenset({"sec_xbrl", "esef_xbrl"})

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
            r"(?:condensed\s+)?consolidated\s+(?:condensed\s+)?statement[s]?\s+of\s+(?:profit|loss|income)"
            r"|(?:condensed\s+)?consolidated\s+income\s+statement\b",
            re.IGNORECASE,
        ),
    ),
    (
        "bs",
        re.compile(
            r"(?:condensed\s+)?consolidated\s+(?:condensed\s+)?statement[s]?\s+of\s+financial\s+position\b"
            r"|(?:condensed\s+)?consolidated\s+balance\s+sheet\b",
            re.IGNORECASE,
        ),
    ),
    (
        "cf",
        re.compile(
            r"(?:condensed\s+)?consolidated\s+(?:condensed\s+)?statement[s]?\s+of\s+cash\s+flows?\b"
            r"|(?:condensed\s+)?consolidated\s+cash\s+flow\s+statement\b",
            re.IGNORECASE,
        ),
    ),
)

_OTHER_STMT_HEADING_RE = re.compile(
    r"(?:consolidated\s+(?:condensed\s+)?statement[s]?\s+of\s+(?:changes\s+in\s+equity|comprehensive\s+income)\b"
    r"|statement[s]?\s+of\s+consolidated\s+(?:changes\s+in\s+equity|comprehensive\s+income)\b"
    r"|notes\s+to\s+the\s+(?:condensed\s+)?(?:consolidated\s+)?(?:interim\s+)?financial\s+(?:statements|information|report))",
    re.IGNORECASE,
)

_STOP_SECTION_RE = re.compile(
    r"^(?:other\s+comprehensive\s+(?:income|loss)|earnings\s*/?\s*\(?loss\)?\s*per\s+share"
    r"|loss\s*/?\s*\(?earnings\)?\s*per\s+share|basic\s+and\s+diluted\b|basic\s+eps\b"
    r"|the\s+(?:accompanying\s+)?notes\s+(?:on\s+page|form\s+an\s+integral))",
    re.IGNORECASE,
)

_FOOTER_LINE_RE = re.compile(
    r"^(?:<!--.*?-->|\*+\s+amount\s+is\s+less\s+than|\d{1,3}|-\s*\d{1,3}\s*-"
    r"|.*(?:annual|interim|quarterly)\s+report\s+\d{1,3}$"
    r"|\d{1,3}\s+.*(?:annual|interim|quarterly)\s+report)$",
    re.IGNORECASE,
)

_HEADER_NOISE_RE = re.compile(
    r"^(?:for\s+the\s+|as\s+at\b|at\s+\d|unaudited|audited|\(?unaudited\)?|\(?audited\)?"
    r"|\(?expressed\s+in\b|notes?$|\d{4}$|rmb|usd|hkd|aud|eur|gbp|us\$|hk\$|a\$|\$)",
    re.IGNORECASE,
)

_SECTION_HEADERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("non_current_assets", re.compile(r"^non-?current\s+assets$", re.I)),
    ("current_assets", re.compile(r"^current\s+assets$", re.I)),
    ("current_liabilities", re.compile(r"^current\s+liabilities$", re.I)),
    ("non_current_liabilities", re.compile(r"^non-?current\s+liabilities$", re.I)),
    (
        "equity",
        re.compile(r"^(?:capital\s+and\s+reserves|equity|shareholders['’]?\s+equity)$", re.I),
    ),
    ("operating", re.compile(r"^(?:cash\s+flows?\s+from\s+)?operating\s+activities$", re.I)),
    ("investing", re.compile(r"^(?:cash\s+flows?\s+from\s+)?investing\s+activities$", re.I)),
    ("financing", re.compile(r"^(?:cash\s+flows?\s+from\s+)?financing\s+activities$", re.I)),
)

# Canonical subtotal-family folding so sign-flipping labels stitch into one row across filings
_CANONICAL_ROW_FAMILIES: dict[str, tuple[tuple[re.Pattern[str], str], ...]] = {
    "pnl": (
        (re.compile(r"^(?:total\s+)?revenues?$", re.I), "pdf:pnl:revenue"),
        (re.compile(r"^cost\s+of\s+(?:sales|revenues?)$", re.I), "pdf:pnl:cost_of_revenue"),
        (
            re.compile(r"^gross\s+(?:profit|loss)(?:\s*/\s*\(?(?:loss|profit)\)?)?$", re.I),
            "pdf:pnl:gross_profit",
        ),
        (
            re.compile(
                r"^(?:operating\s+(?:profit|loss|income)(?:\s*/?\s*\(?(?:loss|profit)\)?)?|"
                r"(?:profit|loss)\s+from\s+operations)$",
                re.I,
            ),
            "pdf:pnl:operating_profit_loss",
        ),
        (
            re.compile(
                r"^(?:profit|loss)(?:\s*/?\s*\(?(?:loss|profit)\)?)?\s+before\s+(?:income\s+)?tax(?:ation)?$",
                re.I,
            ),
            "pdf:pnl:profit_loss_before_tax",
        ),
        (
            re.compile(
                r"^income\s+tax(?:\s+(?:expense|credit|benefit)(?:\s*/\s*\(?(?:credit|expense)\)?)?)?$",
                re.I,
            ),
            "pdf:pnl:income_tax",
        ),
        (
            re.compile(
                r"^(?:net\s+)?(?:profit|loss)(?:\s*/?\s*\(?(?:loss|profit)\)?)?\s+for\s+the\s+(?:year|period)$",
                re.I,
            ),
            "pdf:pnl:net_profit_loss",
        ),
    ),
    "bs": (
        (re.compile(r"^total\s+non-?current\s+assets$", re.I), "pdf:bs:total_non_current_assets"),
        (re.compile(r"^total\s+current\s+assets$", re.I), "pdf:bs:total_current_assets"),
        (re.compile(r"^total\s+assets$", re.I), "pdf:bs:total_assets"),
        (re.compile(r"^total\s+current\s+liabilities$", re.I), "pdf:bs:total_current_liabilities"),
        (
            re.compile(r"^total\s+non-?current\s+liabilities$", re.I),
            "pdf:bs:total_non_current_liabilities",
        ),
        (re.compile(r"^total\s+liabilities$", re.I), "pdf:bs:total_liabilities"),
        (
            re.compile(
                r"^net\s+current\s+(?:assets|liabilities)(?:\s*/\s*\(?(?:liabilities|assets)\)?)?$",
                re.I,
            ),
            "pdf:bs:net_current_assets",
        ),
        (
            re.compile(r"^total\s+assets\s+less\s+current\s+liabilities$", re.I),
            "pdf:bs:total_assets_less_current_liabilities",
        ),
        (
            re.compile(
                r"^net\s+(?:assets|liabilities)(?:\s*/\s*\(?(?:liabilities|assets)\)?)?$", re.I
            ),
            "pdf:bs:net_assets",
        ),
        (
            re.compile(
                r"^total\s+(?:equity|deficits?)(?:\s*/\s*\(?total\s+equity\s*[–—-]\s*deficit\)?)?$",
                re.I,
            ),
            "pdf:bs:total_equity",
        ),
    ),
    "cf": (
        (
            re.compile(
                r"^net\s+cash(?:\s+flows?)?\s+(?:\(used\s+in\)|generated\s+from|from|used\s+in).*operating\s+activities$",
                re.I,
            ),
            "pdf:cf:operating_cash_flow",
        ),
        (
            re.compile(
                r"^net\s+cash(?:\s+flows?)?\s+(?:\(used\s+in\)|generated\s+from|from|used\s+in).*investing\s+activities$",
                re.I,
            ),
            "pdf:cf:investing_cash_flow",
        ),
        (
            re.compile(
                r"^net\s+cash(?:\s+flows?)?\s+(?:\(used\s+in\)|generated\s+from|from|used\s+in).*financing\s+activities$",
                re.I,
            ),
            "pdf:cf:financing_cash_flow",
        ),
        (
            re.compile(
                r"^net\s+(?:increase|decrease)(?:\s*/\s*\(?(?:decrease|increase)\)?)?\s+in\s+cash",
                re.I,
            ),
            "pdf:cf:net_change_in_cash",
        ),
        (
            re.compile(r"^cash\s+and\s+cash\s+equivalents\s+at\s+(?:the\s+)?end\s+of", re.I),
            "pdf:cf:ending_cash",
        ),
    ),
}

_SPACE_MINUS_RE = re.compile(r"(?<=\s)([–—−-])\s+(?=\d)")
_NOTE_PAREN_RE = re.compile(r"\s*\(note[s]?\s+[0-9a-z().,\s-]+\)", re.I)
_TRAILING_NOTE_REF_RE = re.compile(r"\s+\d{1,2}(?:\([a-z0-9]+\))?(?:,\s*\d{1,2})?$")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(text: str) -> str:
    return _SLUG_RE.sub("_", (text or "").strip().lower()).strip("_")[:64] or "row"


def _canonical_concept(stmt_kind: str, section: str, label: str) -> str:
    cleaned = re.sub(r"\s+", " ", label.strip())
    for pat, canon in _CANONICAL_ROW_FAMILIES.get(stmt_kind, ()):
        if pat.match(cleaned):
            return canon
    sec_part = section or "main"
    return f"pdf:{stmt_kind}:{sec_part}:{_slug(cleaned)}"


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


def _parse_end_date_from_phrase(phrase: str, year: int, fy_end_month: int = 12) -> str:
    lower = phrase.lower()
    # Explicit "30 June" or "June 30"
    m1 = re.search(r"(\d{1,2})\s+([a-z]+)", lower)
    if m1 and m1.group(2) in _MONTH_MAP:
        mo = _MONTH_MAP[m1.group(2)]
        dy = min(int(m1.group(1)), _MONTH_DAYS[mo])
        return f"{year:04d}-{mo:02d}-{dy:02d}"
    m2 = re.search(r"([a-z]+)\s+(\d{1,2})", lower)
    if m2 and m2.group(1) in _MONTH_MAP:
        mo = _MONTH_MAP[m2.group(1)]
        dy = min(int(m2.group(2)), _MONTH_DAYS[mo])
        return f"{year:04d}-{mo:02d}-{dy:02d}"
    if "nine months" in lower or "three quarters" in lower or "9m" in lower:
        return f"{year:04d}-09-30"
    if "six months" in lower or "half" in lower or "6m" in lower:
        return f"{year:04d}-06-30"
    if "three months" in lower or "first quarter" in lower or "3m" in lower:
        return f"{year:04d}-03-31"
    mo = fy_end_month
    dy = _MONTH_DAYS.get(mo, 31)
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
    elif "nine months" in lower or "first three quarters" in lower:
        duration = "9M"
    elif "six months" in lower or "half-year" in lower or "half year" in lower:
        duration = "6M"
    elif "three months" in lower or "first quarter" in lower:
        duration = "3M"
    else:
        duration = "12M"

    # Find the line with column years (e.g. "2026   2025" or "2026 2025 2026 2025 2026 2025")
    year_tokens: list[int] = []
    year_line_idx = -1
    for idx, ln in enumerate(header_lines):
        # Ignore title lines like "For the year ended December 31, 2025"
        if (
            re.search(r"for\s+the\s+|ended\s+|as\s+at\s+.*20\d{2}\s*$", ln, re.I)
            and len(re.findall(r"\b20\d{2}\b", ln)) == 1
        ):
            continue
        yrs = [int(y) for y in re.findall(r"\b(20\d{2})\b", ln)]
        if len(yrs) >= 2:
            year_tokens = yrs
            year_line_idx = idx
            break

    if not year_tokens:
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

    # For Balance Sheet, each column can have its own month/day ("30 June 2026", "31.12.2025")
    col_dates: list[str] = []
    if stmt_kind == "bs":
        # Collect explicit month/day mentions from the 2 lines above or on year_line_idx
        date_zone = " ".join(header_lines[max(0, year_line_idx - 2) : year_line_idx + 1])
        day_months: list[tuple[int, int]] = []
        dotted_dates = list(re.finditer(r"\b(\d{1,2})\.(\d{1,2})\.(20\d{2})\b", date_zone))
        if len(dotted_dates) >= 2:
            for dm in dotted_dates:
                dy_i, mo_i = int(dm.group(1)), int(dm.group(2))
                if 1 <= mo_i <= 12:
                    day_months.append((mo_i, min(dy_i, _MONTH_DAYS[mo_i])))
        else:
            for m in re.finditer(
                r"(?:(\d{1,2})\s+([a-z]+)|([a-z]+)\s+(\d{1,2}))", date_zone, re.IGNORECASE
            ):
                if m.group(1) and m.group(2).lower() in _MONTH_MAP:
                    mo = _MONTH_MAP[m.group(2).lower()]
                    day_months.append((mo, min(int(m.group(1)), _MONTH_DAYS[mo])))
                elif m.group(3) and m.group(3).lower() in _MONTH_MAP:
                    mo = _MONTH_MAP[m.group(3).lower()]
                    day_months.append((mo, min(int(m.group(4)), _MONTH_DAYS[mo])))
        for i, yr in enumerate(year_tokens):
            if i < len(day_months):
                mo, dy = day_months[i]
                col_dates.append(f"{yr:04d}-{mo:02d}-{dy:02d}")
            elif day_months:
                mo, dy = day_months[-1]
                col_dates.append(f"{yr:04d}-{mo:02d}-{dy:02d}")
            else:
                col_dates.append(_parse_end_date_from_phrase(header_text, yr, fy_end_month))
    else:
        for yr in year_tokens:
            col_dates.append(_parse_end_date_from_phrase(header_text, yr, fy_end_month))

    # Handle 6-column Continuing / Discontinued / Total tables (pick rightmost 2 = Total)
    if total_cols == 6 and "total" in lower:
        sel_idx = [4, 5]
    elif total_cols == 4 and "total" in lower:
        sel_idx = [2, 3]
    else:
        sel_idx = list(range(min(total_cols, 4)))

    selected = [(col_dates[i], duration) for i in sel_idx]
    return selected, total_cols, sel_idx


def _split_label_and_values(
    line: str, expected_cols: int
) -> tuple[str, list[tuple[str, float]] | None]:
    """Extract `(label, [(printed_tok, value), ...])` right-to-left from a table line."""
    # Normalize space-separated negative signs like "– 554" -> "−554"
    norm_line = _SPACE_MINUS_RE.sub(r"−", line.rstrip())
    if not norm_line.strip():
        return "", None

    # Tokenize from right to left on whitespace
    tokens = list(re.finditer(r"\S+", norm_line))
    if not tokens:
        return "", None

    found_right: list[tuple[int, str, float]] = []
    idx = len(tokens) - 1
    while idx >= 0 and len(found_right) < expected_cols:
        tok_str = tokens[idx].group(0)
        parsed = parse_printed_number(tok_str)
        if parsed is None or parsed.percent:
            break
        found_right.append((tokens[idx].start(), tok_str, parsed.preferred_reading))
        idx -= 1

    if len(found_right) < expected_cols:
        return norm_line.strip(), None

    found_right.reverse()
    first_val_pos = found_right[0][0]
    raw_label = norm_line[:first_val_pos].strip()

    # Strip inline "(note 42)" and trailing Note-column token ("3", "4(a)", "14(b)")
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
            if _STOP_SECTION_RE.match(stripped):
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

                base_concept = _canonical_concept(stmt_kind, active_section, full_label)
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
                # Check if this is a section header
                matched_sec = False
                for sec_slug, sec_pat in _SECTION_HEADERS:
                    if sec_pat.match(stripped):
                        active_section = sec_slug
                        active_section_label = stripped
                        pending_label = []
                        parsed_rows.append(
                            {
                                "concept": f"pdf:{stmt_kind}:{sec_slug}:header",
                                "label": stripped,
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
                    continue

                if not in_body and ln_idx < 14:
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

    # Discover candidate statement page groups (explicitly preferring IFRS over PRC GAAP)
    candidates: dict[str, list[tuple[int, int, int]]] = {"pnl": [], "bs": [], "cf": []}
    n_secs = len(sections)
    for idx, (_loc, text) in enumerate(sections):
        kind = _classify_page_heading(text)
        if kind is None:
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
            if parsed is not None:
                statements[kind] = parsed
                break

    if not statements:
        return None

    # Drop any individual value cells whose inferred end date exceeds filing_date by > 7 days
    for kind in list(statements.keys()):
        kept_rows: list[dict[str, Any]] = []
        for r in statements[kind].get("rows") or ():
            if r.get("is_abstract"):
                kept_rows.append(r)
                continue
            valid_vals = [
                v
                for v in (r.get("values") or ())
                if not _exceeds_filing_date(str(v.get("end") or ""), clean_filing)
            ]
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


def sync_pdf_statement_trees_for_company(
    company: CompanyTarget,
    store: FilingsStore,
    cas: ContentAddressedStore,
    *,
    max_filings: int = 12,
) -> int:
    """Extract Contract A statement trees from periodic PDF filings for `company`."""
    rows = store.conn.execute(
        """
        SELECT document_id, form_type, form_family, filing_date, period_end, source_sha256
        FROM documents
        WHERE source_key = ?
          AND LOWER(source_mime) LIKE '%pdf%'
          AND form_family IN ('annual_report', 'interim_report', 'quarterly_report', 'results_release')
        ORDER BY filing_date DESC, document_id DESC
        LIMIT ?
        """,
        (company.source_key, max(1, int(max_filings))),
    ).fetchall()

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

        doc_filing_date = sanitize_filed_date(str(doc["filing_date"] or ""))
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
            filing_date=str(doc["filing_date"] or ""),
            period_end=str(doc["period_end"] or ""),
            fy_end_month=company.fy_end_month,
            default_currency=default_ccy,
            pdf_bytes=pdf_bytes,
        )
        if tree is None:
            store.append_document_warning(doc_id, "pdf_statements:quarantined_no_verified_tables")
            continue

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
