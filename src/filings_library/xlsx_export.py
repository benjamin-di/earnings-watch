"""3-tab Excel (.xlsx) financial workbook exporter (`Statements`, `Checks`, `Lineage`)."""

from __future__ import annotations

import io
from collections.abc import Mapping, Sequence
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


def build_bank_comps_xlsx(comps_payload: Mapping[str, Any]) -> bytes:
    """Render a 2-tab Excel workbook (`Bank Comps`, `Checks`) with formula-driven medians & Implied CoE."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Bank Comps"

    banks: Sequence[Mapping[str, Any]] = comps_payload.get("banks") or ()
    ws.append([f"Bank Peer Comps ({len(banks)} Authorized Banks)"])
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
    ]
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        c = ws.cell(row=2, column=col_idx)
        c.fill = _HEADER_FILL
        c.font = _HEADER_FONT
        c.alignment = Alignment(horizontal="center" if col_idx >= 3 else "left", wrap_text=True)

    first_data_row = 3
    warn_rows: list[tuple[str, str, str]] = []
    for idx, b in enumerate(banks):
        r = first_data_row + idx
        ticker = str(b.get("ticker") or b.get("source_key") or "")
        name = str(b.get("name") or ticker)
        warns = b.get("warn_messages") or []
        warn_cnt = int(b.get("warn_count") or len(warns))
        for msg in warns:
            warn_rows.append((ticker, name, str(msg)))

        # Formula for Implied CoE = RoTBV / P/TBV (at g=0%) when both are positive
        coe_formula = f'=IF(AND(ISNUMBER(D{r}),ISNUMBER(E{r}),D{r}>0,E{r}>0),E{r}/D{r},"")'
        ws.append(
            [
                ticker,
                name,
                str(b.get("bs_period") or ""),
                b.get("p_to_tbv"),
                b.get("rotbv_pct"),
                b.get("pe_ltm"),
                coe_formula,
                b.get("total_shareholder_yield_pct"),
                b.get("cet1_ratio_pct"),
                b.get("cet1_mda_headroom_bps"),
                b.get("cost_to_income_pct"),
                b.get("operating_jaws_pp"),
                b.get("cost_of_risk_bps"),
                b.get("npl_ratio_pct"),
                warn_cnt,
                b.get("cet1_ratio_period"),
                b.get("cet1_ratio_period_end"),
                b.get("cet1_ratio_verification_status"),
                b.get("cet1_mda_headroom_verification_status"),
            ]
        )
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
        for c_i, num_fmt in fmt_by_col.items():
            cell = ws.cell(row=r, column=c_i)
            if isinstance(cell.value, (int, float)) or (
                isinstance(cell.value, str) and cell.value.startswith("=")
            ):
                cell.number_format = num_fmt
        if warn_cnt > 0:
            ws.cell(row=r, column=15).fill = _WARN_FILL

    if banks:
        last_data_row = first_data_row + len(banks) - 1
        med_row = last_data_row + 1
        med_vals: list[Any] = [f"Median ({len(banks)})", "", ""]
        for col_idx in range(4, 15):
            col_l = openpyxl.utils.get_column_letter(col_idx)
            span = f"{col_l}{first_data_row}:{col_l}{last_data_row}"
            med_vals.append(
                f'=IF(COUNT({span}),MEDIAN({span}),"")'
                if col_idx in (9, 10)
                else f"=MEDIAN({span})"
            )
        med_vals.append(f"=SUM(O{first_data_row}:O{last_data_row})")
        ws.append(med_vals)
        for col_idx in range(1, len(headers) + 1):
            c = ws.cell(row=med_row, column=col_idx)
            c.fill = _SECTION_FILL
            c.font = _SECTION_FONT
            if col_idx == 4:
                c.number_format = '0.00"x"'
            elif col_idx in (5, 7, 11):
                c.number_format = '0.0"%"'
            elif col_idx == 6:
                c.number_format = '0.0"x"'
            elif col_idx in (8, 9, 14):
                c.number_format = '0.00"%"'
            elif col_idx == 10:
                c.number_format = '+#,##0" bps";-#,##0" bps";0" bps"'
            elif col_idx == 12:
                c.number_format = '+0.0" pp";-0.0" pp";0.0" pp"'
            elif col_idx == 13:
                c.number_format = '#,##0" bps"'
            elif col_idx == 15:
                c.number_format = "0"

    widths = [12, 26, 12, 11, 12, 11, 15, 14, 11, 18, 11, 18, 12, 11, 11, 15, 18, 20, 27]
    for idx, w in enumerate(widths, start=1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = w

    # Tab 2: Checks
    ws_chk = wb.create_sheet("Checks")
    chk_headers = ["Ticker", "Bank", "Warning"]
    ws_chk.append(chk_headers)
    for col_idx in range(1, len(chk_headers) + 1):
        c = ws_chk.cell(row=1, column=col_idx)
        c.fill = _HEADER_FILL
        c.font = _HEADER_FONT
    if warn_rows:
        for ticker, name, msg in warn_rows:
            ws_chk.append([ticker, name, msg])
            for c_i in range(1, 4):
                ws_chk.cell(row=ws_chk.max_row, column=c_i).fill = _WARN_FILL
    else:
        ws_chk.append(["ALL", "All authorized banks", "No statement check warnings"])
    ws_chk.column_dimensions["A"].width = 14
    ws_chk.column_dimensions["B"].width = 28
    ws_chk.column_dimensions["C"].width = 72

    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()
