"""Deterministic unit tests for Phase 2B: printed_numbers, stitcher, ASX repair, PDF & databook trees."""

from __future__ import annotations

import io
from pathlib import Path

import openpyxl
from openpyxl.styles import Alignment, Font

from filings_library.adapters.asx import is_asx_terms_gate_html, resolve_asx_pdf_url
from filings_library.databook_extract import infer_default_databook_mapping
from filings_library.databook_statements import extract_databook_balance_sheet_tree
from filings_library.models import (
    CompanyTarget,
    DocumentRecord,
    ExtractedSection,
    FormFamily,
    SourceAdapter,
)
from filings_library.pdf_statements import extract_pdf_statement_tree
from filings_library.printed_numbers import (
    detect_currency_and_scale,
    parse_printed_number,
    source_precision,
)
from filings_library.statement_stitcher import stitch_as_reported_statement
from filings_library.store import FilingsStore


def test_printed_numbers_edge_cases() -> None:
    assert parse_printed_number("(1,871,617)").preferred_reading == -1871617.0  # type: ignore[union-attr]
    assert parse_printed_number("–*").nil is True  # type: ignore[union-attr]
    assert parse_printed_number("–*").preferred_reading == 0.0  # type: ignore[union-attr]
    assert parse_printed_number("– 554").preferred_reading == -554.0  # type: ignore[union-attr]
    assert parse_printed_number("24,380,465.50").decimals == 2  # type: ignore[union-attr]
    assert parse_printed_number("14(a)") is None
    assert parse_printed_number("(123") is None
    assert source_precision(1000.0, 0) == 500.0
    assert detect_currency_and_scale("Six months ended 30 June 2026  RMB’000") == ("CNY", 1000.0)
    assert detect_currency_and_scale("Year ended December 31, 2025  USD ’000") == ("USD", 1000.0)
    assert detect_currency_and_scale("Expressed in RMB") == ("CNY", 1.0)
    assert detect_currency_and_scale("RMB million") == ("CNY", 1_000_000.0)


def test_asx_pdf_url_resolution_and_guarded_repair(tmp_path: Path) -> None:
    gate_html = (
        "<html><body><h2>Access to this site</h2>"
        "<p>Your access constitutes agreement to the General Conditions.</p>"
        '<form><input type="hidden" name="pdfURL" '
        'value="https://announcements.asx.com.au/asxpdf/20260820/pdf/example.pdf" /></form>'
        "</body></html>"
    )
    assert is_asx_terms_gate_html(gate_html) is True
    assert is_asx_terms_gate_html("Annual Report financial highlights") is False

    resolved = resolve_asx_pdf_url(gate_html, resolver=lambda _h, _p: ["93.184.216.34"])
    assert resolved == "https://announcements.asx.com.au/asxpdf/20260820/pdf/example.pdf"

    # Guarded repair deletes ONLY ASX HTML gate docs, preserving real PDFs
    store = FilingsStore(tmp_path / "filings.sqlite3")
    try:
        store.upsert_company(
            CompanyTarget(
                source_key="acme-asx",
                name="Acme Holdings",
                ticker="ACM.AX",
                exchange="XASX",
            )
        )
        gate_doc = DocumentRecord(
            document_id="doc-asx-gate",
            source_key="acme-asx",
            adapter=SourceAdapter.ASX,
            external_id="03127189",
            form_type="Annual Report",
            form_family=FormFamily.ANNUAL_REPORT,
            title="Annual Report",
            filing_date="2026-08-20",
            period_end=None,
            language="en",
            source_url="https://www.asx.com.au/asx/v2/statistics/displayAnnouncement.do?display=pdf&idsId=03127189",
            source_sha256="a" * 64,
            source_mime="text/html",
            source_bytes=4700,
            refetchable=True,
            is_amendment=False,
            converter_id="html",
            converter_version="1.0",
            markdown_sha256="b" * 64,
            page_count=None,
        )
        pdf_doc = DocumentRecord(
            document_id="doc-asx-pdf",
            source_key="acme-asx",
            adapter=SourceAdapter.ASX,
            external_id="03127190",
            form_type="Presentation",
            form_family=FormFamily.PRESENTATION,
            title="Results Presentation",
            filing_date="2026-08-20",
            period_end=None,
            language="en",
            source_url="https://cdn-api.markitdigital.com/file/example.pdf",
            source_sha256="c" * 64,
            source_mime="application/pdf",
            source_bytes=500_000,
            refetchable=True,
            is_amendment=False,
            converter_id="pdf",
            converter_version="1.0",
            markdown_sha256="d" * 64,
            page_count=12,
        )
        with store.transaction():
            store.upsert_document(gate_doc)
            store.replace_sections(
                "doc-asx-gate",
                [
                    ExtractedSection(
                        locator="section:main",
                        title="Access to this site",
                        ordinal=0,
                        markdown="## Access to this site\nGeneral Conditions apply for commercial purpose.",
                        ocr_used=False,
                    )
                ],
            )
            store.upsert_document(pdf_doc)
            store.replace_sections(
                "doc-asx-pdf",
                [
                    ExtractedSection(
                        locator="page:1",
                        title="Page 1",
                        ordinal=0,
                        markdown="Results Presentation",
                        ocr_used=False,
                    )
                ],
            )

        dry = store.repair_asx_gate_documents(source_key="acme-asx", dry_run=True)
        assert dry["matched"] == 1
        assert dry["deleted"] == 0

        res = store.repair_asx_gate_documents(source_key="acme-asx", dry_run=False)
        assert res["deleted"] == 1
        remaining = [
            r[0] for r in store.conn.execute("SELECT document_id FROM documents").fetchall()
        ]
        assert remaining == ["doc-asx-pdf"]
    finally:
        store.close()


