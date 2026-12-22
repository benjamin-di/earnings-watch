"""Fail-first regression tests for SEC XBRL *_htm.xml gap-fill and statement unit selection."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest

from filings_library.adapters.sec_edgar import query_facts
from filings_library.cas import ContentAddressedStore
from filings_library.models import CompanyTarget, DocumentRecord, FormFamily, SourceAdapter
from filings_library.store import FilingsStore
from filings_library.targets_client import LibraryTargetsClient
from filings_library.worker import ExtractorClient, SyncConfig, sync_once
from filings_library.xbrl import build_xbrl_statements

SEC_UA = "EarningsWatchTest/1.0 (test@example.com)"


def _public_test_resolver(_host: str, _port: int = 443) -> list[str]:
    return ["93.184.216.34"]


def _sample_20f_xml(
    *,
    cik: str = "0001691493",
    fy: str = "2025",
    revenue_tag: str = "Revenue",
    revenue_val: str = "15774741000",
    profit_val: str = "2871672000",
    eps_val: str = "0.5846",
    currency: str = "USD",
    amendment_desc: str | None = None,
    include_facts: bool = True,
) -> bytes:
    amend_xml = (
        f'<dei:AmendmentDescription contextRef="From{fy}-01-01to{fy}-12-31">'
        f"{amendment_desc}</dei:AmendmentDescription>"
        if amendment_desc
        else ""
    )
    facts_xml = ""
    if include_facts:
        facts_xml = f"""
    <!-- Non-dimensional consolidated facts (including intentional duplicates with different decimals) -->
    <ifrs-full:{revenue_tag} contextRef="From{fy}-01-01to{fy}-12-31" unitRef="{currency}" decimals="-6">15775000000</ifrs-full:{revenue_tag}>
    <ifrs-full:{revenue_tag} contextRef="From{fy}-01-01to{fy}-12-31" unitRef="{currency}" decimals="-3">{revenue_val}</ifrs-full:{revenue_tag}>
    <!-- Dimensional breakdown that MUST be ignored -->
    <ifrs-full:{revenue_tag} contextRef="From{fy}-01-01to{fy}-12-31_SegmentBrazil" unitRef="{currency}" decimals="-3">11038313000</ifrs-full:{revenue_tag}>
    <!-- Nil fact that MUST be ignored -->
    <ifrs-full:GrossProfit contextRef="From{fy}-01-01to{fy}-12-31" unitRef="{currency}" xsi:nil="true"/>
    <ifrs-full:ProfitLoss contextRef="From{fy}-01-01to{fy}-12-31" unitRef="{currency}" decimals="-3">{profit_val}</ifrs-full:ProfitLoss>
    <ifrs-full:ProfitLoss contextRef="From{fy}-01-01to{fy}-12-31" unitRef="{currency}" decimals="-3">{profit_val}</ifrs-full:ProfitLoss>
    <ifrs-full:DilutedEarningsLossPerShare contextRef="From{fy}-01-01to{fy}-12-31" unitRef="USDPerShare" decimals="4">{eps_val}</ifrs-full:DilutedEarningsLossPerShare>
    <ifrs-full:Assets contextRef="AsOf{fy}-12-31" unitRef="{currency}" decimals="-3">74893877000</ifrs-full:Assets>
    <!-- Single-day context where start == end (SEC omits start) -->
    <ifrs-full:Equity contextRef="SingleDay{fy}" unitRef="{currency}" decimals="-3">11321562000</ifrs-full:Equity>
"""
    return f"""<?xml version="1.0" encoding="utf-8"?>
