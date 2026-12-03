"""Regression tests for bank Standardized ratio formatting, stale corporate mapping override,
accounting-safe cross-date CET1 display, and databook currency fallback.
"""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import openpyxl
import pytest

from filings_library.cas import ContentAddressedStore
from filings_library.databook_extract import extract_databook_observations
from filings_library.financials import (
    build_financial_statements,
    compute_bank_valuation,
)
from filings_library.models import CompanyTarget
from filings_library.service import FilingsService, StaticScopeResolver
from filings_library.store import FilingsStore

APP_JS = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "filings_library"
    / "web_static"
    / "assets"
    / "app.js"
)


def _run_node(script: str) -> str:
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc.stdout


def test_format_number_renders_ratio_as_percentage_not_raw_decimal() -> None:
    """Bug 1: Standardized table must format unit='ratio' as % (never 'ratio 0.00')."""
    script = f"""
import assert from "node:assert/strict";
globalThis.window = {{ location: {{ origin: "http://localhost", pathname: "/filings", search: "" }}, addEventListener: () => {{}} }};
globalThis.document = {{ querySelector: () => null, querySelectorAll: () => [], getElementById: () => null, addEventListener: () => {{}} }};
const app = await import({json.dumps(APP_JS.as_uri())});
assert.equal(typeof app.formatNumber, "function", "formatNumber must be exported");
assert.equal(app.formatNumber(0.0028, "ratio"), "0.28%");
assert.equal(app.formatNumber(0.142, "ratio"), "14.20%");
assert.equal(app.formatNumber(1.4443, "ratio"), "144.43%");
assert.equal(app.formatNumber(-0.0015, "ratio"), "-0.15%");
assert.equal(app.formatNumber(14.2, "%"), "14.20%");
assert.equal(app.formatNumber(49.27e9, "EUR"), "€49.27B");
"""
    _run_node(script)


def test_bank_valuation_pane_renders_dated_cet1_memo_without_cross_date_bridge() -> None:
    """Bug 3 (UI): When BS is FY2024 and CET1 is 2026-Q3, render dated memo & tile, not 'Pending'."""
    script = f"""
import assert from "node:assert/strict";
globalThis.window = {{ location: {{ origin: "http://localhost", pathname: "/filings", search: "" }}, addEventListener: () => {{}} }};
globalThis.document = {{ querySelector: () => null, querySelectorAll: () => [], getElementById: () => null, addEventListener: () => {{}} }};
const app = await import({json.dumps(APP_JS.as_uri())});
const val = {{
  template: "bank",
  currency: "EUR",
  bs_period: "FY2024",
  total_equity: 52.0e9,
  book_value: 50.0e9,
  intangibles: 3.0e9,
  tangible_book_value: 47.0e9,
  cet1_capital: null,
  net_regulatory_adjustments: null,
  cet1_ratio_pct: 14.99,
  latest_cet1_capital: 47.17e9,
  latest_cet1_period: "2026-Q3",
}};
const html = app.renderRatiosValuationPaneHtml(
  {{ template: "bank", ratios_periods: ["FY2024"], ratios: [] }},
  val
);
assert.ok(html.includes("14.99%"), "CET1 ratio tile should display 14.99%");
assert.ok(html.includes("2026-Q3"), "CET1 tile/memo should cite 2026-Q3");
assert.ok(html.includes("€47.2B"), "CET1 memo should display €47.2B");
assert.ok(!html.includes("Pending Pillar 3"), "Should not claim Pending when dated CET1 exists");
assert.ok(!html.includes("Net Regulatory Adjustments"), "Must not fabricate cross-date regulatory adjustments");
"""
    _run_node(script)


