"""Fail-first synthetic tests for comparative equity and accrued-AT1 income supplements."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from filings_library.financials import build_financial_statements
from filings_library.models import (
    CompanyTarget,
    DocumentRecord,
    ExtractedSection,
    FormFamily,
    SourceAdapter,
)
from filings_library.ordinary_returns import equity_return
from filings_library.store import FilingsStore
from filings_library.supplemental_income import supplementary_income


def _make_store(tmp_path: Path) -> FilingsStore:
    tmp_path.mkdir(parents=True, exist_ok=True)
    store = FilingsStore(tmp_path / "filings.sqlite3")
    store.upsert_company(
        CompanyTarget(source_key="synth-bank", ticker="SYNB", name="Synthetic Bank")
    )
    return store


def _add_pdf(
    store: FilingsStore,
    *,
    doc_id: str,
    form_family: FormFamily,
    fiscal_period: str | None,
    filing_date: str,
    pages: list[tuple[str, str]],
    source_key: str = "synth-bank",
) -> None:
    store.upsert_document(
        DocumentRecord(
            document_id=doc_id,
            source_key=source_key,
            adapter=SourceAdapter.EARNINGS_WATCH,
            external_id=doc_id,
            form_family=form_family,
            form_type=form_family.value,
            period_end=None,
            filing_date=filing_date,
            title=f"Synthetic {form_family.value}",
            source_url=f"https://example.invalid/{doc_id}.pdf",
            source_mime="application/pdf",
            source_sha256=doc_id.ljust(64, "0")[:64],
            source_bytes=12345,
        )
    )
    store.conn.execute(
        "UPDATE documents SET fiscal_period=? WHERE document_id=?", (fiscal_period, doc_id)
    )
    store.replace_sections(
        doc_id,
        [
            ExtractedSection(
                locator=loc,
                title=loc,
                ordinal=idx,
                markdown=md,
                ocr_used=False,
            )
            for idx, (loc, md) in enumerate(pages)
        ],
    )


def _italian_is_page(
    *,
    col1: str,
    col2: str,
    unit: str = "(millions of euro)",
    net1: int,
    net2: int,
    min1: int,
    min2: int,
    parent1: int | None = None,
    parent2: int | None = None,
) -> str:
    p1 = net1 + min1 if parent1 is None else parent1
    p2 = net2 + min2 if parent2 is None else parent2
    return f"""Consolidated financial statements
Consolidated income statement
{unit}
{col1} {col2} Changes
amount %
330. Net income (loss) {net1:,} {net2:,} {net1 - net2:,} 5.0
340. Minority interests {min1:,} {min2:,} {min1 - min2:,} 1.0
350. Parent Company’s net income (loss) {p1:,} {p2:,} {p1 - p2:,} 5.1
Basic EPS - Euro 0.50 0.45
Diluted EPS - Euro 0.50 0.45
"""


def _italian_own_funds_page(
    *,
    as_of: str,
    coupon_eur_m: int,
    footnote_num: int = 35,
    extra_clause: str = "",
) -> str:
    return f"""Report on operations – Balance sheet aggregates
Own funds
As at {as_of}, Own funds amounted to 50,000 million euro.
For the purposes of calculating own funds as at {as_of}, foreseeable charges{footnote_num} were taken into account.
{footnote_num} Coupons accrued on the Additional Tier 1 issues ({coupon_eur_m} million euro){extra_clause}.
"""


def _italian_bs_and_cet1_pages(
    *,
    cur_col: str,
    fy_col: str,
    intang_cur: int,
    intang_fy: int,
    at1_cur: int,
    at1_fy: int,
    nci_cur: int,
    nci_fy: int,
    ni_cur: int,
    ni_fy: int,
    reserves_cur: int,
    reserves_fy: int,
    share_cap: int = 10_000,
    val_res_cur: int = -1_000,
    val_res_fy: int = -1_200,
    share_prem_cur: int = 20_000,
    share_prem_fy: int = 20_000,
    treasury_cur: int = -1_500,
    treasury_fy: int = -200,
    interim_div_fy: int = -2_000,
    cet1_group_override: int | None = None,
) -> list[tuple[str, str]]:
    group_cur = (
        val_res_cur + at1_cur + reserves_cur + share_prem_cur + share_cap + treasury_cur + ni_cur
    )
    group_fy = (
        val_res_fy
        + at1_fy
        + reserves_fy
        + interim_div_fy
        + share_prem_fy
        + share_cap
        + treasury_fy
        + ni_fy
    )
    tot_eq_fy = group_fy + nci_fy
    tot_assets_cur = 800_000
    tot_assets_fy = 780_000

    p_assets = f"""Consolidated financial statements
