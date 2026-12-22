"""Interim tables of foreign issuers: a gap is fine, a wrong figure is not."""

from __future__ import annotations

from typing import Any

import pytest

from filings_library.financials import build_financial_statements
from filings_library.interim_tables import (
    interim_observations,
    read_interim_statements,
    sync_interim_tables_for_company,
    ties_to_tagged_year_end,
)
from filings_library.results_summary import summarize_results

INCOME_TITLE = "Unaudited Interim Condensed Consolidated Statements of Income"
SPAN = "For the three and nine-month periods ended September 30, 2026 and 2025"
CAPTION = "(In thousands of U.S. Dollars, except earnings per share)"
INCOME = f"""
{INCOME_TITLE} {SPAN}
{CAPTION}
|  |  | Three-month period ended |  | Nine-month period ended |  |
| --- | --- | --- | --- | --- | --- |
|  | Note | 09/30/2026 | 09/30/2025 | 09/30/2026 | 09/30/2025 |
| Interest income | 6 | 900 | 700 | 2,500 | 2,000 |
| Total revenue |  | 1,000 | 750 | 2,800 | 2,100 |
| Cost of sales | 6 | (400) | (300) | (1,100) | (900) |
| Gross profit |  | 600 | 450 | 1,700 | 1,200 |
| Income before income taxes |  | 400 | 300 | 1,100 | 800 |
| Income taxes | 30 | (100) | (75) | (300) | (200) |
| Net income for the period |  | 300 | 225 | 800 | 600 |
| Earnings per share – Basic | 9 | 0.2256 | 0.1617 | 0.6234 | 0.4094 |
| Earnings per share – Diluted | 9 | 0.2235 | 0.1595 | 0.6166 | 0.4031 |
| Weighted average ordinary shares - basic (in thousands of shares) | 9 | 4,834 | 4,838 | 4,849 | 4,827 |
"""
BALANCE_TITLE = "Unaudited Interim Condensed Consolidated Statements of Financial Position"
BALANCE_HEAD = """|  | Note | 09/30/2026 | 12/31/2025 |
| --- | --- | --- | --- |"""
BALANCE = f"""
{BALANCE_TITLE} As of September 30, 2026 and December 31, 2025
(In thousands of U.S. Dollars)
{BALANCE_HEAD}
| Cash and cash equivalents | 11 | 2,000 | 1,500 |
| Total assets |  | 8,000 | 7,000 |
Field: Page; Sequence: 8
{BALANCE_TITLE} As of September 30, 2026 and December 31, 2025
(In thousands of U.S. Dollars)
{BALANCE_HEAD}
| Borrowings | 22 | 5,000 | 4,600 |
| Total liabilities |  | 6,000 | 5,500 |
| Total equity |  | 2,000 | 1,500 |
| Total liabilities and equity |  | 8,000 | 7,000 |
"""
YEAR_END = "2025-12-31"
TAGGED = {
    ("total_assets", YEAR_END, "USD"): [7_000_000.0],
    ("total_liabilities", YEAR_END, "USD"): [5_500_000.0],
    ("stockholders_equity", YEAR_END, "USD"): [1_500_000.0],
}


def _figures(text: str, **issuer: Any) -> dict[tuple[str, int, str, str], tuple[float, str]]:
    statements = read_interim_statements(text)
    if "bs" not in statements:
        return {}
    arguments = {"fy_end_month": 12, "period_scheme": "calendar-q"} | issuer
    rows = interim_observations(
        statements, source_key="synth", document_id="d", filed_date="2026-11-12", **arguments
    )
    return {
        (r["metric_key"], r["fiscal_year"], r["fiscal_period"], r["duration"]): (
            r["value"],
            r["currency"],
        )
        for r in rows
    }


def test_every_value_keeps_the_column_it_is_printed_in() -> None:
    found = _figures(INCOME + BALANCE)
    assert found[("revenue", 2026, "Q3", "3M")] == (1_000_000.0, "USD")
    assert found[("revenue", 2025, "Q3", "3M")] == (750_000.0, "USD")
    assert found[("net_income", 2026, "Q3", "9M")] == (800_000.0, "USD")
    assert found[("eps_diluted", 2026, "Q3", "3M")] == (0.2235, "USD/shares")
    # The balance sheet runs over two printed pages; its year end is left to the annual report.
    assert found[("total_assets", 2026, "Q3", "instant")] == (8_000_000.0, "USD")
    assert found[("total_liabilities", 2026, "Q3", "instant")] == (6_000_000.0, "USD")
    assert not [k for k in found if k[2] in ("Q4", "FY") or "share" in k[0]]


