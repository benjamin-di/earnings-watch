"""Unit & golden regression tests for Phase 2D systemic hardening."""

from __future__ import annotations

from pathlib import Path

from filings_library.databook_statements import sync_databook_statement_trees_for_company
from filings_library.esef_statements import discover_esef_primary_statement_roles
from filings_library.models import CompanyTarget, DocumentRecord, FormFamily, SourceAdapter
from filings_library.sec_statements import discover_primary_statement_roles
from filings_library.statement_stitcher import stitch_as_reported_statement
from filings_library.statement_tieout import (
    canonical_statement_concept,
    infer_verified_calculations,
)
from filings_library.store import FilingsStore


def test_stitcher_no_false_warn_on_partial_comparative_children_and_unit_fallback() -> None:
    # 2025 10-K has 3 children under Liabilities; 2023 comparative period only had 2 of them
    tree_2025 = {
        "document_id": "doc-2025",
        "form_type": "10-K",
        "form_family": "annual_report",
        "filing_date": "2026-02-15",
        "period_end": "2025-12-31",
        "statements": {
            "pnl": {"title": "Income", "unit": "EUR", "rows": [], "calculations": []},
            "bs": {
                "title": "Balance Sheet",
                "unit": "",  # missing unit should fall back to sibling statement ("EUR")
                "rows": [
                    {
                        "concept": "c:A",
                        "label": "Line A",
                        "depth": 1,
                        "values": [
                            {"end": "2025-12-31", "duration": "instant", "val": 100.0, "unit": ""},
                            {"end": "2023-12-31", "duration": "instant", "val": 80.0, "unit": ""},
                        ],
                    },
                    {
                        "concept": "c:B",
                        "label": "Line B",
                        "depth": 1,
                        "values": [
                            {"end": "2025-12-31", "duration": "instant", "val": 50.0, "unit": ""},
                            {"end": "2023-12-31", "duration": "instant", "val": 40.0, "unit": ""},
                        ],
                    },
                    {
                        "concept": "c:New2025",
                        "label": "New 2025 Line",
                        "depth": 1,
                        "values": [
                            {"end": "2025-12-31", "duration": "instant", "val": 25.0, "unit": ""},
                        ],
                    },
                    {
                        "concept": "c:Total",
                        "label": "Total Liabilities",
                        "depth": 0,
                        "is_total": True,
                        "values": [
                            {"end": "2025-12-31", "duration": "instant", "val": 175.0, "unit": ""},
                            {"end": "2023-12-31", "duration": "instant", "val": 135.0, "unit": ""},
                        ],
                    },
                ],
                "calculations": [
                    {
                        "parent": "c:Total",
                        "children": [
                            {"concept": "c:A", "weight": 1.0},
                            {"concept": "c:B", "weight": 1.0},
                            {"concept": "c:New2025", "weight": 1.0},
                        ],
                    }
                ],
            },
        },
    }
    stitched = stitch_as_reported_statement([tree_2025], statement="bs", periodicity="annual")
    assert stitched["unit"] == "EUR"
    assert stitched["period_meta"]["FY2025"]["tie_out"] == "pass"
    # FY2023 is missing c:New2025 -> must NOT emit false-positive warn
    assert stitched["period_meta"]["FY2023"]["tie_out"] is None


def test_sec_combined_pnl_oci_and_esef_equity_and_liabilities_roles() -> None:
    summary_xml = b"""
    <FilingSummary>
      <MyReports>
        <Report>
          <MenuCategory>Statements</MenuCategory>
          <ShortName>Consolidated Statements of Profit or Loss and Other Comprehensive Income</ShortName>
          <Role>http://example.com/role/PnLAndOCI</Role>
        </Report>
        <Report>
          <MenuCategory>Statements</MenuCategory>
          <ShortName>Consolidated Statements of Comprehensive Income</ShortName>
          <Role>http://example.com/role/PureOCI</Role>
        </Report>
      </MyReports>
    </FilingSummary>
    """
    roles = discover_primary_statement_roles(summary_xml)
    assert "pnl" in roles
    assert roles["pnl"]["role"] == "http://example.com/role/PnLAndOCI"

    pre_xml = b"""
    <link:linkbase xmlns:link="http://www.xbrl.org/2003/linkbase" xmlns:xlink="http://www.w3.org/1999/xlink">
      <link:presentationLink xlink:type="extended" xlink:role="http://example.com/role/200000_BalanceSheet">
        <link:loc xlink:type="locator" xlink:href="ifrs.xsd#ifrs-full_Assets" xlink:label="a"/>
        <link:loc xlink:type="locator" xlink:href="ifrs.xsd#ifrs-full_EquityAndLiabilities" xlink:label="b"/>
      </link:presentationLink>
    </link:linkbase>
    """
    esef_roles = discover_esef_primary_statement_roles(pre_xml)
    assert "bs" in esef_roles
    assert esef_roles["bs"]["role"] == "http://example.com/role/200000_BalanceSheet"


def test_shared_tieout_engine_and_databook_zip_guard_and_warnings(tmp_path: Path) -> None:
    # Shared tie-out engine handles expense-magnitude P&L cleanly
    rows = [
        {"concept": "pdf:pnl:revenue", "label": "Revenue", "_nums": [500.0, 400.0]},
        {"concept": "pdf:pnl:cost_of_revenue", "label": "Cost of sales", "_nums": [200.0, 150.0]},
        {"concept": "pdf:pnl:gross_profit", "label": "Gross profit", "_nums": [300.0, 250.0]},
    ]
    calcs, subs = infer_verified_calculations(rows, stmt_kind="pnl", ncols=2, scale=1.0)
    assert len(calcs) == 1
    assert calcs[0]["parent"] == "pdf:pnl:gross_profit"
    assert calcs[0]["children"] == [
        {"concept": "pdf:pnl:revenue", "weight": 1.0},
        {"concept": "pdf:pnl:cost_of_revenue", "weight": -1.0},
    ]
    assert "pdf:pnl:gross_profit" in subs
    assert canonical_statement_concept("pnl", "", "Net loss") == "pdf:pnl:net_profit_loss"

    # Store append_document_warning is idempotent and databook sync ignores PDFs
    store = FilingsStore(tmp_path / "filings.sqlite3")
    try:
        comp = CompanyTarget(source_key="acme", name="Acme", ticker="ACM", exchange="XNAS")
        store.upsert_company(comp)
        doc = DocumentRecord(
            document_id="doc-pdf-db",
            source_key="acme",
            adapter=SourceAdapter.EARNINGS_WATCH,
            external_id="db-1",
            form_type="Supplemental",
            form_family=FormFamily.DATABOOK,
            title="Financial Tables",
            filing_date="2026-10-01",
            period_end=None,
            language="en",
            source_url="https://example.com/tables.pdf",
            source_sha256="a" * 64,
            source_mime="application/pdf",
            source_bytes=1234,
            refetchable=True,
            is_amendment=False,
            converter_id="pdf",
            converter_version="1.0",
            markdown_sha256="b" * 64,
            page_count=2,
        )
        with store.transaction():
            store.upsert_document(doc)
        store.append_document_warning("doc-pdf-db", "pdf_statements:quarantined_no_verified_tables")
        store.append_document_warning("doc-pdf-db", "pdf_statements:quarantined_no_verified_tables")
        assert store.get_document_warnings("doc-pdf-db") == [
            "pdf_statements:quarantined_no_verified_tables"
        ]

        from filings_library.cas import ContentAddressedStore

        cas = ContentAddressedStore(tmp_path)
        assert sync_databook_statement_trees_for_company(comp, store, cas) == 0
    finally:
        store.close()
