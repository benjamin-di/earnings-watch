"""Deterministic unit tests for Phase 2C HTML/Markdown pipe-table statement extraction."""

from __future__ import annotations

from filings_library.html_statements import extract_html_statement_tree
from filings_library.statement_stitcher import stitch_as_reported_statement


def test_html_statements_424b4_mixed_duration_and_continued() -> None:
    md = """
Table of Contents
Acme AI, Inc.
Consolidated Balance Sheets
(In millions, except share amounts which are in thousands, and per share data)

|  | As of December 31, |  | As of September 30, |
| --- | --- | --- | --- |
|  | 2024 | 2025 | 2026 |
|  |  |  | (unaudited) |
| Assets |  |  |  |
| Current assets: |  |  |  |
| Cash and cash equivalents | $ 3,141 | $ 17,388 | $ 95,562 |
| Short-term investments | — | 2,889 | 36,283 |
| Total current assets | 3,141 | 20,277 | 131,845 |
| Property and equipment, net | 19 | 146 | 3,061 |
| Total assets | $ 3,160 | $ 20,423 | $ 134,906 |
| Liabilities and Stockholders' Deficit |  |  |  |
| Accounts payable | $ 333 | $ 2,511 | $ 9,426 |
| Total liabilities | 333 | 2,511 | 9,426 |

Consolidated Balance Sheets (continued)
(In millions)

|  | As of December 31, |  | As of September 30, |
| --- | --- | --- | --- |
|  | 2024 | 2025 | 2026 |
| Additional paid-in capital | 5,000 | 30,000 | 150,000 |
| Accumulated deficit | (2,173) | (12,088) | (24,520) |
| Total stockholders' equity | 2,827 | 17,912 | 125,480 |
| Total liabilities and stockholders' equity | $ 3,160 | $ 20,423 | $ 134,906 |

Consolidated Statements of Operations
(In millions, except share amounts which are in thousands, and per share data)

|  | Year Ended December 31, |  |  | Nine Months Ended September 30, |  |
| --- | --- | --- | --- | --- | --- |
|  | 2023 | 2024 | 2025 | 2025 | 2026 |
|  |  |  |  | (unaudited) |  |
| Revenue | $ 41 | $ 386 | $ 4,585 | $ 2,545 | $ 33,242 |
| Operating expenses: |  |  |  |  |  |
| Compute and infrastructure | 433 | 2,522 | 7,326 | 4,381 | 18,808 |
| Personnel | 95 | 454 | 1,839 | 1,027 | 4,863 |
| Total operating expenses | 528 | 2,976 | 9,165 | 5,408 | 23,671 |
| Operating loss | (487) | (2,590) | (4,580) | (2,863) | 9,571 |
| Interest income | 69 | 106 | 431 | 239 | 2,359 |
| Loss before provision for income taxes | (418) | (2,484) | (4,149) | (2,624) | 11,930 |
| Provision for income taxes | 2 | 1 | 20 | 12 | 417 |
| Net loss | $ (420) | $ (2,485) | $ (4,169) | $ (2,636) | $ 11,513 |
| Net loss per share | $ (1.42) | $ (5.43) | $ (23.04) | $ (13.90) | $ 5.50 |

Consolidated Statements of Cash Flows
(In millions)

|  | Year Ended December 31, |  |  | Nine Months Ended September 30, |  |
| --- | --- | --- | --- | --- | --- |
|  | 2023 | 2024 | 2025 | 2025 | 2026 |
| Cash flows from operating activities: |  |  |  |  |  |
| Net loss | $ (420) | $ (2,485) | $ (4,169) | $ (2,636) | $ 11,513 |
| Stock-based compensation | 29 | 192 | 1,158 | 584 | 3,255 |
| Net cash provided by operating activities | (391) | (2,293) | (3,011) | (2,052) | 14,768 |

Consolidated Statements of Cash Flows (continued)
(In millions)

|  | Year Ended December 31, |  |  | Nine Months Ended September 30, |  |
| --- | --- | --- | --- | --- | --- |
|  | 2023 | 2024 | 2025 | 2025 | 2026 |
| Net increase in cash | (391) | (2,293) | (3,011) | (2,052) | 14,768 |
"""
    tree = extract_html_statement_tree(
        [("section:document", md)],
        document_id="doc-424b4",
        source_key="acme-ai",
        form_type="424B4",
        form_family="offering",
        filing_date="2026-11-19",
    )
    assert tree is not None
    assert set(tree["statements"].keys()) == {"pnl", "bs", "cf"}
    assert tree["statements"]["pnl"]["unit"] == "USD"
    assert tree["statements"]["pnl"]["source_scale"] == 1_000_000.0

    # Stitch Annual view (FY2023..FY2025) and Quarterly view (2026-Q3 9M YTD)
    ann_pnl = stitch_as_reported_statement([tree], statement="pnl", periodicity="annual")
    assert ann_pnl["periods"] == ["FY2025", "FY2024", "FY2023"]
    assert ann_pnl["period_meta"]["FY2025"]["tie_out"] == "pass"

    q_pnl = stitch_as_reported_statement([tree], statement="pnl", periodicity="quarterly")
    assert q_pnl["periods"] == ["2026-Q3 (9M YTD)", "2025-Q3 (9M YTD)"]
    assert q_pnl["period_meta"]["2026-Q3 (9M YTD)"]["tie_out"] == "pass"

    q_bs = stitch_as_reported_statement([tree], statement="bs", periodicity="quarterly")
    assert q_bs["periods"] == ["2026-Q3", "2025-Q4", "2024-Q4"]
    assert q_bs["period_meta"]["2026-Q3"]["tie_out"] == "pass"


