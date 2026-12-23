"""Synthetic fail-first tests for stored workbook markdown ordinary income extraction."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from filings_library.models import (
    CompanyTarget,
    DocumentRecord,
    ExtractedSection,
    FormFamily,
    SourceAdapter,
)
from filings_library.store import FilingsStore
from filings_library.workbook_income import WORKBOOKS, workbook_income


def _make_store(tmp_path: Path) -> FilingsStore:
    tmp_path.mkdir(parents=True, exist_ok=True)
    return FilingsStore(tmp_path / "filings.sqlite3")


def _add_workbook(
    store: FilingsStore,
    *,
    doc_id: str,
    source_key: str = "synth-bank",
    period_end: str | None = "2026-09-30",
    filing_date: str = "2026-10-28",
    title: str = "Synthetic Bank Q3 2026 Financial Supplement",
    sections: list[tuple[str, str, str]],
    source_mime: str = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
) -> None:
    store.upsert_company(CompanyTarget(source_key=source_key, ticker="SYN", name="Synthetic Bank"))
    store.upsert_document(
        DocumentRecord(
            document_id=doc_id,
            source_key=source_key,
            adapter=SourceAdapter.EARNINGS_WATCH,
            external_id=doc_id,
            form_family=FormFamily.DATABOOK,
            form_type="databook",
            period_end=period_end,
            filing_date=filing_date,
            title=title,
            source_url=f"https://example.invalid/{doc_id}.xlsx",
            source_mime=source_mime,
            source_sha256=doc_id.ljust(64, "0")[:64],
            source_bytes=12345,
        )
    )
    store.replace_sections(
        doc_id,
        [
            ExtractedSection(
                locator=locator,
                title=sec_title,
                ordinal=idx,
                markdown=markdown,
                ocr_used=False,
            )
            for idx, (locator, sec_title, markdown) in enumerate(sections)
        ],
    )


def _group_quarterly_and_ytd_sections(
    *,
    ccy_sym: str = "£",
    unit_suffix: str = "m",
    q4_attr: float = 1100,
    q1_attr: float = 1200,
    q2_attr: float = 1300,
    q3_attr: float = 1400,
    ytd_attr: float | None = 3900,
    omit_q1: bool = False,
    sheet_title: str = "Group Qrtly",
    group_header: str = "Synth Group",
    locator: str = "section:sheet-group-qrtly",
) -> list[tuple[str, str, str]]:
    unit = f"{ccy_sym}{unit_suffix}" if unit_suffix else ""
    if omit_q1:
        hdr = "|  |  | Q326 | Q226 |  | Q425 |"
        units = f"|  | Income statement information | {unit} | {unit} |  | {unit} |"
        pat = f"|  | Profit after tax | {q3_attr + 200} | {q2_attr + 220} |  | {q4_attr + 220} |"
        nci = "|  | Non-controlling interests | 0 | -20 |  | -20 |"
        oei = "|  | Other equity instrument holders | -200 | -200 |  | -200 |"
        attr = f"|  | Attributable profit | {q3_attr} | {q2_attr} |  | {q4_attr} |"
        cols = 6
    else:
        hdr = "|  |  | Q326 | Q226 | Q126 |  | Q425 |"
        units = f"|  | Income statement information | {unit} | {unit} | {unit} |  | {unit} |"
        pat = (
            f"|  | Profit after tax | {q3_attr + 200} | {q2_attr + 220} | {q1_attr + 200} |  |"
            f" {q4_attr + 220} |"
        )
        nci = "|  | Non-controlling interests | 0 | -20 | 0 |  | -20 |"
        oei = "|  | Other equity instrument holders | -200 | -200 | -200 |  | -200 |"
        attr = f"|  | Attributable profit | {q3_attr} | {q2_attr} | {q1_attr} |  | {q4_attr} |"
        cols = 7
    sep = "| " + " | ".join(["---"] * cols) + " |"
    qrtly_md = "\n".join(
        [
            f"## {sheet_title}",
            "",
            f"|  | {group_header} |" + "  |" * (cols - 2),
            sep,
            hdr,
            units,
            pat,
            nci,
            oei,
            attr,
        ]
    )
    sections = [(locator, sheet_title, qrtly_md)]
    if ytd_attr is not None:
        ytd_md = "\n".join(
            [
                "## Group PH",
                "",
                "|  | Synth Group results | Nine months ended |  | Three months ended |  |",
                "| --- | --- | --- | --- | --- | --- |",
                "|  |  | 2026-09-30 00:00:00 | 2025-09-30 00:00:00 | 2026-09-30 00:00:00 | 2025-09-30 00:00:00 |",
                f"|  |  | {unit} | {unit} | {unit} | {unit} |",
                f"|  | Profit after tax | {ytd_attr + 620} | 4220 | {q3_attr + 200} | 1400 |",
                "|  | Non-controlling interests | -20 | -20 | 0 | 0 |",
                "|  | Other equity instrument holders | -600 | -600 | -200 | -200 |",
                f"|  | Attributable profit | {ytd_attr} | 3600 | {q3_attr} | 1200 |",
            ]
        )
        sections.append(("section:sheet-group-ph", "Group PH", ytd_md))
    return sections


def test_quarterly_group_waterfall_with_sibling_ytd_validation(tmp_path: Path) -> None:
    """Sums four consecutive quarters of ordinary attributable profit and checks sibling 9M YTD."""
    store = _make_store(tmp_path)
    _add_workbook(
        store,
        doc_id="wb-q-1",
        filing_date="undated",
        sections=_group_quarterly_and_ytd_sections(),
    )
    res = workbook_income(store, "synth-bank", "2026-09-30", "GBP")
    assert res is not None
    assert res["value"] == pytest.approx(5_000_000_000.0)
    assert res["period_end"] == "2026-09-30"
    assert res["currency"] == "GBP"
    assert res["document_id"] == "wb-q-1"
    assert res["locator"] == "section:sheet-group-qrtly"
    assert "4Q" in res["detail"] or "four" in res["detail"].lower()
    assert "opening" not in res
    # Verify WORKBOOKS snapshot query returns this document and its revision
    rows = store.conn.execute(WORKBOOKS, ("synth-bank",)).fetchall()
    assert len(rows) == 1
    assert rows[0]["document_id"] == "wb-q-1"
    assert rows[0]["revision"] is not None


def test_multi_row_year_quarter_header_with_same_sheet_ytd_and_fy(tmp_path: Path) -> None:
    """Extracts ordinary shareholders profit from Attributable to: block with same-sheet YTD & FY."""
    store = _make_store(tmp_path)
    md = "\n".join(
        [
            "## 1.1 - Income Statement",
            "",
            "|  | Summary consolidated income statement |  |  |  |  |  |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            "|  |  | 2025 |  |  |  |  | 2026 |  |  |  |",
            "|  |  | Q3 | Q3 YTD | Q4 | Full year |  | Q1 | Q2 | Q3 | Q3 YTD |",
            "|  |  | £m | £m | £m | £m |  | £m | £m | £m | £m |",
            "|  | Profit for the period | 1050 | 3150 | 1250 | 4400 |  | 1350 | 1450 | 1550 | 4350 |",
            "|  | Attributable to: |  |  |  |  |  |  |  |  |  |",
            "|  | Ordinary shareholders | 1000 | 3000 | 1200 | 4200 |  | 1300 | 1400 | 1500 | 4200 |",
            "|  | Paid-in equity holders | 40 | 120 | 40 | 160 |  | 40 | 40 | 40 | 120 |",
            "|  | Non-controlling interests | 10 | 30 | 10 | 40 |  | 10 | 10 | 10 | 30 |",
        ]
    )
    _add_workbook(
        store,
        doc_id="wb-multi-1",
        sections=[("section:sheet-1-1-income-statement", "1.1 - Income Statement", md)],
    )
    res = workbook_income(store, "synth-bank", "2026-09-30", "GBP")
    assert res is not None
    assert res["value"] == pytest.approx(5_400_000_000.0)
    assert res["locator"] == "section:sheet-1-1-income-statement"


def test_prefers_group_ordinary_waterfall_over_incl_at1_and_eps_sheets(tmp_path: Path) -> None:
    """Rejects ConsIncome incl. additional equity and EPS sheet; picks full Group attribution waterfall."""
    store = _make_store(tmp_path)
    consincome_md = "\n".join(
        [
            "## Q3 ConsIncome",
            "",
            "| Consolidated statement of income |  |  |  |  |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            "| In € m, unless stated otherwise | Q1 2025 | Q2 2025 | Q3 2025 | Q4 2025 | FY 2025 | Q1 2026 | Q2 2026 | Q3 2026 |",
            "| Profit (loss) | 1130 | 1230 | 1330 | 1430 | 5120 | 1530 | 1630 | 1730 |",
            "| Profit (loss) attributable to noncontrolling interests | 30 | 30 | 30 | 30 | 120 | 30 | 30 | 30 |",
            "| Profit (loss) attributable to Synth Bank shareholders and additional equity components | 1100 | 1200 | 1300 | 1400 | 5000 | 1500 | 1600 | 1700 |",
        ]
    )
    nongaap_md = "\n".join(
        [
            "## Q3 Non-GAAP 1",
            "",
            "| Return ratios and Net Assets (adjusted) - Group |  |  |  |  |  |  |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            "| In € m, unless stated otherwise | Q1 2025 | Q2 2025 | Q3 2025 | Q4 2025 | FY 2025 | Q1 2026 | Q2 2026 | Q3 2026 | 9M 2026 | Q3 2026 vs. Q3 2025 |",
            "| Return ratios |  |  |  |  |  |  |  |  |  |  |",
            "| Profit (loss) | 1130 | 1230 | 1330 | 1430 | 5120 | 1530 | 1630 | 1730 | 4890 | 0.02 |",
            "| Profit (loss) attributable to noncontrolling interests | 30 | 30 | 30 | 30 | 120 | 30 | 30 | 30 | 90 | -0.06 |",
            "| Profit (loss) attributable to Synth Bank shareholders and additional equity components | 1100 | 1200 | 1300 | 1400 | 5000 | 1500 | 1600 | 1700 | 4800 | 0.02 |",
            "| Profit (loss) attributable to additional equity components3 | 100 | 100 | 100 | 100 | 400 | 100 | 100 | 100 | 300 | 0.05 |",
            "| Profit (loss) attributable to Synth Bank shareholders | 1000 | 1100 | 1200 | 1300 | 4600 | 1400 | 1500 | 1600 | 4500 | 0.02 |",
        ]
    )
    eps_md = "\n".join(
        [
            "## Q3 Per share information",
            "",
            "| Per share information |  |  |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- | --- |",
            "| In € m, unless stated otherwise | Q4 2025 | Q1 2026 | Q2 2026 | Q3 2026 | 9M 2026 | FY 2025 |",
            "| Profit (loss) attributable to Synth Bank shareholders after AT1-coupon adjustment21 | 1250 | 1300 | 1350 | 1450 | 4100 | 4400 |",
        ]
    )
    summary_bn_md = "\n".join(
        [
            "## Q3 Summary",
            "",
            "| Summary |  |  |  |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
            "|  | Q4 2025 | FY 2025 | Q1 2026 | Q2 2026 | Q3 2026 | 9M 2026 | Q3 2026 vs. Q3 2025 |",
            "| Statement of income, in € bn |  |  |  |  |  |  |  |",
            "| Profit (loss) | 1.4 | 5.1 | 1.5 | 1.6 | 1.7 | 4.9 | 0.02 |",
            "| Profit (loss) attributable to Synth Bank shareholders | 1.3 | 4.6 | 1.4 | 1.5 | 1.6 | 4.5 | 0.02 |",
        ]
    )
    _add_workbook(
        store,
        doc_id="wb-group",
        sections=[
            ("section:sheet-q3-summary", "Q3 Summary", summary_bn_md),
            ("section:sheet-q3-consincome", "Q3 ConsIncome", consincome_md),
            ("section:sheet-q3-non-gaap-1", "Q3 Non-GAAP 1", nongaap_md),
            ("section:sheet-q3-per-share-information", "Q3 Per share information", eps_md),
        ],
    )
    res = workbook_income(store, "synth-bank", "2026-09-30", "EUR")
    assert res is not None
    assert res["value"] == pytest.approx(5_800_000_000.0)
    assert res["locator"] == "section:sheet-q3-non-gaap-1"


def test_post_ppa_restated_quarters_with_sibling_unit_and_rounded_ytd_crosscheck(
    tmp_path: Path,
) -> None:
    """Uses post-PPA parent profit, inherits EUR mln from sibling summary, cross-checks rounded YTD."""
    store = _make_store(tmp_path)
    pl_trim_md = "\n".join(
        [
            "## P&L trim",
            "",
            "|  | Quarterly trend in reclassified consolidated income statement |  |  |  |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            "|  | SYNTH GROUP | 2026 |  |  | 2025 |  |  |  |",
            "|  |  | 3°Q 2026 | 2°Q 2026 | 1°Q 2026 | 4°Q 2025 | 3°Q 2025 restated | 2°Q 2025 restated | 1°Q 2025 restated |",
            "|  | Net profit (loss) for the period | 600 | 700 | 800 | 900 | 400 | 500 | 600 |",
            "|  | Net profit (loss) attributable to non-controlling interests | 50 | 50 | 50 | -5 | 30 | 30 | 30 |",
            "|  | Parent Company's Profit (loss) for the period before PPA | 550 | 650 | 750 | 905 | 370 | 470 | 570 |",
            "|  | PPA (Purchase Price Allocation) | -10 | -20 | -30 | -45 | 0 | 0 | 0 |",
            "|  | Parent company's net profit (loss) for the period | 540 | 630 | 720 | 860 | 370 | 470 | 570 |",
        ]
    )
    summary_md = "\n".join(
        [
            "## P&L and Balance Sheet figures",
            "",
            "|  | INCOME STATEMENT AND BALANCE SHEET FIGURES |  |  |  |",
            "| --- | --- | --- | --- | --- |",
            "|  | SYNTH GROUP | 2026-09-30 00:00:00 | 30 09 2025 restated | Chg. |",
            "|  | INCOME STATEMENT FIGURES (EUR mln) | 2026-06-30 00:00:00 | 30 06 2025 rideterminato | Var. |",
            "|  | Parent company's net profit (loss) for the period | 1890 | 1410 | 0.212 |",
        ]
    )
    bs_trim_md = "\n".join(
        [
            "## Balance Sheet trim",
            "",
            "|  | Reclassified Consolidated Balance Sheet - Quarterly Trend |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- |",
            "|  |  | 2026-09-30 00:00:00 | 30 06 2026 * | 31 03 2026 * | 31 12 2025 * |",
            "|  | Group net equity | 20000 | 19500 | 19000 | 18500 |",
            "|  | a) Valuation reserves | -100 | 0 | 100 | 50 |",
            "|  | c) Equity instruments carried at equity |  |  |  |  |",
            "|  | d) Reserves | 4210 | 4150 | 4180 | 3600 |",
            "|  | e) Share premium | 2000 | 2000 | 2000 | 2000 |",
            "|  | f) Share capital | 12000 | 12000 | 12000 | 12000 |",
            "|  | g) Treasury shares (-) | 0 | 0 | 0 | -10 |",
            "|  | h) Net profit (loss) for the period | 1890 | 1350 | 720 | 860 |",
            "|  | Non-controlling interests | 1500 | 1450 | 1400 | 1350 |",
            "|  | Total Liabilities and Shareholders' Equity | 150000 | 148000 | 146000 | 145000 |",
        ]
    )
    _add_workbook(
        store,
        doc_id="wb-ppa-1",
        filing_date="undated",
        sections=[
            ("section:sheet-p-l-trim", "P&L trim", pl_trim_md),
            (
                "section:sheet-p-l-and-balance-sheet-figures",
                "P&L and Balance Sheet figures",
                summary_md,
            ),
            ("section:sheet-balance-sheet-trim", "Balance Sheet trim", bs_trim_md),
        ],
    )
    res = workbook_income(store, "synth-bank", "2026-09-30", "EUR")
    assert res is not None
    # The four post-allocation quarters sum to 2750 million.
    assert res["value"] == pytest.approx(2_750_000_000.0)
    assert res["locator"] == "section:sheet-p-l-trim"


def test_stated_profit_less_at1_and_cashes_with_raw_thousands_scale_and_opening(
    tmp_path: Path,
) -> None:
    """Computes Stated Net Profit less AT1 & Cashes (avoiding APM), proves 1000x raw scale, reconciles opening."""
    store = _make_store(tmp_path)
    is_md = "\n".join(
        [
            "## Income Statement",
            "",
            "|  |  |  |  |  |  | 2025 |  |  |  | 2026 |  |  |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            "|  | 9M26 | 9M25 | Change (%) |  |  | 1Q | 2Q | 3Q | 4Q | 1Q | 2Q | 3Q |",
            "| Consolidated Income Statement, m |  |  |  |  |  |  |  |  |  |  |  |  |",
            "| Net Profit (loss) for the period | 7890000 | 6690000 | 0.1 |  |  | 2130000 | 2230000 | 2330000 | 2430000 | 2530000 | 2630000 | 2730000 |",
            "| Minorities | -30000 | -30000 | 0.1 |  |  | -10000 | -10000 | -10000 | -10000 | -10000 | -10000 | -10000 |",
            "| Net profit attributable to the Group before PPA | 7860000 | 6660000 | 0.1 |  |  | 2120000 | 2220000 | 2320000 | 2420000 | 2520000 | 2620000 | 2720000 |",
            "| Purchase Price Allocation (PPA) | -60000 | -60000 | n.m. |  |  | -20000 | -20000 | -20000 | -20000 | -20000 | -20000 | -20000 |",
            "| Goodwill impairment | 0 | 0 | n.m. |  |  | 0 | 0 | 0 | 0 | 0 | 0 | 0 |",
            "| Stated Net Profit* | 7800000 | 6600000 | 0.1 |  |  | 2100000 | 2200000 | 2300000 | 2400000 | 2500000 | 2600000 | 2700000 |",
            "| DTAs from tax loss carry forward sustainability test** | 0 | -10000 | 0.1 |  |  | 0 | 0 | -10000 | -300000 | -5000 | 5000 | 0 |",
            "| Net Profit*** | 7800000 | 6590000 | 0.1 |  |  | 2100000 | 2200000 | 2290000 | 2100000 | 2495000 | 2605000 | 2700000 |",
            "| Cashes Coupons | -120000 | -120000 | 0.1 |  |  | -40000 | -40000 | -40000 | -40000 | -40000 | -40000 | -40000 |",
            "| AT1 Coupons | -150000 | -120000 | 0.1 |  |  | 0 | -120000 | 0 | -100000 | 0 | -150000 | 0 |",
            "| Net Profit after AT1 / Cashes**** | 7530000 | 6350000 | 0.1 |  |  | 2060000 | 2040000 | 2250000 | 1960000 | 2455000 | 2415000 | 2660000 |",
            "| (*) Stated Net Profit: means accounting Net Profit \\| (***) Net Profit means Stated Net Profit adjusted for impacts from DTAs |  |  |  |  |  |  |  |  |  |  |  |  |",
        ]
    )
    bs_md = "\n".join(
        [
            "## Balance Sheet",
            "",
            "|  |  |  |  |  |  | 2025 |  |  |  | 2026 |  |  |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            "|  | 9M26 | FY25 | Change (%) |  |  | 1Q | 2Q | 3Q | 4Q | 1Q | 2Q | 3Q |",
            "| Balance Sheet, bn |  |  |  |  |  |  |  |  |  |  |  |  |",
            "| Goodwill | 900 | 900 | 0.1 |  |  | 900 | 900 | 900 | 900 | 900 | 900 | 900 |",
            "| Other intangible assets | 1700 | 1700 | 0.1 |  |  | 1700 | 1700 | 1700 | 1700 | 1700 | 1700 | 1700 |",
            "| Minorities | 300 | 300 | 0.1 |  |  | 300 | 300 | 300 | 300 | 300 | 300 | 300 |",
            "| Group Shareholders' Equity: | 67000 | 64000 | 0.1 |  |  | 61000 | 62000 | 63000 | 64000 | 65000 | 66000 | 67000 |",
            "| - Stated Net profit (loss) | 7800 | 9000 | 0.1 |  |  | 2100 | 4300 | 6600 | 9000 | 2500 | 5100 | 7800 |",
        ]
    )
    eq_md = "\n".join(
        [
            "## Group Shareholder's Equity & TE",
            "",
            "|  | Shareholders' Equity attributable to the Group & Shares, m |  |  |  |  |  |  |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            "|  | Shareholders' equity as at 31 December 2025 |  |  |  |  |  | 64000 |  |  |  |  |",
            "|  | Equity instruments |  |  |  |  |  | 600 |  |  |  |  |",
            "|  | Change in reserve related coupon on AT1 instruments |  |  |  |  |  | -150 |  |  |  |  |",
            '|  | Charges related to transaction denominated "Cashes" |  |  |  |  |  | -120 |  |  |  |  |',
            "|  | Net profit (loss) for the period |  |  |  |  |  | 7800 |  |  |  |  |",
            "|  | Shareholders' equity as at 30 September 2026 |  |  |  |  |  | 67000 |  |  |  |  |",
            '|  | Notes: The item "Equity instruments" mainly includes new issues for +€900 million. |  |  |  |  |  |  |  |  |  |  |',
            "|  |  |  |  |  | 2025 |  |  |  | 2026 |  |  |",
            "|  |  | 9M26 | 9M25 |  | 1Q | 2Q | 3Q | 4Q | 1Q | 2Q | 3Q |",
            "|  | Tangible Equity, EoP & AVG , m |  |  |  |  |  |  |  |  |  |  |",
            "|  | Shareholders' Equity | 67000000 | 63000000 |  | 61000000 | 62000000 | 63000000 | 64000000 | 65000000 | 66000000 | 67000000 |",
            "|  | Goodwill | 900000 | 900000 |  | 900000 | 900000 | 900000 | 900000 | 900000 | 900000 | 900000 |",
            "|  | Intangible | 1700000 | 1700000 |  | 1700000 | 1700000 | 1700000 | 1700000 | 1700000 | 1700000 | 1700000 |",
            "|  | HFS intangible | 0 | 0 |  | 0 | 0 | 0 | 0 | 0 | 0 | 0 |",
            "|  | AT1 | 4100000 | 4100000 |  | 4100000 | 4100000 | 4100000 | 4100000 | 4100000 | 4100000 | 4100000 |",
            "|  | Tangible Equity | 60300000 | 56300000 |  | 54300000 | 55300000 | 56300000 | 57300000 | 58300000 | 59300000 | 60300000 |",
            "|  | Tangible Equity (for RoTE calculation purposes only), EOP | 58000000 | 54000000 |  | 52000000 | 53000000 | 54000000 | 55000000 | 56000000 | 57000000 | 58000000 |",
        ]
    )
    _add_workbook(
        store,
        doc_id="wb-coupons",
        filing_date="undated",
        sections=[
            ("section:sheet-income-statement", "Income Statement", is_md),
            ("section:sheet-balance-sheet", "Balance Sheet", bs_md),
            (
                "section:sheet-group-shareholder-s-equity-te",
                "Group Shareholder's Equity & TE",
                eq_md,
            ),
        ],
    )
    res = workbook_income(store, "synth-bank", "2026-09-30", "EUR")
    assert res is not None
    # Four quarters of stated profit less both classes of coupons, before tax adjustments.
    assert res["value"] == pytest.approx(9_790_000_000.0)
    assert res["locator"] == "section:sheet-income-statement"
    assert "opening" in res
    opening = res["opening"]
    assert opening["period_end"] == "2025-09-30"
    assert opening["currency"] == "EUR"
    assert opening["locator"] == "section:sheet-group-shareholder-s-equity-te"
    assert opening["book_value"] == pytest.approx(58_900_000_000.0)
    assert opening["tangible_book_value"] == pytest.approx(56_300_000_000.0)


@pytest.mark.parametrize(
    "bad_end",
    ["2026-08-31", "2026-10-01", "not-a-date", "2026-09-29"],
)
def test_rejects_invalid_quarter_end_dates(tmp_path: Path, bad_end: str) -> None:
    store = _make_store(tmp_path)
    _add_workbook(store, doc_id="wb-bad-end", sections=_group_quarterly_and_ytd_sections())
    assert workbook_income(store, "synth-bank", bad_end, "GBP") is None


def test_rejects_missing_consecutive_quarter(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    _add_workbook(
        store,
        doc_id="wb-gap",
        sections=_group_quarterly_and_ytd_sections(omit_q1=True, ytd_attr=None),
    )
    assert workbook_income(store, "synth-bank", "2026-09-30", "GBP") is None


def test_rejects_filing_date_before_period_end(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    _add_workbook(
        store,
        doc_id="wb-early-filed",
        filing_date="2026-09-15",
        sections=_group_quarterly_and_ytd_sections(),
    )
    assert workbook_income(store, "synth-bank", "2026-09-30", "GBP") is None


def test_rejects_currency_mismatch_and_missing_unit(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    _add_workbook(
        store,
        doc_id="wb-ccy",
        sections=_group_quarterly_and_ytd_sections(ccy_sym="$"),
    )
    assert workbook_income(store, "synth-bank", "2026-09-30", "GBP") is None

    store2 = _make_store(tmp_path / "no_unit")
    _add_workbook(
        store2,
        doc_id="wb-no-unit",
        sections=_group_quarterly_and_ytd_sections(ccy_sym="", unit_suffix=""),
    )
    assert workbook_income(store2, "synth-bank", "2026-09-30", "GBP") is None


def test_rejects_segment_or_standalone_sheet_only(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    _add_workbook(
        store,
        doc_id="wb-seg",
        sections=_group_quarterly_and_ytd_sections(
            sheet_title="Retail Banking Qrtly",
            group_header="Retail Banking Division",
            locator="section:sheet-retail-banking-qrtly",
            ytd_attr=None,
        ),
    )
    assert workbook_income(store, "synth-bank", "2026-09-30", "GBP") is None


def test_rejects_ytd_restatement_conflict(tmp_path: Path) -> None:
    """When 9M YTD disagrees with Q1+Q2+Q3 beyond rounding, fail closed."""
    store = _make_store(tmp_path)
    _add_workbook(
        store,
        doc_id="wb-ytd-conflict",
        sections=_group_quarterly_and_ytd_sections(ytd_attr=5950),
    )
    assert workbook_income(store, "synth-bank", "2026-09-30", "GBP") is None


def test_rejects_fy_conflict_on_same_sheet(tmp_path: Path) -> None:
    """Conflicting unadjusted annual total on same sheet must reject."""
    store = _make_store(tmp_path)
    md = "\n".join(
        [
            "## 1.1 - Income Statement",
            "",
            "|  | Summary consolidated income statement |  |  |  |  |  |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            "|  |  | 2025 |  |  |  |  | 2026 |  |  |  |",
            "|  |  | Q3 | Q3 YTD | Q4 | Full year |  | Q1 | Q2 | Q3 | Q3 YTD |",
            "|  |  | £m | £m | £m | £m |  | £m | £m | £m | £m |",
            "|  | Profit for the period | 1050 | 3150 | 1250 | 4400 |  | 1350 | 1450 | 1550 | 4350 |",
            "|  | Attributable to: |  |  |  |  |  |  |  |  |  |",
            # Q3 YTD (3000) + Q4 (1200) = 4200 != 4500
            "|  | Ordinary shareholders | 1000 | 3000 | 1200 | 4500 |  | 1300 | 1400 | 1500 | 4200 |",
            "|  | Paid-in equity holders | 40 | 120 | 40 | 160 |  | 40 | 40 | 40 | 120 |",
            "|  | Non-controlling interests | 10 | 30 | 10 | 40 |  | 10 | 10 | 10 | 30 |",
        ]
    )
    _add_workbook(
        store,
        doc_id="wb-fy-conflict",
        sections=[("section:sheet-1-1-income-statement", "1.1 - Income Statement", md)],
    )
    assert workbook_income(store, "synth-bank", "2026-09-30", "GBP") is None


def test_rejects_at1_inclusive_profit_without_deduction(tmp_path: Path) -> None:
    """Profit attributable to shareholders AND additional equity components must not be accepted."""
    store = _make_store(tmp_path)
    md = "\n".join(
        [
            "## Q3 ConsIncome",
            "",
            "| Consolidated statement of income |  |  |  |  |",
            "| --- | --- | --- | --- | --- |",
            "| In € m, unless stated otherwise | Q4 2025 | Q1 2026 | Q2 2026 | Q3 2026 |",
            "| Profit (loss) | 1130 | 1230 | 1330 | 1430 |",
            "| Profit (loss) attributable to noncontrolling interests | 30 | 30 | 30 | 30 |",
            "| Profit (loss) attributable to Synth Bank shareholders and additional equity components | 1100 | 1200 | 1300 | 1400 |",
        ]
    )
    _add_workbook(
        store,
        doc_id="wb-at1-incl",
        sections=[("section:sheet-q3-consincome", "Q3 ConsIncome", md)],
    )
    assert workbook_income(store, "synth-bank", "2026-09-30", "EUR") is None


def test_rejects_pre_ppa_only_and_never_returns_consolidated_total_with_nci(
    tmp_path: Path,
) -> None:
    """When only consolidated total (with non-zero NCI) or before-PPA profit exists, fail closed."""
    store = _make_store(tmp_path)
    md = "\n".join(
        [
            "## P&L trim",
            "",
            "|  | Quarterly trend in reclassified consolidated income statement (EUR mln) |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- |",
            "|  | SYNTH GROUP | 3°Q 2026 | 2°Q 2026 | 1°Q 2026 | 4°Q 2025 |",
            "|  | Net profit (loss) for the period | 600 | 700 | 800 | 900 |",
            "|  | Net profit (loss) attributable to non-controlling interests | 50 | 50 | 50 | -5 |",
            "|  | Parent Company's Profit (loss) for the period before PPA | 550 | 650 | 750 | 905 |",
            "|  | PPA (Purchase Price Allocation) | -10 | -20 | -30 | -45 |",
        ]
    )
    _add_workbook(
        store,
        doc_id="wb-pre-ppa",
        sections=[("section:sheet-p-l-trim", "P&L trim", md)],
    )
    assert workbook_income(store, "synth-bank", "2026-09-30", "EUR") is None


def test_never_double_counts_at1_coupons_when_attributable_profit_already_net(
    tmp_path: Path,
) -> None:
    """If Attributable profit already nets Other equity instrument holders, do not deduct again."""
    store = _make_store(tmp_path)
    _add_workbook(
        store,
        doc_id="wb-no-double",
        sections=_group_quarterly_and_ytd_sections(
            q4_attr=1000, q1_attr=1100, q2_attr=1200, q3_attr=1300, ytd_attr=3600
        ),
    )
    res = workbook_income(store, "synth-bank", "2026-09-30", "GBP")
    assert res is not None
    assert res["value"] == pytest.approx(4_600_000_000.0)


def test_rejects_conflicting_duplicate_quarter_columns(tmp_path: Path) -> None:
    """Two Q326 columns with different values on the same sheet must fail closed."""
    store = _make_store(tmp_path)
    md = "\n".join(
        [
            "## Group Qrtly",
            "",
            "|  | Synth Group |  |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- | --- |",
            "|  |  | Q326 | Q326 | Q226 | Q126 | Q425 |",
            "|  | Income statement information | £m | £m | £m | £m | £m |",
            "|  | Profit after tax | 1600 | 1650 | 1520 | 1400 | 1320 |",
            "|  | Non-controlling interests | 0 | 0 | -20 | 0 | -20 |",
            "|  | Other equity instrument holders | -200 | -200 | -200 | -200 | -200 |",
            "|  | Attributable profit | 1400 | 1450 | 1300 | 1200 | 1100 |",
        ]
    )
    _add_workbook(
        store,
        doc_id="wb-dup-col",
        sections=[("section:sheet-group-qrtly", "Group Qrtly", md)],
    )
    assert workbook_income(store, "synth-bank", "2026-09-30", "GBP") is None


def test_rejects_unreconciled_opening_equity_while_still_returning_income(
    tmp_path: Path,
) -> None:
    """If prior-September equity panel fails BS reconciliation, omit opening instead of guessing."""
    store = _make_store(tmp_path)
    sections = _group_quarterly_and_ytd_sections()
    bad_eq_md = "\n".join(
        [
            "## Group Shareholder's Equity & TE",
            "",
            "|  | Tangible Equity, £m | 2025-09-30 | 2026-09-30 |",
            "| --- | --- | --- | --- |",
            "|  | Shareholders' Equity | 50000 | 55000 |",
            "|  | Goodwill | 1000 | 1000 |",
            "|  | AT1 | 5000 | 5000 |",
            "|  | Tangible Equity | 40000 | 45000 |",  # 50000 - 1000 - 5000 = 44000 != 40000
        ]
    )
    sections.append(("section:sheet-group-equity", "Group Shareholder's Equity & TE", bad_eq_md))
    _add_workbook(store, doc_id="wb-bad-open", sections=sections)
    res = workbook_income(store, "synth-bank", "2026-09-30", "GBP")
    assert res is not None
    assert res["value"] == pytest.approx(5_000_000_000.0)
    assert "opening" not in res


def test_rejects_generic_attributable_profit_without_at1_proof(tmp_path: Path) -> None:
    """Generic 'Attributable profit' without AT1 coupon bridge or zero-AT1 equity tieout fails closed."""
    store = _make_store(tmp_path)
    md = "\n".join(
        [
            "## Group Qrtly",
            "",
            "|  | Synth Group |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- |",
            "|  |  | Q326 | Q226 | Q126 | Q425 |",
            "|  | Income statement information | £m | £m | £m | £m |",
            "|  | Profit after tax | 1410 | 1320 | 1210 | 1120 |",
            "|  | Non-controlling interests | -10 | -20 | -10 | -20 |",
            "|  | Attributable profit | 1400 | 1300 | 1200 | 1100 |",
        ]
    )
    _add_workbook(
        store,
        doc_id="wb-generic-attr",
        sections=[("section:sheet-group-qrtly", "Group Qrtly", md)],
    )
    assert workbook_income(store, "synth-bank", "2026-09-30", "GBP") is None


@pytest.mark.parametrize(
    "row_label",
    [
        "Net profit (loss) attributable to the Group",
        "Profit (loss) attributable to Synth Bank shareholders",
        "Parent company's net profit (loss) for the period",
    ],
)
def test_rejects_generic_owner_profit_without_at1_bridge_or_equity_tieout(
    tmp_path: Path, row_label: str
) -> None:
    """Generic owner/group/parent profit without explicit ordinary label, coupon bridge, or zero-AT1 tieout fails closed."""
    store = _make_store(tmp_path)
    md = "\n".join(
        [
            "## Consolidated Income",
            "",
            "|  | Consolidated income statement |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- |",
            "|  | EUR mln | Q4 2025 | Q1 2026 | Q2 2026 | Q3 2026 |",
            "|  | Net profit (loss) for the period | 1120 | 1220 | 1320 | 1420 |",
            "|  | Non-controlling interests | -20 | -20 | -20 | -20 |",
            f"|  | {row_label} | 1100 | 1200 | 1300 | 1400 |",
        ]
    )
    _add_workbook(
        store,
        doc_id="wb-generic-owner",
        sections=[("section:sheet-consolidated-income", "Consolidated Income", md)],
    )
    assert workbook_income(store, "synth-bank", "2026-09-30", "EUR") is None


def test_rejects_generic_parent_profit_when_balance_sheet_has_at1(tmp_path: Path) -> None:
    """When Balance Sheet equity breakdown carries non-zero AT1/equity instruments, generic parent profit fails closed."""
    store = _make_store(tmp_path)
    pl_md = "\n".join(
        [
            "## P&L trim",
            "",
            "|  | Consolidated income statement (EUR mln) |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- |",
            "|  | SYNTH GROUP | Q3 2026 | Q2 2026 | Q1 2026 | Q4 2025 |",
            "|  | Net profit (loss) for the period | 600 | 700 | 800 | 900 |",
            "|  | Net profit (loss) attributable to non-controlling interests | 50 | 50 | 50 | 50 |",
            "|  | Parent company's net profit (loss) for the period | 550 | 650 | 750 | 850 |",
        ]
    )
    bs_md = "\n".join(
        [
            "## Balance Sheet trim",
            "",
            "|  | Consolidated Balance Sheet |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- |",
            "|  |  | 2026-09-30 | 2026-06-30 | 2026-03-31 | 2025-12-31 |",
            "|  | Group net equity | 21000 | 20500 | 20000 | 19500 |",
            "|  | a) Valuation reserves | 0 | 0 | 0 | 0 |",
            "|  | c) Equity instruments carried at equity | 1000 | 1000 | 1000 | 1000 |",
            "|  | d) Reserves | 4050 | 4100 | 4250 | 3650 |",
            "|  | e) Share premium | 2000 | 2000 | 2000 | 2000 |",
            "|  | f) Share capital | 12000 | 12000 | 12000 | 12000 |",
            "|  | h) Net profit (loss) for the period | 1950 | 1400 | 750 | 850 |",
        ]
    )
    _add_workbook(
        store,
        doc_id="wb-has-at1-bs",
        sections=[
            ("section:sheet-p-l-trim", "P&L trim", pl_md),
            ("section:sheet-balance-sheet-trim", "Balance Sheet trim", bs_md),
        ],
    )
    assert workbook_income(store, "synth-bank", "2026-09-30", "EUR") is None


def test_rejects_mixed_restated_and_unrestated_within_selected_quarters(tmp_path: Path) -> None:
    """Mixed restated/unrestated columns inside the 4 selected quarters must fail closed."""
    store = _make_store(tmp_path)
    inline_md = "\n".join(
        [
            "## Group Qrtly",
            "",
            "|  | Synth Group |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- |",
            "|  |  | Q326 | Q226 | Q126 | Q425 restated |",
            "|  | Income statement information | £m | £m | £m | £m |",
            "|  | Profit after tax | 1600 | 1520 | 1400 | 1320 |",
            "|  | Non-controlling interests | 0 | -20 | 0 | -20 |",
            "|  | Other equity instrument holders | -200 | -200 | -200 | -200 |",
            "|  | Attributable profit | 1400 | 1300 | 1200 | 1100 |",
        ]
    )
    _add_workbook(
        store,
        doc_id="wb-mixed-restated-inline",
        sections=[("section:sheet-group-qrtly", "Group Qrtly", inline_md)],
    )
    assert workbook_income(store, "synth-bank", "2026-09-30", "GBP") is None

    store2 = _make_store(tmp_path / "subhdr")
    subhdr_md = "\n".join(
        [
            "## Group Qrtly",
            "",
            "|  | Synth Group |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- |",
            "|  |  | Q326 | Q226 | Q126 | Q425 |",
            "|  |  |  |  |  | Restated |",
            "|  | Income statement information | £m | £m | £m | £m |",
            "|  | Profit after tax | 1600 | 1520 | 1400 | 1320 |",
            "|  | Non-controlling interests | 0 | -20 | 0 | -20 |",
            "|  | Other equity instrument holders | -200 | -200 | -200 | -200 |",
            "|  | Attributable profit | 1400 | 1300 | 1200 | 1100 |",
        ]
    )
    _add_workbook(
        store2,
        doc_id="wb-mixed-restated-subhdr",
        sections=[("section:sheet-group-qrtly", "Group Qrtly", subhdr_md)],
    )
    assert workbook_income(store2, "synth-bank", "2026-09-30", "GBP") is None


def test_rejects_mixed_accounting_standards_within_selected_quarters(tmp_path: Path) -> None:
    """Mixed accounting standards (e.g. IFRS 4 vs IFRS 17) across selected quarters must fail closed."""
    store = _make_store(tmp_path)
    subhdr_md = "\n".join(
        [
            "## Group Qrtly",
            "",
            "|  | Synth Group |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- |",
            "|  |  | Q3 2026 | Q2 2026 | Q1 2026 | Q4 2025 |",
            "|  |  | IFRS 17 | IFRS 17 | IFRS 17 | IFRS 4 |",
            "|  | Income statement information | £m | £m | £m | £m |",
            "|  | Profit after tax | 1600 | 1520 | 1400 | 1320 |",
            "|  | Non-controlling interests | 0 | -20 | 0 | -20 |",
            "|  | Other equity instrument holders | -200 | -200 | -200 | -200 |",
            "|  | Attributable profit | 1400 | 1300 | 1200 | 1100 |",
        ]
    )
    _add_workbook(
        store,
        doc_id="wb-mixed-std-subhdr",
        sections=[("section:sheet-group-qrtly", "Group Qrtly", subhdr_md)],
    )
    assert workbook_income(store, "synth-bank", "2026-09-30", "GBP") is None

    store2 = _make_store(tmp_path / "inline_std")
    inline_std_md = "\n".join(
        [
            "## Group Qrtly",
            "",
            "|  | Synth Group |  |  |  |  |",
            "| --- | --- | --- | --- | --- | --- |",
            "|  |  | Q3 2026 IFRS 17 | Q2 2026 IFRS 17 | Q1 2026 IFRS 17 | Q4 2025 IFRS 4 |",
            "|  | Income statement information | £m | £m | £m | £m |",
            "|  | Profit after tax | 1600 | 1520 | 1400 | 1320 |",
            "|  | Non-controlling interests | 0 | -20 | 0 | -20 |",
            "|  | Other equity instrument holders | -200 | -200 | -200 | -200 |",
            "|  | Attributable profit | 1400 | 1300 | 1200 | 1100 |",
        ]
    )
    _add_workbook(
        store2,
        doc_id="wb-mixed-std-inline",
        sections=[("section:sheet-group-qrtly", "Group Qrtly", inline_std_md)],
    )
    assert workbook_income(store2, "synth-bank", "2026-09-30", "GBP") is None


def test_rejects_contradictory_same_period_workbooks_including_undated_vs_dated(
    tmp_path: Path,
) -> None:
    """Conflicting same-period workbooks (including undated vs dated) fail closed; agreeing prefers dated."""
    store = _make_store(tmp_path)
    _add_workbook(
        store,
        doc_id="wb-same-undated",
        filing_date="undated",
        sections=_group_quarterly_and_ytd_sections(
            q4_attr=1100, q1_attr=1200, q2_attr=1300, q3_attr=1400, ytd_attr=3900
        ),
    )
    _add_workbook(
        store,
        doc_id="wb-same-dated",
        filing_date="2026-10-28",
        sections=_group_quarterly_and_ytd_sections(
            q4_attr=1200, q1_attr=1300, q2_attr=1400, q3_attr=1500, ytd_attr=4200
        ),
    )
    assert workbook_income(store, "synth-bank", "2026-09-30", "GBP") is None

    # Two dated workbooks for the same period with conflicting values also fail closed
    store2 = _make_store(tmp_path / "both_dated")
    _add_workbook(
        store2,
        doc_id="wb-dated-a",
        filing_date="2026-10-28",
        sections=_group_quarterly_and_ytd_sections(
            q4_attr=1100, q1_attr=1200, q2_attr=1300, q3_attr=1400, ytd_attr=3900
        ),
    )
    _add_workbook(
        store2,
        doc_id="wb-dated-b",
        filing_date="2026-10-30",
        sections=_group_quarterly_and_ytd_sections(
            q4_attr=1200, q1_attr=1300, q2_attr=1400, q3_attr=1500, ytd_attr=4200
        ),
    )
    assert workbook_income(store2, "synth-bank", "2026-09-30", "GBP") is None

    # When undated and dated workbooks for the same period agree, prefer the dated workbook
    store3 = _make_store(tmp_path / "agreeing")
    _add_workbook(
        store3,
        doc_id="wb-agree-undated",
        filing_date="undated",
        sections=_group_quarterly_and_ytd_sections(),
    )
    _add_workbook(
        store3,
        doc_id="wb-agree-dated",
        filing_date="2026-10-28",
        sections=_group_quarterly_and_ytd_sections(),
    )
    res = workbook_income(store3, "synth-bank", "2026-09-30", "GBP")
    assert res is not None
    assert res["document_id"] == "wb-agree-dated"
    assert res["value"] == pytest.approx(5_000_000_000.0)


def test_coupon_rollforward_rejects_rebased_annual_parent_profit(tmp_path: Path) -> None:
    from filings_library.supplemental_income import supplementary_income

    store = _make_store(tmp_path)

    def add(doc_id: str, fp: str, dates: str, values: str, header: str, rounded: str) -> None:
        balance = f"""| million EUR | {dates} |
