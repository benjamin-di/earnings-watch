"""Fail-first tests for Slice B: iXBRL anchor index, locate-fact API, sources[], Databook cap, and XLSX hyperlinks."""

from __future__ import annotations

import io
from pathlib import Path

import openpyxl
from starlette.applications import Starlette
from starlette.testclient import TestClient

from filings_library.cas import ContentAddressedStore
from filings_library.extractor.html_ixbrl import extract_html_ixbrl, extract_ixbrl_fact_anchors
from filings_library.extractor.xlsx_extract import extract_xlsx
from filings_library.models import CompanyTarget, DocumentRecord, FormFamily, SourceAdapter
from filings_library.sec_statements import extract_statement_facts_from_instance_xml
from filings_library.service import FilingsService, StaticScopeResolver
from filings_library.statement_stitcher import stitch_as_reported_statement
from filings_library.store import FilingsStore
from filings_library.web_api import build_web_routes
from filings_library.xlsx_export import build_as_reported_xlsx, build_financials_xlsx


def test_ixbrl_anchor_index_maps_fact_id_and_concept_to_exact_table_cell() -> None:
    html = """<!doctype html>
    <html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL">
    <body>
      <ix:header><ix:hidden><ix:nonFraction id="f-hidden" name="us-gaap:Revenues" contextRef="c-1">999</ix:nonFraction></ix:hidden></ix:header>
      <h2>ITEM 1. BUSINESS</h2>
      <p>Total revenue was <ix:nonFraction id="f-narrative" name="us-gaap:Revenues" contextRef="c-2025" scale="6">402,836</ix:nonFraction> million.</p>
      <h2>ITEM 8. FINANCIAL STATEMENTS AND SUPPLEMENTARY DATA</h2>
      <table>
        <tr><th>Line Item</th><th colspan="2">2025</th><th colspan="2">2024</th></tr>
        <tr>
          <td>Revenues</td>
          <td>$</td>
          <td><ix:nonFraction id="f-rev-25" name="us-gaap:Revenues" contextRef="c-2025" scale="6">402,836</ix:nonFraction></td>
          <td>$</td>
          <td><ix:nonFraction id="f-rev-24" name="us-gaap:Revenues" contextRef="c-2024" scale="6">350,018</ix:nonFraction></td>
        </tr>
        <tr>
          <td>Cost of revenues</td>
          <td></td>
          <td><ix:nonFraction id="f-cor-25" name="us-gaap:CostOfRevenue" contextRef="c-2025" scale="6" sign="-">162,535</ix:nonFraction></td>
          <td></td>
          <td><ix:nonFraction id="f-cor-24" name="us-gaap:CostOfRevenue" contextRef="c-2024" scale="6" sign="-">146,306</ix:nonFraction></td>
        </tr>
      </table>
    </body></html>"""

    anchors = extract_ixbrl_fact_anchors(html)
    assert "f-hidden" not in anchors["by_id"]
    rev25 = anchors["by_id"]["f-rev-25"]
    assert rev25["section_locator"] == "item:8"
    assert rev25["table_idx"] == 0
    assert rev25["row_idx"] == 0
    assert rev25["col_idx"] == 1  # currency "$" column merged into value column
    assert rev25["printed_text"] == "402,836"
    assert rev25["scale"] == 6

    cor25 = anchors["by_id"]["f-cor-25"]
    assert cor25["row_idx"] == 1
    assert cor25["col_idx"] == 1
    assert cor25["sign"] == "-"

    # Concept lookup returns both narrative and primary-statement anchors
    by_concept = anchors["by_concept"]["us-gaap:Revenues"]
    assert len(by_concept) >= 2


def test_sec_instance_extractor_preserves_fact_id() -> None:
    inst = b"""<?xml version="1.0" encoding="UTF-8"?>
    <xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:us-gaap="http://example.com/us-gaap/2025">
      <xbrli:context id="c-2025">
        <xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">0001652044</xbrli:identifier></xbrli:entity>
        <xbrli:period><xbrli:startDate>2025-01-01</xbrli:startDate><xbrli:endDate>2025-12-31</xbrli:endDate></xbrli:period>
      </xbrli:context>
      <xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>
      <us-gaap:Revenues id="f-72" contextRef="c-2025" unitRef="usd" decimals="-6">402836000000</us-gaap:Revenues>
    </xbrli:xbrl>"""
    facts = extract_statement_facts_from_instance_xml(inst, {"us-gaap:Revenues"})
    assert facts["us-gaap:Revenues"][0]["fact_id"] == "f-72"
    assert facts["us-gaap:Revenues"][0]["context_ref"] == "c-2025"


