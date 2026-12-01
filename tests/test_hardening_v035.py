"""Regression tests for v0.35.0 statement extraction & stitching hardening."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from filings_library.cas import ContentAddressedStore
from filings_library.cli import main as cli_main
from filings_library.esef_statements import (
    ESEF_TREE_EXTRACTOR_VERSION,
    build_esef_statement_tree,
    discover_esef_primary_statement_roles,
)
from filings_library.html_statements import sync_html_statement_trees_for_company
from filings_library.models import CompanyTarget, DocumentRecord, FormFamily, SourceAdapter
from filings_library.pdf_statements import (
    extract_pdf_statement_tree,
    has_any_xbrl_statement_tree,
    sync_pdf_statement_trees_for_company,
    xbrl_covered_period_ends,
)
from filings_library.sec_statements import SEC_TREE_EXTRACTOR_VERSION, build_filing_statement_tree
from filings_library.statement_stitcher import stitch_as_reported_statement
from filings_library.store import FilingsStore


def _make_pre_xml(role_concepts: dict[str, list[str]]) -> bytes:
    links: list[str] = []
    for role, concepts in role_concepts.items():
        locs = []
        arcs = []
        for idx, c in enumerate(concepts):
            frag = c.replace(":", "_", 1)
            lbl = f"loc_{idx}"
            locs.append(
                f'<link:loc xlink:type="locator" xlink:href="tax.xsd#{frag}" xlink:label="{lbl}"/>'
            )
            if idx > 0:
                arcs.append(
                    f'<link:presentationArc xlink:type="arc" xlink:from="loc_0" xlink:to="{lbl}" order="{idx}"/>'
                )
        links.append(
            f'<link:presentationLink xlink:type="extended" xlink:role="{role}">'
            + "".join(locs)
            + "".join(arcs)
            + "</link:presentationLink>"
        )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<link:linkbase xmlns:link="http://www.xbrl.org/2003/linkbase" '
        'xmlns:xlink="http://www.w3.org/1999/xlink">' + "".join(links) + "</link:linkbase>"
    )
    return xml.encode("utf-8")


# ---------------------------------------------------------------------------
# Slice 2: ESEF P&L equity-statement exclusion + split BS role merge
# ---------------------------------------------------------------------------


def test_esef_pnl_excludes_statement_of_changes_in_equity() -> None:
    """Equity statement with 45 concepts + ProfitLoss must NEVER beat a 33-concept Income Statement."""
    equity_concepts = [
        "ifrs-full:StatementOfChangesInEquityAbstract",
        "ifrs-full:ComponentsOfEquityAxis",
        "ifrs-full:ProfitLoss",
        "ifrs-full:IssueOfEquity",
        *[f"ext:EquityLine{i}" for i in range(41)],
    ]
    pnl_concepts = [
        "ifrs-full:IncomeStatementAbstract",
        "ifrs-full:InterestRevenueCalculatedUsingEffectiveInterestMethod",
        "ifrs-full:ProfitLossBeforeTax",
        "ifrs-full:IncomeTaxExpenseContinuingOperations",
        "ifrs-full:ProfitLoss",
        *[f"ext:PnlLine{i}" for i in range(28)],
    ]
    pre_xml = _make_pre_xml(
        {
            "http://example.com/role/StatementOfChangesInEquity": equity_concepts,
            "http://example.com/role/ConsolidatedIncomeStatement": pnl_concepts,
        }
    )
    roles = discover_esef_primary_statement_roles(pre_xml)
    assert roles["pnl"]["role"] == "http://example.com/role/ConsolidatedIncomeStatement"


def test_esef_pnl_accepts_comprehensive_income_profit_or_loss_role() -> None:
    """IFRS 'Statementofcomprehensiveincomeprofitorloss...' role must beat pure OCI and equity roles."""
    pre_xml = _make_pre_xml(
        {
            "http://example.com/role/Statementofcomprehensiveincomeprofitorlossbyfunctionofexpense": [
                "ifrs-full:IncomeStatementAbstract",
                "ifrs-full:RevenueFromInterest",
                "ifrs-full:ProfitLossBeforeTax",
                "ifrs-full:ProfitLoss",
            ],
            "http://example.com/role/StatementofcomprehensiveincomeOCIcomponentspresentednetoftax": [
                "ifrs-full:StatementOfComprehensiveIncomeAbstract",
                "ifrs-full:ProfitLoss",
                "ifrs-full:ComponentsOfEquityAxis",
            ],
            "http://example.com/role/StatementofchangesinequityStatement": [
                "ifrs-full:StatementOfChangesInEquityAbstract",
                "ifrs-full:ProfitLoss",
            ],
        }
    )
    roles = discover_esef_primary_statement_roles(pre_xml)
    assert (
        roles["pnl"]["role"]
        == "http://example.com/role/Statementofcomprehensiveincomeprofitorlossbyfunctionofexpense"
    )


def test_esef_split_balance_sheet_merges_assets_and_equity_liabilities() -> None:
    """Split Assets-only (Aktiva) + EquityAndLiabilities-only (Passiva) roles merge into bs."""
    pre_xml = _make_pre_xml(
        {
            "http://example.com/role/Aktiva": [
                "ifrs-full:AssetsAbstract",
                "ifrs-full:CashAndCashEquivalents",
                "ifrs-full:Assets",
            ],
            "http://example.com/role/Passiva": [
                "ifrs-full:EquityAndLiabilitiesAbstract",
                "ifrs-full:Liabilities",
                "ifrs-full:Equity",
                "ifrs-full:EquityAndLiabilities",
            ],
        }
    )
    roles = discover_esef_primary_statement_roles(pre_xml)
    assert "bs" in roles
    assert roles["bs"]["role"] == "http://example.com/role/Aktiva"
    assert roles["bs"]["extra_roles"] == ["http://example.com/role/Passiva"]

    facts = [
        {
            "concept": "ifrs-full:CashAndCashEquivalents",
            "value": 1000.0,
            "period": "2025-12-31",
            "unit": "iso4217:EUR",
        },
        {
            "concept": "ifrs-full:Assets",
            "value": 1000.0,
            "period": "2025-12-31",
            "unit": "iso4217:EUR",
        },
        {
            "concept": "ifrs-full:Liabilities",
            "value": 700.0,
            "period": "2025-12-31",
            "unit": "iso4217:EUR",
        },
        {
            "concept": "ifrs-full:Equity",
            "value": 300.0,
            "period": "2025-12-31",
            "unit": "iso4217:EUR",
        },
        {
            "concept": "ifrs-full:EquityAndLiabilities",
            "value": 1000.0,
            "period": "2025-12-31",
            "unit": "iso4217:EUR",
        },
    ]
    tree = build_esef_statement_tree(
        fxo_id="fxo-1",
        document_id="doc-1",
        filing_date="2026-03-01",
        period_end="2025-12-31",
        pre_xml=pre_xml,
        cal_xml=b"<link:linkbase xmlns:link='http://www.xbrl.org/2003/linkbase'/>",
        lab_xml=b"",
        compact_facts=facts,
    )
    assert tree["source_method"] == "esef_xbrl"
    assert tree["extractor_version"] == ESEF_TREE_EXTRACTOR_VERSION
    bs_concepts = [r["concept"] for r in tree["statements"]["bs"]["rows"]]
    assert "ifrs-full:Assets" in bs_concepts
    assert "ifrs-full:EquityAndLiabilities" in bs_concepts


def test_sec_tree_stamps_source_method_and_version() -> None:
    tree = build_filing_statement_tree(
        accession="0001-25-000001",
        document_id="doc-sec-1",
        form_type="10-K",
        filing_date="2026-02-01",
        period_end="2025-12-31",
        filing_summary_xml=b"<FilingSummary><MyReports/></FilingSummary>",
        pre_xml=b"<linkbase/>",
        cal_xml=b"<linkbase/>",
        lab_xml=b"<linkbase/>",
        instance_xml=b"<xbrl/>",
    )
    assert tree["source_method"] == "sec_xbrl"
    assert tree["extractor_version"] == SEC_TREE_EXTRACTOR_VERSION


# ---------------------------------------------------------------------------
# Slice 3: Coverage-based single-filing owner (V2) & ghost-column pruning
# ---------------------------------------------------------------------------


def _mk_tree(
    doc_id: str,
    form_type: str,
    filing_date: str,
    stmt: str,
    rows: list[tuple[str, str, list[tuple[str, float, str]]]],
    calcs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    dur = "instant" if stmt == "bs" else "12M"
    return {
        "schema": 1,
        "source_method": "sec_xbrl",
        "document_id": doc_id,
        "form_type": form_type,
        "filing_date": filing_date,
        "period_end": "2025-12-31",
        "statements": {
            stmt: {
                "title": stmt.upper(),
                "unit": "USD",
                "rows": [
                    {
                        "concept": c,
                        "label": lbl,
                        "depth": 1,
                        "is_abstract": False,
                        "is_total": "Total" in lbl,
                        "values": [
                            {"end": end, "duration": dur, "val": val, "unit": unit}
                            for end, val, unit in vals
                        ],
                    }
                    for c, lbl, vals in rows
                ],
                "calculations": calcs or [],
            }
        },
    }


def test_stitcher_v2_prevents_oracle_retired_line_double_counting() -> None:
    """Retired FY25 revenue lines from older 10-K must NOT leak into newer 10-K's FY25 column."""
    old_10k = _mk_tree(
        "doc-old",
        "10-K",
        "2025-06-20",
        "pnl",
        [
            (
                "orcl:CloudServicesAndLicenseSupport",
                "Cloud services",
                [("2025-05-31", 440.0, "USD")],
            ),
            ("orcl:CloudLicense", "Cloud license", [("2025-05-31", 52.0, "USD")]),
            ("orcl:Hardware", "Hardware", [("2025-05-31", 29.0, "USD")]),
            ("orcl:Services", "Services", [("2025-05-31", 53.0, "USD")]),
            ("us-gaap:Revenues", "Total revenues", [("2025-05-31", 574.0, "USD")]),
        ],
    )
    new_10k = _mk_tree(
        "doc-new",
        "10-K",
        "2026-06-20",
        "pnl",
        [
            ("orcl:CloudRevenues", "Cloud", [("2025-05-31", 245.0, "USD")]),
            ("orcl:SoftwareRevenues", "Software", [("2025-05-31", 247.0, "USD")]),
            ("orcl:Hardware", "Hardware", [("2025-05-31", 29.0, "USD")]),
            ("orcl:Services", "Services", [("2025-05-31", 53.0, "USD")]),
            ("us-gaap:Revenues", "Total revenues", [("2025-05-31", 574.0, "USD")]),
        ],
        calcs=[
            {
                "parent": "us-gaap:Revenues",
                "children": [
                    {"concept": "orcl:CloudRevenues", "weight": 1.0},
                    {"concept": "orcl:SoftwareRevenues", "weight": 1.0},
                    {"concept": "orcl:Hardware", "weight": 1.0},
                    {"concept": "orcl:Services", "weight": 1.0},
                ],
            }
        ],
    )
    stitched = stitch_as_reported_statement(
        [new_10k, old_10k], statement="pnl", periodicity="annual", fy_end_month=5
    )
    by_c = {r["concept"]: r["values"] for r in stitched["rows"]}
    assert "orcl:CloudServicesAndLicenseSupport" not in by_c
    assert by_c["orcl:CloudRevenues"]["FY2025"]["document_id"] == "doc-new"
    assert stitched["period_meta"]["FY2025"]["tie_out"] == "pass"


