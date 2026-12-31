"""Tests for Phase 2A: HTTP Range ZIP reader, ESEF As-Reported statements, and SEC embedded XSD."""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path

import httpx
import pytest

from filings_library.cas import ContentAddressedStore
from filings_library.esef_statements import (
    build_esef_statement_tree,
    discover_esef_primary_statement_roles,
    sync_esef_statement_trees_for_company,
)
from filings_library.models import (
    ArtifactKind,
    CompanyTarget,
    DocumentRecord,
    FormFamily,
    SourceAdapter,
)
from filings_library.remote_zip import fetch_remote_zip_entries
from filings_library.sec_statements import sync_sec_statement_trees_for_company
from filings_library.statement_stitcher import stitch_as_reported_statement
from filings_library.store import FilingsStore
from filings_library.url_safety import ESEF_ALLOWED_HOSTS

_ESEF_PRE_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<link:linkbase xmlns:link="http://www.xbrl.org/2003/linkbase" xmlns:xlink="http://www.w3.org/1999/xlink">
  <link:presentationLink xlink:type="extended" xlink:role="https://example.com/xbrl/role/all/ias_1_role-310000">
    <link:loc xlink:type="locator" xlink:href="ifrs.xsd#ifrs-full_IncomeStatementAbstract" xlink:label="root"/>
    <link:loc xlink:type="locator" xlink:href="ifrs.xsd#ifrs-full_NetInterestIncome" xlink:label="nii"/>
    <link:loc xlink:type="locator" xlink:href="ext.xsd#ext_NetTradingIncome" xlink:label="trading"/>
    <link:presentationArc xlink:type="arc" xlink:from="root" xlink:to="nii" order="1"/>
    <link:presentationArc xlink:type="arc" xlink:from="root" xlink:to="trading" order="2"/>
  </link:presentationLink>
  <link:presentationLink xlink:type="extended" xlink:role="https://example.com/xbrl/role/all/ias_1_role-310000">
    <link:loc xlink:type="locator" xlink:href="ifrs.xsd#ifrs-full_IncomeStatementAbstract" xlink:label="root2"/>
    <link:loc xlink:type="locator" xlink:href="ifrs.xsd#ifrs-full_OperatingIncome" xlink:label="opinc"/>
    <link:presentationArc xlink:type="arc" xlink:from="root2" xlink:to="opinc" order="3" preferredLabel="http://www.xbrl.org/2003/role/totalLabel"/>
  </link:presentationLink>
</link:linkbase>
"""

_ESEF_CAL_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<link:linkbase xmlns:link="http://www.xbrl.org/2003/linkbase" xmlns:xlink="http://www.w3.org/1999/xlink">
  <link:calculationLink xlink:type="extended" xlink:role="https://example.com/xbrl/role/all/ias_1_role-310000">
    <link:loc xlink:type="locator" xlink:href="ifrs.xsd#ifrs-full_OperatingIncome" xlink:label="opinc"/>
    <link:loc xlink:type="locator" xlink:href="ifrs.xsd#ifrs-full_NetInterestIncome" xlink:label="nii"/>
    <link:loc xlink:type="locator" xlink:href="ext.xsd#ext_NetTradingIncome" xlink:label="trading"/>
    <link:calculationArc xlink:type="arc" xlink:from="opinc" xlink:to="nii" order="1" weight="1.0"/>
    <link:calculationArc xlink:type="arc" xlink:from="opinc" xlink:to="trading" order="2" weight="1.0"/>
  </link:calculationLink>
</link:linkbase>
"""

_ESEF_LAB_EN_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<link:linkbase xmlns:link="http://www.xbrl.org/2003/linkbase" xmlns:xlink="http://www.w3.org/1999/xlink">
  <link:labelLink xlink:type="extended" xlink:role="http://www.xbrl.org/2003/role/link">
    <link:loc xlink:type="locator" xlink:href="ext.xsd#ext_NetTradingIncome" xlink:label="l_tr"/>
    <link:label xlink:type="resource" xlink:label="r_tr" xlink:role="http://www.xbrl.org/2003/role/label">Net trading income</link:label>
    <link:labelArc xlink:type="arc" xlink:from="l_tr" xlink:to="r_tr"/>
  </link:labelLink>
