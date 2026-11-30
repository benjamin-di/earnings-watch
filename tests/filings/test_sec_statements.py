"""Tests for Slice 1: SEC XBRL linkbase + streaming `_htm.xml` As-Reported statement extractor."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx

from filings_library.cas import ContentAddressedStore
from filings_library.models import CompanyTarget, DocumentRecord, FormFamily, SourceAdapter
from filings_library.sec_statements import (
    build_filing_statement_tree,
    discover_primary_statement_roles,
    extract_statement_facts_from_instance_xml,
    sync_sec_statement_trees_for_company,
)
from filings_library.store import FilingsStore

_FILING_SUMMARY_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<FilingSummary>
  <MyReports>
    <Report>
      <MenuCategory>Statements</MenuCategory>
      <ShortName>Parent company accounts - Income statement</ShortName>
      <Role>http://example.com/role/ParentIncome</Role>
    </Report>
    <Report>
      <MenuCategory>Statements</MenuCategory>
      <ShortName>Consolidated Statements of Operations</ShortName>
      <Role>http://example.com/role/ConsolidatedOperations</Role>
    </Report>
    <Report>
      <MenuCategory>Statements</MenuCategory>
      <ShortName>Consolidated Statements of Operations (Parenthetical)</ShortName>
      <Role>http://example.com/role/ConsolidatedOperationsParen</Role>
    </Report>
    <Report>
      <MenuCategory>Statements</MenuCategory>
      <ShortName>Consolidated Statements of Comprehensive Income</ShortName>
      <Role>http://example.com/role/ComprehensiveIncome</Role>
    </Report>
    <Report>
      <MenuCategory>Statements</MenuCategory>
      <ShortName>Consolidated Balance Sheets</ShortName>
      <Role>http://example.com/role/ConsolidatedBalanceSheets</Role>
    </Report>
    <Report>
      <MenuCategory>Statements</MenuCategory>
      <ShortName>Consolidated Statements of Cash Flows</ShortName>
      <Role>http://example.com/role/ConsolidatedCashFlows</Role>
    </Report>
    <Report>
      <MenuCategory>Notes</MenuCategory>
      <ShortName>Note 1 - Accounting Policies</ShortName>
      <Role>http://example.com/role/Note1</Role>
    </Report>
  </MyReports>
</FilingSummary>
"""

_PRE_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<link:linkbase xmlns:link="http://www.xbrl.org/2003/linkbase" xmlns:xlink="http://www.w3.org/1999/xlink">
  <link:presentationLink xlink:type="extended" xlink:role="http://example.com/role/ConsolidatedOperations">
    <link:loc xlink:type="locator" xlink:href="us-gaap.xsd#us-gaap_StatementOfIncomeAbstract" xlink:label="root"/>
    <link:loc xlink:type="locator" xlink:href="us-gaap.xsd#us-gaap_Revenues" xlink:label="rev"/>
    <link:loc xlink:type="locator" xlink:href="us-gaap.xsd#us-gaap_CostsAndExpensesAbstract" xlink:label="exp_abs"/>
    <link:loc xlink:type="locator" xlink:href="us-gaap.xsd#us-gaap_CostOfGoodsAndServicesSold" xlink:label="cogs"/>
    <link:loc xlink:type="locator" xlink:href="ext.xsd#ext_FulfillmentExpense" xlink:label="fulfill"/>
    <link:loc xlink:type="locator" xlink:href="us-gaap.xsd#us-gaap_CostsAndExpenses" xlink:label="tot_exp"/>
    <link:loc xlink:type="locator" xlink:href="us-gaap.xsd#us-gaap_OperatingIncomeLoss" xlink:label="opinc"/>
    <link:presentationArc xlink:type="arc" xlink:from="root" xlink:to="rev" order="1"/>
    <link:presentationArc xlink:type="arc" xlink:from="root" xlink:to="exp_abs" order="2"/>
    <link:presentationArc xlink:type="arc" xlink:from="exp_abs" xlink:to="cogs" order="1"/>
    <link:presentationArc xlink:type="arc" xlink:from="exp_abs" xlink:to="fulfill" order="2"/>
    <link:presentationArc xlink:type="arc" xlink:from="exp_abs" xlink:to="tot_exp" order="3" preferredLabel="http://www.xbrl.org/2003/role/totalLabel"/>
    <link:presentationArc xlink:type="arc" xlink:from="root" xlink:to="opinc" order="3" preferredLabel="http://www.xbrl.org/2003/role/totalLabel"/>
  </link:presentationLink>
