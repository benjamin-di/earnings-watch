"""Tests for Slice 2: Bank LTM, Top-Down Databook BS Trees & Quarterly Equity Bridge."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Font

from filings_library.cas import ContentAddressedStore
from filings_library.databook_statements import (
    DATABOOK_TREE_EXTRACTOR_VERSION,
    extract_databook_balance_sheet_tree,
    sync_databook_statement_trees_for_company,
)
from filings_library.financials import (
    build_financial_statements,
    compute_ltm_snapshot,
    extract_bank_equity_bridge_from_bs_tree,
    select_winning_observations,
)
from filings_library.models import (
    CompanyTarget,
    DocumentRecord,
    FormFamily,
    SourceAdapter,
)
from filings_library.service import FilingsService, StaticScopeResolver
from filings_library.statement_stitcher import stitch_as_reported_statement
from filings_library.store import FilingsStore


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
    source_key: str = "synth-bank",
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
        "source_method": "databook_xlsx",
        "verification_status": "verified",
        "filed_date": filed_date,
    }


def _build_bawag_style_bs_xlsx() -> bytes:
    """Reproduce BAWAG BG T04 structure: bottom-up Total assets, repeated header block,
    top-down Total liabilities & Total equity, and raw Excel indent=2 / indent=4."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Balance Sheet"

    # Row 1: Period header (FY2025 + 2026 Q1/Q2/Q3)
    ws.append(["Balance Sheet (in €m)", "Dec-25", "Mar-26", "Jun-26", "Sep-26"])

    # Assets section (bottom-up Total assets)
    ws.append(["Assets", None, None, None, None])
    ws.append(["Cash reserves", 5000.0, 5200.0, 5400.0, 5600.0])
    ws.append(["Loans and advances", 44000.0, 44800.0, 45600.0, 46400.0])
    ws.append(["Intangible assets", 1000.0, 1000.0, 1000.0, 1000.0])
    ws.append(["Total assets", 50000.0, 51000.0, 52000.0, 53000.0])
    ws.cell(row=ws.max_row, column=1).font = Font(bold=True)

    # Repeated header block before Liabilities & Equity
    ws.append(["Total liabilities and equity", None, None, None, None])
    ws.append(["", "Dec", "Mar", "Jun", "Sep"])

    # Top-down Total liabilities with indent=2 children and indent=4 grandchildren
    ws.append(["Total liabilities", 45000.0, 45800.0, 46600.0, 47400.0])
    ws.cell(row=ws.max_row, column=1).font = Font(bold=True)

    ws.append(["Deposits from customers", 35000.0, 35500.0, 36000.0, 36500.0])
    ws.cell(row=ws.max_row, column=1).alignment = Alignment(indent=2)

    ws.append(["Debt securities issued", 10000.0, 10300.0, 10600.0, 10900.0])
    ws.cell(row=ws.max_row, column=1).alignment = Alignment(indent=2)

    ws.append(["Senior bonds", 6000.0, 6200.0, 6400.0, 6600.0])
    ws.cell(row=ws.max_row, column=1).alignment = Alignment(indent=4)

    ws.append(["Covered bonds", 4000.0, 4100.0, 4200.0, 4300.0])
    ws.cell(row=ws.max_row, column=1).alignment = Alignment(indent=4)

    # Top-down Total equity above Shareholders' equity + AT1 capital + Non-controlling interests
    ws.append(["Total equity", 5000.0, 5200.0, 5400.0, 5600.0])
    ws.cell(row=ws.max_row, column=1).font = Font(bold=True)

    ws.append(["Shareholders' equity", 4400.0, 4580.0, 4760.0, 4940.0])
    ws.cell(row=ws.max_row, column=1).alignment = Alignment(indent=2)

    ws.append(["AT1 capital", 500.0, 500.0, 500.0, 500.0])
    ws.cell(row=ws.max_row, column=1).alignment = Alignment(indent=2)

    ws.append(["Non-controlling interests", 100.0, 120.0, 140.0, 160.0])
    ws.cell(row=ws.max_row, column=1).alignment = Alignment(indent=2)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_bank_ltm_reported_9m_and_ratios() -> None:
    """1. Bank LTM with NO `revenue` key (only operating_income, NII, net_income) and reported 9M YTD."""
    obs = [
        # FY2025 (12M)
        _obs("operating_income", 2025, "FY", "12M", 1_600_000_000, "2025-12-31"),
        _obs("net_interest_income", 2025, "FY", "12M", 1_200_000_000, "2025-12-31"),
        _obs("net_income", 2025, "FY", "12M", 700_000_000, "2025-12-31"),
        # 2025 9M YTD
        _obs("operating_income", 2025, "Q3", "9M", 1_180_000_000, "2025-09-30"),
        _obs("net_interest_income", 2025, "Q3", "9M", 880_000_000, "2025-09-30"),
        _obs("net_income", 2025, "Q3", "9M", 510_000_000, "2025-09-30"),
        # 2026 9M YTD
        _obs("operating_income", 2026, "Q3", "9M", 1_300_000_000, "2026-09-30"),
        _obs("net_interest_income", 2026, "Q3", "9M", 970_000_000, "2026-09-30"),
        _obs("net_income", 2026, "Q3", "9M", 610_000_000, "2026-09-30"),
    ]
    bridge = {
        "FY2025": {
            "period_end": "2025-12-31",
            "currency": "EUR",
            "total_equity": 5_000_000_000.0,
            "nci": 100_000_000.0,
            "at1_equity": 500_000_000.0,
            "book_value": 4_400_000_000.0,
            "intangibles": 1_000_000_000.0,
            "tangible_book_value": 3_400_000_000.0,
        },
        "2026-Q3": {
            "period_end": "2026-09-30",
            "currency": "EUR",
            "total_equity": 5_600_000_000.0,
            "nci": 160_000_000.0,
            "at1_equity": 500_000_000.0,
            "book_value": 4_940_000_000.0,
            "intangibles": 1_000_000_000.0,
            "tangible_book_value": 3_940_000_000.0,
        },
    }

    winners = select_winning_observations(obs)
    ltm_metrics, ltm_meta = compute_ltm_snapshot(winners)
    assert ltm_meta is not None
    assert ltm_meta["as_of_period"] == "2026-Q3"
    assert ltm_meta["ytd_duration"] == "9M"
    assert ltm_meta["base_fy"] == "FY2025"
    # FY2025 (700M) + 9M26 (610M) - 9M25 (510M) = 800M
    assert ltm_metrics["net_income"]["val"] == 800_000_000.0
    assert ltm_metrics["operating_income"]["val"] == 1_720_000_000.0
    assert ltm_metrics["net_interest_income"]["val"] == 1_290_000_000.0

    built = build_financial_statements(
        obs, periodicity="combined", template="bank", bank_bs_bridge=bridge
    )
    assert built["ltm_meta"] is not None
    assert built["ltm_meta"]["as_of_period"] == "2026-Q3"
    assert "LTM" in built["ratios_periods"]

    ratios_by_key = {r["key"]: r for r in built["ratios"]}
    assert ratios_by_key["book_value"]["values"]["LTM"]["val"] == 4_940_000_000.0
    assert ratios_by_key["tangible_book_value"]["values"]["LTM"]["val"] == 3_940_000_000.0
    # Average-balance RoE = 800M / avg(4400M, 4940M) = 800 / 4670 = 17.13%
    assert ratios_by_key["roe_pct"]["values"]["LTM"]["val"] == round(800 / 4670 * 100, 2)
    # Average-balance RoTBV = 800M / avg(3400M, 3940M) = 800 / 3670 = 21.80%
    assert ratios_by_key["rotbv_pct"]["values"]["LTM"]["val"] == round(800 / 3670 * 100, 2)
    assert built["valuation_inputs"]["net_income"] == 800_000_000.0
    assert built["valuation_inputs"]["net_income_period"] == "LTM"