</link:linkbase>
"""

_ESEF_COMPACT_FACTS = [
    {
        "concept": "ifrs-full:NetInterestIncome",
        "period": "2024-01-01T00:00:00/2025-01-01T00:00:00",
        "unit": "iso4217:EUR",
        "value": 14_000_000_000.0,
        "decimals": -6,
    },
    {
        "concept": "ext:NetTradingIncome",
        "period": "2024-01-01T00:00:00/2025-01-01T00:00:00",
        "unit": "iso4217:EUR",
        "value": 2_000_000_000.0,
        "decimals": -6,
    },
    {
        "concept": "ifrs-full:OperatingIncome",
        "period": "2024-01-01T00:00:00/2025-01-01T00:00:00",
        "unit": "iso4217:EUR",
        "value": 16_000_000_000.0,
        "decimals": -6,
    },
]


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _range_zip_handler(zip_bytes: bytes):
    def _handle(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={
                    "Content-Length": str(len(zip_bytes)),
                    "Accept-Ranges": "bytes",
                },
            )
        rng = request.headers.get("Range")
        if rng and rng.startswith("bytes="):
            start_s, end_s = rng[6:].split("-", 1)
            start = int(start_s)
            end = int(end_s)
            return httpx.Response(
                206,
                headers={"Content-Range": f"bytes {start}-{end}/{len(zip_bytes)}"},
                content=zip_bytes[start : end + 1],
            )
        return httpx.Response(200, content=zip_bytes)

    return _handle


def test_fetch_remote_zip_entries_uses_range_and_respects_size_cap() -> None:
    zbytes = _make_zip_bytes(
        {
            "pkg/report.xhtml": b"x" * 200_000,
            "pkg/bank_pre.xml": _ESEF_PRE_XML,
            "pkg/bank_cal.xml": _ESEF_CAL_XML,
            "pkg/bank_lab-en.xml": _ESEF_LAB_EN_XML,
        }
    )

    async def _run() -> dict[str, bytes]:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_range_zip_handler(zbytes))
        ) as c:
            return await fetch_remote_zip_entries(
                c,
                "https://filings.xbrl.org/test/pkg.zip",
                lambda n: n.endswith(("_pre.xml", "_cal.xml", "_lab-en.xml")),
                allowed_hosts=ESEF_ALLOWED_HOSTS,
                resolver=lambda _h, _p: ["93.184.216.34"],
            )

    extracted = asyncio.run(_run())
    assert set(extracted.keys()) == {"pkg/bank_pre.xml", "pkg/bank_cal.xml", "pkg/bank_lab-en.xml"}
    assert extracted["pkg/bank_pre.xml"] == _ESEF_PRE_XML


def test_esef_multi_block_pre_merges_and_stitches_with_tieout() -> None:
    roles = discover_esef_primary_statement_roles(_ESEF_PRE_XML)
    assert "pnl" in roles

    tree = build_esef_statement_tree(
        fxo_id="549300SYNTH-2024-12-31-ESEF-IT-0",
        document_id="doc-eu-2024",
        filing_date="2025-03-10",
        period_end="2024-12-31",
        pre_xml=_ESEF_PRE_XML,
        cal_xml=_ESEF_CAL_XML,
        lab_xml=_ESEF_LAB_EN_XML,
        compact_facts=_ESEF_COMPACT_FACTS,
    )
    pnl = tree["statements"]["pnl"]
    concepts = [r["concept"] for r in pnl["rows"]]
    # Both presentationLink blocks merged (not overwritten by 2nd block!)
    assert concepts == [
        "ifrs-full:NetInterestIncome",
        "ext:NetTradingIncome",
        "ifrs-full:OperatingIncome",
    ]
    labels = {r["concept"]: r["label"] for r in pnl["rows"]}
    assert labels["ext:NetTradingIncome"] == "Net trading income"
    assert labels["ifrs-full:NetInterestIncome"] == "Net interest income"

    stitched = stitch_as_reported_statement([tree], statement="pnl", periodicity="annual")
    assert stitched["periods"] == ["FY2024"]
    assert stitched["period_meta"]["FY2024"]["tie_out"] == "pass"
    assert stitched["rows"][2]["values"]["FY2024"]["document_id"] == "doc-eu-2024"


def test_sync_esef_statement_trees_roundtrip(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite")
    cas = ContentAddressedStore(tmp_path / "cas")
    comp = CompanyTarget(
        source_key="synth-eu-bank",
        ticker="SEUB",
        name="Synthetic EU Bank",
        lei="549300SYNTH000000000",
    )
    store.upsert_company(comp)
    facts_bytes = json.dumps(_ESEF_COMPACT_FACTS).encode("utf-8")
    facts_sha = cas.put_bytes(facts_bytes)
    store.put_artifact(
        source_sha256=facts_sha,
        kind=ArtifactKind.FACTS_JSON,
        converter_id="esef-xbrl-json",
        converter_version="1.0.0",
        artifact_sha256=facts_sha,
        byte_size=len(facts_bytes),
    )
    fxo_id = "549300SYNTH000000000-2024-12-31-ESEF-IT-0"
    store.upsert_esef_json_cache(
        fxo_id, "synth-eu-bank", period_end="2024-12-31", facts_sha256=facts_sha, fact_count=3
    )
    store.upsert_document(
        DocumentRecord(
            document_id="doc-eu-2024",
            source_key="synth-eu-bank",
            adapter=SourceAdapter.ESEF_XBRL,
            external_id=fxo_id,
            form_type="ESEF",
            form_family=FormFamily.ANNUAL_REPORT,
            title="2024 Annual Report",
            filing_date="2025-03-10",
            period_end="2024-12-31",
            language="en",
            source_url="https://filings.xbrl.org/549300SYNTH/2024-12-31/report.html",
            source_sha256=facts_sha,
            source_mime="text/html",
            source_bytes=len(facts_bytes),
            refetchable=True,
        )
    )

    zbytes = _make_zip_bytes(
        {
            "pkg/bank_pre.xml": _ESEF_PRE_XML,
            "pkg/bank_cal.xml": _ESEF_CAL_XML,
            "pkg/bank_lab-en.xml": _ESEF_LAB_EN_XML,
        }
    )
    zip_handler = _range_zip_handler(zbytes)
    api_listing = {
        "data": [
            {
                "id": fxo_id,
                "attributes": {
                    "fxo_id": fxo_id,
                    "period_end": "2024-12-31",
                    "package_url": "/549300SYNTH000000000/2024-12-31/pkg.zip",
                },
            }
        ]
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/filings":
            return httpx.Response(200, json=api_listing)
        return zip_handler(request)

    written = asyncio.run(
        sync_esef_statement_trees_for_company(
            comp,
            store,
            cas,
            transport=httpx.MockTransport(_handler),
            resolver=lambda _h, _p: ["93.184.216.34"],
            min_interval_seconds=0.0,
        )
    )
    assert written == 1
    listed = store.list_filing_statement_trees("synth-eu-bank")
    assert len(listed) == 1
    assert listed[0]["document_id"] == "doc-eu-2024"
    assert listed[0]["statement_kinds"] == ["pnl"]


def test_sec_embedded_xsd_fallback_for_oracle_style_filings(tmp_path: Path) -> None:
    """When index.json lacks loose _pre/_cal/_lab.xml, parse embedded linkbases from *.xsd."""
    store = FilingsStore(tmp_path / "filings.sqlite")
    cas = ContentAddressedStore(tmp_path / "cas")
    comp = CompanyTarget(source_key="synth-db", ticker="SDB", name="Synthetic DB", sec_cik=1341439)
    store.upsert_company(comp)
    dummy_sha = cas.put_bytes(b"<html>10-Q</html>")
    store.upsert_document(
        DocumentRecord(
            document_id="doc-sdb-q1",
            source_key="synth-db",
            adapter=SourceAdapter.SEC_EDGAR,
            external_id="0001193125-26-389274:sdb-20260831.htm",
            form_type="10-Q",
            form_family=FormFamily.QUARTERLY_REPORT,
            title="10-Q (2026-08-31)",
            filing_date="2026-09-10",
            period_end="2026-08-31",
            language="en",
            source_url="https://www.sec.gov/Archives/edgar/data/1341439/000119312526389274/sdb-20260831.htm",
            source_sha256=dummy_sha,
            source_mime="text/html",
            source_bytes=17,
            refetchable=True,
        )
    )

    summary_xml = b"""<?xml version="1.0" encoding="utf-8"?>