def test_pdf_statements_hkex_multipage_unlabeled_subtotals_and_stitch() -> None:
    pnl_page = """<!-- page: 13 -->
CONSOLIDATED STATEMENT OF PROFIT OR LOSS
For the year ended December 31, 2025
                                              Notes   Year ended December 31,
                                                            2025         2024
                                                        USD ’000     USD ’000

REVENUE                                        3          79,038       30,523
Cost of sales                                            (58,959)     (26,785)
Gross profit                                              20,079        3,738
Research and development expenses                       (252,771)    (188,979)
LOSS BEFORE TAX                                4        (232,692)    (185,241)
Income tax expense                             5               –            –
LOSS FOR THE YEAR                                       (232,692)    (185,241)
"""
    bs_p1 = """<!-- page: 14 -->
CONSOLIDATED STATEMENT OF FINANCIAL POSITION
As at December 31, 2025
                                                        31 December   31 December
                                                               2025          2024
                                                 Note      USD ’000      USD ’000
Non-current assets
Property, plant and equipment                      7          6,945         7,402
Intangible assets                                  8            225           267

                                                              7,170         7,669

Current assets
Trade receivables                                  9         16,244        27,007
Cash and cash equivalents                         10        357,617       393,338

                                                            373,861       420,345
"""
    bs_p2 = """<!-- page: 15 -->
CONSOLIDATED STATEMENT OF FINANCIAL POSITION
As at December 31, 2025
                                                        31 December   31 December
                                                               2025          2024
                                                 Note      USD ’000      USD ’000
Current liabilities
Trade payables                                    11         10,000        15,000
Other payables                                    12          5,000         5,000

                                                             15,000        20,000

Net current assets                                          358,861       400,345
Total assets less current liabilities                       366,031       408,014
Non-current liabilities
Lease liabilities                                 13          3,584         4,064

                                                              3,584         4,064

Net assets                                                  362,447       403,950

Capital and reserves
Share capital                                     14              –*            –*
Reserves                                                    362,447       403,950

Total equity                                                362,447       403,950
"""
    tree_fy25 = extract_pdf_statement_tree(
        [("page:13", pnl_page), ("page:14", bs_p1), ("page:15", bs_p2)],
        document_id="doc-fy25",
        source_key="acme-hk",
        form_type="Annual Report",
        form_family="annual_report",
        filing_date="2026-04-20",
        period_end="2025-12-31",
    )
    assert tree_fy25 is not None
    assert "pnl" in tree_fy25["statements"]
    assert "bs" in tree_fy25["statements"]

    # Verify unlabeled subtotals synthesized and signed BS identities tied
    bs_concepts = {r["concept"] for r in tree_fy25["statements"]["bs"]["rows"]}
    assert "pdf:bs:total_non_current_assets" in bs_concepts
    assert "pdf:bs:total_current_assets" in bs_concepts
    assert "pdf:bs:net_current_assets" in bs_concepts
    assert "pdf:bs:net_assets" in bs_concepts

    # Half-year interim report with sign-flipped labels ("Profit for the period")
    pnl_h1 = """<!-- page: 54 -->
Interim Consolidated Statement of Profit or Loss
For the six months ended 30 June 2026 – unaudited
                                                      Six months ended 30 June
                                                             2026         2025
                                                Note     USD ’000     USD ’000
Revenue                                           3       106,303       27,456
Cost of revenue                                           (10,338)      (4,437)
Gross profit                                               95,965       23,019
Research and development expenses                         (49,328)     (35,571)
Profit (loss) before tax                          4        46,637      (12,552)
Income tax expense                                5          (279)         (41)
Profit (loss) for the period                               46,358      (12,593)
"""
    tree_h1 = extract_pdf_statement_tree(
        [("page:54", pnl_h1)],
        document_id="doc-h1-26",
        source_key="acme-hk",
        form_type="Interim Report",
        form_family="interim_report",
        filing_date="2026-08-26",
        period_end="2026-06-30",
    )
    assert tree_h1 is not None

    # Stitch annual + quarterly/interim and verify precision tie-out & unified subtotal rows
    stitched_ann = stitch_as_reported_statement(
        [tree_fy25, tree_h1], statement="pnl", periodicity="annual"
    )
    assert stitched_ann["periods"] == ["FY2025", "FY2024"]
    assert stitched_ann["period_meta"]["FY2025"]["tie_out"] == "pass"

    stitched_q = stitch_as_reported_statement(
        [tree_fy25, tree_h1], statement="pnl", periodicity="quarterly"
    )
    assert stitched_q["periods"] == ["2026-H1 (6M)", "2025-H1 (6M)"]
    assert stitched_q["period_meta"]["2026-H1 (6M)"]["tie_out"] == "pass"

    stitched_int = stitch_as_reported_statement(
        [tree_fy25, tree_h1], statement="pnl", periodicity="interim"
    )
    net_rows = [r for r in stitched_int["rows"] if r["concept"] == "pdf:pnl:net_profit_loss"]
    assert len(net_rows) == 1
    assert set(net_rows[0]["values"].keys()) == {"2026-H1 (6M)", "FY2025", "2025-H1 (6M)", "FY2024"}
    assert net_rows[0]["values"]["FY2025"]["locator"] == "page:13"