SHIFTED = """
Unaudited consolidated statements of profit or loss and other comprehensive income
(All amounts in thousands of U.S. dollars (“$”) unless otherwise indicated)
|  | Three Months Ended |  |  |  |  |  |
| --- | --- | --- | --- | --- | --- | --- |
|  | September 30, |  | June 30, |  | September 30, |  |
|  | 2026 |  | 2026 |  | 2025 |  |
|  | (Unaudited) |  | (Unaudited) |  | (Unaudited) |  |
| Continuing operations |  |  |  |  |  |  |
| Revenue |  | $360 |  | $330 |  | $80 |
| Direct costs | (130) |  | (120) |  | (30) |  |
| Gross profit | 230 |  | 210 |  | 50 |  |
| Loss before taxation | (100) |  | (110) |  | (60) |  |
| Income tax expense | (10) |  | (10) |  | (5) |  |
| Loss from continuing operations | (110) |  | (120) |  | (65) |  |
| Loss from discontinued operation | (40) |  | — |  | (5) |  |
| Loss for the period | (150) |  | (120) |  | (70) |  |
"""


def test_currency_signs_may_push_a_whole_row_aside() -> None:
    found = _figures(SHIFTED + BALANCE)
    assert found[("revenue", 2026, "Q3", "3M")][0] == 360_000.0
    assert found[("revenue", 2026, "Q2", "3M")][0] == 330_000.0
    assert found[("revenue", 2025, "Q3", "3M")][0] == 80_000.0
    assert found[("net_income", 2026, "Q3", "3M")][0] == -150_000.0


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # Dates that cannot be read must not become a year end.
        ("09/30/2026 | 09/30/2025 | 09/30/2026", "2026 | 09/30/2025 | 09/30/2026"),
        ("09/30/2026 | 09/30/2025 | 09/30/2026", "09/15/2026 | 09/30/2025 | 09/30/2026"),
        # Two period lengths in the title settle neither column.
        ("Three-month period ended |  | Nine-month period ended", " |  | "),
        # One currency and one unit, or nothing.
        ("thousands of U.S. Dollars", "U.S. Dollars, except shares in thousands"),
        ("(In thousands of U.S. Dollars", "(In thousands of U.S. Dollars or HK$"),
        ("(In thousands of U.S. Dollars", "(In thousands"),
        ("| 1,000 | 750 |", "| R$1,000 | R$750 |"),
        ("except earnings per share)", "except per share amounts in cents)"),
        (
            "(In thousands of U.S. Dollars, except",
            "(In billions of U.S. Dollars, shares in millions, except",
        ),
        # Figures that are not the reported ones.
        (CAPTION, CAPTION + " Adjusted non-GAAP results"),
        ("|  | Note | 09/30/2026", "| Segment A | Note | 09/30/2026"),
        ("|  | Note | 09/30/2026", "| Parent company only | Note | 09/30/2026"),
        ("Nine-month period ended", "Nine-month period ended, pro forma"),
        (INCOME_TITLE, INCOME_TITLE.replace("Income", "Comprehensive Income")),
        (INCOME_TITLE, "Parent Company Only " + INCOME_TITLE),
        # The statement has to add up.
        ("| Net income for the period |  | 300 |", "| Net income for the period |  | 310 |"),
        ("| Gross profit |  | 600 |", "| Gross profit |  | 660 |"),
    ],
)
def test_a_doubtful_income_statement_is_left_out(old: str, new: str) -> None:
    assert old in INCOME
    found = _figures(INCOME.replace(old, new, 1) + BALANCE)
    assert found  # The balance sheet still counts.
    assert not [k for k in found if k[0] in ("revenue", "net_income", "eps_basic")]