<FilingSummary><MyReports><Report>
  <MenuCategory>Statements</MenuCategory>
  <ShortName>Condensed Consolidated Statements of Operations</ShortName>
  <Role>http://example.com/role/Ops</Role>
</Report></MyReports></FilingSummary>"""

    embedded_xsd = b"""<?xml version="1.0" encoding="utf-8"?>
<xsd:schema xmlns:xsd="http://www.w3.org/2001/XMLSchema"
            xmlns:link="http://www.xbrl.org/2003/linkbase"
            xmlns:xlink="http://www.w3.org/1999/xlink">
  <xsd:annotation><xsd:appinfo>
    <link:linkbase>
      <link:presentationLink xlink:type="extended" xlink:role="http://example.com/role/Ops">
        <link:loc xlink:type="locator" xlink:href="us-gaap.xsd#us-gaap_Revenues" xlink:label="rev"/>
        <link:loc xlink:type="locator" xlink:href="us-gaap.xsd#us-gaap_StatementOfIncomeAbstract" xlink:label="root"/>
        <link:presentationArc xlink:type="arc" xlink:from="root" xlink:to="rev" order="1"/>
      </link:presentationLink>
      <link:labelLink xlink:type="extended" xlink:role="http://www.xbrl.org/2003/role/link">
        <link:loc xlink:type="locator" xlink:href="us-gaap.xsd#us-gaap_Revenues" xlink:label="l_rev"/>
        <link:label xlink:type="resource" xlink:label="r_rev" xlink:role="http://www.xbrl.org/2003/role/label">Total revenues</link:label>
        <link:labelArc xlink:type="arc" xlink:from="l_rev" xlink:to="r_rev"/>
      </link:labelLink>
    </link:linkbase>
  </xsd:appinfo></xsd:annotation>
</xsd:schema>"""

    inst_xml = b"""<?xml version="1.0" encoding="utf-8"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:us-gaap="http://example.com/us-gaap/2025">
  <xbrli:context id="c1">
    <xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">0001341439</xbrli:identifier></xbrli:entity>
    <xbrli:period><xbrli:startDate>2026-06-01</xbrli:startDate><xbrli:endDate>2026-08-31</xbrli:endDate></xbrli:period>
  </xbrli:context>
  <xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>
  <us-gaap:Revenues contextRef="c1" unitRef="usd" decimals="-6">14900000000</us-gaap:Revenues>