@pytest.mark.asyncio
async def test_stale_corporate_mapping_does_not_hide_bank_capital_observations(
    tmp_path: Path,
) -> None:
    """Bug 2: A stale databook_xlsx mapping with template_kind='corporate' must not override bank signals."""
    db_path = tmp_path / "filings.sqlite3"
    cas = ContentAddressedStore(tmp_path / "cas")
    store = FilingsStore(db_path)
    store.upsert_company(
        CompanyTarget(
            source_key="synth-eu-bank",
            name="Synthetic EU Bank",
            ticker="SEUB",
            fy_end_month=12,
        )
    )
    store.upsert_financial_mapping(
        "synth-eu-bank",
        "databook_xlsx",
        signature="old-sig",
        mapping={"sheets": {}},
        template_kind="corporate",
    )
    store.upsert_financial_observations(
        [
            {
                "source_key": "synth-eu-bank",
                "statement": "pnl",
                "metric_key": "net_income",
                "label": "Net Income",
                "fiscal_year": 2025,
                "fiscal_period": "FY",
                "period_end": "2025-12-31",
                "duration": "12M",
                "basis": "reported",
                "value": 7.03e9,
                "currency": "EUR",
                "tier": 1,
                "source_method": "esef_ixbrl",
                "verification_status": "verified",
            },
            {
                "source_key": "synth-eu-bank",
                "statement": "capital",
                "metric_key": "cet1_ratio",
                "label": "CET1 Ratio",
                "fiscal_year": 2025,
                "fiscal_period": "FY",
                "period_end": "2025-12-31",
                "duration": "instant",
                "basis": "reported",
                "value": 0.135,
                "currency": "ratio",
                "tier": 3,
                "source_method": "llm_pdf",
                "verification_status": "verified",
            },
            {
                "source_key": "synth-eu-bank",
                "statement": "capital",
                "metric_key": "rwa",
                "label": "RWA",
                "fiscal_year": 2025,
                "fiscal_period": "FY",
                "period_end": "2025-12-31",
                "duration": "instant",
                "basis": "reported",
                "value": 393.0e9,
                "currency": "EUR",
                "tier": 3,
                "source_method": "llm_pdf",
                "verification_status": "verified",
            },
        ]
    )

    svc = FilingsService(store, cas, StaticScopeResolver({"alice": {"synth-eu-bank"}}))
    payload = await svc.statements("alice", "synth-eu-bank", periodicity="annual")
    assert payload["template"] == "bank"
    cap_keys = {r["key"] for r in payload["rows"] if r["section"] == "capital"}
    assert {"cet1_ratio", "rwa"} <= cap_keys


def test_cross_date_cet1_never_fabricates_bridge_but_exposes_dated_memo() -> None:
    """Bug 3 (Backend): Quarterly 2026-Q3 CET1 must not be subtracted from FY2024 TBV."""
    obs = [
        {
            "statement": "pnl",
            "metric_key": "net_interest_income",
            "fiscal_year": 2024,
            "fiscal_period": "FY",
            "period_end": "2024-12-31",
            "duration": "12M",
            "basis": "reported",
            "value": 14.0e9,
            "currency": "EUR",
            "tier": 1,
        },
        {
            "statement": "capital",
            "metric_key": "cet1_capital",
            "fiscal_year": 2026,
            "fiscal_period": "Q3",
            "period_end": "2026-09-30",
            "duration": "instant",
            "basis": "reported",
            "value": 47.17e9,
            "currency": "",
            "tier": 2,
        },
        {
            "statement": "capital",
            "metric_key": "rwa",
            "fiscal_year": 2026,
            "fiscal_period": "Q3",
            "period_end": "2026-09-30",
            "duration": "instant",
            "basis": "reported",
            "value": 314.67e9,
            "currency": "",
            "tier": 2,
        },
        {
            "statement": "capital",
            "metric_key": "cet1_ratio",
            "fiscal_year": 2026,
            "fiscal_period": "Q3",
            "period_end": "2026-09-30",
            "duration": "instant",
            "basis": "reported",
            "value": 0.1499,
            "currency": "ratio",
            "tier": 2,
        },
    ]
    bridge = {
        "FY2024": {
            "currency": "EUR",
            "period_end": "2024-12-31",
            "total_equity": 52.0e9,
            "nci": 0.0,
            "at1_equity": 2.0e9,
            "book_value": 50.0e9,
            "intangibles": 3.0e9,
            "tangible_book_value": 47.0e9,
        }
    }
    stmts = build_financial_statements(
        obs, periodicity="annual", template="bank", bank_bs_bridge=bridge
    )
    vi = stmts["valuation_inputs"]
    assert vi is not None
    assert vi["cet1_capital"] is None
    assert vi["cet1_ratio_pct"] == pytest.approx(14.99, abs=0.01)
    assert vi["latest_cet1_capital"] == pytest.approx(47.17e9)
    assert vi["latest_cet1_period"] == "2026-Q3"

    val = compute_bank_valuation(vi, market_cap=120.0e9, market_currency="EUR")
    assert val is not None
    assert val["net_regulatory_adjustments"] is None
    assert val["cet1_ratio_pct"] == pytest.approx(14.99, abs=0.01)
    assert val["latest_cet1_capital"] == pytest.approx(47.17e9)
    assert val["latest_cet1_period"] == "2026-Q3"

    # Also verify blank-currency capital rows inherit dominant EUR on read (quarterly)
    q_stmts = build_financial_statements(
        obs, periodicity="quarterly", template="bank", bank_bs_bridge=bridge
    )
    cet1_row = next(r for r in q_stmts["rows"] if r["key"] == "cet1_capital")
    assert cet1_row["unit"] == "EUR"
    assert cet1_row["values"]["2026-Q3"]["unit"] == "EUR"