def test_stitcher_v2_prevents_stray_instant_and_partial_amendment_hijack() -> None:
    """Newer 10-K with 2 stray FY23 instants or partial 20-F/A must NOT overwrite fuller FY23 BS."""
    full_fy23 = _mk_tree(
        "doc-full-23",
        "10-K",
        "2024-02-15",
        "bs",
        [
            (f"us-gaap:Line{i}", f"Line {i}", [("2023-12-31", float(10 + i), "USD")])
            for i in range(10)
        ],
    )
    newer_stray = _mk_tree(
        "doc-new-25",
        "10-K",
        "2026-02-15",
        "bs",
        [
            (
                "us-gaap:Line0",
                "Line 0",
                [("2025-12-31", 100.0, "USD"), ("2023-12-31", 10.0, "USD")],
            ),
            (
                "us-gaap:Line1",
                "Line 1",
                [("2025-12-31", 101.0, "USD"), ("2023-12-31", 11.0, "USD")],
            ),
            *[
                (f"us-gaap:Line{i}", f"Line {i}", [("2025-12-31", float(100 + i), "USD")])
                for i in range(2, 10)
            ],
        ],
    )
    stitched = stitch_as_reported_statement(
        [newer_stray, full_fy23], statement="bs", periodicity="annual"
    )
    assert stitched["period_meta"]["FY2023"]["document_id"] == "doc-full-23"
    fy23_count = sum(1 for r in stitched["rows"] if "FY2023" in r["values"])
    assert fy23_count == 10


