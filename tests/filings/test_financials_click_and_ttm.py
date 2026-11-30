"""Regression tests for financial statement figure click-through provenance and 10-Q TTM guard."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from filings_library.cas import ContentAddressedStore
from filings_library.financials import build_financial_statements, select_winning_observations
from filings_library.models import (
    ArtifactKind,
    CompanyTarget,
    DocumentRecord,
    FormFamily,
    SourceAdapter,
)
from filings_library.service import FilingsService, StaticScopeResolver
from filings_library.store import FilingsStore
from filings_library.xbrl import extract_sec_observations


def _sample_sec_companyfacts_with_ttm() -> dict:
    return {
        "cik": 1018724,
        "entityName": "Synthetic Retail Corp",
        "facts": {
            "us-gaap": {
                "RevenueFromContractWithCustomerExcludingAssessedTax": {
                    "units": {
                        "USD": [
                            {
                                "start": "2026-07-01",
                                "end": "2026-09-30",
                                "val": 201_944_000_000,
                                "accn": "0001018724-26-000040",
                                "fy": 2026,
                                "fp": "Q3",
                                "form": "10-Q",
                                "filed": "2026-10-30",
                            },
                            {
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "val": 700_000_000_000,
                                "accn": "0001018724-26-000004",
                                "fy": 2025,
                                "fp": "FY",
                                "form": "10-K",
                                "filed": "2026-02-06",
                            },
                        ]
                    }
                },
                "NetIncomeLoss": {
                    "units": {
                        "USD": [
                            # Trailing-12-month (TTM) disclosure inside a Q3 10-Q
                            {
                                "start": "2025-10-01",
                                "end": "2026-09-30",
                                "val": 134_779_000_000,
                                "accn": "0001018724-26-000040",
                                "fy": 2026,
                                "fp": "Q3",
                                "form": "10-Q",
                                "filed": "2026-10-30",
                            },
                            # 9M YTD in Q3 10-Q
                            {
                                "start": "2026-01-01",
                                "end": "2026-09-30",
                                "val": 113_587_000_000,
                                "accn": "0001018724-26-000040",
                                "fy": 2026,
                                "fp": "Q3",
                                "form": "10-Q",
                                "filed": "2026-10-30",
                            },
                            # Standalone Q3 3M in Q3 10-Q
                            {
                                "start": "2026-07-01",
                                "end": "2026-09-30",
                                "val": 20_685_000_000,
                                "accn": "0001018724-26-000040",
                                "fy": 2026,
                                "fp": "Q3",
                                "form": "10-Q",
                                "filed": "2026-10-30",
                            },
                            # True FY2025 10-K
                            {
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "val": 77_670_000_000,
                                "accn": "0001018724-26-000004",
                                "fy": 2025,
                                "fp": "FY",
                                "form": "10-K",
                                "filed": "2026-02-06",
                            },
                        ]
                    }
                },
            }
        },
    }


def test_select_winning_observations_prefers_non_empty_document_id_on_tie() -> None:
    """An observation linked to a source document must beat an otherwise identical unlinked row."""
    base = {
        "source_key": "synth-co",
        "statement": "pnl",
        "metric_key": "revenue",
        "label": "Revenue",
        "fiscal_year": 2026,
        "fiscal_period": "Q3",
        "period_end": "2026-09-30",
        "duration": "3M",
        "basis": "reported",
        "value": 201_944_000_000.0,
        "currency": "USD",
        "scale": 1,
        "decimals": None,
        "locator": "",
        "tier": 1,
        "source_method": "sec_xbrl",
        "concept": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
        "verification_status": "verified",
        "filed_date": "2026-10-30",
    }
    unlinked = {**base, "document_id": ""}
    linked = {**base, "document_id": "doc-10q-2026q3"}

    winners = select_winning_observations([unlinked, linked])
    key = ("pnl", "revenue", 2026, "Q3", "3M", "reported")
    assert winners[key]["document_id"] == "doc-10q-2026q3"


def test_10q_ttm_12m_flow_does_not_pollute_fy_or_fabricate_q4() -> None:
    """A trailing-12-month (12M) NetIncomeLoss in a Q3 10-Q must not become FY2026 or derive 2026-Q4."""
    obs = extract_sec_observations(
        _sample_sec_companyfacts_with_ttm(),
        source_key="synth-retail",
        fy_end_month=12,
        period_scheme="calendar-q",
        doc_id_by_accn={"0001018724-26-000040": "doc-q3", "0001018724-26-000004": "doc-fy25"},
    )
    quarterly = build_financial_statements(obs, periodicity="quarterly")
    annual = build_financial_statements(obs, periodicity="annual")

    assert "2026-Q4" not in quarterly["periods"]
    assert quarterly["periods"] == ["2026-Q3"]
    assert "FY2026" not in annual["periods"]
    assert annual["periods"] == ["FY2025"]


def test_service_statements_resolves_document_id_over_unlinked_stored_sec_and_esef_rows(
    tmp_path: Path,
) -> None:
    """Service statements() must return clickable document_ids even when DB rows have blank document_id."""
    store = FilingsStore(tmp_path / "filings.sqlite")
    cas = ContentAddressedStore(tmp_path / "cas")

    # 1. SEC issuer with cached companyfacts + stored unlinked SEC observations + ingested 10-Q/10-K
    store.upsert_company(
        CompanyTarget(
            source_key="synth-retail",
            ticker="SRTL",
            name="Synthetic Retail",
            sec_cik=1018724,
            fy_end_month=12,
        )
    )
    facts_json = _sample_sec_companyfacts_with_ttm()
    facts_bytes = json.dumps(facts_json).encode("utf-8")
    facts_sha = cas.put_bytes(facts_bytes)
    store.put_artifact(
        source_sha256=facts_sha,
        kind=ArtifactKind.FACTS_JSON,
        converter_id="sec-companyfacts",
        converter_version="1.0.0",
        artifact_sha256=facts_sha,
        byte_size=len(facts_bytes),
    )
    store.upsert_company_facts("synth-retail", 1018724, facts_sha)
    # Simulate legacy unlinked worker persistence (document_id="")
    unlinked_sec = extract_sec_observations(facts_json, source_key="synth-retail")
    store.upsert_financial_observations(unlinked_sec)

    q3_doc = DocumentRecord(
        document_id="doc-10q-2026q3",
        source_key="synth-retail",
        adapter=SourceAdapter.SEC_EDGAR,
        external_id="0001018724-26-000040:srtl-20260930.htm",
        form_type="10-Q",
        form_family=FormFamily.QUARTERLY_REPORT,
        title="10-Q (2026-09-30)",
        filing_date="2026-10-30",
        period_end="2026-09-30",
        language="en",
        source_url="https://www.sec.gov/Archives/edgar/data/1018724/000101872426000040/srtl-20260930.htm",
        source_sha256=facts_sha,
        source_mime="text/html",
        source_bytes=len(facts_bytes),
        refetchable=True,
    )
    store.upsert_document(q3_doc)

    # 2. ESEF issuer with stored unlinked ESEF observation + ingested annual report
    store.upsert_company(
        CompanyTarget(
            source_key="synth-eu",
            ticker="SEU",
            name="Synthetic EU Bank",
            lei="549300SYNTH000000000",
            fy_end_month=12,
        )
    )
    store.upsert_financial_observations(
        [
            {
                "source_key": "synth-eu",
                "statement": "pnl",
                "metric_key": "net_income",
                "label": "Net Profit",
                "fiscal_year": 2024,
                "fiscal_period": "FY",
                "period_end": "2024-12-31",
                "duration": "12M",
                "basis": "reported",
                "value": 9_774_000_000.0,
                "currency": "EUR",
                "scale": 1,
                "decimals": -6,
                "document_id": "",
                "locator": "esef:549300SYNTH000000000-2024-12-31-ESEF-IT-0",
                "tier": 1,
                "source_method": "esef_json",
                "concept": "ifrs-full:ProfitLoss",
                "verification_status": "verified",
                "filed_date": "2025-03-10",
            }
        ]
    )
    ar_doc = DocumentRecord(
        document_id="doc-eu-ar-2024",
        source_key="synth-eu",
        adapter=SourceAdapter.ESEF_XBRL,
        external_id="549300SYNTH000000000-2024-12-31-ESEF-IT-0",
        form_type="ESEF",
        form_family=FormFamily.ANNUAL_REPORT,
        title="2024 Annual Report",
        filing_date="2025-03-10",
        period_end="2024-12-31",
        language="en",
        source_url="https://filings.xbrl.org/549300SYNTH000000000/2024-12-31/report.html",
        source_sha256=facts_sha,
        source_mime="text/html",
        source_bytes=len(facts_bytes),
        refetchable=True,
    )
    store.upsert_document(ar_doc)

    service = FilingsService(
        store, cas, StaticScopeResolver({"alice": {"synth-retail", "synth-eu"}})
    )
    sec_res = asyncio.run(service.statements("alice", "synth-retail", periodicity="quarterly"))
    rev_row = next(r for r in sec_res["rows"] if r["key"] == "revenue")
    assert rev_row["values"]["2026-Q3"]["document_id"] == "doc-10q-2026q3"

    esef_res = asyncio.run(service.statements("alice", "synth-eu", periodicity="annual"))
    ni_row = next(r for r in esef_res["rows"] if r["key"] == "net_income")
    assert ni_row["values"]["FY2024"]["document_id"] == "doc-eu-ar-2024"