Consolidated balance sheet
(millions of euro)
Assets {cur_col} {fy_col} Changes
amount %
90. Property and equipment 7,000 7,200 -200 -2.8
100. Intangible assets {intang_cur:,} {intang_fy:,} {intang_cur - intang_fy:,} -1.0
of which:
- goodwill 3,000 3,000 - -
Total assets {tot_assets_cur:,} {tot_assets_fy:,} 20,000 2.6
"""
    p_liab = f"""Consolidated financial statements
Consolidated balance sheet
(millions of euro)
Liabilities and Shareholders' Equity {cur_col} {fy_col} Changes
amount %
120. Valuation reserves {val_res_cur:,} {val_res_fy:,} 200 -16.7
130. Redeemable shares - - -
140. Equity instruments {at1_cur:,} {at1_fy:,} {at1_cur - at1_fy:,} 10.0
150. Reserves {reserves_cur:,} {reserves_fy:,} {reserves_cur - reserves_fy:,} 5.0
155. Interim dividend (-) - {interim_div_fy:,} {interim_div_fy:,}
160. Share premium reserve {share_prem_cur:,} {share_prem_fy:,} 0 0.0
170. Share capital {share_cap:,} {share_cap:,} - -
180. Treasury shares (-) {treasury_cur:,} {treasury_fy:,} -1,300
190. Minority interests (+/-) {nci_cur:,} {nci_fy:,} {nci_cur - nci_fy:,} 2.0
200. Net income (loss) (+/-) {ni_cur:,} {ni_fy:,} {ni_cur - ni_fy:,} -10.0
Total liabilities and shareholders’ equity {tot_assets_cur:,} {tot_assets_fy:,} 20,000 2.6
"""
    cet1_group = group_cur if cet1_group_override is None else cet1_group_override
    cet1_tot = cet1_group + nci_cur
    p_cet1 = f"""Report on operations – Balance sheet aggregates
Reconciliation of Shareholders’ equity and Common Equity Tier 1 capital
(millions of euro)
{cur_col} {fy_col}
Group Shareholders' equity {cet1_group:,} {group_fy:,}
Minority interests {nci_cur:,} {nci_fy:,}
Shareholders' equity as per the Balance Sheet {cet1_tot:,} {tot_eq_fy:,}
"""
    return [("page:5", p_assets), ("page:6", p_liab), ("page:11", p_cet1)]


def _reclassified_reconciliation_pages(
    *,
    cover_title: str = "2026\nConsolidated interim report\nas at 30 September 2026",
    as_of_long: str = "30 September 2026",
    col_short: str = "30/09/26",
    intang: float = 3_100.5,
    goodwill: float = 1_800.2,
    val_res: float = -50.0,
    reserves: float = 4_000.0,
    share_prem: float = 3_000.0,
    share_cap: float = 15_000.0,
    net_profit: float = 1_550.0,
    nci: float = 2_000.0,
    total_assets: float = 200_000.0,
    group_eq_override: float | None = None,
) -> list[tuple[str, str]]:
    group_eq = (
        group_eq_override
        if group_eq_override is not None
        else round(val_res + reserves + share_prem + share_cap + net_profit, 1)
    )
    p_assets = f"""Reconciliation of the reclassified balance sheet and related accounting schedule as at {as_of_long}