def test_pdf_statements_6col_and_ifrs_selection() -> None:
    prc_page = """<!-- page: 5 -->
Consolidated Income Statement (Prepared in accordance with PRC GAAP)
Unit: Yuan
                                                2026         2025
Revenue                                   100,000.50    80,000.25
Cost of sales                             (60,000.00)  (50,000.00)
Gross profit                               40,000.50    30,000.25
"""
    ifrs_6col = """<!-- page: 7 -->
Consolidated Statement of Profit or Loss (IFRS)
For the nine months ended September 30, 2026
                           Continuing operations     Discontinued operations          Total
                              2026        2025           2026        2025        2026        2025
                           RMB’000     RMB’000        RMB’000     RMB’000     RMB’000     RMB’000
Revenue                     50,000      40,000          1,000         500      51,000      40,500
Cost of sales              (20,000)    (15,000)          (400)       (200)    (20,400)    (15,200)
Gross profit                30,000      25,000            600         300      30,600      25,300
Administrative expenses     (5,000)     (4,000)             –        (100)     (5,000)     (4,100)
Operating profit (loss)     25,000      21,000            600         200      25,600      21,200
"""
    tree = extract_pdf_statement_tree(
        [("page:5", prc_page), ("page:7", ifrs_6col)],
        document_id="doc-q3",
        source_key="acme-q3",
        form_type="Quarterly Report",
        form_family="quarterly_report",
        filing_date="2026-10-26",
        period_end="2026-09-30",
    )
    assert tree is not None
    pnl = tree["statements"]["pnl"]
    assert pnl["source_scale"] == 1000.0
    rev_row = next(r for r in pnl["rows"] if r["concept"] == "pdf:pnl:revenue")
    # Selected the rightmost Total pair (51,000 / 40,500 * 1000)
    assert [v["val"] for v in rev_row["values"]] == [51_000_000.0, 40_500_000.0]


def test_databook_balance_sheet_tree_and_segment_isolation() -> None:
    wb = openpyxl.Workbook()
    ws_grp = wb.active
    ws_grp.title = "Group"
    ws_grp.append(["Bank Group - Q3 2026", "", ""])
    ws_grp.append(["€m", "FY 2025", "Q3 2026"])
    ws_grp.append(["Total revenues", 12000.0, 3200.0])
    ws_grp.append(["o/w Net interest income", 8200.0, 2100.0])

    ws_seg = wb.create_sheet("PSBC")
    ws_seg.append(["PSBC Segment", "", ""])
    ws_seg.append(["€m", "FY 2025", "Q3 2026"])
    ws_seg.append(["Total revenues", 4000.0, 1000.0])

    ws_bs = wb.create_sheet("BalanceSheet")
    ws_bs.append(["Bank Group - Q3 2026", "", ""])
    ws_bs.append(["€m", "2025-12-31", "2026-09-30"])
    ws_bs.append(["Assets", None, None])
    ws_bs.append(["Cash reserve", 60000.0, 62000.0])
    ws_bs.append(["Financial Assets - Amortised Cost", 330000.0, 352000.0])
    ws_bs.append(["Loans and advances", 296000.0, 314000.0])
    ws_bs.cell(row=6, column=1).alignment = Alignment(indent=1)
    ws_bs.append(["Debt securities", 34000.0, 38000.0])
    ws_bs.cell(row=7, column=1).alignment = Alignment(indent=1)
    ws_bs.append(["Financial Assets - Fair value OCI", 70000.0, 62000.0])
    ws_bs.append(["Debt securities", 70000.0, 62000.0])
    ws_bs.cell(row=9, column=1).alignment = Alignment(indent=1)
    ws_bs.append(["Total Assets", 460000.0, 476000.0])
    ws_bs.cell(row=10, column=1).font = Font(bold=True)

    buf = io.BytesIO()
    wb.save(buf)
    xlsx_bytes = buf.getvalue()

    # Segment sheet PSBC must be excluded when consolidated Group exists
    tmpl, mapping = infer_default_databook_mapping(xlsx_bytes)
    assert tmpl == "bank"
    assert "Group" in mapping["sheets"]
    assert "PSBC" not in mapping["sheets"]

    # BalanceSheet Contract A tree disambiguates repeated "Debt securities" and ties out
    tree = extract_databook_balance_sheet_tree(
        xlsx_bytes,
        document_id="doc-db-q3",
        source_key="acme-bank",
        filing_date="2026-11-05",
    )
    assert tree is not None
    bs = tree["statements"]["bs"]
    concepts = [r["concept"] for r in bs["rows"] if not r["is_abstract"]]
    assert len(concepts) == len(set(concepts))
    debt_concepts = [c for c in concepts if "debt-securities" in c]
    assert len(debt_concepts) == 2
    assert len(bs["calculations"]) >= 2

    stitched = stitch_as_reported_statement([tree], statement="bs", periodicity="quarterly")
    assert stitched["periods"] == ["2026-Q3", "2025-Q4"]
    assert stitched["period_meta"]["2026-Q3"]["tie_out"] == "pass"


