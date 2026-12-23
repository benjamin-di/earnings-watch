"""Synthetic fail-first tests for workbook group equity panel evidence extraction."""

from __future__ import annotations

import io
from typing import Any

import openpyxl
import pytest

from filings_library.databook_statements import (
    DATABOOK_TREE_EXTRACTOR_VERSION,
    _filter_tree_statements,
    extract_databook_balance_sheet_tree,
)


def _save_wb(wb: openpyxl.Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def _add_precise_bs(
    wb: openpyxl.Workbook,
    *,
    currency: str = "€",
    include_goodwill_and_other: bool = True,
) -> None:
    """Add a synthetic consolidated Balance Sheet with precise 3-decimal million values."""
    ws = wb.active
    assert ws is not None
    ws.title = "Balance Sheet"
    ws["B1"] = f"Consolidated Balance Sheet ({currency}m)"
    ws["C2"] = "4Q25"
    ws["D2"] = "1Q26"
    ws["E2"] = "2Q26"
    ws["F2"] = "3Q26"

    # Assets (exact sums so calculation edges verify)
    # 4Q25: loans 50000 + gw 412.310 + other_int 1185.620 = 51597.930
    # 1Q26: loans 51000 + gw 410.220 + other_int 1179.410 = 52589.630
    # 2Q26: loans 52000 + gw 409.180 + other_int 1172.340 = 53581.520
    # 3Q26: loans 53000 + gw 408.210 + other_int 1168.390 = 54576.600
    rows: list[tuple[str, list[float], bool]] = [
        ("Assets", [], False),
        ("Loans to customers", [50000.0, 51000.0, 52000.0, 53000.0], False),
    ]
    if include_goodwill_and_other:
        rows.extend(
            [
                ("Goodwill", [412.310, 410.220, 409.180, 408.210], False),
                ("Other intangible assets", [1185.620, 1179.410, 1172.340, 1168.390], False),
            ]
        )
    else:
        rows.append(
            ("Goodwill and intangible assets", [1597.930, 1589.630, 1581.520, 1576.600], False)
        )
    rows.extend(
        [
            ("Total assets", [51597.930, 52589.630, 53581.520, 54576.600], True),
            ("Liabilities & Equity", [], False),
            ("Deposits from customers", [46876.930, 47692.630, 48499.520, 49225.600], False),
            ("Minorities", [220.890, 218.710, 224.640, 230.940], False),
            (
                "Group Shareholders' Equity:",
                [4500.110, 4678.290, 4857.360, 5120.060],
                False,
            ),
            (
                "Total liabilities and shareholders' equity",
                [51597.930, 52589.630, 53581.520, 54576.600],
                True,
            ),
        ]
    )

    r_idx = 3
    for label, vals, is_bold in rows:
        ws.cell(row=r_idx, column=2, value=label)
        if is_bold:
            ws.cell(row=r_idx, column=2).font = openpyxl.styles.Font(bold=True)
        for offset, val in enumerate(vals):
            cell = ws.cell(row=r_idx, column=3 + offset, value=val)
            cell.number_format = "#,##0.000"
        r_idx += 1


def _add_equity_panel(
    wb: openpyxl.Workbook,
    *,
    sheet_name: str = "Group Shareholder's Equity & TE",
    title_caption: str = "Shareholders' Equity attributable to the Group, €m",
    panel_caption: str = "Tangible Equity, EoP & AVG , €m",
    num_fmt: str = "#,##0,",
    multiplier: float = 1000.0,
    include_rollforward_coupons: bool = True,
    include_rote_rows: bool = True,
    include_9m_duplicate: bool = True,
    duplicate_conflict: bool = False,
    at1_label: str = "AT1",
    tbv_label: str = "Tangible Equity",
    eq_override_3q26: float | None = None,
    at1_override_3q26: float | None = None,
    tbv_override_3q26: float | None = None,
    omit_other_intangible: bool = False,
    future_col_header: str | None = None,
) -> None:
    """Add a synthetic group equity & tangible equity panel stored in thousands, displayed as €m."""
    ws = wb.create_sheet(sheet_name)
    ws["B2"] = title_caption

    if include_rollforward_coupons:
        # Rollforward block above the panel with an AT1 coupon reserve line (must never match)
        ws["B4"] = "Shareholders' equity as at 31 December 2025"
        ws["H4"] = 4500
        ws["B5"] = "Change in reserve related coupon on AT1 instruments"
        ws["H5"] = -145
        ws["B6"] = "Net profit (loss) for the period"
        ws["H6"] = 765
        ws["B7"] = "Shareholders' equity as at 30 September 2026"
        ws["H7"] = 5120

    # Multi-period header band (merged year headers + quarter subheaders, plus optional 9M26 dup)
    ws["F10"] = "2025"
    ws["G10"] = "2026"
    ws.merge_cells("G10:I10")
    if future_col_header:
        ws["J10"] = future_col_header

    if include_9m_duplicate:
        ws["C11"] = "9M26"
    ws["F11"] = "4Q"
    ws["G11"] = "1Q"
    ws["H11"] = "2Q"
    ws["I11"] = "3Q"

    ws["B12"] = panel_caption

    # Rounded to nearest €1m (stored in €000 when multiplier=1000, displayed with #,##0,)
    # Exact BS values:
    # 4Q25: eq=4500.110, gw=412.310, int=1185.620 -> panel rounded: 4500, 412, 1186, hfs=0, at1=625.410 -> tbv=2276.590
    # 1Q26: eq=4678.290, gw=410.220, int=1179.410 -> panel rounded: 4678, 410, 1179, hfs=0.250, at1=625.410 -> tbv=2463.340
    # 2Q26: eq=4857.360, gw=409.180, int=1172.340 -> panel rounded: 4857, 409, 1172, hfs=0, at1=710.125 -> tbv=2565.875
    # 3Q26: eq=5120.060, gw=408.210, int=1168.390 -> panel rounded: 5120, 408, 1168, hfs=0, at1=712.345 -> tbv=2831.655
    # Precise BS TBV for 3Q26 = 5120.060 - 408.210 - 1168.390 - 712.345 = 2831.115
    # Panel TBV for 3Q26 = 2831.655 (diff = +0.540m, from -0.060 + 0.210 + 0.390)
    col_data: dict[int, dict[str, float]] = {
        6: {"eq": 4500.0, "gw": 412.0, "int": 1186.0, "hfs": 0.0, "at1": 625.410},
        7: {"eq": 4678.0, "gw": 410.0, "int": 1179.0, "hfs": 0.250, "at1": 625.410},
        8: {"eq": 4857.0, "gw": 409.0, "int": 1172.0, "hfs": 0.0, "at1": 710.125},
        9: {
            "eq": eq_override_3q26 if eq_override_3q26 is not None else 5120.0,
            "gw": 408.0,
            "int": 1168.0,
            "hfs": 0.0,
            "at1": at1_override_3q26 if at1_override_3q26 is not None else 712.345,
        },
    }
    if include_9m_duplicate:
        dup = dict(col_data[9])
        if duplicate_conflict:
            dup["at1"] = dup["at1"] + 50.0
        col_data[3] = dup
    if future_col_header:
        col_data[10] = {"eq": 5300.0, "gw": 405.0, "int": 1160.0, "hfs": 0.0, "at1": 712.345}

    row_specs: list[tuple[int, str, str]] = [
        (14, "Shareholders' Equity", "eq"),
        (15, "Goodwill", "gw"),
    ]
    if not omit_other_intangible:
        row_specs.append((16, "Intangible", "int"))
    row_specs.extend(
        [
            (17, "HFS intangible", "hfs"),
            (18, at1_label, "at1"),
        ]
    )

    for r_idx, label, key in row_specs:
        ws.cell(row=r_idx, column=2, value=label)
        for c_idx, vals in col_data.items():
            cell = ws.cell(row=r_idx, column=c_idx, value=vals[key] * multiplier)
            cell.number_format = num_fmt

    ws.cell(row=20, column=2, value=tbv_label)
    for c_idx, vals in col_data.items():
        intang = vals["gw"] + (0.0 if omit_other_intangible else vals["int"]) + vals["hfs"]
        tbv_val = (
            tbv_override_3q26
            if (c_idx == 9 and tbv_override_3q26 is not None)
            else round(vals["eq"] - intang - vals["at1"], 6)
        )
        cell = ws.cell(row=20, column=c_idx, value=tbv_val * multiplier)
        cell.number_format = num_fmt

    if include_rote_rows:
        ws.cell(row=22, column=2, value="Tangible Equity (for RoTE calculation purposes only), EOP")
        ws.cell(row=23, column=2, value="Tangible Equity (for RoTE calculation purposes only), AVG")
        for c_idx, vals in col_data.items():
            c1 = ws.cell(row=22, column=c_idx, value=(vals["eq"] - 1900.0) * multiplier)
            c2 = ws.cell(row=23, column=c_idx, value=(vals["eq"] - 1950.0) * multiplier)
            c1.number_format = num_fmt
            c2.number_format = num_fmt


def test_extracts_validated_group_equity_panel_and_bumps_version() -> None:
    """Validates positive extraction: thousands stored / millions displayed, FY + quarterly cols."""
    assert DATABOOK_TREE_EXTRACTOR_VERSION != "databook-stmts-5"

    wb = openpyxl.Workbook()
    _add_precise_bs(wb)
    _add_equity_panel(wb)

    tree = extract_databook_balance_sheet_tree(
        _save_wb(wb),
        document_id="doc-synth-1",
        source_key="synth-bank",
        filing_date="2026-10-28",
        fy_end_month=12,
        default_currency="EUR",
    )
    assert tree is not None
    assert "equity_evidence" in tree
    evidence = tree["equity_evidence"]
    assert isinstance(evidence, list)
    by_pe: dict[str, dict[str, Any]] = {item["period_end"]: item for item in evidence}
    assert sorted(by_pe.keys()) == ["2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30"]

    q3 = by_pe["2026-09-30"]
    assert q3["kind"] == "panel"
    assert q3["currency"] == "EUR"
    assert q3["scale"] == 1_000_000.0
    assert q3["nci"] is None
    assert q3["total_equity"] == pytest.approx(5_120_000_000.0)
    assert q3["at1_equity"] == pytest.approx(712_345_000.0)
    assert q3["book_value"] == pytest.approx(4_407_655_000.0)
    assert q3["intangibles"] == pytest.approx(1_576_000_000.0)
    assert q3["tangible_book_value"] == pytest.approx(2_831_655_000.0)
    assert "group-shareholder-s-equity-te" in q3["locator"]

    fy = by_pe["2025-12-31"]
    assert fy["at1_equity"] == pytest.approx(625_410_000.0)
    assert fy["tangible_book_value"] == pytest.approx(2_276_590_000.0)

    # 1Q26 includes non-zero HFS intangible (0.250m)
    q1 = by_pe["2026-03-31"]
    assert q1["intangibles"] == pytest.approx(1_589_250_000.0)
    assert q1["tangible_book_value"] == pytest.approx(2_463_340_000.0)


def test_filter_tree_statements_drops_equity_evidence_when_bs_excluded() -> None:
    """Equity evidence belongs to the BS statement and must not leak onto P&L-only trees."""
    tree = {
        "statements": {
            "bs": {"rows": [{"values": [{"end": "2026-09-30"}]}]},
            "pnl": {"rows": [{"values": [{"end": "2026-09-30"}]}]},
        },
        "period_end": "2026-09-30",
        "filing_date": "2026-10-28",
        "equity_evidence": [{"kind": "panel", "period_end": "2026-09-30"}],
    }
    bs_only = _filter_tree_statements(tree, {"bs"})
    assert bs_only is not None and "equity_evidence" in bs_only
    pnl_only = _filter_tree_statements(tree, {"pnl"})
    assert pnl_only is not None and "equity_evidence" not in pnl_only


def test_rejects_at1_coupons_and_rote_only_panel() -> None:
    """Panels with AT1 coupon accruals or RoTE-only tangible equity must never be accepted."""
    wb = openpyxl.Workbook()
    _add_precise_bs(wb)
    _add_equity_panel(
        wb,
        at1_label="Accrual for pay-out, potential AT1 coupons and effects from AT1 buybacks",
        tbv_label="Tangible Equity (for Net RoTE calculation), EoP",
    )
    tree = extract_databook_balance_sheet_tree(
        _save_wb(wb),
        document_id="doc-neg-coupons",
        source_key="synth-bank",
        filing_date="2026-10-28",
        default_currency="EUR",
    )
    assert tree is not None
    assert not tree.get("equity_evidence")


def test_rejects_wrong_unit_scale_contradiction() -> None:
    """Declaring €m with #,##0 (no trailing comma) when raw values are in €000 must reject."""
    wb = openpyxl.Workbook()
    _add_precise_bs(wb)
    _add_equity_panel(wb, num_fmt="#,##0", multiplier=1000.0)
    tree = extract_databook_balance_sheet_tree(
        _save_wb(wb),
        document_id="doc-neg-scale",
        source_key="synth-bank",
        filing_date="2026-10-28",
        default_currency="EUR",
    )
    assert tree is not None
    assert not tree.get("equity_evidence")


def test_rejects_wrong_currency() -> None:
    """Currency mismatch between panel (USD) and BS (EUR) must reject."""
    wb = openpyxl.Workbook()
    _add_precise_bs(wb, currency="€")
    _add_equity_panel(
        wb,
        title_caption="Shareholders' Equity attributable to the Group, USD m",
        panel_caption="Tangible Equity, EoP, USD m",
    )
    tree = extract_databook_balance_sheet_tree(
        _save_wb(wb),
        document_id="doc-neg-ccy",
        source_key="synth-bank",
        filing_date="2026-10-28",
        default_currency="EUR",
    )
    assert tree is not None
    assert not tree.get("equity_evidence")


@pytest.mark.parametrize(
    "sheet_name,title_caption",
    [
        ("Standalone Equity & TE", "Parent company standalone equity, €m"),
        ("Retail Division Equity", "Retail segment equity & TE, €m"),
        ("Bank Only Equity", "Bank only shareholders' equity, €m"),
    ],
)
def test_rejects_non_group_scope(sheet_name: str, title_caption: str) -> None:
    """Standalone, bank-only, and divisional/segment equity panels must be rejected."""
    wb = openpyxl.Workbook()
    _add_precise_bs(wb)
    _add_equity_panel(wb, sheet_name=sheet_name, title_caption=title_caption)
    tree = extract_databook_balance_sheet_tree(
        _save_wb(wb),
        document_id="doc-neg-scope",
        source_key="synth-bank",
        filing_date="2026-10-28",
        default_currency="EUR",
    )
    assert tree is not None
    assert not tree.get("equity_evidence")


def test_rejects_nci_included_in_panel_equity() -> None:
    """Panel reporting total equity INCLUDING NCI (5120 + 231 = 5351) must reject for that period."""
    wb = openpyxl.Workbook()
    _add_precise_bs(wb)
    _add_equity_panel(wb, eq_override_3q26=5351.0)
    tree = extract_databook_balance_sheet_tree(
        _save_wb(wb),
        document_id="doc-neg-nci",
        source_key="synth-bank",
        filing_date="2026-10-28",
        default_currency="EUR",
    )
    assert tree is not None
    by_pe = {e["period_end"]: e for e in tree.get("equity_evidence", [])}
    assert "2026-09-30" not in by_pe


def test_rejects_contradictory_duplicate_period_columns() -> None:
    """Conflicting values between 9M26 and 3Q26 for the same period_end must reject 2026-09-30."""
    wb = openpyxl.Workbook()
    _add_precise_bs(wb)
    _add_equity_panel(wb, include_9m_duplicate=True, duplicate_conflict=True)
    tree = extract_databook_balance_sheet_tree(
        _save_wb(wb),
        document_id="doc-neg-dup",
        source_key="synth-bank",
        filing_date="2026-10-28",
        default_currency="EUR",
    )
    assert tree is not None
    by_pe = {e["period_end"]: e for e in tree.get("equity_evidence", [])}
    assert "2026-09-30" not in by_pe
    assert "2025-12-31" in by_pe


def test_rejects_arithmetic_conflict_and_five_percent_discrepancy() -> None:
    """Panel TBV that breaks component arithmetic (even by >5% or >rounding tol) must reject."""
    wb = openpyxl.Workbook()
    _add_precise_bs(wb)
    _add_equity_panel(wb, tbv_override_3q26=2600.0)
    tree = extract_databook_balance_sheet_tree(
        _save_wb(wb),
        document_id="doc-neg-arith",
        source_key="synth-bank",
        filing_date="2026-10-28",
        default_currency="EUR",
    )
    assert tree is not None
    by_pe = {e["period_end"]: e for e in tree.get("equity_evidence", [])}
    assert "2026-09-30" not in by_pe


def test_rejects_partial_intangibles_deduction() -> None:
    """Omitting Other intangible assets when BS reports both Goodwill and Other must reject."""
    wb = openpyxl.Workbook()
    _add_precise_bs(wb, include_goodwill_and_other=True)
    _add_equity_panel(wb, omit_other_intangible=True)
    tree = extract_databook_balance_sheet_tree(
        _save_wb(wb),
        document_id="doc-neg-partial-intang",
        source_key="synth-bank",
        filing_date="2026-10-28",
        default_currency="EUR",
    )
    assert tree is not None
    assert not tree.get("equity_evidence")


def test_rejects_future_period_column_beyond_filing_date() -> None:
    """Forecast/future columns beyond filing_date must never appear in equity_evidence."""
    wb = openpyxl.Workbook()
    _add_precise_bs(wb)
    _add_equity_panel(wb, future_col_header="4Q26")
    tree = extract_databook_balance_sheet_tree(
        _save_wb(wb),
        document_id="doc-neg-future",
        source_key="synth-bank",
        filing_date="2026-10-28",
        default_currency="EUR",
    )
    assert tree is not None
    by_pe = {e["period_end"]: e for e in tree.get("equity_evidence", [])}
    assert "2026-12-31" not in by_pe
    assert "2026-09-30" in by_pe