def test_q4_capital_bridges_to_same_year_fy_balance_sheet() -> None:
    """Bug 3b: 2025-Q4 instant capital is the same balance-sheet date as FY2025."""
    obs = [
        {
            "statement": "pnl",
            "metric_key": "net_interest_income",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "12M",
            "basis": "reported",
            "value": 15.0e9,
            "currency": "EUR",
            "tier": 1,
        },
        {
            "statement": "capital",
            "metric_key": "cet1_capital",
            "fiscal_year": 2025,
            "fiscal_period": "Q4",
            "period_end": "2025-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": 45.0e9,
            "currency": "EUR",
            "tier": 2,
        },
        {
            "statement": "capital",
            "metric_key": "cet1_ratio",
            "fiscal_year": 2025,
            "fiscal_period": "Q4",
            "period_end": "2025-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": 0.15,
            "currency": "ratio",
            "tier": 2,
        },
    ]
    bridge = {
        "FY2025": {
            "currency": "EUR",
            "period_end": "2025-12-31",
            "total_equity": 52.0e9,
            "nci": 0.0,
            "at1_equity": 0.0,
            "book_value": 52.0e9,
            "intangibles": 2.0e9,
            "tangible_book_value": 50.0e9,
        }
    }
    stmts = build_financial_statements(
        obs, periodicity="annual", template="bank", bank_bs_bridge=bridge
    )
    vi = stmts["valuation_inputs"]
    assert vi is not None
    assert vi["cet1_capital"] == pytest.approx(45.0e9)
    val = compute_bank_valuation(vi, market_cap=100.0e9, market_currency="EUR")
    assert val is not None
    assert val["net_regulatory_adjustments"] == pytest.approx(-5.0e9)


def test_databook_extract_inherits_workbook_currency_for_capital_sheet() -> None:
    """Bug 4: A capital sheet omitting 'EUR'/'€' in its top rows inherits workbook currency."""
    wb = openpyxl.Workbook()
    ws_pnl = wb.active
    ws_pnl.title = "P&L"
    ws_pnl.append(["Consolidated Income Statement (EUR millions)"])
    ws_pnl.append(["Line Item", "1Q26", "2Q26"])
    ws_pnl.append(["Net interest income", 3500, 3600])

    ws_cap = wb.create_sheet("Capital")
    ws_cap.append(["Regulatory Capital (in millions)"])  # intentionally omits EUR/€
    ws_cap.append(["Metric", "1Q26", "2Q26"])
    ws_cap.append(["CET1 capital", 44000, 45000])
    ws_cap.append(["RWA", 300000, 305000])

    buf = io.BytesIO()
    wb.save(buf)

    mapping = {
        "sheets": {
            "P&L": {
                "is_balance_sheet": False,
                "rows": {
                    "Net interest income": {
                        "statement": "pnl",
                        "metric_key": "net_interest_income",
                        "label": "Net Interest Income",
                    }
                },
            },
            "Capital": {
                "is_balance_sheet": True,
                "rows": {
                    "CET1 capital": {
                        "statement": "capital",
                        "metric_key": "cet1_capital",
                        "label": "CET1 Capital",
                    },
                    "RWA": {
                        "statement": "capital",
                        "metric_key": "rwa",
                        "label": "RWA",
                    },
                },
            },
        }
    }
    obs = extract_databook_observations(
        buf.getvalue(),
        source_key="unicredit",
        mapping=mapping,
        filed_date="2026-08-01",
    )
    cap_obs = [o for o in obs if o["statement"] == "capital"]
    assert len(cap_obs) == 4
    assert all(o["currency"] == "EUR" for o in cap_obs)
