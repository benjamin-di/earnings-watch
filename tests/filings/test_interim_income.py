"""Tests for deterministic trailing interim ordinary shareholder earnings extraction."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from filings_library.interim_income import interim_income
from filings_library.models import (
    CompanyTarget,
    DocumentRecord,
    ExtractedSection,
    FormFamily,
    SourceAdapter,
)
from filings_library.store import FilingsStore


def _make_store(tmp_path: Path, source_key: str) -> FilingsStore:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    store.upsert_company(
        CompanyTarget(
            source_key=source_key,
            name="Synthetic Bank Group",
            ticker="SYN",
            fy_end_month=12,
            period_scheme="calendar-q",
        )
    )
    return store


def _add_doc(
    store: FilingsStore,
    *,
    doc_id: str,
    source_key: str,
    adapter: str,
    form_family: str,
    form_type: str,
    fiscal_period: str | None,
    period_end: str | None,
    filing_date: str,
    source_mime: str,
    source_bytes: int,
    title: str,
    sections: list[tuple[str, str, bool]],
) -> None:
    store.upsert_document(
        DocumentRecord(
            document_id=doc_id,
            source_key=source_key,
            adapter=SourceAdapter(adapter),
            external_id=doc_id,
            form_family=FormFamily(form_family),
            form_type=form_type,
            period_end=period_end,
            filing_date=filing_date,
            title=title,
            source_url=f"https://example.invalid/{doc_id}",
            source_mime=source_mime,
            source_bytes=source_bytes,
            source_sha256="a" * 64,
        )
    )
    if fiscal_period is not None:
        store.conn.execute(
            "UPDATE documents SET fiscal_period = ? WHERE document_id = ?",
            (fiscal_period, doc_id),
        )
        store.conn.commit()
    store.replace_sections(
        doc_id,
        [
            ExtractedSection(
                locator=loc,
                title=loc,
                ordinal=idx,
                markdown=md,
                ocr_used=ocr,
            )
            for idx, (loc, md, ocr) in enumerate(sections, start=1)
        ],
    )


def _fy_obs(
    *,
    source_key: str,
    value: float,
    currency: str,
    fiscal_year: int = 2025,
    source_method: str = "esef_json",
    concept: str = "ifrs-full:ProfitLossAttributableToOwnersOfParent",
    basis: str = "reported",
    tier: int = 1,
    verification_status: str = "verified",
    document_id: str = "fy-doc-1",
) -> dict[str, Any]:
    return {
        "source_key": source_key,
        "metric_key": "net_income",
        "fiscal_year": fiscal_year,
        "fiscal_period": "FY",
        "period_end": f"{fiscal_year}-12-31",
        "duration": "12M",
        "basis": basis,
        "value": value,
        "currency": currency,
        "source_method": source_method,
        "document_id": document_id,
        "concept": concept,
        "tier": tier,
        "verification_status": verification_status,
    }


# ---------------------------------------------------------------------------
# Case A: 6-K IFRS Consolidated Interim Statement of Income
# ---------------------------------------------------------------------------

_SIX_K_IS_ONLY = """
Unaudited Interim Condensed Consolidated Statements of Income
For the three and nine-month periods ended September 30, 2026 and 2025

(In thousands of U.S. Dollars, except earnings per share)

|  |  | Three-month period ended |  | Nine-month period ended |  |
| --- | --- | --- | --- | --- | --- |
|  | Note | 09/30/2026 | 09/30/2025 | 09/30/2026 | 09/30/2025 |
| Total revenue |  | 2,400,000 | 1,900,000 | 6,800,000 | 5,200,000 |
| Income before income taxes |  | 600,000 | 450,000 | 1,700,000 | 1,250,000 |
| Income taxes | 12 | (140,000) | (110,000) | (390,000) | (290,000) |
| Net income for the period |  | 460,000 | 340,000 | 1,310,000 | 960,000 |
| Net income attributable to shareholders of the parent company |  | 458,500 | 339,200 | 1,306,400 | 958,100 |
| Net income attributable to non-controlling interests |  | 1,500 | 800 | 3,600 | 1,900 |
| Earnings per share – Basic | 9 | 0.2293 | 0.1696 | 0.6532 | 0.4791 |
| Weighted average outstanding ordinary shares - basic EPS (in thousands of shares) | 9 | 2,000,000 | 2,000,000 | 2,000,000 | 2,000,000 |
"""

_SIX_K_BS_RECONCILED = """
Unaudited Interim Condensed Consolidated Statements of Financial Position
As of September 30, 2026 and December 31, 2025

(In thousands of U.S. Dollars)