@pytest.mark.parametrize(
    "row",
    [
        "| Total revenue | 7 | 1,000 |  | 2,800 | 2,100 |",
        "| Total revenue | 7 | 1,000 | 750 | 2,800 | 2,100 |",
    ],
)
def test_note_numbers_and_gaps_never_shift_a_value(row: str) -> None:
    found = _figures(
        INCOME.replace("| Total revenue |  | 1,000 | 750 | 2,800 | 2,100 |", row) + BALANCE
    )
    assert found.get(("revenue", 2026, "Q3", "3M"), (1_000_000.0,))[0] == 1_000_000.0
    assert found.get(("revenue", 2025, "Q3", "3M"), (750_000.0,))[0] == 750_000.0


def test_an_undated_column_is_skipped_without_moving_the_others() -> None:
    found = _figures(INCOME.replace("09/30/2025 | 09/30/2026", "09/30 | 09/30/2026", 1) + BALANCE)
    revenue = {k[1:]: v[0] for k, v in found.items() if k[0] == "revenue"}
    assert revenue == {
        (2026, "Q3", "3M"): 1_000_000.0,
        (2026, "Q3", "9M"): 2_800_000.0,
        (2025, "Q3", "9M"): 2_100_000.0,
    }


def test_a_reference_is_never_an_amount() -> None:
    head = BALANCE_HEAD.replace("Note", "No.")
    text = BALANCE.replace(BALANCE_HEAD, head).replace(
        "| Cash and cash equivalents | 11 | 2,000 | 1,500 |",
        "| Cash and cash equivalents | 11 | 2,000 |  |",
    )
    assert _figures(INCOME + text)[("cash", 2026, "Q3", "instant")][0] == 2_000_000.0
    bare = text.replace("|  | No. |", "|  |  |")
    assert _figures(INCOME + bare).get(("cash", 2026, "Q3", "instant")) in (
        None,
        (2_000_000.0, "USD"),
    )


def test_a_change_column_is_not_a_period() -> None:
    table = INCOME.replace(
        "| Three-month period ended |  | Nine-month period ended |  |",
        "| Three-month period ended |  | Change | |",
    ).replace(
        "| 09/30/2026 | 09/30/2025 | 09/30/2026 | 09/30/2025 |",
        "| 09/30/2026 | 09/30/2025 | % | abs. |",
    )
    found = _figures(table + BALANCE)
    assert {k[3] for k in found if k[0] == "revenue"} <= {"3M"}
    assert found.get(("revenue", 2025, "Q3", "3M"), (750_000.0, "USD")) == (750_000.0, "USD")


def test_twelve_months_never_become_a_fiscal_year() -> None:
    table = INCOME.replace("Nine-month period ended", "Twelve-month period ended")
    assert not [k for k in _figures(table + BALANCE) if k[3] == "12M" or k[2] == "FY"]
    # Nine months do not end a March year's third quarter in September.
    assert not [k for k in _figures(INCOME + BALANCE, fy_end_month=3) if k[3] == "9M"]


def test_the_balance_sheet_must_repeat_the_tagged_year_end() -> None:
    statements = read_interim_statements(INCOME + BALANCE)
    assert ties_to_tagged_year_end(statements, TAGGED)
    assert not ties_to_tagged_year_end(statements, {})
    assert not ties_to_tagged_year_end(statements, {k: [v[0] * 1000] for k, v in TAGGED.items()})
    assert not ties_to_tagged_year_end(
        statements, {(m, e, "HKD"): v for (m, e, _c), v in TAGGED.items()}
    )
    only = {("total_assets", YEAR_END, "USD"): [7_000_000.0]}
    assert not ties_to_tagged_year_end(statements, only)


def test_a_second_balance_sheet_is_never_added_to_the_first() -> None:
    parent = (
        BALANCE.replace("8,000", "3,000")
        .replace("6,000", "2,000")
        .replace("2,000 |  1", "1,000 | 1")
    )
    for between in ("Parent company only\n", ""):
        found = _figures(INCOME + BALANCE + between + parent)
        assert found[("total_assets", 2026, "Q3", "instant")][0] == 8_000_000.0
        assert found[("total_liabilities", 2026, "Q3", "instant")][0] == 6_000_000.0


def test_a_balance_sheet_that_does_not_balance_is_left_out() -> None:
    assert "bs" not in read_interim_statements(BALANCE.replace("| 6,000 |", "| 6,100 |", 1))