def test_pdf_minimax_style_bs_nil_dash_dates_footer_and_page2_guard() -> None:
    """Fail-first repro for MiniMax-style 2-page BS: nil-dash spacing, dates, footer, page-2-only guard."""
    bs_p1 = """<!-- page: 103 -->
CONSOLIDATED STATEMENT OF FINANCIAL POSITION
As at 31 December 2025 2024
                                          Note      USD ’000     USD ’000
Non-current assets
Property, plant and equipment               16         5,000        4,000
Financial assets at fair value through
  other comprehensive income                17         6,000        4,000
Intangible assets                           18                   –           147,444
Total non-current assets                              11,000      155,444

Current assets
Trade receivables                           19        10,000       20,000
Cash and cash equivalents                   20       100,000       80,000
Total current assets                                 110,000      100,000
Total assets                                         121,000      255,444
ACME GROUP INC. Annual Report 2025     103
"""
    bs_p2 = """<!-- page: 104 -->
CONSOLIDATED STATEMENT OF FINANCIAL POSITION (continued)
As at 31 December 2025 2024
                                          Note      USD ’000     USD ’000
Current liabilities
Trade payables                              21        15,000       25,000
Other payables                              22        10,000       15,000
Total current liabilities                             25,000       40,000
Net current assets                                    85,000       60,000
Total assets less current liabilities                 96,000      215,444
Non-current liabilities
Lease liabilities                           23         5,000       11,444
Total non-current liabilities                          5,000       11,444
Net assets                                            91,000      204,000

Equity
Share capital                               24         1,000        1,000
Reserves                                              90,000      203,000
Total equity                                          91,000      204,000
ACME GROUP INC. Annual Report 2025     104
"""
    tree = extract_pdf_statement_tree(
        [("page:103", bs_p1), ("page:104", bs_p2)],
        document_id="doc-minimax-bs",
        source_key="acme-hk",
        form_type="Annual Report",
        form_family="annual_report",
        filing_date="2026-04-20",
        period_end="2025-12-31",
    )
    assert tree is not None
    assert tree["extractor_version"] == "pdf-layout-11"
    bs = tree["statements"]["bs"]
    by_concept = {r["concept"]: r for r in bs["rows"] if not r["is_abstract"]}

    # Nil dash "17                   –           147,444" must parse as 0.0 and +147,444,000.0 (not -147,444,000.0)
    intang = next(r for r in bs["rows"] if "Intangible assets" in r["label"])
    assert [v["val"] for v in intang["values"]] == [0.0, 147_444_000.0]
    assert [v["end"] for v in intang["values"]] == ["2025-12-31", "2024-12-31"]

    # Full assets + liabilities + equity present; footer not captured as a row
    assert "pdf:bs:total_assets" in by_concept
    assert "pdf:bs:total_current_liabilities" in by_concept
    assert "pdf:bs:total_equity" in by_concept
    assert not any("Annual Report" in r["label"] for r in bs["rows"])

    stitched = stitch_as_reported_statement([tree], statement="bs", periodicity="annual")
    assert stitched["periods"] == ["FY2025", "FY2024"]
    assert stitched["period_meta"]["FY2025"]["tie_out"] == "pass"
    assert stitched["period_meta"]["FY2024"]["tie_out"] == "pass"

    # Page-2-only (continued / liabilities+equity without assets) must be rejected
    page2_only = extract_pdf_statement_tree(
        [("page:104", bs_p2)],
        document_id="doc-minimax-p2-only",
        source_key="acme-hk",
        form_type="Annual Report",
        form_family="annual_report",
        filing_date="2026-04-20",
        period_end="2025-12-31",
    )
    assert page2_only is None

    # Even without "(continued)" in the heading, a liabilities+equity-only BS page must be rejected
    bs_p2_no_cont = bs_p2.replace(" (continued)", "")
    page2_no_cont = extract_pdf_statement_tree(
        [("page:104", bs_p2_no_cont)],
        document_id="doc-minimax-p2-nocont",
        source_key="acme-hk",
        form_type="Annual Report",
        form_family="annual_report",
        filing_date="2026-04-20",
        period_end="2025-12-31",
    )
    assert page2_no_cont is None


def test_pdf_wuxi_style_q3_q1_dates_duration_and_casbe_prefixes() -> None:
    """Fail-first repro for WuXi-style Q3/Q1 headers (9M/3M, no day-20 bug) and CASBE prefix stripping."""
    from filings_library.statement_tieout import canonical_statement_concept

    assert canonical_statement_concept("pnl", "", "I. Total revenue") == "pdf:pnl:revenue"
    assert canonical_statement_concept("pnl", "", "I. Total operating revenue") == "pdf:pnl:revenue"
    assert (
        canonical_statement_concept("pnl", "", "Including: Operating revenue") == "pdf:pnl:revenue"
    )
    assert canonical_statement_concept("pnl", "", "II. Total cost") == "pdf:pnl:cost_of_revenue"
    assert (
        canonical_statement_concept("pnl", "", "Including: Operating costs")
        == "pdf:pnl:cost_of_revenue"
    )
    assert (
        canonical_statement_concept("pnl", "", "III. Operating profit")
        == "pdf:pnl:operating_profit_loss"
    )
    assert (
        canonical_statement_concept("pnl", "", "IV. Total profit")
        == "pdf:pnl:profit_loss_before_tax"
    )
    assert canonical_statement_concept("pnl", "", "V. Net profit") == "pdf:pnl:net_profit_loss"

    q3_pnl = """<!-- page: 8 -->
Consolidated Income Statement
January to September 2025
Unit: RMB’000
                                                2025         2024
I. Total operating revenue                   100,000       80,000
II. Total cost                               (60,000)     (50,000)
III. Operating profit                         40,000       30,000
Add: Non-operating income                      2,000        1,000
IV. Total profit                              42,000       31,000
Less: Income tax expense                      (7,000)      (5,000)
V. Net profit                                 35,000       26,000
"""
    tree_q3 = extract_pdf_statement_tree(
        [("page:8", q3_pnl)],
        document_id="doc-wuxi-q3",
        source_key="acme-cn",
        form_type="Third Quarterly Report",
        form_family="quarterly_report",
        filing_date="2025-10-28",
    )
    assert tree_q3 is not None
    pnl_q3 = tree_q3["statements"]["pnl"]
    assert pnl_q3["unit"] == "CNY"
    rev_q3 = next(r for r in pnl_q3["rows"] if r["concept"] == "pdf:pnl:revenue")
    assert [(v["end"], v["duration"]) for v in rev_q3["values"]] == [
        ("2025-09-30", "9M"),
        ("2024-09-30", "9M"),
    ]
    assert any(r["concept"] == "pdf:pnl:net_profit_loss" for r in pnl_q3["rows"])

    q1_pnl = """<!-- page: 6 -->
Consolidated Income Statement
First Quarterly Report - March 2026
Unit: RMB’000
                                                2026         2025
I. Total operating revenue                    30,000       25,000
II. Total cost                               (18,000)     (15,000)
III. Operating profit                         12,000       10,000
"""
    tree_q1 = extract_pdf_statement_tree(
        [("page:6", q1_pnl)],
        document_id="doc-wuxi-q1",
        source_key="acme-cn",
        form_type="First Quarterly Report",
        form_family="quarterly_report",
        filing_date="2026-04-28",
    )
    assert tree_q1 is not None
    pnl_q1 = tree_q1["statements"]["pnl"]
    assert pnl_q1["unit"] == "CNY"
    rev_q1 = next(r for r in pnl_q1["rows"] if r["concept"] == "pdf:pnl:revenue")
    assert [(v["end"], v["duration"]) for v in rev_q1["values"]] == [
        ("2026-03-31", "3M"),
        ("2025-03-31", "3M"),
    ]