def test_html_statements_6k_shifted_spacer_4col_and_expense_magnitude() -> None:
    md = """
Consolidated Interim Statements of Financial Position
September 30, 2026 and December 31, 2025 (Unaudited)

| (In millions of Korean won) | Notes |  | September 30, 2026 |  | December 31, 2025 |
| --- | --- | --- | --- | --- | --- |
| Assets |  |  |  |  |  |
| Current assets |  |  |  |  |  |
| Cash and cash equivalents | 5,6 | W | 38,324,414 | W | 14,923,766 |
| Inventories, net | 8 |  | 19,355,772 |  | 14,289,390 |
|  |  |  | 57,680,186 |  | 29,213,156 |
| Non-current assets |  |  |  |  |  |
| Property, plant and equipment, net | 11 |  | 82,051,924 |  | 77,502,704 |
|  |  |  | 82,051,924 |  | 77,502,704 |
| Total assets |  | W | 139,732,110 | W | 106,715,860 |

Consolidated Interim Statements of Comprehensive Income
Three-month and Nine-month periods ended September 30, 2026 and 2025 (Unaudited)

| (In millions of Korean won, except per share information) |  |  | Period Ended September 30 |  |  |  |  |  |  |  |  |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
|  |  |  | 2026 |  |  |  |  | 2025 |  |  |  |
|  | Notes |  | Three months |  |  | Nine months |  | Three months |  |  | Nine months |
| Revenue | 4,21 | W |  | 104,615,483 | W | 236,510,516 | W |  | 24,448,929 | W | 64,320,022 |
| Cost of sales | 23 |  |  | 14,962,547 |  | 39,186,810 |  |  | 10,419,829 |  | 28,205,607 |
| Gross profit |  |  |  | 89,652,936 |  | 197,323,706 |  |  | 14,029,100 |  | 36,114,415 |
| Selling and administrative expenses | 22 |  |  | 6,319,118 |  | 15,836,997 |  |  | 2,645,710 |  | 8,077,670 |
| Operating profit |  |  |  | 83,333,818 |  | 181,486,709 |  |  | 11,383,390 |  | 28,036,745 |
| Finance income | 24 |  |  | (20,429,273) |  | 62,485,891 |  |  | 4,490,315 |  | 7,833,235 |
| Finance expenses | 24 |  |  | 12,170,116 |  | 18,834,502 |  |  | 1,092,286 |  | 2,965,339 |
| Share of profit (loss) of equity-accounted investees | 10 |  |  | 26,767 |  | (20,133) |  |  | (23,221) |  | (47,018) |
| Profit before income tax |  |  |  | 50,761,196 |  | 225,117,965 |  |  | 14,758,198 |  | 32,857,623 |
| Income tax expense | 26 |  |  | 10,932,907 |  | 50,989,618 |  |  | 2,192,890 |  | 5,110,291 |
| Profit for the period |  | W |  | 39,828,289 | W | 174,128,347 | W |  | 12,565,308 | W | 27,747,332 |
"""
    tree = extract_html_statement_tree(
        [("section:document", md)],
        document_id="doc-6k-q3",
        source_key="acme-kr",
        form_type="FORM 6-K",
        form_family="current_report",
        filing_date="2026-11-16",
    )
    assert tree is not None
    assert "pnl" in tree["statements"]
    assert "bs" in tree["statements"]
    assert tree["statements"]["pnl"]["unit"] == "KRW"

    # Quarterly P&L includes BOTH standalone 3M (2026-Q3) and 9M YTD (2026-Q3 (9M YTD))
    q_pnl = stitch_as_reported_statement([tree], statement="pnl", periodicity="quarterly")
    assert "2026-Q3" in q_pnl["periods"]
    assert "2026-Q3 (9M YTD)" in q_pnl["periods"]
    assert q_pnl["period_meta"]["2026-Q3"]["tie_out"] == "pass"
    assert q_pnl["period_meta"]["2026-Q3 (9M YTD)"]["tie_out"] == "pass"

    # Unlabeled BS section subtotal synthesized and tied
    q_bs = stitch_as_reported_statement([tree], statement="bs", periodicity="quarterly")
    assert q_bs["periods"] == ["2026-Q3", "2025-Q4"]
    assert q_bs["period_meta"]["2026-Q3"]["tie_out"] == "pass"