<xbrl
  xmlns="http://www.xbrl.org/2003/instance"
  xmlns:dei="http://xbrl.sec.gov/dei/2024"
  xmlns:ifrs-full="https://xbrl.ifrs.org/taxonomy/2024-03-27/ifrs-full"
  xmlns:iso4217="http://www.xbrl.org/2003/iso4217"
  xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
  xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <context id="From{fy}-01-01to{fy}-12-31">
    <entity><identifier scheme="http://www.sec.gov/CIK">{cik}</identifier></entity>
    <period><startDate>{fy}-01-01</startDate><endDate>{fy}-12-31</endDate></period>
  </context>
  <context id="From{fy}-01-01to{fy}-12-31_SegmentBrazil">
    <entity>
      <identifier scheme="http://www.sec.gov/CIK">{cik}</identifier>
      <segment><xbrldi:explicitMember dimension="ifrs-full:SegmentsAxis">custom:BrazilMember</xbrldi:explicitMember></segment>
    </entity>
    <period><startDate>{fy}-01-01</startDate><endDate>{fy}-12-31</endDate></period>
  </context>
  <context id="AsOf{fy}-12-31">
    <entity><identifier scheme="http://www.sec.gov/CIK">{cik}</identifier></entity>
    <period><instant>{fy}-12-31</instant></period>
  </context>
  <context id="SingleDay{fy}">
    <entity><identifier scheme="http://www.sec.gov/CIK">{cik}</identifier></entity>
    <period><startDate>{fy}-12-31</startDate><endDate>{fy}-12-31</endDate></period>
  </context>
  <unit id="{currency}"><measure>iso4217:{currency}</measure></unit>
  <unit id="USDPerShare">
    <divide>
      <unitNumerator><measure>iso4217:{currency}</measure></unitNumerator>
      <unitDenominator><measure>shares</measure></unitDenominator>
    </divide>
  </unit>
  <dei:EntityCentralIndexKey contextRef="From{fy}-01-01to{fy}-12-31">{cik}</dei:EntityCentralIndexKey>
  <dei:DocumentFiscalYearFocus contextRef="From{fy}-01-01to{fy}-12-31">{fy}</dei:DocumentFiscalYearFocus>
  <dei:DocumentFiscalPeriodFocus contextRef="From{fy}-01-01to{fy}-12-31">FY</dei:DocumentFiscalPeriodFocus>
  {amend_xml}
  {facts_xml}