def test_bank_ltm_synthesizes_ytd_from_standalone_quarters() -> None:
    """2. Bank LTM with standalone 3M quarters ONLY (no reported 6M/9M) synthesizes 9M YTD."""
    obs = [
        # FY2025 (12M)
        _obs("net_interest_income", 2025, "FY", "12M", 1_200_000_000, "2025-12-31"),
        _obs("net_income", 2025, "FY", "12M", 700_000_000, "2025-12-31"),
        # 2025 Q1..Q4 standalone 3M
        _obs("net_interest_income", 2025, "Q1", "3M", 290_000_000, "2025-03-31"),
        _obs("net_interest_income", 2025, "Q2", "3M", 300_000_000, "2025-06-30"),
        _obs("net_interest_income", 2025, "Q3", "3M", 310_000_000, "2025-09-30"),
        _obs("net_interest_income", 2025, "Q4", "3M", 300_000_000, "2025-12-31"),
        _obs("net_income", 2025, "Q1", "3M", 160_000_000, "2025-03-31"),
        _obs("net_income", 2025, "Q2", "3M", 170_000_000, "2025-06-30"),
        _obs("net_income", 2025, "Q3", "3M", 180_000_000, "2025-09-30"),
        _obs("net_income", 2025, "Q4", "3M", 190_000_000, "2025-12-31"),
        # 2026 Q1..Q3 standalone 3M (NO 9M rows)
        _obs("net_interest_income", 2026, "Q1", "3M", 320_000_000, "2026-03-31"),
        _obs("net_interest_income", 2026, "Q2", "3M", 330_000_000, "2026-06-30"),
        _obs("net_interest_income", 2026, "Q3", "3M", 340_000_000, "2026-09-30"),
        _obs("net_income", 2026, "Q1", "3M", 195_000_000, "2026-03-31"),
        _obs("net_income", 2026, "Q2", "3M", 205_000_000, "2026-06-30"),
        _obs("net_income", 2026, "Q3", "3M", 210_000_000, "2026-09-30"),
    ]

    winners = select_winning_observations(obs)
    ltm_metrics, ltm_meta = compute_ltm_snapshot(winners)
    assert ltm_meta is not None
    assert ltm_meta["as_of_period"] == "2026-Q3"
    assert ltm_meta["ytd_duration"] == "9M"
    # Net income: 700 + (195+205+210) - (160+170+180) = 700 + 610 - 510 = 800M
    assert ltm_metrics["net_income"]["val"] == 800_000_000.0
    # NII: 1200 + (320+330+340) - (290+300+310) = 1200 + 990 - 900 = 1290M
    assert ltm_metrics["net_interest_income"]["val"] == 1_290_000_000.0

    # Reported YTD must NEVER be overwritten by synthesized standalone sum
    obs_with_reported_9m = [
        *obs,
        _obs("net_income", 2026, "Q3", "9M", 615_000_000, "2026-09-30"),
    ]
    ltm_reported, _ = compute_ltm_snapshot(select_winning_observations(obs_with_reported_9m))
    # Uses reported 615M rather than 195+205+210=610M -> 700 + 615 - 510 = 805M
    assert ltm_reported["net_income"]["val"] == 805_000_000.0


