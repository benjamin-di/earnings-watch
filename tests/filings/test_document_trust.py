"""Filings must carry their own title and period, and only real gaps count as overdue."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pytest

from filings_library.capital_returns import extract_dividend_declarations
from filings_library.compact import compact_statements, without_duplicate_sections
from filings_library.periods import reconcile_issuer_periods
from filings_library.six_k import read_six_k

COVER = "FORM 6-K\n\nIndicate by check mark\n\nForm 20-F ☒ Form 40-F ☐\n\n"


@pytest.mark.parametrize(
    ("body", "title", "family", "period"),
    [
        (
            "Resolution on Cash Dividend\n\nOn August 7, the board",
            "Resolution on Cash Dividend",
            "",
            "",
        ),
        (
            "QUARTERLY BUSINESS REPORT\n\n(From January 1, 2026 to September 30, 2026)\n\nTHIS IS A",
            "QUARTERLY BUSINESS REPORT",
            "quarterly_report",
            "2026Q3",
        ),
        (
            "SEMI-ANNUAL BUSINESS REPORT\n\n(From January 1, 2026 to June 30, 2026)",
            "SEMI-ANNUAL BUSINESS REPORT",
            "interim_report",
            "2026H1",
        ),
        (
            "Preliminary Results of Operations\n\nThe preliminary results of Example Inc. may differ.\n"
            "\n| Classification | | Current Period (Third quarter (1) of 2026) |",
            "Preliminary Results of Operations",
            "results_release",
            "2026Q3",
        ),
        (
            "Exhibits\n\n99.1 “Example reports 11.7 billion net sales”, press release",
            "Example reports 11.7 billion net sales",
            "",
            "",
        ),
        ("Field: Page; Sequence: 1\n\nField: /Page\n\nSIGNATURES\n\nPursuant to the", "", "", ""),
    ],
)
def test_six_k_is_described_by_its_own_text(
    body: str, title: str, family: str, period: str
) -> None:
    found = read_six_k(COVER + body)
    assert (found.title, found.form_family, found.fiscal_period) == (title, family, period)


def _dividends(text: str) -> list[dict[str, Any]]:
    doc = {"form_family": "current_report", "source_key": "synth", "filing_date": "2026-12-14"}
    return extract_dividend_declarations(doc, text, is_us_issuer=True)


def test_common_dividend_is_not_mixed_with_the_preferred_one() -> None:
    (row,) = _dividends(
        "Example announced that its Board declared a cash dividend of $1,625 per share of our "
        "outstanding Mandatory Convertible Preferred Stock and $0.50 per share of our outstanding "
        "common stock. The Mandatory Convertible Preferred Stock dividend is payable on January 15, "
        "2027 to stockholders of record as of the close of business on January 1, 2027 and the "
        "common stock dividend is payable on January 25, 2027 to stockholders of record as of the "
        "close of business on January 8, 2027."
    )
    assert (row["kind"], row["amount"], row["currency"]) == ("regular", 0.5, "USD")
    assert (row["record_date"], row["pay_date"]) == ("2027-01-08", "2027-01-25")


def test_preferred_only_dividend_is_ignored_and_real_stock_dividend_kept() -> None:
    assert (
        _dividends(
            "The Board declared a dividend of $12 per share on our Preferred Stock payable on "
            "January 15, 2027 to stockholders of record on January 1, 2027."
        )
        == []
    )
    (row,) = _dividends(
        "The Board declared a stock dividend of one share payable on January 15, 2027 to "
        "stockholders of record on January 1, 2027."
    )
    assert row["kind"] == "stock"


def _doc(family: str, period: str, filed: str) -> dict[str, str]:
    return {"form_family": family, "fiscal_period": period, "filing_date": filed}


TODAY = date(2026, 12, 22)


def test_a_quarterly_data_supplement_counts_as_published_results() -> None:
    docs = [_doc("databook", f"2026Q{q}", f"2026-{q * 3 + 1:02d}-28") for q in (1, 2, 3)]
    report = reconcile_issuer_periods(docs, today=TODAY)
    missing = {gap["fiscal_period"] for gap in report["overdue_missing"]}
    assert not missing & {"2026Q1", "2026Q2", "2026Q3"}
    assert "2025FY" in missing  # The annual report itself is still expected.


def test_periods_before_a_listing_are_not_overdue() -> None:
    listing = [_doc("offering", "", "2026-07-10"), _doc("current_report", "", "2026-08-01")]
    report = reconcile_issuer_periods(listing, today=TODAY)
    assert [gap["fiscal_period"] for gap in report["overdue_missing"]] == ["2026Q3"]
    # A follow-on offering by a company that already reports changes nothing.
    seasoned = [_doc("annual_report", "2023FY", "2024-03-01"), *listing]
    assert reconcile_issuer_periods(seasoned, today=TODAY)["overdue_count"] > 1


def test_compact_statements_keep_every_value_and_every_doubt() -> None:
    cell = {"val": 5.0, "unit": "EUR", "document_id": "d", "locator": "p", "basis": "reported"}
    rows = [
        {"key": "revenue", "label": "Revenue", "section": "pnl", "unit": "EUR", "concept": "x"}
        | {"values": {"FY2025": {**cell, "verification_status": "verified"}}},
        {"key": "rwa", "label": "RWA", "section": "capital", "unit": "EUR", "concept": "y"}
        | {"values": {"FY2025": {**cell, "verification_status": "unverified"}}},
    ]
    full = {
        "rows": rows,
        "statements": {"pnl": rows[:1], "capital": rows[1:]},
        "periods": ["FY2025"],
    }
    full |= {"checks": [{"status": "pass", "message": "a"}, {"status": "warn", "message": "b"}]}
    slim = compact_statements(full)
    assert [r["values"]["FY2025"] for r in slim["rows"]] == [
        {"val": 5.0},
        {"val": 5.0, "verification_status": "unverified"},
    ]
    assert slim["warnings"] == ["b"]
    assert len(json.dumps(slim["rows"])) < len(json.dumps(rows)) * 0.6
    assert without_duplicate_sections(full).keys() == full.keys() - {"statements"}


def test_a_dividend_inside_a_periodic_six_k_is_still_read() -> None:
    doc = {"form_family": "quarterly_report", "form_type": "6-K", "source_key": "synth"}
    text = (
        "The Board declared a cash dividend of $0.50 per share payable on January 15, 2027 to "
        "stockholders of record on January 1, 2027."
    )
    assert [r["amount"] for r in extract_dividend_declarations(doc, text)] == [0.5]
    assert extract_dividend_declarations({**doc, "form_type": "10-Q"}, text) == []