def test_pdf_condensed_consolidated_interim_statement_headings() -> None:
    """ASX half-year PDFs using 'Condensed Consolidated Interim Statement of ...' extract cleanly."""
    pnl_page = """<!-- page: 8 -->
Acme Holdings Limited and its Controlled Entities
Condensed Consolidated Interim Statement of Profit or Loss and Other Comprehensive Income
For the six months ended 31 December 2025
                                                        31 December   31 December
                                                               2025          2024
                                                              $'000         $'000
Revenue                                                     420,800       380,200
Cost of sales                                              (310,500)     (285,100)
Gross profit                                                110,300        95,100
Operating expenses                                          (60,300)      (55,100)
Profit before tax                                            50,000        40,000
Income tax expense                                          (15,000)      (12,000)
Profit for the period                                        35,000        28,000
"""
    bs_page = """<!-- page: 10 -->
Acme Holdings Limited and its Controlled Entities
Condensed Consolidated Interim Statement of Financial Position
As at 31 December 2025
                                                        31 December       30 June
                                                               2025          2025
                                                              $'000         $'000
Current assets
Cash and cash equivalents                                    80,000        70,000
Trade receivables                                           120,000       110,000
Total current assets                                        200,000       180,000
Non-current assets
Property, plant and equipment                               600,000       570,000
Total non-current assets                                    600,000       570,000
Total assets                                                800,000       750,000
Current liabilities
Trade payables                                              100,000        90,000
Total current liabilities                                   100,000        90,000
Non-current liabilities
Borrowings                                                  300,000       295,000
Total non-current liabilities                               300,000       295,000
Total liabilities                                           400,000       385,000
Net assets                                                  400,000       365,000
Equity
Total equity                                                400,000       365,000
"""
    tree = extract_pdf_statement_tree(
        [("page:8", pnl_page), ("page:10", bs_page)],
        document_id="doc-asx-h1",
        source_key="acme-asx",
        form_type="Interim Report",
        form_family="interim_report",
        filing_date="2026-02-19",
        period_end="2025-12-31",
        fy_end_month=6,
        default_currency="AUD",
    )
    assert tree is not None
    assert "pnl" in tree["statements"]
    assert "bs" in tree["statements"]
    assert tree["statements"]["pnl"]["unit"] == "AUD"


