"""Regression tests for v0.37.0 (#26 SEC Uncategorized/(Loss) Income + #25 Italian bank PDF statements)."""

from __future__ import annotations

from filings_library.pdf_statements import extract_pdf_statement_tree
from filings_library.sec_statements import discover_primary_statement_roles


def test_sec_discovers_uncategorized_2021_statements_and_loss_income_short_name() -> None:
    """2021 FilingSummary with MenuCategory='Uncategorized' and '(Loss) Income' short name both match."""
    summary_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <FilingSummary>
      <MyReports>
        <Report>
          <ShortName>Cover Page</ShortName>
          <MenuCategory>Cover</MenuCategory>
          <Role>http://example.com/role/Cover</Role>
        </Report>
        <Report>
          <ShortName>CONSOLIDATED BALANCE SHEETS</ShortName>
          <MenuCategory>Uncategorized</MenuCategory>
          <Role>http://example.com/role/BalanceSheets</Role>
        </Report>
        <Report>
          <ShortName>Consolidated Statements of (Loss) Income (Unaudited)</ShortName>
          <MenuCategory>Statements</MenuCategory>
          <Role>http://example.com/role/Income</Role>
        </Report>
        <Report>
          <ShortName>Consolidated Statements of Cash Flows</ShortName>
          <MenuCategory>Uncategorized</MenuCategory>
          <Role>http://example.com/role/CashFlows</Role>
        </Report>
      </MyReports>
    </FilingSummary>"""

    roles = discover_primary_statement_roles(summary_xml)
    assert roles["bs"]["role"] == "http://example.com/role/BalanceSheets"
    assert roles["pnl"]["role"] == "http://example.com/role/Income"
    assert roles["cf"]["role"] == "http://example.com/role/CashFlows"


def test_sec_prefers_statements_category_over_uncategorized() -> None:
    summary_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <FilingSummary>
      <MyReports>
        <Report>
          <ShortName>Consolidated Balance Sheets</ShortName>
          <MenuCategory>Uncategorized</MenuCategory>
          <Role>http://example.com/role/UncatBS</Role>
        </Report>
        <Report>
          <ShortName>Consolidated Balance Sheets</ShortName>
          <MenuCategory>Statements</MenuCategory>
          <Role>http://example.com/role/StmtBS</Role>
        </Report>
      </MyReports>
    </FilingSummary>"""

    roles = discover_primary_statement_roles(summary_xml)
    assert roles["bs"]["role"] == "http://example.com/role/StmtBS"


def test_italian_bank_pdf_trailing_changes_dotted_dates_memo_and_ci_stop() -> None:
    """Italian bank PDF with `31.12.2025 31.12.2024 Changes amount %`, `a)/b)/of which:`, and CI next page."""
    bs_p1 = (
        "Consolidated financial statements\n\n"
        "      Consolidated balance sheet\n"
        "                                                                                              (millions of euro)\n"
        "      Assets                                                             31.12.2025   31.12.2024     Changes\n"
        "                                                                                                    amount       %\n\n"
        "       10.   Cash and cash equivalents                                       30,000       25,000     5,000     20.0\n"
        "       20.   Financial assets measured at fair value                        170,000      155,000    15,000      9.7\n"
        "             a) financial assets held for trading                            50,000       45,000     5,000     11.1\n"
        "             b) other financial assets                                      120,000      110,000    10,000      9.1\n"
        "       Total assets                                                         200,000      180,000    20,000     11.1\n"
    )
    bs_p2 = (
        "Consolidated financial statements\n\n"
        "Consolidated balance sheet\n"
        "                                                                                              (millions of euro)\n"
        "Liabilities and Shareholders' Equity                                     31.12.2025   31.12.2024     Changes\n"
        "                                                                                                    amount       %\n\n"
        " 10.   Financial liabilities                                                160,000      145,000    15,000     10.3\n"
        " 20.   Shareholders' equity                                                  40,000       35,000     5,000     14.3\n"
        " Total liabilities and shareholders' equity                                 200,000      180,000    20,000     11.1\n"
    )
    pnl_p = (
        "Consolidated financial statements\n\n"
        "      Consolidated income statement\n"
        "                                                                                              (millions of euro)\n"
        "                                                                              2025         2024      Changes\n"
        "                                                                                                    amount       %\n\n"
        "       10.   Interest and similar income                                     27,758       34,602    -6,844    -19.8\n"
        "             of which: interest income effective rate                        25,117       29,438    -4,321    -14.7\n"
        "       20.   Interest and similar expense                                   -10,448      -16,512    -6,064    -36.7\n"
        "       30.   Interest margin                                                 17,310       18,090      -780     -4.3\n"
        "       Basic EPS - Euro                                                        0.53         0.48\n"
    )
    ci_p = (
        "Consolidated financial statements\n\n"
        "      Statement of consolidated comprehensive income\n"
        "                                                                              2025         2024\n"
        "       10.   Net income                                                       9,321        8,666\n"
        "       20.   Other comprehensive income                                         100           50\n"
        "       30.   Total comprehensive income                                       9,421        8,716\n"
    )

    tree = extract_pdf_statement_tree(
        [("page:386", bs_p1), ("page:387", bs_p2), ("page:388", pnl_p), ("page:389", ci_p)],
        document_id="doc-it-25",
        source_key="it-bank",
        form_type="annual_report",
        form_family="annual_report",
        filing_date="2026-04-03",
        period_end="2025-12-31",
    )
    assert tree is not None
    assert "bs" in tree["statements"]
    assert "pnl" in tree["statements"]

    bs_rows = {
        r["label"]: r["values"] for r in tree["statements"]["bs"]["rows"] if not r["is_abstract"]
    }
    assert bs_rows["Total assets"][0]["end"] == "2025-12-31"
    assert bs_rows["Total assets"][0]["val"] == 200_000_000_000.0
    assert bs_rows["Total assets"][1]["end"] == "2024-12-31"
    assert bs_rows["Total assets"][1]["val"] == 180_000_000_000.0

    pnl_rows = {
        " ".join(r["label"].split()): r["values"]
        for r in tree["statements"]["pnl"]["rows"]
        if not r["is_abstract"]
    }
    assert pnl_rows["10. Interest and similar income"][0]["val"] == 27_758_000_000.0
    assert pnl_rows["30. Interest margin"][0]["val"] == 17_310_000_000.0
    # Stopped before Basic EPS and page 389 comprehensive income
    assert not any("comprehensive" in k.lower() or "eps" in k.lower() for k in pnl_rows)