</xbrli:xbrl>"""

    index_payload = {
        "directory": {
            "item": [
                {"name": "FilingSummary.xml"},
                {"name": "sdb-20260831.xsd"},
                {"name": "sdb-20260831_htm.xml"},
            ]
        }
    }
    responses = {
        "index.json": json.dumps(index_payload).encode("utf-8"),
        "FilingSummary.xml": summary_xml,
        "sdb-20260831.xsd": embedded_xsd,
        "sdb-20260831_htm.xml": inst_xml,
    }

    written = asyncio.run(
        sync_sec_statement_trees_for_company(
            comp,
            store,
            cas,
            user_agent="test-agent/1.0 (test@example.com)",
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, content=responses[req.url.path.rsplit("/", 1)[-1]])
            ),
            resolver=lambda _h, _p: ["93.184.216.34"],
            min_interval_seconds=0.0,
        )
    )
    assert written == 1
    listed = store.list_filing_statement_trees("synth-db")
    assert listed[0]["statement_kinds"] == ["pnl"]


def test_esef_non_english_label_linkbase_filtered_and_clean_english_fallback() -> None:
    """German-only _lab-de.xml must not leak German labels into English statements."""
    from filings_library.esef_statements import _esef_humanize_concept, _pick_esef_linkbases
    from filings_library.sec_statements import parse_label_linkbase

    pre_xml = b"""<?xml version="1.0" encoding="utf-8"?>
<link:linkbase xmlns:link="http://www.xbrl.org/2003/linkbase" xmlns:xlink="http://www.w3.org/1999/xlink">
  <link:presentationLink xlink:type="extended" xlink:role="https://example.com/xbrl/role/all/ias_1_role-310000">
    <link:loc xlink:type="locator" xlink:href="ifrs.xsd#ifrs-full_IncomeStatementAbstract" xlink:label="root"/>
    <link:loc xlink:type="locator" xlink:href="ifrs.xsd#ifrs-full_RevenueFromInterest" xlink:label="rev"/>
    <link:loc xlink:type="locator" xlink:href="ifrs.xsd#ifrs-full_InterestExpense" xlink:label="iexp"/>
    <link:loc xlink:type="locator" xlink:href="ext.xsd#ext_InterestExpensecalculatedatamortisedcost" xlink:label="ieff"/>
    <link:loc xlink:type="locator" xlink:href="ext.xsd#ext_NetInterestIncome" xlink:label="nii"/>
    <link:loc xlink:type="locator" xlink:href="ifrs-full.xsd#ifrs-full_FeeAndCommissionIncomeExpense" xlink:label="nfci"/>
    <link:presentationArc xlink:type="arc" xlink:from="root" xlink:to="rev" order="1"/>
    <link:presentationArc xlink:type="arc" xlink:from="root" xlink:to="iexp" order="2"/>
    <link:presentationArc xlink:type="arc" xlink:from="root" xlink:to="ieff" order="3"/>
    <link:presentationArc xlink:type="arc" xlink:from="root" xlink:to="nii" order="4"/>
    <link:presentationArc xlink:type="arc" xlink:from="root" xlink:to="nfci" order="5"/>
  </link:presentationLink>
</link:linkbase>
"""
    lab_de_xml = b"""<?xml version="1.0" encoding="utf-8"?>
<link:linkbase xmlns:link="http://www.xbrl.org/2003/linkbase" xmlns:xlink="http://www.w3.org/1999/xlink">
  <link:labelLink xlink:type="extended" xlink:role="http://www.xbrl.org/2003/role/link">
    <link:loc xlink:type="locator" xlink:href="ifrs.xsd#ifrs-full_InterestExpense" xlink:label="l_ie"/>
    <link:label xlink:type="resource" xlink:label="r_ie" xlink:role="http://www.xbrl.org/2003/role/label" xml:lang="de">Zinsaufwendungen</link:label>
    <link:labelArc xlink:type="arc" xlink:from="l_ie" xlink:to="r_ie"/>
    <link:loc xlink:type="locator" xlink:href="ext.xsd#ext_NetInterestIncome" xlink:label="l_nii"/>
    <link:label xlink:type="resource" xlink:label="r_nii" xlink:role="http://www.xbrl.org/2003/role/label" xml:lang="de">Nettozinsertrag</link:label>
    <link:labelArc xlink:type="arc" xlink:from="l_nii" xlink:to="r_nii"/>
  </link:labelLink>
</link:linkbase>
"""
    # _pick_esef_linkbases ignores non-English _lab-de.xml
    picked_pre, _, picked_lab = _pick_esef_linkbases(
        {"pkg/bank_pre.xml": pre_xml, "pkg/bank_lab-de.xml": lab_de_xml}
    )
    assert picked_pre == pre_xml
    assert picked_lab == b""

    # Even if a German linkbase is passed directly, lang="en" strips German labels
    assert parse_label_linkbase(lab_de_xml, lang="en") == {}

    facts = [
        {
            "concept": c,
            "period": "2025-01-01T00:00:00/2026-01-01T00:00:00",
            "unit": "iso4217:EUR",
            "value": float(i * 100_000_000),
            "decimals": -6,
        }
        for i, c in enumerate(
            [
                "ifrs-full:RevenueFromInterest",
                "ifrs-full:InterestExpense",
                "ext:InterestExpensecalculatedatamortisedcost",
                "ext:NetInterestIncome",
                "ifrs-full:FeeAndCommissionIncomeExpense",
            ],
            start=1,
        )
    ]
    tree = build_esef_statement_tree(
        fxo_id="529900SYNTH-2025-12-31-ESEF-AT-0",
        document_id="doc-de-2025",
        filing_date="2026-03-10",
        period_end="2025-12-31",
        pre_xml=pre_xml,
        cal_xml=b"",
        lab_xml=lab_de_xml,
        compact_facts=facts,
    )
    labels = {r["concept"]: r["label"] for r in tree["statements"]["pnl"]["rows"]}
    assert labels["ifrs-full:RevenueFromInterest"] == "Interest income"
    assert labels["ifrs-full:InterestExpense"] == "Interest expense"
    assert (
        labels["ext:InterestExpensecalculatedatamortisedcost"]
        == "Interest expense calculated at amortised cost"
    )
    assert labels["ext:NetInterestIncome"] == "Net interest income"
    assert labels["ifrs-full:FeeAndCommissionIncomeExpense"] == "Net fee and commission income"
    assert _esef_humanize_concept("ext:AdministrativeExpenses") == "Administrative expenses"
    assert _esef_humanize_concept("ext:TotalChangesOfAT1Capital") == "Total changes of AT1 capital"


def test_parse_label_linkbase_prefers_english_in_multilingual_xml() -> None:
    """When a single *_lab.xml declares German before English, lang='en' picks English."""
    from filings_library.sec_statements import parse_label_linkbase

    mixed_lab = b"""<?xml version="1.0" encoding="utf-8"?>