def test_html_statements_k_ifrs_comprehensive_income_loss_annual_pnl() -> None:
    """K-IFRS 424B4 heading 'Consolidated Statements of Comprehensive Income (Loss)' extracts Annual P&L."""
    md = """
Acme Semi Inc. and Subsidiaries

Consolidated Statements of Comprehensive Income (Loss)

Years ended December 31, 2025, 2024 and 2023

| (In millions of Korean won, except per share information) | Notes | 2025 |  | 2024 |  | 2023 |  |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Revenue | 4 | W | 97,146,675 | W | 66,192,960 | W | 32,765,719 |
| Cost of sales | 26 |  | 38,455,885 |  | 34,364,814 |  | 33,299,167 |
| Gross profit (loss) |  |  | 58,690,790 |  | 31,828,146 |  | (533,448) |
| Selling and administrative expenses | 25 |  | 5,018,834 |  | 3,924,486 |  | 3,446,158 |
| Research and development expenses | 25 |  | 6,465,637 |  | 4,436,341 |  | 3,750,707 |
| Operating profit (loss) |  |  | 47,206,319 |  | 23,467,319 |  | (7,730,313) |
| Profit (loss) before income tax |  |  | 50,465,552 |  | 23,885,350 |  | (11,657,816) |
| Income tax expense (benefits) | 29 |  | 7,517,650 |  | 4,088,448 |  | (2,520,269) |
| Profit (loss) for the year |  | W | 42,947,902 | W | 19,796,902 | W | (9,137,547) |
"""
    tree = extract_html_statement_tree(
        [("section:document", md)],
        document_id="doc-424b4-kr",
        source_key="acme-kr",
        form_type="424B4",
        form_family="offering",
        filing_date="2026-07-10",
    )
    assert tree is not None
    assert "pnl" in tree["statements"]
    assert tree["statements"]["pnl"]["unit"] == "KRW"
    a_pnl = stitch_as_reported_statement([tree], statement="pnl", periodicity="annual")
    assert a_pnl["periods"] == ["FY2025", "FY2024", "FY2023"]
    assert a_pnl["period_meta"]["FY2025"]["tie_out"] == "pass"


