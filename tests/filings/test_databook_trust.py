"""Group figures from issuer spreadsheets must be right, or visibly absent.

Every workbook here is fictional and mimics one layout habit seen in published databooks.
"""

from __future__ import annotations

import hashlib
import io
from datetime import date
from pathlib import Path
from typing import Any

import openpyxl
import pytest

from filings_library.cas import ContentAddressedStore
from filings_library.databook_extract import (
    extract_databook_observations,
    infer_default_databook_mapping,
)

PCT_LITERAL = '#,##0.0"%"'


def _book(sheets: dict[str, list[list[object]]], formats: dict[str, str] | None = None) -> bytes:
    """Build a workbook; `formats` maps 'Sheet!A1' cells to Excel number formats."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)
    for ref, fmt in (formats or {}).items():
        sheet, cell = ref.split("!")
        wb[sheet][cell].number_format = fmt
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _extract(raw: bytes, **kwargs: Any) -> dict[tuple[str, int, str, str], float]:
    _kind, mapping = infer_default_databook_mapping(raw)
    kwargs.setdefault("filed_date", "2026-10-28")
    rows = extract_databook_observations(raw, source_key="synth", mapping=mapping, **kwargs)
    out: dict[tuple[str, int, str, str], float] = {}
    for r in rows:  # Later rows overwrite earlier ones, exactly like the stored upsert key.
        out[(r["metric_key"], r["fiscal_year"], r["fiscal_period"], r["duration"])] = r["value"]
    return out


HEAD = [None, "Q2 2026", "Q3 2026", "Q3 2026 vs. Q3 2025", "Q3 2026 vs. Q2 2026"]


def test_change_columns_never_replace_the_period_they_compare() -> None:
    raw = _book(
        {
            "Q3 Summary": [
                ["Example Bank - Supplement"],
                HEAD,
                ["Balance sheet, in € bn4"],
                ["Total assets", 1521, 1580, 0.14, 0.04],
            ]
        }
    )
    got = _extract(raw)
    assert got[("total_assets", 2026, "Q3", "instant")] == pytest.approx(1580e9)
    assert got[("total_assets", 2026, "Q2", "instant")] == pytest.approx(1521e9)


def test_units_follow_the_nearest_caption_within_one_sheet() -> None:
    raw = _book(
        {
            "Group Qrtly": [
                ["Example Group"],
                [None, "Q326", "Q226"],
                ["Income statement information", "£m", "£m"],
                ["Net interest income", 3910, 3921],
                ["Balance sheet information", "£bn", "£bn"],
                ["Total assets", 1765.2, 1730.4],
                ["Risk weighted assets (£m)", 366000, 364800],
            ]
        }
    )
    got = _extract(raw)
    assert got[("net_interest_income", 2026, "Q3", "3M")] == pytest.approx(3.910e9)
    assert got[("total_assets", 2026, "Q3", "instant")] == pytest.approx(1765.2e9)


@pytest.mark.parametrize(
    ("stored", "number_format", "expected"),
    [(1.43, "0%", 1.43), (143.0, PCT_LITERAL, 1.43), (143.0, "0.0", 1.43), (1.43, "0.00", 1.43)],
)
def test_ratios_above_one_hundred_percent_are_not_divided_twice(
    stored: float, number_format: str, expected: float
) -> None:
    raw = _book(
        {"Regulatory": [["in € m", "Q3 2026"], ["Liquidity coverage ratio", stored]]},
        {"Regulatory!B2": number_format},
    )
    assert _extract(raw)[("lcr", 2026, "Q3", "instant")] == pytest.approx(expected)


def test_small_percentage_points_share_the_convention_of_their_row() -> None:
    raw = _book({"Group": [["in € m", "Q2 2026", "Q3 2026"], ["NPL ratio", 1.3, 0.9]]})
    got = _extract(raw)
    assert got[("npl_ratio", 2026, "Q3", "instant")] == pytest.approx(0.009)


@pytest.mark.parametrize("division", ["Head Office Qrtly", "Q3 Private Bank", "Central Items"])
def test_divisions_never_stand_in_for_the_group(division: str) -> None:
    group = [["in £m", "Q2 2026", "Q3 2026"], ["Net interest income", 3496, 3559]]
    other = [["in £m", "Q2 2026", "Q3 2026"], ["Net interest income", -34, -32]]
    raw = _book({"1.1 - Income Statement": group, division: other})
    assert _extract(raw)[("net_interest_income", 2026, "Q3", "3M")] == pytest.approx(3.559e9)
    only_division = _book({division: other})
    assert _extract(only_division) == {}


def test_country_sheets_lose_to_the_larger_group_sheet() -> None:
    def rows(nii: float, assets: float) -> list[list[object]]:
        return [
            ["million EUR", "2Q26", "3Q26"],
            ["Net interest income", nii, nii],
            ["Total assets", assets, assets],
        ]

    raw = _book({"Indicators": rows(799, 114170), "Ruritania": rows(53, 2962)})
    got = _extract(raw)
    assert got[("net_interest_income", 2026, "Q3", "3M")] == pytest.approx(799e6)
    assert got[("total_assets", 2026, "Q3", "instant")] == pytest.approx(114170e6)


def test_first_block_is_the_group_and_total_rows_beat_components() -> None:
    raw = _book(
        {
            "Group": [
                ["in € m", "Q2 2026", "Q3 2026"],
                ["Operating costs", -4514, -4550],
                ["Bank levies", -4, 11],
                ["Total operating expenses", -4518, -4539],
                ["Net interest income", 4549, 4270],
                ["Private Bank"],
                ["Net interest income", 1662, 1695],
                ["Total operating expenses", -900, -910],
            ]
        }
    )
    got = _extract(raw)
    assert got[("net_interest_income", 2026, "Q3", "3M")] == pytest.approx(4.270e9)
    assert got[("operating_expenses", 2026, "Q3", "3M")] == pytest.approx(-4.539e9)


def test_split_date_header_and_month_caption_give_real_quarters() -> None:
    raw = _book(
        {
            "Q Statements of Operations": [
                ["Example NV - Quarterly Summary"],
                [None, "Three months ended,", None],
                [None, "Dec 31,", "Mar 29,"],
                ["(unaudited, in millions €)", 2025, 2026],
                ["Net income", 2839.6, 2756.7],
            ],
            "Q Balance Sheets": [
                [None, "Dec 31,", "Mar 29,"],
                ["(unaudited, in millions €)", 2025, 2026],
                ["Total assets", 50566.6, 48060.5],
            ],
        }
    )
    got = _extract(raw, filed_date="undated")
    assert got[("net_income", 2025, "Q4", "3M")] == pytest.approx(2839.6e6)
    assert got[("net_income", 2026, "Q1", "3M")] == pytest.approx(2756.7e6)
    assert got[("total_assets", 2026, "Q1", "instant")] == pytest.approx(48060.5e6)
    assert not any(period == "FY" and dur == "12M" for _m, _y, period, dur in got)


def test_year_to_date_columns_are_not_full_years() -> None:
    raw = _book(
        {
            "P&L_cons": [
                ["million EUR", "Annually (ytd - 3M)", "Annually (ytd - 3M)", "Quarterly"],
                [None, 2026, 2025, "1Q26"],
                ["Net income", 220, 210, 220],
            ]
        }
    )
    got = _extract(raw, filed_date="undated", document_period="2026Q1")
    assert ("net_income", 2026, "FY", "12M") not in got
    assert ("net_income", 2025, "FY", "12M") not in got
    assert got[("net_income", 2026, "Q1", "3M")] == pytest.approx(220e6)


def test_two_row_header_keeps_the_quarterly_columns() -> None:
    raw = _book(
        {
            "Income Statement": [
                [None, None, None, 2025, 2025, 2026],
                [None, "9M26", "9M25", "3Q", "4Q", "1Q"],
                ["Consolidated Income Statement, m"],
                ["Net interest", 11076489, 10844877, 3540513, 3627450, 3587114],
            ]
        },
        {f"Income Statement!{c}4": "#,##0," for c in "BCDEF"},
    )
    got = _extract(raw)
    assert got[("net_interest_income", 2026, "Q3", "9M")] == pytest.approx(11.076489e9)
    assert got[("net_interest_income", 2025, "Q4", "3M")] == pytest.approx(3.627450e9)


@pytest.mark.parametrize(
    ("caption", "expected"),
    [("Half year ended", ("Q2", "6M")), ("Three months ended", ("Q2", "3M")), ("Year ended", None)],
)
def test_half_years_are_not_years(caption: str, expected: tuple[str, str] | None) -> None:
    raw = _book(
        {
            "Group": [
                [None, caption, caption],
                ["£m", "2026-06-30", "2025-06-30"],
                ["Total income", 16501, 14896],
            ]
        }
    )
    got = {(p, d) for m, y, p, d in _extract(raw) if y == 2026}
    assert got == ({expected} if expected else set())


def test_day_month_headers_under_a_year_row() -> None:
    raw = _book(
        {
            "1.2 - Balance Sheet": [
                [None, 2025, 2026],
                [None, "31 December", "30 September"],
                ["Assets", "£m", "£m"],
                ["Total assets", 714553, 758702],
            ]
        }
    )
    got = _extract(raw)
    assert got[("total_assets", 2026, "Q3", "instant")] == pytest.approx(758.702e9)


def test_attributable_profit_is_preferred_within_a_table() -> None:
    raw = _book(
        {
            "Group": [
                ["in € m", "Q2 2026", "Q3 2026"],
                ["Net income", 2043, 2125],
                ["Group net income", 1790, 1888],
            ]
        }
    )
    assert _extract(raw)[("net_income", 2026, "Q3", "3M")] == pytest.approx(1888e6)


def test_statement_tree_uses_the_stored_unit_not_the_displayed_one() -> None:
    from filings_library.databook_extract import load_databook, sheet_scale

    raw = _book(
        {"Income Statement": [[None, "3Q26"], ["Consolidated, m"], ["Revenue", 6902077]]},
        {"Income Statement!B3": "#,##0,"},
    )
    ws = load_databook(raw)["Income Statement"]
    grid = [[c.value for c in row] for row in ws.iter_rows()]
    assert sheet_scale(ws, grid) == 1_000


def test_one_column_never_mixes_two_accounting_standards() -> None:
    from filings_library.databook_quality import qualify_observations

    instant = {"duration": "instant", "statement": "bs"}
    gaap = {**instant, "source_method": "sec_xbrl"}
    rows = [
        _filed("total_assets", 27.3e9, concept="us-gaap:Assets", **gaap),
        _filed("total_liabilities", 13.4e9, concept="us-gaap:Liabilities", **gaap),
        _filed("stockholders_equity", 13.9e9, concept="us-gaap:StockholdersEquity", **gaap),
        _filed("total_assets", 29.0e9, concept="ifrs-full:Assets", **instant),
        _filed("stockholders_equity", 15.3e9, concept="ifrs-full:Equity", **instant),
    ]
    usable, _withheld = qualify_observations(rows, today=date(2026, 12, 22))
    assert {r["concept"].split(":")[0] for r in usable} == {"us-gaap"}


def test_document_without_unit_caption_is_caught_by_its_siblings() -> None:
    from filings_library.databook_quality import qualify_observations

    def revenue(document: str, value: float) -> dict[str, Any]:
        return _parsed("revenue", value, document_id=document, source_method="pdf_tree")

    rows = [revenue("fy24", 780e6), revenue("fy25", 785e6), revenue("fy26", 792_836.0)]
    usable, withheld = qualify_observations(rows, today=date(2026, 12, 22))
    assert [w["document_id"] for w in withheld] == ["fy26"]
    assert len(usable) == 2


def test_quarter_from_year_to_date_survives_a_sign_convention_change() -> None:
    from filings_library.financials import derive_missing_observations

    def cost(period: str, duration: str, value: float) -> dict[str, Any]:
        return _parsed("cost_of_revenue", value, fiscal_period=period, duration=duration)

    rows = [cost("Q1", "3M", 6.7e9), cost("Q2", "6M", -11.7e9)]
    derived = derive_missing_observations(rows)
    assert [d["value"] for d in derived if d["fiscal_period"] == "Q2"] == [pytest.approx(5.0e9)]


def _filed(metric: str, value: float, **extra: Any) -> dict[str, Any]:
    return {
        "source_key": "synth",
        "statement": "pnl",
        "metric_key": metric,
        "fiscal_year": 2025,
        "fiscal_period": "FY",
        "period_end": "2025-12-31",
        "duration": "12M",
        "basis": "reported",
        "value": value,
        "currency": "EUR",
        "tier": 1,
        "source_method": "esef_json",
        "verification_status": "verified",
        **extra,
    }


def test_missing_unit_is_settled_by_filed_figures_or_left_alone() -> None:
    raw = _book(
        {"P&L": [["P&L", "2Q26", "3Q26"], ["NII", 554.8, 587.4], ["Net fees", 129.4, 127.5]]}
    )
    anchors = [_filed("net_interest_income", 2.136e9), _filed("net_fee_income", 0.469e9)]
    key = ("net_interest_income", 2026, "Q3", "3M")
    assert _extract(raw, anchors=anchors)[key] == pytest.approx(587.4e6)
    # One matching metric is not enough evidence to multiply an issuer's number.
    assert _extract(raw, anchors=anchors[:1])[key] == pytest.approx(587.4)


def _parsed(metric: str, value: float, **extra: Any) -> dict[str, Any]:
    row = _filed(metric, value, tier=2, source_method="databook_xlsx", document_id="doc-1")
    return {**row, "concept": f"databook:Group:{metric}", **extra}


def test_verified_is_earned_from_filings_or_arithmetic() -> None:
    from filings_library.databook_quality import qualify_observations

    q3 = {"fiscal_year": 2026, "fiscal_period": "Q3", "period_end": "2026-09-30"}
    instant = {**q3, "statement": "bs", "duration": "instant"}
    rows = [
        _filed("net_interest_income", 15.7e9),
        # Independent currency-compatible filed size anchor establishing monetary scale.
        _filed("total_assets", 1440e9, statement="bs", duration="instant"),
        _parsed("net_interest_income", 15.69e9),
        _parsed("net_interest_income", 4.27e9, **{**q3, "duration": "3M"}),
        _parsed("net_fee_income", 2.6e9, **{**q3, "duration": "3M"}),
        _parsed("total_assets", 1580e9, **instant),
        _parsed("total_liabilities", 1500e9, **instant),
        _parsed("stockholders_equity", 80e9, **instant),
        _parsed("rwa", 350e9, **instant),
        _parsed("cet1_capital", 49e9, **instant),
        _parsed("cet1_ratio", 0.14, **{**instant, "currency": "ratio"}),
    ]
    usable, withheld = qualify_observations(rows, today=date(2026, 12, 22))
    assert withheld == []
    status = {
        (r["metric_key"], r["fiscal_period"]): (r["verification_status"], r.get("verified_by"))
        for r in usable
        if r["tier"] == 2
    }
    assert status[("net_interest_income", "Q3")] == ("verified", "filed_xbrl")
    assert status[("net_fee_income", "Q3")] == ("unverified", None)
    for metric in ("total_assets", "cet1_ratio", "rwa"):
        assert status[(metric, "Q3")] == ("verified", "arithmetic")


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (_parsed("total_assets", 0.14, duration="instant"), "contradicts the filed figure"),
        (
            _parsed("total_assets", 1521.0, duration="instant", fiscal_year=2026),
            "size inconsistent with filed annual figures",
        ),
        (_parsed("lcr", 0.033, duration="instant"), "ratio outside possible range"),
        (_parsed("net_income", 5e9, period_end="2027-12-31"), "period has not ended"),
    ],
)
def test_impossible_figures_are_withheld_with_a_reason(row: dict[str, Any], reason: str) -> None:
    from filings_library.databook_quality import qualify_observations

    filed = _filed("total_assets", 1440e9, duration="instant")
    usable, withheld = qualify_observations([filed, row], today=date(2026, 12, 22))
    assert [u["tier"] for u in usable] == [1]
    assert [w["withheld_reason"] for w in withheld] == [reason]


def test_different_issuer_definition_stays_visible_but_unverified() -> None:
    from filings_library.databook_quality import qualify_observations

    rows = [_filed("net_fee_income", 3.247e9), _parsed("net_fee_income", 2.514e9)]
    usable, withheld = qualify_observations(rows, today=date(2026, 12, 22))
    assert withheld == []
    assert usable[1]["verification_status"] == "unverified"


def test_extractor_upgrade_rebuilds_stored_rows_once(tmp_path: Path) -> None:
    from filings_library.databook_sync import sync_databook_observations_for_company
    from filings_library.models import CompanyTarget
    from filings_library.store import FilingsStore

    raw = _book({"Group": [["in € m", "Q2 2026", "Q3 2026"], ["Total assets", 1521, 1580]]})
    cas = ContentAddressedStore(tmp_path / "cas")
    sha = cas.put_bytes(raw)
    company = CompanyTarget(source_key="synth", ticker="SYN", name="Synthetic Bank")
    with FilingsStore(tmp_path / "f.sqlite3") as store:
        store.upsert_company(company)
        with store.transaction():
            store.conn.execute(
                """INSERT INTO documents(document_id, source_key, adapter, external_id, form_type,
                   form_family, title, filing_date, language, source_url, source_sha256,
                   source_mime, source_bytes, refetchable, is_amendment, converter_id,
                   converter_version, markdown_sha256, created_at)
                   VALUES('d1','synth','earnings_watch','x','databook','databook','Q3 2026 databook',
                   '2026-10-28','en','https://example.com/x.xlsx',?,
                   'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',?,0,0,
                   'xlsx','1','m','2026-10-28')""",
                (sha, len(raw)),
            )
        # A row written by an older extractor, including its change-column mistake.
        store.replace_financial_observations(
            "synth",
            document_id="d1",
            source_method="databook_xlsx",
            observations=[_parsed("total_assets", 0.14, document_id="d1", duration="instant")],
        )
        assert sync_databook_observations_for_company(company, store, cas) == 2
        values = {o["value"] for o in store.list_financial_observations("synth")}
        assert values == {1521e6, 1580e6}
        assert sync_databook_observations_for_company(company, store, cas) == 0


# Regressions from the independent review of the first version of this extractor.


def _statement(rows: list[dict[str, Any]], **extra: Any) -> tuple[list[Any], list[Any]]:
    from filings_library.databook_quality import qualify_observations

    return qualify_observations(rows, today=date(2026, 12, 22), **extra)


def test_a_wrong_caption_on_one_sheet_leaves_the_others_alone() -> None:
    raw = _book(
        {
            "Income Statement": [["in €bn", "Q3 2026"], ["Total revenues", 6200]],
            "Balance Sheet": [["in €m", "Q3 2026"], ["Total assets", 125000]],
        }
    )
    assert _extract(raw)[("total_assets", 2026, "Q3", "instant")] == pytest.approx(125e9)


def test_each_table_keeps_its_own_header() -> None:
    raw = _book(
        {
            "Balance Sheet": [
                ["in €m", "FY 2025", "FY 2024"],
                ["Total assets", 110000, 100000],
                [None],
                ["in €m", "Q2 2026", "Q1 2026"],
                ["Total assets", 127000, 120000],
            ]
        }
    )
    got = _extract(raw)
    assert got[("total_assets", 2025, "FY", "instant")] == pytest.approx(110e9)
    assert got[("total_assets", 2026, "Q2", "instant")] == pytest.approx(127e9)


@pytest.mark.parametrize("qualifier", ["(adjusted)", "(average)", "(excl. levies)"])
def test_a_qualified_row_is_not_the_reported_figure(qualifier: str) -> None:
    rows = [[f"Net income {qualifier}", 320], ["Net income", 80]]
    raw = _book({"Group": [["in €m", "Q1 2026"], *rows]})
    assert _extract(raw)[("net_income", 2026, "Q1", "3M")] == pytest.approx(80e6)


def test_own_definition_does_not_cost_the_group_sheet_its_place() -> None:
    raw = _book(
        {
            "Group Qrtly": [["in £m", "FY 2025", "Q1 2026"], ["Total assets", 121000, 128000]],
            "Ruritania": [["in £m", "Q1 2026"], ["Total assets", 90000]],
        }
    )
    filed = _filed("total_assets", 110e9, duration="instant", statement="bs")
    got = _extract(raw, anchors=[filed])
    assert got[("total_assets", 2026, "Q1", "instant")] == pytest.approx(128e9)


def test_a_good_record_does_not_verify_a_contradicted_period() -> None:
    def pair(year: int, filed: float, parsed: float) -> list[dict[str, Any]]:
        when = {"fiscal_year": year, "period_end": f"{year}-12-31", "duration": "instant"}
        return [
            _filed("total_assets", filed, **when),
            _parsed("total_assets", parsed, **{**when, "fiscal_period": "Q4"}),
        ]

    rows = [*pair(2023, 100e9, 100e9), *pair(2024, 105e9, 105e9), *pair(2025, 110e9, 11e9)]
    usable, withheld = _statement(rows)
    assert [(w["fiscal_year"], w["withheld_reason"]) for w in withheld] == [
        (2025, "contradicts the filed figure")
    ]
    assert all(r["verification_status"] == "verified" for r in usable)
    # A smaller contradiction stays visible, but not as verified.
    soft = [*pair(2023, 100e9, 100e9), *pair(2024, 105e9, 105e9), *pair(2025, 110e9, 95e9)]
    status = {
        r["fiscal_year"]: r["verification_status"] for r in _statement(soft)[0] if r["tier"] == 2
    }
    assert status == {2023: "verified", 2024: "verified", 2025: "unverified"}


def test_a_quarter_only_the_other_standard_covers_is_kept() -> None:
    annual = {"concept": "ifrs-full:Assets", "duration": "instant"}
    quarter = {"concept": "us-gaap:Assets", "duration": "instant", "source_method": "sec_xbrl"}
    rows = [
        _filed("total_assets", 100e9, **annual),
        _filed("net_income", 5e9, concept="ifrs-full:ProfitLoss"),
        _filed("total_assets", 101e9, **quarter, fiscal_period="Q1", period_end="2025-03-31"),
    ]
    assert len(_statement(rows)[0]) == 3


def test_percent_label_on_plain_numbers_means_percentage_points() -> None:
    raw = _book({"Group": [["in €m", "Q2 2026", "Q3 2026"], ["NPL ratio (%)", 0.92, 0.85]]})
    assert _extract(raw)[("npl_ratio", 2026, "Q3", "instant")] == pytest.approx(0.0085)
    raw = _book({"Group": [["in €m", "Q3 2026"], ["CET1 ratio (%)", 0.135]]})
    assert _extract(raw)[("cet1_ratio", 2026, "Q3", "instant")] == pytest.approx(0.135)


def test_quarter_labels_follow_the_fiscal_year() -> None:
    raw = _book({"Group": [["in €m", "Q1 2026", "Q2 2026"], ["Total revenues", 100, 110]]})
    _kind, mapping = infer_default_databook_mapping(raw)
    rows = extract_databook_observations(
        raw,
        source_key="synth",
        mapping=mapping,
        filed_date="2026-01-28",
        document_period="2026Q2",
        fy_end_month=6,
    )
    assert {r["fiscal_period"]: r["period_end"] for r in rows} == {
        "Q1": "2025-09-30",
        "Q2": "2025-12-31",
    }


def _store_with_databook(root: Path, *, form: str = "databook") -> tuple[Any, Any, Any, str, bytes]:
    from filings_library.models import CompanyTarget
    from filings_library.store import FilingsStore

    raw = _book({"Group": [["in € m", "Q3 2026"], ["Total assets", 1580]]})
    cas = ContentAddressedStore(root / "cas")
    company = CompanyTarget(source_key="synth", ticker="SYN", name="Synthetic Bank")
    store = FilingsStore(root / "f.sqlite3")
    store.upsert_company(company)
    sha = hashlib.sha256(raw).hexdigest()
    with store.transaction():
        store.conn.execute(
            """INSERT INTO documents(document_id, source_key, adapter, external_id, form_type,
               form_family, title, filing_date, language, source_url, source_sha256,
               source_mime, source_bytes, refetchable, is_amendment, converter_id,
               converter_version, markdown_sha256, created_at)
               VALUES('d1','synth','earnings_watch','x',?,'databook','Q3 2026 databook',
               '2026-10-28','en','https://example.com/x.xlsx',?,
               'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',1,0,0,
               'xlsx','1','m','2026-10-28')""",
            (form, sha),
        )
    return store, cas, company, sha, raw


def test_a_workbook_missing_from_storage_stays_pending(tmp_path: Path) -> None:
    from filings_library.databook_sync import sync_databook_observations_for_company

    store, cas, company, _sha, raw = _store_with_databook(tmp_path)
    old = _parsed("total_assets", 0.14, document_id="d1", duration="instant")
    store.replace_financial_observations(
        "synth", document_id="d1", source_method="databook_xlsx", observations=[old]
    )
    assert sync_databook_observations_for_company(company, store, cas) == 0
    cas.put_bytes(raw)
    assert sync_databook_observations_for_company(company, store, cas) == 1
    assert [o["value"] for o in store.list_financial_observations("synth")] == [1580e6]
    store.close()


# Regressions from the second independent review.


def test_sheets_with_non_latin_names_are_told_apart() -> None:
    raw = _book(
        {
            "损益表": [["in $bn", "Q3 2026"], ["Total revenues", 6200]],
            "资产负债表": [["in $m", "Q3 2026"], ["Total assets", 125000]],
        }
    )
    assert _extract(raw)[("total_assets", 2026, "Q3", "instant")] == pytest.approx(125e9)


def test_a_second_table_with_one_period_has_its_own_header() -> None:
    raw = _book(
        {
            "Balance Sheet": [
                ["in €m", "FY 2025", "FY 2024"],
                ["Total assets", 110000, 100000],
                ["in €m", "Q2 2026"],
                ["Total liabilities", 117000],
            ]
        }
    )
    got = _extract(raw)
    assert got[("total_liabilities", 2026, "Q2", "instant")] == pytest.approx(117e9)
    assert ("total_liabilities", 2025, "FY", "instant") not in got


def test_a_qualifier_in_its_own_column_is_respected() -> None:
    rows = [["Net income", "(adjusted)", 320], ["Net income", "(reported)", 80]]
    raw = _book({"Group": [["in €m", None, "Q1 2026"], *rows]})
    assert _extract(raw)[("net_income", 2026, "Q1", "3M")] == pytest.approx(80e6)


def test_one_close_year_does_not_make_a_country_the_group() -> None:
    raw = _book(
        {
            "Group Qrtly": [["in £m", "FY 2025", "Q1 2026"], ["Total assets", 121000, 128000]],
            "Ruritania": [["in £m", "FY 2025", "Q1 2026"], ["Total assets", 109000, 90000]],
        }
    )
    filed = _filed("total_assets", 110e9, duration="instant", statement="bs")
    got = _extract(raw, anchors=[filed])
    assert got[("total_assets", 2026, "Q1", "instant")] == pytest.approx(128e9)


def test_a_loss_is_not_verified_by_a_profit_of_the_same_size() -> None:
    _, withheld = _statement([_filed("net_income", -100e6), _parsed("net_income", 100e6)])
    assert [w["withheld_reason"] for w in withheld] == ["contradicts the filed figure"]
    # Costs are printed with either sign.
    costs = [_filed("operating_expenses", 100e6), _parsed("operating_expenses", -100e6)]
    assert _statement(costs)[0][1]["verification_status"] == "verified"


def test_arithmetic_does_not_overrule_the_filing() -> None:
    instant = {"duration": "instant", "statement": "bs"}
    rows = [_filed("total_assets", 110e9, **instant)]
    for metric, value in (("total_assets", 95e9), ("total_liabilities", 90e9)):
        rows.append(_parsed(metric, value, **instant, fiscal_period="Q4"))
    rows.append(_parsed("stockholders_equity", 5e9, **instant, fiscal_period="Q4"))
    status = {
        r["metric_key"]: r["verification_status"] for r in _statement(rows)[0] if r["tier"] == 2
    }
    assert set(status.values()) == {"unverified"}


def test_a_standalone_quarter_survives_the_other_standards_nine_months() -> None:
    nine = {"concept": "ifrs-full:ProfitLoss", "fiscal_period": "Q3", "duration": "9M"}
    quarter = {"concept": "us-gaap:NetIncomeLoss", "source_method": "sec_xbrl"}
    rows = [
        _filed("net_income", 9e9, **nine),
        _filed("net_income", 12e9, concept="ifrs-full:ProfitLoss"),
        _filed("net_income", 3e9, **quarter, fiscal_period="Q3", duration="3M"),
    ]
    assert len(_statement(rows)[0]) == 3


@pytest.mark.parametrize(
    ("cells", "formats", "expected"),
    [
        ([0.05, 0.04], {}, 0.0004),  # "(%)" on plain numbers: 0.04%.
        ([0.06, 0.061], {"Group!B2": "0.0%"}, 0.061),  # The neighbour shows decimals are used.
        ([0.06, 6.1], {"Group!B2": "0.0%"}, 0.061),
    ],
)
def test_small_percentages_follow_label_and_neighbours(
    cells: list[float], formats: dict[str, str], expected: float
) -> None:
    raw = _book({"Group": [["in €m", "Q2 2026", "Q3 2026"], ["NPL ratio (%)", *cells]]}, formats)
    assert _extract(raw)[("npl_ratio", 2026, "Q3", "instant")] == pytest.approx(expected)


@pytest.mark.parametrize(
    "header",
    [
        [["in €m", "Sep-25", "Dec-25"]],
        [[None, "FY2026", "FY2026"], ["in €m", "Q1", "Q2"]],
        [[None, 2026, 2026], ["in €m", "Q1", "Q2"]],
        [["in €m", "Q1 FY2026", "Q2 FY2026"]],
        [["in €m", "FY26 1Q", "FY26 2Q"]],
    ],
)
def test_every_header_style_follows_the_fiscal_year(header: list[list[object]]) -> None:
    raw = _book({"Group": [*header, ["Total assets", 100, 110]]})
    got = _extract(raw, fy_end_month=6, filed_date="2026-01-28", document_period="2026Q2")
    assert {k[1:3]: v for k, v in got.items()} == {(2026, "Q1"): 100e6, (2026, "Q2"): 110e6}


# Release C qualification hardening: persisted flags, unknown methods, currency/date/basis, 1000x.


@pytest.mark.parametrize(
    "method", ["pdf_tree", "html_tree", "pdf_layout", "pnl_tree", "llm_pdf", "unknown_parser"]
)
def test_ungrounded_persisted_verified_flag_is_requalified_on_read(method: str) -> None:
    row = _parsed(
        "revenue",
        420e6,
        source_method=method,
        tier=3 if method == "llm_pdf" else 2,
        verification_status="verified",
        verified_by="stale",
    )
    usable, withheld = _statement([row])
    assert withheld == []
    assert len(usable) == 1
    assert usable[0]["verification_status"] == "unverified"
    assert "verified_by" not in usable[0]


def test_unknown_parser_method_cannot_bypass_qualification_or_withholding() -> None:
    impossible_ratio = _parsed(
        "cet1_ratio",
        14.0,
        statement="capital",
        duration="instant",
        currency="ratio",
        source_method="unknown_pdf_parser",
        tier=2,
        verification_status="verified",
    )
    valid_tier3 = _parsed(
        "cet1_ratio",
        0.14,
        statement="capital",
        duration="instant",
        currency="ratio",
        source_method="unknown_llm_v9",
        tier=3,
        verification_status="verified",
    )
    usable, withheld = _statement([impossible_ratio, valid_tier3])
    assert [(w["source_method"], w["withheld_reason"]) for w in withheld] == [
        ("unknown_pdf_parser", "ratio outside possible range")
    ]
    assert len(usable) == 1
    assert usable[0]["source_method"] == "unknown_llm_v9"
    assert usable[0]["verification_status"] == "unverified"


def test_filed_xbrl_and_html_interim_proof_paths_are_preserved() -> None:
    filed_sec = _filed("revenue", 100e9, source_method="sec_xbrl")
    filed_esef = _filed("net_income", 12e9, source_method="esef_json")
    interim = _parsed(
        "revenue",
        25e9,
        fiscal_year=2026,
        fiscal_period="Q1",
        period_end="2026-03-31",
        duration="3M",
        source_method="html_interim",
        verification_status="verified",
    )
    usable, withheld = _statement([filed_sec, filed_esef, interim])
    assert withheld == []
    assert [u["verification_status"] for u in usable] == ["verified", "verified", "verified"]


@pytest.mark.parametrize(
    "mismatch",
    [
        {"period_end": "2025-09-30"},
        {"currency": "USD"},
        {"basis": "adjusted"},
    ],
)
def test_filed_match_requires_same_date_currency_and_basis(mismatch: dict[str, Any]) -> None:
    filed = _filed("revenue", 100e9, period_end="2025-12-31", currency="EUR", basis="reported")
    parsed_kwargs: dict[str, Any] = {
        "source_method": "pdf_tree",
        "period_end": "2025-12-31",
        "currency": "EUR",
        "basis": "reported",
        **mismatch,
    }
    parsed = _parsed("revenue", 100e9, **parsed_kwargs)
    usable, withheld = _statement([filed, parsed])
    assert withheld == []
    tier2 = next(r for r in usable if r["tier"] == 2)
    assert tier2["verification_status"] == "unverified"
    assert "verified_by" not in tier2


def test_1000x_scaled_arithmetic_is_never_certified_without_independent_scale_anchor() -> None:
    q3 = {"fiscal_year": 2026, "fiscal_period": "Q3", "period_end": "2026-09-30"}
    instant = {**q3, "statement": "bs", "duration": "instant"}
    cap = {**q3, "statement": "capital", "duration": "instant"}

    # 1. No balance-sheet/capital anchor at all: 1000x-too-small BS and capital pass arithmetic
    #    identities, so they must stay visible as unverified rather than verified.
    unanchored_1000x = [
        _parsed("total_assets", 1.58e9, **instant),
        _parsed("total_liabilities", 1.50e9, **instant),
        _parsed("stockholders_equity", 0.08e9, **instant),
        _parsed("rwa", 350e6, **cap),
        _parsed("cet1_capital", 49e6, **cap),
        _parsed("cet1_ratio", 0.14, **{**cap, "currency": "ratio"}),
    ]
    usable, withheld = _statement(unanchored_1000x)
    assert withheld == []
    assert len(usable) == len(unanchored_1000x)
    assert all(r["verification_status"] == "unverified" for r in usable)
    assert all("verified_by" not in r for r in usable)

    # 2. With a currency-compatible filed total_assets anchor (1440e9 EUR), 1000x-off capital/RWA
    #    passes capital/rwa == cet1_ratio, yet fails scale anchoring and must stay unverified.
    filed_assets = _filed("total_assets", 1440e9, statement="bs", duration="instant")
    anchored_bad_cap = [
        filed_assets,
        _parsed("rwa", 350e6, **cap),
        _parsed("cet1_capital", 49e6, **cap),
        _parsed("cet1_ratio", 0.14, **{**cap, "currency": "ratio"}),
    ]
    usable_cap, withheld_cap = _statement(anchored_bad_cap)
    assert withheld_cap == []
    tier2_cap = [r for r in usable_cap if r["tier"] == 2]
    assert len(tier2_cap) == 3
    assert all(r["verification_status"] == "unverified" for r in tier2_cap)

    # 3. A filed anchor in a DIFFERENT currency (USD vs EUR) must not certify EUR arithmetic.
    filed_usd = _filed("total_assets", 1440e9, statement="bs", duration="instant", currency="USD")
    wrong_ccy = [
        filed_usd,
        _parsed("total_assets", 1580e9, **instant),
        _parsed("total_liabilities", 1500e9, **instant),
        _parsed("stockholders_equity", 80e9, **instant),
    ]
    usable_ccy, withheld_ccy = _statement(wrong_ccy)
    assert withheld_ccy == []
    assert all(r["verification_status"] == "unverified" for r in usable_ccy if r["tier"] == 2)


def test_arithmetic_with_currency_compatible_scale_anchor_certifies_positive_controls() -> None:
    q3 = {"fiscal_year": 2026, "fiscal_period": "Q3", "period_end": "2026-09-30"}
    instant = {**q3, "statement": "bs", "duration": "instant"}
    cap = {**q3, "statement": "capital", "duration": "instant"}
    rows = [
        _filed("total_assets", 1440e9, statement="bs", duration="instant"),
        _parsed("total_assets", 1580e9, **instant),
        _parsed("total_liabilities", 1500e9, **instant),
        _parsed("stockholders_equity", 80e9, **instant),
        _parsed("rwa", 350e9, **cap),
        _parsed("cet1_capital", 49e9, **cap),
        _parsed("cet1_ratio", 0.14, **{**cap, "currency": "ratio"}),
    ]
    usable, withheld = _statement(rows)
    assert withheld == []
    status = {
        r["metric_key"]: (r["verification_status"], r.get("verified_by"))
        for r in usable
        if r["tier"] == 2
    }
    for metric in (
        "total_assets",
        "total_liabilities",
        "stockholders_equity",
        "rwa",
        "cet1_capital",
        "cet1_ratio",
    ):
        assert status[metric] == ("verified", "arithmetic")


@pytest.mark.parametrize("tier", [1, 2, 3, None])
def test_a_tier_is_not_evidence_for_a_new_parser(tier):
    parsed = _parsed("net_income", 1e6, tier=tier, source_method="new_parser")
    usable, withheld = _statement([parsed])
    assert not withheld and usable[0]["verification_status"] == "unverified"


def test_an_invalid_date_cannot_supply_evidence():
    filed = _filed("net_income", 1e6, period_end="2025-02-30")
    parsed = _parsed("net_income", 1e6, period_end="2025-02-30")
    usable, withheld = _statement([filed, parsed])
    assert not withheld and usable[-1]["verification_status"] == "unverified"
