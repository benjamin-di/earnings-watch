"""Tests for Slice C: form_family observation ranking + visual PDF page proof & CropBox bboxes."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from starlette.testclient import TestClient

from filings_library.cas import ContentAddressedStore
from filings_library.financials import select_winning_observations
from filings_library.models import (
    ArtifactKind,
    CompanyTarget,
    DocumentRecord,
    ExtractedSection,
    FormFamily,
    SourceAdapter,
)
from filings_library.pdf_proof import (
    PDF_PROOF_VERSION,
    bbox_converter_id,
    locate_pdf_bbox,
    normalize_poppler_bbox_to_cropbox,
    parse_bbox_layout_xml,
    webp_converter_id,
)
from filings_library.service import FilingsService
from filings_library.store import FilingsStore
from filings_library.web_api import build_web_routes


def test_observation_rank_prefers_annual_report_over_later_quarterly_comparative() -> None:
    """Audited annual_report beats later results_release comparative column; later AR restatement wins."""
    obs = [
        {
            "source_key": "acme-hk",
            "statement": "bs",
            "metric_key": "stockholders_equity",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": 80_247_714_000.0,
            "tier": 2,
            "verification_status": "verified",
            "decimals": 0,
            "filed_date": "2026-10-26",
            "form_family": "results_release",
            "document_id": "doc_q3_2026",
            "locator": "page:10",
        },
        {
            "source_key": "acme-hk",
            "statement": "bs",
            "metric_key": "stockholders_equity",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": 80_247_714_000.0,
            "tier": 2,
            "verification_status": "verified",
            "decimals": 0,
            "filed_date": "2026-04-01",
            "form_family": "annual_report",
            "document_id": "doc_ar_2025",
            "locator": "page:121",
        },
    ]
    winners = select_winning_observations(obs)
    key = ("bs", "stockholders_equity", 2025, "FY", "instant", "reported")
    assert winners[key]["document_id"] == "doc_ar_2025"
    assert winners[key]["locator"] == "page:121"

    # A later audited Annual Report restatement still wins over the earlier Annual Report
    obs.append(
        {
            **obs[1],
            "filed_date": "2027-04-02",
            "document_id": "doc_ar_2026",
            "locator": "page:125",
            "value": 80_300_000_000.0,
        }
    )
    winners2 = select_winning_observations(obs)
    assert winners2[key]["document_id"] == "doc_ar_2026"


def test_store_list_financial_observations_joins_form_family(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    store.upsert_company(CompanyTarget(source_key="acme-hk", name="Acme HK", ticker="1234.HK"))
    for doc_id, fam, filed, loc in (
        ("doc_ar_2025", FormFamily.ANNUAL_REPORT, "2026-04-01", "page:121"),
        ("doc_q3_2026", FormFamily.RESULTS_RELEASE, "2026-10-26", "page:10"),
    ):
        store.upsert_document(
            DocumentRecord(
                document_id=doc_id,
                source_key="acme-hk",
                adapter=SourceAdapter.HKEXNEWS,
                external_id=doc_id,
                form_type=str(fam),
                form_family=fam,
                title=doc_id,
                filing_date=filed,
                period_end="2025-12-31",
                source_url="https://example.com/filing.pdf",
                source_sha256="a" * 64,
                source_mime="application/pdf",
                source_bytes=1024,
                converter_id="pdf",
                converter_version="1",
            )
        )
        store.replace_financial_observations_for_document(
            doc_id,
            "pdf_tree",
            [
                {
                    "source_key": "acme-hk",
                    "statement": "bs",
                    "metric_key": "stockholders_equity",
                    "label": "Total Equity",
                    "fiscal_year": 2025,
                    "fiscal_period": "FY",
                    "period_end": "2025-12-31",
                    "duration": "instant",
                    "basis": "reported",
                    "value": 80_247_714_000.0,
                    "currency": "CNY",
                    "scale": 1000,
                    "decimals": 0,
                    "document_id": doc_id,
                    "locator": loc,
                    "tier": 2,
                    "source_method": "pdf_tree",
                    "verification_status": "verified",
                    "filed_date": filed,
                }
            ],
        )

    listed = store.list_financial_observations("acme-hk")
    by_doc = {r["document_id"]: r["form_family"] for r in listed}
    assert by_doc == {"doc_ar_2025": "annual_report", "doc_q3_2026": "results_release"}

    winners = select_winning_observations(listed)
    key = ("bs", "stockholders_equity", 2025, "FY", "instant", "reported")
    assert winners[key]["document_id"] == "doc_ar_2025"


def test_cropbox_normalization_eliminates_vertical_drift() -> None:
    """Reproduces the real MiniMax 24.1pt/24.2pt CropBox vs MediaBox offset."""
    mediabox = (0.0, 0.0, 595.0, 842.0)
    cropbox = (0.0, 24.1, 595.0, 817.8)  # top_crop = 24.2pt, visible height = 793.7pt
    # A word sitting at yMin=100..112 in Poppler MediaBox space sits at (100 - 24.2) / 793.7 in CropBox
    norm = normalize_poppler_bbox_to_cropbox(
        400.0, 100.0, 480.0, 112.0, mediabox=mediabox, cropbox=cropbox
    )
    assert norm is not None
    nx0, ny0, nx1, ny1 = norm
    assert abs(ny0 - ((100.0 - 24.2) / 793.7)) < 0.001
    assert abs(ny1 - ((112.0 - 24.2) / 793.7)) < 0.001
    assert abs(nx0 - (400.0 / 595.0)) < 0.001
    assert abs(nx1 - (480.0 / 595.0)) < 0.001


def test_locate_pdf_bbox_disambiguates_duplicate_tokens_by_label_and_year() -> None:
    """Duplicate numbers across rows and columns resolve to the exact row & period column."""
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <html xmlns="http://www.w3.org/1999/xhtml">
      <body>
        <doc>
          <page width="600" height="800">
            <word xMin="380" yMin="80" xMax="420" yMax="92">2025</word>
            <word xMin="480" yMin="80" xMax="520" yMax="92">2024</word>
            <word xMin="50" yMin="200" xMax="120" yMax="212">Revenue</word>
            <word xMin="370" yMin="200" xMax="430" yMax="212">45,456,166</word>
            <word xMin="470" yMin="200" xMax="530" yMax="212">45,456,166</word>
            <word xMin="50" yMin="260" xMax="120" yMax="272">Cost</word>
            <word xMin="125" yMin="260" xMax="150" yMax="272">of</word>
            <word xMin="155" yMin="260" xMax="200" yMax="272">sales</word>
            <word xMin="370" yMin="260" xMax="430" yMax="272">(24,077,056)</word>
            <word xMin="50" yMin="320" xMax="140" yMax="332">Other</word>
            <word xMin="370" yMin="320" xMax="430" yMax="332">45,456,166</word>
          </page>
        </doc>
      </body>
    </html>
    """
    idx = parse_bbox_layout_xml(xml, page=117)
    res_2025 = locate_pdf_bbox(
        idx,
        label="Revenue",
        printed_value="45,456,166",
        target_val=45_456_166_000.0,
        source_scale=1000.0,
        period_end="2025-12-31",
    )
    assert res_2025["confidence"] == "exact"
    assert res_2025["bbox"] is not None
    # Should pick Revenue 2025 column (x ~ 0.617..0.717, y ~ 0.25)
    assert 0.60 <= res_2025["bbox"]["x"] <= 0.63
    assert 0.24 <= res_2025["bbox"]["y"] <= 0.26

    res_2024 = locate_pdf_bbox(
        idx,
        label="Revenue",
        printed_value="45,456,166",
        target_val=45_456_166_000.0,
        source_scale=1000.0,
        period_end="2024-12-31",
    )
    assert res_2024["confidence"] == "exact"
    assert res_2024["bbox"] is not None
    # Should pick Revenue 2024 column (x ~ 0.783..0.883)
    assert 0.77 <= res_2024["bbox"]["x"] <= 0.80