|  | Note | 09/30/2026 | 12/31/2025 |
| --- | --- | --- | --- |
| Total liabilities |  | 42,000,000 | 38,000,000 |
| Equity |  |  |  |
| Share capital | 20 | 100 | 100 |
| Share premium reserve | 20 | 3,200,000 | 3,100,000 |
| Retained earnings | 20 | 5,700,000 | 4,400,000 |
| Other comprehensive income (loss) | 20 | 99,900 | (100,100) |
| Equity attributable to shareholders of the parent company |  | 9,000,000 | 7,400,000 |
| Equity attributable to non-controlling interests |  | 5,000 | 4,000 |
| Total equity |  | 9,005,000 | 7,404,000 |
| Total liabilities and equity |  | 51,005,000 | 45,404,000 |
"""

_SIX_K_VALID = _SIX_K_IS_ONLY + "\n" + _SIX_K_BS_RECONCILED


def test_case_a_six_k_parent_profit_trailing(tmp_path: Path) -> None:
    store = _make_store(tmp_path, "syn-sixk")
    _add_doc(
        store,
        doc_id="doc-6k-q3",
        source_key="syn-sixk",
        adapter="sec_edgar",
        form_family="results_release",
        form_type="6-K",
        fiscal_period="2026Q3",
        period_end="2026-09-30",
        filing_date="2026-11-12",
        source_mime="text/html",
        source_bytes=250_000,
        title="6-K",
        sections=[("section:document", _SIX_K_VALID, False)],
    )
    obs = [
        _fy_obs(
            source_key="syn-sixk",
            value=1_200_000_000.0,
            currency="USD",
            source_method="sec_xbrl",
        )
    ]

    result = interim_income(store, "syn-sixk", "2026-09-30", "USD", obs)
    assert result is not None
    # FY 1,200,000k + 9M26 1,306,400k - 9M25 958,100k = 1,548,300k
    assert result["value"] == pytest.approx(1_548_300_000.0)
    assert result["period_end"] == "2026-09-30"
    assert result["currency"] == "USD"
    assert result["document_id"] == "doc-6k-q3"
    assert result["locator"] == "section:document"
    assert "parent" in result["detail"].lower()


def test_case_a_rejects_total_profit_without_parent_split(tmp_path: Path) -> None:
    store = _make_store(tmp_path, "syn-sixk-total")
    md = _SIX_K_VALID.replace(
        "| Net income attributable to shareholders of the parent company |  | 458,500 | 339,200 | 1,306,400 | 958,100 |\n",
        "",
    ).replace(
        "| Net income attributable to non-controlling interests |  | 1,500 | 800 | 3,600 | 1,900 |\n",
        "",
    )
    _add_doc(
        store,
        doc_id="doc-6k-total",
        source_key="syn-sixk-total",
        adapter="sec_edgar",
        form_family="results_release",
        form_type="6-K",
        fiscal_period="2026Q3",
        period_end="2026-09-30",
        filing_date="2026-11-12",
        source_mime="text/html",
        source_bytes=250_000,
        title="6-K",
        sections=[("section:document", md, False)],
    )
    obs = [
        _fy_obs(
            source_key="syn-sixk-total",
            value=1_200_000_000.0,
            currency="USD",
            source_method="sec_xbrl",
        )
    ]
    assert interim_income(store, "syn-sixk-total", "2026-09-30", "USD", obs) is None


def test_case_a_rejects_broken_nci_tieout(tmp_path: Path) -> None:
    store = _make_store(tmp_path, "syn-sixk-badsum")
    md = _SIX_K_VALID.replace("3,600", "9,999")
    _add_doc(
        store,
        doc_id="doc-6k-bad",
        source_key="syn-sixk-badsum",
        adapter="sec_edgar",
        form_family="results_release",
        form_type="6-K",
        fiscal_period="2026Q3",
        period_end="2026-09-30",
        filing_date="2026-11-12",
        source_mime="text/html",
        source_bytes=250_000,
        title="6-K",
        sections=[("section:document", md, False)],
    )
    obs = [
        _fy_obs(
            source_key="syn-sixk-badsum",
            value=1_200_000_000.0,
            currency="USD",
            source_method="sec_xbrl",
        )
    ]
    assert interim_income(store, "syn-sixk-badsum", "2026-09-30", "USD", obs) is None


def test_case_a_rejects_wrong_currency_unit_date_and_scope(tmp_path: Path) -> None:
    store = _make_store(tmp_path, "syn-sixk-neg")
    obs = [
        _fy_obs(
            source_key="syn-sixk-neg",
            value=1_200_000_000.0,
            currency="USD",
            source_method="sec_xbrl",
        )
    ]

    # Wrong currency in table
    _add_doc(
        store,
        doc_id="doc-ccy",
        source_key="syn-sixk-neg",
        adapter="sec_edgar",
        form_family="results_release",
        form_type="6-K",
        fiscal_period="2026Q3",
        period_end="2026-09-30",
        filing_date="2026-11-12",
        source_mime="text/html",
        source_bytes=250_000,
        title="6-K",
        sections=[("section:document", _SIX_K_VALID.replace("U.S. Dollars", "Euros"), False)],
    )
    assert interim_income(store, "syn-sixk-neg", "2026-09-30", "USD", obs) is None

    # Wrong scope (pro forma)
    store2 = _make_store(tmp_path / "s2", "syn-sixk-pf")
    _add_doc(
        store2,
        doc_id="doc-pf",
        source_key="syn-sixk-pf",
        adapter="sec_edgar",
        form_family="results_release",
        form_type="6-K",
        fiscal_period="2026Q3",
        period_end="2026-09-30",
        filing_date="2026-11-12",
        source_mime="text/html",
        source_bytes=250_000,
        title="6-K",
        sections=[
            (
                "section:document",
                _SIX_K_VALID.replace("Unaudited Interim", "Pro Forma Unaudited Interim"),
                False,
            )
        ],
    )
    assert (
        interim_income(
            store2,
            "syn-sixk-pf",
            "2026-09-30",
            "USD",
            [
                _fy_obs(
                    source_key="syn-sixk-pf",
                    value=1_200_000_000.0,
                    currency="USD",
                    source_method="sec_xbrl",
                )
            ],
        )
        is None
    )

    # Rejects total-profit FY comparator (ifrs-full:ProfitLoss instead of parent)
    store3 = _make_store(tmp_path / "s3", "syn-sixk-fy")
    _add_doc(
        store3,
        doc_id="doc-ok",
        source_key="syn-sixk-fy",
        adapter="sec_edgar",
        form_family="results_release",
        form_type="6-K",
        fiscal_period="2026Q3",
        period_end="2026-09-30",
        filing_date="2026-11-12",
        source_mime="text/html",
        source_bytes=250_000,
        title="6-K",
        sections=[("section:document", _SIX_K_VALID, False)],
    )
    bad_fy = [
        _fy_obs(
            source_key="syn-sixk-fy",
            value=1_200_000_000.0,
            currency="USD",
            source_method="sec_xbrl",
            concept="ifrs-full:ProfitLoss",
        )
    ]
    assert interim_income(store3, "syn-sixk-fy", "2026-09-30", "USD", bad_fy) is None


# ---------------------------------------------------------------------------
# Case B: PDF Group Financial Statements + EPS Note Deducting AT1
# ---------------------------------------------------------------------------

_PDF_CASE_B_BS = """<!-- page: 3 -->
Statement of Financial Position
as at 30 September 2026
                                                                         Group
      € million                                            Note   30.09.2026   31.12.2025
      SHAREHOLDERS' EQUITY
      Share capital                                         15         1,500        1,500
      Other equity instruments                              15           400            -
      Reserves and retained earnings                                   3,100        2,900
      Equity attributable to Group shareholders                        5,000        4,400
      Non-controlling interests                                           20           18
      Total equity                                                     5,020        4,418
