"""Tests for Slice 2: multi-period As-Reported stitcher, tie-out engine, API, and .xlsx export."""

from __future__ import annotations

import io
import json
from pathlib import Path

import openpyxl
from starlette.applications import Starlette
from starlette.testclient import TestClient

from filings_library.cas import ContentAddressedStore
from filings_library.models import CompanyTarget, DocumentRecord, FormFamily, SourceAdapter
from filings_library.service import FilingsService, StaticScopeResolver
from filings_library.statement_stitcher import stitch_as_reported_statement
from filings_library.store import FilingsStore
from filings_library.web_api import build_web_routes


def _sample_trees() -> list[dict]:
    return [
        # FY2025 10-K (restated FY2024 comparative + FY2025)
        {
            "schema": 1,
            "accession": "0001018724-26-000004",
            "document_id": "doc-10k-2025",
            "form_type": "10-K",
            "filing_date": "2026-02-06",
            "period_end": "2025-12-31",
            "statements": {
                "pnl": {
                    "role": "http://example.com/role/Ops",
                    "title": "Consolidated Statements of Operations",
                    "unit": "USD",
                    "rows": [
                        {
                            "concept": "us-gaap:Revenues",
                            "label": "Net sales",
                            "depth": 0,
                            "is_abstract": False,
                            "is_total": False,
                            "parent_concept": "",
                            "values": [
                                {
                                    "start": "2025-01-01",
                                    "end": "2025-12-31",
                                    "duration": "12M",
                                    "val": 700_000_000_000.0,
                                    "unit": "USD",
                                    "decimals": -6,
                                },
                                {
                                    "start": "2024-01-01",
                                    "end": "2024-12-31",
                                    "duration": "12M",
                                    "val": 638_000_000_000.0,
                                    "unit": "USD",
                                    "decimals": -6,
                                },
                            ],
                        },
                        {
                            "concept": "us-gaap:CostsAndExpenses",
                            "label": "Total operating expenses",
                            "depth": 0,
                            "is_abstract": False,
                            "is_total": True,
                            "parent_concept": "",
                            "values": [
                                {
                                    "start": "2025-01-01",
                                    "end": "2025-12-31",
                                    "duration": "12M",
                                    "val": 620_000_000_000.0,
                                    "unit": "USD",
                                    "decimals": -6,
                                },
                                {
                                    "start": "2024-01-01",
                                    "end": "2024-12-31",
                                    "duration": "12M",
                                    "val": 570_000_000_000.0,
                                    "unit": "USD",
                                    "decimals": -6,
                                },
                            ],
                        },
                        {
                            "concept": "us-gaap:OperatingIncomeLoss",
                            "label": "Operating income",
                            "depth": 0,
                            "is_abstract": False,
                            "is_total": True,
                            "parent_concept": "",
                            "values": [
                                {
                                    "start": "2025-01-01",
                                    "end": "2025-12-31",
                                    "duration": "12M",
                                    "val": 80_000_000_000.0,
                                    "unit": "USD",
                                    "decimals": -6,
                                },
                                {
                                    "start": "2024-01-01",
                                    "end": "2024-12-31",
                                    "duration": "12M",
                                    "val": 68_000_000_000.0,
                                    "unit": "USD",
                                    "decimals": -6,
                                },
                            ],
                        },
                    ],
                    "calculations": [
                        {
                            "parent": "us-gaap:OperatingIncomeLoss",
                            "children": [
                                {"concept": "us-gaap:Revenues", "weight": 1.0},
                                {"concept": "us-gaap:CostsAndExpenses", "weight": -1.0},
                            ],
                        }
                    ],
                },
                "cf": {
                    "role": "http://example.com/role/CF",
                    "title": "Consolidated Statements of Cash Flows",
                    "unit": "USD",
                    "rows": [
                        {
                            "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities",
                            "label": "Operating cash flow",
                            "depth": 0,
                            "is_abstract": False,
                            "is_total": True,
                            "parent_concept": "",
                            "values": [
                                {
                                    "start": "2025-01-01",
                                    "end": "2025-12-31",
                                    "duration": "12M",
                                    "val": 115_000_000_000.0,
                                    "unit": "USD",
                                    "decimals": -6,
                                },
                            ],
                        }
                    ],
                    "calculations": [],
                },
            },
        },
        # Older FY2024 10-K with pre-restatement FY2024 revenue + a retired line item
        {
            "schema": 1,
            "accession": "0001018724-25-000004",
            "document_id": "doc-10k-2024",
            "form_type": "10-K",
            "filing_date": "2025-02-07",
            "period_end": "2024-12-31",
            "statements": {
                "pnl": {
                    "role": "http://example.com/role/Ops",
                    "title": "Consolidated Statements of Operations",
                    "unit": "USD",
                    "rows": [
                        {
                            "concept": "us-gaap:Revenues",
                            "label": "Net sales",
                            "depth": 0,
                            "is_abstract": False,
                            "is_total": False,
                            "parent_concept": "",
                            "values": [
                                {
                                    "start": "2024-01-01",
                                    "end": "2024-12-31",
                                    "duration": "12M",
                                    "val": 637_000_000_000.0,
                                    "unit": "USD",
                                    "decimals": -6,
                                },
                            ],
                        },
                        {
                            "concept": "ext:LegacyRestructuringCharge",
                            "label": "Legacy restructuring",
                            "depth": 1,
                            "is_abstract": False,
                            "is_total": False,
                            "parent_concept": "",
                            "values": [
                                {
                                    "start": "2024-01-01",
                                    "end": "2024-12-31",
                                    "duration": "12M",
                                    "val": 1_200_000_000.0,
                                    "unit": "USD",
                                    "decimals": -6,
                                },
                            ],
                        },
                    ],
                    "calculations": [],
                }
            },
        },
        # 2026 Q1 & Q2 10-Q Cash Flows (YTD 3M and 6M)
        {
            "schema": 1,
            "accession": "0001018724-26-000014",
            "document_id": "doc-10q-2026q1",
            "form_type": "10-Q",
            "filing_date": "2026-04-30",
            "period_end": "2026-03-31",
            "statements": {
                "cf": {
                    "role": "http://example.com/role/CF",
                    "title": "Consolidated Statements of Cash Flows",
                    "unit": "USD",
                    "rows": [
                        {
                            "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities",
                            "label": "Operating cash flow",
                            "depth": 0,
                            "is_abstract": False,
                            "is_total": True,
                            "parent_concept": "",
                            "values": [
                                {
                                    "start": "2026-01-01",
                                    "end": "2026-03-31",
                                    "duration": "3M",
                                    "val": 25_000_000_000.0,
                                    "unit": "USD",
                                    "decimals": -6,
                                },
                            ],
                        }
                    ],
                    "calculations": [],
                }
            },
        },
        {
            "schema": 1,
            "accession": "0001018724-26-000026",
            "document_id": "doc-10q-2026q2",
            "form_type": "10-Q",
            "filing_date": "2026-07-31",
            "period_end": "2026-06-30",
            "statements": {
                "cf": {
                    "role": "http://example.com/role/CF",
                    "title": "Consolidated Statements of Cash Flows",
                    "unit": "USD",
                    "rows": [
                        {
                            "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities",
                            "label": "Operating cash flow",
                            "depth": 0,
                            "is_abstract": False,
                            "is_total": True,
                            "parent_concept": "",
                            "values": [
                                {
                                    "start": "2026-01-01",
                                    "end": "2026-06-30",
                                    "duration": "6M",
                                    "val": 58_000_000_000.0,
                                    "unit": "USD",
                                    "decimals": -6,
                                },
                            ],
                        }
                    ],
                    "calculations": [],
                }
            },
        },
    ]


