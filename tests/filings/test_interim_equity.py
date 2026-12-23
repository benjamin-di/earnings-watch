"""Synthetic unit tests for consolidated interim balance-sheet equity evidence."""

from __future__ import annotations

import pytest

from filings_library.interim_tables import (
    interim_equity_evidence,
    interim_observations,
    read_interim_statements,
)

BS_TITLE = (
    "Unaudited Interim Condensed Consolidated Statements of Financial Position "
    "As of September 30, 2026 and December 31, 2025"
)
BS_CAPTION = "(In thousands of U.S. Dollars)"
BS_HEAD = """|  | Note | 09/30/2026 | 12/31/2025 |
| --- | --- | --- | --- |"""

TWO_PAGE_BS = f"""
{BS_TITLE}
{BS_CAPTION}
{BS_HEAD}
| Assets |  |  |  |
| Cash and cash equivalents | 5 | 4,000 | 3,500 |
| Loans to customers | 6 | 14,500 | 12,100 |
| Intangible assets | 9 | 750 | 600 |
| Goodwill | 9 | 350 | 350 |
| Total assets |  | 19,600 | 16,550 |
Field: Page; Sequence: 4
{BS_TITLE}
{BS_CAPTION}
{BS_HEAD}
| Liabilities |  |  |  |
| Deposits | 12 | 15,600 | 13,250 |
| Total liabilities |  | 15,600 | 13,250 |
| Equity |  |  |  |
| Share capital | 15 | 500 | 500 |
| Retained earnings | 15 | 3,420 | 2,710 |
| Equity attributable to shareholders of the parent company |  | 3,920 | 3,210 |
| Equity attributable to non-controlling interests |  | 80 | 90 |
| Total equity |  | 4,000 | 3,300 |
| Total liabilities and equity |  | 19,600 | 16,550 |
"""


def test_complete_two_page_consolidated_balance_sheet() -> None:
    records = interim_equity_evidence(TWO_PAGE_BS)
    assert len(records) == 2
    current, comparative = records

    assert current == {
        "kind": "interim",
        "period_end": "2026-09-30",
        "currency": "USD",
        "scale": 1000.0,
        "total_equity": 4_000_000.0,
        "nci": 80_000.0,
        "at1_equity": None,
        "book_value": 3_920_000.0,
        "goodwill": 350_000.0,
        "intangibles": 1_100_000.0,
        "tangible_book_value": 2_820_000.0,
        "locator": "section:document",
    }
    assert comparative == {
        "kind": "interim",
        "period_end": "2025-12-31",
        "currency": "USD",
        "scale": 1000.0,
        "total_equity": 3_300_000.0,
        "nci": 90_000.0,
        "at1_equity": None,
        "book_value": 3_210_000.0,
        "goodwill": 350_000.0,
        "intangibles": 950_000.0,
        "tangible_book_value": 2_260_000.0,
        "locator": "section:document",
    }


def test_single_table_millions_with_at1_and_nil_nci() -> None:
    # Case A: AT1 / Other equity instruments included inside parent shareholders' equity.
    inside_at1 = """
Interim Consolidated Balance Sheet as of 30 September 2026 and 31 December 2025
(EUR millions)
|  | 30 September 2026 | 31 December 2025 |
| --- | --- | --- |
| Cash and balances | 10,000 | 9,000 |
| Goodwill | 200 | 200 |
| Other intangible assets | 300 | 250 |
| Total assets | 10,500 | 9,450 |
| Total liabilities | 8,500 | 7,650 |
| Other equity instruments | 400 | 400 |
| Equity attributable to owners of the parent | 2,000 | 1,800 |
| Non-controlling interests | — | — |
| Total equity | 2,000 | 1,800 |
| Total liabilities and equity | 10,500 | 9,450 |
"""
    records = interim_equity_evidence(inside_at1)
    assert len(records) == 2
    assert records[0]["currency"] == "EUR"
    assert records[0]["scale"] == 1_000_000.0
    assert records[0]["total_equity"] == 2_000_000_000.0
    assert records[0]["nci"] == 0.0
    assert records[0]["at1_equity"] == 400_000_000.0
    assert records[0]["book_value"] == 1_600_000_000.0
    assert records[0]["goodwill"] == 200_000_000.0
    assert records[0]["intangibles"] == 500_000_000.0
    assert records[0]["tangible_book_value"] == 1_100_000_000.0

    # Case B: AT1 presented as a separate line between ordinary parent equity and NCI.
    outside_at1 = inside_at1.replace(
        "| Equity attributable to owners of the parent | 2,000 | 1,800 |",
        "| Equity attributable to owners of the parent | 1,600 | 1,400 |",
    )
    records_b = interim_equity_evidence(outside_at1)
    assert len(records_b) == 2
    assert records_b[0]["at1_equity"] == 400_000_000.0
    assert records_b[0]["book_value"] == 1_600_000_000.0
    assert records_b[0]["tangible_book_value"] == 1_100_000_000.0


