"""Synthetic fail-first tests for PDF statement heading/scale fixes and pdf_equity evidence."""

from __future__ import annotations

import pytest

from filings_library.pdf_equity import equity_evidence
from filings_library.pdf_statements import (
    PDF_TREE_EXTRACTOR_VERSION,
    _is_bs_continuation_only_page,
    extract_pdf_statement_tree,
)
from filings_library.printed_numbers import detect_currency_and_scale, parse_printed_number

# ---------------------------------------------------------------------------
# Synthetic fixtures (strictly invented names, dates, and numbers)
# ---------------------------------------------------------------------------

STATUTORY_BS_PAGE = """\
<!-- page: 12 -->
Section D. Financial Results - Statutory Basis (continued)
Interim Consolidated Balance Sheet
                                                           30 September   31 December
                                                                   2024          2023
Assets                                                             €000          €000
Cash and balances with central banks                          4,000,000     3,800,000
Loans and advances to customers                               9,500,000     9,100,000
Property and equipment                                          450,000       440,000
Intangible assets                                                50,000        60,000
Total assets                                                 14,000,000    13,400,000
Liabilities
Customer deposits                                            11,500,000    11,000,000
Debt securities in issue                                        900,000       900,000
Total liabilities                                            12,400,000    11,900,000
Equity
Share capital                                                   100,000       100,000
Retained earnings                                             1,250,000     1,160,000
Equity attributable to the owners of the Company              1,350,000     1,260,000
Other equity instruments                                        200,000       200,000
Non-controlling interests                                        50,000        40,000
Total equity                                                  1,600,000     1,500,000
Total liabilities and equity                                 14,000,000    13,400,000
"""

OWNERS_BS_PAGE = """\
<!-- page: 21 -->
Financial statements                                     Example Banking Group Q3 2024

Condensed consolidated balance sheet
as at 30 September 2024 (unaudited)
                                                           30 September   31 December
                                                                   2024          2023
                                                                     £m            £m

Assets
Cash and balances at central banks                               40,000        42,000
Loans to customers - amortised cost                             250,000       240,000
Other assets (including intangible assets)                       10,000         8,000
Total assets                                                    300,000       290,000

Liabilities
Customer deposits                                               240,000       232,000
Other financial liabilities                                      40,000        39,000
Total liabilities                                               280,000       271,000

Equity
Ordinary shareholders' interests                                 17,000        16,200
Other owners' interests                                           2,950         2,750
Owners' equity                                                   19,950        18,950
Non-controlling interests                                            50            50
Total equity                                                     20,000        19,000

Total liabilities and equity                                    300,000       290,000
"""

OWNERS_TNAV_PAGE = """\
<!-- page: 29 -->
Non-IFRS financial measures continued

1. Total income excluding notable items
                                                Nine months ended         Quarter ended
                                            30 September  30 September  30 September   30 June  30 September
                                                    2024          2023          2024      2024          2023
                                                      £m            £m            £m        £m            £m
Total income                                       8,000         7,500         2,700     2,650         2,500

2. Tangible net asset value (TNAV) per ordinary share
                                                                               As at
                                                           30 September      30 June   31 December
                                                                   2024         2024          2023
Ordinary shareholders' interests (£m)                            17,000       16,800        16,200
Less intangible assets (£m)                                      (3,000)      (2,900)       (2,700)
Tangible equity (£m)                                             14,000       13,900        13,500

Ordinary shares in issue (millions)                               4,000        4,050         4,100
NAV per ordinary share (pence)                                     425p         415p          395p
TNAV per ordinary share (pence)                                    350p         343p          329p
"""

REGULATORY_CAPITAL_PAGE = """\
<!-- page: 14 -->
Capital and risk management continued
Capital and leverage ratios
The tables below show key prudential metrics calculated in accordance with current PRA rules.
                                                           30 September      30 June   31 December
                                                                   2024         2024          2023
Capital                                                              £m           £m            £m
Tangible equity                                                  14,000       13,900        13,500
CET1 capital                                                     13,200       13,100        12,800
Additional Tier 1 (AT1) capital                                   3,400        3,200         3,100
Tier 1 capital                                                   16,600       16,300        15,900
"""


