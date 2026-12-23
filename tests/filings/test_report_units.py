"""Tables of a report are in the units of the issuer's own tagged totals, or are not used."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from filings_library.cas import ContentAddressedStore
from filings_library.html_statements import sync_html_statement_trees_for_company
from filings_library.models import (
    CompanyTarget,
    DocumentRecord,
    ExtractedSection,
    FormFamily,
    SourceAdapter,
)
from filings_library.service import FilingsService, StaticScopeResolver
from filings_library.store import FilingsStore

SHEET = """
Consolidated Statement of Financial Position
as at 31 December 2025
{unit}

|  | 31 December 2025 | 31 December 2024 |
| --- | --- | --- |
| Assets |  |  |
| Cash and balances at central banks | 30,000 | 29,000 |
| Loans and advances to customers | 117,164 | 111,332 |
| Intangible assets and goodwill | 987 | 934 |
| Total assets | 148,151 | 141,266 |
| Liabilities |  |  |
| Deposits from customers | 133,460 | 125,839 |
| Total liabilities | 133,460 | 125,839 |
| Equity |  |  |
| Total shareholders' equity | 13,388 | 14,197 |
| Other equity interests | 1,303 | 1,230 |
| Total equity | 14,691 | 15,427 |
| Total liabilities and equity | 148,151 | 141,266 |
"""
COMPANY = CompanyTarget(source_key="bank", ticker="BNK", name="Example Bank")


def _tagged(metric: str, value: float, end: str = "2025-12-31") -> dict[str, Any]:
    return {
        "source_key": "bank",
        "statement": "bs",
        "metric_key": metric,
        "label": metric,
        "fiscal_year": int(end[:4]),
        "fiscal_period": "FY",
        "period_end": end,
        "duration": "instant",
        "basis": "reported",
        "value": value,
        "currency": "EUR",
        "tier": 1,
        "source_method": "esef_json",
        "verification_status": "verified",
    }


def _read(
    tmp_path: Path,
    *,
    unit: str = "",
    form: str = "ESEF-AR",
    total: float | None = 148151e6,
    after: str = "",
):
    store = FilingsStore(tmp_path / "f.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    store.upsert_company(COMPANY)
    if total is not None:
        store.upsert_financial_observations(
            [
                _tagged("total_assets", total),
                _tagged("loans_and_advances", total * 0.8),
                _tagged("customer_deposits", total * 0.9),
            ]
        )
    store.upsert_document(
        DocumentRecord(
            document_id="r",
            source_key="bank",
            adapter=SourceAdapter.ESEF_XBRL,
            external_id="r",
            form_type=form,
            form_family=FormFamily.ANNUAL_REPORT,
            title="Annual Report",
            filing_date="2026-03-18",
            period_end="2025-12-31",
            language="en",
            source_url="https://filings.xbrl.org/r.xhtml",
            source_sha256="a" * 64,
            source_mime="application/xhtml+xml",
            source_bytes=200_000,
            converter_id="html",
            converter_version="1",
            markdown_sha256="b" * 64,
        )
    )
    store.replace_sections(
        "r",
        [
            ExtractedSection(
                locator="section:document",
                title="",
                ordinal=0,
                markdown=SHEET.format(unit=unit) + after,
            )
        ],
    )
    sync_html_statement_trees_for_company(COMPANY, store, cas)
    row = store.get_filing_statement_tree("r")
    tree = json.loads(cas.get_bytes(row["tree_sha256"])) if row else None
    line = FilingsService(store, cas, StaticScopeResolver({})).bank_line_sync("bank")
    store.close()
    return tree, line["inputs"] if line else {}


@pytest.mark.parametrize("unit", ["", "(In millions)"])
def test_a_report_that_names_its_unit_elsewhere_is_scaled_by_its_tags(tmp_path, unit) -> None:
    tree, inputs = _read(tmp_path, unit=unit)
    assert tree is not None
    rows = {row["label"]: row for row in tree["statements"]["bs"]["rows"]}
    assert [v["val"] for v in rows["Total assets"]["values"]] == [148151e6, 141266e6]
    assert inputs["intangibles"] == 987e6
    assert inputs["tangible_book_value"] == pytest.approx(12_401e6, abs=20e6)


RESULT = """
Consolidated Statements of Operations
for the year ended 31 December 2025
{unit}

|  | 2025 | 2024 |
| --- | --- | --- |
| Net interest income | 4,000 | 3,900 |
| Net fee income | 2,000 | 1,800 |
| Total income | 6,000 | 5,700 |
| Operating expenses | (2,000) | (1,900) |
| Profit before tax | 4,000 | 3,800 |
| Income tax | (1,000) | (900) |
| Net profit | 3,000 | 2,900 |
"""


@pytest.mark.parametrize("unit", ["", "(In millions)"])
def test_a_statement_with_its_own_unit_is_scaled_once(tmp_path, unit) -> None:
    tree, _ = _read(tmp_path, after=RESULT.format(unit=unit))
    assert tree is not None
    rows = {row["label"]: row for row in tree["statements"]["pnl"]["rows"]}
    assert rows["Total income"]["values"][0]["val"] == 6000e6


@pytest.mark.parametrize("total", [None, 90000e6])
def test_a_tagged_report_that_cannot_be_confirmed_is_not_used(tmp_path, total) -> None:
    tree, inputs = _read(tmp_path, total=total)
    assert tree is None
    assert not inputs.get("tangible_book_value")


def test_an_offering_without_tags_is_read_as_before(tmp_path) -> None:
    tree, _ = _read(tmp_path, unit="(In millions)", form="F-1", total=None)
    assert tree is not None


def test_equity_in_other_units_never_reaches_a_valuation(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "filings_library.html_statements._in_tagged_units", lambda tree, tagged, must_agree: tree
    )
    tree, inputs = _read(tmp_path)
    assert tree is not None, "the reader let it through"
    assert not inputs.get("tangible_book_value")
