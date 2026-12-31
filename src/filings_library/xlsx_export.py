"""3-tab Excel (.xlsx) financial workbook exporter (`Statements`, `Checks`, `Lineage`)."""

from __future__ import annotations

import io
import math
from collections.abc import Mapping, Sequence
from statistics import median
from typing import Any
from urllib.parse import quote, urlencode

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill

_HEADER_FILL = PatternFill(start_color="1F2937", end_color="1F2937", fill_type="solid")
_HEADER_FONT = Font(color="FFFFFF", bold=True)
_SECTION_FILL = PatternFill(start_color="E5E7EB", end_color="E5E7EB", fill_type="solid")
_SECTION_FONT = Font(bold=True)
_WARN_FILL = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
_LINK_FONT = Font(color="1F5FBF", underline="single")
_LINK_BOLD_FONT = Font(color="1F5FBF", bold=True, underline="single")


def _cell_viewer_url(
    public_base_url: str | None, document_id: str | None, locator: str | None = None
) -> str | None:
    if not public_base_url or not document_id:
        return None
    base = public_base_url.rstrip("/")
    loc = (locator or "").strip()
    qs = f"?{urlencode({'loc': loc})}" if loc and not loc.startswith("esef:") else ""
    return f"{base}/d/{quote(document_id, safe='')}{qs}"


_SECTION_TITLES: dict[str, str] = {
    "pnl": "Income Statement (P&L)",
    "bs": "Balance Sheet",
    "cf": "Cash Flow Statement",
    "capital": "Capital & Asset Quality",
    "kpi": "Key Performance Indicators (KPIs)",
}


