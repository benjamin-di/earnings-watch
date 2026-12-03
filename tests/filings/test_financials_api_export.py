"""Slice 5 tests: `/api/companies/{source_key}/facts`, `.xlsx` 3-tab export, and auth boundaries."""

from __future__ import annotations

import io
from pathlib import Path

import openpyxl
from starlette.applications import Starlette
from starlette.testclient import TestClient

from filings_library.cas import ContentAddressedStore
from filings_library.models import CompanyTarget
from filings_library.service import FilingsService, StaticScopeResolver
from filings_library.store import FilingsStore
from filings_library.web_api import build_web_routes


def _build_test_client(tmp_path: Path) -> tuple[TestClient, FilingsStore]:
    store = FilingsStore(tmp_path / "filings.sqlite")
    cas = ContentAddressedStore(tmp_path / "cas")
    store.upsert_company(
        CompanyTarget(
            source_key="synth-bank", ticker="SBNK", name="Synthetic Bank", fy_end_month=12
        )
    )
    store.upsert_company(
        CompanyTarget(source_key="secret-co", ticker="SEC", name="Unauthorized Co", fy_end_month=12)
    )
    store.upsert_financial_observations(
        [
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
                "value": 12_000_000_000,
                "currency": "EUR",
                "scale": 1,
                "decimals": -6,
                "document_id": "",
                "locator": "esef:fxo-1",
                "tier": 1,
                "source_method": "esef_json",
                "concept": "ifrs-full:NetInterestIncome",
                "verification_status": "verified",
                "filed_date": "2026-03-10",
            },
            {
                "source_key": "synth-bank",
                "statement": "pnl",
                "metric_key": "net_interest_income",
                "label": "Net Interest Income",
                "fiscal_year": 2026,
                "fiscal_period": "Q1",
                "period_end": "2026-03-31",
                "duration": "3M",
                "basis": "reported",
                "value": 3_100_000_000,
                "currency": "EUR",
                "scale": 1,
                "decimals": -6,
                "document_id": "",
                "locator": "section:sheet-income",
                "tier": 2,
                "source_method": "databook_xlsx",
                "concept": "databook:Income:net interest income",
                "verification_status": "verified",
                "filed_date": "2026-05-05",
            },
            {
                "source_key": "synth-bank",
                "statement": "bs",
                "metric_key": "total_assets",
                "label": "Total Assets",
                "fiscal_year": 2025,
                "fiscal_period": "FY",
                "period_end": "2025-12-31",
                "duration": "instant",
                "basis": "reported",
                "value": 500_000_000_000,
                "currency": "EUR",
                "scale": 1,
                "decimals": -6,
                "document_id": "",
                "locator": "esef:fxo-1",
                "tier": 1,
                "source_method": "esef_json",
                "concept": "ifrs-full:Assets",
                "verification_status": "verified",
                "filed_date": "2026-03-10",
            },
            {
                "source_key": "synth-bank",
                "statement": "bs",
                "metric_key": "total_liabilities",
                "label": "Total Liabilities",
                "fiscal_year": 2025,
                "fiscal_period": "FY",
                "period_end": "2025-12-31",
                "duration": "instant",
                "basis": "reported",
                "value": 460_000_000_000,
                "currency": "EUR",
                "scale": 1,
                "decimals": -6,
                "document_id": "",
                "locator": "esef:fxo-1",
                "tier": 1,
                "source_method": "esef_json",
                "concept": "ifrs-full:Liabilities",
                "verification_status": "verified",
                "filed_date": "2026-03-10",
            },
            {
                "source_key": "synth-bank",
                "statement": "bs",
                "metric_key": "stockholders_equity",
                "label": "Total Equity",
                "fiscal_year": 2025,
                "fiscal_period": "FY",
                "period_end": "2025-12-31",
                "duration": "instant",
                "basis": "reported",
                "value": 40_000_000_000,
                "currency": "EUR",
                "scale": 1,
                "decimals": -6,
                "document_id": "",
                "locator": "esef:fxo-1",
                "tier": 1,
                "source_method": "esef_json",
                "concept": "ifrs-full:Equity",
                "verification_status": "verified",
                "filed_date": "2026-03-10",
            },
            {
                "source_key": "synth-bank",
                "statement": "kpi",
                "metric_key": "kpi:active_digital_users",
                "label": "Active Digital Users",
                "fiscal_year": 2026,
                "fiscal_period": "Q1",
                "period_end": "2026-03-31",
                "duration": "instant",
                "basis": "reported",
                "value": 14_500_000,
                "currency": "count",
                "scale": 1,
                "decimals": None,
                "document_id": "",
                "locator": "page:4",
                "tier": 3,
                "source_method": "llm_pdf",
                "concept": "llm:kpi:active_digital_users",
                "verification_status": "verified",
                "filed_date": "2026-05-05",
            },
        ]
    )
    service = FilingsService(store, cas, StaticScopeResolver({"alice": {"synth-bank"}}))
    routes = build_web_routes(
        service,
        web_auth_resolver=lambda req: (
            {"sub": req.headers["x-test-user"]} if "x-test-user" in req.headers else None
        ),
    )
    return TestClient(Starlette(routes=routes)), store


def test_combined_facts_api_and_three_tab_xlsx_export(tmp_path: Path) -> None:
    client, _store = _build_test_client(tmp_path)

    # Unauthenticated -> 401
    assert client.get("/api/companies/synth-bank/financials.xlsx").status_code == 401
    # Unauthorized issuer -> 404 (fail closed)
    assert (
        client.get(
            "/api/companies/secret-co/financials.xlsx", headers={"x-test-user": "alice"}
        ).status_code
        == 404
    )

    # Combined JSON endpoint returns FY + Q1, bank template, KPIs, and passing BS check
    resp = client.get(
        "/api/companies/synth-bank/facts?periodicity=combined",
        headers={"x-test-user": "alice"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["has_facts"] is True
    assert data["template"] == "bank"
    assert data["periods"] == ["FY2025", "2026-Q1"]
    assert "cf" not in data["statements"]
    assert any(r["key"] == "kpi:active_digital_users" for r in data["statements"]["kpi"])
    assert any(
        c["check_id"] == "balance_sheet_identity" and c["status"] == "pass" for c in data["checks"]
    )

    # 3-tab .xlsx download endpoint
    xresp = client.get(
        "/api/companies/synth-bank/financials.xlsx?periodicity=combined",
        headers={"x-test-user": "alice"},
    )
    assert xresp.status_code == 200
    assert "spreadsheetml" in xresp.headers["content-type"]
    wb = openpyxl.load_workbook(io.BytesIO(xresp.content))
    assert wb.sheetnames == ["Statements", "Ratios & Valuation", "Checks", "Lineage"]
    assert wb["Lineage"].max_row >= 6
    wb.close()