<link:linkbase xmlns:link="http://www.xbrl.org/2003/linkbase" xmlns:xlink="http://www.w3.org/1999/xlink">
  <link:labelLink xlink:type="extended" xlink:role="http://www.xbrl.org/2003/role/link">
    <link:loc xlink:type="locator" xlink:href="ext.xsd#ext_RiskCosts" xlink:label="l_rc"/>
    <link:label xlink:type="resource" xlink:label="r_rc_de" xlink:role="http://www.xbrl.org/2003/role/label" xml:lang="de">Risikokosten</link:label>
    <link:label xlink:type="resource" xlink:label="r_rc_en" xlink:role="http://www.xbrl.org/2003/role/label" xml:lang="en-GB">Risk costs</link:label>
    <link:labelArc xlink:type="arc" xlink:from="l_rc" xlink:to="r_rc_de"/>
    <link:labelArc xlink:type="arc" xlink:from="l_rc" xlink:to="r_rc_en"/>
  </link:labelLink>
</link:linkbase>
"""
    parsed = parse_label_linkbase(mixed_lab, lang="en")
    assert parsed == {"ext:RiskCosts": {"label": "Risk costs"}}


def test_sync_esef_probes_sibling_package_for_english_labels(tmp_path: Path) -> None:
    """Dual-package filers (e.g. PT-0 with _lab-pt.xml, PT-1 with _lab-en.xml) pull _lab-en.xml."""
    store = FilingsStore(tmp_path / "filings.sqlite")
    cas = ContentAddressedStore(tmp_path / "cas")
    comp = CompanyTarget(
        source_key="synth-dual-bank",
        ticker="SDBK",
        name="Synthetic Dual-Lang Bank",
        lei="JU1U6S0SYNTH00000000",
    )
    store.upsert_company(comp)
    facts_bytes = json.dumps(_ESEF_COMPACT_FACTS).encode("utf-8")
    facts_sha = cas.put_bytes(facts_bytes)
    store.put_artifact(
        source_sha256=facts_sha,
        kind=ArtifactKind.FACTS_JSON,
        converter_id="esef-xbrl-json",
        converter_version="1.0.0",
        artifact_sha256=facts_sha,
        byte_size=len(facts_bytes),
    )
    fxo_pt = "JU1U6S0SYNTH00000000-2025-12-31-ESEF-PT-0"
    fxo_en = "JU1U6S0SYNTH00000000-2025-12-31-ESEF-PT-1"
    store.upsert_esef_json_cache(
        fxo_pt, "synth-dual-bank", period_end="2025-12-31", facts_sha256=facts_sha, fact_count=3
    )
    store.upsert_document(
        DocumentRecord(
            document_id="doc-dual-2025",
            source_key="synth-dual-bank",
            adapter=SourceAdapter.ESEF_XBRL,
            external_id=fxo_pt,
            form_type="ESEF",
            form_family=FormFamily.ANNUAL_REPORT,
            title="2025 Annual Report",
            filing_date="2026-03-10",
            period_end="2025-12-31",
            language="pt",
            source_url="https://filings.xbrl.org/JU1U6S0SYNTH/2025-12-31/report-pt.xhtml",
            source_sha256=facts_sha,
            source_mime="application/xhtml+xml",
            source_bytes=len(facts_bytes),
            refetchable=True,
        )
    )
    lab_pt_xml = b"""<?xml version="1.0" encoding="utf-8"?>
<link:linkbase xmlns:link="http://www.xbrl.org/2003/linkbase" xmlns:xlink="http://www.w3.org/1999/xlink">
  <link:labelLink xlink:type="extended" xlink:role="http://www.xbrl.org/2003/role/link">
    <link:loc xlink:type="locator" xlink:href="ext.xsd#ext_NetTradingIncome" xlink:label="l_tr"/>
    <link:label xlink:type="resource" xlink:label="r_tr" xlink:role="http://www.xbrl.org/2003/role/label" xml:lang="pt">Resultados de negociacao</link:label>
    <link:labelArc xlink:type="arc" xlink:from="l_tr" xlink:to="r_tr"/>
  </link:labelLink>