def build_financials_xlsx(
    company_name: str,
    ticker: str,
    statements_payload: Mapping[str, Any],
    *,
    public_base_url: str | None = None,
) -> bytes:
    """Render a 3-tab Excel workbook (`Statements`, `Checks`, `Lineage`) from a statements payload."""
    wb = openpyxl.Workbook()

    # Tab 1: Statements
    ws_stmt = wb.active
    assert ws_stmt is not None
    ws_stmt.title = "Statements"
    periods: list[str] = [str(p) for p in statements_payload.get("periods", [])]
    period_meta: Mapping[str, Mapping[str, Any]] = statements_payload.get("period_meta") or {}
    grouped: Mapping[str, Sequence[Mapping[str, Any]]] = statements_payload.get("statements") or {}
    template = str(statements_payload.get("template") or "corporate")

    ws_stmt.append([f"{company_name} ({ticker}) — Historical Financials ({template.title()})"])
    ws_stmt["A1"].font = Font(size=13, bold=True)

    header_row = ["Line Item", "Unit"]
    for p in periods:
        pe = str(period_meta.get(p, {}).get("period_end") or "")
        header_row.append(f"{p}\n({pe})" if pe else p)
    ws_stmt.append(header_row)
    for col_idx in range(1, len(header_row) + 1):
        cell = ws_stmt.cell(row=2, column=col_idx)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(horizontal="center" if col_idx > 2 else "left", wrap_text=True)

    # Lineage accumulator for Tab 3
    lineage_rows: list[list[Any]] = []
    section_order = (
        ("pnl", "bs", "capital", "kpi") if template == "bank" else ("pnl", "bs", "cf", "kpi")
    )
    for sec_key in section_order:
        sec_rows = grouped.get(sec_key)
        if not sec_rows:
            continue
        ws_stmt.append([_SECTION_TITLES.get(sec_key, sec_key.upper())])
        sec_r = ws_stmt.max_row
        for c_i in range(1, len(header_row) + 1):
            sc = ws_stmt.cell(row=sec_r, column=c_i)
            sc.fill = _SECTION_FILL
            sc.font = _SECTION_FONT
        for row in sec_rows:
            label = str(row.get("label") or row.get("key") or "")
            unit = str(row.get("unit") or "")
            vals: Mapping[str, Mapping[str, Any]] = row.get("values") or {}
            out_row: list[Any] = [label, unit]
            for p in periods:
                cell_data = vals.get(p)
                if cell_data is None:
                    out_row.append(None)
                else:
                    out_row.append(cell_data.get("val"))
                    lineage_rows.append(
                        [
                            sec_key,
                            label,
                            p,
                            cell_data.get("end", ""),
                            cell_data.get("val"),
                            cell_data.get("unit", ""),
                            cell_data.get("tier", ""),
                            cell_data.get("source_method", ""),
                            cell_data.get("basis", ""),
                            cell_data.get("verification_status", ""),
                            cell_data.get("document_id") or "",
                            cell_data.get("locator", ""),
                            cell_data.get("filed", ""),
                        ]
                    )
            ws_stmt.append(out_row)
            r_idx = ws_stmt.max_row
            for p_idx, p in enumerate(periods):
                c_i = 3 + p_idx
                c = ws_stmt.cell(row=r_idx, column=c_i)
                if isinstance(c.value, (int, float)):
                    c.number_format = "#,##0.00" if abs(c.value) < 1000 else "#,##0"
                cell_data = vals.get(p)
                if cell_data is not None:
                    url = _cell_viewer_url(
                        public_base_url,
                        str(cell_data.get("document_id") or "") or None,
                        str(cell_data.get("locator") or "") or None,
                    )
                    if url:
                        c.hyperlink = url
                        c.font = _LINK_FONT

    ws_stmt.column_dimensions["A"].width = 36
    ws_stmt.column_dimensions["B"].width = 14
    for idx in range(3, len(header_row) + 1):
        col_letter = openpyxl.utils.get_column_letter(idx)
        ws_stmt.column_dimensions[col_letter].width = 18

    # Tab 2: Ratios & Valuation (when available)
    ratios: Sequence[Mapping[str, Any]] = statements_payload.get("ratios") or []
    ratios_periods: list[str] = [
        str(p) for p in (statements_payload.get("ratios_periods") or periods)
    ]
    if ratios:
        ws_rat = wb.create_sheet("Ratios & Valuation")
        ws_rat.append([f"{company_name} ({ticker}) — Ratios & Analytics ({template.title()})"])
        ws_rat["A1"].font = Font(size=13, bold=True)
        rat_headers = ["Metric", "Section", "Formula", *ratios_periods]
        ws_rat.append(rat_headers)
        for col_idx in range(1, len(rat_headers) + 1):
            cell = ws_rat.cell(row=2, column=col_idx)
            cell.fill = _HEADER_FILL
            cell.font = _HEADER_FONT
        for r in ratios:
            vals_r: Mapping[str, Mapping[str, Any]] = r.get("values") or {}
            fmt = str(r.get("format") or "")
            out_r: list[Any] = [
                str(r.get("label") or r.get("key") or ""),
                str(r.get("section") or ""),
                str(r.get("formula") or ""),
            ]
            for p in ratios_periods:
                c_data = vals_r.get(p)
                out_r.append(c_data.get("val") if c_data is not None else None)
            ws_rat.append(out_r)
            r_idx = ws_rat.max_row
            for c_i in range(4, len(rat_headers) + 1):
                c = ws_rat.cell(row=r_idx, column=c_i)
                if isinstance(c.value, (int, float)):
                    if fmt == "pct":
                        c.number_format = '0.0"%"'
                    elif fmt == "bps":
                        c.number_format = '#,##0" bps"'
                    elif fmt == "pp":
                        c.number_format = '+0.0" pp";-0.0" pp";0.0" pp"'
                    elif fmt == "multiple":
                        c.number_format = '0.00"x"'
                    else:
                        c.number_format = "#,##0.00" if abs(c.value) < 1000 else "#,##0"
        ws_rat.column_dimensions["A"].width = 34
        ws_rat.column_dimensions["B"].width = 18
        ws_rat.column_dimensions["C"].width = 34

    # Tab 3: Checks
    ws_chk = wb.create_sheet("Checks")
    chk_headers = ["Check", "Period", "Status", "Expected", "Actual", "Diff %", "Message"]
    ws_chk.append(chk_headers)
    for col_idx in range(1, len(chk_headers) + 1):
        cell = ws_chk.cell(row=1, column=col_idx)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
    checks: Sequence[Mapping[str, Any]] = statements_payload.get("checks") or []
    for chk in checks:
        ws_chk.append(
            [
                chk.get("check_id", ""),
                chk.get("period", ""),
                chk.get("status", ""),
                chk.get("expected"),
                chk.get("actual"),
                chk.get("diff_pct"),
                chk.get("message", ""),
            ]
        )
        if chk.get("status") != "pass":
            for c_i in range(1, len(chk_headers) + 1):
                ws_chk.cell(row=ws_chk.max_row, column=c_i).fill = _WARN_FILL

    # Tab 3: Lineage
    ws_lin = wb.create_sheet("Lineage")
    lin_headers = [
        "Section",
        "Line Item",
        "Period",
        "Period End",
        "Value",
        "Unit",
        "Tier",
        "Method",
        "Basis",
        "Verification",
        "Document ID",
        "Locator",
        "Filed Date",
    ]
    ws_lin.append(lin_headers)
    for col_idx in range(1, len(lin_headers) + 1):
        cell = ws_lin.cell(row=1, column=col_idx)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
    for lr in lineage_rows:
        ws_lin.append(lr)

    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