Balance-sheet Items - Assets {col_short} {col_short} Reclassified Balance sheet items - Assets
90 Property, plant and equipment 2,500.0 - - 25.0 2,525.0 Property, plant and equipment
100 Intangible assets {intang:,.1f} - - - {intang:,.1f} Intangible assets
- of which goodwill {goodwill:,.1f} - - - {goodwill:,.1f} -of which goodwill
Total Assets {total_assets:,.1f} - - - - - - {total_assets:,.1f} Total Assets
"""
    val_str = f"({abs(val_res):,.1f})" if val_res < 0 else f"{val_res:,.1f}"
    p_liab = f"""Interim Report on Operations
Balance-sheet Items - Liabilities {col_short} {col_short} Reclassified Balance-sheet Items - Liabilities
120 Valuation reserves {val_str} {abs(val_res):,.1f} -
150 Reserves {reserves:,.1f} ({reserves:,.1f}) -
{group_eq:,.1f} Group net equity
{val_str} {val_str} a) Valuation reserves
- b) Redeemable shares
- c) Equity Instruments
{reserves:,.1f} {reserves:,.1f} d) Reserves
160 Share premium {share_prem:,.1f} {share_prem:,.1f} e) Share premium
170 Share capital {share_cap:,.1f} {share_cap:,.1f} f) Share capital
- - g) Treasury shares (-)
{net_profit:,.1f} {net_profit:,.1f} h) Net profit (loss) for the period
180 Treasury shares (-) - - -
190 Non-controlling interests (+/-) {nci:,.1f} {nci:,.1f} Non-controlling interests
200 Profit (loss) for the period (+/-) {net_profit:,.1f} ({net_profit:,.1f}) -
Total Liabilities and Shareholders' Equity {total_assets:,.1f} - - - - - - - - {total_assets:,.1f} Total Liabilities and Shareholders' Equity
"""
    return [("page:1", cover_title), ("page:12", p_assets), ("page:13", p_liab)]


def _grouped_fixed_assets_bs_page(
    *,
    cur_col: str,
    fy_col: str,
    issued_cur: int,
    at1_cur: int,
    retained_cur: int,
    ni_cur: int,
    oci_cur: int,
    nci_cur: int,
    fixed_cur: int = 50_000,
    goodwill_cur: int = 4_000,
    issued_fy: int = 18_000,
    at1_fy: int = 8_000,
    retained_fy: int = 30_000,
    ni_fy: int = 4_000,
    oci_fy: int = -500,
    nci_fy: int = 7_500,
    group_cur_override: int | None = None,
) -> str:
    sub_cur = issued_cur + at1_cur + retained_cur + ni_cur
    group_cur = (sub_cur + oci_cur) if group_cur_override is None else group_cur_override
    tot_eq_cur = group_cur + nci_cur
    liab_cur = 1_400_000
    tot_cur = liab_cur + tot_eq_cur

    sub_fy = issued_fy + at1_fy + retained_fy + ni_fy
    group_fy = sub_fy + oci_fy
    tot_eq_fy = group_fy + nci_fy
    liab_fy = 1_350_000
    tot_fy = liab_fy + tot_eq_fy

    def fmt(v: int) -> str:
        return f"({abs(v):,})" if v < 0 else f"{v:,}"

    return f"""CONSOLIDATED BALANCE SHEET