def test_stitcher_tie_out_restatement_retired_line_and_ratios() -> None:
    res = stitch_as_reported_statement(_sample_trees(), statement="pnl", periodicity="annual")
    assert res["has_as_reported"] is True
    assert res["periods"] == ["FY2025", "FY2024"]
    assert res["scale_label"] == "$ in millions"
    assert res["period_meta"]["FY2025"]["tie_out"] == "pass"

    by_c = {r["concept"]: r for r in res["rows"]}
    # Latest 10-K (2026-02-06) FY2024 value ($638B) beats older 10-K ($637B)
    assert by_c["us-gaap:Revenues"]["values"]["FY2024"]["val"] == 638_000_000_000.0
    assert by_c["us-gaap:Revenues"]["values"]["FY2024"]["document_id"] == "doc-10k-2025"
    # Single-filing period coherence: retired line from older 10-K is NOT mixed into newer 10-K's FY2024 column
    assert "ext:LegacyRestructuringCharge" not in by_c
    # % of Revenue and YoY % computed
    assert by_c["us-gaap:OperatingIncomeLoss"]["values"]["FY2025"]["pct_of_rev"] == 11.4
    assert by_c["us-gaap:Revenues"]["values"]["FY2025"]["yoy_pct"] == 9.7
    assert by_c["us-gaap:OperatingIncomeLoss"]["values"]["FY2025"]["tie_out"] == "pass"


def test_stitcher_flags_tie_out_warning_when_subtotal_mismatches() -> None:
    trees = _sample_trees()[:1]
    trees[0]["statements"]["pnl"]["rows"][2]["values"][0]["val"] = 99_000_000_000.0
    res = stitch_as_reported_statement(trees, statement="pnl", periodicity="annual")
    assert res["period_meta"]["FY2025"]["tie_out"] == "warn"
    assert any(c["period"] == "FY2025" and c["status"] == "warn" for c in res["checks"])


