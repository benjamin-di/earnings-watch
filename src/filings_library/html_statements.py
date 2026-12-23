"""Deterministic HTML/Markdown pipe-table primary financial statement extractor (Contract A).

Extracts Income Statement (`pnl`), Balance Sheet (`bs`), and Cash Flow (`cf`) trees from
stored Markdown pipe tables of SEC HTML filings that lack XBRL linkbases (e.g., IPO
prospectuses `424B4`/`S-1`/`F-1` and foreign private issuer `6-K` interim reports):

- Order-based header/value zipping (immune to HTML `colspan` currency spacer shifts)
- Mixed-duration column headers (`Year Ended` 12M alongside `Nine Months Ended` 9M, or
  `Three months` 3M alongside `Six months` 6M / `Nine months` 9M)
- Multi-page `(continued)` table merging (e.g., `F-5` + `F-6` Balance Sheets, `F-12` + `F-13` CF)
- Unlabeled section subtotal synthesis (e.g., Total current assets)
- Weighted (`+1.0` / `-1.0`) stack-reduction calculation inference handling both literal-signed
  and expense-magnitude presentations (`Cost of sales`, `Operating expenses`, `Income tax expense`)
- Strict tie-out gate & lower priority than `sec_xbrl`/`esef_xbrl`
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from filings_library.financials import sanitize_filed_date
from filings_library.models import ArtifactKind, CompanyTarget
from filings_library.pdf_statements import (
    _MONTH_DAYS,
    _MONTH_MAP,
    _SECTION_HEADERS,
)
from filings_library.printed_numbers import (
    detect_currency_and_scale,
    parse_printed_number,
)
from filings_library.statement_tieout import (
    canonical_statement_concept,
    infer_verified_calculations,
    slugify_label,
)

if TYPE_CHECKING:
    from filings_library.cas import ContentAddressedStore
    from filings_library.store import FilingsStore

HTML_TREE_EXTRACTOR_VERSION = "html-table-5"
_HIGHER_PRIORITY_METHODS = frozenset({"sec_xbrl", "esef_xbrl"})

_SPACER_TOKENS = frozenset({"", "$", "w", "₩", "€", "£", "¥", "us$", "hk$", "a$", "krw", "usd"})

_HTML_STMT_HEADINGS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "pnl",
        re.compile(
            r"^(?:condensed\s+)?consolidated\s+(?:interim\s+)?(?:condensed\s+)?statements?\s+of\s+"
            r"(?:operations|income|profit\s+or\s+loss|comprehensive\s+income(?:\s*\(loss\))?)"
            r"(?:\s*\(continued\))?$",
            re.IGNORECASE,
        ),
    ),
    (
        "bs",
        re.compile(
            r"^(?:condensed\s+)?consolidated\s+(?:interim\s+)?(?:condensed\s+)?(?:balance\s+sheets?|"
            r"statements?\s+of\s+financial\s+position)(?:\s*\(continued\))?$",
            re.IGNORECASE,
        ),
    ),
    (
        "cf",
        re.compile(
            r"^(?:condensed\s+)?consolidated\s+(?:interim\s+)?(?:condensed\s+)?statements?\s+of\s+"
            r"cash\s+flows?(?:\s*\(continued\))?$",
            re.IGNORECASE,
        ),
    ),
)

_STOP_PNL_RE = re.compile(
    r"^(?:other\s+comprehensive\s+(?:income|loss)|earnings\s*/?\s*\(?loss\)?\s*per\s+share"
    r"|net\s+(?:income|loss)\s+per\s+share|basic\s+and\s+diluted\b"
    r"|weighted-?average\s+shares\b|total\s+comprehensive\s+(?:income|loss))",
    re.IGNORECASE,
)

_TOTAL_LABEL_RE = re.compile(
    r"^(?:total\b|gross\s+(?:profit|loss)|operating\s+(?:profit|loss|income)"
    r"|(?:profit|loss)\s+(?:before|for\s+the)|net\s+(?:income|loss|cash|increase|decrease|assets|current\s+assets)"
    r"|cash(?:,\s*cash\s+equivalents)?(?:\s+and\s+(?:cash\s+equivalents|restricted\s+cash))?\s+at\s+(?:the\s+)?end)",
    re.IGNORECASE,
)


def _canonical_html_concept(stmt_kind: str, section: str, label: str) -> str:
    canon = canonical_statement_concept(stmt_kind, section, label, prefix="html")
    if canon.startswith("pdf:"):
        return canon
    cleaned = re.sub(r"\s+", " ", label.strip().rstrip(":"))
    if stmt_kind == "pnl":
        low = cleaned.lower()
        if low in {"operating loss", "operating profit", "operating income"}:
            return "pdf:pnl:operating_profit_loss"
        if low in {"net loss", "net income", "profit for the period", "loss for the period"}:
            return "pdf:pnl:net_profit_loss"
        if "before provision for income taxes" in low or "before income tax" in low:
            return "pdf:pnl:profit_loss_before_tax"
    sec_part = section or "main"
    return f"html:{stmt_kind}:{sec_part}:{slugify_label(cleaned)}"


def _split_pipe_cells(line: str) -> list[str]:
    stripped = line.strip()
    if not (stripped.startswith("|") and stripped.endswith("|")):
        return []
    return [c.strip() for c in stripped[1:-1].split("|")]


def _is_separator_row(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c)


def _extract_pipe_table_blocks(markdown: str) -> list[dict[str, Any]]:
    """Find standalone statement headings immediately followed by Markdown pipe tables."""
    lines = markdown.splitlines()
    blocks: list[dict[str, Any]] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i].strip()
        if not line or line.startswith("|"):
            i += 1
            continue

        matched_kind: str | None = None
        for kind, pat in _HTML_STMT_HEADINGS:
            if pat.match(line):
                matched_kind = kind
                break
        if matched_kind is None:
            i += 1
            continue

        is_continued = "continued" in line.lower()
        # Look ahead up to 10 non-empty lines for the pipe table start
        pre_lines: list[str] = [line]
        j = i + 1
        table_start = -1
        non_empty_seen = 0
        while j < n and non_empty_seen < 8:
            s = lines[j].strip()
            if not s:
                j += 1
                continue
            if s.startswith("|"):
                table_start = j
                break
            pre_lines.append(s)
            non_empty_seen += 1
            j += 1

        if table_start == -1:
            i += 1
            continue

        # Collect contiguous pipe table lines
        table_lines: list[str] = []
        k = table_start
        while k < n:
            s = lines[k].strip()
            if s.startswith("|") and s.endswith("|"):
                table_lines.append(s)
                k += 1
            else:
                break

        if len(table_lines) >= 4:
            blocks.append(
                {
                    "kind": matched_kind,
                    "title": line,
                    "is_continued": is_continued,
                    "pre_lines": pre_lines,
                    "table_lines": table_lines,
                    "start_line": i,
                }
            )
        i = k

    return blocks


def _parse_date_month_day(text: str, default_month: int = 12) -> tuple[int, int]:
    lower = text.lower()
    m1 = re.search(r"([a-z]+)\s+(\d{1,2})\b", lower)
    if m1 and m1.group(1) in _MONTH_MAP:
        mo = _MONTH_MAP[m1.group(1)]
        return mo, min(int(m1.group(2)), _MONTH_DAYS[mo])
    m2 = re.search(r"\b(\d{1,2})\s+([a-z]+)", lower)
    if m2 and m2.group(2) in _MONTH_MAP:
        mo = _MONTH_MAP[m2.group(2)]
        return mo, min(int(m2.group(1)), _MONTH_DAYS[mo])
    return default_month, _MONTH_DAYS.get(default_month, 31)


def _parse_pipe_header_periods(
    pre_lines: list[str],
    header_rows: list[list[str]],
    *,
    stmt_kind: str,
    fy_end_month: int = 12,
) -> tuple[list[tuple[str, str]], bool]:
    """Parse ordered `(end, duration)` tuples and `has_notes_col` from pipe-table headers."""
    has_notes_col = False
    for hrow in header_rows:
        for cell in hrow[1:3]:
            if re.fullmatch(r"notes?", cell.strip(), re.I):
                has_notes_col = True
                break

    pre_text = " ".join(pre_lines)
    all_header_text = pre_text + "\n" + "\n".join(" | ".join(r) for r in header_rows)

    # 1. Explicit full dates in a single header row (e.g., "September 30, 2026 | December 31, 2025")
    if stmt_kind == "bs":
        full_dates: list[tuple[str, str]] = []
        for hrow in header_rows:
            found_in_row: list[tuple[str, str]] = []
            for cell in hrow[1:]:
                m_yr = re.search(r"\b(20\d{2})\b", cell)
                if m_yr and any(mo in cell.lower() for mo in _MONTH_MAP):
                    yr = int(m_yr.group(1))
                    mo, dy = _parse_date_month_day(cell, fy_end_month)
                    found_in_row.append((f"{yr:04d}-{mo:02d}-{dy:02d}", "instant"))
            if len(found_in_row) >= 2:
                full_dates = found_in_row
                break
        if full_dates:
            return full_dates, has_notes_col

        # Two-row BS header: row A has "As of December 31, | | As of September 30," and row B has "2024 | 2025 | 2026"
        group_row = header_rows[0] if header_rows else []
        year_row: list[str] = []
        for hrow in header_rows:
            if sum(1 for c in hrow[1:] if re.fullmatch(r"20\d{2}", c.strip())) >= 2:
                year_row = hrow
                break
        if year_row:
            periods: list[tuple[str, str]] = []
            active_md = _parse_date_month_day(pre_text, fy_end_month)
            for idx in range(1, len(year_row)):
                if idx < len(group_row) and group_row[idx].strip():
                    if any(mo in group_row[idx].lower() for mo in _MONTH_MAP):
                        active_md = _parse_date_month_day(group_row[idx], fy_end_month)
                y_txt = year_row[idx].strip()
                if re.fullmatch(r"20\d{2}", y_txt):
                    yr = int(y_txt)
                    periods.append((f"{yr:04d}-{active_md[0]:02d}-{active_md[1]:02d}", "instant"))
            if periods:
                return periods, has_notes_col

    # 2. Sub-duration row (SK hynix Q3/H1: "Three months | Nine months | Three months | Nine months")
    dur_tokens: list[str] = []
    for hrow in header_rows:
        row_durs: list[str] = []
        for cell in hrow[1:]:
            low = cell.strip().lower()
            if "three month" in low or "3 month" in low:
                row_durs.append("3M")
            elif "six month" in low or "6 month" in low:
                row_durs.append("6M")
            elif "nine month" in low or "9 month" in low:
                row_durs.append("9M")
            elif "twelve month" in low or "year ended" in low:
                row_durs.append("12M")
        if len(row_durs) >= 2:
            dur_tokens = row_durs
            break

    if dur_tokens:
        # Collect years from the year row above dur_tokens (e.g. [2026, 2025])
        yrs: list[int] = []
        for hrow in header_rows:
            found_yrs = [int(c.strip()) for c in hrow[1:] if re.fullmatch(r"20\d{2}", c.strip())]
            if len(found_yrs) >= 2:
                yrs = found_yrs
                break
        mo, dy = _parse_date_month_day(all_header_text, fy_end_month)
        periods = []
        if yrs and len(dur_tokens) % len(yrs) == 0:
            per_yr = len(dur_tokens) // len(yrs)
            for idx, dur in enumerate(dur_tokens):
                yr = yrs[idx // per_yr]
                periods.append((f"{yr:04d}-{mo:02d}-{dy:02d}", dur))
            return periods, has_notes_col

    # 3. Mixed-duration top-group row (Anthropic: "Year Ended December 31 | | | Nine Months Ended September 30 | |")
    # paired with year row ("2023 | 2024 | 2025 | 2025 | 2026")
    group_row = header_rows[0] if header_rows else []
    year_row = []
    for hrow in header_rows:
        if sum(1 for c in hrow[1:] if re.fullmatch(r"20\d{2}", c.strip())) >= 2:
            year_row = hrow
            break

    if year_row:
        periods = []
        default_dur = "12M"
        low_pre = pre_text.lower()
        if "nine-month" in low_pre or "nine months" in low_pre:
            default_dur = "9M"
        elif "six-month" in low_pre or "six months" in low_pre:
            default_dur = "6M"
        elif "three-month" in low_pre or "three months" in low_pre:
            default_dur = "3M"
        active_dur = default_dur
        active_md = _parse_date_month_day(pre_text, fy_end_month)

        for idx in range(1, len(year_row)):
            if idx < len(group_row) and group_row[idx].strip():
                g = group_row[idx].strip().lower()
                if "year ended" in g or "years ended" in g:
                    active_dur = "12M"
                    active_md = _parse_date_month_day(g, fy_end_month)
                elif "nine month" in g:
                    active_dur = "9M"
                    active_md = _parse_date_month_day(g, 9)
                elif "six month" in g:
                    active_dur = "6M"
                    active_md = _parse_date_month_day(g, 6)
                elif "three month" in g:
                    active_dur = "3M"
                    active_md = _parse_date_month_day(g, 3)
            y_txt = year_row[idx].strip()
            if re.fullmatch(r"20\d{2}", y_txt):
                yr = int(y_txt)
                periods.append((f"{yr:04d}-{active_md[0]:02d}-{active_md[1]:02d}", active_dur))
        if periods:
            return periods, has_notes_col

    return [], has_notes_col


def _parse_html_statement_group(
    group: list[dict[str, Any]],
    *,
    stmt_kind: str,
    locator: str,
    fy_end_month: int = 12,
    default_currency: str = "",
) -> dict[str, Any] | None:
    """Parse one statement (including any `(continued)` pipe tables) into a Contract A block."""
    if not group:
        return None
    first = group[0]
    title = re.sub(r"\s*\(continued\)\s*$", "", first["title"], flags=re.I).strip()

    # Separate header rows from data rows in the first table
    first_cells = [_split_pipe_cells(ln) for ln in first["table_lines"]]
    first_cells = [c for c in first_cells if c and not _is_separator_row(c)]
    if len(first_cells) < 3:
        return None

    header_rows: list[list[str]] = []
    data_start = 0
    for idx, cells in enumerate(first_cells[:5]):
        non_empty = [c for c in cells[1:] if c.strip()]
        # Header rows contain years, dates, "Notes", "Three months", "(unaudited)", or unit captions
        has_num_data = False
        if idx > 0 and cells[0].strip() and not cells[0].strip().startswith("("):
            parsed_vals = [
                parse_printed_number(c)
                for c in non_empty
                if c.strip().lower() not in _SPACER_TOKENS
            ]
            if sum(1 for p in parsed_vals if p is not None) >= 2:
                has_num_data = True
        if has_num_data or (
            idx > 0 and not non_empty and cells[0].strip() and not cells[0].strip().startswith("(")
        ):
            data_start = idx
            break
        header_rows.append(cells)
        data_start = idx + 1

    header_context = "\n".join(first["pre_lines"] + [" | ".join(r) for r in header_rows])
    currency, scale = detect_currency_and_scale(header_context, default_currency=default_currency)
    if not currency:
        low_ctx = header_context.lower()
        if "korean won" in low_ctx or "| w |" in "\n".join(first["table_lines"][:10]).lower():
            currency = "KRW"
        elif "$" in "\n".join(first["table_lines"][:10]):
            currency = "USD"
    if scale == 1.0 and "in millions" in header_context.lower():
        scale = 1_000_000.0

    periods, has_notes_col = _parse_pipe_header_periods(
        first["pre_lines"],
        header_rows,
        stmt_kind=stmt_kind,
        fy_end_month=fy_end_month,
    )
    if len(periods) < 2:
        return None
    ncols = len(periods)

    # Collect all body rows across table 0 + any `(continued)` tables
    all_body_cells: list[list[str]] = list(first_cells[data_start:])
    for cont in group[1:]:
        c_rows = [_split_pipe_cells(ln) for ln in cont["table_lines"]]
        c_rows = [c for c in c_rows if c and not _is_separator_row(c)]
        for idx, cells in enumerate(c_rows):
            # Skip repeated header rows on continuation tables
            if idx < 4 and (
                not cells[0].strip()
                or cells[0].strip().startswith("(")
                or any("ended" in c.lower() or "as of" in c.lower() for c in cells)
            ):
                continue
            all_body_cells.append(cells)

    parsed_rows: list[dict[str, Any]] = []
    active_section = ""
    active_section_label = ""
    seen_concepts: dict[str, int] = {}

    for cells in all_body_cells:
        raw_label = re.sub(r"\s+", " ", (cells[0] if cells else "").strip())
        if stmt_kind == "pnl" and raw_label and _STOP_PNL_RE.match(raw_label):
            break

        # Extract numeric cells in order (skipping Notes col and empty/currency spacer cells)
        start_c = 2 if (has_notes_col and len(cells) > 2) else 1
        nums_found: list[tuple[str, float]] = []
        for c in cells[start_c:]:
            tok = c.strip()
            if tok.lower() in _SPACER_TOKENS:
                continue
            parsed = parse_printed_number(tok)
            if parsed is not None and not parsed.percent:
                nums_found.append((tok, parsed.preferred_reading))

        if len(nums_found) < ncols:
            # Section header row (no numeric values)
            if raw_label:
                clean_sec = raw_label.rstrip(":")
                for sec_slug, sec_pat in _SECTION_HEADERS:
                    if sec_pat.match(clean_sec):
                        active_section = sec_slug
                        active_section_label = clean_sec
                        parsed_rows.append(
                            {
                                "concept": f"html:{stmt_kind}:{sec_slug}:header",
                                "label": clean_sec,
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
                        break
            continue

        # Take the exact `ncols` values (rightmost if a note number slipped into col 1)
        vals = nums_found[-ncols:]
        is_unlabeled = not raw_label
        label = (
            f"Total {active_section_label}"
            if (is_unlabeled and active_section_label)
            else (raw_label or "Subtotal")
        )
        # Compact excessively verbose par-value stock descriptions on BS
        if len(label) > 90 and ";" in label:
            label = label.split(";", 1)[0].strip()

        is_total = is_unlabeled or bool(_TOTAL_LABEL_RE.match(label))
        base_concept = _canonical_html_concept(stmt_kind, active_section, label)
        cnt = seen_concepts.get(base_concept, 0) + 1
        seen_concepts[base_concept] = cnt
        concept = base_concept if cnt == 1 else f"{base_concept}_{cnt}"

        scaled_vals = [round(v * scale, 2) for _, v in vals]
        values_payload = [
            {
                "end": periods[k][0],
                "duration": periods[k][1],
                "val": scaled_vals[k],
                "unit": currency,
                "locator": locator,
                "printed_value": vals[k][0],
            }
            for k in range(ncols)
        ]
        parsed_rows.append(
            {
                "concept": concept,
                "label": label,
                "depth": 0 if is_total else (1 if active_section else 0),
                "is_abstract": False,
                "is_total": is_total,
                "parent_concept": f"html:{stmt_kind}:{active_section}:header"
                if active_section
                else "",
                "values": values_payload,
                "_section": active_section,
                "_unlabeled": is_unlabeled,
                "_nums": scaled_vals,
            }
        )

    data_rows = [r for r in parsed_rows if not r["is_abstract"]]
    if len(data_rows) < 3:
        return None

    calculations, subtotals_by_concept = infer_verified_calculations(
        data_rows,
        stmt_kind=stmt_kind,
        ncols=ncols,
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


_INTERIM_TITLE_RE = re.compile(r"\b(?:interim|condensed)\b", re.I)


def _merge_html_statement_periods(
    primary: dict[str, Any],
    secondary: dict[str, Any],
) -> dict[str, Any]:
    """Merge non-overlapping period values from a secondary statement (e.g. interim) into primary (audited annual)."""
    if (primary.get("unit") or "").upper() != (secondary.get("unit") or "").upper():
        return primary
    primary_rows = primary.get("rows") or []
    by_concept: dict[str, dict[str, Any]] = {
        str(r.get("concept") or ""): r
        for r in primary_rows
        if not r.get("is_abstract") and r.get("concept")
    }
    existing_keys_by_concept: dict[str, set[tuple[str, str]]] = {
        c: {
            (str(v.get("end") or ""), str(v.get("duration") or "")) for v in (r.get("values") or ())
        }
        for c, r in by_concept.items()
    }
    merged_any = False
    for srow in secondary.get("rows") or ():
        if srow.get("is_abstract"):
            continue
        concept = str(srow.get("concept") or "")
        if not concept:
            continue
        if concept not in by_concept:
            cloned = dict(srow)
            cloned["values"] = list(srow.get("values") or ())
            primary_rows.append(cloned)
            by_concept[concept] = cloned
            existing_keys_by_concept[concept] = {
                (str(v.get("end") or ""), str(v.get("duration") or "")) for v in cloned["values"]
            }
            merged_any = True
            continue
        seen = existing_keys_by_concept[concept]
        for val in srow.get("values") or ():
            key = (str(val.get("end") or ""), str(val.get("duration") or ""))
            if key not in seen:
                by_concept[concept].setdefault("values", []).append(val)
                seen.add(key)
                merged_any = True
    if merged_any:
        existing_calc_parents = {
            str(c.get("parent") or "") for c in (primary.get("calculations") or ())
        }
        for calc in secondary.get("calculations") or ():
            if str(calc.get("parent") or "") not in existing_calc_parents:
                primary.setdefault("calculations", []).append(calc)
                existing_calc_parents.add(str(calc.get("parent") or ""))
    return primary


def extract_html_statement_tree(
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
) -> dict[str, Any] | None:
    """Extract Contract A `statement_tree.json` from stored HTML/Markdown pipe-table sections."""
    if not sections:
        return None

    # Group statement blocks per kind, merging `(continued)` tables into the preceding block
    groups_by_kind: dict[str, list[tuple[str, list[dict[str, Any]]]]] = {
        "pnl": [],
        "bs": [],
        "cf": [],
    }
    for locator, markdown in sections:
        blocks = _extract_pipe_table_blocks(markdown or "")
        for blk in blocks:
            kind = blk["kind"]
            if (
                blk["is_continued"]
                and groups_by_kind[kind]
                and groups_by_kind[kind][-1][0] == locator
            ):
                groups_by_kind[kind][-1][1].append(blk)
            else:
                groups_by_kind[kind].append((locator, [blk]))

    statements: dict[str, dict[str, Any]] = {}
    for kind in ("pnl", "bs", "cf"):
        # Prefer audited full-year statements over condensed/interim ones when a prospectus
        # (424B4/F-1/S-1) contains both, then rank by table size; merge non-overlapping
        # interim periods into the primary statement so neither cadence is lost.
        ranked = sorted(
            groups_by_kind[kind],
            key=lambda item: (
                not bool(_INTERIM_TITLE_RE.search(item[1][0]["title"])),
                sum(len(b["table_lines"]) for b in item[1]),
            ),
            reverse=True,
        )
        primary: dict[str, Any] | None = None
        primary_is_interim: bool | None = None
        for locator, grp in ranked:
            is_interim = bool(_INTERIM_TITLE_RE.search(grp[0]["title"]))
            if primary is not None and is_interim == primary_is_interim:
                continue
            parsed = _parse_html_statement_group(
                grp,
                stmt_kind=kind,
                locator=locator,
                fy_end_month=fy_end_month,
                default_currency=default_currency,
            )
            if parsed is None:
                continue
            if primary is None:
                primary = parsed
                primary_is_interim = is_interim
            else:
                primary = _merge_html_statement_periods(primary, parsed)
                break
        if primary is not None:
            statements[kind] = primary

    if not statements:
        return None

    eff_period_end = sanitize_filed_date(period_end)
    if not eff_period_end:
        ends = [
            str(v.get("end") or "")
            for st in statements.values()
            for r in st.get("rows") or ()
            for v in r.get("values") or ()
            if v.get("end")
        ]
        eff_period_end = max(ends) if ends else sanitize_filed_date(filing_date)

    return {
        "schema_version": 1,
        "source_method": "sec_html_table",
        "extractor_version": HTML_TREE_EXTRACTOR_VERSION,
        "document_id": document_id,
        "source_key": source_key,
        "accession": f"html:{document_id[:16]}",
        "form_type": form_type,
        "form_family": form_family,
        "filing_date": sanitize_filed_date(filing_date) or eff_period_end,
        "period_end": eff_period_end,
        "statements": statements,
    }


_POWERS_OF_THOUSAND = (1.0, 1e3, 1e6, 1e9)


def _in_tagged_units(
    tree: dict[str, Any], tagged: Mapping[str, float], *, must_agree: bool
) -> dict[str, Any] | None:
    """`tree` in the units of the figures the issuer tagged, or `None` if it contradicts them.

    A report can name "€ million" far from its tables. Its balance sheet total then shows by what
    the printed figures have to be multiplied. `must_agree` is for a tagged report, whose own tags
    say what is right: tables that cannot be held against them are not used. A statement that
    names a unit of its own, unlike the balance sheet, has been scaled by it already.
    """
    sheet = (tree.get("statements") or {}).get("bs") or {}
    totals = {
        str(value.get("end") or ""): float(value.get("val") or 0.0)
        for row in sheet.get("rows") or ()
        if str(row.get("concept") or "") == "pdf:bs:total_assets"
        for value in row.get("values") or ()
    }
    ratios = [tagged[end] / total for end, total in totals.items() if total and tagged.get(end)]
    if not ratios:
        return None if must_agree else tree
    factor = next(
        (p for p in _POWERS_OF_THOUSAND if all(abs(r / p - 1.0) <= 0.01 for r in ratios)), None
    )
    if factor is None:
        return None if must_agree else tree
    if factor == 1.0:
        return tree
    sheet_scale = float(sheet.get("source_scale") or 1.0)
    statements = {
        kind: block
        if float(block.get("source_scale") or 1.0) != sheet_scale
        else {
            **block,
            "rows": [
                row
                if "per share" in str(row.get("label") or "").lower()
                else {
                    **row,
                    "values": [
                        {**value, "val": round(float(value["val"]) * factor, 2)}
                        for value in row.get("values") or ()
                    ],
                }
                for row in block.get("rows") or ()
            ],
        }
        for kind, block in tree["statements"].items()
    }
    return {
        **tree,
        "statements": statements,
        "source_scale": float(tree.get("source_scale") or 1.0) * factor,
    }


def sync_html_statement_trees_for_company(
    company: CompanyTarget,
    store: FilingsStore,
    cas: ContentAddressedStore,
    *,
    max_filings: int = 8,
) -> int:
    """Extract Contract A statement trees from HTML `424B4`/`S-1`/`F-1`/`6-K` filings."""
    rows = store.conn.execute(
        """
        SELECT document_id, form_type, form_family, filing_date, period_end, source_sha256
        FROM documents
        WHERE source_key = ?
          AND LOWER(source_mime) LIKE '%html%'
          AND source_bytes >= 100000
          AND (
              form_family IN ('offering', 'current_report', 'annual_report', 'interim_report', 'quarterly_report')
              OR UPPER(form_type) IN ('424B4', 'S-1', 'F-1', '6-K', 'FORM 6-K')
          )
        ORDER BY filing_date DESC, source_bytes DESC, document_id DESC
        LIMIT ?
        """,
        (company.source_key, max(1, int(max_filings))),
    ).fetchall()

    written = 0
    for doc in rows:
        doc_id = str(doc["document_id"])
        existing = store.get_filing_statement_tree(doc_id)
        ex_method: str | None = None
        if existing is not None:
            ex_sha = str(existing.get("tree_sha256") or "")
            if ex_sha and cas.has(ex_sha):
                try:
                    ex_tree = json.loads(cas.get_bytes(ex_sha).decode("utf-8"))
                    ex_method = ex_tree.get("source_method")
                    if ex_method is None or ex_method in _HIGHER_PRIORITY_METHODS:
                        continue
                    if ex_tree.get("extractor_version") == HTML_TREE_EXTRACTOR_VERSION:
                        continue
                except Exception:
                    pass

        sec_rows = store.conn.execute(
            "SELECT locator, markdown FROM sections WHERE document_id = ? ORDER BY ordinal",
            (doc_id,),
        ).fetchall()
        if not sec_rows:
            continue
        sections = [(str(sr["locator"]), str(sr["markdown"] or "")) for sr in sec_rows]
        tree = extract_html_statement_tree(
            sections,
            document_id=doc_id,
            source_key=company.source_key,
            form_type=str(doc["form_type"] or ""),
            form_family=str(doc["form_family"] or ""),
            filing_date=str(doc["filing_date"] or ""),
            period_end=str(doc["period_end"] or ""),
            fy_end_month=company.fy_end_month,
        )
        if tree is not None:
            tree = _in_tagged_units(
                tree,
                store.tagged_total_assets(company.source_key),
                must_agree=str(doc["form_type"] or "") == "ESEF-AR",
            )
        if tree is None:
            store.append_document_warning(doc_id, "html_statements:quarantined_no_verified_tables")
            if ex_method == "sec_html_table":
                with store.transaction():
                    store.conn.execute(
                        "DELETE FROM filing_statement_trees WHERE document_id = ?", (doc_id,)
                    )
            continue

        tree_bytes = json.dumps(tree, ensure_ascii=False, sort_keys=True).encode("utf-8")
        tree_sha = cas.put_bytes(tree_bytes)
        src_sha = str(doc["source_sha256"] or "")
        with store.transaction():
            if src_sha:
                store.put_artifact(
                    source_sha256=src_sha,
                    kind=ArtifactKind.STATEMENT_TREE,
                    converter_id="html-statement-tree",
                    converter_version=HTML_TREE_EXTRACTOR_VERSION,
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
    "HTML_TREE_EXTRACTOR_VERSION",
    "extract_html_statement_tree",
    "sync_html_statement_trees_for_company",
]