def test_stitcher_prunes_ghost_columns() -> None:
    """Trailing sparse column (< 25% of widest column's cells) is pruned."""
    tree = _mk_tree(
        "doc-1",
        "10-K",
        "2026-02-15",
        "bs",
        [
            (
                f"us-gaap:Line{i}",
                f"Line {i}",
                [("2025-12-31", float(i + 1), "USD")]
                + ([("2022-12-31", float(i + 1), "USD")] if i == 0 else []),
            )
            for i in range(12)
        ],
    )
    stitched = stitch_as_reported_statement([tree], statement="bs", periodicity="annual")
    assert stitched["periods"] == ["FY2025"]


# ---------------------------------------------------------------------------
# Slice 4: Mis-dated PDF quarantine, per-period XBRL gate, & dry-run prune CLI
# ---------------------------------------------------------------------------


def test_pdf_quarantines_undated_and_future_period_end() -> None:
    """Undated PDFs or PDFs whose inferred period_end > filing_date + 7d return None."""
    sections = [
        (
            "page-1",
            "Consolidated Income Statement\n"
            "(in EUR millions)\n"
            "Year ended 31 December 2026\n"
            "Revenue                        1,000\n"
            "Operating expenses              (600)\n"
            "Operating profit                 400\n",
        )
    ]
    # Undated filing rejected
    assert (
        extract_pdf_statement_tree(
            sections,
            document_id="doc-undated",
            source_key="test-co",
            form_type="results_release",
            form_family="results_release",
            filing_date="undated",
            period_end="2026-12-31",
        )
        is None
    )
    # Future period_end (2026-12-31 filed on 2026-08-05) rejected
    assert (
        extract_pdf_statement_tree(
            sections,
            document_id="doc-future",
            source_key="test-co",
            form_type="results_release",
            form_family="results_release",
            filing_date="2026-08-05",
            period_end="2026-12-31",
        )
        is None
    )