def test_stitcher_quarterly_cash_flow_ytd_vs_standalone() -> None:
    trees = _sample_trees()
    ytd = stitch_as_reported_statement(
        trees, statement="cf", periodicity="quarterly", cf_mode="ytd"
    )
    assert ytd["periods"] == ["2026-Q2 (6M YTD)", "2026-Q1 (3M)"]
    assert ytd["rows"][0]["values"]["2026-Q2 (6M YTD)"]["val"] == 58_000_000_000.0
    assert ytd["rows"][0]["values"]["2026-Q2 (6M YTD)"]["derived"] is False

    standalone = stitch_as_reported_statement(
        trees, statement="cf", periodicity="quarterly", cf_mode="standalone"
    )
    assert standalone["periods"] == ["2026-Q2", "2026-Q1"]
    assert standalone["rows"][0]["values"]["2026-Q2"]["val"] == 33_000_000_000.0
    assert standalone["rows"][0]["values"]["2026-Q2"]["derived"] is True


def test_as_reported_api_auth_boundaries_and_xlsx_export(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite")
    cas = ContentAddressedStore(tmp_path / "cas")
    store.upsert_company(
        CompanyTarget(
            source_key="synth-retail", ticker="SRTL", name="Synthetic Retail", sec_cik=1018724
        )
    )
    store.upsert_company(
        CompanyTarget(source_key="secret-co", ticker="SEC", name="Secret Co", sec_cik=9999)
    )

    tree = _sample_trees()[0]
    tree_bytes = json.dumps(tree).encode("utf-8")
    tree_sha = cas.put_bytes(tree_bytes)
    store.upsert_document(
        DocumentRecord(
            document_id="doc-10k-2025",
            source_key="synth-retail",
            adapter=SourceAdapter.SEC_EDGAR,
            external_id="0001018724-26-000004:srtl-20251231.htm",
            form_type="10-K",
            form_family=FormFamily.ANNUAL_REPORT,
            title="10-K (2025-12-31)",
            filing_date="2026-02-06",
            period_end="2025-12-31",
            language="en",
            source_url="https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/srtl-20251231.htm",
            source_sha256=tree_sha,
            source_mime="text/html",
            source_bytes=len(tree_bytes),
            refetchable=True,
        )
    )
    store.upsert_filing_statement_tree(
        document_id="doc-10k-2025",
        source_key="synth-retail",
        accession="0001018724-26-000004",
        form_type="10-K",
        filing_date="2026-02-06",
        period_end="2025-12-31",
        tree_sha256=tree_sha,
        statement_kinds=["cf", "pnl"],
    )

    service = FilingsService(store, cas, StaticScopeResolver({"alice": {"synth-retail"}}))
    routes = build_web_routes(
        service,
        web_auth_resolver=lambda req: (
            {"sub": req.headers["x-test-user"]} if "x-test-user" in req.headers else None
        ),
    )
    client = TestClient(Starlette(routes=routes))

    # Auth & scoping
    assert client.get("/api/companies/synth-retail/as-reported").status_code == 401
    assert (
        client.get(
            "/api/companies/secret-co/as-reported", headers={"x-test-user": "alice"}
        ).status_code
        == 404
    )

    # JSON response
    resp = client.get(
        "/api/companies/synth-retail/as-reported?statement=pnl&periodicity=annual",
        headers={"x-test-user": "alice"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["has_as_reported"] is True
    assert data["periods"] == ["FY2025", "FY2024"]
    assert data["period_meta"]["FY2025"]["tie_out"] == "pass"

    # Multi-tab XLSX export
    xresp = client.get(
        "/api/companies/synth-retail/as-reported.xlsx?periodicity=annual",
        headers={"x-test-user": "alice"},
    )
    assert xresp.status_code == 200
    assert "spreadsheetml" in xresp.headers["content-type"]
    wb = openpyxl.load_workbook(io.BytesIO(xresp.content))
    assert "Income Statement" in wb.sheetnames
    assert "Cash Flow" in wb.sheetnames
    assert "Tie-Out Checks" in wb.sheetnames
    wb.close()


def test_stitcher_preserves_printed_value_scale_comparative_and_standalone_cf_provenance() -> None:
    """Slice A: stitcher preserves printed_value/source_scale/filing metadata and standalone CF locator + components."""
    trees = [
        {
            "schema": 1,
            "accession": "pdf-ar-2025",
            "document_id": "doc-ar-2025",
            "form_type": "Annual Report",
            "filing_date": "2026-04-01",
            "period_end": "2025-12-31",
            "statements": {
                "pnl": {
                    "role": "pdf:pnl",
                    "title": "Consolidated Statement of Profit or Loss",
                    "unit": "RMB",
                    "source_scale": 1000,
                    "rows": [
                        {
                            "concept": "pdf:pnl:cost_of_revenue",
                            "label": "Cost of sales",
                            "depth": 0,
                            "is_abstract": False,
                            "is_total": False,
                            "parent_concept": "",
                            "values": [
                                {
                                    "end": "2025-12-31",
                                    "duration": "12M",
                                    "val": -24_077_056_000.0,
                                    "unit": "RMB",
                                    "locator": "page:117",
                                    "printed_value": "(24,077,056)",
                                },
                                {
                                    "end": "2024-12-31",
                                    "duration": "12M",
                                    "val": -23_225_309_000.0,
                                    "unit": "RMB",
                                    "locator": "page:117",
                                    "printed_value": "(23,225,309)",
                                },
                            ],
                        }
                    ],
                    "calculations": [],
                },
            },
        },
        # Standalone quarterly CF: Q1 3M + Q2 6M -> derived Q2 3M
        {
            "schema": 1,
            "accession": "q1-2026",
            "document_id": "doc-q1-2026",
            "form_type": "10-Q",
            "filing_date": "2026-05-01",
            "period_end": "2026-03-31",
            "statements": {
                "cf": {
                    "role": "pdf:cf",
                    "title": "Consolidated Statements of Cash Flows",
                    "unit": "USD",
                    "source_scale": 1_000_000,
                    "rows": [
                        {
                            "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities",
                            "label": "Operating cash flow",
                            "depth": 0,
                            "is_abstract": False,
                            "is_total": True,
                            "parent_concept": "",
                            "values": [
                                {
                                    "end": "2026-03-31",
                                    "duration": "3M",
                                    "val": 110_000_000.0,
                                    "unit": "USD",
                                    "locator": "page:14",
                                    "printed_value": "110",
                                }
                            ],
                        }
                    ],
                    "calculations": [],
                }
            },
        },
        {
            "schema": 1,
            "accession": "q2-2026",
            "document_id": "doc-q2-2026",
            "form_type": "10-Q",
            "filing_date": "2026-08-01",
            "period_end": "2026-06-30",
            "statements": {
                "cf": {
                    "role": "pdf:cf",
                    "title": "Consolidated Statements of Cash Flows",
                    "unit": "USD",
                    "source_scale": 1_000_000,
                    "rows": [
                        {
                            "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities",
                            "label": "Operating cash flow",
                            "depth": 0,
                            "is_abstract": False,
                            "is_total": True,
                            "parent_concept": "",
                            "values": [
                                {
                                    "end": "2026-06-30",
                                    "duration": "6M",
                                    "val": 240_000_000.0,
                                    "unit": "USD",
                                    "locator": "page:18",
                                    "printed_value": "240",
                                }
                            ],
                        }
                    ],
                    "calculations": [],
                }
            },
        },
    ]

    pnl = stitch_as_reported_statement(trees, statement="pnl", periodicity="annual")
    row = pnl["rows"][0]
    fy25 = row["values"]["FY2025"]
    fy24 = row["values"]["FY2024"]
    assert fy25["printed_value"] == "(24,077,056)"
    assert fy25["source_scale"] == 1000
    assert fy25["form_type"] == "Annual Report"
    assert fy25["filing_date"] == "2026-04-01"
    assert fy25["filing_period_end"] == "2025-12-31"
    # Comparative column in FY2025 filing carries filing_period_end > end
    assert fy24["printed_value"] == "(23,225,309)"
    assert fy24["filing_period_end"] == "2025-12-31"
    assert fy24["end"] == "2024-12-31"

    cf_q = stitch_as_reported_statement(
        trees, statement="cf", periodicity="quarterly", cf_mode="standalone"
    )
    cf_row = cf_q["rows"][0]
    q1 = cf_row["values"]["2026-Q1"]
    q2 = cf_row["values"]["2026-Q2"]
    assert q1["locator"] == "page:14"
    assert q1["printed_value"] == "110"
    assert q1["source_scale"] == 1_000_000
    assert q2["derived"] is True
    assert q2["locator"] == "page:18"
    assert q2["printed_value"] is None
    assert len(q2["components"]) == 2
    assert q2["components"][0]["operator"] == "+"
    assert q2["components"][0]["document_id"] == "doc-q2-2026"
    assert q2["components"][0]["locator"] == "page:18"
    assert q2["components"][0]["printed_value"] == "240"
    assert q2["components"][1]["operator"] == "-"
    assert q2["components"][1]["document_id"] == "doc-q1-2026"
    assert q2["components"][1]["locator"] == "page:14"
    assert q2["components"][1]["printed_value"] == "110"