| Net income for the period attributable to Bank's Shareholders | {values} |"""
        apm = f"""| ALTERNATIVE PERFORMANCE MEASURES | million EUR |
| 3) Return on average equity (ROE) |
| | {header} |
| Net income (1) | {rounded} |
| Coupons on AT1 Instruments (2) | 6 | 5 |"""
        _add_workbook(
            store,
            doc_id=doc_id,
            period_end=None,
            filing_date="undated",
            sections=[
                ("section:sheet-bs-cons", "Consolidated", balance),
                ("section:sheet-other", "Other", apm),
            ],
        )
        store.conn.execute("UPDATE documents SET fiscal_period=? WHERE document_id=?", (fp, doc_id))

    def read() -> dict[str, Any] | None:
        return supplementary_income(store, "synth-bank", "2026-09-30", "EUR", {}, None)

    try:
        add(
            "annual",
            "2025FY",
            "31 Dec. 25 | 31 Dec. 24",
            "150.2 | 120.1",
            "2025 | 2024",
            "150 | 120",
        )
        add(
            "interim",
            "2026Q3",
            "30 Sep. 26 | 31 Dec. 25 | 30 Sep. 25",
            "100.1 | 150.2 | 70.3",
            "9M26 | 9M25",
            "100 | 70",
        )
        result = read()
        assert result and result["value"] == 173e6
        store.conn.execute(
            "UPDATE sections SET markdown=replace(markdown,'150.2','140.2') WHERE document_id='interim'"
        )
        assert read() is None
    finally:
        store.close()