</xbrl>
""".encode("utf-8")


def test_preferred_unit_selects_dominant_currency_over_alphabetical_hkd() -> None:
    """Under sort_keys=True, 'HKD' sorts before 'USD'; dominant USD series must still win."""
    raw = {
        "facts": {
            "ifrs-full": {
                "ProfitLoss": {
                    "units": {
                        "HKD": [
                            {
                                "val": 5800000,
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "fy": 2025,
                                "fp": "FY",
                                "form": "20-F/A",
                                "filed": "2026-07-02",
                                "accn": "0001628280-26-046702",
                            }
                        ],
                        "USD": [
                            {
                                "val": -39980000,
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "fy": 2025,
                                "fp": "FY",
                                "form": "20-F",
                                "filed": "2026-04-30",
                                "accn": "0001628280-26-020001",
                            },
                            {
                                "val": -25000000,
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "fy": 2024,
                                "fp": "FY",
                                "form": "20-F",
                                "filed": "2025-04-30",
                                "accn": "0001628280-25-010001",
                            },
                            {
                                "val": -18000000,
                                "start": "2023-01-01",
                                "end": "2023-12-31",
                                "fy": 2023,
                                "fp": "FY",
                                "form": "20-F",
                                "filed": "2024-04-30",
                                "accn": "0001628280-24-010001",
                            },
                        ],
                    }
                }
            }
        }
    }
    # Round-trip with sort_keys=True like worker.py does before storing in CAS.
    sorted_facts = json.loads(json.dumps(raw, sort_keys=True))
    stmts = build_xbrl_statements(sorted_facts, doc_id_by_accn={}, max_periods=6)
    assert len(stmts["rows"]) == 1
    row = stmts["rows"][0]
    assert row["unit"] == "USD"
    assert row["values"]["FY2025"]["val"] == -39980000
    assert row["values"]["FY2024"]["val"] == -25000000


def test_standard_xbrl_metrics_maps_ifrs_revenue_from_contracts_with_customers() -> None:
    facts = {
        "facts": {
            "ifrs-full": {
                "RevenueFromContractsWithCustomers": {
                    "units": {
                        "USD": [
                            {
                                "val": 92390000,
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "fy": 2025,
                                "fp": "FY",
                                "form": "20-F",
                                "filed": "2026-04-30",
                                "accn": "0001628280-26-020001",
                            }
                        ]
                    }
                }
            }
        }
    }
    stmts = build_xbrl_statements(facts, doc_id_by_accn={}, max_periods=6)
    by_key = {r["key"]: r for r in stmts["rows"]}
    assert "revenue" in by_key
    assert by_key["revenue"]["values"]["FY2025"]["val"] == 92390000


@pytest.mark.asyncio
async def test_worker_backfills_missing_sec_20f_guards_rule_309_and_caches(
    tmp_path: Path,
) -> None:
    """End-to-end sync_once test covering:
    1. SEC companyfacts has 2026 accession under `dei` only (PRE pattern), `ifrs-full` stops at 2024.
    2. Missing FY2025 20-F is backfilled from `*_htm.xml` (precision dedup, non-dim, fy/fp).
    3. Rule 3-09 HKD 20-F/A is skipped so it cannot corrupt USD consolidated financials.
    4. Cover-only 0-fact 20-F/A is negative-cached.
    5. Second sync with expired TTL reuses per-accession cache without re-fetching XMLs.
    """
    store = FilingsStore(tmp_path / "filings.sqlite")
    cas = ContentAddressedStore(tmp_path / "cas")
    company = CompanyTarget(
        source_key="nu-test",
        ticker="NUT",
        exchange="XNYS",
        name="Nu Test",
        sec_cik=1691493,
    )
    store.upsert_company(company)

    # Pre-seed an already-cached stale companyfacts (within 24h TTL) to verify backfill triggers
    # even when sec_docs_ingested_for_company == 0!
    stale_companyfacts: dict[str, Any] = {
        "cik": 1691493,
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {
                                "val": 4800000000,
                                "end": "2025-12-31",
                                "fy": 2025,
                                "fp": "FY",
                                "form": "20-F",
                                "filed": "2026-04-08",
                                "accn": "0001292814-26-002166",
                            }
                        ]
                    }
                }
            },
            "ifrs-full": {
                "Revenue": {
                    "units": {
                        "USD": [
                            {
                                "val": 11517075000,
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "fy": 2024,
                                "fp": "FY",
                                "form": "20-F",
                                "filed": "2025-04-16",
                                "accn": "0001292814-25-001517",
                            }
                        ]
                    }
                }
            },
        },
    }
    stale_bytes = json.dumps(stale_companyfacts, sort_keys=True).encode("utf-8")
    stale_sha = cas.put_bytes(stale_bytes)
    store.upsert_company_facts("nu-test", 1691493, stale_sha)

    # Pre-index the three 2026 periodic filings so sec_docs_ingested_for_company == 0 on sync.
    for accn, form, fdate, doc_name in [
        ("0001292814-26-002166", "20-F", "2026-04-08", "nuform20f_2025.htm"),
        ("0001292814-26-003000", "20-F/A", "2026-07-02", "rule309_20fa.htm"),
        ("0001292814-26-004000", "20-F/A", "2026-09-04", "cover_20fa.htm"),
    ]:
        src_sha = cas.put_bytes(f"<html><body>{accn}</body></html>".encode("utf-8"))
        store.upsert_document(
            DocumentRecord(
                document_id=f"doc-{accn[-6:]}",
                source_key="nu-test",
                adapter=SourceAdapter.SEC_EDGAR,
                external_id=f"{accn}:{doc_name}",
                form_type=form,
                form_family=FormFamily.ANNUAL_REPORT,
                title=f"{form} (2025-12-31)",
                filing_date=fdate,
                period_end="2025-12-31",
                language="en",
                source_url=f"https://www.sec.gov/Archives/edgar/data/1691493/{accn.replace('-', '')}/{doc_name}",
                source_sha256=src_sha,
                source_mime="text/html",
                source_bytes=32,
                refetchable=True,
                is_amendment=form.endswith("/A"),
            )
        )

    xml_2025 = _sample_20f_xml(fy="2025", revenue_val="15774741000", profit_val="2871672000")
    xml_rule309 = _sample_20f_xml(
        fy="2025",
        revenue_val="999000000",
        profit_val="5800000",
        currency="HKD",
        amendment_desc="Filing separate financial statements of equity method investee pursuant to Rule 3-09 of Regulation S-X.",
    )
    xml_cover = _sample_20f_xml(
        fy="2025",
        amendment_desc="Explanatory Note: correcting exhibit index only.",
        include_facts=False,
    )

    submissions_payload = {
        "cik": "0001691493",
        "filings": {
            "recent": {
                "form": [],
                "accessionNumber": [],
                "filingDate": [],
                "reportDate": [],
                "primaryDocument": [],
                "primaryDocDescription": [],
                "items": [],
            }
        },
    }
    xml_fetches: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/internal/library-targets" in url:
            return httpx.Response(
                200,
                json={
                    "generated_at": "2026-11-30T00:00:00Z",
                    "companies": [
                        {
                            "source_key": "nu-test",
                            "ticker": "NUT",
                            "exchange": "XNYS",
                            "name": "Nu Test",
                            "sec_cik": 1691493,
                        }
                    ],
                },
            )
        if "submissions/CIK0001691493.json" in url:
            return httpx.Response(200, json=submissions_payload)
        if "companyfacts/CIK0001691493.json" in url:
            return httpx.Response(200, json=stale_companyfacts)
        if url.endswith("/000129281426002166/index.json"):
            return httpx.Response(
                200, json={"directory": {"item": [{"name": "nuform20f_2025_htm.xml"}]}}
            )
        if url.endswith("/000129281426003000/index.json"):
            return httpx.Response(200, json={"directory": {"item": [{"name": "rule309_htm.xml"}]}})
        if url.endswith("/000129281426004000/index.json"):
            return httpx.Response(200, json={"directory": {"item": [{"name": "cover_htm.xml"}]}})
        if url.endswith("/nuform20f_2025_htm.xml"):
            xml_fetches.append("20f")
            return httpx.Response(200, content=xml_2025)
        if url.endswith("/rule309_htm.xml"):
            xml_fetches.append("rule309")
            return httpx.Response(200, content=xml_rule309)
        if url.endswith("/cover_htm.xml"):
            xml_fetches.append("cover")
            return httpx.Response(200, content=xml_cover)
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    targets_client = LibraryTargetsClient(
        base_url="https://hub.example.com",
        token="sync-token",
        transport=transport,
    )
    extractor_client = ExtractorClient.in_process()
    cfg = SyncConfig(
        sec_user_agent=SEC_UA,
        company_facts_ttl_seconds=86400,
    )
    res1 = await sync_once(
        store=store,
        cas=cas,
        targets_client=targets_client,
        extractor_client=extractor_client,
        config=cfg,
        today=date(2026, 11, 30),
        download_transport=transport,
        url_resolver=_public_test_resolver,
    )
    assert res1.errors == []
    assert res1.facts_updated == 1
    # Company facts read each report once; segment tables read the instance once more.
    assert set(xml_fetches) == {"20f", "cover", "rule309"}
    assert max(xml_fetches.count(name) for name in xml_fetches) <= 2

    meta = store.get_company_facts("nu-test")
    assert meta is not None
    merged = json.loads(cas.get_bytes(str(meta["facts_sha256"])).decode("utf-8"))

    # Verify query_facts works with periods=["FY2025"] (requires dei fy/fp extraction).
    q_rev = query_facts(merged, ["Revenue"], periods=["FY2025"])
    assert len(q_rev) == 1
    assert q_rev[0]["val"] == 15774741000  # higher precision decimals="-3" beat "-6"
    assert q_rev[0]["fy"] == 2025
    assert q_rev[0]["fp"] == "FY"

    # Verify build_xbrl_statements shows FY2025 + FY2024 in USD, untouched by Rule 3-09 HKD 20-F/A.
    stmts = build_xbrl_statements(
        merged,
        doc_id_by_accn={"0001292814-26-002166": "doc-002166"},
        max_periods=6,
    )
    assert stmts["periods"][:2] == ["FY2025", "FY2024"]
    by_key = {r["key"]: r for r in stmts["rows"]}
    assert by_key["revenue"]["values"]["FY2025"]["val"] == 15774741000
    assert by_key["revenue"]["values"]["FY2025"]["document_id"] == "doc-002166"
    assert by_key["net_income"]["unit"] == "USD"
    assert by_key["net_income"]["values"]["FY2025"]["val"] == 2871672000
    assert by_key["eps_diluted"]["unit"] == "USD/shares"
    assert by_key["eps_diluted"]["values"]["FY2025"]["val"] == 0.5846
    assert "gross_profit" not in by_key  # xsi:nil="true" ignored
    assert by_key["stockholders_equity"]["values"]["FY2025"]["val"] == 11321562000

    # Second sync with TTL=0 forces companyfacts re-fetch, but MUST NOT re-download any XMLs.
    xml_fetches.clear()
    cfg_no_ttl = SyncConfig(
        sec_user_agent=SEC_UA,
        company_facts_ttl_seconds=0,
    )
    res2 = await sync_once(
        store=store,
        cas=cas,
        targets_client=targets_client,
        extractor_client=extractor_client,
        config=cfg_no_ttl,
        today=date(2026, 11, 30),
        download_transport=transport,
        url_resolver=_public_test_resolver,
    )
    assert res2.errors == []
    assert xml_fetches == []