</link:linkbase>
"""

_CAL_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<link:linkbase xmlns:link="http://www.xbrl.org/2003/linkbase" xmlns:xlink="http://www.w3.org/1999/xlink">
  <link:calculationLink xlink:type="extended" xlink:role="http://example.com/role/ConsolidatedOperations">
    <link:loc xlink:type="locator" xlink:href="us-gaap.xsd#us-gaap_CostsAndExpenses" xlink:label="tot_exp"/>
    <link:loc xlink:type="locator" xlink:href="us-gaap.xsd#us-gaap_CostOfGoodsAndServicesSold" xlink:label="cogs"/>
    <link:loc xlink:type="locator" xlink:href="ext.xsd#ext_FulfillmentExpense" xlink:label="fulfill"/>
    <link:loc xlink:type="locator" xlink:href="us-gaap.xsd#us-gaap_OperatingIncomeLoss" xlink:label="opinc"/>
    <link:loc xlink:type="locator" xlink:href="us-gaap.xsd#us-gaap_Revenues" xlink:label="rev"/>
    <link:calculationArc xlink:type="arc" xlink:from="tot_exp" xlink:to="cogs" order="1" weight="1.0"/>
    <link:calculationArc xlink:type="arc" xlink:from="tot_exp" xlink:to="fulfill" order="2" weight="1.0"/>
    <link:calculationArc xlink:type="arc" xlink:from="opinc" xlink:to="rev" order="1" weight="1.0"/>
    <link:calculationArc xlink:type="arc" xlink:from="opinc" xlink:to="tot_exp" order="2" weight="-1.0"/>
  </link:calculationLink>
</link:linkbase>
"""

_LAB_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<link:linkbase xmlns:link="http://www.xbrl.org/2003/linkbase" xmlns:xlink="http://www.w3.org/1999/xlink">
  <link:labelLink xlink:type="extended" xlink:role="http://www.xbrl.org/2003/role/link">
    <link:loc xlink:type="locator" xlink:href="us-gaap.xsd#us-gaap_Revenues" xlink:label="l_rev"/>
    <link:loc xlink:type="locator" xlink:href="ext.xsd#ext_FulfillmentExpense" xlink:label="l_fulfill"/>
    <link:loc xlink:type="locator" xlink:href="us-gaap.xsd#us-gaap_CostsAndExpenses" xlink:label="l_tot_exp"/>
    <link:loc xlink:type="locator" xlink:href="us-gaap.xsd#us-gaap_OperatingIncomeLoss" xlink:label="l_opinc"/>
    <link:label xlink:type="resource" xlink:label="r_rev" xlink:role="http://www.xbrl.org/2003/role/label">Net sales</link:label>
    <link:label xlink:type="resource" xlink:label="r_fulfill" xlink:role="http://www.xbrl.org/2003/role/label">Fulfillment</link:label>
    <link:label xlink:type="resource" xlink:label="r_tot_exp" xlink:role="http://www.xbrl.org/2003/role/totalLabel">Total operating expenses</link:label>
    <link:label xlink:type="resource" xlink:label="r_opinc" xlink:role="http://www.xbrl.org/2003/role/totalLabel">Operating income</link:label>
    <link:labelArc xlink:type="arc" xlink:from="l_rev" xlink:to="r_rev"/>
    <link:labelArc xlink:type="arc" xlink:from="l_fulfill" xlink:to="r_fulfill"/>
    <link:labelArc xlink:type="arc" xlink:from="l_tot_exp" xlink:to="r_tot_exp"/>
    <link:labelArc xlink:type="arc" xlink:from="l_opinc" xlink:to="r_opinc"/>
  </link:labelLink>