def test_pdf_hkex_offering_mixed_duration_fy_only_and_guards() -> None:
    """HKEX GLOBAL OFFERING Appendix I mixed-duration (12M+9M/6M/8M) emits audited FY only,
    strips Cyrillic dot leaders, stops before Company BS / Changes in Deficits / Notes,
    handles tight 5-col nil dashes, wrapped section headers, and prevents offering 80% veto.
    """
    from filings_library.statement_stitcher import stitch_as_reported_statement
    from filings_library.tree_projection import project_statement_tree_observations

    toc_page = (
        "page:9",
        "CONTENTS\nAPPENDIX I  ACCOUNTANT'S REPORT . . . . . . . . . . . . . . . I-1\n",
    )
    summary_decoy = (
        "page:29",
        """SUMMARY
CONSOLIDATED STATEMENTS OF PROFIT OR LOSS
                               Year ended 31 December
                                   2023       2024
                                USD'000    USD'000
Revenue                           3,460     30,523
Gross profit                        100      3,738
Loss for the year              (269,246)  (465,238)
""",
    )
    app1_pnl = (
        "page:542",
        """APPENDIX I                                                            ACCOUNTANT’S REPORT
CONSOLIDATED STATEMENTS OF PROFIT OR LOSS
                                                                                             Nine months ended
                                                     Year ended 31 December                    30 September
                                         Notes    2022          2023          2024            2024         2025
                                                 USD’000       USD’000       USD’000        USD’000       USD’000
                                                                                           (unaudited)
REVENUE\u045e \u045e \u045e \u045e \u045e \u045e           5                –      3,460       30,523          19,454       53,437
Cost of sales\u045e \u045e \u045e \u045e                        –     (4,314)     (26,785)        (18,944)     (40,961)
Gross (loss)/profit \u045e \u045e                           –      (854)        3,738              510      12,476
Operating expenses \u045e \u045e                    (73,728)   (268,392)    (468,976)       (304,852)    (524,489)
(Loss) profit before tax \u045e                (73,728)   (269,246)    (465,238)       (304,342)    (512,013)
Income tax expense                              –          –            –               –            –
LOSS FOR THE YEAR/PERIOD \u045e                (73,728)   (269,246)    (465,238)       (304,342)    (512,013)
Other
comprehensive
income for the year                             10         20           30              40           50
– I-5 –
""",
    )
    app1_bs_p1 = (
        "page:544",
        """APPENDIX I                                                                  ACCOUNTANT’S REPORT
CONSOLIDATED STATEMENTS OF FINANCIAL POSITION
                                                                                                              As at
                                                                           As at 31 December              30 September
                                                      Notes        2022          2023           2024          2025
                                                                 USD’000       USD’000         USD’000      USD’000
NON-CURRENT ASSETS
Property and equipment \u045e \u045e                   13               150          500            700           800
Intangible assets \u045e \u045e                        14                50          200            300           400
Total non-current assets                                      200          700          1,000         1,200
CURRENT ASSETS
Trade receivables \u045e \u045e                        17               200          300            500           800
Cash and cash equivalents \u045e                  18               600        1,000          1,500         2,000
Total current assets                                          800        1,300          2,000         2,800
Total assets                                                1,000        2,000          3,000         4,000
CURRENT LIABILITIES
Trade payables                                                300          500            700           900
Total current liabilities                                     300          500            700           900
""",
    )
    app1_bs_p2 = (
        "page:545",
        """APPENDIX I                                                                  ACCOUNTANT’S REPORT
CONSOLIDATED STATEMENTS OF FINANCIAL POSITION (continued)
NON-CURRENT
LIABILITIES
Lease liabilities                                             100          200            300           400
Total non-current liabilities                                 100          200            300           400
Total liabilities                                             400          700          1,000         1,300
DEFICIT
Share capital                                                 600        1,300          2,000         2,700
TOTAL EQUITY - DEFICIT                                        600        1,300          2,000         2,700
""",
    )
    company_bs_decoy = (
        "page:546",
        """APPENDIX I                                                                  ACCOUNTANT’S REPORT
STATEMENTS OF FINANCIAL POSITION OF THE COMPANY
                                                                           As at 31 December              30 September
                                                      Notes        2022          2023           2024          2025
                                                                 USD’000       USD’000         USD’000      USD’000
Total assets                                                   10           20             30            40
Total equity                                                   10           20             30            40
""",
    )
    app1_cf = (
        "page:550",
        """APPENDIX I                                                                  ACCOUNTANT’S REPORT
CONSOLIDATED STATEMENTS OF CASH FLOWS
                                                                                                      Nine months ended
                                                           Year ended 31 December                       30 September
                                                Notes    2022           2023           2024            2024          2025
                                                        USD’000        USD’000        USD’000        USD’000        USD’000
Operating activities
Cash used in operations                                   (110)          (210)          (310)          (160)         (260)
Interest received                                           10             10             10             10            10
Net cash used in operating activities                     (100)          (200)          (300)          (150)         (250)
Investing activities
Purchase of equipment                           21(a)(i)    -            - 114,603        50           100
Proceeds from disposals                                     -            -       0        10            20
Net cash from investing activities                          -            - 114,603        60           120
""",
    )
    notes_page = (
        "page:554",
        """APPENDIX I                                                                  ACCOUNTANT’S REPORT
II    NOTES TO THE HISTORICAL FINANCIAL INFORMATION
1. CORPORATE INFORMATION
""",
    )

    tree = extract_pdf_statement_tree(
        [
            toc_page,
            summary_decoy,
            app1_pnl,
            app1_bs_p1,
            app1_bs_p2,
            company_bs_decoy,
            app1_cf,
            notes_page,
        ],
        document_id="doc-hkex-offering-test",
        source_key="acme-hk",
        form_type="Listing Documents - [Offer for Subscription]",
        form_family="offering",
        filing_date="2025-12-31",
        fy_end_month=12,
    )
    assert tree is not None
    assert set(tree["statements"].keys()) == {"pnl", "bs", "cf"}

    # Only audited FY columns emitted (no 9M / Sep-30 stubs leaking into half-year period_scheme)
    pnl_ends = sorted(
        {(v["end"], v["duration"]) for r in tree["statements"]["pnl"]["rows"] for v in r["values"]}
    )
    assert pnl_ends == [("2022-12-31", "12M"), ("2023-12-31", "12M"), ("2024-12-31", "12M")]
    bs_ends = sorted(
        {(v["end"], v["duration"]) for r in tree["statements"]["bs"]["rows"] for v in r["values"]}
    )
    assert bs_ends == [
        ("2022-12-31", "instant"),
        ("2023-12-31", "instant"),
        ("2024-12-31", "instant"),
    ]

    # Dot leaders stripped, OCI wrapped stop worked, Company BS was NOT swallowed
    pnl_labels = [r["label"] for r in tree["statements"]["pnl"]["rows"] if not r["is_abstract"]]
    assert all("\u045e" not in lbl for lbl in pnl_labels)
    assert not any("comprehensive" in lbl.lower() for lbl in pnl_labels)
    bs_total_assets = [
        r for r in tree["statements"]["bs"]["rows"] if r["concept"] == "pdf:bs:total_assets"
    ]
    assert len(bs_total_assets) == 1

    # Tight 5-col nil-dash on CF Investing was NOT merged into -114,603
    cf_inv = [
        r for r in tree["statements"]["cf"]["rows"] if r["concept"] == "pdf:cf:investing_cash_flow"
    ]
    assert len(cf_inv) == 1
    assert [v["val"] for v in cf_inv[0]["values"]] == [0.0, 0.0, 114603000.0]

    # Projected Standardized observations include net_income, gross_profit, total_equity, long_term_debt (NOT short_term_debt)
    obs = project_statement_tree_observations(tree, fy_end_month=12, period_scheme="half-year")
    fy24_metrics = {
        o["metric_key"]: o["value"]
        for o in obs
        if o["fiscal_year"] == 2024 and o["fiscal_period"] == "FY"
    }
    assert fy24_metrics["revenue"] == 30523000.0
    assert fy24_metrics["gross_profit"] == 3738000.0
    assert fy24_metrics["net_income"] == -465238000.0
    assert fy24_metrics["stockholders_equity"] == 2000000.0
    assert fy24_metrics.get("long_term_debt") == 300000.0
    assert "short_term_debt" not in fy24_metrics
    assert not any(o["fiscal_year"] == 2025 for o in obs)

    # As-Reported stitcher: post-IPO annual_report wins on overlapping FY2024 even if offering has more rows
    post_ipo_ar = {
        "schema_version": 1,
        "source_method": "pdf_layout",
        "document_id": "doc-ar-2025",
        "source_key": "acme-hk",
        "form_type": "Annual Report",
        "form_family": "annual_report",
        "filing_date": "2026-04-28",
        "period_end": "2025-12-31",
        "statements": {
            "pnl": {
                "title": "Consolidated Statement of Profit or Loss",
                "unit": "USD",
                "source_scale": 1000.0,
                "source_decimals": 0,
                "rows": [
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
                                "val": 90000000.0,
                                "unit": "USD",
                            },
                            {
                                "end": "2024-12-31",
                                "duration": "12M",
                                "val": 31000000.0,
                                "unit": "USD",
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
                                "val": -50000000.0,
                                "unit": "USD",
                            },
                            {
                                "end": "2024-12-31",
                                "duration": "12M",
                                "val": -27000000.0,
                                "unit": "USD",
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
                                "val": 40000000.0,
                                "unit": "USD",
                            },
                            {
                                "end": "2024-12-31",
                                "duration": "12M",
                                "val": 4000000.0,
                                "unit": "USD",
                            },
                        ],
                    },
                    {
                        "concept": "pdf:pnl:net_profit_loss",
                        "label": "Loss for the year",
                        "depth": 0,
                        "is_abstract": False,
                        "is_total": True,
                        "parent_concept": "",
                        "values": [
                            {
                                "end": "2025-12-31",
                                "duration": "12M",
                                "val": -200000000.0,
                                "unit": "USD",
                            },
                            {
                                "end": "2024-12-31",
                                "duration": "12M",
                                "val": -465000000.0,
                                "unit": "USD",
                            },
                        ],
                    },
                ],
                "calculations": [],
            }
        },
    }
    stitched = stitch_as_reported_statement(
        [tree, post_ipo_ar], statement="pnl", periodicity="annual"
    )
    assert stitched["periods"] == ["FY2025", "FY2024", "FY2023", "FY2022"]
    assert stitched["period_meta"]["FY2024"]["document_id"] == "doc-ar-2025"
    assert stitched["period_meta"]["FY2023"]["document_id"] == "doc-hkex-offering-test"


