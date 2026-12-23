"""Tests for deterministic tier-2 statement tree -> financial_observations projection."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from filings_library.cas import ContentAddressedStore
from filings_library.financials import build_financial_statements
from filings_library.models import CompanyTarget, DocumentRecord, FormFamily, SourceAdapter
from filings_library.store import FilingsStore
from filings_library.tree_projection import (
    project_statement_tree_observations,
    sync_projected_observations_for_company,
)


def _sample_hkex_ifrs_pdf_tree(
    *,
    document_id: str = "doc-hkex-fy2025",
    source_key: str = "hkex_corp",
    filing_date: str = "2026-03-25",
    include_extra_row: bool = False,
) -> dict[str, Any]:
    pnl_rows: list[dict[str, Any]] = [
        {
            "concept": "pdf:pnl:revenue",
            "label": "Revenue",
            "depth": 0,
            "is_abstract": False,
            "is_total": False,
            "parent_concept": "",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "12M",
                    "val": 100_000_000.0,
                    "unit": "RMB",
                    "locator": "page:80",
                },
                {
                    "end": "2024-12-31",
                    "duration": "12M",
                    "val": 85_000_000.0,
                    "unit": "RMB",
                    "locator": "page:80",
                },
            ],
        },
        {
            "concept": "pdf:pnl:cost_of_revenue",
            "label": "Cost of sales",
            "depth": 0,
            "is_abstract": False,
            "is_total": False,
            "parent_concept": "",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "12M",
                    "val": -60_000_000.0,
                    "unit": "RMB",
                    "locator": "page:80",
                },
                {
                    "end": "2024-12-31",
                    "duration": "12M",
                    "val": -52_000_000.0,
                    "unit": "RMB",
                    "locator": "page:80",
                },
            ],
        },
        {
            "concept": "pdf:pnl:gross_profit",
            "label": "Gross profit",
            "depth": 0,
            "is_abstract": False,
            "is_total": True,
            "parent_concept": "",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "12M",
                    "val": 40_000_000.0,
                    "unit": "RMB",
                    "locator": "page:80",
                },
                {
                    "end": "2024-12-31",
                    "duration": "12M",
                    "val": 33_000_000.0,
                    "unit": "RMB",
                    "locator": "page:80",
                },
            ],
        },
        {
            "concept": "pdf:pnl:main:research_and_development_expenses",
            "label": "Research and development expenses",
            "depth": 0,
            "is_abstract": False,
            "is_total": False,
            "parent_concept": "",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "12M",
                    "val": -8_000_000.0,
                    "unit": "RMB",
                    "locator": "page:80",
                },
            ],
        },
        {
            "concept": "pdf:pnl:operating_profit_loss",
            "label": "Operating profit",
            "depth": 0,
            "is_abstract": False,
            "is_total": True,
            "parent_concept": "",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "12M",
                    "val": 20_000_000.0,
                    "unit": "RMB",
                    "locator": "page:80",
                },
            ],
        },
        {
            "concept": "pdf:pnl:profit_loss_before_tax",
            "label": "Profit before income tax",
            "depth": 0,
            "is_abstract": False,
            "is_total": True,
            "parent_concept": "",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "12M",
                    "val": 18_000_000.0,
                    "unit": "RMB",
                    "locator": "page:80",
                },
            ],
        },
        {
            "concept": "pdf:pnl:income_tax",
            "label": "Income tax expense",
            "depth": 0,
            "is_abstract": False,
            "is_total": False,
            "parent_concept": "",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "12M",
                    "val": -3_600_000.0,
                    "unit": "RMB",
                    "locator": "page:80",
                },
            ],
        },
        {
            "concept": "pdf:pnl:net_profit_loss",
            "label": "Profit for the year",
            "depth": 0,
            "is_abstract": False,
            "is_total": True,
            "parent_concept": "",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "12M",
                    "val": 14_400_000.0,
                    "unit": "RMB",
                    "locator": "page:80",
                },
            ],
        },
    ]
    if include_extra_row:
        pnl_rows.append(
            {
                "concept": "pdf:pnl:main:finance_costs",
                "label": "Finance costs",
                "depth": 0,
                "is_abstract": False,
                "is_total": False,
                "parent_concept": "",
                "values": [
                    {
                        "end": "2025-12-31",
                        "duration": "12M",
                        "val": -2_000_000.0,
                        "unit": "RMB",
                        "locator": "page:80",
                    },
                ],
            }
        )

    bs_rows: list[dict[str, Any]] = [
        {
            "concept": "pdf:bs:current_assets:header",
            "label": "Current assets",
            "depth": 0,
            "is_abstract": True,
            "is_total": False,
            "parent_concept": "",
            "values": [],
        },
        {
            "concept": "pdf:bs:current_assets:cash_and_cash_equivalents",
            "label": "Cash and cash equivalents",
            "depth": 1,
            "is_abstract": False,
            "is_total": False,
            "parent_concept": "pdf:bs:current_assets:header",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "instant",
                    "val": 25_000_000.0,
                    "unit": "RMB",
                    "locator": "page:82",
                },
            ],
        },
        {
            "concept": "pdf:bs:current_assets:restricted_cash",
            "label": "Restricted cash",
            "depth": 1,
            "is_abstract": False,
            "is_total": False,
            "parent_concept": "pdf:bs:current_assets:header",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "instant",
                    "val": 4_000_000.0,
                    "unit": "RMB",
                    "locator": "page:82",
                },
            ],
        },
        {
            "concept": "pdf:bs:current_assets:time_deposits",
            "label": "Short-term time deposits",
            "depth": 1,
            "is_abstract": False,
            "is_total": False,
            "parent_concept": "pdf:bs:current_assets:header",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "instant",
                    "val": 5_000_000.0,
                    "unit": "RMB",
                    "locator": "page:82",
                },
            ],
        },
        {
            "concept": "pdf:bs:total_assets",
            "label": "Total assets",
            "depth": 0,
            "is_abstract": False,
            "is_total": True,
            "parent_concept": "",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "instant",
                    "val": 180_000_000.0,
                    "unit": "RMB",
                    "locator": "page:82",
                },
            ],
        },
        {
            "concept": "pdf:bs:current_liabilities:header",
            "label": "Current liabilities",
            "depth": 0,
            "is_abstract": True,
            "is_total": False,
            "parent_concept": "",
            "values": [],
        },
        {
            "concept": "pdf:bs:current_liabilities:bank_borrowings",
            "label": "Bank borrowings",
            "depth": 1,
            "is_abstract": False,
            "is_total": False,
            "parent_concept": "pdf:bs:current_liabilities:header",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "instant",
                    "val": 12_000_000.0,
                    "unit": "RMB",
                    "locator": "page:83",
                },
            ],
        },
        {
            "concept": "pdf:bs:current_liabilities:lease_liabilities",
            "label": "Lease liabilities",
            "depth": 1,
            "is_abstract": False,
            "is_total": False,
            "parent_concept": "pdf:bs:current_liabilities:header",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "instant",
                    "val": 3_000_000.0,
                    "unit": "RMB",
                    "locator": "page:83",
                },
            ],
        },
        {
            "concept": "pdf:bs:non_current_liabilities:header",
            "label": "Non-current liabilities",
            "depth": 0,
            "is_abstract": True,
            "is_total": False,
            "parent_concept": "",
            "values": [],
        },
        {
            "concept": "pdf:bs:non_current_liabilities:bank_borrowings",
            "label": "Bank borrowings",
            "depth": 1,
            "is_abstract": False,
            "is_total": False,
            "parent_concept": "pdf:bs:non_current_liabilities:header",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "instant",
                    "val": 30_000_000.0,
                    "unit": "RMB",
                    "locator": "page:83",
                },
            ],
        },
        {
            "concept": "pdf:bs:non_current_liabilities:senior_notes",
            "label": "Senior notes",
            "depth": 1,
            "is_abstract": False,
            "is_total": False,
            "parent_concept": "pdf:bs:non_current_liabilities:header",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "instant",
                    "val": 10_000_000.0,
                    "unit": "RMB",
                    "locator": "page:83",
                },
            ],
        },
        {
            "concept": "pdf:bs:total_liabilities",
            "label": "Total liabilities",
            "depth": 0,
            "is_abstract": False,
            "is_total": True,
            "parent_concept": "",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "instant",
                    "val": 80_000_000.0,
                    "unit": "RMB",
                    "locator": "page:83",
                },
            ],
        },
        {
            "concept": "pdf:bs:total_equity",
            "label": "Total equity",
            "depth": 0,
            "is_abstract": False,
            "is_total": True,
            "parent_concept": "",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "instant",
                    "val": 100_000_000.0,
                    "unit": "RMB",
                    "locator": "page:83",
                },
            ],
        },
    ]

    cf_rows: list[dict[str, Any]] = [
        {
            "concept": "pdf:cf:operating_cash_flow",
            "label": "Net cash generated from operating activities",
            "depth": 0,
            "is_abstract": False,
            "is_total": True,
            "parent_concept": "",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "12M",
                    "val": 22_000_000.0,
                    "unit": "RMB",
                    "locator": "page:85",
                },
            ],
        },
        {
            "concept": "pdf:cf:investing:purchase_of_property_plant_and_equipment",
            "label": "Purchase of property, plant and equipment",
            "depth": 1,
            "is_abstract": False,
            "is_total": False,
            "parent_concept": "pdf:cf:investing:header",
            "values": [
                {
                    "end": "2025-12-31",
                    "duration": "12M",
                    "val": -7_000_000.0,
                    "unit": "RMB",
                    "locator": "page:85",
                },
            ],
        },
    ]

    return {
        "schema_version": 1,
        "source_method": "pdf_layout",
        "extractor_version": "pdf-layout-3",
        "document_id": document_id,
        "source_key": source_key,
        "accession": f"pdf:{document_id}",
        "form_type": "Annual Report",
        "form_family": "annual_report",
        "filing_date": filing_date,
        "period_end": "2025-12-31",
        "statements": {
            "pnl": {"title": "Consolidated Income Statement", "unit": "RMB", "rows": pnl_rows},
            "bs": {"title": "Consolidated Balance Sheet", "unit": "RMB", "rows": bs_rows},
            "cf": {"title": "Consolidated Statement of Cash Flows", "unit": "RMB", "rows": cf_rows},
        },
    }


def _seed_doc(store: FilingsStore, company: CompanyTarget, doc_id: str) -> None:
    store.upsert_document(
        DocumentRecord(
            document_id=doc_id,
            source_key=company.source_key,
            adapter=SourceAdapter.HKEXNEWS,
            external_id=doc_id,
            form_type="Annual Report",
            form_family=FormFamily.ANNUAL_REPORT,
            title="Annual Report 2025",
            filing_date="2026-03-25",
            period_end="2025-12-31",
            language="en",
            source_url=f"https://example.invalid/listedco/{doc_id}.pdf",
            source_sha256="a" * 64,
            source_mime="application/pdf",
            source_bytes=1024,
        )
    )


def test_project_ifrs_hkex_pdf_tree_rmb_tax_sign_and_debt_sum() -> None:
    tree = _sample_hkex_ifrs_pdf_tree()
    obs = project_statement_tree_observations(tree, fy_end_month=12, period_scheme="half-year")
    assert obs

    by_key = {
        (o["statement"], o["metric_key"], o["fiscal_year"], o["fiscal_period"]): o for o in obs
    }

    # Currency RMB normalized to CNY, tier=2, source_method="pdf_tree", verification_status="unverified"
    rev_2025 = by_key[("pnl", "revenue", 2025, "FY")]
    assert rev_2025["value"] == 100_000_000.0
    assert rev_2025["currency"] == "CNY"
    assert rev_2025["tier"] == 2
    assert rev_2025["source_method"] == "pdf_tree"
    assert rev_2025["verification_status"] == "unverified"

    # Negative IFRS tax expense normalized to positive (matching ROIC eff_tax = tax / pretax)
    tax_2025 = by_key[("pnl", "income_tax", 2025, "FY")]
    assert tax_2025["value"] == 3_600_000.0

    # Restricted cash excluded from short_term_investments; only time deposits included
    sti_2025 = by_key[("bs", "short_term_investments", 2025, "FY")]
    assert sti_2025["value"] == 5_000_000.0

    # Debt rows summed within each section:
    # current: bank borrowings (12M) + lease liabilities (3M) = 15M
    # non-current: bank borrowings (30M) + senior notes (10M) = 40M
    assert by_key[("bs", "short_term_debt", 2025, "FY")]["value"] == 15_000_000.0
    assert by_key[("bs", "long_term_debt", 2025, "FY")]["value"] == 40_000_000.0

    # CF metrics projected
    assert by_key[("cf", "operating_cash_flow", 2025, "FY")]["value"] == 22_000_000.0
    assert by_key[("cf", "capex", 2025, "FY")]["value"] == -7_000_000.0

    # Non-PDF/HTML (e.g. sec_xbrl) trees are ignored
    xbrl_tree = {**tree, "source_method": "sec_xbrl"}
    assert project_statement_tree_observations(xbrl_tree) == []


def test_sync_atomic_reprojection_orphan_cleanup_and_tier1_precedence(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    company = CompanyTarget(
        source_key="hkex_corp",
        ticker="09999",
        exchange="XHKG",
        name="HKEX Corp",
        fy_end_month=12,
        period_scheme="half-year",
    )
    store.upsert_company(company)
    _seed_doc(store, company, "doc-hkex-fy2025")
    assert store.has_statement_trees("hkex_corp") is False

    # Initial sync with extra finance_costs row
    tree_v1 = _sample_hkex_ifrs_pdf_tree(include_extra_row=True)
    sha_v1 = cas.put_bytes(json.dumps(tree_v1).encode("utf-8"))
    store.upsert_filing_statement_tree(
        document_id="doc-hkex-fy2025",
        source_key="hkex_corp",
        accession="pdf:doc-hkex-fy2025",
        form_type="Annual Report",
        filing_date="2026-03-25",
        period_end="2025-12-31",
        tree_sha256=sha_v1,
        statement_kinds=["pnl", "bs", "cf"],
    )
    assert store.has_statement_trees("hkex_corp") is True

    n1 = sync_projected_observations_for_company(company, store, cas)
    assert n1 > 0
    obs_v1 = store.list_financial_observations("hkex_corp")
    assert any(o["metric_key"] == "interest_expense" for o in obs_v1)

    # Re-project without finance_costs row -> stale interest_expense row must be deleted atomically
    tree_v2 = _sample_hkex_ifrs_pdf_tree(include_extra_row=False)
    sha_v2 = cas.put_bytes(json.dumps(tree_v2).encode("utf-8"))
    store.upsert_filing_statement_tree(
        document_id="doc-hkex-fy2025",
        source_key="hkex_corp",
        accession="pdf:doc-hkex-fy2025",
        form_type="Annual Report",
        filing_date="2026-03-25",
        period_end="2025-12-31",
        tree_sha256=sha_v2,
        statement_kinds=["pnl", "bs", "cf"],
    )
    sync_projected_observations_for_company(company, store, cas)
    obs_v2 = store.list_financial_observations("hkex_corp")
    assert not any(o["metric_key"] == "interest_expense" for o in obs_v2)

    # Tier-1 XBRL observation must win over tier-2 pdf_tree in build_financial_statements
    tier1_rev = {
        "source_key": "hkex_corp",
        "statement": "pnl",
        "metric_key": "revenue",
        "label": "Revenue",
        "fiscal_year": 2025,
        "fiscal_period": "FY",
        "period_end": "2025-12-31",
        "duration": "12M",
        "basis": "reported",
        "value": 101_500_000.0,
        "currency": "CNY",
        "scale": 1,
        "decimals": -6,
        "document_id": "doc-xbrl-2025",
        "locator": "",
        "tier": 1,
        "source_method": "sec_xbrl",
        "concept": "ifrs-full:Revenue",
        "verification_status": "verified",
        "filed_date": "2026-03-25",
    }
    store.upsert_financial_observations([tier1_rev])
    stmts = build_financial_statements(
        store.list_financial_observations("hkex_corp"),
        periodicity="annual",
    )
    rev_row = next(r for r in stmts["rows"] if r["key"] == "revenue")
    assert rev_row["values"]["FY2025"]["val"] == 101_500_000.0
    assert rev_row["values"]["FY2025"]["tier"] == 1

    # Deleting the statement tree + re-syncing must purge orphaned pdf_tree observations
    # while leaving tier-1 sec_xbrl observations intact.
    with store.transaction():
        store.conn.execute(
            "DELETE FROM filing_statement_trees WHERE document_id = ?", ("doc-hkex-fy2025",)
        )
    sync_projected_observations_for_company(company, store, cas)
    remaining = store.list_financial_observations("hkex_corp")
    assert not any(o["source_method"] == "pdf_tree" for o in remaining)
    assert any(o["source_method"] == "sec_xbrl" for o in remaining)
    store.close()


def test_projected_pdf_and_html_tree_observations_default_to_unverified() -> None:
    pdf_tree = _sample_hkex_ifrs_pdf_tree()
    html_tree = {**pdf_tree, "source_method": "sec_html_table", "document_id": "doc-html-fy2025"}
    for tree, expected_method in ((pdf_tree, "pdf_tree"), (html_tree, "html_tree")):
        obs = project_statement_tree_observations(tree, fy_end_month=12, period_scheme="half-year")
        assert obs
        assert all(o["source_method"] == expected_method for o in obs)
        assert all(o["verification_status"] == "unverified" for o in obs)