"""

_PDF_CASE_B_IS = """<!-- page: 4 -->
Income Statement - 9 month period
for the period ended 30 September 2026
                                                                         Group
                                                                  9-month period ended
      € million                                            Note   30.09.2026   30.09.2025
      Total income                                                     1,400        1,350
      Profit before tax                                                  780          760
      Tax benefit/(expense)                                  7         (180)        (170)
      Profit for the period                                              600          590

      Attributable to:
      Non-controlling interests                                            3            2
      Group equity shareholders                                          597          588
      Earnings per share (Euro) - Basic and diluted          8         €0.73        €0.74
"""

_PDF_CASE_B_EPS = """<!-- page: 22 -->
Notes to the Interim Financial Statements
Group

        NOTE 8 Earnings per share
                                                                         Group
                                                                  9-month period ended
                                                                  30.09.2026   30.09.2025
         Profit for the period attributable to Group equity shareholders   597         588
         Less: Payments to holders of AT1 Capital instruments             (12)           -
         Profit for the period attributable to Group ordinary shareholders 585         588

         Weighted average number of ordinary shares outstanding      800,000,000  800,000,000

         Earnings per share (Euro) - Basic and diluted                    0.73        0.74
"""


def test_case_b_pdf_eps_note_with_at1_deduction(tmp_path: Path) -> None:
    store = _make_store(tmp_path, "syn-pdf-b")
    _add_doc(
        store,
        doc_id="doc-fs-9m26",
        source_key="syn-pdf-b",
        adapter="earnings_watch",
        form_family="financial_statements",
        form_type="financial_statements",
        fiscal_period=None,
        period_end=None,
        filing_date="2026-09-30",
        source_mime="application/pdf",
        source_bytes=900_000,
        title="Financial-Statements-30-09-2026-EN",
        sections=[
            ("page:3", _PDF_CASE_B_BS, False),
            ("page:4", _PDF_CASE_B_IS, False),
            ("page:22", _PDF_CASE_B_EPS, False),
        ],
    )
    obs = [_fy_obs(source_key="syn-pdf-b", value=800_000_000.0, currency="EUR")]

    result = interim_income(store, "syn-pdf-b", "2026-09-30", "EUR", obs)
    assert result is not None
    # FY 800m + 9M26 ordinary 585m - 9M25 ordinary 588m = 797m
    assert result["value"] == pytest.approx(797_000_000.0)
    assert result["parent_value"] == pytest.approx(809_000_000.0)
    assert result["at1_coupon"] == pytest.approx(12_000_000.0)
    assert result["period_end"] == "2026-09-30"
    assert result["currency"] == "EUR"
    assert result["document_id"] == "doc-fs-9m26"
    assert "page:22" in result["locator"]


def test_case_b_side_by_side_group_and_bank_columns(tmp_path: Path) -> None:
    store = _make_store(tmp_path, "syn-pdf-b-gb")
    bs_gb = """<!-- page: 3 -->
Statement of Financial Position
as at 30 September 2026
                                                      Group                     Bank
      € million                        Note   30.09.2026  31.12.2025    30.09.2026  31.12.2025
      Other equity instruments          15          400           -           400           -
      Total equity                                5,020       4,418         4,800       4,200
"""
    is_gb = """<!-- page: 4 -->
Income Statement - 9 month period
for the period ended 30 September 2026
                                                      Group                     Bank
                                               9-month period ended      9-month period ended
      € million                        Note   30.09.2026  30.09.2025    30.09.2026  30.09.2025
      Profit for the period                         600         590           540         530
      Attributable to:
      Non-controlling interests                       3           2             -           -
      Group equity shareholders                     597         588           540         530
      Earnings per share (Euro)          8        €0.73       €0.74         €0.66       €0.66
"""
    eps_gb = """<!-- page: 22 -->
Notes to the Interim Financial Statements
Group and Bank

      NOTE 8 Earnings per share
                                                      Group                     Bank
                                               9-month period ended      9-month period ended
                                              30.09.2026  30.09.2025    30.09.2026  30.09.2025
       Profit for the period attributable to Group equity shareholders   597   588   540   530
       Less: Payments to holders of AT1 Capital instruments              (12)    -   (12)    -
       Profit for the period attributable to Group ordinary shareholders 585   588   528   530
       Weighted average number of ordinary shares outstanding      800,000,000 800,000,000 800,000,000 800,000,000
       Earnings per share (Euro) - Basic and diluted                    0.73  0.74  0.66  0.66
"""
    _add_doc(
        store,
        doc_id="doc-fs-gb",
        source_key="syn-pdf-b-gb",
        adapter="earnings_watch",
        form_family="financial_statements",
        form_type="financial_statements",
        fiscal_period=None,
        period_end=None,
        filing_date="2026-09-30",
        source_mime="application/pdf",
        source_bytes=900_000,
        title="Financial-Statements-30-09-2026-EN",
        sections=[("page:3", bs_gb, False), ("page:4", is_gb, False), ("page:22", eps_gb, False)],
    )
    obs = [_fy_obs(source_key="syn-pdf-b-gb", value=800_000_000.0, currency="EUR")]
    result = interim_income(store, "syn-pdf-b-gb", "2026-09-30", "EUR", obs)
    assert result is not None
    assert result["value"] == pytest.approx(797_000_000.0)


def test_case_b_rejects_nonzero_prior_fy_at1_without_fy_reconciliation(tmp_path: Path) -> None:
    store = _make_store(tmp_path, "syn-pdf-b-mix")
    bs_nonzero_fy = _PDF_CASE_B_BS.replace("400            -", "400          400")
    _add_doc(
        store,
        doc_id="doc-fs-mix",
        source_key="syn-pdf-b-mix",
        adapter="earnings_watch",
        form_family="financial_statements",
        form_type="financial_statements",
        fiscal_period=None,
        period_end=None,
        filing_date="2026-09-30",
        source_mime="application/pdf",
        source_bytes=900_000,
        title="Financial-Statements-30-09-2026-EN",
        sections=[
            ("page:3", bs_nonzero_fy, False),
            ("page:4", _PDF_CASE_B_IS, False),
            ("page:22", _PDF_CASE_B_EPS, False),
        ],
    )
    obs = [_fy_obs(source_key="syn-pdf-b-mix", value=800_000_000.0, currency="EUR")]
    assert interim_income(store, "syn-pdf-b-mix", "2026-09-30", "EUR", obs) is None


def test_case_b_rejects_ocr_sections(tmp_path: Path) -> None:
    store = _make_store(tmp_path, "syn-pdf-ocr")
    _add_doc(
        store,
        doc_id="doc-fs-ocr",
        source_key="syn-pdf-ocr",
        adapter="earnings_watch",
        form_family="financial_statements",
        form_type="financial_statements",
        fiscal_period=None,
        period_end=None,
        filing_date="2026-09-30",
        source_mime="application/pdf",
        source_bytes=900_000,
        title="Financial-Statements-30-09-2026-EN",
        sections=[
            ("page:3", _PDF_CASE_B_BS, False),
            ("page:4", _PDF_CASE_B_IS, False),
            ("page:22", _PDF_CASE_B_EPS, True),
        ],
    )
    obs = [_fy_obs(source_key="syn-pdf-ocr", value=800_000_000.0, currency="EUR")]
    assert interim_income(store, "syn-pdf-ocr", "2026-09-30", "EUR", obs) is None


# ---------------------------------------------------------------------------
# Case C: Statutory IS + Interim EPS Note + FY EPS Note + Separate AT1 Coupon
# ---------------------------------------------------------------------------

_PDF_CASE_C_IS = """<!-- page: 30 -->
E.        Financial Results – Statutory Basis
Interim Consolidated Income Statement
                                                               Nine months ended
                                                                  30 September
                                                               2026         2025
                                                               €000         €000
  Total operating income                                      500,000      470,000
  Profit before tax                                           310,000      290,000
  Income tax                                                  (50,000)     (48,000)
  Profit after tax for the period                             260,000      242,000

  Attributable to:
  Owners of the Company                                       258,500      240,200
  Non-controlling interests                                     1,500        1,800
  Profit for the period                                       260,000      242,000

  Basic earnings per share attributable to the owners of the Company (€ cent)   103.4    96.1