</link:linkbase>
"""
    lab_en_custom = _ESEF_LAB_EN_XML.replace(b"Net trading income", b"Net trading and FX result")
    zip_pt = _make_zip_bytes(
        {
            "pkg/bank_pre.xml": _ESEF_PRE_XML,
            "pkg/bank_cal.xml": _ESEF_CAL_XML,
            "pkg/bank_lab-pt.xml": lab_pt_xml,
        }
    )
    zip_en = _make_zip_bytes(
        {
            "pkg/bank_pre.xml": _ESEF_PRE_XML,
            "pkg/bank_cal.xml": _ESEF_CAL_XML,
            "pkg/bank_lab-en.xml": lab_en_custom,
        }
    )
    h_pt = _range_zip_handler(zip_pt)
    h_en = _range_zip_handler(zip_en)
    api_listing = {
        "data": [
            {
                "id": fxo_pt,
                "attributes": {
                    "fxo_id": fxo_pt,
                    "period_end": "2025-12-31",
                    "report_url": "/JU1U6S0SYNTH/2025-12-31/pt/report-pt.xhtml",
                    "package_url": "/JU1U6S0SYNTH/2025-12-31/pkg-pt.zip",
                },
            },
            {
                "id": fxo_en,
                "attributes": {
                    "fxo_id": fxo_en,
                    "period_end": "2025-12-31",
                    "report_url": "/JU1U6S0SYNTH/2025-12-31/en/report-en.xhtml",
                    "package_url": "/JU1U6S0SYNTH/2025-12-31/pkg-en.zip",
                },
            },
        ]
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/filings":
            return httpx.Response(200, json=api_listing)
        if request.url.path.endswith("pkg-en.zip"):
            return h_en(request)
        return h_pt(request)

    written = asyncio.run(
        sync_esef_statement_trees_for_company(
            comp,
            store,
            cas,
            transport=httpx.MockTransport(_handler),
            resolver=lambda _h, _p: ["93.184.216.34"],
            min_interval_seconds=0.0,
        )
    )
    assert written == 1
    meta = store.get_filing_statement_tree("doc-dual-2025")
    assert meta is not None
    tree = json.loads(cas.get_bytes(str(meta["tree_sha256"])).decode("utf-8"))
    labels = {r["concept"]: r["label"] for r in tree["statements"]["pnl"]["rows"]}
    assert labels["ext:NetTradingIncome"] == "Net trading and FX result"


def test_esef_homoglyph_and_glued_typo_humanization() -> None:
    """Greek/Cyrillic homoglyphs and glued finance typos humanize cleanly to English."""
    from filings_library.esef_statements import _esef_humanize_concept

    # Greek capital Ο, Ε, Μ, Ι embedded in English QName
    assert (
        _esef_humanize_concept(
            "ext:AcquisitionDisposal\u039ff\u0395quity\u039cethod\u0399nvestments"
        )
        == "Acquisition disposal of equity method investments"
    )
    assert (
        _esef_humanize_concept("ext:InterestExpenscalculatedatamortisedcost")
        == "Interest expense calculated at amortised cost"
    )
    assert (
        _esef_humanize_concept("ext:EquityattributabletoownersoftheparentwithoutAT1")
        == "Equity attributable to owners of the parent without AT1"
    )


def test_pdf_balance_sheet_stops_at_untitled_equity_changes_page() -> None:
    """Landscape Statement of Changes in Equity without a title must not bleed into BS."""
    from filings_library.pdf_statements import _is_equity_changes_page

    equity_page = """<!-- page: 122 -->
120
Attributable to owners of the Company
Share      Share      Treasury    Capital   Statutory   Retained    Non-controlling
capital    premium    shares      reserve   reserve     earnings    interests     Total
Balance at January 1, 2024    2,968,845  26,005,585  (3,156,529)  1,100,624  184,215  26,856,882  398,216  55,122,454
Profit for the year                 —          —           —          —        —     9,352,608  116,347   9,468,955
"""
    normal_bs_page = """<!-- page: 121 -->