def test_databook_bs_tree_bawag_top_down_and_indent_normalization() -> None:
    """3. BAWAG BG T04 structure: bottom-up Total assets, top-down Total liabilities/equity, indent=2/4."""
    xlsx_bytes = _build_bawag_style_bs_xlsx()
    tree = extract_databook_balance_sheet_tree(
        xlsx_bytes,
        document_id="doc-bawag-db",
        source_key="synth-bawag",
        filing_date="2026-10-28",
        fy_end_month=12,
    )
    assert tree is not None
    assert tree["extractor_version"] == DATABOOK_TREE_EXTRACTOR_VERSION
    assert DATABOOK_TREE_EXTRACTOR_VERSION == "databook-stmts-3"

    bs = tree["statements"]["bs"]
    rows_by_label = {r["label"]: r for r in bs["rows"]}
    # Repeated period header row ("Mar/Jun/Sep/Dec") must not appear as a data row
    assert "" not in rows_by_label
    assert "Dec" not in rows_by_label

    # Normalized indent=2 -> depth=2, indent=4 -> depth=3
    assert rows_by_label["Total liabilities"]["depth"] == 1
    assert rows_by_label["Deposits from customers"]["depth"] == 2
    assert rows_by_label["Debt securities issued"]["depth"] == 2
    assert rows_by_label["Senior bonds"]["depth"] == 3
    assert rows_by_label["Covered bonds"]["depth"] == 3
    assert rows_by_label["Total equity"]["depth"] == 1
    assert rows_by_label["Shareholders' equity"]["depth"] == 2
    assert rows_by_label["AT1 capital"]["depth"] == 2
    assert rows_by_label["Non-controlling interests"]["depth"] == 2

    # Verified calculation edges for bottom-up Total assets, top-down Total liabilities,
    # depth-2 category Debt securities issued, and top-down Total equity
    calc_by_parent = {
        c["parent"]: {ch["concept"] for ch in c["children"]} for c in bs["calculations"]
    }
    assert rows_by_label["Total assets"]["concept"] in calc_by_parent
    assert rows_by_label["Total liabilities"]["concept"] in calc_by_parent
    assert rows_by_label["Debt securities issued"]["concept"] in calc_by_parent
    assert rows_by_label["Total equity"]["concept"] in calc_by_parent
    assert calc_by_parent[rows_by_label["Total equity"]["concept"]] == {
        rows_by_label["Shareholders' equity"]["concept"],
        rows_by_label["AT1 capital"]["concept"],
        rows_by_label["Non-controlling interests"]["concept"],
    }

    # Stitch quarterly BS and verify equity bridge extraction
    bs_quarterly = stitch_as_reported_statement(
        [tree],
        statement="bs",
        periodicity="quarterly",
        fy_end_month=12,
        period_scheme="calendar-q",
        max_periods=8,
    )
    bridge = extract_bank_equity_bridge_from_bs_tree(bs_quarterly)
    assert "2026-Q3" in bridge
    q3 = bridge["2026-Q3"]
    assert q3["total_equity"] == 5_600_000_000.0
    assert q3["at1_equity"] == 500_000_000.0
    assert q3["nci"] == 160_000_000.0
    assert q3["book_value"] == 4_940_000_000.0
    assert q3["intangibles"] == 1_000_000_000.0
    assert q3["tangible_book_value"] == 3_940_000_000.0