def test_html_statements_424b4_merges_annual_and_longer_interim_tables() -> None:
    """When a 424B4 has both audited annual and a longer condensed interim table, both cadences survive."""
    md = """
Acme Semi Inc. and Subsidiaries

Consolidated Statements of Comprehensive Income (Loss)

Years ended December 31, 2025, 2024 and 2023

| (In millions of Korean won, except per share information) | Notes | 2025 |  | 2024 |  | 2023 |  |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Revenue | 4 | W | 97,146,675 | W | 66,192,960 | W | 32,765,719 |
| Cost of sales | 26 |  | 38,455,885 |  | 34,364,814 |  | 33,299,167 |
| Gross profit (loss) |  |  | 58,690,790 |  | 31,828,146 |  | (533,448) |
| Selling and administrative expenses | 25 |  | 5,018,834 |  | 3,924,486 |  | 3,446,158 |
| Research and development expenses | 25 |  | 6,465,637 |  | 4,436,341 |  | 3,750,707 |
| Operating profit (loss) |  |  | 47,206,319 |  | 23,467,319 |  | (7,730,313) |
| Profit (loss) before income tax |  |  | 50,465,552 |  | 23,885,350 |  | (11,657,816) |
| Income tax expense (benefits) | 29 |  | 7,517,650 |  | 4,088,448 |  | (2,520,269) |
| Profit (loss) for the year |  | W | 42,947,902 | W | 19,796,902 | W | (9,137,547) |

Acme Semi Inc. and Subsidiaries

Condensed Consolidated Interim Statements of Comprehensive Income

Three-month periods ended March 31, 2026 and 2025

| (In millions of Korean won, except per share information) | Notes | 2026 |  | 2025 |  |
| --- | --- | --- | --- | --- | --- |
| (Unaudited) |  |  |  |  |  |
| Revenue | 4 | W | 22,000,000 | W | 17,639,100 |
| Cost of sales | 18 |  | 9,000,000 |  | 7,500,000 |
| Gross profit |  |  | 13,000,000 |  | 10,139,100 |
| Selling and administrative expenses | 17 |  | 1,500,000 |  | 1,200,000 |
| Research and development expenses | 17 |  | 1,500,000 |  | 1,500,000 |
| Operating profit |  |  | 10,000,000 |  | 7,439,100 |
| Other operating income | 19 |  | 200,000 |  | 100,000 |
| Profit before income tax |  |  | 10,200,000 |  | 7,539,100 |
| Income tax expense | 20 |  | 2,200,000 |  | 1,539,100 |
| Profit for the period |  | W | 8,000,000 | W | 6,000,000 |
"""
    tree = extract_html_statement_tree(
        [("section:document", md)],
        document_id="doc-424b4-kr-both",
        source_key="acme-kr",
        form_type="424B4",
        form_family="offering",
        filing_date="2026-07-10",
    )
    assert tree is not None
    a_pnl = stitch_as_reported_statement([tree], statement="pnl", periodicity="annual")
    q_pnl = stitch_as_reported_statement([tree], statement="pnl", periodicity="quarterly")
    assert a_pnl["periods"] == ["FY2025", "FY2024", "FY2023"]
    assert a_pnl["period_meta"]["FY2025"]["tie_out"] == "pass"
    assert q_pnl["periods"] == ["2026-Q1", "2025-Q1"]
    assert q_pnl["period_meta"]["2026-Q1"]["tie_out"] == "pass"
