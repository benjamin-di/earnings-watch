"""Regression tests for v0.36.0 (Deutsche Bank LegalEntityAxis, Intesa quarantine, BoC fiscal-label gate)."""

from __future__ import annotations

import json
from pathlib import Path

from filings_library.cas import ContentAddressedStore
from filings_library.models import CompanyTarget, DocumentRecord, FormFamily, SourceAdapter
from filings_library.pdf_statements import (
    _classify_page_heading,
    _resolve_fiscal_period_end,
    sync_pdf_statement_trees_for_company,
)
from filings_library.sec_statements import extract_statement_facts_from_instance_xml
from filings_library.store import FilingsStore


def test_sec_consolidated_legal_entity_axis_case_insensitive_and_decimals_precedence() -> None:
    """Single-member consolidated dei:LegalEntityAxis (upper & lower c) extracts cleanly; highest decimals wins."""
    inst_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <xbrli:xbrl
        xmlns:xbrli="http://www.xbrl.org/2003/instance"
        xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
        xmlns:iso4217="http://www.xbrl.org/2003/iso4217"
        xmlns:ifrs-full="https://xbrl.ifrs.org/taxonomy/2025-03-27/ifrs-full"
        xmlns:dei="http://xbrl.sec.gov/dei/2025"
        xmlns:ext="http://example.com/20251231">
      <xbrli:unit id="eur"><xbrli:measure>iso4217:EUR</xbrli:measure></xbrli:unit>

      <!-- Non-dimensional rounded Assets (-9) -->
      <xbrli:context id="c_nondim_25">
        <xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">0000000001</xbrli:identifier></xbrli:entity>
        <xbrli:period><xbrli:instant>2025-12-31</xbrli:instant></xbrli:period>
      </xbrli:context>

      <!-- FY25 uppercase ConsolidatedBankEntityMember (-6 precise Assets + CashFlow) -->
      <xbrli:context id="c_cons_25">
        <xbrli:entity>
          <xbrli:identifier scheme="http://www.sec.gov/CIK">0000000001</xbrli:identifier>
          <xbrli:segment>
            <xbrldi:explicitMember dimension="dei:LegalEntityAxis">ext:ConsolidatedBankEntityMember</xbrldi:explicitMember>
          </xbrli:segment>
        </xbrli:entity>
        <xbrli:period><xbrli:instant>2025-12-31</xbrli:instant></xbrli:period>
      </xbrli:context>

      <!-- FY24 lowercase consolidatedBankEntityMember -->
      <xbrli:context id="c_cons_24">
        <xbrli:entity>
          <xbrli:identifier scheme="http://www.sec.gov/CIK">0000000001</xbrli:identifier>
          <xbrli:segment>
            <xbrldi:explicitMember dimension="dei:LegalEntityAxis">ext:consolidatedBankEntityMember</xbrldi:explicitMember>
          </xbrli:segment>
        </xbrli:entity>
        <xbrli:period><xbrli:startDate>2024-01-01</xbrli:startDate><xbrli:endDate>2024-12-31</xbrli:endDate></xbrli:period>
      </xbrli:context>

      <!-- Parent-only member must be rejected -->
      <xbrli:context id="c_parent_25">
        <xbrli:entity>
          <xbrli:identifier scheme="http://www.sec.gov/CIK">0000000001</xbrli:identifier>
          <xbrli:segment>
            <xbrldi:explicitMember dimension="dei:LegalEntityAxis">ext:ConsolidatedParentEntityMember</xbrldi:explicitMember>
          </xbrli:segment>
        </xbrli:entity>
        <xbrli:period><xbrli:instant>2025-12-31</xbrli:instant></xbrli:period>
      </xbrli:context>

      <ifrs-full:Assets contextRef="c_nondim_25" unitRef="eur" decimals="-9">1440000000000</ifrs-full:Assets>
      <ifrs-full:Assets contextRef="c_cons_25" unitRef="eur" decimals="-6">1439873000000</ifrs-full:Assets>
      <ifrs-full:Assets contextRef="c_parent_25" unitRef="eur" decimals="-3">500000000000</ifrs-full:Assets>
      <ifrs-full:ProfitLoss contextRef="c_cons_24" unitRef="eur" decimals="-6">4481000000</ifrs-full:ProfitLoss>
    </xbrli:xbrl>"""

    facts = extract_statement_facts_from_instance_xml(
        inst_xml, {"ifrs-full:Assets", "ifrs-full:ProfitLoss"}
    )
    # Precise (-6) consolidated value beats rounded (-9) non-dimensional; parent (-3) is ignored
    assert len(facts["ifrs-full:Assets"]) == 1
    assert facts["ifrs-full:Assets"][0]["val"] == 1_439_873_000_000.0
    # Lowercase FY24 consolidatedBankEntityMember extracted cleanly
    assert len(facts["ifrs-full:ProfitLoss"]) == 1
    assert facts["ifrs-full:ProfitLoss"][0]["val"] == 4_481_000_000.0


def test_pdf_heading_quarantines_notes_reclassified_and_reconciliation() -> None:
    assert (
        _classify_page_heading(
            "Notes to the consolidated financial statements – Part C – Information on the consolidated income statement"
        )
        is None
    )
    assert _classify_page_heading("Reclassified consolidated income statement") is None
    assert (
        _classify_page_heading(
            "Reconciliation between consolidated balance sheet and reclassified consolidated balance sheet"
        )
        is None
    )
    assert _classify_page_heading("Consolidated income statement\n(in EUR millions)") == "pnl"


def test_pdf_fiscal_label_pre_extraction_gate_and_superseded_delete(tmp_path: Path) -> None:
    assert _resolve_fiscal_period_end("FY2025", 12) == "2025-12-31"
    assert _resolve_fiscal_period_end("2025FY", 12) == "2025-12-31"
    assert _resolve_fiscal_period_end("2024FY", 6) == "2024-06-30"

    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    comp = CompanyTarget(
        source_key="boc-test",
        name="BoC Test",
        ticker="BOC",
        exchange="XCYS",
        country="CY",
        lei="549300BOCTEST0000001",
    )
    store.upsert_company(comp)

    # Seed ESEF tree covering 2025-12-31
    esef_doc = "doc-esef-25"
    with store.transaction():
        store.upsert_document(
            DocumentRecord(
                document_id=esef_doc,
                source_key="boc-test",
                adapter=SourceAdapter.ESEF_XBRL,
                external_id="fxo-25",
                form_type="ESEF-AR",
                form_family=FormFamily.ANNUAL_REPORT,
                title="Annual Report 2025",
                filing_date="2026-04-01",
                period_end="2025-12-31",
                language="en",
                source_url="https://example.com/esef25.zip",
                source_sha256="a" * 64,
                source_mime="application/zip",
                source_bytes=1000,
                refetchable=True,
                is_amendment=False,
                converter_id="esef",
                converter_version="2.0.1",
                markdown_sha256="b" * 64,
                page_count=1,
            )
        )
    esha = cas.put_bytes(
        json.dumps(
            {
                "schema": 1,
                "source_method": "esef_xbrl",
                "extractor_version": "2.0.1",
                "document_id": esef_doc,
                "form_type": "ESEF",
                "filing_date": "2026-04-01",
                "period_end": "2025-12-31",
                "statements": {"pnl": {"rows": []}},
            }
        ).encode("utf-8")
    )
    store.upsert_filing_statement_tree(
        document_id=esef_doc,
        source_key="boc-test",
        accession="fxo-25",
        form_type="ESEF",
        filing_date="2026-04-01",
        period_end="2025-12-31",
        tree_sha256=esha,
        statement_kinds=["pnl"],
    )

    # Seed an older PDF annual report whose period_end is stored as fiscal label "FY2025"
    pdf_doc = "doc-pdf-25"
    with store.transaction():
        store.upsert_document(
            DocumentRecord(
                document_id=pdf_doc,
                source_key="boc-test",
                adapter=SourceAdapter.EARNINGS_WATCH,
                external_id="pdf-25",
                form_type="annual_report",
                form_family=FormFamily.ANNUAL_REPORT,
                title="Annual Financial Report 2025",
                filing_date="2026-03-31",
                period_end="FY2025",
                language="en",
                source_url="https://example.com/ar25.pdf",
                source_sha256="c" * 64,
                source_mime="application/pdf",
                source_bytes=500_000,
                refetchable=True,
                is_amendment=False,
                converter_id="pdf",
                converter_version="1.0",
                markdown_sha256="d" * 64,
                page_count=1,
            )
        )
    psha = cas.put_bytes(
        json.dumps(
            {
                "schema_version": 1,
                "source_method": "pdf_layout",
                "extractor_version": "pdf-layout-1",
                "document_id": pdf_doc,
                "form_type": "annual_report",
                "filing_date": "2026-03-31",
                "period_end": "2025-12-31",
                "statements": {"pnl": {"rows": []}},
            }
        ).encode("utf-8")
    )
    store.upsert_filing_statement_tree(
        document_id=pdf_doc,
        source_key="boc-test",
        accession="pdf:doc-pdf-25",
        form_type="annual_report",
        filing_date="2026-03-31",
        period_end="2025-12-31",
        tree_sha256=psha,
        statement_kinds=["pnl"],
    )

    # Sync skips extraction AND auto-deletes the superseded pdf_layout tree
    assert sync_pdf_statement_trees_for_company(comp, store, cas) == 0
    remaining = store.list_filing_statement_trees("boc-test", limit=10)
    assert [r["document_id"] for r in remaining] == [esef_doc]
    store.close()