def test_xlsx_extract_aligns_80_column_cap_with_databook_statements() -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Group"
    ws.append([f"Col{i}" for i in range(65)])
    ws.append(["Total revenues", *[100 + i for i in range(64)]])
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()

    extracted = extract_xlsx(buf.getvalue())
    group_sec = next(s for s in extracted.sections if s.locator == "section:sheet-group")
    assert "Col64" in group_sec.markdown
    assert not any("truncated at 50 columns" in w for w in extracted.warnings)


def test_stitcher_emits_sources_array_and_fact_id() -> None:
    trees = [
        {
            "schema": 1,
            "accession": "acc-2025",
            "document_id": "doc-10k-2025",
            "form_type": "10-K",
            "filing_date": "2026-02-05",
            "period_end": "2025-12-31",
            "statements": {
                "pnl": {
                    "role": "http://example.com/pnl",
                    "title": "Consolidated Statements of Income",
                    "unit": "USD",
                    "source_scale": 1_000_000,
                    "rows": [
                        {
                            "concept": "us-gaap:Revenues",
                            "label": "Revenues",
                            "depth": 0,
                            "is_abstract": False,
                            "is_total": False,
                            "parent_concept": "",
                            "values": [
                                {
                                    "start": "2025-01-01",
                                    "end": "2025-12-31",
                                    "duration": "12M",
                                    "val": 402_836_000_000.0,
                                    "unit": "USD",
                                    "fact_id": "f-72",
                                },
                                {
                                    "start": "2024-01-01",
                                    "end": "2024-12-31",
                                    "duration": "12M",
                                    "val": 350_018_000_000.0,
                                    "unit": "USD",
                                    "fact_id": "f-73",
                                },
                            ],
                        }
                    ],
                    "calculations": [],
                }
            },
        }
    ]
    stitched = stitch_as_reported_statement(trees, statement="pnl", periodicity="annual")
    fy25 = stitched["rows"][0]["values"]["FY2025"]
    fy24 = stitched["rows"][0]["values"]["FY2024"]
    assert fy25["fact_id"] == "f-72"
    assert len(fy25["sources"]) == 1
    assert fy25["sources"][0]["document_id"] == "doc-10k-2025"
    assert fy25["sources"][0]["fact_id"] == "f-72"
    assert fy25["sources"][0]["is_comparative"] is False
    assert fy24["sources"][0]["is_comparative"] is True


def test_xlsx_export_embeds_viewer_hyperlinks() -> None:
    std_payload = {
        "name": "Synth Corp",
        "ticker": "SYNT",
        "template": "corporate",
        "periods": ["FY2025"],
        "period_meta": {"FY2025": {"period_end": "2025-12-31"}},
        "statements": {
            "pnl": [
                {
                    "key": "revenue",
                    "label": "Revenue",
                    "unit": "USD",
                    "values": {
                        "FY2025": {
                            "val": 402_836_000_000.0,
                            "unit": "USD",
                            "document_id": "doc-10k-2025",
                            "locator": "item:8",
                            "end": "2025-12-31",
                        }
                    },
                }
            ]
        },
        "checks": [],
    }
    raw_std = build_financials_xlsx(
        "Synth Corp", "SYNT", std_payload, public_base_url="https://example.com"
    )
    wb = openpyxl.load_workbook(io.BytesIO(raw_std))
    ws = wb["Statements"]
    rev_cell = ws.cell(row=4, column=3)
    assert rev_cell.hyperlink is not None
    assert rev_cell.hyperlink.target == "https://example.com/d/doc-10k-2025?loc=item%3A8"
    wb.close()

    ar_by_stmt = {
        "pnl": {
            "title": "Consolidated Statements of Income",
            "scale_label": "$ in millions",
            "periods": ["FY2025"],
            "period_meta": {"FY2025": {"period_end": "2025-12-31"}},
            "rows": [
                {
                    "concept": "us-gaap:Revenues",
                    "label": "Revenues",
                    "depth": 0,
                    "is_abstract": False,
                    "is_total": False,
                    "values": {
                        "FY2025": {
                            "val": 402_836_000_000.0,
                            "document_id": "doc-10k-2025",
                            "locator": "item:8",
                        }
                    },
                }
            ],
            "checks": [],
        }
    }
    raw_ar = build_as_reported_xlsx(
        "Synth Corp", "SYNT", ar_by_stmt, public_base_url="https://example.com"
    )
    wb2 = openpyxl.load_workbook(io.BytesIO(raw_ar))
    ws2 = wb2["Income Statement"]
    ar_cell = ws2.cell(row=3, column=3)
    assert ar_cell.hyperlink is not None
    assert ar_cell.hyperlink.target == "https://example.com/d/doc-10k-2025?loc=item%3A8"
    wb2.close()