def test_service_statements_combined_bank_interim_bridge_and_ltm_ratios(tmp_path: Path) -> None:
    """4. End-to-end FilingsService.statements(..., periodicity='combined') with SQLite + CAS."""
    store = FilingsStore(tmp_path / "filings.sqlite")
    cas = ContentAddressedStore(tmp_path / "cas")
    try:
        company = CompanyTarget(
            source_key="synth-bawag",
            ticker="SBWG",
            name="Synthetic BAWAG Bank",
            fy_end_month=12,
        )
        store.upsert_company(company)

        xlsx_bytes = _build_bawag_style_bs_xlsx()
        xlsx_sha = cas.put_bytes(xlsx_bytes)
        store.upsert_document(
            DocumentRecord(
                document_id="doc-bawag-q3-db",
                source_key="synth-bawag",
                adapter=SourceAdapter.EARNINGS_WATCH,
                external_id="databook-2026-q3",
                form_type="Databook",
                form_family=FormFamily.DATABOOK,
                title="Q3 2026 Investor Databook",
                filing_date="2026-10-28",
                period_end="2026-09-30",
                source_url="https://example.com/bawag_q3_2026.xlsx",
                source_sha256=xlsx_sha,
                source_mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                source_bytes=len(xlsx_bytes),
            )
        )
        synced = sync_databook_statement_trees_for_company(company, store, cas)
        assert synced == 1

        # Store standalone quarterly + FY bank P&L observations (no `revenue`, no 9M rows)
        pnl_obs = [
            _obs(
                "net_interest_income",
                2025,
                "FY",
                "12M",
                1_200_000_000,
                "2025-12-31",
                source_key="synth-bawag",
            ),
            _obs(
                "net_income", 2025, "FY", "12M", 700_000_000, "2025-12-31", source_key="synth-bawag"
            ),
            _obs(
                "net_income", 2025, "Q1", "3M", 160_000_000, "2025-03-31", source_key="synth-bawag"
            ),
            _obs(
                "net_income", 2025, "Q2", "3M", 170_000_000, "2025-06-30", source_key="synth-bawag"
            ),
            _obs(
                "net_income", 2025, "Q3", "3M", 180_000_000, "2025-09-30", source_key="synth-bawag"
            ),
            _obs(
                "net_income", 2025, "Q4", "3M", 190_000_000, "2025-12-31", source_key="synth-bawag"
            ),
            _obs(
                "net_income", 2026, "Q1", "3M", 195_000_000, "2026-03-31", source_key="synth-bawag"
            ),
            _obs(
                "net_income", 2026, "Q2", "3M", 205_000_000, "2026-06-30", source_key="synth-bawag"
            ),
            _obs(
                "net_income", 2026, "Q3", "3M", 210_000_000, "2026-09-30", source_key="synth-bawag"
            ),
        ]
        store.upsert_financial_observations(pnl_obs)

        service = FilingsService(store, cas, StaticScopeResolver({"alice": ["synth-bawag"]}))
        payload = asyncio.run(service.statements("alice", "synth-bawag", periodicity="combined"))

        assert payload["template"] == "bank"
        assert payload["ltm_meta"] is not None
        assert payload["ltm_meta"]["as_of_period"] == "2026-Q3"
        assert payload["ltm_meta"]["ytd_duration"] == "9M"

        ratios_by_key = {r["key"]: r for r in payload["ratios"]}
        # Annual + quarterly interim bridge columns populated
        for pkey, expected_bv, expected_tbv in (
            ("FY2025", 4_400_000_000.0, 3_400_000_000.0),
            ("2026-Q1", 4_580_000_000.0, 3_580_000_000.0),
            ("2026-Q2", 4_760_000_000.0, 3_760_000_000.0),
            ("2026-Q3", 4_940_000_000.0, 3_940_000_000.0),
        ):
            assert ratios_by_key["book_value"]["values"][pkey]["val"] == expected_bv
            assert ratios_by_key["tangible_book_value"]["values"][pkey]["val"] == expected_tbv
            assert ratios_by_key["at1_equity"]["values"][pkey]["val"] == 500_000_000.0

        # LTM RoE & RoTBV on average FY2025 / 2026-Q3 balances (4670M / 3670M)
        assert ratios_by_key["book_value"]["values"]["LTM"]["val"] == 4_940_000_000.0
        assert ratios_by_key["tangible_book_value"]["values"]["LTM"]["val"] == 3_940_000_000.0
        assert ratios_by_key["roe_pct"]["values"]["LTM"]["val"] == round(800 / 4670 * 100, 2)
        assert ratios_by_key["rotbv_pct"]["values"]["LTM"]["val"] == round(800 / 3670 * 100, 2)
        assert payload["valuation_inputs"]["bs_period"] == "2026-Q3"
        assert payload["valuation_inputs"]["net_income_period"] == "LTM"
    finally:
        store.close()