def test_html_interim_isolation_preserved() -> None:
    statements = read_interim_statements(TWO_PAGE_BS)
    assert "bs" in statements
    obs = interim_observations(
        statements,
        source_key="synth",
        document_id="doc1",
        filed_date="2026-11-12",
        fy_end_month=12,
        period_scheme="calendar-q",
    )
    metric_keys = {row["metric_key"] for row in obs}
    assert metric_keys <= {"cash", "total_assets", "total_liabilities", "stockholders_equity"}
    assert "goodwill" not in metric_keys
    assert "intangibles" not in metric_keys


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # Missing group/consolidated scope.
        ("Consolidated Statements", "Statements"),
        # Parent-only / standalone / bank-only / subgroup / pro-forma / non-GAAP scopes.
        (BS_TITLE, f"Parent Company Only {BS_TITLE}"),
        (BS_TITLE, BS_TITLE.replace("Consolidated", "Standalone Consolidated")),
        (BS_TITLE, BS_TITLE.replace("Consolidated", "Bank-Only Consolidated")),
        (BS_TITLE, BS_TITLE.replace("Consolidated", "Subgroup Consolidated")),
        (BS_CAPTION, f"{BS_CAPTION} - Pro forma"),
        (BS_CAPTION, f"{BS_CAPTION} - Adjusted non-IFRS"),
        (BS_TITLE, f"Supplementary {BS_TITLE}"),
    ],
)
def test_wrong_scope_rejected(old: str, new: str) -> None:
    assert old in TWO_PAGE_BS
    assert interim_equity_evidence(TWO_PAGE_BS.replace(old, new)) == []


@pytest.mark.parametrize(
    "mutated",
    [
        # Missing goodwill.
        TWO_PAGE_BS.replace("| Goodwill | 9 | 350 | 350 |\n", ""),
        # Missing other intangibles.
        TWO_PAGE_BS.replace("| Intangible assets | 9 | 750 | 600 |\n", ""),
        # Combined goodwill and intangibles without distinct lines.
        TWO_PAGE_BS.replace(
            "| Intangible assets | 9 | 750 | 600 |\n| Goodwill | 9 | 350 | 350 |",
            "| Goodwill and intangible assets | 9 | 1,100 | 950 |",
        ),
        # Missing total equity.
        TWO_PAGE_BS.replace("| Total equity |  | 4,000 | 3,300 |\n", ""),
        # Missing both parent equity and NCI breakdown.
        TWO_PAGE_BS.replace(
            "| Equity attributable to shareholders of the parent company |  | 3,920 | 3,210 |\n"
            "| Equity attributable to non-controlling interests |  | 80 | 90 |\n",
            "",
        ),
        # Blank current-period goodwill (must never carry forward comparative).
        TWO_PAGE_BS.replace("| Goodwill | 9 | 350 | 350 |", "| Goodwill | 9 |  | 350 |"),
        # Single-column balance sheet (no comparative column).
        TWO_PAGE_BS.replace(" 12/31/2025 |", " |"),
    ],
)
def test_missing_fields_rejected(mutated: str) -> None:
    assert interim_equity_evidence(mutated) == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # Ambiguous currency.
        (BS_CAPTION, "(In thousands of U.S. Dollars or EUR)"),
        # Missing currency.
        (BS_CAPTION, "(In thousands)"),
        # Foreign currency symbol in body cells.
        ("| 4,000 | 3,500 |", "| €4,000 | €3,500 |"),
        # Ambiguous unit.
        (BS_CAPTION, "(In thousands and millions of U.S. Dollars)"),
        # Missing unit (only shares qualified).
        (BS_CAPTION, "(In U.S. Dollars, except shares in thousands)"),
        # Unsupported unit.
        (BS_CAPTION, "(In billions of U.S. Dollars)"),
        # Non-month-end date.
        ("09/30/2026", "09/15/2026"),
        # Year-only undated column.
        ("09/30/2026", "2026"),
    ],
)
def test_header_date_unit_currency_guards(old: str, new: str) -> None:
    assert old in TWO_PAGE_BS
    assert interim_equity_evidence(TWO_PAGE_BS.replace(old, new)) == []