"""

_PDF_CASE_C_BS = """<!-- page: 32 -->
E.        Financial Results – Statutory Basis (continued)
Interim Consolidated Balance Sheet
                                                           30 September   31 December
                                                               2026           2025
                                                               €000           €000
     Equity attributable to the owners of the Company        2,100,000      2,050,000
     Other equity instruments                                  150,000        150,000
     Non-controlling interests                                  15,000         14,000
     Total equity                                            2,265,000      2,214,000
"""

_PDF_CASE_C_SOCE_2026 = """<!-- page: 33 -->
E.        Financial Results – Statutory Basis (continued)
Interim Consolidated Statement of Changes in Equity
                                        Retained earnings   Total     Other equity   NCI      Total equity
                                              €000           €000         €000      €000         €000
1 January 2026                             1,500,000      2,050,000     150,000    14,000     2,214,000
Profit for the period                        258,500        258,500           -     1,500       260,000
Payment of coupon to AT1 holders              (7,500)        (7,500)          -         -        (7,500)
30 September 2026                          1,751,000      2,100,000     150,000    15,000     2,265,000
"""

_PDF_CASE_C_SOCE_2025 = """<!-- page: 34 -->
E.        Financial Results – Statutory Basis (continued)
Interim Consolidated Statement of Changes in Equity (continued)
                                        Retained earnings   Total     Other equity   NCI      Total equity
                                              €000           €000         €000      €000         €000
1 January 2025                             1,300,000      1,850,000     150,000    13,000     2,013,000
Profit for the period                        240,200        240,200           -     1,800       242,000
Payment of coupon to AT1 holders              (7,500)        (7,500)          -         -        (7,500)
30 September 2025                          1,532,700      1,900,000     150,000    14,000     2,064,000
"""

_PDF_CASE_C_RECON = """<!-- page: 52 -->
H.        Alternative Performance Measures Disclosures (continued)
4.      Reconciliation of Adjusted recurring profitability to Profit after tax for the period
        attributable to the owners of the Company
                                                               Nine months ended
                                                                  30 September
                                                               2026         2025
                                                               €000         €000
 Adjusted recurring profitability as per the underlying basis  251,000      232,700
 Reconciling items:
 Payment of coupon to AT1 holders                                7,500        7,500
 Profit after tax for the period attributable to the owners of the Company as per
                                                               258,500      240,200
 the Interim Consolidated Income Statement
"""

_PDF_CASE_C_EPS = """<!-- page: 56 -->
H.        Alternative Performance Measures Disclosures (continued)
5.        Basic earnings per share attributable to the owners of the Company
                                                               Nine months ended
                                                                  30 September
                                                               2026         2025
Profit after tax (attributable to the owners of the Company) per the underlying
                                                               258,500      240,200
basis/statutory basis for the period (€000)
Weighted average number of shares in issue during the period, excluding treasury
                                                               250,000      250,000
shares in issue during the period (thousand)
Basic earnings per share attributable to the owners of the Company for the period
                                                                 103.4         96.1
(€ cent)
"""

_PDF_CASE_C_FY_EPS = """<!-- page: 473 -->
SYNTHETIC HOLDINGS PLC                                  Annual Financial Report 2025
Notes to the Consolidated Financial Statements

18.      Earnings per share

Basic earnings per share
                                                                2025         2024
Profit for the year attributable to the owners of the Company  320,000      300,000
(€ thousand) (basic)
Weighted average number of shares in issue during the year,    250,000      250,000
excluding treasury shares (thousand)
Basic earnings per share attributable to the owners of the Company
(€ cent)                                                         128.0        120.0
"""

_PDF_CASE_C_FY_CF = """<!-- page: 395 -->
SYNTHETIC HOLDINGS PLC                                  Annual Financial Report 2025
Consolidated Statement of Cash Flows
for the year ended 31 December 2025
                                                                2025         2024
                                                      Note      €000         €000
Cash flow from financing activities
Payment of coupon to AT1 holders                       33      (15,000)     (15,000)
Dividend paid on ordinary shares                              (180,000)    (120,000)
"""

_PDF_CASE_C_FY_COMPANY_CF = """<!-- page: 586 -->
SYNTHETIC HOLDINGS PLC                                  Annual Financial Report 2025
Company Statement of Cash Flows
for the year ended 31 December 2025
                                                                2025         2024
                                                      Note      €000         €000