_AS_REPORTED_TAB_NAMES: dict[str, str] = {
    "pnl": "Income Statement",
    "bs": "Balance Sheet",
    "cf": "Cash Flow",
}


def build_as_reported_xlsx(
    company_name: str,
    ticker: str,
    by_statement: Mapping[str, Mapping[str, Any]],
    *,
    public_base_url: str | None = None,
) -> bytes:
    """Render a multi-tab Excel workbook (`Income Statement`, `Balance Sheet`, `Cash Flow`, `Tie-Out Checks`)."""
    wb = openpyxl.Workbook()
    first_sheet = True
    all_checks: list[tuple[str, Mapping[str, Any]]] = []

    for stmt_key in ("pnl", "bs", "cf"):
        payload = by_statement.get(stmt_key)
        if not payload or not payload.get("rows"):
            continue
        tab_name = _AS_REPORTED_TAB_NAMES.get(stmt_key, stmt_key.upper())
        if first_sheet:
            ws = wb.active
            assert ws is not None
            ws.title = tab_name
            first_sheet = False
        else:
            ws = wb.create_sheet(tab_name)

        periods: list[str] = [str(p) for p in payload.get("periods", [])]
        period_meta: Mapping[str, Mapping[str, Any]] = payload.get("period_meta") or {}
        title = str(payload.get("title") or tab_name)
        scale_label = str(payload.get("scale_label") or "")

        ws.append(
            [f"{company_name} ({ticker}) — {title}" + (f" ({scale_label})" if scale_label else "")]
        )
        ws["A1"].font = Font(size=13, bold=True)

        header_row = ["Line Item", "Concept"]
        for p in periods:
            pe = str(period_meta.get(p, {}).get("period_end") or "")
            header_row.append(f"{p}\n({pe})" if pe else p)
        ws.append(header_row)
        for col_idx in range(1, len(header_row) + 1):
            cell = ws.cell(row=2, column=col_idx)
            cell.fill = _HEADER_FILL
            cell.font = _HEADER_FONT
            cell.alignment = Alignment(
                horizontal="center" if col_idx > 2 else "left", wrap_text=True
            )

        for row in payload.get("rows") or ():
            depth = int(row.get("depth") or 0)
            indent = "  " * min(depth, 5)
            label = f"{indent}{row.get('label') or row.get('concept') or ''}"
            concept = str(row.get("concept") or "")
            is_abs = bool(row.get("is_abstract"))
            is_tot = bool(row.get("is_total"))
            vals: Mapping[str, Mapping[str, Any]] = row.get("values") or {}
            out_row: list[Any] = [label, "" if is_abs else concept]
            for p in periods:
                c = vals.get(p)
                out_row.append(None if (is_abs or c is None) else c.get("val"))
            ws.append(out_row)
            r_idx = ws.max_row
            if is_abs:
                for c_i in range(1, len(header_row) + 1):
                    sc = ws.cell(row=r_idx, column=c_i)
                    sc.fill = _SECTION_FILL
                    sc.font = _SECTION_FONT
            else:
                for c_i in range(1, len(header_row) + 1):
                    sc = ws.cell(row=r_idx, column=c_i)
                    if is_tot:
                        sc.font = Font(bold=True)
                    if c_i >= 3:
                        if isinstance(sc.value, (int, float)):
                            sc.number_format = "#,##0.00" if abs(sc.value) < 1000 else "#,##0"
                        cell_meta = vals.get(periods[c_i - 3])
                        if cell_meta is not None:
                            url = _cell_viewer_url(
                                public_base_url,
                                str(cell_meta.get("document_id") or "") or None,
                                str(cell_meta.get("locator") or "") or None,
                            )
                            if url:
                                sc.hyperlink = url
                                sc.font = _LINK_BOLD_FONT if is_tot else _LINK_FONT

        ws.column_dimensions["A"].width = 44
        ws.column_dimensions["B"].width = 34
        for idx in range(3, len(header_row) + 1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = 18

        for chk in payload.get("checks") or ():
            all_checks.append((tab_name, chk))

    ws_chk = wb.active if first_sheet else wb.create_sheet("Tie-Out Checks")
    assert ws_chk is not None
    ws_chk.title = "Tie-Out Checks"
    chk_headers = [
        "Statement",
        "Period",
        "Subtotal",
        "Concept",
        "Status",
        "Expected",
        "Actual",
        "Diff",
    ]
    ws_chk.append(chk_headers)
    for col_idx in range(1, len(chk_headers) + 1):
        c = ws_chk.cell(row=1, column=col_idx)
        c.fill = _HEADER_FILL
        c.font = _HEADER_FONT
    for stmt_name, chk in all_checks:
        ws_chk.append(
            [
                stmt_name,
                chk.get("period", ""),
                chk.get("parent_label", ""),
                chk.get("parent_concept", ""),
                chk.get("status", ""),
                chk.get("expected"),
                chk.get("actual"),
                chk.get("diff"),
            ]
        )
        if chk.get("status") != "pass":
            for c_i in range(1, len(chk_headers) + 1):
                ws_chk.cell(row=ws_chk.max_row, column=c_i).fill = _WARN_FILL

    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


_COMPS_METRIC_COLS: tuple[tuple[int, str], ...] = (
    (4, "p_to_tbv"),
    (5, "rotbv_pct"),
    (6, "pe_ltm"),
    (7, "implied_coe_pct"),
    (8, "total_shareholder_yield_pct"),
    (9, "cet1_ratio_pct"),
    (10, "cet1_mda_headroom_bps"),
    (11, "cost_to_income_pct"),
    (12, "operating_jaws_pp"),
    (13, "cost_of_risk_bps"),
    (14, "npl_ratio_pct"),
)

_CET1_SCOPE_LABELS: dict[str, str] = {
    "regulatory": "Regulatory",
    "pro_forma": "Pro forma",
    "reported": "Reported",
    "not_applicable": "N/A",
}


def _finite_number(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fval = float(val)
    return fval if math.isfinite(fval) else None


def _format_cet1_scope(scope: Any) -> str:
    if not isinstance(scope, str):
        return ""
    return _CET1_SCOPE_LABELS.get(scope.strip(), scope.strip())


def _format_cet1_verification(row: Mapping[str, Any]) -> Any:
    if row.get("cet1_scope") == "not_applicable":
        return "N/A"
    status = row.get("cet1_ratio_verification_status")
    method = row.get("cet1_verification_method")
    if status in ("mismatch", "unverified"):
        return status
    if method == "arithmetic":
        return "Reconciled"
    if method == "filed_xbrl":
        return "Filed XBRL"
    return status


def _format_mda_verification(row: Mapping[str, Any]) -> Any:
    if (
        row.get("cet1_scope") == "not_applicable"
        and row.get("cet1_mda_headroom_verification_status") is None
    ):
        return "N/A"
    return row.get("cet1_mda_headroom_verification_status")


def _format_mda_method(row: Mapping[str, Any]) -> str:
    if (
        row.get("cet1_scope") == "not_applicable"
        and _finite_number(row.get("cet1_mda_headroom_bps")) is None
    ):
        return "N/A"
    ev = row.get("cet1_mda_evidence")
    if isinstance(ev, Mapping):
        method = ev.get("method")
        if method == "calculated":
            return "CET1 only" if ev.get("cet1_only") else "Calculated"
        if method == "reported":
            return "Issuer-reported"
        return "Issuer-reported"
    if _finite_number(row.get("cet1_mda_headroom_bps")) is not None:
        return "Calculated"
    return ""


def _format_evidence_ref(label: str, ev: Any) -> str:
    if not isinstance(ev, Mapping):
        return ""
    parts: list[str] = []
    detail = str(ev.get("detail") or "").strip()
    if detail:
        parts.append(detail)
    doc_id = str(ev.get("document_id") or "").strip()
    loc = str(ev.get("locator") or "").strip()
    if doc_id and loc:
        parts.append(f"[{doc_id} @ {loc}]")
    elif doc_id:
        parts.append(f"[{doc_id}]")
    elif loc:
        parts.append(f"[{loc}]")
    if not parts:
        return ""
    return f"{label}: {' '.join(parts)}"


def _bank_notes(row: Mapping[str, Any]) -> str:
    notes: list[str] = []
    if row.get("outdated"):
        notes.append("Outdated balance sheet")
    inc_warn = str(row.get("income_warning") or "").strip()
    if inc_warn:
        notes.append(inc_warn)
    elif row.get("pe_ltm_nm"):
        notes.append("Non-positive ordinary earnings")
    ret_warn = str(row.get("return_warning") or "").strip()
    if ret_warn:
        notes.append(ret_warn)
    eq_warn = str(row.get("equity_warning") or "").strip()
    if eq_warn:
        notes.append(eq_warn)
    carried = str(row.get("intangibles_carried_from") or "").strip()
    if carried:
        notes.append(f"Intangibles carried from {carried}")
    if row.get("cet1_ratio_estimated"):
        notes.append("CET1 estimated")
    scope_ev = row.get("cet1_scope_evidence")
    if (
        row.get("cet1_scope") == "not_applicable"
        and isinstance(scope_ev, Mapping)
        and str(scope_ev.get("detail") or "").strip()
    ):
        notes.append(str(scope_ev["detail"]).strip())
    return "; ".join(notes)


def build_bank_comps_xlsx(
    comps_payload: Mapping[str, Any],
    *,
    incomplete_banks: Sequence[str] | None = None,
) -> bytes:
    """Render a 2-tab Excel workbook (`Bank Comps`, `Checks`) with supplied CoE, medians & counts."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Bank Comps"

    raw_scope = str(comps_payload.get("scope") or "all").strip().lower()
    scope = "followed" if raw_scope == "followed" else "all"
    raw_banks: list[Mapping[str, Any]] = list(comps_payload.get("banks") or ())
    banks: list[Mapping[str, Any]] = (
        [b for b in raw_banks if b.get("followed") is not False]
        if scope == "followed"
        else raw_banks
    )

    medians_key = (
        "medians_followed"
        if scope == "followed" and isinstance(comps_payload.get("medians_followed"), Mapping)
        else "medians"
    )
    counts_key = (
        "counts_followed"
        if scope == "followed" and isinstance(comps_payload.get("counts_followed"), Mapping)
        else "counts"
    )
    supplied_medians: Mapping[str, Any] | None = (
        comps_payload.get(medians_key)
        if isinstance(comps_payload.get(medians_key), Mapping)
        else None
    )
    supplied_counts: Mapping[str, Any] | None = (
        comps_payload.get(counts_key)
        if isinstance(comps_payload.get(counts_key), Mapping)
        else None
    )

    scope_title = "Followed Banks" if scope == "followed" else "Authorized Banks"
    ws.append([f"Bank Peer Comps ({len(banks)} {scope_title})"])
    ws["A1"].font = Font(size=13, bold=True)

    headers = [
        "Ticker",
        "Bank",
        "BS Period",
        "P/TBV",
        "RoTBV (%)",
        "P/E (LTM)",
        "Implied CoE (%)",
        "Total Yield (%)",
        "CET1 (%)",
        "MDA Headroom (bps)",
        "C/I (%)",
        "Operating Jaws (pp)",
        "CoR (bps)",
        "NPL (%)",
        "Warnings",
        "CET1 period",
        "CET1 period end",
        "CET1 verification",
        "MDA headroom verification",
        "BS Period End",
        "Opening TBV Date",
        "Ordinary Income End",
        "CET1 Scope",
        "MDA Method",
        "Notes / Reasons",
    ]
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        c = ws.cell(row=2, column=col_idx)
        c.fill = _HEADER_FILL
        c.font = _HEADER_FONT
        c.alignment = Alignment(horizontal="center" if col_idx >= 3 else "left", wrap_text=True)

    fmt_by_col = {
        4: '0.00"x"',
        5: '0.0"%"',
        6: '0.0"x"',
        7: '0.0"%"',
        8: '0.00"%"',
        9: '0.00"%"',
        10: '+#,##0" bps";-#,##0" bps";0" bps"',
        11: '0.0"%"',
        12: '+0.0" pp";-0.0" pp";0.0" pp"',
        13: '#,##0" bps"',
        14: '0.00"%"',
        15: "0",
    }

    first_data_row = 3
    warn_rows: list[tuple[str, str, str]] = []
    detail_rows: list[list[Any]] = []
    for idx, b in enumerate(banks):
        r = first_data_row + idx
        ticker = str(b.get("ticker") or b.get("source_key") or "")
        name = str(b.get("name") or ticker)
        warns = b.get("warn_messages") or []
        warn_cnt = int(b.get("warn_count") or len(warns))
        for msg in warns:
            warn_rows.append((ticker, name, str(msg)))

        cet1_na = b.get("cet1_scope") == "not_applicable"
        pe_num = _finite_number(b.get("pe_ltm"))
        pe_val: Any = (
            pe_num
            if (pe_num is not None and pe_num > 0)
            else ("n/m" if b.get("pe_ltm_nm") else None)
        )
        coe_val = _finite_number(b.get("implied_coe_pct"))
        cet1_num = _finite_number(b.get("cet1_ratio_pct"))
        cet1_val: Any = "N/A" if (cet1_na and cet1_num is None) else cet1_num
        mda_num = _finite_number(b.get("cet1_mda_headroom_bps"))
        mda_val: Any = "N/A" if (cet1_na and mda_num is None) else mda_num

        cet1_ver = _format_cet1_verification(b)
        mda_ver = _format_mda_verification(b)
        ord_inc_end = b.get("ordinary_income_period_end", b.get("net_income_period_end"))
        cet1_scope_lbl = _format_cet1_scope(b.get("cet1_scope"))
        mda_method_lbl = _format_mda_method(b)
        notes = _bank_notes(b)

        ws.append(
            [
                ticker,
                name,
                str(b.get("bs_period") or ""),
                _finite_number(b.get("p_to_tbv")),
                _finite_number(b.get("rotbv_pct")),
                pe_val,
                coe_val,
                _finite_number(b.get("total_shareholder_yield_pct")),
                cet1_val,
                mda_val,
                _finite_number(b.get("cost_to_income_pct")),
                _finite_number(b.get("operating_jaws_pp")),
                _finite_number(b.get("cost_of_risk_bps")),
                _finite_number(b.get("npl_ratio_pct")),
                warn_cnt,
                b.get("cet1_ratio_period"),
                b.get("cet1_ratio_period_end"),
                cet1_ver,
                mda_ver,
                b.get("bs_period_end"),
                b.get("opening_tbv_date"),
                ord_inc_end,
                cet1_scope_lbl,
                mda_method_lbl,
                notes,
            ]
        )
        for c_i, num_fmt in fmt_by_col.items():
            cell = ws.cell(row=r, column=c_i)
            if isinstance(cell.value, (int, float)) or (
                isinstance(cell.value, str) and cell.value.startswith("=")
            ):
                cell.number_format = num_fmt
        if warn_cnt > 0:
            ws.cell(row=r, column=15).fill = _WARN_FILL

        date_parts = [
            f"BS {b['bs_period_end']}" if b.get("bs_period_end") else "",
            f"Open TBV {b['opening_tbv_date']}" if b.get("opening_tbv_date") else "",
            f"Ord Inc {ord_inc_end}" if ord_inc_end else "",
            f"CET1 {b['cet1_ratio_period_end']}" if b.get("cet1_ratio_period_end") else "",
        ]
        ev_parts = [
            _format_evidence_ref("Ord Inc", b.get("ordinary_income_evidence")),
            _format_evidence_ref("CET1 Scope", b.get("cet1_scope_evidence")),
            _format_evidence_ref("CET1 Est", b.get("cet1_estimate_evidence")),
            _format_evidence_ref("MDA", b.get("cet1_mda_evidence")),
        ]
        scope_parts = [
            f"CET1: {cet1_scope_lbl}" if cet1_scope_lbl else "",
            f"Verif: {cet1_ver}" if cet1_ver else "",
            f"MDA: {mda_method_lbl}" if mda_method_lbl else "",
            f"MDA Verif: {mda_ver}" if mda_ver else "",
        ]
        dates_str = " · ".join(p for p in date_parts if p)
        ev_str = " ; ".join(p for p in ev_parts if p)
        scope_str = " · ".join(p for p in scope_parts if p)
        if notes or dates_str or ev_str or scope_str:
            detail_rows.append(
                [
                    ticker,
                    name,
                    notes or "No withheld-metric notes",
                    "Valuation / Capital",
                    dates_str,
                    ev_str,
                    scope_str,
                ]
            )

    if banks:
        last_data_row = first_data_row + len(banks) - 1
        med_row = last_data_row + 1
        cnt_row = med_row + 1
        med_vals: list[Any] = [f"Median ({len(banks)})", "", ""]
        cnt_vals: list[Any] = ["Eligible (n)", "", ""]

        for _, metric_key in _COMPS_METRIC_COLS:
            if supplied_medians is not None:
                med_num = _finite_number(supplied_medians.get(metric_key))
            else:
                vals = [
                    v
                    for b in banks
                    if (v := _finite_number(b.get(metric_key))) is not None
                    and not (
                        metric_key in ("pe_ltm", "implied_coe_pct")
                        and (v <= 0 or b.get("pe_ltm_nm"))
                    )
                ]
                med_num = round(float(median(vals)), 2) if vals else None
            med_vals.append(med_num)

            if supplied_counts is not None and metric_key in supplied_counts:
                raw_cnt = supplied_counts.get(metric_key)
                cnt_num = (
                    int(raw_cnt)
                    if isinstance(raw_cnt, (int, float)) and not isinstance(raw_cnt, bool)
                    else 0
                )
            else:
                cnt_num = sum(
                    1
                    for b in banks
                    if (v := _finite_number(b.get(metric_key))) is not None
                    and not (
                        metric_key in ("pe_ltm", "implied_coe_pct")
                        and (v <= 0 or b.get("pe_ltm_nm"))
                    )
                )
            cnt_vals.append(cnt_num)

        med_vals.append(f"=SUM(O{first_data_row}:O{last_data_row})")
        cnt_vals.append(len(banks))

        ws.append(med_vals)
        for col_idx in range(1, len(headers) + 1):
            c = ws.cell(row=med_row, column=col_idx)
            c.fill = _SECTION_FILL
            c.font = _SECTION_FONT
            if col_idx in fmt_by_col and (
                isinstance(c.value, (int, float))
                or (isinstance(c.value, str) and c.value.startswith("="))
            ):
                c.number_format = fmt_by_col[col_idx]

        ws.append(cnt_vals)
        for col_idx in range(1, len(headers) + 1):
            c = ws.cell(row=cnt_row, column=col_idx)
            c.font = Font(italic=True, color="4B5563")
            if col_idx >= 4 and isinstance(c.value, (int, float)):
                c.number_format = "0"

    widths = [
        12,
        26,
        12,
        11,
        12,
        11,
        15,
        14,
        11,
        18,
        11,
        18,
        12,
        11,
        11,
        15,
        18,
        20,
        27,
        15,
        16,
        18,
        14,
        16,
        42,
    ]
    for idx, w in enumerate(widths, start=1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = w

    # Tab 2: Checks
    ws_chk = wb.create_sheet("Checks")
    chk_headers = [
        "Ticker",
        "Bank",
        "Warning",
        "Category",
        "Dates",
        "Source / Evidence",
        "Scope / Verification",
    ]
    ws_chk.append(chk_headers)
    for col_idx in range(1, len(chk_headers) + 1):
        c = ws_chk.cell(row=1, column=col_idx)
        c.fill = _HEADER_FILL
        c.font = _HEADER_FONT
    if warn_rows:
        for ticker, name, msg in warn_rows:
            ws_chk.append([ticker, name, msg, "Statement check", "", "", f"scope={scope}"])
            for c_i in range(1, 4):
                ws_chk.cell(row=ws_chk.max_row, column=c_i).fill = _WARN_FILL
    else:
        ws_chk.append(
            [
                "ALL",
                f"All {scope_title.lower()}",
                "No statement check warnings",
                "Statement check",
                "",
                "",
                f"scope={scope} ({len(banks)} banks)",
            ]
        )

    ws_chk.append(
        [
            "METHOD",
            f"Scope: {scope} ({len(banks)} banks)",
            "Implied CoE: zero-growth, full-payout (positive ordinary trailing earnings / converted market cap; no balance dependency). RoTBV: opening/closing average TBV.",
            "Methodology",
            "",
            "",
            f"scope={scope}",
        ]
    )
    for c_i in range(1, len(chk_headers) + 1):
        ws_chk.cell(row=ws_chk.max_row, column=c_i).fill = _SECTION_FILL
        ws_chk.cell(row=ws_chk.max_row, column=c_i).font = _SECTION_FONT

    for drow in detail_rows:
        ws_chk.append(drow)

    effective_incomplete: list[str]
    if incomplete_banks is not None:
        effective_incomplete = sorted({str(k).strip() for k in incomplete_banks if str(k).strip()})
    else:
        raw_inc = (
            comps_payload.get("incomplete_followed")
            if scope == "followed"
            else comps_payload.get("incomplete_keys")
        )
        effective_incomplete = (
            sorted({str(k).strip() for k in raw_inc if str(k).strip()})
            if isinstance(raw_inc, Sequence) and not isinstance(raw_inc, (str, bytes))
            else []
        )
    if effective_incomplete:
        ws_chk.append(
            [
                "COVERAGE",
                f"Incomplete coverage ({len(effective_incomplete)})",
                f"Bank comparison figures unavailable or degraded for: {', '.join(effective_incomplete)}",
                "Coverage warning",
                "",
                "",
                f"scope={scope}",
            ]
        )
        for c_i in range(1, len(chk_headers) + 1):
            ws_chk.cell(row=ws_chk.max_row, column=c_i).fill = _WARN_FILL

    chk_widths = [14, 28, 64, 20, 40, 44, 34]
    for idx, w in enumerate(chk_widths, start=1):
        ws_chk.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = w

    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()
