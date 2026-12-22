"""Filings must carry their own title and period, and only real gaps count as overdue."""

from __future__ import annotations

import itertools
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


def _declared(text: str) -> list[tuple[object, object, object]]:
    from filings_library.capital_returns import extract_dividend_declarations

    doc = {
        "source_key": "synth",
        "document_id": "d",
        "form_family": "current_report",
        "form_type": "8-K",
        "filing_date": "2026-12-07",
    }
    rows = extract_dividend_declarations(doc, text, is_us_issuer=True)
    return [(r["amount"], r["record_date"], r["pay_date"]) for r in rows]


def test_the_declared_dividend_wins_over_the_one_it_is_compared_with() -> None:
    dates = (
        "The dividend is payable on March 10, 2027 to shareholders of record on February 12, 2027."
    )
    expected = [(1.99, "2027-02-12", "2027-03-10")]
    for text in (
        "declared a quarterly cash dividend of $1.99 per share on the common stock, an increase "
        "of 15 percent from the prior quarterly dividend of $1.73 per share.",
        "raised the quarterly dividend from $1.73 per share to $1.99 per share.",
        "declared a dividend of $1.99 per share, compared with a dividend of $1.73 per share.",
    ):
        assert _declared(f"The Company {text} {dates}") == expected, text


def test_an_annual_total_or_a_comparison_in_words_does_not_win() -> None:
    dates = "It is payable on January 20, 2027 to shareholders of record on December 31, 2026."
    for text in (
        "The Board declared a dividend unchanged from last quarter at $0.50 per share, or $2.00 "
        "per share on an annual basis.",
        "The company has 2,012 shareholders of record and declared a dividend of $0.50 per share, "
        "or $2.00 per share annually.",
        "The Board declared a dividend of $0.50 per share, payable to Class 1 holders.",
        "The Board increased its dividend from the current level of $0.40 to $0.50 per share.",
        "The dividend rises from $0.40 per share to a new rate of $0.50 per share.",
    ):
        assert _declared(f"{text} {dates}") == [(0.5, "2026-12-31", "2027-01-20")], text


def test_an_earlier_amount_is_never_shown_as_the_new_one() -> None:
    text = "The Board declared a dividend of 50 cents per share, up from $0.40 per share, "
    dates = "payable on January 20, 2027 to shareholders of record on December 31, 2026."
    assert _declared(text + dates) == [(None, "2026-12-31", "2027-01-20")]


def test_a_declared_dividend_is_kept_even_when_its_amount_cannot_be_read() -> None:
    assert _declared(
        "The Board declared a cash dividend of 50 cents per share to shareholders of record on "
        "December 31, 2026."
    ) == [(None, "2026-12-31", None)]
    assert _declared(
        "The Board declared a dividend of $0.50 per share, payable to Class 1 shareholders of "
        "record on December 31, 2026."
    ) == [(0.5, "2026-12-31", None)]


def test_a_count_of_holders_or_a_split_is_not_a_dividend() -> None:
    assert not _declared(
        "Dividends are at the discretion of the Board. There were approximately 2,012 "
        "stockholders of record as of December 31, 2025."
    )
    assert not _declared(
        "After the split, effected as a dividend, each of the stockholders of record at the close "
        "of business on July 1, 2027 will receive additional shares."
    )
    assert not _declared(
        "The Board declared a two-for-one split in the form of a dividend of one additional share "
        "to stockholders of record on December 31, 2026."
    )