def test_web_api_serves_webp_page_image_and_bbox_on_allowlisted_paths(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    store.upsert_company(CompanyTarget(source_key="acme-hk", name="Acme HK", ticker="1234.HK"))

    raw_pdf_sha = cas.put_bytes(b"%PDF-1.4\n%fake\n")
    webp_bytes = b"RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    webp_sha = cas.put_bytes(webp_bytes)
    bbox_payload = {
        "v": 1,
        "page": 117,
        "w": 600.0,
        "h": 800.0,
        "words": [
            ["2025", 0.63, 0.10, 0.70, 0.12],
            ["Revenue", 0.08, 0.25, 0.20, 0.27],
            ["45,456,166", 0.62, 0.25, 0.72, 0.27],
        ],
    }
    bbox_sha = cas.put_bytes(json.dumps(bbox_payload).encode("utf-8"))

    store.upsert_document(
        DocumentRecord(
            document_id="doc_pdf_117",
            source_key="acme-hk",
            adapter=SourceAdapter.HKEXNEWS,
            external_id="hkex-117",
            form_type="Annual Report",
            form_family=FormFamily.ANNUAL_REPORT,
            title="2025 Annual Report",
            filing_date="2026-04-01",
            period_end="2025-12-31",
            source_url="https://example.com/ar2025.pdf",
            source_sha256=raw_pdf_sha,
            source_mime="application/pdf",
            source_bytes=16,
            converter_id="pdf",
            converter_version="1",
        )
    )
    store.replace_sections(
        "doc_pdf_117",
        [
            ExtractedSection(
                locator="page:117",
                title="Page 117",
                ordinal=0,
                markdown="Revenue    45,456,166",
                ocr_used=False,
            )
        ],
    )
    store.put_artifact(
        source_sha256=raw_pdf_sha,
        kind=ArtifactKind.PDF_PAGE_WEBP,
        converter_id=webp_converter_id(117),
        converter_version=PDF_PROOF_VERSION,
        artifact_sha256=webp_sha,
        byte_size=len(webp_bytes),
    )
    store.put_artifact(
        source_sha256=raw_pdf_sha,
        kind=ArtifactKind.PDF_PAGE_BBOX,
        converter_id=bbox_converter_id(117),
        converter_version=PDF_PROOF_VERSION,
        artifact_sha256=bbox_sha,
        byte_size=len(json.dumps(bbox_payload)),
    )

    class _StubScope:
        async def allowed_source_keys(self, person: str) -> set[str]:
            return {"acme-hk"}

    service = FilingsService(store=store, cas=cas, scope_resolver=_StubScope())
    from starlette.applications import Starlette

    routes = build_web_routes(
        service,
        web_auth_resolver=lambda _req: {"sub": "tester", "name": "Tester"},
        public_base_url="https://example.com",
    )
    client = TestClient(Starlette(routes=routes))

    # 1. /section?locate=1 returns bbox + allowlisted /raw?page=117&format=webp URL
    r = client.get(
        "/api/documents/doc_pdf_117/section",
        params={
            "locate": "1",
            "locator": "page:117",
            "label": "Revenue",
            "printed_value": "45,456,166",
            "period_end": "2025-12-31",
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["confidence"] == "exact"
    assert body["page_image_url"] == "/api/documents/doc_pdf_117/raw?page=117&format=webp"
    assert body["bbox"] is not None
    assert 0.61 <= body["bbox"]["x"] <= 0.63

    # 2. /raw?page=117&format=webp serves image/webp
    r_img = client.get("/api/documents/doc_pdf_117/raw", params={"page": "117", "format": "webp"})
    assert r_img.status_code == 200
    assert r_img.headers["content-type"] == "image/webp"
    assert r_img.content == webp_bytes

    # 3. Missing page returns 404; invalid page returns 400
    assert (
        client.get(
            "/api/documents/doc_pdf_117/raw", params={"page": "999", "format": "webp"}
        ).status_code
        == 404
    )
    assert (
        client.get(
            "/api/documents/doc_pdf_117/raw", params={"page": "abc", "format": "webp"}
        ).status_code
        == 400
    )


def test_app_js_renders_pdf_page_image_with_amber_bbox() -> None:
    """Verify renderSourceProofDockHtml renders Page Image tab and positioned bbox overlay."""
    app_js = Path(__file__).resolve().parents[2] / "src/filings_library/web_static/assets/app.js"
    script = f"""
    import {{ renderSourceProofDockHtml }} from {json.dumps(app_js.as_uri())};
    const html = renderSourceProofDockHtml({{
      open: true,
      viewMode: "image",
      target: {{
        documentId: "doc_pdf_117",
        locator: "page:117",
        label: "Revenue",
        period: "FY2025",
        val: 45456166000,
        printedValue: "45,456,166",
        sourceScale: 1000,
        unit: "CNY",
      }},
      docDetail: {{ document: {{ source_mime: "application/pdf", has_raw_artifact: true }} }},
      sectionData: {{ locator: "page:117", markdown: "Revenue 45,456,166" }},
      anchor: {{
        locator: "page:117",
        page_image_url: "/api/documents/doc_pdf_117/raw?page=117&format=webp",
        bbox: {{ x: 0.616, y: 0.247, w: 0.108, h: 0.026 }},
        confidence: "exact",
      }},
    }});
    if (!html.includes('data-proof-mode="image"')) throw new Error("missing image mode button");
    if (!html.includes('class="pdf-proof-img"')) throw new Error("missing pdf-proof-img");
    if (!html.includes('class="pdf-proof-bbox"')) throw new Error("missing pdf-proof-bbox");
    if (!html.includes('left:61.60%;top:24.70%;width:10.80%;height:2.60%;')) throw new Error("wrong bbox style: " + html);
    console.log("OK");
    """
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script], capture_output=True, text=True
    )
    assert proc.returncode == 0, f"node failed: {proc.stderr}"
    assert "OK" in proc.stdout
