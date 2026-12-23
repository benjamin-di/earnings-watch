"""Validated group equity & tangible equity panel extractor for Excel databooks.

Extracts multi-period group equity bridge panels (Shareholders' Equity, AT1 principal,
Goodwill/Intangibles, Tangible Equity) from Excel databook worksheets and reconciles
every column against the winning consolidated Balance Sheet block in the same workbook.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

from filings_library.databook_extract import (
    _filter_non_reported_subcolumns,
    _is_year_int,
    _norm_label,
    _read_sheet_grid_with_merged_fill,
    _scope_col_periods_to_group_block,
    _should_skip_sheet,
    _slugify,
    detect_sheet_scale_and_currency,
    parse_period_column_header,
)
from filings_library.databook_layout import (
    _bare_number_format,
    classify_sheet_scope,
    format_display_divisor,
    unit_in_text,
)
from filings_library.financials import sanitize_filed_date

_NON_GROUP_SCOPE_RE = re.compile(
    r"\b(?:standalone|parent(?:\s+only|\s+company)?|bank\s+only|company\s+only|entity\s+only|"
    r"subsidiar(?:y|ies)|sub[- ]?group|division(?:al)?|segment(?:al)?|"
    r"pillar\s*3|rwa|pro[- ]?forma|non[- ]?gaap|reconciliation)\b",
    re.IGNORECASE,
)
_EQUITY_SHEET_HINT_RE = re.compile(
    r"\b(?:equity|tangible|te|book\s+value|capital)\b",
    re.IGNORECASE,
)
_EQUITY_SHEET_EXCLUDE_RE = re.compile(
    r"\b(?:asset\s+quality|loan|deposit|fee|branch|p&l|income\s+statement|profit\s*(?:&|and)\s*loss|"
    r"notes?|cover|index|contents?|disclaimer|frontpage|shares?\s+only)\b",
    re.IGNORECASE,
)
_ROW_EXCLUDE_RE = re.compile(
    r"\b(?:for\s+(?:net\s+)?rote\b|rote\s+calculation|avg\b|average\b|pro[- ]?forma\b|"
    r"per\s+share\b|bvps\b|tbvps\b|ratio\b|cet1\b|tier\s*1\b|capital\s+adequacy|rwa\b|"
    r"coupon|dividend|pay[- ]?out|payout|distribution|accrual|interest|buyback|redemption|"
    r"change\s+in|movement|reserve\s+related|charges?\s+related|regulatory|shortfall|buffer|"
    r"headroom|net\s+of\s+tax)\b",
    re.IGNORECASE,
)
_LEADING_DEDUCT_RE = re.compile(r"^(?:\(-\)|less:?\s*|-\s+)", re.IGNORECASE)
_TRAILING_NOTE_RE = re.compile(r"(?:\*+|\s+\d+\)|:)+\s*$")

_PANEL_TOTAL_EQUITY_RE = re.compile(
    r"^(?:total\s+)?(?:group\s+)?shareholders'?\s+equity(?:\s+attributable\s+to\s+(?:the\s+)?(?:group|owners(?:\s+of\s+the\s+parent)?|parent|shareholders))?$|"
    r"^(?:total\s+)?(?:group\s+)?equity\s+attributable\s+to\s+(?:the\s+)?(?:group|owners(?:\s+of\s+the\s+parent)?|parent|shareholders)$",
    re.IGNORECASE,
)
_PANEL_GOODWILL_RE = re.compile(r"^goodwill$", re.IGNORECASE)
_PANEL_OTHER_INTANGIBLE_RE = re.compile(
    r"^(?:other\s+)?intangibles?(?:\s+assets?)?(?:\s+other\s+than\s+goodwill)?$",
    re.IGNORECASE,
)
_PANEL_HFS_INTANGIBLE_RE = re.compile(
    r"^(?:hfs|held\s+for\s+sale)\s+intangibles?(?:\s+assets?)?$|"
    r"^intangibles?(?:\s+assets?)?\s+(?:hfs|held\s+for\s+sale)$",
    re.IGNORECASE,
)
_PANEL_COMBINED_INTANGIBLE_RE = re.compile(
    r"^goodwill\s+(?:and|&)\s+(?:other\s+)?intangibles?(?:\s+assets?)?$",
    re.IGNORECASE,
)
_PANEL_AT1_RE = re.compile(
    r"^(?:at1|additional\s+tier\s*1)(?:\s+(?:instruments?|capital|equity|notes?|securities?|bonds?|principal))?$|"
    r"^(?:other\s+)?equity\s+instruments?\s*\(?at1\)?$|"
    r"^perpetual\s+(?:subordinated\s+)?(?:at1|additional\s+tier\s*1|equity\s+instruments?)$",
    re.IGNORECASE,
)
_PANEL_BOOK_VALUE_RE = re.compile(
    r"^(?:ordinary|common)\s+(?:shareholders'?\s+)?equity(?:\s*,?\s*eop)?$|^book\s+value(?:\s*,?\s*eop)?$",
    re.IGNORECASE,
)
_PANEL_TBV_RE = re.compile(
    r"^(?:group\s+)?tangible\s+(?:(?:shareholders'?\s+|common\s+)?equity|book\s+value)(?:\s*,?\s*eop)?$",
    re.IGNORECASE,
)

_BS_GROUP_EQUITY_RE = re.compile(
    r"^(?:total\s+)?group\s+shareholders'?\s+equity$|"
    r"^(?:total\s+)?shareholders'?\s+equity(?:\s+attributable\s+to\s+(?:the\s+)?(?:group|owners(?:\s+of\s+the\s+parent)?|parent|shareholders))?$|"
    r"^(?:total\s+)?(?:group\s+)?equity\s+attributable\s+to\s+(?:the\s+)?(?:group|owners(?:\s+of\s+the\s+parent)?|parent|shareholders)$",
    re.IGNORECASE,
)
_BS_TOTAL_EQUITY_RE = re.compile(r"^(?:total\s+)?equity$", re.IGNORECASE)
_BS_NCI_RE = re.compile(
    r"^(?:minorities|minority\s+interests?|non[- ]?controlling\s+interests?)$",
    re.IGNORECASE,
)
_CURRENCY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("EUR", re.compile(r"€|\beur(?:o|os)?\b", re.IGNORECASE)),
    ("USD", re.compile(r"\bus\$|\busd\b|\bdollars?\b", re.IGNORECASE)),
    ("GBP", re.compile(r"£|\bgbp\b|\bsterling\b", re.IGNORECASE)),
    ("CHF", re.compile(r"\bchf\b", re.IGNORECASE)),
    ("RMB", re.compile(r"\brmb\b|\bcny\b", re.IGNORECASE)),
)


@dataclass(frozen=True)
class _BSPeriodRef:
    group_equity: float
    nci: float | None
    goodwill: float | None
    other_intangible: float | None
    combined_intangibles: float | None

    @property
    def total_intangibles(self) -> float | None:
        if self.combined_intangibles is not None:
            return self.combined_intangibles
        if self.goodwill is not None or self.other_intangible is not None:
            return (self.goodwill or 0.0) + (self.other_intangible or 0.0)
        return None


@dataclass(frozen=True)
class _BSReference:
    currency: str
    scale: float
    printed_precision: float
    periods: dict[str, _BSPeriodRef]


def _clean_row_label(raw: str) -> str:
    norm = _norm_label(raw)
    norm = _TRAILING_NOTE_RE.sub("", norm).strip()
    return norm


def _detect_currency_in_text(text: str) -> str:
    for code, pat in _CURRENCY_PATTERNS:
        if pat.search(text):
            return code
    return ""


def _format_decimal_places(number_format: object) -> int | None:
    """Return fixed decimal places from an Excel number format, or None if General/unformatted."""
    bare = _bare_number_format(number_format).strip()
    if not bare or bare.lower() == "general" or bare == "@":
        return None
    if "." in bare:
        frac = bare.split(".", 1)[1]
        digits = 0
        for ch in frac:
            if ch in "0#?":
                digits += 1
            else:
                break
        return digits
    if any(ch in bare for ch in "0#?"):
        return 0
    return None


def _printed_value_precision(printed_value: str, scale: float) -> float:
    text = printed_value.strip()
    if "." in text:
        frac = text.split(".", 1)[1].rstrip("0")
        if frac:
            return scale / (10 ** len(frac))
    return scale


def _extract_bs_reference(bs_block: dict[str, Any]) -> _BSReference:
    currency = str(bs_block.get("unit") or "").strip().upper()
    bs_scale = float(bs_block.get("source_scale") or 1.0)

    group_eq: dict[str, float] = {}
    total_eq: dict[str, float] = {}
    nci: dict[str, float] = {}
    goodwill: dict[str, float] = {}
    other_intang: dict[str, float] = {}
    combined_intang: dict[str, float] = {}
    precisions: list[float] = []

    for row in bs_block.get("rows", ()):
        if not isinstance(row, dict) or row.get("is_abstract"):
            continue
        lbl = _clean_row_label(str(row.get("label") or ""))
        if not lbl or "liabilit" in lbl:
            continue
        vals_by_pe: dict[str, float] = {}
        for cell in row.get("values", ()):
            if not isinstance(cell, dict):
                continue
            pe = str(cell.get("end") or "")
            raw_v = cell.get("val")
            if not pe or isinstance(raw_v, bool) or not isinstance(raw_v, (int, float)):
                continue
            fv = float(raw_v)
            if math.isfinite(fv):
                vals_by_pe[pe] = fv
        if not vals_by_pe:
            continue

        target_map: dict[str, float] | None = None
        if _BS_GROUP_EQUITY_RE.match(lbl) and "tangible" not in lbl:
            target_map = group_eq
        elif _BS_TOTAL_EQUITY_RE.match(lbl):
            target_map = total_eq
        elif _BS_NCI_RE.match(lbl):
            target_map = nci
        elif _PANEL_COMBINED_INTANGIBLE_RE.match(lbl):
            target_map = combined_intang
        elif _PANEL_GOODWILL_RE.match(lbl):
            target_map = goodwill
        elif (
            _PANEL_OTHER_INTANGIBLE_RE.match(lbl)
            and "hfs" not in lbl
            and "held for sale" not in lbl
        ):
            target_map = other_intang

        if target_map is not None:
            for pe, fv in vals_by_pe.items():
                target_map.setdefault(pe, fv)
            for cell in row.get("values", ()):
                if isinstance(cell, dict) and cell.get("printed_value"):
                    precisions.append(
                        _printed_value_precision(str(cell["printed_value"]), bs_scale)
                    )

    all_pes = set(group_eq) | set(total_eq)
    periods: dict[str, _BSPeriodRef] = {}
    for pe in sorted(all_pes):
        nci_v = nci.get(pe)
        if pe in group_eq:
            eq_v = group_eq[pe]
        elif pe in total_eq:
            eq_v = total_eq[pe] - (nci_v or 0.0)
        else:
            continue
        if eq_v <= 0:
            continue
        periods[pe] = _BSPeriodRef(
            group_equity=eq_v,
            nci=nci_v,
            goodwill=goodwill.get(pe),
            other_intangible=other_intang.get(pe),
            combined_intangibles=combined_intang.get(pe),
        )

    printed_precision = min(precisions) if precisions else bs_scale
    return _BSReference(
        currency=currency,
        scale=bs_scale,
        printed_precision=printed_precision,
        periods=periods,
    )


def _classify_panel_row(raw_label: str) -> str | None:
    """Return canonical equity-panel role for `raw_label`, or None if excluded/irrelevant."""
    cleaned = _clean_row_label(raw_label)
    if not cleaned or _ROW_EXCLUDE_RE.search(cleaned):
        return None
    stripped = _LEADING_DEDUCT_RE.sub("", cleaned).strip()
    if not stripped or _ROW_EXCLUDE_RE.search(stripped):
        return None
    if _PANEL_HFS_INTANGIBLE_RE.match(stripped):
        return "hfs_intangible"
    if _PANEL_COMBINED_INTANGIBLE_RE.match(stripped):
        return "combined_intangibles"
    if _PANEL_GOODWILL_RE.match(stripped):
        return "goodwill"
    if _PANEL_OTHER_INTANGIBLE_RE.match(stripped):
        return "other_intangible"
    if _PANEL_AT1_RE.match(stripped):
        return "at1_equity"
    if _PANEL_TBV_RE.match(stripped):
        return "tangible_book_value"
    if _PANEL_BOOK_VALUE_RE.match(stripped):
        return "book_value"
    if _PANEL_TOTAL_EQUITY_RE.match(stripped) and "tangible" not in stripped:
        return "total_equity"
    return None


def _find_header_bands(
    grid: list[list[object]],
    *,
    fy_end_month: int,
    clean_filed: str,
) -> list[tuple[int, int, dict[int, tuple[int, str, str, str]]]]:
    """Find multi-period header bands across a sheet as `(header_r_idx, body_start_r_idx, col_periods)`."""
    if not grid:
        return []
    max_cols = max(len(r) for r in grid)
    bands: list[tuple[int, int, dict[int, tuple[int, str, str, str]]]] = []
    r_idx = 0
    while r_idx < len(grid):
        top_row = grid[r_idx]
        if any(
            isinstance(c, (int, float)) and not isinstance(c, bool) and not _is_year_int(c)
            for c in top_row[1:]
        ):
            r_idx += 1
            continue
        sub_row = grid[r_idx + 1] if r_idx + 1 < len(grid) else []
        sub_has_non_year_nums = any(
            isinstance(c, (int, float)) and not isinstance(c, bool) and not _is_year_int(c)
            for c in sub_row[1:]
        )
        found: dict[int, tuple[int, str, str, str]] = {}
        used_sub = False
        for c_idx in range(1, max_cols):
            top_val = str(top_row[c_idx] or "") if c_idx < len(top_row) else ""
            sub_val = (
                ""
                if sub_has_non_year_nums
                else (str(sub_row[c_idx] or "") if c_idx < len(sub_row) else "")
            )
            parsed = parse_period_column_header(
                top_val,
                sub_val,
                is_balance_sheet=True,
                fy_end_month=fy_end_month,
                filed_date=clean_filed,
            )
            if parsed is not None:
                found[c_idx] = parsed
                if sub_val.strip():
                    used_sub = True

        if len(found) >= 2:
            filtered = _filter_non_reported_subcolumns(grid, r_idx, found)
            scoped = _scope_col_periods_to_group_block(grid, r_idx, filtered)
            if len(scoped) >= 2:
                body_start = r_idx + (2 if used_sub else 1)
                bands.append((r_idx, body_start, scoped))
                r_idx = body_start
                continue
        r_idx += 1
    return bands


def _detect_panel_label_col(
    grid: list[list[object]], *, start_row: int, end_row: int, min_data_col: int
) -> int:
    max_cand = min(3, max(1, min_data_col))
    best_col = 0
    best_hits = -1
    for c in range(max_cand):
        hits = 0
        for row in grid[start_row:end_row]:
            if c < len(row):
                cell = row[c]
                if isinstance(cell, str) and len(cell.strip()) >= 2:
                    hits += 1
        if hits > best_hits:
            best_hits = hits
            best_col = c
    return best_col


def _extract_panel_entries(
    ws: Any,
    sheet_name: str,
    grid: list[list[object]],
    *,
    header_r_idx: int,
    body_start: int,
    body_end: int,
    col_periods: dict[int, tuple[int, str, str, str]],
    bs_ref: _BSReference,
    sheet_caption_unit: int | None,
    sheet_currency: str,
    default_currency: str,
) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """Extract and validate equity evidence entries from one panel band.

    Returns `(valid_by_period_end, contradictory_period_ends)`.
    """
    sorted_cols = sorted(col_periods.keys())
    label_col = _detect_panel_label_col(
        grid, start_row=body_start, end_row=body_end, min_data_col=sorted_cols[0]
    )

    # Scan caption rows around the header band (before the first matched data row)
    caption_texts: list[str] = []
    for r_idx in range(max(0, header_r_idx - 2), min(body_end, body_start + 4)):
        row = grid[r_idx]
        has_data_num = any(
            c < len(row) and isinstance(row[c], (int, float)) and not isinstance(row[c], bool)
            for c in sorted_cols
        )
        if has_data_num:
            break
        for cell in row:
            if isinstance(cell, str) and cell.strip():
                caption_texts.append(cell.strip())

    # Reject non-group / standalone / RoTE-only panel captions
    for txt in caption_texts:
        norm_txt = _norm_label(txt)
        if _NON_GROUP_SCOPE_RE.search(norm_txt):
            return {}, set()
        if "for rote" in norm_txt or "rote calculation" in norm_txt:
            return {}, set()

    panel_unit: int | None = None
    panel_currency = ""
    for txt in caption_texts:
        norm_txt = _norm_label(txt)
        if panel_unit is None:
            panel_unit = unit_in_text(norm_txt)
        if not panel_currency:
            panel_currency = _detect_currency_in_text(txt)

    caption_unit = panel_unit or sheet_caption_unit
    if caption_unit is None:
        return {}, set()

    declared_ccy = panel_currency or sheet_currency
    if declared_ccy and bs_ref.currency and declared_ccy != bs_ref.currency:
        return {}, set()
    currency = declared_ccy or bs_ref.currency or default_currency or "EUR"

    # Match canonical bridge rows in the panel body
    matched_rows: dict[str, tuple[int, dict[int, tuple[float, int, int | None]]]] = {}
    duplicate_role_conflict = False
    for r_idx in range(body_start, body_end):
        row = grid[r_idx]
        if label_col >= len(row):
            continue
        raw_lbl = row[label_col]
        if not isinstance(raw_lbl, str) or not raw_lbl.strip():
            continue
        role = _classify_panel_row(raw_lbl)
        if role is None:
            continue

        col_vals: dict[int, tuple[float, int, int | None]] = {}
        for c_idx in sorted_cols:
            if c_idx >= len(row):
                continue
            val = row[c_idx]
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                continue
            fv = float(val)
            if not math.isfinite(fv):
                continue
            fmt = ws.cell(row=r_idx + 1, column=c_idx + 1).number_format
            divisor = format_display_divisor(fmt)
            dec_places = _format_decimal_places(fmt)
            col_vals[c_idx] = (fv, divisor, dec_places)

        if not col_vals:
            continue
        if role in matched_rows:
            duplicate_role_conflict = True
            break
        matched_rows[role] = (r_idx, col_vals)

    if duplicate_role_conflict:
        return {}, set()

    required_roles = {"total_equity", "at1_equity", "tangible_book_value"}
    if not required_roles.issubset(matched_rows):
        return {}, set()
    has_intang_role = any(
        r in matched_rows for r in ("combined_intangibles", "goodwill", "other_intangible")
    )
    if not has_intang_role:
        return {}, set()

    row_indices = [matched_rows[r][0] for r in matched_rows]
    locator = (
        f"section:sheet-{_slugify(sheet_name)}!R{min(row_indices) + 1}:R{max(row_indices) + 1}"
    )

    valid_by_pe: dict[str, dict[str, Any]] = {}
    contradictory_pes: set[str] = set()

    def _reject_pe(period_end: str) -> None:
        valid_by_pe.pop(period_end, None)
        contradictory_pes.add(period_end)

    for c_idx in sorted_cols:
        pe = col_periods[c_idx][3]
        bs_pe = bs_ref.periods.get(pe)
        if bs_pe is None or bs_pe.total_intangibles is None:
            continue

        # Convert every matched role in this column using explicit caption_unit & cell number_format
        scaled_vals: dict[str, float] = {}
        cell_precisions: list[float] = []
        scale_invalid = False
        for role, (_r_idx, col_vals) in matched_rows.items():
            if c_idx not in col_vals:
                if role in required_roles:
                    scale_invalid = True
                    break
                continue
            raw_v, divisor, dec_places = col_vals[c_idx]
            if divisor <= 0 or caption_unit < divisor or caption_unit % divisor != 0:
                scale_invalid = True
                break
            raw_scale = float(caption_unit // divisor)
            displayed_unit = float(caption_unit)
            cell_prec = displayed_unit / (10 ** (dec_places or 0))
            scaled_vals[role] = round(raw_v * raw_scale, 2)
            cell_precisions.append(cell_prec)

        if scale_invalid or not required_roles.issubset(scaled_vals):
            if scaled_vals:
                _reject_pe(pe)
            continue

        printed_precision = max(cell_precisions)
        total_eq = scaled_vals["total_equity"]
        tbv = scaled_vals["tangible_book_value"]
        if total_eq <= 0 or tbv <= 0:
            _reject_pe(pe)
            continue

        # Normalize deduction magnitudes (accept negative-stored deductions only if arithmetic ties)
        def _deduction_mag(val: float) -> float:
            return -val if val < 0 else val

        at1 = _deduction_mag(scaled_vals["at1_equity"])
        if not (0.0 <= at1 < total_eq):
            _reject_pe(pe)
            continue

        # Enforce complete intangibles coverage against BS
        has_bs_both = bs_pe.goodwill is not None and bs_pe.other_intangible is not None
        panel_gw = _deduction_mag(scaled_vals["goodwill"]) if "goodwill" in scaled_vals else None
        panel_other = (
            _deduction_mag(scaled_vals["other_intangible"])
            if "other_intangible" in scaled_vals
            else None
        )
        panel_comb = (
            _deduction_mag(scaled_vals["combined_intangibles"])
            if "combined_intangibles" in scaled_vals
            else None
        )
        panel_hfs = (
            _deduction_mag(scaled_vals["hfs_intangible"])
            if "hfs_intangible" in scaled_vals
            else 0.0
        )

        if has_bs_both:
            if panel_comb is None and (panel_gw is None or panel_other is None):
                _reject_pe(pe)
                continue

        if panel_comb is not None:
            core_intang = panel_comb
            n_core_intang_rows = 1
        elif panel_gw is not None or panel_other is not None:
            core_intang = round((panel_gw or 0.0) + (panel_other or 0.0), 2)
            n_core_intang_rows = (1 if panel_gw is not None else 0) + (
                1 if panel_other is not None else 0
            )
        else:
            _reject_pe(pe)
            continue

        if panel_hfs < 0 or panel_hfs >= 0.05 * total_eq:
            _reject_pe(pe)
            continue
        total_intang = round(core_intang + panel_hfs, 2)
        if total_intang < 0 or total_intang >= total_eq:
            _reject_pe(pe)
            continue

        book_val = round(total_eq - at1, 2)
        if book_val <= 0:
            _reject_pe(pe)
            continue

        # 1. Explicit book_value row check if present
        cell_tol = 0.5 * printed_precision + 0.5 * bs_ref.printed_precision + 1e-2
        if "book_value" in scaled_vals:
            if abs(scaled_vals["book_value"] - book_val) > 1.5 * printed_precision + 1e-2:
                _reject_pe(pe)
                continue

        # 2. Panel internal arithmetic check
        n_intang_rows = n_core_intang_rows + (1 if "hfs_intangible" in scaled_vals else 0)
        n_terms = 3 + n_intang_rows
        arith_tol = min(0.5 * printed_precision * n_terms + 1e-2, 0.005 * total_eq)
        expected_tbv = round(book_val - total_intang, 2)
        if abs(expected_tbv - tbv) > arith_tol:
            _reject_pe(pe)
            continue

        # 3. Reconcile total_equity with precise BS group owners' equity (excluding NCI)
        eq_tol = min(cell_tol, 0.01 * bs_pe.group_equity)
        if abs(total_eq - bs_pe.group_equity) > eq_tol:
            _reject_pe(pe)
            continue
        if bs_pe.nci is not None and bs_pe.nci > cell_tol:
            if abs(total_eq - (bs_pe.group_equity + bs_pe.nci)) < abs(
                total_eq - bs_pe.group_equity
            ):
                _reject_pe(pe)
                continue

        # 4. Reconcile intangibles with precise BS intangibles within printed precision
        if has_bs_both and panel_gw is not None and panel_other is not None:
            assert bs_pe.goodwill is not None and bs_pe.other_intangible is not None
            if abs(panel_gw - bs_pe.goodwill) > cell_tol:
                _reject_pe(pe)
                continue
            if abs(panel_other - bs_pe.other_intangible) > cell_tol:
                _reject_pe(pe)
                continue
        else:
            intang_tol = min(max(1, n_core_intang_rows) * cell_tol, 0.05 * bs_pe.group_equity)
            if abs(core_intang - bs_pe.total_intangibles) > intang_tol:
                _reject_pe(pe)
                continue

        # 5. Verify panel TBV vs precise BS TBV falls within individual cells' printed precision
        precise_bs_tbv = bs_pe.group_equity - bs_pe.total_intangibles - at1 - panel_hfs
        tbv_diff_tol = (1 + max(1, n_core_intang_rows)) * cell_tol
        if abs(tbv - precise_bs_tbv) > tbv_diff_tol:
            _reject_pe(pe)
            continue

        entry: dict[str, Any] = {
            "kind": "panel",
            "period_end": pe,
            "currency": currency,
            "scale": float(printed_precision),
            "total_equity": total_eq,
            "nci": None,
            "at1_equity": at1,
            "book_value": book_val,
            "intangibles": total_intang,
            "tangible_book_value": tbv,
            "locator": locator,
        }

        if pe in contradictory_pes:
            continue
        if pe in valid_by_pe:
            prev = valid_by_pe[pe]
            if not _entries_agree(prev, entry):
                del valid_by_pe[pe]
                contradictory_pes.add(pe)
        else:
            valid_by_pe[pe] = entry

    return valid_by_pe, contradictory_pes


def _entries_agree(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a["currency"] != b["currency"]:
        return False
    for key in ("total_equity", "at1_equity", "book_value", "intangibles", "tangible_book_value"):
        if abs(float(a[key]) - float(b[key])) > 1e-2:
            return False
    return True


def extract_workbook_equity_evidence(
    wb: Any,
    *,
    bs_block: dict[str, Any],
    filing_date: str,
    fy_end_month: int = 12,
    default_currency: str = "",
) -> list[dict[str, Any]]:
    """Extract validated group equity panel evidence reconciled against `bs_block`."""
    bs_ref = _extract_bs_reference(bs_block)
    if not bs_ref.periods:
        return []

    clean_filed = sanitize_filed_date(filing_date)
    merged: dict[str, dict[str, Any]] = {}
    contradictory: set[str] = set()

    for sheet_name in wb.sheetnames:
        norm_name = _norm_label(sheet_name)
        if not norm_name or _should_skip_sheet(norm_name):
            continue
        if _NON_GROUP_SCOPE_RE.search(norm_name):
            continue
        if _EQUITY_SHEET_EXCLUDE_RE.search(norm_name):
            continue
        if not _EQUITY_SHEET_HINT_RE.search(norm_name):
            continue

        ws = wb[sheet_name]
        grid = _read_sheet_grid_with_merged_fill(ws, max_rows=200, max_cols=80)
        if not grid:
            continue

        title_rows = [
            joined
            for row in grid[:6]
            if (
                joined := " ".join(
                    _norm_label(c) for c in row[:6] if isinstance(c, str) and c.strip()
                )
            )
        ]
        if classify_sheet_scope(norm_name, title_rows) == "segment":
            continue
        if any(_NON_GROUP_SCOPE_RE.search(tr) for tr in title_rows):
            continue

        sheet_cap, _dec, sheet_ccy = detect_sheet_scale_and_currency(grid)
        sheet_caption_unit = sheet_cap if sheet_cap > 1 else None

        bands = _find_header_bands(
            grid,
            fy_end_month=fy_end_month,
            clean_filed=clean_filed,
        )
        if not bands:
            continue

        for idx, (header_r_idx, body_start, col_periods) in enumerate(bands):
            body_end = bands[idx + 1][0] if idx + 1 < len(bands) else len(grid)
            valid_by_pe, panel_contradictory = _extract_panel_entries(
                ws,
                sheet_name,
                grid,
                header_r_idx=header_r_idx,
                body_start=body_start,
                body_end=body_end,
                col_periods=col_periods,
                bs_ref=bs_ref,
                sheet_caption_unit=sheet_caption_unit,
                sheet_currency=sheet_ccy,
                default_currency=default_currency,
            )
            contradictory.update(panel_contradictory)
            for pe in panel_contradictory:
                merged.pop(pe, None)
            for pe, entry in valid_by_pe.items():
                if pe in contradictory:
                    continue
                if pe in merged:
                    if not _entries_agree(merged[pe], entry):
                        del merged[pe]
                        contradictory.add(pe)
                else:
                    merged[pe] = entry

    return [merged[pe] for pe in sorted(merged.keys())]


__all__ = ["extract_workbook_equity_evidence"]