Payment of coupon to AT1 holders                       11      (99,999)     (99,999)
"""


def test_case_c_statutory_parent_and_separate_at1_coupon(tmp_path: Path) -> None:
    store = _make_store(tmp_path, "syn-pdf-c")
    _add_doc(
        store,
        doc_id="doc-rr-9m26",
        source_key="syn-pdf-c",
        adapter="earnings_watch",
        form_family="results_release",
        form_type="results_release",
        fiscal_period="2026Q3",
        period_end="9M 2026",
        filing_date="2026-11-05",
        source_mime="application/pdf",
        source_bytes=1_200_000,
        title="Group Financial Results for the nine months ended 30 September 2026",
        sections=[
            ("page:30", _PDF_CASE_C_IS, False),
            ("page:32", _PDF_CASE_C_BS, False),
            ("page:33", _PDF_CASE_C_SOCE_2026, False),
            ("page:34", _PDF_CASE_C_SOCE_2025, False),
            ("page:52", _PDF_CASE_C_RECON, False),
            ("page:56", _PDF_CASE_C_EPS, False),
        ],
    )
    _add_doc(
        store,
        doc_id="doc-ar-2025",
        source_key="syn-pdf-c",
        adapter="earnings_watch",
        form_family="annual_report",
        form_type="annual_report",
        fiscal_period="2025FY",
        period_end="FY2025",
        filing_date="2026-03-31",
        source_mime="application/pdf",
        source_bytes=12_000_000,
        title="Synthetic Holdings Annual Financial Report 2025",
        sections=[
            ("page:395", _PDF_CASE_C_FY_CF, False),
            ("page:473", _PDF_CASE_C_FY_EPS, False),
            # Standalone Company Statement of Cash Flows must be ignored!
            ("page:586", _PDF_CASE_C_FY_COMPANY_CF, False),
        ],
    )
    obs = [_fy_obs(source_key="syn-pdf-c", value=320_000_000.0, currency="EUR")]

    result = interim_income(store, "syn-pdf-c", "2026-09-30", "EUR", obs)
    assert result is not None
    # Parent trailing: 320,000k + 258,500k - 240,200k = 338,300k
    # AT1 trailing: 15,000k + 7,500k - 7,500k = 15,000k
    # Ordinary trailing: 338,300k - 15,000k = 323,300k
    assert result["parent_value"] == pytest.approx(338_300_000.0)
    assert result["at1_coupon"] == pytest.approx(15_000_000.0)
    assert result["value"] == pytest.approx(323_300_000.0)
    assert result["period_end"] == "2026-09-30"
    assert result["currency"] == "EUR"
    assert result["document_id"] == "doc-rr-9m26"
    assert "page:30" in result["locator"]
    assert "page:56" in result["locator"]


def test_case_c_rejects_missing_fy_at1_coupon(tmp_path: Path) -> None:
    store = _make_store(tmp_path, "syn-pdf-c-noat1")
    _add_doc(
        store,
        doc_id="doc-rr-9m26",
        source_key="syn-pdf-c-noat1",
        adapter="earnings_watch",
        form_family="results_release",
        form_type="results_release",
        fiscal_period="2026Q3",
        period_end="9M 2026",
        filing_date="2026-11-05",
        source_mime="application/pdf",
        source_bytes=1_200_000,
        title="Group Financial Results 9M 2026",
        sections=[
            ("page:30", _PDF_CASE_C_IS, False),
            ("page:32", _PDF_CASE_C_BS, False),
            ("page:33", _PDF_CASE_C_SOCE_2026, False),
            ("page:34", _PDF_CASE_C_SOCE_2025, False),
            ("page:56", _PDF_CASE_C_EPS, False),
        ],
    )
    _add_doc(
        store,
        doc_id="doc-ar-2025",
        source_key="syn-pdf-c-noat1",
        adapter="earnings_watch",
        form_family="annual_report",
        form_type="annual_report",
        fiscal_period="2025FY",
        period_end="FY2025",
        filing_date="2026-03-31",
        source_mime="application/pdf",
        source_bytes=12_000_000,
        title="Synthetic Holdings Annual Financial Report 2025",
        sections=[
            ("page:473", _PDF_CASE_C_FY_EPS, False),
            # Only standalone Company CF — no consolidated CF!
            ("page:586", _PDF_CASE_C_FY_COMPANY_CF, False),
        ],
    )
    obs = [_fy_obs(source_key="syn-pdf-c-noat1", value=320_000_000.0, currency="EUR")]
    assert interim_income(store, "syn-pdf-c-noat1", "2026-09-30", "EUR", obs) is None


def test_case_c_rejects_contradictory_interim_at1_coupon(tmp_path: Path) -> None:
    store = _make_store(tmp_path, "syn-pdf-c-conflict")
    _add_doc(
        store,
        doc_id="doc-rr-9m26",
        source_key="syn-pdf-c-conflict",
        adapter="earnings_watch",
        form_family="results_release",
        form_type="results_release",
        fiscal_period="2026Q3",
        period_end="9M 2026",
        filing_date="2026-11-05",
        source_mime="application/pdf",
        source_bytes=1_200_000,
        title="Group Financial Results 9M 2026",
        sections=[
            ("page:30", _PDF_CASE_C_IS, False),
            ("page:32", _PDF_CASE_C_BS, False),
            ("page:33", _PDF_CASE_C_SOCE_2026, False),
            ("page:34", _PDF_CASE_C_SOCE_2025, False),
            # Contradictory AT1 coupon in reconciliation table (8,500 vs 7,500)
            (
                "page:52",
                _PDF_CASE_C_RECON.replace("7,500        7,500", "8,500        7,500").replace(
                    "251,000", "250,000"
                ),
                False,
            ),
            ("page:56", _PDF_CASE_C_EPS, False),
        ],
    )
    _add_doc(
        store,
        doc_id="doc-ar-2025",
        source_key="syn-pdf-c-conflict",
        adapter="earnings_watch",
        form_family="annual_report",
        form_type="annual_report",
        fiscal_period="2025FY",
        period_end="FY2025",
        filing_date="2026-03-31",
        source_mime="application/pdf",
        source_bytes=12_000_000,
        title="Synthetic Holdings Annual Financial Report 2025",
        sections=[
            ("page:395", _PDF_CASE_C_FY_CF, False),
            ("page:473", _PDF_CASE_C_FY_EPS, False),
        ],
    )
    obs = [_fy_obs(source_key="syn-pdf-c-conflict", value=320_000_000.0, currency="EUR")]
    assert interim_income(store, "syn-pdf-c-conflict", "2026-09-30", "EUR", obs) is None


def test_rejects_non_interim_quarter_and_duplicate_contradictory_docs(tmp_path: Path) -> None:
    store = _make_store(tmp_path, "syn-dup")
    obs = [
        _fy_obs(
            source_key="syn-dup", value=1_200_000_000.0, currency="USD", source_method="sec_xbrl"
        )
    ]
    assert interim_income(store, "syn-dup", "2026-12-31", "USD", obs) is None
    assert interim_income(store, "syn-dup", "2026-08-31", "USD", obs) is None
    assert interim_income(store, "syn-dup", "not-a-date", "USD", obs) is None

    _add_doc(
        store,
        doc_id="doc-6k-1",
        source_key="syn-dup",
        adapter="sec_edgar",
        form_family="results_release",
        form_type="6-K",
        fiscal_period="2026Q3",
        period_end="2026-09-30",
        filing_date="2026-11-12",
        source_mime="text/html",
        source_bytes=250_000,
        title="6-K",
        sections=[("section:document", _SIX_K_VALID, False)],
    )
    _add_doc(
        store,
        doc_id="doc-6k-2",
        source_key="syn-dup",
        adapter="sec_edgar",
        form_family="results_release",
        form_type="6-K",
        fiscal_period="2026Q3",
        period_end="2026-09-30",
        filing_date="2026-11-13",
        source_mime="text/html",
        source_bytes=250_000,
        title="6-K",
        sections=[
            (
                "section:document",
                _SIX_K_VALID.replace("1,306,400", "1,305,400")
                .replace("3,600", "4,600")
                .replace("0.6532", "0.6527"),
                False,
            )
        ],
    )
    assert interim_income(store, "syn-dup", "2026-09-30", "USD", obs) is None


# ---------------------------------------------------------------------------
# Review hardening: positive AT1 proof, FY concepts, FY at1_coupon obs, restatements
# ---------------------------------------------------------------------------


def test_case_a_rejects_missing_balance_sheet_without_explicit_ordinary_proof(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path, "syn-sixk-nobs")
    _add_doc(
        store,
        doc_id="doc-6k-nobs",
        source_key="syn-sixk-nobs",
        adapter="sec_edgar",
        form_family="results_release",
        form_type="6-K",
        fiscal_period="2026Q3",
        period_end="2026-09-30",
        filing_date="2026-11-12",
        source_mime="text/html",
        source_bytes=250_000,
        title="6-K",
        sections=[("section:document", _SIX_K_IS_ONLY, False)],
    )
    obs = [
        _fy_obs(
            source_key="syn-sixk-nobs",
            value=1_200_000_000.0,
            currency="USD",
            source_method="sec_xbrl",
        )
    ]
    assert interim_income(store, "syn-sixk-nobs", "2026-09-30", "USD", obs) is None


def test_case_a_rejects_unrecognized_or_unreconciled_equity_component_on_bs(
    tmp_path: Path,
) -> None:
    # Unrecognized hybrid/perpetual equity component inside parent equity fails positive reconciliation
    bs_with_hybrid = (
        _SIX_K_BS_RECONCILED.replace(
            "| Other comprehensive income (loss) | 20 | 99,900 | (100,100) |\n",
            "| Other comprehensive income (loss) | 20 | 99,900 | (100,100) |\n"
            "| Perpetual subordinated notes | 21 | 500,000 | 500,000 |\n",
        )
        .replace(
            "| Equity attributable to shareholders of the parent company |  | 9,000,000 | 7,400,000 |",
            "| Equity attributable to shareholders of the parent company |  | 9,500,000 | 7,900,000 |",
        )
        .replace(
            "| Total equity |  | 9,005,000 | 7,404,000 |",
            "| Total equity |  | 9,505,000 | 7,904,000 |",
        )
    )
    store = _make_store(tmp_path / "hybrid", "syn-sixk-hybrid")
    _add_doc(
        store,
        doc_id="doc-6k-hybrid",
        source_key="syn-sixk-hybrid",
        adapter="sec_edgar",
        form_family="results_release",
        form_type="6-K",
        fiscal_period="2026Q3",
        period_end="2026-09-30",
        filing_date="2026-11-12",
        source_mime="text/html",
        source_bytes=250_000,
        title="6-K",
        sections=[("section:document", _SIX_K_IS_ONLY + "\n" + bs_with_hybrid, False)],
    )
    obs = [
        _fy_obs(
            source_key="syn-sixk-hybrid",
            value=1_200_000_000.0,
            currency="USD",
            source_method="sec_xbrl",
        )
    ]
    assert interim_income(store, "syn-sixk-hybrid", "2026-09-30", "USD", obs) is None

    # Broken equity sum fails reconciliation
    bs_broken = _SIX_K_BS_RECONCILED.replace("9,000,000", "9,250,000").replace(
        "9,005,000", "9,255,000"
    )
    store2 = _make_store(tmp_path / "broken", "syn-sixk-broken-eq")
    _add_doc(
        store2,
        doc_id="doc-6k-broken-eq",
        source_key="syn-sixk-broken-eq",
        adapter="sec_edgar",
        form_family="results_release",
        form_type="6-K",
        fiscal_period="2026Q3",
        period_end="2026-09-30",
        filing_date="2026-11-12",
        source_mime="text/html",
        source_bytes=250_000,
        title="6-K",
        sections=[("section:document", _SIX_K_IS_ONLY + "\n" + bs_broken, False)],
    )
    obs2 = [
        _fy_obs(
            source_key="syn-sixk-broken-eq",
            value=1_200_000_000.0,
            currency="USD",
            source_method="sec_xbrl",
        )
    ]
    assert interim_income(store2, "syn-sixk-broken-eq", "2026-09-30", "USD", obs2) is None


def test_case_a_accepts_explicit_ordinary_attribution_with_eps_tieout(tmp_path: Path) -> None:
    store = _make_store(tmp_path, "syn-sixk-ord")
    is_explicit_ord = _SIX_K_IS_ONLY.replace(
        "Net income attributable to shareholders of the parent company",
        "Net income attributable to ordinary shareholders",
    )
    _add_doc(
        store,
        doc_id="doc-6k-ord",
        source_key="syn-sixk-ord",
        adapter="sec_edgar",
        form_family="results_release",
        form_type="6-K",
        fiscal_period="2026Q3",
        period_end="2026-09-30",
        filing_date="2026-11-12",
        source_mime="text/html",
        source_bytes=250_000,
        title="6-K",
        sections=[("section:document", is_explicit_ord, False)],
    )
    obs = [
        _fy_obs(
            source_key="syn-sixk-ord",
            value=1_200_000_000.0,
            currency="USD",
            source_method="sec_xbrl",
        )
    ]
    result = interim_income(store, "syn-sixk-ord", "2026-09-30", "USD", obs)
    assert result is not None
    assert result["value"] == pytest.approx(1_548_300_000.0)


@pytest.mark.parametrize(
    "bad_concept",
    [
        "us-gaap:NetIncomeLoss",
        "us-gaap:NetIncomeLossAvailableToCommonStockholdersBasic",
        "us-gaap:NetIncomeLossAvailableToCommonStockholdersDiluted",
    ],
)
def test_rejects_scope_ambiguous_or_incompatible_fy_concepts(
    tmp_path: Path, bad_concept: str
) -> None:
    store = _make_store(tmp_path, "syn-bad-concept")
    _add_doc(
        store,
        doc_id="doc-6k-c",
        source_key="syn-bad-concept",
        adapter="sec_edgar",
        form_family="results_release",
        form_type="6-K",
        fiscal_period="2026Q3",
        period_end="2026-09-30",
        filing_date="2026-11-12",
        source_mime="text/html",
        source_bytes=250_000,
        title="6-K",
        sections=[("section:document", _SIX_K_VALID, False)],
    )
    obs = [
        _fy_obs(
            source_key="syn-bad-concept",
            value=1_200_000_000.0,
            currency="USD",
            source_method="sec_xbrl",
            concept=bad_concept,
        )
    ]
    assert interim_income(store, "syn-bad-concept", "2026-09-30", "USD", obs) is None


def test_respects_fy_at1_coupon_observations_across_cases(tmp_path: Path) -> None:
    # Case A fails closed when a non-zero FY at1_coupon observation exists
    store_a = _make_store(tmp_path / "a", "syn-at1-a")
    _add_doc(
        store_a,
        doc_id="doc-6k-at1",
        source_key="syn-at1-a",
        adapter="sec_edgar",
        form_family="results_release",
        form_type="6-K",
        fiscal_period="2026Q3",
        period_end="2026-09-30",
        filing_date="2026-11-12",
        source_mime="text/html",
        source_bytes=250_000,
        title="6-K",
        sections=[("section:document", _SIX_K_VALID, False)],
    )
    at1_fy_usd = {
        "source_key": "syn-at1-a",
        "metric_key": "at1_coupon",
        "fiscal_year": 2025,
        "fiscal_period": "FY",
        "period_end": "2025-12-31",
        "duration": "12M",
        "basis": "reported",
        "value": -25_000_000.0,
        "currency": "USD",
        "source_method": "llm_pdf",
        "document_id": "fy-doc-1",
        "concept": "llm:at1_coupon",
        "tier": 3,
        "verification_status": "unverified",
    }
    obs_a = [
        _fy_obs(
            source_key="syn-at1-a",
            value=1_200_000_000.0,
            currency="USD",
            source_method="sec_xbrl",
        ),
        at1_fy_usd,
    ]
    assert interim_income(store_a, "syn-at1-a", "2026-09-30", "USD", obs_a) is None

    # Case B fails closed when a non-zero FY at1_coupon observation contradicts nil prior-FY AT1
    store_b = _make_store(tmp_path / "b", "syn-at1-b")
    _add_doc(
        store_b,
        doc_id="doc-fs-b",
        source_key="syn-at1-b",
        adapter="earnings_watch",
        form_family="financial_statements",
        form_type="financial_statements",
        fiscal_period=None,
        period_end=None,
        filing_date="2026-09-30",
        source_mime="application/pdf",
        source_bytes=900_000,
        title="Financial-Statements-30-09-2026-EN",
        sections=[
            ("page:3", _PDF_CASE_B_BS, False),
            ("page:4", _PDF_CASE_B_IS, False),
            ("page:22", _PDF_CASE_B_EPS, False),
        ],
    )
    obs_b = [
        _fy_obs(source_key="syn-at1-b", value=800_000_000.0, currency="EUR"),
        {**at1_fy_usd, "source_key": "syn-at1-b", "currency": "EUR", "value": 10_000_000.0},
    ]
    assert interim_income(store_b, "syn-at1-b", "2026-09-30", "EUR", obs_b) is None

    # Case C fails closed when FY at1_coupon observation contradicts FY CF AT1 coupon,
    # and passes when it matches.
    store_c = _make_store(tmp_path / "c", "syn-at1-c")
    _add_doc(
        store_c,
        doc_id="doc-rr-c",
        source_key="syn-at1-c",
        adapter="earnings_watch",
        form_family="results_release",
        form_type="results_release",
        fiscal_period="2026Q3",
        period_end="9M 2026",
        filing_date="2026-11-05",
        source_mime="application/pdf",
        source_bytes=1_200_000,
        title="Group Financial Results 9M 2026",
        sections=[
            ("page:30", _PDF_CASE_C_IS, False),
            ("page:32", _PDF_CASE_C_BS, False),
            ("page:33", _PDF_CASE_C_SOCE_2026, False),
            ("page:34", _PDF_CASE_C_SOCE_2025, False),
            ("page:52", _PDF_CASE_C_RECON, False),
            ("page:56", _PDF_CASE_C_EPS, False),
        ],
    )
    _add_doc(
        store_c,
        doc_id="doc-ar-c",
        source_key="syn-at1-c",
        adapter="earnings_watch",
        form_family="annual_report",
        form_type="annual_report",
        fiscal_period="2025FY",
        period_end="FY2025",
        filing_date="2026-03-31",
        source_mime="application/pdf",
        source_bytes=12_000_000,
        title="Synthetic Holdings Annual Financial Report 2025",
        sections=[
            ("page:395", _PDF_CASE_C_FY_CF, False),
            ("page:473", _PDF_CASE_C_FY_EPS, False),
        ],
    )
    obs_c_conflict = [
        _fy_obs(source_key="syn-at1-c", value=320_000_000.0, currency="EUR"),
        {**at1_fy_usd, "source_key": "syn-at1-c", "currency": "EUR", "value": 22_000_000.0},
    ]
    assert interim_income(store_c, "syn-at1-c", "2026-09-30", "EUR", obs_c_conflict) is None

    obs_c_match = [
        _fy_obs(source_key="syn-at1-c", value=320_000_000.0, currency="EUR"),
        {**at1_fy_usd, "source_key": "syn-at1-c", "currency": "EUR", "value": -15_000_000.0},
    ]
    res_c = interim_income(store_c, "syn-at1-c", "2026-09-30", "EUR", obs_c_match)
    assert res_c is not None
    assert res_c["value"] == pytest.approx(323_300_000.0)


def test_rejects_comparative_restatement_across_cases(tmp_path: Path) -> None:
    # Case A: comparative column labeled Restated
    store_a = _make_store(tmp_path / "ra", "syn-rest-a")
    _add_doc(
        store_a,
        doc_id="doc-6k-rest",
        source_key="syn-rest-a",
        adapter="sec_edgar",
        form_family="results_release",
        form_type="6-K",
        fiscal_period="2026Q3",
        period_end="2026-09-30",
        filing_date="2026-11-12",
        source_mime="text/html",
        source_bytes=250_000,
        title="6-K",
        sections=[
            (
                "section:document",
                _SIX_K_VALID.replace("09/30/2025", "09/30/2025 (Restated)"),
                False,
            )
        ],
    )
    obs_a = [
        _fy_obs(
            source_key="syn-rest-a",
            value=1_200_000_000.0,
            currency="USD",
            source_method="sec_xbrl",
        )
    ]
    assert interim_income(store_a, "syn-rest-a", "2026-09-30", "USD", obs_a) is None

    # Case A: silent comparative restatement caught via contradicting verified prior interim obs
    store_a2 = _make_store(tmp_path / "ra2", "syn-rest-a2")
    _add_doc(
        store_a2,
        doc_id="doc-6k-rest2",
        source_key="syn-rest-a2",
        adapter="sec_edgar",
        form_family="results_release",
        form_type="6-K",
        fiscal_period="2026Q3",
        period_end="2026-09-30",
        filing_date="2026-11-12",
        source_mime="text/html",
        source_bytes=250_000,
        title="6-K",
        sections=[("section:document", _SIX_K_VALID, False)],
    )
    obs_a2 = [
        _fy_obs(
            source_key="syn-rest-a2",
            value=1_200_000_000.0,
            currency="USD",
            source_method="sec_xbrl",
        ),
        {
            "source_key": "syn-rest-a2",
            "metric_key": "net_income",
            "fiscal_year": 2025,
            "fiscal_period": "Q3",
            "period_end": "2025-09-30",
            "duration": "9M",
            "basis": "reported",
            "value": 900_000_000.0,
            "currency": "USD",
            "source_method": "sec_xbrl",
            "document_id": "prev-q3-doc",
            "concept": "ifrs-full:ProfitLossAttributableToOwnersOfParent",
            "tier": 1,
            "verification_status": "verified",
        },
    ]
    assert interim_income(store_a2, "syn-rest-a2", "2026-09-30", "USD", obs_a2) is None

    # Case B: comparative period labeled Re-presented
    store_b = _make_store(tmp_path / "rb", "syn-rest-b")
    _add_doc(
        store_b,
        doc_id="doc-fs-rest-b",
        source_key="syn-rest-b",
        adapter="earnings_watch",
        form_family="financial_statements",
        form_type="financial_statements",
        fiscal_period=None,
        period_end=None,
        filing_date="2026-09-30",
        source_mime="application/pdf",
        source_bytes=900_000,
        title="Financial-Statements-30-09-2026-EN",
        sections=[
            ("page:3", _PDF_CASE_B_BS, False),
            (
                "page:4",
                _PDF_CASE_B_IS.replace("30.09.2025", "30.09.2025 (Re-presented)"),
                False,
            ),
            ("page:22", _PDF_CASE_B_EPS, False),
        ],
    )
    obs_b = [_fy_obs(source_key="syn-rest-b", value=800_000_000.0, currency="EUR")]
    assert interim_income(store_b, "syn-rest-b", "2026-09-30", "EUR", obs_b) is None

    # Case C: comparative period labeled Restated
    store_c = _make_store(tmp_path / "rc", "syn-rest-c")
    _add_doc(
        store_c,
        doc_id="doc-rr-rest-c",
        source_key="syn-rest-c",
        adapter="earnings_watch",
        form_family="results_release",
        form_type="results_release",
        fiscal_period="2026Q3",
        period_end="9M 2026",
        filing_date="2026-11-05",
        source_mime="application/pdf",
        source_bytes=1_200_000,
        title="Group Financial Results 9M 2026",
        sections=[
            (
                "page:30",
                _PDF_CASE_C_IS.replace("2026         2025", "2026    2025 (Restated)"),
                False,
            ),
            ("page:32", _PDF_CASE_C_BS, False),
            ("page:33", _PDF_CASE_C_SOCE_2026, False),
            ("page:34", _PDF_CASE_C_SOCE_2025, False),
            ("page:52", _PDF_CASE_C_RECON, False),
            ("page:56", _PDF_CASE_C_EPS, False),
        ],
    )
    _add_doc(
        store_c,
        doc_id="doc-ar-rest-c",
        source_key="syn-rest-c",
        adapter="earnings_watch",
        form_family="annual_report",
        form_type="annual_report",
        fiscal_period="2025FY",
        period_end="FY2025",
        filing_date="2026-03-31",
        source_mime="application/pdf",
        source_bytes=12_000_000,
        title="Synthetic Holdings Annual Financial Report 2025",
        sections=[
            ("page:395", _PDF_CASE_C_FY_CF, False),
            ("page:473", _PDF_CASE_C_FY_EPS, False),
        ],
    )
    obs_c = [_fy_obs(source_key="syn-rest-c", value=320_000_000.0, currency="EUR")]
    assert interim_income(store_c, "syn-rest-c", "2026-09-30", "EUR", obs_c) is None