# ---------------------------------------------------------------------------
# 1. printed_numbers & pdf_statements heading / scale fixes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "expected_ccy", "expected_scale"),
    [
        ("30 September 2024\n   £m   £m", "GBP", 1_000_000.0),
        ("Ordinary shareholders' interests (£m)", "GBP", 1_000_000.0),
        ("   £000   £000", "GBP", 1_000.0),
        ("Assets   €000   €000", "EUR", 1_000.0),
        ("€ mn   30.09.2024   31.12.2023", "EUR", 1_000_000.0),
        ("(€m)", "EUR", 1_000_000.0),
    ],
)
def test_detect_currency_and_scale_symbol_units(
    header: str, expected_ccy: str, expected_scale: float
) -> None:
    ccy, scale = detect_currency_and_scale(header)
    assert (ccy, scale) == (expected_ccy, expected_scale)


@pytest.mark.parametrize("token", ["€000", "£000", "$000", "000"])
def test_parse_printed_number_rejects_thousands_unit_tokens(token: str) -> None:
    assert parse_printed_number(token) is None


def test_bs_continuation_scopes_continued_to_bs_heading_and_handles_combined_assets_unit() -> None:
    assert not _is_bs_continuation_only_page(STATUTORY_BS_PAGE)
    continued_bs = (
        "Consolidated Balance Sheet (continued)\n"
        "Liabilities\nCustomer deposits  1,000  900\nTotal liabilities  1,000  900\n"
    )
    assert _is_bs_continuation_only_page(continued_bs)
    wrapped_continued = (
        "Consolidated Balance Sheet\n(continued)\nAssets\nCash  100  90\nTotal assets  100  90\n"
    )
    assert _is_bs_continuation_only_page(wrapped_continued)


def test_pdf_tree_extracts_statutory_bs_with_banner_continued_and_assets_unit() -> None:
    assert PDF_TREE_EXTRACTOR_VERSION != "pdf-layout-9"
    tree = extract_pdf_statement_tree(
        [("page:12", STATUTORY_BS_PAGE)],
        document_id="doc-stat",
        source_key="bank-eur",
        form_type="results_release",
        form_family="results_release",
        filing_date="2024-11-05",
        period_end="2024-09-30",
    )
    assert tree is not None
    bs = tree["statements"]["bs"]
    assert bs["unit"] == "EUR"
    assert bs["source_scale"] == 1_000.0
    labels = [r["label"] for r in bs["rows"]]
    assert "Assets" not in labels
    assert "Intangible assets" in labels
    by_label = {r["label"]: [v["val"] for v in r["values"]] for r in bs["rows"]}
    assert by_label["Total equity"] == [1_600_000_000.0, 1_500_000_000.0]
    assert by_label["Intangible assets"] == [50_000_000.0, 60_000_000.0]


def test_pdf_tree_extracts_gbp_millions_scale() -> None:
    tree = extract_pdf_statement_tree(
        [("page:21", OWNERS_BS_PAGE)],
        document_id="doc-own",
        source_key="bank-gbp",
        form_type="results_release",
        form_family="results_release",
        filing_date="2024-10-30",
        period_end="2024-09-30",
    )
    assert tree is not None
    bs = tree["statements"]["bs"]
    assert bs["unit"] == "GBP"
    assert bs["source_scale"] == 1_000_000.0
    by_label = {r["label"]: [v["val"] for v in r["values"]] for r in bs["rows"]}
    ends = {r["label"]: [v["end"] for v in r["values"]] for r in bs["rows"]}
    assert by_label["Owners' equity"] == [19_950_000_000.0, 18_950_000_000.0]
    assert ends["Owners' equity"] == ["2024-09-30", "2023-12-31"]


# ---------------------------------------------------------------------------
# 2. pdf_equity.equity_evidence — positive patterns
# ---------------------------------------------------------------------------


def test_equity_evidence_statutory_pattern_returns_current_and_fy() -> None:
    items = equity_evidence([("page:12", STATUTORY_BS_PAGE)])
    assert len(items) == 2
    by_end = {it["period_end"]: it for it in items}
    assert set(by_end) == {"2024-09-30", "2023-12-31"}

    cur = by_end["2024-09-30"]
    assert cur == {
        "kind": "statutory",
        "period_end": "2024-09-30",
        "currency": "EUR",
        "scale": 1_000.0,
        "total_equity": 1_600_000_000.0,
        "nci": 50_000_000.0,
        "at1_equity": 200_000_000.0,
        "book_value": 1_350_000_000.0,
        "intangibles": 50_000_000.0,
        "tangible_book_value": 1_300_000_000.0,
        "locator": "page:12",
    }

    fy = by_end["2023-12-31"]
    assert fy == {
        "kind": "statutory",
        "period_end": "2023-12-31",
        "currency": "EUR",
        "scale": 1_000.0,
        "total_equity": 1_500_000_000.0,
        "nci": 40_000_000.0,
        "at1_equity": 200_000_000.0,
        "book_value": 1_260_000_000.0,
        "intangibles": 60_000_000.0,
        "tangible_book_value": 1_200_000_000.0,
        "locator": "page:12",
    }