</link:linkbase>
"""

_INSTANCE_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<xbrli:xbrl
    xmlns:xbrli="http://www.xbrl.org/2003/instance"
    xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
    xmlns:us-gaap="http://example.com/us-gaap/2025"
    xmlns:ext="http://example.com/20260930">
  <xbrli:context id="c_q3">
    <xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">0001018724</xbrli:identifier></xbrli:entity>
    <xbrli:period><xbrli:startDate>2026-07-01</xbrli:startDate><xbrli:endDate>2026-09-30</xbrli:endDate></xbrli:period>
  </xbrli:context>
  <xbrli:context id="c_q3_seg">
    <xbrli:entity>
      <xbrli:identifier scheme="http://www.sec.gov/CIK">0001018724</xbrli:identifier>
      <xbrli:segment><xbrldi:explicitMember dimension="us-gaap:StatementBusinessSegmentsAxis">ext:CloudMember</xbrldi:explicitMember></xbrli:segment>
    </xbrli:entity>
    <xbrli:period><xbrli:startDate>2026-07-01</xbrli:startDate><xbrli:endDate>2026-09-30</xbrli:endDate></xbrli:period>
  </xbrli:context>
  <xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>
  <us-gaap:Revenues contextRef="c_q3" unitRef="usd" decimals="-6">200000000000</us-gaap:Revenues>
  <us-gaap:Revenues contextRef="c_q3_seg" unitRef="usd" decimals="-6">35000000000</us-gaap:Revenues>
  <us-gaap:CostOfGoodsAndServicesSold contextRef="c_q3" unitRef="usd" decimals="-6">95000000000</us-gaap:CostOfGoodsAndServicesSold>
  <ext:FulfillmentExpense contextRef="c_q3" unitRef="usd" decimals="-6">25000000000</ext:FulfillmentExpense>
  <us-gaap:CostsAndExpenses contextRef="c_q3" unitRef="usd" decimals="-6">120000000000</us-gaap:CostsAndExpenses>
  <us-gaap:OperatingIncomeLoss contextRef="c_q3" unitRef="usd" decimals="-6">80000000000</us-gaap:OperatingIncomeLoss>
</xbrli:xbrl>
"""


def test_discover_primary_statement_roles_excludes_parenthetical_comprehensive_and_parent() -> None:
    roles = discover_primary_statement_roles(_FILING_SUMMARY_XML)
    assert set(roles.keys()) == {"pnl", "bs", "cf"}
    assert roles["pnl"]["role"] == "http://example.com/role/ConsolidatedOperations"
    assert roles["bs"]["role"] == "http://example.com/role/ConsolidatedBalanceSheets"
    assert roles["cf"]["role"] == "http://example.com/role/ConsolidatedCashFlows"