def test_per_period_xbrl_gate_and_prune_cli_dry_run_then_apply(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    company = CompanyTarget(
        source_key="eu-bank",
        name="EU Bank",
        ticker="EUB",
        exchange="XMIL",
        country="IT",
        lei="549300TESTLEI0000001",
    )
    store.upsert_company(company)

    # Seed legacy ESEF tree (source_method=None) covering 2024-12-31
    esef_doc_id = "doc-esef-24"
    with store.transaction():
        store.upsert_document(
            DocumentRecord(
                document_id=esef_doc_id,
                source_key="eu-bank",
                adapter=SourceAdapter.ESEF_XBRL,
                external_id="fxo-24",
                form_type="ESEF-AR",
                form_family=FormFamily.ANNUAL_REPORT,
                title="Annual Report 2024",
                filing_date="2025-03-15",
                period_end="2024-12-31",
                language="en",
                source_url="https://example.com/ar24.zip",
                source_sha256="a" * 64,
                source_mime="application/zip",
                source_bytes=1000,
                refetchable=True,
                is_amendment=False,
                converter_id="esef",
                converter_version="1.0",
                markdown_sha256="c" * 64,
                page_count=1,
            )
        )
    esef_tree_bytes = json.dumps(
        {
            "schema": 1,
            "document_id": esef_doc_id,
            "form_type": "ESEF",
            "filing_date": "2025-03-15",
            "period_end": "2024-12-31",
            "statements": {"pnl": {"rows": []}},
        }
    ).encode("utf-8")
    esef_sha = cas.put_bytes(esef_tree_bytes)
    store.upsert_filing_statement_tree(
        document_id=esef_doc_id,
        source_key="eu-bank",
        accession="fxo-24",
        form_type="ESEF",
        filing_date="2025-03-15",
        period_end="2024-12-31",
        tree_sha256=esef_sha,
        statement_kinds=["pnl"],
    )

    assert has_any_xbrl_statement_tree(store, cas, "eu-bank") is True
    assert xbrl_covered_period_ends(store, cas, "eu-bank") == {"2024-12-31"}

    # Seed a superseded PDF annual tree on 2024-12-31 + a mis-dated PDF tree on 2026-12-31
    for did, ffamily, fdate, pend in [
        ("doc-pdf-dup24", FormFamily.ANNUAL_REPORT, "2025-03-20", "2024-12-31"),
        ("doc-pdf-bad26", FormFamily.RESULTS_RELEASE, "2026-08-05", "2026-12-31"),
    ]:
        with store.transaction():
            store.upsert_document(
                DocumentRecord(
                    document_id=did,
                    source_key="eu-bank",
                    adapter=SourceAdapter.EARNINGS_WATCH,
                    external_id=did,
                    form_type=ffamily.value,
                    form_family=ffamily,
                    title=f"PDF {did}",
                    filing_date=fdate,
                    period_end=pend,
                    language="en",
                    source_url=f"https://example.com/{did}.pdf",
                    source_sha256="b" * 64,
                    source_mime="application/pdf",
                    source_bytes=200_000,
                    refetchable=True,
                    is_amendment=False,
                    converter_id="pdf",
                    converter_version="1.0",
                    markdown_sha256="d" * 64,
                    page_count=1,
                )
            )
        pbytes = json.dumps(
            {
                "schema_version": 1,
                "source_method": "pdf_layout",
                "extractor_version": "pdf-layout-1",
                "document_id": did,
                "form_type": ffamily.value,
                "filing_date": fdate,
                "period_end": pend,
                "statements": {"pnl": {"rows": []}},
            }
        ).encode("utf-8")
        psha = cas.put_bytes(pbytes)
        store.upsert_filing_statement_tree(
            document_id=did,
            source_key="eu-bank",
            accession=f"pdf:{did}",
            form_type=ffamily.value,
            filing_date=fdate,
            period_end=pend,
            tree_sha256=psha,
            statement_kinds=["pnl"],
        )

    # Guard: html_statements and pdf_statements must not overwrite legacy source_method=None ESEF tree
    assert sync_html_statement_trees_for_company(company, store, cas) == 0
    assert sync_pdf_statement_trees_for_company(company, store, cas) == 0
    store.close()

    # Dry-run prune leaves the remaining 2 trees intact (sync_pdf already auto-deleted doc-pdf-dup24)
    rc_dry = cli_main(["prune-statement-trees", "--data-dir", str(tmp_path), "--json"])
    assert rc_dry == 0
    store2 = FilingsStore(tmp_path / "filings.sqlite3")
    assert len(store2.list_filing_statement_trees("eu-bank", limit=10)) == 2
    store2.close()

    # Apply prune removes the 2 bad/duplicate PDF trees and keeps the ESEF tree
    rc_apply = cli_main(["prune-statement-trees", "--data-dir", str(tmp_path), "--apply", "--json"])
    assert rc_apply == 0
    store3 = FilingsStore(tmp_path / "filings.sqlite3")
    remaining = store3.list_filing_statement_trees("eu-bank", limit=10)
    assert [r["document_id"] for r in remaining] == [esef_doc_id]
    store3.close()