def test_equity_evidence_owners_pattern_matches_bs_and_tnav_and_ignores_regulatory_at1() -> None:
    items = equity_evidence(
        [
            ("page:14", REGULATORY_CAPITAL_PAGE),
            ("page:21", OWNERS_BS_PAGE),
            ("page:29", OWNERS_TNAV_PAGE),
        ]
    )
    assert len(items) == 2
    by_end = {it["period_end"]: it for it in items}
    assert set(by_end) == {"2024-09-30", "2023-12-31"}

    cur = by_end["2024-09-30"]
    assert cur == {
        "kind": "owners",
        "period_end": "2024-09-30",
        "currency": "GBP",
        "scale": 1_000_000.0,
        "total_equity": 20_000_000_000.0,
        "nci": 50_000_000.0,
        "at1_equity": 2_950_000_000.0,  # accounting AT1, NOT regulatory 3,400
        "book_value": 17_000_000_000.0,
        "intangibles": 3_000_000_000.0,
        "tangible_book_value": 14_000_000_000.0,
        "locator": "page:21,page:29",
    }

    fy = by_end["2023-12-31"]
    assert fy == {
        "kind": "owners",
        "period_end": "2023-12-31",
        "currency": "GBP",
        "scale": 1_000_000.0,
        "total_equity": 19_000_000_000.0,
        "nci": 50_000_000.0,
        "at1_equity": 2_750_000_000.0,
        "book_value": 16_200_000_000.0,
        "intangibles": 2_700_000_000.0,
        "tangible_book_value": 13_500_000_000.0,
        "locator": "page:21,page:29",
    }


def test_equity_evidence_owners_allows_nullable_total_and_nci() -> None:
    bs_no_nci = OWNERS_BS_PAGE.replace(
        "Non-controlling interests                                            50            50\n"
        "Total equity                                                     20,000        19,000\n",
        "",
    ).replace(
        "Total liabilities                                               280,000       271,000\n",
        "Total liabilities                                               280,050       271,050\n",
    )
    items = equity_evidence([("page:21", bs_no_nci), ("page:29", OWNERS_TNAV_PAGE)])
    assert len(items) == 2
    for it in items:
        assert it["kind"] == "owners"
        assert it["total_equity"] is None
        assert it["nci"] is None


# ---------------------------------------------------------------------------
# 3. Negative controls: dates, headers, scope, completeness, arithmetic, contradictions
# ---------------------------------------------------------------------------


def test_rejects_same_year_only_without_fy_comparative() -> None:
    no_fy = STATUTORY_BS_PAGE.replace("31 December", "30 June").replace("2023", "2024")
    assert equity_evidence([("page:12", no_fy)]) == []


def test_rejects_duplicate_column_dates() -> None:
    dup_dates = STATUTORY_BS_PAGE.replace("31 December", "30 September").replace("2023", "2024")
    assert equity_evidence([("page:12", dup_dates)]) == []


@pytest.mark.parametrize(
    "bad_heading",
    [
        "Section A. Financial Results - Underlying Basis (continued)\nInterim Consolidated Balance Sheet",
        "Company Balance Sheet",
        "Separate Statement of Financial Position",
        "Subgroup Consolidated Balance Sheet",
        "Pro Forma Consolidated Balance Sheet",
        "Reclassified Consolidated Balance Sheet",
    ],
)
def test_rejects_non_group_or_non_statutory_scope(bad_heading: str) -> None:
    page = STATUTORY_BS_PAGE.replace(
        "Section D. Financial Results - Statutory Basis (continued)\nInterim Consolidated Balance Sheet",
        bad_heading,
    )
    assert equity_evidence([("page:12", page)]) == []


def test_rejects_missing_currency_header() -> None:
    no_ccy = STATUTORY_BS_PAGE.replace("€000", "000")
    assert equity_evidence([("page:12", no_ccy)]) == []


def test_rejects_mixed_other_assets_including_intangibles_without_tnav() -> None:
    # Owners BS alone has "Other assets (including intangible assets)" -> must NOT emit statutory or owners
    assert equity_evidence([("page:21", OWNERS_BS_PAGE)]) == []