In EUR m {cur_col} {fy_col}
Tangible and intangible fixed assets {fixed_cur:,} {fixed_cur:,}
Goodwill {goodwill_cur:,} {goodwill_cur:,}
Total {tot_cur:,} {tot_fy:,}
In EUR m {cur_col} {fy_col}
Total liabilities {liab_cur:,} {liab_fy:,}
Shareholder's equity - -
Shareholders' equity, Group share - -
Issued common stocks and capital reserves {issued_cur:,} {issued_fy:,}
Other equity instruments {at1_cur:,} {at1_fy:,}
Retained earnings {retained_cur:,} {retained_fy:,}
Net income {ni_cur:,} {ni_fy:,}
Sub-total {sub_cur:,} {sub_fy:,}
Unrealised or deferred capital gains and losses {fmt(oci_cur)} {fmt(oci_fy)}
Sub-total equity, Group share {group_cur:,} {group_fy:,}
Non-controlling interests {nci_cur:,} {nci_fy:,}
Total equity {tot_eq_cur:,} {tot_eq_fy:,}
Total {tot_cur:,} {tot_fy:,}
"""


# ---------------------------------------------------------------------------
# Statutory parent profit + Own Funds accrued AT1 + dated opening TBV
# ---------------------------------------------------------------------------


def _seed_italian_three_reports(
    store: FilingsStore,
    *,
    fy_parent: int = 8_000,
    ytd_parent: int = 7_000,
    prior_ytd_comp_in_26: int = 6_500,
    prior_ytd_in_25: int = 6_500,
    fy_ni_comp_in_26_bs: int = 8_000,
    c_fy: int = 350,
    c_ytd: int = 280,
    c_prior: int = 260,
    own_funds_date_26: str = "30 September 2026",
    cet1_group_override_25: int | None = None,
) -> dict[str, dict[str, Any]]:
    _add_pdf(
        store,
        doc_id="ar-2025",
        form_family=FormFamily.ANNUAL_REPORT,
        fiscal_period="2025FY",
        filing_date="2026-04-03",
        pages=[
            (
                "page:13",
                _italian_own_funds_page(
                    as_of="31 December 2025",
                    coupon_eur_m=c_fy,
                    footnote_num=4,
                    extra_clause=" and proposed assignment to charitable contributions (20 million euro)",
                ),
            ),
            (
                "page:58",
                _italian_is_page(
                    col1="2025",
                    col2="2024",
                    net1=fy_parent + 20,
                    net2=7_400,
                    min1=-20,
                    min2=10,
                ),
            ),
        ],
    )
    pages_26 = _italian_bs_and_cet1_pages(
        cur_col="30.09.2026",
        fy_col="31.12.2025",
        intang_cur=8_000,
        intang_fy=8_100,
        at1_cur=7_000,
        at1_fy=6_000,
        nci_cur=100,
        nci_fy=110,
        ni_cur=ytd_parent,
        ni_fy=fy_ni_comp_in_26_bs,
        reserves_cur=15_500,
        reserves_fy=14_000,
    )
    pages_26.extend(
        [
            (
                "page:7",
                _italian_is_page(
                    col1="30.09.2026",
                    col2="30.09.2025",
                    net1=ytd_parent + 30,
                    net2=prior_ytd_comp_in_26 + 20,
                    min1=-30,
                    min2=-20,
                ),
            ),
            (
                "page:10",
                _italian_own_funds_page(
                    as_of=own_funds_date_26, coupon_eur_m=c_ytd, footnote_num=2
                ),
            ),
        ]
    )
    _add_pdf(
        store,
        doc_id="ir-2026q3",
        form_family=FormFamily.INTERIM_REPORT,
        fiscal_period="2026Q3",
        filing_date="undated",
        pages=pages_26,
    )
    pages_25 = _italian_bs_and_cet1_pages(
        cur_col="30.09.2025",
        fy_col="31.12.2024",
        intang_cur=8_200,
        intang_fy=8_300,
        at1_cur=6_000,
        at1_fy=6_500,
        nci_cur=120,
        nci_fy=115,
        ni_cur=prior_ytd_in_25,
        ni_fy=7_410,
        reserves_cur=14_700,
        reserves_fy=13_000,
        cet1_group_override=cet1_group_override_25,
    )
    pages_25.extend(
        [
            (
                "page:7",
                _italian_is_page(
                    col1="30.09.2025",
                    col2="30.09.2024",
                    net1=prior_ytd_in_25 + 20,
                    net2=6_100,
                    min1=-20,
                    min2=-10,
                ),
            ),
            (
                "page:10",
                _italian_own_funds_page(
                    as_of="30 September 2025", coupon_eur_m=c_prior, footnote_num=3
                ),
            ),
        ]
    )
    _add_pdf(
        store,
        doc_id="ir-2025q3",
        form_family=FormFamily.INTERIM_REPORT,
        fiscal_period="2025Q3",
        filing_date="undated",
        pages=pages_25,
    )
    return {
        "2026-Q3": {
            "period_end": "2026-09-30",
            "currency": "EUR",
            "book_value": 50_000_000_000.0,
            "intangibles": 8_000_000_000.0,
            "tangible_book_value": 42_000_000_000.0,
        }
    }


def test_accrued_at1_rollforward_and_dated_opening_tbv(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        bridges = _seed_italian_three_reports(store)
        result = supplementary_income(store, "synth-bank", "2026-09-30", "EUR", bridges, None)
        assert result is not None
        # (8000 + 7000 - 6500) - (350 + 280 - 260) = 8500 - 370 = 8130 EUR m
        assert result["value"] == pytest.approx(8_130_000_000.0)
        assert result["currency"] == "EUR"
        assert result["period_end"] == "2026-09-30"
        assert result["document_id"] == "ir-2026q3"
        assert result["annual_document_id"] == "ar-2025"
        assert result["prior_document_id"] == "ir-2025q3"
        detail = result["detail"].lower()
        assert "accrued" in detail and "at1" in detail and "ias 33" in detail

        opening = result["opening"]
        assert opening["period_end"] == "2025-09-30"
        assert opening["document_id"] == "ir-2025q3"
        assert opening["book_value"] == pytest.approx(48_700_000_000.0)
        assert opening["tangible_book_value"] == pytest.approx(40_500_000_000.0)

        rotbv = equity_return(result, bridges, "tangible_book_value")
        assert rotbv is not None
        assert rotbv["val"] == 19.71
    finally:
        store.close()


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"prior_ytd_comp_in_26": 6_450},  # restated 9M25 comparative vs reported 9M25
        {"fy_ni_comp_in_26_bs": 7_950},  # restated FY25 net income in 9M26 BS
        {"own_funds_date_26": "30 June 2026"},  # wrong Own Funds date
        {"c_fy": 100, "c_ytd": 100, "c_prior": 250},  # negative net AT1 deduction
    ],
)
def test_accrued_at1_rollforward_rejects_restatement_and_date_errors(
    tmp_path: Path, bad_kwargs: dict[str, Any]
) -> None:
    store = _make_store(tmp_path)
    try:
        bridges = _seed_italian_three_reports(store, **bad_kwargs)
        result = supplementary_income(store, "synth-bank", "2026-09-30", "EUR", bridges, None)
        assert result is None
    finally:
        store.close()


def test_accrued_at1_opening_rejects_cet1_tie_contradiction(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        bridges = _seed_italian_three_reports(store, cet1_group_override_25=54_999)
        result = supplementary_income(store, "synth-bank", "2026-09-30", "EUR", bridges, None)
        assert result is not None
        assert "opening" not in result
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Null-period interim report cover + reclassified BS reconciliation
# ---------------------------------------------------------------------------


def test_null_period_interim_reconciliation_replaces_stale_carried_deduction(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    try:
        _add_pdf(
            store,
            doc_id="ir-null-2026q3",
            form_family=FormFamily.INTERIM_REPORT,
            fiscal_period=None,
            filing_date="undated",
            pages=_reclassified_reconciliation_pages(),
        )
        bridges: dict[str, dict[str, Any]] = {
            "FY2025": {
                "period_end": "2025-12-31",
                "currency": "EUR",
                "book_value": 10_000_000_000.0,
                "intangibles": 150_000_000.0,
                "tangible_book_value": 9_850_000_000.0,
            },
            "2026-Q3": {
                "period_end": "2026-09-30",
                "currency": "EUR",
                "book_value": 23_500_000_000.0,
                "nci": 2_000_000_000.0,
                "intangibles": 150_000_000.0,
                "intangibles_carried_forward": True,
                "intangibles_carried_from": "2025-12-31",
                "tangible_book_value": 23_350_000_000.0,
            },
        }
        supplementary_income(store, "synth-bank", "2026-09-30", "EUR", bridges, None)
        cur = bridges["2026-Q3"]
        assert cur["intangibles"] == pytest.approx(3_100_500_000.0)
        assert cur["tangible_book_value"] == pytest.approx(20_399_500_000.0)
        assert "intangibles_carried_forward" not in cur
        assert "intangibles_carried_from" not in cur
        assert cur["equity_evidence"]["document_id"] == "ir-null-2026q3"
        assert cur["equity_evidence"]["locator"] == "page:12, page:13"
        assert "2025-Q3" not in bridges
        assert bridges["FY2025"]["tangible_book_value"] == pytest.approx(9_850_000_000.0)
    finally:
        store.close()


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"cover_title": "2026\nSeparate interim report\nas at 30 September 2026"},
        {"cover_title": "2026\nConsolidated interim report\nas at 30 June 2026"},
        {"group_eq_override": 23_600.0},
        {"goodwill": 3_500.0},
        {"reserves": 5_000.0},
    ],
)
def test_null_period_interim_reconciliation_rejects_adversarial_negatives(
    tmp_path: Path, bad_kwargs: dict[str, Any]
) -> None:
    store = _make_store(tmp_path)
    try:
        _add_pdf(
            store,
            doc_id="ir-null-bad",
            form_family=FormFamily.INTERIM_REPORT,
            fiscal_period=None,
            filing_date="undated",
            pages=_reclassified_reconciliation_pages(**bad_kwargs),
        )
        bridges: dict[str, dict[str, Any]] = {
            "2026-Q3": {
                "period_end": "2026-09-30",
                "currency": "EUR",
                "book_value": 23_500_000_000.0,
                "nci": 2_000_000_000.0,
                "intangibles": 150_000_000.0,
                "intangibles_carried_forward": True,
                "intangibles_carried_from": "2025-12-31",
                "tangible_book_value": 23_350_000_000.0,
            }
        }
        supplementary_income(store, "synth-bank", "2026-09-30", "EUR", bridges, None)
        assert bridges["2026-Q3"]["intangibles_carried_from"] == "2025-12-31"
        assert bridges["2026-Q3"]["tangible_book_value"] == pytest.approx(23_350_000_000.0)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Statutory ordinary book only (grouped fixed assets), preserve FY TBV
# ---------------------------------------------------------------------------


def test_grouped_fixed_assets_recovers_opening_ordinary_book_without_carrying_intangibles(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    try:
        _add_pdf(
            store,
            doc_id="rel-2025q3-grp",
            form_family=FormFamily.RESULTS_RELEASE,
            fiscal_period="2025Q3",
            filing_date="2025-10-30",
            pages=[
                (
                    "page:15",
                    _grouped_fixed_assets_bs_page(
                        cur_col="30/09/2025",
                        fy_col="31/12/2024",
                        issued_cur=20_000,
                        at1_cur=9_000,
                        retained_cur=35_000,
                        ni_cur=4_000,
                        oci_cur=-500,
                        nci_cur=8_000,
                    ),
                )
            ],
        )
        bridges: dict[str, dict[str, Any]] = {
            "2026-Q3": {
                "period_end": "2026-09-30",
                "currency": "EUR",
                "book_value": 60_500_000_000.0,
                "tangible_book_value": None,
                "unresolved_fixed_assets": 50_000_000_000.0,
            }
        }
        income = {
            "value": 5_950_000_000.0,
            "period_end": "2026-09-30",
            "currency": "EUR",
            "document_id": "rel-2026q3-grp",
            "locator": "page:14",
        }
        result = supplementary_income(store, "synth-bank", "2026-09-30", "EUR", bridges, income)
        assert result is not None
        opening = result["opening"]
        assert opening["book_value"] == pytest.approx(58_500_000_000.0)
        assert opening.get("tangible_book_value") is None

        roe = equity_return(result, bridges, "book_value")
        assert roe is not None
        assert roe["val"] == 10.0
        assert equity_return(result, bridges, "tangible_book_value") is None
    finally:
        store.close()


def test_grouped_fixed_assets_does_not_displace_separate_fy_tangible_book(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    try:
        _add_pdf(
            store,
            doc_id="rel-2026q3-grp",
            form_family=FormFamily.RESULTS_RELEASE,
            fiscal_period="2026Q3",
            filing_date="undated",
            pages=[
                (
                    "page:14",
                    _grouped_fixed_assets_bs_page(
                        cur_col="30/09/2026",
                        fy_col="31/12/2025",
                        issued_cur=17_000,
                        at1_cur=11_000,
                        retained_cur=39_000,
                        ni_cur=5_000,
                        oci_cur=-500,
                        nci_cur=8_500,
                    ),
                )
            ],
        )
        bridges: dict[str, dict[str, Any]] = {
            "FY2025": {
                "period_end": "2025-12-31",
                "currency": "EUR",
                "book_value": 51_500_000_000.0,
                "intangibles": 7_500_000_000.0,
                "tangible_book_value": 44_000_000_000.0,
            }
        }
        supplementary_income(store, "synth-bank", "2026-09-30", "EUR", bridges, None)
        assert "2026-Q3" not in bridges
        stmts = build_financial_statements([], template="bank", bank_bs_bridge=bridges)
        assert stmts["valuation_inputs"]["tangible_book_value"] == pytest.approx(44_000_000_000.0)
    finally:
        store.close()


def test_grouped_fixed_assets_rejects_component_sum_contradiction(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        _add_pdf(
            store,
            doc_id="rel-2025q3-bad-sum",
            form_family=FormFamily.RESULTS_RELEASE,
            fiscal_period="2025Q3",
            filing_date="2025-10-30",
            pages=[
                (
                    "page:15",
                    _grouped_fixed_assets_bs_page(
                        cur_col="30/09/2025",
                        fy_col="31/12/2024",
                        issued_cur=20_000,
                        at1_cur=9_000,
                        retained_cur=35_000,
                        ni_cur=4_000,
                        oci_cur=-500,
                        nci_cur=8_000,
                        group_cur_override=67_999,
                    ),
                )
            ],
        )
        bridges: dict[str, dict[str, Any]] = {
            "2026-Q3": {
                "period_end": "2026-09-30",
                "currency": "EUR",
                "book_value": 60_500_000_000.0,
                "tangible_book_value": None,
                "unresolved_fixed_assets": 50_000_000_000.0,
            }
        }
        income = {
            "value": 5_950_000_000.0,
            "period_end": "2026-09-30",
            "currency": "EUR",
            "document_id": "rel-2026q3-grp",
            "locator": "page:14",
        }
        result = supplementary_income(store, "synth-bank", "2026-09-30", "EUR", bridges, income)
        assert result is not None
        assert "opening" not in result
    finally:
        store.close()


def test_accrued_at1_ignores_attachments_duplicate_and_handles_wrapped_assets_header(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    try:
        bridges = _seed_italian_three_reports(store)
        # Replace ir-2025q3 page:5 with wrapped Assets header and add an Attachments duplicate
        secs = store.get_sections("ir-2025q3")
        updated = []
        for s in secs:
            md = s.markdown
            if s.locator == "page:5":
                md = md.replace(
                    "Assets 30.09.2025 31.12.2024 Changes",
                    "30.09.2025 31.12.2024 Changes\nAssets",
                )
            updated.append(
                ExtractedSection(
                    locator=s.locator,
                    title=s.title,
                    ordinal=s.ordinal,
                    markdown=md,
                    ocr_used=False,
                )
            )
        updated.append(
            ExtractedSection(
                locator="page:138",
                title="page:138",
                ordinal=len(updated),
                markdown=secs[0].markdown.replace(
                    "Consolidated financial statements", "Attachments"
                ),
                ocr_used=False,
            )
        )
        store.replace_sections("ir-2025q3", updated)
        result = supplementary_income(store, "synth-bank", "2026-09-30", "EUR", bridges, None)
        assert result is not None
        assert result["opening"]["locator"] == "page:11, page:6, page:5"
        assert result["opening"]["tangible_book_value"] == pytest.approx(40_500_000_000.0)
    finally:
        store.close()


def test_ordinary_return_has_its_own_interim_dates_when_tangible_book_is_annual(
    tmp_path: Path,
) -> None:
    from filings_library.financials import compute_bank_valuation

    store = _make_store(tmp_path)
    try:
        for year in [2025, 2026]:
            _add_pdf(
                store,
                doc_id=f"rel-{year}",
                form_family=FormFamily.RESULTS_RELEASE,
                fiscal_period=f"{year}Q3",
                filing_date=f"{year}-11-01",
                pages=[
                    (
                        "page:3",
                        _grouped_fixed_assets_bs_page(
                            cur_col=f"30/09/{year}",
                            fy_col=f"31/12/{year - 1}",
                            issued_cur=17_000,
                            at1_cur=9_000,
                            retained_cur=35_000 if year == 2025 else 38_000,
                            ni_cur=4_000,
                            oci_cur=-500,
                            nci_cur=8_000,
                        ),
                    )
                ],
            )
        bridges: dict[str, dict[str, Any]] = {
            "FY2025": dict(
                period_end="2025-12-31",
                currency="EUR",
                book_value=51_500e6,
                tangible_book_value=44_000e6,
                intangibles=7_500e6,
            )
        }
        income = dict(
            value=5700e6,
            period_end="2026-09-30",
            currency="EUR",
            document_id="rel-2026",
            locator="page:4",
        )
        enriched = supplementary_income(store, "synth-bank", "2026-09-30", "EUR", bridges, income)
        assert enriched and enriched.get("closing", {}).get("book_value") == 58_500e6
        assert set(bridges) == {"FY2025"}
        stmts = build_financial_statements(
            [], template="bank", bank_bs_bridge=bridges, ordinary_income=enriched
        )
        inputs = stmts["valuation_inputs"]
        assert inputs["bs_period_end"] == "2025-12-31" and inputs["tangible_book_value"] == 44_000e6
        val = compute_bank_valuation(inputs, market_cap=88_000e6, market_currency="EUR")
        assert val and val["roe_pct"] == 10 and val["p_to_tbv"] == 2 and val["rotbv_pct"] is None
        assert (
            next(r for r in stmts["ratios"] if r["key"] == "roe_pct")["values"]["LTM"]["val"] == 10
        )
        assert (
            equity_return(
                dict(enriched, closing=dict(enriched["closing"], period_end="2026-06-30")),
                bridges,
                "book_value",
            )
            is None
        )
        enriched["closing"]["period_end"] = "2026-06-30"
        mismatched = compute_bank_valuation(inputs, market_cap=88_000e6, market_currency="EUR")
        assert mismatched and mismatched["roe_pct"] is None
        bridges["FY2025"]["book_value"] -= 1e9
        assert (
            supplementary_income(store, "synth-bank", "2026-09-30", "EUR", bridges, income)
            == income
        )
    finally:
        store.close()


@pytest.mark.parametrize("token", ["(100", "100)", "1,50", "1,,200", "-(100)"])
def test_invalid_equity_amount_is_not_used(token: str) -> None:
    from filings_library.comparative_equity import _parse_num

    with pytest.raises(ValueError):
        _parse_num(token)