_SYNTHETIC_BANK_BS_BODY = """\
ASSETS
Cash and balances at central banks                        10,000           12,000            9,000
Loans and advances to customers                           90,000           84,000           79,000
TOTAL ASSETS                                             100,000           96,000           88,000
LIABILITIES
Deposits from customers                                   82,000           79,000           73,000
Debt securities issued                                     8,000            8,000            7,000
TOTAL LIABILITIES                                         90,000           87,000           80,000
EQUITY
Share capital                                              4,000            4,000            4,000
Reserves and retained earnings                             6,000            5,000            4,000
TOTAL EQUITY                                              10,000            9,000            8,000
TOTAL LIABILITIES AND EQUITY                             100,000           96,000           88,000
"""


def test_pdf_interim_bs_three_column_x_aligned_layouts() -> None:
    """3-col interim bank BS with multi-date title: 9M stacked, 1H mixed, and 1Q 2-digit year."""
    layouts = [
        (
            "9M",
            "2026-11-05",
            "2026-09-30",
            """<!-- page: 30 -->
                                    EXAMPLE COMMERCIAL BANK
                   INTERIM CONDENSED CONSOLIDATED BALANCE SHEET
                AS AT 30 SEPTEMBER 2026 AND 2025 AND 31 DECEMBER 2025
                                                                                      thousand EUR
                                                      30 September     31 December    30 September
                                                              2026            2025            2025
"""
            + _SYNTHETIC_BANK_BS_BODY,
            ["2026-09-30", "2025-12-31", "2025-09-30"],
        ),
        (
            "1H",
            "2026-08-05",
            "2026-06-30",
            """<!-- page: 29 -->
                                    EXAMPLE COMMERCIAL BANK
                   INTERIM CONDENSED CONSOLIDATED BALANCE SHEET
                    AS AT 30 JUNE 2026 AND 2025 AND 31 DECEMBER 2025
                                                                                      thousand EUR
                                                                       31 December
                                                      30 June 2026            2025    30 June 2025
"""
            + _SYNTHETIC_BANK_BS_BODY,
            ["2026-06-30", "2025-12-31", "2025-06-30"],
        ),
        (
            "1Q",
            "2026-05-15",
            "2026-03-31",
            """<!-- page: 25 -->
                                    EXAMPLE COMMERCIAL BANK
                   INTERIM CONDENSED CONSOLIDATED BALANCE SHEET
                   AS AT 31 MARCH 2026 AND 2025 AND 31 DECEMBER 2025
                                                                                      thousand EUR
                                                                       31 December
                                                       31 March 26            2025   31 March 2025
"""
            + _SYNTHETIC_BANK_BS_BODY,
            ["2026-03-31", "2025-12-31", "2025-03-31"],
        ),
    ]

    for tag, filing_date, period_end, page_text, expected_ends in layouts:
        tree = extract_pdf_statement_tree(
            [("page:25", page_text)],
            document_id=f"doc-bank-{tag}",
            source_key="example-bank",
            form_type="Interim Report",
            form_family="interim_report",
            filing_date=filing_date,
            period_end=period_end,
            fy_end_month=12,
        )
        assert tree is not None, f"{tag} failed to extract"
        bs = tree["statements"]["bs"]
        by_concept = {r["concept"]: r for r in bs["rows"] if not r["is_abstract"]}

        # Every balanced row must pair col 1 (middle) with 2025-12-31 and col 2 (right) with prior interim
        assert [(v["end"], v["val"]) for v in by_concept["pdf:bs:total_assets"]["values"]] == list(
            zip(expected_ends, [100_000_000.0, 96_000_000.0, 88_000_000.0], strict=True)
        ), f"{tag} total_assets dates/values mismatch"
        assert [
            (v["end"], v["val"]) for v in by_concept["pdf:bs:total_liabilities"]["values"]
        ] == list(zip(expected_ends, [90_000_000.0, 87_000_000.0, 80_000_000.0], strict=True)), (
            f"{tag} total_liabilities dates/values mismatch"
        )
        assert [(v["end"], v["val"]) for v in by_concept["pdf:bs:total_equity"]["values"]] == list(
            zip(expected_ends, [10_000_000.0, 9_000_000.0, 8_000_000.0], strict=True)
        ), f"{tag} total_equity dates/values mismatch"