def test_locate_fact_api_resolves_ixbrl_and_databook_float_tolerance(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.db")
    cas = ContentAddressedStore(tmp_path / "cas")
    store.upsert_company(CompanyTarget(source_key="synth-co", name="Synth Co", ticker="SYNT"))

    # 1. iXBRL SEC document
    ixbrl_bytes = b"""<!doctype html>
    <html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"><body>
      <h2>ITEM 1. BUSINESS</h2><p>Overview paragraph.</p>
      <h2>ITEM 8. FINANCIAL STATEMENTS</h2>
      <table>
        <tr><th>Line Item</th><th>2025</th></tr>
        <tr><td>Revenues</td><td><ix:nonFraction id="f-72" name="us-gaap:Revenues" contextRef="c-25" scale="6">402,836</ix:nonFraction></td></tr>
      </table>
    </body></html>"""
    ix_sha = cas.put_bytes(ixbrl_bytes)
    ix_ext = extract_html_ixbrl(ixbrl_bytes)
    store.upsert_document(
        DocumentRecord(
            document_id="doc-sec-1",
            source_key="synth-co",
            adapter=SourceAdapter.SEC_EDGAR,
            external_id="0001-26-0001:s.htm",
            form_type="10-K",
            form_family=FormFamily.ANNUAL_REPORT,
            title="10-K",
            filing_date="2026-02-05",
            period_end="2025-12-31",
            language="en",
            source_url="https://www.sec.gov/Archives/edgar/data/1/s.htm",
            source_sha256=ix_sha,
            source_mime="text/html",
            source_bytes=len(ixbrl_bytes),
            refetchable=True,
        )
    )
    store.replace_sections("doc-sec-1", ix_ext.sections)

    # 2. Databook document with 15-digit Excel float in Markdown
    db_md = "## Group\n\n| €m | FY 2025 | FY 2024 |\n| --- | --- | --- |\n| Total underlying revenues | 12282.81877362565 | 11159.865068407269 |\n"
    db_sha = cas.put_bytes(db_md.encode("utf-8"))
    from filings_library.models import ExtractedSection

    store.upsert_document(
        DocumentRecord(
            document_id="doc-db-1",
            source_key="synth-co",
            adapter=SourceAdapter.EARNINGS_WATCH,
            external_id="db-1",
            form_type="databook",
            form_family=FormFamily.DATABOOK,
            title="Databook",
            filing_date="2026-11-01",
            period_end="2025-12-31",
            language="en",
            source_url="https://example.com/db.xlsx",
            source_sha256=db_sha,
            source_mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            source_bytes=len(db_md),
            refetchable=False,
        )
    )
    store.replace_sections(
        "doc-db-1",
        [
            ExtractedSection(
                locator="section:sheet-group",
                title="Group",
                ordinal=1,
                markdown=db_md,
                ocr_used=False,
            )
        ],
    )

    service = FilingsService(store, cas, StaticScopeResolver({"alice": {"synth-co"}}))
    routes = build_web_routes(
        service,
        public_base_url="https://example.com",
        web_auth_resolver=lambda req: (
            {"sub": req.headers["x-test-user"]} if "x-test-user" in req.headers else None
        ),
    )
    client = TestClient(Starlette(routes=routes))

    # Auth check
    assert client.get("/api/documents/doc-sec-1/locate-fact").status_code == 401

    # iXBRL resolve via /section?locate=1 (edge-allowlisted path) and /locate-fact
    r1 = client.get(
        "/api/documents/doc-sec-1/section?locate=1&fact_id=f-72&concept=us-gaap:Revenues&val=402836000000",
        headers={"x-test-user": "alice"},
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["locator"] == "item:8"
    assert d1["table_idx"] == 0
    assert d1["row_idx"] == 0
    assert d1["col_idx"] == 1
    assert d1["printed_text"] == "402,836"
    assert d1["confidence"] == "exact"

    # Databook resolve with float rounding tolerance (12282.8188 vs 12282.81877362565)
    r2 = client.get(
        "/api/documents/doc-db-1/section?locate=1&locator=section:sheet-group&label=Total%20underlying%20revenues&printed_value=12282.8188&val=12282818773.63&source_scale=1000000",
        headers={"x-test-user": "alice"},
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["locator"] == "section:sheet-group"
    assert d2["table_idx"] == 0
    assert d2["row_idx"] == 0
    assert d2["col_idx"] == 1
    assert d2["printed_text"] == "12282.81877362565"
    assert d2["confidence"] == "exact"


def test_locate_fact_div_based_esef_resolves_chunk_and_period_year(tmp_path: Path) -> None:
    """Div-based ESEF XHTML (no <table>) resolves exact virtual chunk #pN and FY2024 vs FY2025."""
    import json
    import subprocess

    from starlette.applications import Starlette
    from starlette.testclient import TestClient

    from filings_library.cas import ContentAddressedStore
    from filings_library.models import CompanyTarget, DocumentRecord, ExtractedSection
    from filings_library.service import FilingsService, StaticScopeResolver
    from filings_library.store import FilingsStore
    from filings_library.web_api import build_web_routes

    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    store.upsert_company(CompanyTarget(source_key="synth-bank", name="Synth Bank", ticker="SYBK"))

    esef_html = b"""<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"><body>
      <div><div><p>Annual Financial Report 2025 Cover</p></div></div>
      <div><div>
        <div>Expense similar to interest expense</div>
        <div><ix:nonFraction id="f-cy" name="ban:ExpenseSimilarToInterestExpense" contextRef="CY2025YTD" scale="3">242</ix:nonFraction></div>
        <div><ix:nonFraction id="f-py" name="ban:ExpenseSimilarToInterestExpense" contextRef="PY2024YTD" scale="3">1,289</ix:nonFraction></div>
      </div></div>
    </body></html>"""
    esef_sha = cas.put_bytes(esef_html)
    store.upsert_document(
        DocumentRecord(
            document_id="doc-esef-div",
            source_key="synth-bank",
            adapter="esef_xbrl",
            external_id="esef-2025",
            form_type="ESEF-AR",
            form_family="annual_report",
            title="Synth Bank ESEF Annual Report 2025",
            filing_date="2026-04-01",
            period_end="2025-12-31",
            source_url="https://example.com/esef.xhtml",
            source_sha256=esef_sha,
            source_mime="text/html",
            source_bytes=len(esef_html),
            converter_id="html",
            converter_version="1",
        )
    )
    # Build a large section (> LARGE_SECTION_CHUNK_THRESHOLD) so expand_sections_for_reader chunks it
    cover_pad = ("Annual Financial Report 2025 filler paragraph.\n\n" * 1200).strip()
    stmt_block = (
        "Consolidated Income Statement\n\n"
        "Expense similar to interest expense\n\n"
        "8\n\n"
        "( 242 ) ( 1,289 )\n\n"
        "Net interest income 730,511 821,464"
    )
    store.replace_sections(
        "doc-esef-div",
        [
            ExtractedSection(
                locator="section:document",
                title="Document",
                ordinal=0,
                markdown=f"{cover_pad}\n\n{stmt_block}",
                ocr_used=False,
            )
        ],
    )

    service = FilingsService(store, cas, StaticScopeResolver({"alice": {"synth-bank"}}))
    routes = build_web_routes(
        service,
        public_base_url="https://example.com",
        web_auth_resolver=lambda req: (
            {"sub": req.headers["x-test-user"]} if "x-test-user" in req.headers else None
        ),
    )
    client = TestClient(Starlette(routes=routes))

    r_fy24 = client.get(
        "/api/documents/doc-esef-div/section",
        params={
            "locate": "1",
            "concept": "ban:ExpenseSimilarToInterestExpense",
            "period": "FY2024",
        },
        headers={"x-test-user": "alice"},
    )
    assert r_fy24.status_code == 200
    d_fy24 = r_fy24.json()
    assert d_fy24["printed_text"] == "1,289"
    assert d_fy24["locator"].startswith("section:document#p")
    assert d_fy24["locator"] != "section:document#p1"

    # Verify renderMarkdown highlights the non-table paragraph token with <mark class="proof-hit">
    app_js = Path(__file__).resolve().parents[2] / "src/filings_library/web_static/assets/app.js"
    script = f"""
    import {{ renderMarkdown }} from {json.dumps(app_js.as_uri())};
    const md = {json.dumps(stmt_block)};
    const html = renderMarkdown(md, "", "Document", {{
      highlightTarget: {{
        label: "Expense similar to interest expense",
        printedValue: "1,289",
        val: -1289000,
        sourceScale: 1000,
      }},
    }});
    if (!html.includes('<mark class="proof-hit">1,289</mark>')) {{
      throw new Error("missing proof-hit highlight in paragraph markdown: " + html);
    }}
    console.log("OK");
    """
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script], capture_output=True, text=True
    )
    assert proc.returncode == 0, f"node failed: {proc.stderr}"
    assert "OK" in proc.stdout


def test_extract_ixbrl_fact_anchors_fast_path_for_large_esef() -> None:
    """Large ESEF XHTML uses regex fast-path without BeautifulSoup DOM bloat and skips ix:hidden."""
    html = b"""<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"><body>
      <ix:hidden>
        <ix:nonFraction id="f-hidden" name="ifrs-full:Revenue" contextRef="CY2025">999</ix:nonFraction>
      </ix:hidden>
      <div><ix:nonFraction id="f-cy" name="ifrs-full:Revenue" contextRef="CY2025" scale="6"><span>12,345</span></ix:nonFraction></div>
      <div><ix:nonFraction id="f-py" name="ifrs-full:Revenue" contextRef="PY2024" scale="6" sign="-">11,000</ix:nonFraction></div>
    </body></html>"""
    anchors = extract_ixbrl_fact_anchors(html, fast_threshold_bytes=1)
    assert "f-hidden" not in anchors["by_id"]
    assert anchors["by_id"]["f-cy"]["printed_text"] == "12,345"
    assert anchors["by_id"]["f-cy"]["scale"] == 6
    assert anchors["by_id"]["f-py"]["context_ref"] == "PY2024"
    assert anchors["by_id"]["f-py"]["sign"] == "-"
    assert len(anchors["by_concept"]["ifrs-full:Revenue"]) == 2


def test_locate_fact_european_dot_thousands_and_renamed_qname(tmp_path: Path) -> None:
    """European dot-thousands (e.g. 10.183 at scale=6 -> 10,183,000,000) resolves renamed ESEF QNames."""
    from starlette.applications import Starlette
    from starlette.testclient import TestClient

    from filings_library.cas import ContentAddressedStore
    from filings_library.models import CompanyTarget, DocumentRecord, ExtractedSection
    from filings_library.service import FilingsService, StaticScopeResolver
    from filings_library.store import FilingsStore
    from filings_library.web_api import build_web_routes

    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    store.upsert_company(CompanyTarget(source_key="eu-bank", name="EU Bank", ticker="EUBK"))

    esef_html = b"""<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"><body>
      <div><ix:nonFraction id="f-1" name="ext:InteressiAttiviEProventiAssimilati" contextRef="c_0" scale="6">10.473</ix:nonFraction></div>
      <div><ix:nonFraction id="f-2" name="ext:InteressiAttiviEProventiAssimilati" contextRef="c_3" scale="6">10.183</ix:nonFraction></div>
    </body></html>"""
    esef_sha = cas.put_bytes(esef_html)
    store.upsert_document(
        DocumentRecord(
            document_id="doc-eu-dot",
            source_key="eu-bank",
            adapter="esef_xbrl",
            external_id="esef-2020",
            form_type="ESEF-AR",
            form_family="annual_report",
            title="EU Bank ESEF Annual Report",
            filing_date="2021-04-01",
            period_end="2020-12-31",
            source_url="https://example.com/eu.xhtml",
            source_sha256=esef_sha,
            source_mime="text/html",
            source_bytes=len(esef_html),
            converter_id="html",
            converter_version="1",
        )
    )
    cover = ("Annual Report cover filler.\n\n" * 2000).strip()
    stmt = "Consolidated income statement\n\nInterest income and similar revenues 10.473 10.183"
    store.replace_sections(
        "doc-eu-dot",
        [
            ExtractedSection(
                locator="section:document",
                title="Document",
                ordinal=0,
                markdown=f"{cover}\n\n{stmt}",
                ocr_used=False,
            )
        ],
    )

    service = FilingsService(store, cas, StaticScopeResolver({"alice": {"eu-bank"}}))
    routes = build_web_routes(
        service,
        public_base_url="https://example.com",
        web_auth_resolver=lambda req: (
            {"sub": req.headers["x-test-user"]} if "x-test-user" in req.headers else None
        ),
    )
    client = TestClient(Starlette(routes=routes))

    r = client.get(
        "/api/documents/doc-eu-dot/section",
        params={
            "locate": "1",
            "concept": "isp:InterestIncomeAndSimilarRevenues",
            "label": "Interest income and similar revenues",
            "val": "10183000000",
            "period": "FY2020",
            "period_end": "2020-12-31",
        },
        headers={"x-test-user": "alice"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["confidence"] == "exact"
    assert body["printed_text"] == "10.183"
    assert body["locator"].startswith("section:document#p")
    assert body["locator"] != "section:document#p1"
