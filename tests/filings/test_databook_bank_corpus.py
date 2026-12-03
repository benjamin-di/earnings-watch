"""Synthetic EU bank databook corpus tests for Slice 1 extraction & atomic replace."""

from __future__ import annotations

import io
from pathlib import Path

import openpyxl

from filings_library.databook_extract import (
    extract_databook_observations,
    infer_default_databook_mapping,
    parse_period_column_header,
)
from filings_library.financials import build_financial_statements
from filings_library.models import CompanyTarget
from filings_library.store import FilingsStore


def _wb_bytes(wb: openpyxl.Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_period_header_parsing_eu_bank_quirks_and_future_cutoff() -> None:
    """Verify 9M/6M, ordinal/restated quarters, Mar/Jun/Sep/Dec, bare year guard, and future cutoff."""
    assert parse_period_column_header("9M26", filed_date="2026-10-30") == (
        2026,
        "Q3",
        "9M",
        "2026-09-30",
    )
    assert parse_period_column_header(
        "9M 2026", is_balance_sheet=True, filed_date="2026-10-30"
    ) == (
        2026,
        "Q3",
        "instant",
        "2026-09-30",
    )
    assert parse_period_column_header("6M26", filed_date="2026-10-30") == (
        2026,
        "H1",
        "6M",
        "2026-06-30",
    )
    assert parse_period_column_header(
        "6M 2026", is_balance_sheet=True, filed_date="2026-10-30"
    ) == (
        2026,
        "H1",
        "instant",
        "2026-06-30",
    )
    assert parse_period_column_header("3°Q 2026", filed_date="2026-10-30") == (
        2026,
        "Q3",
        "3M",
        "2026-09-30",
    )
    assert parse_period_column_header("2°Q 2025 restated", filed_date="2026-10-30") == (
        2025,
        "Q2",
        "3M",
        "2025-06-30",
    )
    assert parse_period_column_header("1°Q 2026 pro-forma", filed_date="2026-10-30") == (
        2026,
        "Q1",
        "3M",
        "2026-03-31",
    )
    assert parse_period_column_header(
        "2026", "Mar", is_balance_sheet=True, filed_date="2026-10-30"
    ) == (
        2026,
        "Q1",
        "instant",
        "2026-03-31",
    )
    assert parse_period_column_header(
        "2025", "Dec", is_balance_sheet=True, filed_date="2026-10-30"
    ) == (
        2025,
        "FY",
        "instant",
        "2025-12-31",
    )
    assert parse_period_column_header("2026", "Q1-3", filed_date="2026-10-30") == (
        2026,
        "Q3",
        "9M",
        "2026-09-30",
    )
    assert parse_period_column_header("2026", "Q1-Q2", filed_date="2026-10-30") == (
        2026,
        "H1",
        "6M",
        "2026-06-30",
    )
    # Unrecognized sub-header must NEVER fall through to FY
    assert parse_period_column_header("2025", "Budget", filed_date="2026-10-30") is None
    # Oct 2026 filing must reject FY2026 (2026-12-31 > 2026-10-30 + 15d)
    assert parse_period_column_header("2026", "", filed_date="2026-10-30") is None
    assert parse_period_column_header("FY2026", "", filed_date="2026-10-30") is None


def test_bawag_layout_multisection_flow_durations_equity_disambig_and_sheet_skip() -> None:
    """BAWAG BG T02/T04/T05/T08: flow durations on mixed sheet, re-header, Total equity, no FY2026."""
    wb = openpyxl.Workbook()

    # Sheet 1: BG T02 (Key financials) — mixed P&L + lower Balance Sheet / Capital re-header
    ws_t02 = wb.active
    assert ws_t02 is not None
    ws_t02.title = "BG T02 (Key financials)"
    ws_t02.append(["BAWAG Group Key Financials (in EUR million)"])
    ws_t02.append(["Profit or loss statement"])
    # Blank spacer column (col C) between 2025 and 2026 must NOT get forward-filled with 2025
    ws_t02.append(["", 2025, None, 2026, None, None, None, 2026])
    ws_t02.append(["", None, None, "Q1", "Q2", "Q3", "Q1-3", "Budget"])
    ws_t02.append(["Net interest income", 1500, None, 390, 400, 410, 1200, 1650])
    ws_t02.append(["Net fee and commission income", 360, None, 95, 96, 99, 290, 400])
    ws_t02.append(["Operating expenses", -620, None, -155, -158, -160, -473, -640])
    ws_t02.append(["Total risk costs", -95, None, -25, -24, -26, -75, -100])
    ws_t02.append(["Net profit", 760, None, 205, 210, 215, 630, 840])
    ws_t02.append([])
    # Lower section re-header with fewer columns (no Q1-3 column)
    ws_t02.append(["Balance sheet ratios", 2025, 2026, 2026, 2026])
    ws_t02.append(["", "Dec", "Mar", "Jun", "Sep"])
    ws_t02.append(["Common Equity Tier 1 capital 1)", 3200, 3250, 3300, 3400])
    ws_t02.append(["Total RWA", 20000, 20200, 20500, 20800])
    ws_t02.append(["CET1 ratio", 16.0, 16.09, 16.10, 16.35])

    # Sheet 2: BG T04 (Balance Sheet) with Mar/Jun/Sep/Dec + Total equity vs Shareholders' equity
    ws_t04 = wb.create_sheet("BG T04 (Balance Sheet)")
    ws_t04.append(["Balance Sheet (in EUR million)"])
    ws_t04.append(["", 2025, 2026, 2026, 2026])
    ws_t04.append(["", "Dec", "Mar", "Jun", "Sep"])
    ws_t04.append(["Total assets", 56000, 56500, 57000, 58000])
    ws_t04.append(["Customer loans", 36000, 36200, 36500, 37000])
    ws_t04.append(["Total equity", 4800, 4850, 4900, 5050])
    ws_t04.append(["Shareholders' equity", 4300, 4350, 4400, 4550])

    # Sheet 3: BG T05 (Segments) — must be skipped
    ws_t05 = wb.create_sheet("BG T05 (Segments)")
    ws_t05.append(["Retail Segment (in EUR million)", "2025", "Q3 2026"])
    ws_t05.append(["Net interest income", 111, 22])

    # Sheet 4: BG T08 (Definitions) — must be skipped
    ws_t08 = wb.create_sheet("BG T08 (Definitions)")
    ws_t08.append(["Definitions (in EUR million)", "2025"])
    ws_t08.append(["Net profit", 99999])

    xlsx_bytes = _wb_bytes(wb)
    tmpl, mapping = infer_default_databook_mapping(xlsx_bytes)
    assert tmpl == "bank"
    assert "BG T02 (Key financials)" in mapping["sheets"]
    assert "BG T04 (Balance Sheet)" in mapping["sheets"]
    assert "BG T05 (Segments)" not in mapping["sheets"]
    assert "BG T08 (Definitions)" not in mapping["sheets"]

    obs = extract_databook_observations(
        xlsx_bytes,
        source_key="synth-bawag",
        mapping=mapping,
        document_id="doc-bawag-q3",
        filed_date="2026-10-28",
    )

    # Zero FY2026 rows anywhere
    assert not any(o["fiscal_year"] == 2026 and o["fiscal_period"] == "FY" for o in obs)
    # Zero segment or definition pollution
    assert not any("BG T05" in o["concept"] or "BG T08" in o["concept"] for o in obs)

    # Check P&L periods & flow durations on mixed BG T02 sheet
    nii_rows = {
        (o["fiscal_year"], o["fiscal_period"], o["duration"]): o["value"]
        for o in obs
        if o["metric_key"] == "net_interest_income"
    }
    assert nii_rows == {
        (2025, "FY", "12M"): 1_500_000_000.0,
        (2026, "Q1", "3M"): 390_000_000.0,
        (2026, "Q2", "3M"): 400_000_000.0,
        (2026, "Q3", "3M"): 410_000_000.0,
        (2026, "Q3", "9M"): 1_200_000_000.0,
    }

    # Verify build_financial_statements keeps FY2025 P&L row (would be dropped if duration were instant)
    built_annual = build_financial_statements(obs, periodicity="annual")
    assert "FY2025" in built_annual["periods"]
    pnl_rows = {r["key"]: r for r in built_annual["statements"]["pnl"]}
    assert pnl_rows["net_interest_income"]["values"]["FY2025"]["val"] == 1_500_000_000.0

    # Lower section re-header on BG T02: CET1 capital 1) with instant duration
    cet1_rows = {
        (o["fiscal_year"], o["fiscal_period"], o["duration"]): o["value"]
        for o in obs
        if o["metric_key"] == "cet1_capital"
    }
    assert cet1_rows[(2025, "FY", "instant")] == 3_200_000_000.0
    assert cet1_rows[(2026, "Q3", "instant")] == 3_400_000_000.0

    # BG T04 Balance Sheet: Total equity wins over Shareholders' equity
    eq_rows = {
        (o["fiscal_year"], o["fiscal_period"], o["duration"]): o["value"]
        for o in obs
        if o["metric_key"] == "stockholders_equity"
    }
    assert eq_rows[(2025, "FY", "instant")] == 4_800_000_000.0
    assert eq_rows[(2026, "Q3", "instant")] == 5_050_000_000.0


def test_socgen_mps_unicredit_col_b_ordinal_restated_9m_and_division_skip() -> None:
    """Col-B layouts: GROUPE - EN, P&L trim (3°Q/restated), Income Statement (9M26), skip Italy."""
    # Workbook A: SocGen-style GROUPE - EN & P&L trim
    wb_sg = openpyxl.Workbook()
    ws_sg = wb_sg.active
    assert ws_sg is not None
    ws_sg.title = "GROUPE - EN"
    ws_sg.append(["", "Societe Generale Group (in EUR m)"])
    ws_sg.append(["", "", "3°Q 2026", "2°Q 2025 restated", "1°Q 2026"])
    ws_sg.append(["", "Net banking income", 6850, 6400, 6650])
    ws_sg.append(["", "Gross operating profit", 2500, 2200, 2350])
    ws_sg.append(["", "Net cost of risk", -410, -390, -380])
    ws_sg.append(["", "Group net income", 1370, 1120, 1250])

    ws_trim = wb_sg.create_sheet("P&L trim")
    ws_trim.append(["", "Quarterly P&L (EUR m)"])
    ws_trim.append(["", "", "3°Q 2026", "2°Q 2025 restated"])
    ws_trim.append(["", "Net interest", 2100, 1950])
    ws_trim.append(["", "Net fees", 1450, 1380])

    ws_div = wb_sg.create_sheet("French Retail")
    ws_div.append(["", "Division (EUR m)", "3°Q 2026"])
    ws_div.append(["", "Net banking income", 999])

    sg_bytes = _wb_bytes(wb_sg)
    tmpl_sg, map_sg = infer_default_databook_mapping(sg_bytes)
    assert tmpl_sg == "bank"
    assert "GROUPE - EN" in map_sg["sheets"]
    assert "P&L trim" in map_sg["sheets"]
    assert "French Retail" not in map_sg["sheets"]

    obs_sg = extract_databook_observations(
        sg_bytes,
        source_key="synth-sg",
        mapping=map_sg,
        document_id="doc-sg-q3",
        filed_date="2026-10-31",
    )
    sg_lookup = {
        (o["metric_key"], o["fiscal_year"], o["fiscal_period"], o["duration"]): o["value"]
        for o in obs_sg
    }
    assert sg_lookup[("operating_income", 2026, "Q3", "3M")] == 6_850_000_000.0
    assert sg_lookup[("operating_income", 2025, "Q2", "3M")] == 6_400_000_000.0
    assert sg_lookup[("net_income", 2026, "Q3", "3M")] == 1_370_000_000.0
    assert sg_lookup[("net_interest_income", 2026, "Q3", "3M")] == 2_100_000_000.0
    assert sg_lookup[("net_fee_income", 2025, "Q2", "3M")] == 1_380_000_000.0

    # Workbook B: UniCredit / MPS-style Income Statement with 9M26 + 1Q..3Q + Italy division skipped
    wb_ucg = openpyxl.Workbook()
    ws_is = wb_ucg.active
    assert ws_is is not None
    ws_is.title = "Income Statement"
    ws_is.append(["", "Consolidated Income Statement (€m)"])
    ws_is.append(["", "", "1Q26", "2Q26", "3Q26", "9M26"])
    ws_is.append(["", "NII", 3500, 3550, 3600, 10650])
    ws_is.append(["", "Fees", 2100, 2150, 2200, 6450])
    ws_is.append(["", "Loan loss provisions (LLPs)", -100, -110, -120, -330])
    ws_is.append(["", "Profit (loss) before tax", 3600, 3700, 3800, 11100])
    ws_is.append(["", "Stated Net Profit*", 2500, 2600, 2700, 7800])

    ws_it = wb_ucg.create_sheet("Italy")
    ws_it.append(["", "Italy Division (€m)", "3Q26", "9M26"])
    ws_it.append(["", "NII", 1200, 3600])
    ws_it.append(["", "Net Profit***", 900, 2700])

    ucg_bytes = _wb_bytes(wb_ucg)
    tmpl_ucg, map_ucg = infer_default_databook_mapping(ucg_bytes)
    assert tmpl_ucg == "bank"
    assert "Income Statement" in map_ucg["sheets"]
    assert "Italy" not in map_ucg["sheets"]

    obs_ucg = extract_databook_observations(
        ucg_bytes,
        source_key="synth-ucg",
        mapping=map_ucg,
        document_id="doc-ucg-q3",
        filed_date="2026-10-25",
    )
    ucg_lookup = {
        (o["metric_key"], o["fiscal_year"], o["fiscal_period"], o["duration"]): o["value"]
        for o in obs_ucg
    }
    assert ucg_lookup[("net_interest_income", 2026, "Q1", "3M")] == 3_500_000_000.0
    assert ucg_lookup[("net_interest_income", 2026, "Q3", "3M")] == 3_600_000_000.0
    assert ucg_lookup[("net_interest_income", 2026, "Q3", "9M")] == 10_650_000_000.0
    assert ucg_lookup[("net_income", 2026, "Q3", "9M")] == 7_800_000_000.0
    assert ucg_lookup[("pretax_income", 2026, "Q3", "9M")] == 11_100_000_000.0


def test_nbg_horizontal_group_block_scoping() -> None:
    """NBG PL Breakdown: side-by-side Group | Domestic | International blocks keep Group only."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "PL Breakdown"
    ws.append(["NBG PL Breakdown (EUR m)"])
    ws.append(["", "Group", None, None, "Domestic", None, None, "International", None, None])
    ws.append(
        [
            "",
            "Q1 2026",
            "Q2 2026",
            "Q3 2026",
            "Q1 2026",
            "Q2 2026",
            "Q3 2026",
            "Q1 2026",
            "Q2 2026",
            "Q3 2026",
        ]
    )
    ws.append(["Net interest income", 580, 590, 600, 520, 530, 540, 60, 60, 60])
    ws.append(["Pre-provision operating profit", 420, 430, 440, 380, 390, 400, 40, 40, 40])
    ws.append(["Net Profit***", 310, 320, 330, 280, 290, 300, 30, 30, 30])

    xlsx_bytes = _wb_bytes(wb)
    tmpl, mapping = infer_default_databook_mapping(xlsx_bytes)
    assert tmpl == "bank"
    assert "PL Breakdown" in mapping["sheets"]

    obs = extract_databook_observations(
        xlsx_bytes,
        source_key="synth-nbg",
        mapping=mapping,
        document_id="doc-nbg-q3",
        filed_date="2026-11-05",
    )
    nii = [o for o in obs if o["metric_key"] == "net_interest_income"]
    assert len(nii) == 3
    nii_by_q = {o["fiscal_period"]: o["value"] for o in nii}
    assert nii_by_q == {
        "Q1": 580_000_000.0,
        "Q2": 590_000_000.0,
        "Q3": 600_000_000.0,
    }
    np_by_q = {o["fiscal_period"]: o["value"] for o in obs if o["metric_key"] == "net_income"}
    assert np_by_q == {
        "Q1": 310_000_000.0,
        "Q2": 320_000_000.0,
        "Q3": 330_000_000.0,
    }


def test_store_replace_financial_observations_purges_ghost_periods(tmp_path: Path) -> None:
    """replace_financial_observations atomically deletes stale ghost FY2026 rows for that doc."""
    store = FilingsStore(tmp_path / "filings.sqlite3")
    try:
        store.upsert_company(
            CompanyTarget(
                source_key="synth-bank",
                ticker="SBNK",
                name="Synthetic Bank",
                fy_end_month=12,
            )
        )
        ghost_obs = [
            {
                "source_key": "synth-bank",
                "statement": "pnl",
                "metric_key": "net_interest_income",
                "label": "Net Interest Income",
                "fiscal_year": 2026,
                "fiscal_period": "FY",
                "period_end": "2026-12-31",
                "duration": "12M",
                "basis": "reported",
                "value": 9_999_000_000.0,
                "currency": "EUR",
                "document_id": "doc-db-1",
                "tier": 2,
                "source_method": "databook_xlsx",
                "filed_date": "2026-10-28",
            },
            # Unrelated source_method on same company must be preserved
            {
                "source_key": "synth-bank",
                "statement": "pnl",
                "metric_key": "net_interest_income",
                "label": "Net Interest Income",
                "fiscal_year": 2025,
                "fiscal_period": "FY",
                "period_end": "2025-12-31",
                "duration": "12M",
                "basis": "reported",
                "value": 1_500_000_000.0,
                "currency": "EUR",
                "document_id": "doc-esef-1",
                "tier": 1,
                "source_method": "esef_xbrl",
                "filed_date": "2026-03-15",
            },
        ]
        store.upsert_financial_observations(ghost_obs)

        clean_obs = [
            {
                "source_key": "synth-bank",
                "statement": "pnl",
                "metric_key": "net_interest_income",
                "label": "Net Interest Income",
                "fiscal_year": 2026,
                "fiscal_period": "Q3",
                "period_end": "2026-09-30",
                "duration": "3M",
                "basis": "reported",
                "value": 410_000_000.0,
                "currency": "EUR",
                "document_id": "doc-db-1",
                "tier": 2,
                "source_method": "databook_xlsx",
                "filed_date": "2026-10-28",
            }
        ]
        written = store.replace_financial_observations(
            "synth-bank",
            document_id="doc-db-1",
            source_method="databook_xlsx",
            observations=clean_obs,
        )
        assert written == 1

        remaining = store.list_financial_observations("synth-bank")
        keys = {
            (o["document_id"], o["source_method"], o["fiscal_year"], o["fiscal_period"])
            for o in remaining
        }
        assert ("doc-db-1", "databook_xlsx", 2026, "FY") not in keys
        assert ("doc-db-1", "databook_xlsx", 2026, "Q3") in keys
        assert ("doc-esef-1", "esef_xbrl", 2025, "FY") in keys
    finally:
        store.close()
