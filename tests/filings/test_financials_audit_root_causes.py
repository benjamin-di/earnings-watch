"""Fail-first regression tests for systemic Financials & Databook root causes:

1. Annual & Combined Ratios views must not leak quarterly bank_bs_bridge columns (e.g. 2026-Q3
   in Annual, 2025-Q3 in Combined), and by_mp must index all ratios_periods.
2. Combined mode must not dump completed-year interims (e.g. 2026-Q1..Q4 alongside FY2026)
   when latest_annual is already present and no newer-year interims exist yet.
3. Databook scale calibration must catch 1,000x Balance Sheet over-scaling ('Balance Sheet, bn'
   header over raw millions -> >5T EUR assets/loans).
4. Databook 3-row merged headers must reject '% Chng' / 'Adjustments' / 'Non-GAAP Adjusted'
   sub-columns rather than overwriting 'GAAP Reported' with a ratio or adjusted figure.
"""

from __future__ import annotations

import io
from typing import Any

import openpyxl

from filings_library.databook_extract import (
    extract_databook_observations,
    infer_default_databook_mapping,
)
from filings_library.financials import build_financial_statements


def _obs(
    metric_key: str,
    fy: int,
    fp: str,
    dur: str,
    value: float,
    period_end: str,
    *,
    statement: str = "pnl",
    currency: str = "EUR",
    source_key: str = "synth-issuer",
    source_method: str = "databook_xlsx",
    tier: int = 2,
    filed_date: str = "2026-11-01",
) -> dict[str, Any]:
    return {
        "source_key": source_key,
        "statement": statement,
        "metric_key": metric_key,
        "label": metric_key.replace("_", " ").title(),
        "fiscal_year": fy,
        "fiscal_period": fp,
        "period_end": period_end,
        "duration": dur,
        "basis": "reported",
        "value": float(value),
        "currency": currency,
        "tier": tier,
        "source_method": source_method,
        "verification_status": "verified",
        "filed_date": filed_date,
    }


def _bridge_entry(period_end: str, equity: float = 35_000_000_000.0) -> dict[str, Any]:
    return {
        "period_end": period_end,
        "currency": "EUR",
        "total_equity": equity,
        "nci": 1_500_000_000.0,
        "at1_equity": 3_500_000_000.0,
        "book_value": equity - 5_000_000_000.0,
        "intangibles": 2_000_000_000.0,
        "tangible_book_value": equity - 7_000_000_000.0,
    }


def test_annual_and_combined_ratios_do_not_leak_extra_quarterly_bridge_columns() -> None:
    """Annual mode must not inject 2026-Q3/2026-Q2 from bank_bs_bridge, and Combined mode
    must not inject prior-year 2025-Q3 from bank_bs_bridge; older FY bridge columns that ARE
    included must still have their CET1/NPL metrics indexed in by_mp."""
    obs = [
        _obs("net_interest_income", 2022, "FY", "12M", 7_000_000_000, "2022-12-31"),
        _obs("net_interest_income", 2023, "FY", "12M", 8_000_000_000, "2023-12-31"),
        _obs("net_interest_income", 2024, "FY", "12M", 8_300_000_000, "2024-12-31"),
        _obs("net_interest_income", 2025, "FY", "12M", 8_200_000_000, "2025-12-31"),
        _obs("net_interest_income", 2025, "Q3", "9M", 6_100_000_000, "2025-09-30"),
        _obs("net_interest_income", 2026, "Q1", "3M", 2_000_000_000, "2026-03-31"),
        _obs("net_interest_income", 2026, "Q2", "3M", 2_100_000_000, "2026-06-30"),
        _obs("net_interest_income", 2026, "Q3", "3M", 2_100_000_000, "2026-09-30"),
        _obs("net_interest_income", 2026, "Q3", "9M", 6_200_000_000, "2026-09-30"),
        _obs(
            "cet1_capital", 2022, "FY", "instant", 23_900_000_000, "2022-12-31", statement="capital"
        ),
        _obs(
            "cet1_capital", 2023, "FY", "instant", 25_700_000_000, "2023-12-31", statement="capital"
        ),
        _obs(
            "cet1_capital", 2024, "FY", "instant", 26_200_000_000, "2024-12-31", statement="capital"
        ),
        _obs(
            "cet1_capital", 2025, "FY", "instant", 25_900_000_000, "2025-12-31", statement="capital"
        ),
        _obs(
            "cet1_capital", 2026, "Q3", "instant", 25_600_000_000, "2026-09-30", statement="capital"
        ),
    ]
    bridge = {
        "FY2022": _bridge_entry("2022-12-31"),
        "FY2023": _bridge_entry("2023-12-31"),
        "FY2024": _bridge_entry("2024-12-31"),
        "FY2025": _bridge_entry("2025-12-31"),
        "2025-Q3": _bridge_entry("2025-09-30"),
        "2026-Q1": _bridge_entry("2026-03-31"),
        "2026-Q2": _bridge_entry("2026-06-30"),
        "2026-Q3": _bridge_entry("2026-09-30"),
    }

    annual = build_financial_statements(
        obs, periodicity="annual", template="bank", bank_bs_bridge=bridge
    )
    assert "2026-Q3" not in annual["ratios_periods"]
    assert "2026-Q2" not in annual["ratios_periods"]
    assert "2025-Q3" not in annual["ratios_periods"]
    assert "FY2025" in annual["ratios_periods"]

    combined = build_financial_statements(
        obs, periodicity="combined", template="bank", bank_bs_bridge=bridge
    )
    assert "2025-Q3" not in combined["ratios_periods"]
    ratios_by_key = {r["key"]: r["values"] for r in combined["ratios"]}
    # FY2022 pulled from bridge must also have its CET1 Capital populated
    if "FY2022" in combined["ratios_periods"]:
        assert ratios_by_key["cet1_capital"]["FY2022"]["val"] == 23_900_000_000.0