def test_pdf_interim_bs_ambiguous_headers_fail_closed() -> None:
    """Ambiguous or missing column date headers must fail closed instead of guessing from titles."""
    ambiguous_pages = [
        # 1. Multi-date title only, no column header years
        """<!-- page: 25 -->
                                    EXAMPLE COMMERCIAL BANK
                   INTERIM CONDENSED CONSOLIDATED BALANCE SHEET
                AS AT 30 SEPTEMBER 2026 AND 2025 AND 31 DECEMBER 2025
                                                                                      thousand EUR
"""
        + _SYNTHETIC_BANK_BS_BODY,
        # 2. Middle column missing its stacked day-month header
        """<!-- page: 29 -->
                                    EXAMPLE COMMERCIAL BANK
                   INTERIM CONDENSED CONSOLIDATED BALANCE SHEET
                    AS AT 30 JUNE 2026 AND 2025 AND 31 DECEMBER 2025
                                                                                      thousand EUR
                                                      30 June 2026            2025    30 June 2025
"""
        + _SYNTHETIC_BANK_BS_BODY,
        # 3. Stacked day-month misaligned over an inline-dated column instead of the bare year
        """<!-- page: 29 -->
                                    EXAMPLE COMMERCIAL BANK
                   INTERIM CONDENSED CONSOLIDATED BALANCE SHEET
                    AS AT 30 JUNE 2026 AND 2025 AND 31 DECEMBER 2025
                                                                                      thousand EUR
                                                      31 December
                                                      30 June 2026            2025    30 June 2025
"""
        + _SYNTHETIC_BANK_BS_BODY,
        # 4. Three bare years with a repeated year but only two stacked day-months (middle uncovered)
        """<!-- page: 30 -->
                                    EXAMPLE COMMERCIAL BANK
                   INTERIM CONDENSED CONSOLIDATED BALANCE SHEET
                AS AT 30 SEPTEMBER 2026 AND 2025 AND 31 DECEMBER 2025
                                                                                      thousand EUR
                                                      30 September                    31 December
                                                              2026            2025            2025
"""
        + _SYNTHETIC_BANK_BS_BODY,
        # 5. Stacked day-month floating equidistant between two unresolved columns
        """<!-- page: 30 -->
                                    EXAMPLE COMMERCIAL BANK
                   INTERIM CONDENSED CONSOLIDATED BALANCE SHEET
                AS AT 30 SEPTEMBER 2026 AND 2025 AND 31 DECEMBER 2025
                                                                                      thousand EUR
                                                      30 September         31 December
                                                              2026      2025           2025
"""
        + _SYNTHETIC_BANK_BS_BODY,
    ]

    for idx, page_text in enumerate(ambiguous_pages):
        tree = extract_pdf_statement_tree(
            [("page:25", page_text)],
            document_id=f"doc-ambig-{idx}",
            source_key="example-bank",
            form_type="Interim Report",
            form_family="interim_report",
            filing_date="2026-11-05",
            period_end="2026-09-30",
            fy_end_month=12,
        )
        assert tree is None, f"ambiguous case {idx + 1} should have failed closed"