Consolidated Statement of Financial Position
At December 31, 2025
Current Liabilities               31/12/2025    31/12/2024
Trade payables                     1,200,000     1,100,000
Total equity                      55,000,000    50,000,000
"""
    assert _is_equity_changes_page(equity_page) is True
    assert _is_equity_changes_page(normal_bs_page) is False


def test_stitcher_merges_cross_year_renamed_concepts_with_unique_label() -> None:
    """Cross-year extension renames with identical unique English labels stitch into one row."""
    t_2022 = {
        "schema": 1,
        "source_method": "esef_xbrl",
        "document_id": "doc-2022",
        "form_type": "ESEF",
        "filing_date": "2023-03-15",
        "period_end": "2022-12-31",
        "statements": {
            "pnl": {
                "title": "Consolidated Income Statement",
                "unit": "EUR",
                "rows": [
                    {
                        "concept": "bank:NetInterestMargin",
                        "label": "Net interest margin",
                        "depth": 1,
                        "is_abstract": False,
                        "is_total": False,
                        "parent_concept": "",
                        "values": [
                            {
                                "start": "2022-01-01",
                                "end": "2022-12-31",
                                "duration": "12M",
                                "val": 9_500_000_000.0,
                                "unit": "EUR",
                            }
                        ],
                    }
                ],
                "calculations": [],
            }
        },
    }
    t_2021 = {
        "schema": 1,
        "source_method": "esef_xbrl",
        "document_id": "doc-2021",
        "form_type": "ESEF",
        "filing_date": "2022-03-15",
        "period_end": "2021-12-31",
        "statements": {
            "pnl": {
                "title": "Consolidated Income Statement",
                "unit": "EUR",
                "rows": [
                    {
                        "concept": "ext:MargineDiInteresse",
                        "label": "Net interest margin",
                        "depth": 1,
                        "is_abstract": False,
                        "is_total": False,
                        "parent_concept": "ifrs-full:ProfitLossAbstract",
                        "values": [
                            {
                                "start": "2021-01-01",
                                "end": "2021-12-31",
                                "duration": "12M",
                                "val": 7_900_000_000.0,
                                "unit": "EUR",
                            }
                        ],
                    }
                ],
                "calculations": [],
            }
        },
    }
    stitched = stitch_as_reported_statement([t_2022, t_2021], statement="pnl", periodicity="annual")
    assert len(stitched["rows"]) == 1
    assert set(stitched["rows"][0]["values"].keys()) == {"FY2022", "FY2021"}


def test_sync_esef_prunes_stale_sibling_tree_for_same_period(tmp_path: Path) -> None:
    """When a period has an up-to-date ESEF tree, stale sibling ESEF trees for that period are pruned."""
    from filings_library.esef_statements import ESEF_TREE_EXTRACTOR_VERSION

    store = FilingsStore(tmp_path / "filings.sqlite")
    cas = ContentAddressedStore(tmp_path / "cas")
    comp = CompanyTarget(
        source_key="synth-prune-bank",
        ticker="SPB",
        name="Synthetic Prune Bank",
        lei="JU1U6S0PRUNE00000000",
    )
    store.upsert_company(comp)
    facts_bytes = json.dumps(_ESEF_COMPACT_FACTS).encode("utf-8")
    facts_sha = cas.put_bytes(facts_bytes)
    fxo_en = "JU1U6S0PRUNE00000000-2024-12-31-ESEF-PT-1"
    fxo_pt = "JU1U6S0PRUNE00000000-2024-12-31-ESEF-PT-0"
    store.upsert_esef_json_cache(
        fxo_en, "synth-prune-bank", period_end="2024-12-31", facts_sha256=facts_sha, fact_count=3
    )
    for did, ext_id, lang in (("doc-en", fxo_en, "en"), ("doc-pt", fxo_pt, "pt")):
        store.upsert_document(
            DocumentRecord(
                document_id=did,
                source_key="synth-prune-bank",
                adapter=SourceAdapter.ESEF_XBRL,
                external_id=ext_id,
                form_type="ESEF",
                form_family=FormFamily.ANNUAL_REPORT,
                title="2024 Annual Report",
                filing_date="2025-03-10",
                period_end="2024-12-31",
                language=lang,
                source_url=f"https://filings.xbrl.org/test/{did}.xhtml",
                source_sha256=facts_sha,
                source_mime="application/xhtml+xml",
                source_bytes=len(facts_bytes),
                refetchable=True,
            )
        )
    new_tree_sha = cas.put_bytes(
        json.dumps(
            {"source_method": "esef_xbrl", "extractor_version": ESEF_TREE_EXTRACTOR_VERSION}
        ).encode("utf-8")
    )
    old_tree_sha = cas.put_bytes(
        json.dumps({"source_method": "esef_xbrl", "extractor_version": "2.0.1"}).encode("utf-8")
    )
    store.upsert_filing_statement_tree(
        document_id="doc-en",
        source_key="synth-prune-bank",
        accession=fxo_en,
        form_type="ESEF",
        filing_date="2025-03-10",
        period_end="2024-12-31",
        tree_sha256=new_tree_sha,
        statement_kinds=["pnl"],
    )
    store.upsert_filing_statement_tree(
        document_id="doc-pt",
        source_key="synth-prune-bank",
        accession=fxo_pt,
        form_type="ESEF",
        filing_date="2025-03-10",
        period_end="2024-12-31",
        tree_sha256=old_tree_sha,
        statement_kinds=["pnl"],
    )

    asyncio.run(
        sync_esef_statement_trees_for_company(
            comp,
            store,
            cas,
            transport=httpx.MockTransport(lambda _r: httpx.Response(500)),
            min_interval_seconds=0.0,
        )
    )
    remaining = [m["document_id"] for m in store.list_filing_statement_trees("synth-prune-bank")]
    assert remaining == ["doc-en"]


def test_sync_esef_says_which_statements_did_not_arrive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A package the index does not deliver is asked for again and then reported, not passed over."""
    monkeypatch.setattr("filings_library.esef_http.WAITS_BEFORE_REPEATING", (0.0, 0.0, 0.0))
    from filings_library.esef_statements import EsefPackageUnavailableError

    store = FilingsStore(tmp_path / "filings.sqlite")
    cas = ContentAddressedStore(tmp_path / "cas")
    comp = CompanyTarget(source_key="bank", ticker="B", name="B", lei="JU1U6S0PRUNE00000000")
    store.upsert_company(comp)
    facts = json.dumps(_ESEF_COMPACT_FACTS).encode("utf-8")
    fxo = "JU1U6S0PRUNE00000000-2025-12-31-ESEF-IT-0"
    store.upsert_esef_json_cache(
        fxo, "bank", period_end="2025-12-31", facts_sha256=cas.put_bytes(facts), fact_count=3
    )
    store.upsert_document(
        DocumentRecord(
            document_id="doc",
            source_key="bank",
            adapter=SourceAdapter.ESEF_XBRL,
            external_id=fxo,
            form_type="ESEF",
            form_family=FormFamily.ANNUAL_REPORT,
            title="2025 Annual Report",
            filing_date="2026-03-10",
            period_end="2025-12-31",
            language="it",
            source_url="https://filings.xbrl.org/test/doc.xhtml",
            source_sha256=cas.put_bytes(facts),
            source_mime="application/xhtml+xml",
            source_bytes=len(facts),
        )
    )
    package = {"fxo_id": fxo, "period_end": "2025-12-31", "package_url": "/x/report.zip"}
    asked: list[str] = []

    def index(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/filings":
            return httpx.Response(200, json={"data": [{"id": "1", "attributes": package}]})
        asked.append(request.url.path)
        raise httpx.ConnectError("closed", request=request)

    with pytest.raises(EsefPackageUnavailableError, match="2025-12-31"):
        asyncio.run(
            sync_esef_statement_trees_for_company(
                comp,
                store,
                cas,
                transport=httpx.MockTransport(index),
                resolver=lambda host, port: ["93.184.216.34"],
                min_interval_seconds=0.0,
            )
        )
    assert len(asked) == 4
    store.close()


def test_stored_reports_are_read_again_while_the_index_is_silent(tmp_path: Path) -> None:
    """A changed rule reaches the figures without the index, and siblings no longer compete."""
    from filings_library.esef_facts import sync_esef_json_for_company
    from filings_library.esef_listing import EsefIndexUnavailableError

    store = FilingsStore(tmp_path / "filings.sqlite")
    cas = ContentAddressedStore(tmp_path / "cas")
    comp = CompanyTarget(source_key="bank", ticker="B", name="B", lei="JU1U6S0PRUNE00000000")
    store.upsert_company(comp)
    year = "2025-01-01T00:00:00/2026-01-01T00:00:00"
    facts = [
        {"concept": f"ifrs-full:{name}", "period": year, "unit": "EUR", "value": v, "decimals": -6}
        for name, v in (("ProfitLoss", 70.0), ("ProfitLossAttributableToOwnersOfParent", 60.0))
    ]
    sha = cas.put_bytes(json.dumps(facts).encode())
    fxo = "JU1U6S0PRUNE00000000-2025-12-31-ESEF-FR-0"
    store.upsert_esef_json_cache(
        fxo, "bank", period_end="2025-12-31", facts_sha256=sha, fact_count=2
    )
    # A report of another year whose document was never stored has figures all the same.
    unstored = "JU1U6S0PRUNE00000000-2023-12-31-ESEF-FR-0"
    before = [{**f, "period": "2023-01-01T00:00:00/2024-01-01T00:00:00"} for f in facts]
    sha_before = cas.put_bytes(json.dumps(before).encode())
    store.upsert_esef_json_cache(
        unstored, "bank", period_end="2023-12-31", facts_sha256=sha_before, fact_count=2
    )
    for doc, external, period in (
        ("report", fxo, "2025-12-31"),
        ("other-language", "x", "2025-12-31"),
        ("year-before", "y", "2024-12-31"),
    ):
        store.upsert_document(
            DocumentRecord(
                document_id=doc,
                source_key="bank",
                adapter=SourceAdapter.ESEF_XBRL,
                external_id=external,
                form_type="ESEF",
                form_family=FormFamily.ANNUAL_REPORT,
                title="Annual Report",
                filing_date="2026-03-18",
                period_end=period,
                language="fr",
                source_url=f"https://filings.xbrl.org/test/{doc}.xhtml",
                source_sha256=sha,
                source_mime="application/xhtml+xml",
                source_bytes=10,
            )
        )
    earlier = {
        "source_key": "bank",
        "statement": "pnl",
        "metric_key": "net_income",
        "label": "Net Income",
        "fiscal_year": 2025,
        "fiscal_period": "FY",
        "period_end": "2025-12-31",
        "duration": "12M",
        "basis": "reported",
        "value": 70.0,
        "currency": "EUR",
        "tier": 1,
        "source_method": "esef_json",
        "concept": "ifrs-full:ProfitLoss",
    }
    store.upsert_financial_observations(
        [{**earlier, "document_id": doc} for doc in ("report", "other-language")]
        + [{**earlier, "document_id": "", "locator": f"esef:{fxo}"}]
        + [{**earlier, "document_id": "year-before", "fiscal_year": 2024, "value": 50.0}]
    )

    def silent(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("closed", request=request)

    with pytest.MonkeyPatch.context() as patch, pytest.raises(EsefIndexUnavailableError):
        patch.setattr("filings_library.esef_http.WAITS_BEFORE_REPEATING", ())
        asyncio.run(
            sync_esef_json_for_company(
                comp,
                store,
                cas,
                transport=httpx.MockTransport(silent),
                min_interval_seconds=0.0,
            )
        )
    left = {
        (o["document_id"], o["fiscal_year"], o["value"])
        for o in store.list_financial_observations("bank")
    }
    assert left == {("report", 2025, 60.0), ("year-before", 2024, 50.0), ("", 2023, 60.0)}
    store.close()