def _tagged_year(metric: str, value: float, statement: str) -> dict[str, Any]:
    return {
        "source_key": "synth",
        "statement": statement,
        "metric_key": metric,
        "label": metric,
        "fiscal_year": 2025,
        "fiscal_period": "FY",
        "period_end": YEAR_END,
        "duration": "instant" if statement == "bs" else "12M",
        "basis": "reported",
        "value": value,
        "currency": "USD",
        "scale": 1,
        "decimals": 0,
        "document_id": "annual",
        "locator": "",
        "tier": 1,
        "source_method": "sec_xbrl",
        "concept": f"ifrs-full:{metric}",
        "verification_status": "verified",
        "filed_date": "2026-04-01",
    }


ANNUAL = [
    _tagged_year("total_assets", 7_000_000.0, "bs"),
    _tagged_year("total_liabilities", 5_500_000.0, "bs"),
    _tagged_year("stockholders_equity", 1_500_000.0, "bs"),
    _tagged_year("revenue", 3_000_000.0, "pnl"),
]


def test_printed_quarters_are_never_mixed_with_the_annual_report() -> None:
    printed = interim_observations(
        read_interim_statements(INCOME + BALANCE),
        source_key="synth",
        document_id="q3",
        filed_date="2026-11-12",
        fy_end_month=12,
        period_scheme="calendar-q",
    )
    statements = build_financial_statements([*ANNUAL, *printed], periodicity="quarterly")
    revenue = next(r for r in statements["rows"] if r["key"] == "revenue")["values"]
    # 2025-Q4 would be the year minus nine months from another report.
    assert set(revenue) == {"2026-Q3", "2025-Q3"}
    assert not statements.get("ltm_meta")
    summary = summarize_results(statements)
    assert summary is not None
    assert next(ln for ln in summary["lines"] if ln["key"] == "revenue")["change_pct"] == 33.3


def test_printed_lines_do_not_enter_debt_or_ratios() -> None:
    printed = interim_observations(
        read_interim_statements(INCOME + BALANCE),
        source_key="synth",
        document_id="q3",
        filed_date="2026-11-12",
        fy_end_month=12,
        period_scheme="calendar-q",
    )
    statements = build_financial_statements([*ANNUAL, *printed], periodicity="quarterly")
    inputs = statements["valuation_inputs"]
    assert not str(inputs.get("bs_period") or "").startswith("2026")
    assert not [
        r["key"]
        for r in statements["ratios"]
        if (r["values"].get("2026-Q3") or {}).get("val") is not None
    ]


def test_better_sources_keep_their_ratios_next_to_printed_lines() -> None:
    def quarter(metric: str, value: float, method: str, statement: str = "bs") -> dict[str, Any]:
        return _tagged_year(metric, value, statement) | {
            "fiscal_year": 2026,
            "fiscal_period": "Q3",
            "period_end": "2026-09-30",
            "document_id": method,
            "filed_date": "2026-11-12",
            "tier": 2,
            "source_method": method,
            "verification_status": "unverified" if method == "databook_xlsx" else "verified",
        }

    workbook = [
        quarter("stockholders_equity", 2_000_000.0, "databook_xlsx"),
        quarter("total_assets", 8_000_000.0, "databook_xlsx"),
        quarter("rwa", 4_000_000.0, "databook_xlsx", "capital"),
        quarter("minority_interest", 100_000.0, "databook_xlsx"),
    ]
    printed = [
        quarter("stockholders_equity", 2_000_000.0, "html_interim"),
        quarter("total_assets", 8_000_000.0, "html_interim"),
    ]
    minority = _tagged_year("minority_interest", 50_000.0, "bs")

    def analytics(rows: list[dict[str, Any]]) -> tuple[Any, ...]:
        built = build_financial_statements(rows, periodicity="quarterly", template="bank")
        return (
            built["ratios"],
            built["valuation_inputs"],
            built["ltm_meta"],
            built["ratios_periods"],
        )

    for base in ([*ANNUAL, minority, *workbook], [*ANNUAL, minority]):
        assert analytics([*base, *printed]) == analytics(base)