@pytest.mark.parametrize(
    "mutated",
    [
        # Assets != Liabilities + Equity (5% discrepancy).
        TWO_PAGE_BS.replace(
            "| Total liabilities |  | 15,600 | 13,250 |",
            "| Total liabilities |  | 16,600 | 13,250 |",
        ),
        # Total liabilities and equity != Total assets.
        TWO_PAGE_BS.replace(
            "| Total liabilities and equity |  | 19,600 | 16,550 |",
            "| Total liabilities and equity |  | 20,100 | 16,550 |",
        ),
        # Parent equity + NCI != Total equity (5% discrepancy).
        TWO_PAGE_BS.replace(
            "| Equity attributable to shareholders of the parent company |  | 3,920 | 3,210 |",
            "| Equity attributable to shareholders of the parent company |  | 3,720 | 3,210 |",
        ),
        # Duplicate conflicting Total equity row.
        TWO_PAGE_BS.replace(
            "| Total equity |  | 4,000 | 3,300 |",
            "| Total equity |  | 4,000 | 3,300 |\n| Total equity |  | 4,200 | 3,300 |",
        ),
        # Duplicate conflicting Goodwill row.
        TWO_PAGE_BS.replace(
            "| Goodwill | 9 | 350 | 350 |",
            "| Goodwill | 9 | 350 | 350 |\n| Goodwill | 9 | 450 | 350 |",
        ),
        # Combined goodwill+intangibles alongside distinct goodwill (double-count ambiguity).
        TWO_PAGE_BS.replace(
            "| Goodwill | 9 | 350 | 350 |",
            "| Goodwill | 9 | 350 | 350 |\n| Goodwill and intangible assets | 9 | 1,100 | 950 |",
        ),
        # Two conflicting consolidated balance sheets in the same document.
        TWO_PAGE_BS
        + "\n"
        + TWO_PAGE_BS.replace("19,600", "20,600")
        .replace("4,000", "5,000")
        .replace("3,920", "4,920"),
        # Conflicting incomplete consolidated summary table in the same document.
        TWO_PAGE_BS
        + f"\n{BS_TITLE}\n{BS_CAPTION}\n{BS_HEAD}\n"
        + "| Total assets |  | 20,600 | 16,550 |\n"
        + "| Total liabilities |  | 15,600 | 13,250 |\n"
        + "| Total equity |  | 5,000 | 3,300 |\n",
    ],
)
def test_arithmetic_identity_and_conflict_rejection(mutated: str) -> None:
    assert interim_equity_evidence(mutated) == []


def test_parent_only_table_alongside_consolidated_does_not_corrupt() -> None:
    parent_only = (
        TWO_PAGE_BS.replace(BS_TITLE, f"Parent Company Only {BS_TITLE}")
        .replace("19,600", "9,600")
        .replace("15,600", "7,600")
        .replace("4,000", "2,000")
        .replace("3,920", "1,920")
    )
    records = interim_equity_evidence(TWO_PAGE_BS + "\n" + parent_only)
    assert len(records) == 2
    assert records[0]["book_value"] == 3_920_000.0
    assert records[0]["tangible_book_value"] == 2_820_000.0