@pytest.mark.parametrize(
    "text",
    [
        "declared a quarterly dividend of $0.50 per share, up from $0.40.",
        "declared a quarterly dividend of $0.50 per share, up from $0.40 per share a year ago.",
        "raised its quarterly dividend 25% to $0.50 per share from $0.40 per share.",
        "raised its quarterly cash dividend by 25 percent, from $0.40 to $0.50 per share.",
        "increased the quarterly dividend by $0.10 per share to $0.50 per share.",
        "approved a 25% increase in the quarterly dividend to $0.50 per share. The previous dividend was $0.40 per share.",
        "declared a dividend of $0.50 per share. This compares with $0.40 per share paid in the prior year quarter.",
        "declared a dividend of $0.50 per share versus the $0.40 dividend per share paid last quarter.",
        "declared a dividend of $0.50 per share, or $2.00 annualized.",
        "declared a dividend of $0.50 per share, equivalent to an annualized dividend of $2.00 per share.",
        "declared a dividend of $0.50 per share, representing an annual rate of $2.00 per share.",
        "declared a dividend of $0.50 per share ($2.00 per share on an annualized basis).",
        "declared a dividend of $0.50 per share. On an annual basis, the dividend is now $2.00 per share.",
        "reported net income of $3.10 per share and declared a dividend of $0.50 per share.",
        "reported diluted earnings per share of $3.10. The Board declared a quarterly dividend of $0.50 per share.",
        "returned $1.2 billion to shareholders and declared a dividend of $0.50 per share.",
        "declared a $0.50 per share quarterly dividend, a 25% increase over the prior $0.40 per share dividend.",
        "declared a $0.50 quarterly dividend, a 25% increase over the previous quarter's dividend of $0.40 per share.",
        "maintained its dividend at $0.50 per share, the same as the previous quarter.",
        "declared a cash dividend of $0.50 per share on common stock with a par value of $0.01 per share.",
        "declared a cash dividend of $0.50 per share on its common stock, par value $0.01 per share.",
        "increased the dividend to $0.50 from $0.40 per share.",
        "lowered its dividend to $0.50 per share from $0.80 per share.",
        "declared a dividend of $0.50 per share, bringing total dividends declared for the year to $1.90 per share.",
        "declared a quarterly dividend from retained earnings of $0.50 per share, equivalent to an annual dividend of $2.00 per share.",
        "of Realty Income declared a dividend of $0.50 per share, representing an annual dividend of $6.00 per share.",
        "reported earnings per diluted share (EPS) of $3.10 and declared a dividend of $0.50 per share.",
    ],
)
def test_the_declared_amount_is_found_in_the_usual_phrasings(text: str) -> None:
    dates = (
        "The dividend is payable on March 10, 2027 to shareholders of record on February 12, 2027."
    )
    assert _declared(f"The Board {text} {dates}") == [(0.5, "2027-02-12", "2027-03-10")]


def test_no_combination_of_usual_phrases_yields_another_amount() -> None:
    """Every sentence declares $0.50; the amounts around it must never be taken for it."""
    openings = (
        "The Board declared a {p} dividend {f}of $0.50 per share",
        "The Board declared a {p} cash dividend of $0.50 per share of common stock",
        "The Company raised its {p} dividend to $0.50 per share",
        "The Company will pay a {p} dividend of $0.50 per common share",
        "A {p} dividend of USD 0.50 per share {f}was approved",
        "The Board declared an increased {p} dividend {f}of $0.50 per share",
        "The Company announced a reduced {p} cash dividend of $0.50 per share",
        "The Board approved a higher {p} dividend of $0.50 per share",
        "The Board approved an increase in its {p} dividend to $0.50 per share",
        "The Board approved a raised {p} dividend rate of $0.50 per share",
        "The Company increased its {p} dividend from $0.40 per share to $0.50 per share",
        "The Company increased the {p} dividend from the current level of $0.40 to $0.50 per share",
    )
    funding = ("", "from retained earnings ", "from net investment income ", "out of profit ")
    before = (
        "",
        "Diluted earnings per share were $3.10. ",
        "Net income was $3.10 per share. ",
        "The Company has 2,012 shareholders of record. ",
        "The previous dividend was $0.40 per share. ",
        "The common stock has a par value of $0.01 per share. ",
    )
    after = (
        ".",
        ", up from $0.40 per share a year ago.",
        ", compared with $0.40 per share in the prior quarter.",
        ", an increase of $0.10 per share.",
        ", a $0.10 per share increase.",
        ", a decrease of $0.10 per share.",
        ", raising the quarterly dividend by $0.10 per share.",
        ", an increase of 25% over the prior dividend of $0.40 per share.",
        ", equivalent to an annual dividend of $2.00 per share.",
        ", or $2.00 per share on an annualized basis.",
        " ($2.00 per share annually).",
        ", representing an annualized rate of $2.00 per share.",
        ". This compares with a dividend of $0.40 per share last year.",
    )
    dates = " It is payable on March 10, 2027 to shareholders of record on February 12, 2027."
    wrong = []
    for lead, opening, fund, tail in itertools.product(before, openings, funding, after):
        text = lead + opening.format(p="quarterly", f=fund) + tail + dates
        if _declared(text) != [(0.5, "2027-02-12", "2027-03-10")]:
            wrong.append(text)
    assert not wrong, (len(wrong), wrong[:5])


def test_a_dividend_stated_only_per_year_keeps_its_amount() -> None:
    text = "The Board declared a dividend of $0.50 per share annually, payable on January 20, 2027 "
    assert _declared(text + "to shareholders of record on December 31, 2026.") == [
        (0.5, "2026-12-31", "2027-01-20")
    ]