@pytest.mark.parametrize(
    ("issuer", "end"),
    [
        ({"period_scheme": "half-year"}, "03/31"),
        ({}, "08/31"),
        ({"fy_end_month": 6}, "08/31"),
    ],
)
def test_only_the_closing_date_of_a_period_counts(issuer: dict[str, Any], end: str) -> None:
    text = (INCOME + BALANCE).replace("09/30/", f"{end}/").replace("September 30", "that date")
    # A June year does close a quarter in December, the other column of the balance sheet.
    printed_then = {8_000_000.0, 6_000_000.0, 2_000_000.0, 1_000_000.0, 750_000.0}
    assert not printed_then & {value for value, _unit in _figures(text, **issuer).values()}


def test_margins_of_two_reports_are_not_compared() -> None:
    def report(document: str, year: int, revenue: float, gross: float) -> list[dict[str, Any]]:
        common = {
            "fiscal_year": year,
            "fiscal_period": "Q3",
            "duration": "3M",
            "period_end": f"{year}-09-30",
            "document_id": document,
            "filed_date": f"{year}-11-12",
            "tier": 2,
            "source_method": "html_interim",
        }
        return [
            _tagged_year("revenue", revenue, "pnl") | common,
            _tagged_year("gross_profit", gross, "pnl") | common,
        ]

    rows = [*report("a", 2025, 300.0, 200.0), *report("b", 2026, 500.0, 300.0)]
    summary = summarize_results(build_financial_statements(rows, periodicity="quarterly"))
    assert summary is not None
    assert not [ln["key"] for ln in summary["lines"] if "prior" in ln]
    assert summary["compared_with"] is None


def test_a_period_comes_from_the_newest_report_only() -> None:
    def printed(report: str, filed: str, metric: str, value: float) -> dict[str, Any]:
        return _tagged_year(metric, value, "pnl") | {
            "fiscal_period": "Q3",
            "duration": "3M",
            "period_end": "2025-09-30",
            "document_id": report,
            "filed_date": filed,
            "tier": 2,
            "source_method": "html_interim",
        }

    rows = [
        printed("old", "2025-11-13", "revenue", 100.0),
        printed("old", "2025-11-13", "operating_income", 60.0),
        printed("new", "2026-11-12", "revenue", 80.0),
    ]
    statements = build_financial_statements(rows, periodicity="quarterly")
    assert [(r["key"], r["values"]["2025-Q3"]["val"]) for r in statements["rows"]] == [
        ("revenue", 80.0)
    ]
    assert not statements["derived_rows"]


def test_reports_are_read_once_and_only_when_they_tie(tmp_path) -> None:
    from filings_library.models import CompanyTarget
    from filings_library.store import FilingsStore

    def run(name: str, annual: list[dict[str, Any]]) -> tuple[int, int]:
        store = FilingsStore(tmp_path / f"{name}.sqlite3")
        company = CompanyTarget(source_key="synth", ticker="SYN", name="Synth", sec_cik=1)
        store.upsert_company(company)
        store.upsert_financial_observations(annual)
        store.conn.execute(
            "INSERT INTO documents (document_id, source_key, adapter, external_id, form_type, "
            "form_family, title, filing_date, period_end, source_url, source_sha256, "
            "source_mime, source_bytes, created_at) VALUES ('q3', 'synth', 'sec_edgar', 'q3', "
            "'6-K', 'results_release', '6-K', '2026-11-12', '2026-09-30', "
            "'https://example.com/q3', 'x', 'text/html', 200000, '')"
        )
        store.conn.execute(
            "INSERT INTO sections (document_id, ordinal, locator, title, markdown) "
            "VALUES ('q3', 0, 'section:document', '', ?)",
            (INCOME + BALANCE,),
        )
        store.conn.commit()
        counts = (
            sync_interim_tables_for_company(company, store),
            sync_interim_tables_for_company(company, store),
        )
        stored = [
            o
            for o in store.list_financial_observations("synth")
            if o["source_method"] == "html_interim"
        ]
        assert len(stored) == counts[0]
        assert not store.list_filing_statement_trees("synth")
        store.close()
        return counts

    first, second = run("good", ANNUAL)
    assert first > 20 and second == 0
    assert run("scaled", [o | {"value": o["value"] * 1000} for o in ANNUAL]) == (0, 0)
    assert run("untagged", [])[0] == 0