def test_build_filing_statement_tree_captures_extension_tags_and_ignores_segments() -> None:
    tree = build_filing_statement_tree(
        accession="0001018724-26-000040",
        document_id="doc-q3-2026",
        form_type="10-Q",
        filing_date="2026-10-30",
        period_end="2026-09-30",
        filing_summary_xml=_FILING_SUMMARY_XML,
        pre_xml=_PRE_XML,
        cal_xml=_CAL_XML,
        lab_xml=_LAB_XML,
        instance_xml=_INSTANCE_XML,
    )
    pnl = tree["statements"]["pnl"]
    assert pnl["unit"] == "USD"
    rows = pnl["rows"]
    by_c = {r["concept"]: r for r in rows}

    # Custom extension tag ext:FulfillmentExpense is captured with label and value
    assert by_c["ext:FulfillmentExpense"]["label"] == "Fulfillment"
    assert by_c["ext:FulfillmentExpense"]["values"][0]["val"] == 25_000_000_000.0
    # Segment revenue ($35B) was filtered out; only consolidated $200B remains
    assert len(by_c["us-gaap:Revenues"]["values"]) == 1
    assert by_c["us-gaap:Revenues"]["values"][0]["val"] == 200_000_000_000.0
    # Abstract header & total flags preserved
    assert by_c["us-gaap:CostsAndExpensesAbstract"]["is_abstract"] is True
    assert by_c["us-gaap:CostsAndExpenses"]["is_total"] is True
    assert by_c["us-gaap:OperatingIncomeLoss"]["is_total"] is True
    # Calculation linkbase preserved with -1.0 weight
    calcs = {c["parent"]: c["children"] for c in pnl["calculations"]}
    assert {"concept": "us-gaap:CostsAndExpenses", "weight": -1.0} in calcs[
        "us-gaap:OperatingIncomeLoss"
    ]


def test_streaming_instance_extractor_ignores_untargeted_concepts() -> None:
    facts = extract_statement_facts_from_instance_xml(_INSTANCE_XML, {"ext:FulfillmentExpense"})
    assert set(facts.keys()) == {"ext:FulfillmentExpense"}
    assert facts["ext:FulfillmentExpense"][0]["val"] == 25_000_000_000.0


def test_sync_sec_statement_trees_persists_cas_and_store_roundtrip(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite")
    cas = ContentAddressedStore(tmp_path / "cas")
    comp = CompanyTarget(
        source_key="synth-retail", ticker="SRTL", name="Synthetic Retail", sec_cik=1018724
    )
    store.upsert_company(comp)
    dummy_sha = cas.put_bytes(b"<html>10-Q</html>")
    store.upsert_document(
        DocumentRecord(
            document_id="doc-q3-2026",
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
            source_sha256=dummy_sha,
            source_mime="text/html",
            source_bytes=17,
            refetchable=True,
        )
    )

    index_payload = {
        "directory": {
            "item": [
                {"name": "FilingSummary.xml"},
                {"name": "srtl-20260930_pre.xml"},
                {"name": "srtl-20260930_cal.xml"},
                {"name": "srtl-20260930_lab.xml"},
                {"name": "srtl-20260930_htm.xml"},
            ]
        }
    }
    responses = {
        "index.json": json.dumps(index_payload).encode("utf-8"),
        "FilingSummary.xml": _FILING_SUMMARY_XML,
        "srtl-20260930_pre.xml": _PRE_XML,
        "srtl-20260930_cal.xml": _CAL_XML,
        "srtl-20260930_lab.xml": _LAB_XML,
        "srtl-20260930_htm.xml": _INSTANCE_XML,
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        fname = request.url.path.rsplit("/", 1)[-1]
        if fname in responses:
            return httpx.Response(200, content=responses[fname])
        return httpx.Response(404)

    written = asyncio.run(
        sync_sec_statement_trees_for_company(
            comp,
            store,
            cas,
            user_agent="test-agent/1.0 (test@example.com)",
            transport=httpx.MockTransport(_handler),
            resolver=lambda _h, _p: ["93.184.216.34"],
            min_interval_seconds=0.0,
        )
    )
    assert written == 1

    listed = store.list_filing_statement_trees("synth-retail")
    assert len(listed) == 1
    assert listed[0]["document_id"] == "doc-q3-2026"
    assert listed[0]["statement_kinds"] == ["pnl"]
    cached = json.loads(cas.get_bytes(listed[0]["tree_sha256"]).decode("utf-8"))
    assert cached["statements"]["pnl"]["rows"][0]["label"] == "Net sales"