def test_combined_mode_does_not_duplicate_completed_fy_quarters() -> None:
    """When FY2026 is already filed and no 2027 interims exist yet (e.g. August FY-end issuer),
    combined mode must not dump 2026-Q1..Q4 alongside FY2026."""
    obs = [
        _obs("revenue", 2024, "FY", "12M", 25_000_000_000, "2024-08-31", currency="USD"),
        _obs("revenue", 2025, "FY", "12M", 30_000_000_000, "2025-08-31", currency="USD"),
        _obs("revenue", 2026, "FY", "12M", 37_000_000_000, "2026-08-31", currency="USD"),
        _obs("revenue", 2026, "Q1", "3M", 8_500_000_000, "2025-11-30", currency="USD"),
        _obs("revenue", 2026, "Q2", "3M", 9_000_000_000, "2026-02-28", currency="USD"),
        _obs("revenue", 2026, "Q3", "3M", 9_500_000_000, "2026-05-31", currency="USD"),
        _obs("revenue", 2026, "Q4", "3M", 10_000_000_000, "2026-08-31", currency="USD"),
    ]
    built = build_financial_statements(obs, periodicity="combined", template="corporate")
    assert built["periods"] == ["FY2024", "FY2025", "FY2026"]
    assert "2026-Q4" not in built["periods"]
    assert "2026-Q4" not in built["ratios_periods"]


def test_databook_bs_scale_calibration_fixes_bn_header_over_raw_millions() -> None:
    """A Balance Sheet labelled 'Balance Sheet, bn' whose raw cells are in millions (e.g.
    Total assets = 918,254.46, Loans to customers = 466,126.32) must calibrate down to €918.3B
    and €466.1B instead of €918.3T and €466.1T."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Balance Sheet"
    ws.append([None, "Balance Sheet, bn", "FY25", "Q3 2026"])
    ws.append([None, "Loans to customers", 433540.515, 466126.319])
    ws.append([None, "Total assets", 870237.736, 918254.461])

    buf = io.BytesIO()
    wb.save(buf)
    xlsx_bytes = buf.getvalue()

    _tmpl, mapping = infer_default_databook_mapping(xlsx_bytes)
    obs = extract_databook_observations(
        xlsx_bytes,
        source_key="synth-bank",
        mapping=mapping,
        document_id="doc-ucg-style",
        filed_date="2026-11-05",
    )
    by_kp = {(o["metric_key"], o["fiscal_year"], o["fiscal_period"]): o["value"] for o in obs}
    assert 400e9 < by_kp[("loans_and_advances", 2026, "Q3")] < 500e9
    assert 850e9 < by_kp[("total_assets", 2026, "Q3")] < 950e9


def test_databook_3row_merged_header_skips_pct_change_and_nongaap_subcolumns() -> None:
    """When a merged date header spans GAAP Reported / % Chng / Adjustments / Non-GAAP Adjusted
    in the row below, extract_databook_observations must keep GAAP Reported and drop % Chng
    and Non-GAAP sub-columns."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Income Statement"
    ws.append(["Synthetic Pharma", None, None, None, None, None, None, None, None])
    ws.append(
        [
            None,
            "($ in millions)",
            "Twelve Months Ended",
            None,
            None,
            None,
            "Twelve Months Ended",
            None,
            None,
        ]
    )
    ws.append([None, None, "2025-12-31", None, None, None, "2024-12-31", None, None])
    ws.merge_cells("C3:F3")
    ws.merge_cells("G3:I3")
    ws.append(
        [
            None,
            None,
            "GAAP Reported",
            "% Chng",
            "Adjustments",
            "Non-GAAP Adjusted",
            "GAAP Reported",
            "Adjustments",
            "Non-GAAP Adjusted",
        ]
    )
    ws.append(["Revenue", None, 65179, 0.45, None, 65179, 45043, None, 45043])
    ws.append(["Operating income", None, 26302, 1.04, 972, 27274, 12899, 1414, 14313])

    buf = io.BytesIO()
    wb.save(buf)
    xlsx_bytes = buf.getvalue()

    _tmpl, mapping = infer_default_databook_mapping(xlsx_bytes)
    obs = extract_databook_observations(
        xlsx_bytes,
        source_key="synth-pharma",
        mapping=mapping,
        document_id="doc-lly-style",
        filed_date="2026-02-15",
    )
    op = {
        (o["fiscal_year"], o["fiscal_period"]): o["value"]
        for o in obs
        if o["metric_key"] == "operating_income"
    }
    assert op[(2025, "FY")] == 26_302_000_000.0
    assert op[(2024, "FY")] == 12_899_000_000.0