def test_rejects_statutory_missing_at1_or_nci_or_intangibles() -> None:
    no_intang = STATUTORY_BS_PAGE.replace(
        "Intangible assets                                                50,000        60,000\n",
        "Other assets                                                     50,000        60,000\n",
    )
    assert equity_evidence([("page:12", no_intang)]) == []

    no_at1 = STATUTORY_BS_PAGE.replace(
        "Other equity instruments                                        200,000       200,000\n",
        "",
    )
    assert equity_evidence([("page:12", no_at1)]) == []

    no_nci = STATUTORY_BS_PAGE.replace(
        "Non-controlling interests                                        50,000        40,000\n",
        "",
    )
    assert equity_evidence([("page:12", no_nci)]) == []


def test_rejects_equity_arithmetic_discrepancy() -> None:
    # 5% discrepancy in book_value vs total - at1 - nci
    bad_arith = STATUTORY_BS_PAGE.replace("1,350,000", "1,417,500")
    assert equity_evidence([("page:12", bad_arith)]) == []


def test_rejects_owners_tnav_mismatch_with_bs_current_or_fy() -> None:
    # Current mismatch between p21 BS (17,000) and p29 TNAV (17,500)
    bad_cur = OWNERS_TNAV_PAGE.replace("17,000", "17,500").replace("14,000", "14,500")
    assert equity_evidence([("page:21", OWNERS_BS_PAGE), ("page:29", bad_cur)]) == []

    # FY comparative mismatch between p21 BS (16,200) and p29 TNAV (16,500)
    bad_fy = OWNERS_TNAV_PAGE.replace("16,200", "16,500").replace("13,500", "13,800")
    assert equity_evidence([("page:21", OWNERS_BS_PAGE), ("page:29", bad_fy)]) == []


def test_rejects_owners_currency_conflict_between_bs_and_tnav() -> None:
    eur_tnav = OWNERS_TNAV_PAGE.replace("(£m)", "(€m)")
    assert equity_evidence([("page:21", OWNERS_BS_PAGE), ("page:29", eur_tnav)]) == []


def test_rejects_owners_tnav_internal_arithmetic_conflict() -> None:
    bad_tnav = OWNERS_TNAV_PAGE.replace("14,000", "14,800")
    assert equity_evidence([("page:21", OWNERS_BS_PAGE), ("page:29", bad_tnav)]) == []


def test_rejects_contradictory_duplicate_tables() -> None:
    altered = (
        STATUTORY_BS_PAGE.replace("<!-- page: 12 -->", "<!-- page: 18 -->")
        .replace(
            "Intangible assets                                                50,000",
            "Intangible assets                                                80,000",
        )
        .replace(
            "Property and equipment                                          450,000",
            "Property and equipment                                          420,000",
        )
    )
    assert equity_evidence([("page:12", STATUTORY_BS_PAGE), ("page:18", altered)]) == []


def test_statutory_three_column_prose_title_uses_column_header_order() -> None:
    three_col = """\
<!-- page: 30 -->
INTERIM CONDENSED CONSOLIDATED BALANCE SHEET
AS AT 30 SEPTEMBER 2024 AND 2023 AND 31 DECEMBER 2023
                                                                     thousand EUR
                                          30 September   31 December  30 September
                                                  2024          2023          2023
ASSETS
Cash and balances                            4,000,000     3,800,000     3,700,000
Loans to customers                           9,950,000     9,540,000     9,255,000
Goodwill and intangible assets                  50,000        60,000        45,000
TOTAL ASSETS                                14,000,000    13,400,000    13,000,000
LIABILITIES
Customer deposits                           12,400,000    11,900,000    11,600,000
TOTAL LIABILITIES                           12,400,000    11,900,000    11,600,000
EQUITY
Equity attributable to owners of the parent  1,350,000     1,260,000     1,170,000
Other equity instruments                       200,000       200,000       200,000
Non-controlling interests                       50,000        40,000        30,000
TOTAL EQUITY                                 1,600,000     1,500,000     1,400,000
TOTAL LIABILITIES AND EQUITY                14,000,000    13,400,000    13,000,000
"""
    items = equity_evidence([("page:30", three_col)])
    by_end = {it["period_end"]: it for it in items}
    assert set(by_end) == {"2024-09-30", "2023-12-31"}
    # Column 1 (31 Dec 2023) has intangibles 60,000, NOT column 2 (30 Sep 2023: 45,000)
    assert by_end["2023-12-31"]["intangibles"] == 60_000_000.0
    assert by_end["2023-12-31"]["tangible_book_value"] == 1_200_000_000.0
