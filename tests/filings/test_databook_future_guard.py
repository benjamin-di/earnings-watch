"""Tests for databook period parsing (Q1-3, Mar/Jun/Sep/Dec), segment skip, and future-period guards."""

from __future__ import annotations

import io

import openpyxl

from filings_library.databook_extract import (
    extract_databook_observations,
    infer_default_databook_mapping,
    parse_period_column_header,
)
from filings_library.financials import select_winning_observations


def test_parse_period_column_header_ytd_months_and_no_bare_year_fallthrough() -> None:
    assert parse_period_column_header("2026", "Q1-3", is_balance_sheet=False) == (
        2026,
        "Q3",
        "9M",
        "2026-09-30",
    )
    assert parse_period_column_header("2026", "Sep", is_balance_sheet=True) == (
        2026,
        "Q3",
        "instant",
        "2026-09-30",
    )
    assert parse_period_column_header("2025", "Dec", is_balance_sheet=True) == (
        2025,
        "FY",
        "instant",
        "2025-12-31",
    )
    assert parse_period_column_header("2026", "Q1-2", is_balance_sheet=False) == (
        2026,
        "H1",
        "6M",
        "2026-06-30",
    )
    # Unrecognized sub-header must NOT fall through to bare-year FY2026
    assert parse_period_column_header("2026", "Forecast", is_balance_sheet=False) is None
    assert parse_period_column_header("2025", "", is_balance_sheet=False) == (
        2025,
        "FY",
        "12M",
        "2025-12-31",
    )


def test_databook_skips_segments_and_rejects_future_periods() -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "BG T02 (P&L)"
    ws.append(["(in EUR million)", "", "", ""])
    ws.append(["Line", "2025", "2026", "2036"])
    ws.append(["", "FY", "Q1-3", ""])
    ws.append(["Net interest income", 1800, 1465, 9999])

    ws_seg = wb.create_sheet("BG T05 (Segments)")
    ws_seg.append(["(in EUR million)", ""])
    ws_seg.append(["Line", "2025"])
    ws_seg.append(["Customer deposits", 3386])

    buf = io.BytesIO()
    wb.save(buf)
    raw = buf.getvalue()

    tmpl, mapping = infer_default_databook_mapping(raw)
    assert tmpl == "bank"
    assert "BG T05 (Segments)" not in mapping["sheets"]
    assert "BG T02 (P&L)" in mapping["sheets"]

    obs = extract_databook_observations(
        raw,
        source_key="synth-bank",
        mapping=mapping,
        document_id="doc-q3-2026",
        filed_date="2026-10-19",
    )
    periods = {(o["fiscal_year"], o["fiscal_period"], o["duration"], o["period_end"]) for o in obs}
    assert (2025, "FY", "12M", "2025-12-31") in periods
    assert (2026, "Q3", "9M", "2026-09-30") in periods
    # 2036 future column must be dropped
    assert all(o["fiscal_year"] != 2036 for o in obs)


def test_select_winning_observations_drops_future_dated_databook_rows() -> None:
    obs = [
        {
            "statement": "bs",
            "metric_key": "stockholders_equity",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": 4.34e9,
            "source_method": "esef_json",
            "filed_date": "2026-03-01",
        },
        {
            "statement": "bs",
            "metric_key": "stockholders_equity",
            "fiscal_year": 2026,
            "fiscal_period": "FY",
            "period_end": "2026-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": 4.45e9,
            "source_method": "databook_xlsx",
            "filed_date": "2026-10-19",
        },
    ]
    winners = select_winning_observations(obs)
    years = {k[2] for k in winners}
    assert years == {2025}
