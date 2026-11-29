"""Behavioral tests for Wave 1 bug fixes and Wave 2 agentic MCP upgrades."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest

from filings_library.adapters.esef_xbrl import _parse_esef_revision
from filings_library.adapters.sec_edgar import SecEdgarAdapter
from filings_library.cas import ContentAddressedStore
from filings_library.extractor.app import ExtractorClient
from filings_library.mcp_server import create_http_app
from filings_library.models import (
    CompanyTarget,
    DocumentRecord,
    ExtractedSection,
    FormFamily,
    LibraryTargetsPayload,
    PersonScope,
    SourceAdapter,
)
from filings_library.search import DocumentNotFoundError
from filings_library.service import FilingsService, StaticScopeResolver
from filings_library.store import FilingsStore
from filings_library.targets_client import HubUnavailableError
from filings_library.web_api import WEB_STATIC_DIR, _sanitize_download_filename
from filings_library.worker import SyncConfig, sync_once

VALID_BEARER = "b" * 32 + "-valid-backend-bearer-token"


async def _mcp_call(
    client: httpx.AsyncClient,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    subject: str = "alice",
) -> httpx.Response:
    return await client.post(
        "/mcp",
        headers={
            "Accept": "application/json, text/event-stream",
            "Host": "localhost",
            "Authorization": f"Bearer {VALID_BEARER}",
            "X-Fleet-Subject": subject,
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments or {}},
        },
    )


def _extract_mcp_result(resp: httpx.Response) -> Any:
    payload = resp.json()
    assert "result" in payload, payload
    result = payload["result"]
    assert not result.get("isError"), result
    if "structuredContent" in result and "result" in result["structuredContent"]:
        return result["structuredContent"]["result"]
    return json.loads(result["content"][0]["text"])


def _seed_doc(
    store: FilingsStore,
    cas: ContentAddressedStore,
    *,
    document_id: str,
    source_key: str,
    external_id: str,
    form_type: str,
    form_family: FormFamily,
    title: str,
    filing_date: str,
    sections: list[ExtractedSection],
    adapter: SourceAdapter = SourceAdapter.SEC_EDGAR,
    language: str = "en",
    period_end: str | None = None,
    source_url: str = "https://example.invalid/doc.htm",
    source_mime: str = "text/html",
) -> DocumentRecord:
    raw = f"raw-{document_id}".encode()
    raw_sha = cas.put_bytes(raw)
    md = "\n\n".join(s.markdown for s in sections)
    md_sha = cas.put_bytes(md.encode("utf-8"))
    doc = DocumentRecord(
        document_id=document_id,
        source_key=source_key,
        adapter=adapter,
        external_id=external_id,
        form_type=form_type,
        form_family=form_family,
        title=title,
        filing_date=filing_date,
        period_end=period_end,
        language=language,
        source_url=source_url,
        source_sha256=raw_sha,
        source_mime=source_mime,
        source_bytes=len(raw),
        converter_id="html-ixbrl",
        converter_version="1.0.0",
        markdown_sha256=md_sha,
    )
    store.upsert_document(doc)
    store.replace_sections(document_id, sections)
    return doc


@pytest.mark.asyncio
async def test_status_latest_filing_date_ignores_undated(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        for sk, ticker in [("dated-co", "DATE"), ("undated-co", "UNDA"), ("empty-co", "EMPT")]:
            store.upsert_company(CompanyTarget(source_key=sk, ticker=ticker, name=sk))

        _seed_doc(
            store,
            cas,
            document_id="doc-dated-1",
            source_key="dated-co",
            external_id="ext-1",
            form_type="ESEF-AR",
            form_family=FormFamily.ANNUAL_REPORT,
            title="Annual Report 2025",
            filing_date="2025-09-24",
            sections=[ExtractedSection(locator="section:1", title="S1", ordinal=0, markdown="hi")],
        )
        _seed_doc(
            store,
            cas,
            document_id="doc-dated-2",
            source_key="dated-co",
            external_id="ext-2",
            form_type="presentation",
            form_family=FormFamily.PRESENTATION,
            title="Investor Deck",
            filing_date="undated",
            sections=[ExtractedSection(locator="slide:1", title="S1", ordinal=0, markdown="deck")],
        )
        _seed_doc(
            store,
            cas,
            document_id="doc-undated-1",
            source_key="undated-co",
            external_id="ext-3",
            form_type="presentation",
            form_family=FormFamily.PRESENTATION,
            title="Only Undated Deck",
            filing_date="undated",
            sections=[ExtractedSection(locator="slide:1", title="S1", ordinal=0, markdown="deck")],
        )

        svc = FilingsService(
            store,
            cas,
            StaticScopeResolver({"alice": ["dated-co", "undated-co", "empty-co"]}),
        )
        st = await svc.status("alice")
        by_key = {c["source_key"]: c for c in st["companies"]}
        assert by_key["dated-co"]["latest_filing_date"] == "2025-09-24"
        assert by_key["undated-co"]["latest_filing_date"] == "undated"
        assert by_key["empty-co"]["latest_filing_date"] is None
    finally:
        store.close()


def test_esef_revision_parser_and_startup_migrations(tmp_path: Path) -> None:
    assert _parse_esef_revision("549300SYNTH000000001-2024-12-31-ESEF-IT-0") == 0
    assert _parse_esef_revision("549300SYNTH000000001-2024-12-31-ESEF-IT-2") == 2
    assert _parse_esef_revision("549300SYNTH000000001-2024-12-31-ESEF-IT-10") == 10
    assert _parse_esef_revision("549300SYNTH000000001/2024-12-31/ESEF/IT/3") == 3

    db_path = tmp_path / "filings.sqlite3"
    store = FilingsStore(db_path)
    cas = ContentAddressedStore(tmp_path)
    try:
        store.upsert_company(CompanyTarget(source_key="eu-bank", ticker="EUBK", name="EU Bank"))
        store.upsert_company(CompanyTarget(source_key="hk-co", ticker="09999", name="HK Co"))

        # Legacy dirty HKEX form_type
        _seed_doc(
            store,
            cas,
            document_id="doc-hk-dirty",
            source_key="hk-co",
            adapter=SourceAdapter.HKEXNEWS,
            external_id="hk-1",
            form_type="Announcements and Notices - [Interim Results &#x2f; Dividend]<br/>",
            form_family=FormFamily.RESULTS_RELEASE,
            title="Interim Results",
            filing_date="2026-08-03",
            sections=[ExtractedSection(locator="page:1", title="P1", ordinal=0, markdown="text")],
        )

        # Legacy duplicate ESEF revisions + Italian mislabeled as "en"
        _seed_doc(
            store,
            cas,
            document_id="doc-esef-it-0",
            source_key="eu-bank",
            adapter=SourceAdapter.ESEF_XBRL,
            external_id="549300SYNTH000000001-2024-12-31-ESEF-IT-0",
            form_type="ESEF-AR",
            form_family=FormFamily.ANNUAL_REPORT,
            title="EU Bank AR 2024",
            filing_date="2025-09-24",
            period_end="2024-12-31",
            language="en",
            source_url="https://filings.xbrl.org/549300SYNTH000000001/2024-12-31/ESEF/IT/0/report-0-it.html",
            sections=[ExtractedSection(locator="section:doc", title="", ordinal=0, markdown="it0")],
        )
        _seed_doc(
            store,
            cas,
            document_id="doc-esef-en-1",
            source_key="eu-bank",
            adapter=SourceAdapter.ESEF_XBRL,
            external_id="549300SYNTH000000001-2024-12-31-ESEF-IT-1",
            form_type="ESEF-AR",
            form_family=FormFamily.ANNUAL_REPORT,
            title="EU Bank AR 2024",
            filing_date="2025-09-24",
            period_end="2024-12-31",
            language="en",
            source_url="https://filings.xbrl.org/549300SYNTH000000001/2024-12-31/ESEF/IT/1/report-0-en.html",
            sections=[ExtractedSection(locator="section:doc", title="", ordinal=0, markdown="en1")],
        )
        _seed_doc(
            store,
            cas,
            document_id="doc-esef-en-2",
            source_key="eu-bank",
            adapter=SourceAdapter.ESEF_XBRL,
            external_id="549300SYNTH000000001-2024-12-31-ESEF-IT-2",
            form_type="ESEF-AR",
            form_family=FormFamily.ANNUAL_REPORT,
            title="EU Bank AR 2024",
            filing_date="2025-09-24",
            period_end="2024-12-31",
            language="en",
            source_url="https://filings.xbrl.org/549300SYNTH000000001/2024-12-31/ESEF/IT/2/report-0-en.html",
            sections=[ExtractedSection(locator="section:doc", title="", ordinal=0, markdown="en2")],
        )
    finally:
        store.close()

    # Re-open to trigger startup migrations
    migrated = FilingsStore(db_path)
    try:
        hk_doc = migrated.get_document("doc-hk-dirty")
        assert hk_doc is not None
        assert "<br" not in hk_doc.form_type
        assert "&#x2f;" not in hk_doc.form_type
        assert "Interim Results / Dividend" in hk_doc.form_type

        it_doc = migrated.get_document("doc-esef-it-0")
        assert it_doc is not None
        assert it_doc.language == "it"

        en2 = migrated.get_document("doc-esef-en-2")
        assert en2 is not None
        assert en2.supersedes_document_id == "doc-esef-en-1"
    finally:
        migrated.close()


@pytest.mark.asyncio
async def test_large_single_section_read_pagination_and_outline(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        store.upsert_company(CompanyTarget(source_key="big-co", ticker="BIG", name="Big Corp"))
        big_md = "\n\n".join(
            f"Paragraph {i}: margin expansion guidance target value {i * 100}." for i in range(1800)
        )
        assert len(big_md) > 90_000
        _seed_doc(
            store,
            cas,
            document_id="doc-big",
            source_key="big-co",
            external_id="esef-big",
            form_type="ESEF-AR",
            form_family=FormFamily.ANNUAL_REPORT,
            title="Big Corp ESEF Annual Report",
            filing_date="2026-03-15",
            sections=[
                ExtractedSection(
                    locator="section:document",
                    title="",
                    ordinal=1,
                    markdown=big_md,
                )
            ],
        )

        svc = FilingsService(store, cas, StaticScopeResolver({"alice": ["big-co"]}))
        outline = await svc.outline("alice", "doc-big", query="guidance")
        assert outline["total_sections"] >= 3
        assert outline["outline"][0]["locator"] == "section:document#p1"
        assert outline["outline"][1]["locator"] == "section:document#p2"
        assert outline["total_hits"] >= 1800

        # Direct read of virtual chunk locator works (previously returned empty!)
        chunk2 = await svc.read("alice", "doc-big", start_locator="section:document#p2")
        assert len(chunk2["sections"]) >= 1
        assert chunk2["sections"][0]["locator"] == "section:document#p2"
        assert chunk2["prev_locator"] == "section:document#p1"

        # Paginate through the entire document with a small max_chars cap
        collected: list[str] = []
        loc: str | None = None
        offset = 0
        hops = 0
        while hops < 30:
            hops += 1
            page = await svc.read(
                "alice",
                "doc-big",
                start_locator=loc,
                max_chars=12_000,
                char_offset=offset,
            )
            assert page["sections"]
            collected.extend(s["markdown"] for s in page["sections"])
            loc = page["next_locator"]
            offset = page["next_char_offset"] or 0
            if loc is None:
                break
        assert loc is None
        joined = "".join(collected)
        assert "Paragraph 0:" in joined
        assert "Paragraph 1799:" in joined
    finally:
        store.close()


@pytest.mark.asyncio
async def test_mcp_new_tools_enrichment_and_isolation(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        store.upsert_company(
            CompanyTarget(source_key="alpha", ticker="ALPH", name="Alpha Corp", sec_cik=100001)
        )
        store.upsert_company(
            CompanyTarget(source_key="beta", ticker="BETA", name="Beta Corp", sec_cik=200002)
        )

        _seed_doc(
            store,
            cas,
            document_id="doc-alpha-2024",
            source_key="alpha",
            external_id="000100001-25-000001:a24.htm",
            form_type="10-K",
            form_family=FormFamily.ANNUAL_REPORT,
            title="Alpha FY2024 10-K",
            filing_date="2025-02-15",
            period_end="2024-12-31",
            sections=[
                ExtractedSection(
                    locator="item:1a",
                    title="Item 1A Risk Factors",
                    ordinal=0,
                    markdown="Supply chain constraints may impact semiconductor deliveries.",
                )
            ],
        )
        _seed_doc(
            store,
            cas,
            document_id="doc-alpha-2025",
            source_key="alpha",
            external_id="000100001-26-000001:a25.htm",
            form_type="10-K",
            form_family=FormFamily.ANNUAL_REPORT,
            title="Alpha FY2025 10-K",
            filing_date="2026-02-15",
            period_end="2025-12-31",
            sections=[
                ExtractedSection(
                    locator="item:1a",
                    title="Item 1A Risk Factors",
                    ordinal=0,
                    markdown="Supply chain constraints and export tariffs may impact semiconductor deliveries.",
                )
            ],
        )
        _seed_doc(
            store,
            cas,
            document_id="doc-alpha-transcript",
            source_key="alpha",
            adapter=SourceAdapter.EARNINGS_WATCH,
            external_id="tr-q3",
            form_type="transcript",
            form_family=FormFamily.TRANSCRIPT,
            title="Alpha Q3 Earnings Call Transcript",
            filing_date="2026-10-30",
            sections=[
                ExtractedSection(
                    locator="section:qa",
                    title="Q&A",
                    ordinal=0,
                    markdown="Management reiterated photonic demand acceleration in Q4.",
                )
            ],
        )
        _seed_doc(
            store,
            cas,
            document_id="doc-alpha-8k",
            source_key="alpha",
            external_id="8k-1",
            form_type="8-K",
            form_family=FormFamily.CURRENT_REPORT,
            title="Alpha 8-K Notice",
            filing_date="2026-10-30",
            sections=[
                ExtractedSection(
                    locator="section:doc",
                    title="Notice",
                    ordinal=0,
                    markdown="Management reiterated photonic demand acceleration in Q4.",
                )
            ],
        )

        # Multi-concept + quarterly/annual XBRL facts for alpha
        facts = {
            "cik": 100001,
            "facts": {
                "us-gaap": {
                    "Revenues": {
                        "units": {
                            "USD": [
                                {
                                    "val": 100_000,
                                    "start": "2025-01-01",
                                    "end": "2025-12-31",
                                    "fy": 2025,
                                    "fp": "FY",
                                    "form": "10-K",
                                    "filed": "2026-02-15",
                                    "accn": "000100001-26-000001",
                                },
                                {
                                    "val": 30_000,
                                    "start": "2026-07-01",
                                    "end": "2026-09-30",
                                    "fy": 2026,
                                    "fp": "Q3",
                                    "form": "10-Q",
                                    "filed": "2026-10-30",
                                    "accn": "000100001-26-000009",
                                },
                                {
                                    "val": 85_000,
                                    "start": "2026-01-01",
                                    "end": "2026-09-30",
                                    "fy": 2026,
                                    "fp": "Q3",
                                    "form": "10-Q",
                                    "filed": "2026-10-30",
                                    "accn": "000100001-26-000009",
                                },
                            ]
                        }
                    },
                    "NetIncomeLoss": {
                        "units": {
                            "USD": [
                                {
                                    "val": 20_000,
                                    "start": "2025-01-01",
                                    "end": "2025-12-31",
                                    "fy": 2025,
                                    "fp": "FY",
                                    "form": "10-K",
                                    "filed": "2026-02-15",
                                    "accn": "000100001-26-000001",
                                },
                                {
                                    "val": 6_000,
                                    "start": "2026-07-01",
                                    "end": "2026-09-30",
                                    "fy": 2026,
                                    "fp": "Q3",
                                    "form": "10-Q",
                                    "filed": "2026-10-30",
                                    "accn": "000100001-26-000009",
                                },
                            ]
                        }
                    },
                }
            },
        }
        fsha = cas.put_bytes(json.dumps(facts).encode("utf-8"))
        store.upsert_company_facts("alpha", 100001, fsha)

        # Seed >205 current_report docs so we also prove statements() does not truncate at limit=200
        for idx in range(205):
            _seed_doc(
                store,
                cas,
                document_id=f"doc-alpha-cr-{idx}",
                source_key="alpha",
                external_id=f"cr-{idx}",
                form_type="8-K",
                form_family=FormFamily.CURRENT_REPORT,
                title=f"Routine 8-K #{idx}",
                filing_date="2026-11-01",
                sections=[
                    ExtractedSection(locator="section:doc", title="CR", ordinal=0, markdown="cr")
                ],
            )

        svc = FilingsService(
            store,
            cas,
            StaticScopeResolver({"alice": ["alpha"], "bob": ["beta"]}),
        )
        app = create_http_app(
            svc,
            backend_bearer_token=VALID_BEARER,
            allowed_hosts=["localhost"],
            public_base_url="https://filings.example.test",
        )

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost",
            ) as client:
                # 1. filings_search with ticker resolution, form_families, and transcript ranking > 8-K
                hits = _extract_mcp_result(
                    await _mcp_call(
                        client,
                        "filings_search",
                        {
                            "query": "photonic demand acceleration",
                            "source_key": "ALPH",
                            "form_families": ["transcript", "current_report"],
                        },
                        subject="alice",
                    )
                )
                assert hits
                assert hits[0]["document_id"] == "doc-alpha-transcript"
                assert hits[0]["form_family"] == "transcript"
                assert hits[0]["display_form_type"] == "Official Transcript"
                assert hits[0]["title"] == "Alpha Q3 Earnings Call Transcript"

                # 2. filings_outline
                outline = _extract_mcp_result(
                    await _mcp_call(
                        client,
                        "filings_outline",
                        {"document_id": "doc-alpha-2025", "query": "tariffs"},
                        subject="alice",
                    )
                )
                assert outline["document"]["prev_document_id"] == "doc-alpha-2024"
                assert outline["total_hits"] == 1
                assert (
                    outline["viewer_url"]
                    == "https://filings.example.test/d/doc-alpha-2025?q=tariffs"
                )

                # 3. filings_diff (auto-resolves prior filing)
                diff = _extract_mcp_result(
                    await _mcp_call(
                        client,
                        "filings_diff",
                        {"document_id": "doc-alpha-2025", "locator": "item:1a"},
                        subject="alice",
                    )
                )
                assert diff["old_document_id"] == "doc-alpha-2024"
                assert diff["added_words"] >= 2

                # 4. filings_statements (annual + quarterly, with >205 current reports!)
                annual = _extract_mcp_result(
                    await _mcp_call(
                        client,
                        "filings_statements",
                        {"source_key": "ALPH", "periodicity": "annual"},
                        subject="alice",
                    )
                )
                assert annual["has_facts"] is True
                assert annual["periods"] == ["FY2025"]
                rev_row = next(r for r in annual["rows"] if r["key"] == "revenue")
                assert rev_row["values"]["FY2025"]["document_id"] == "doc-alpha-2025"

                quarterly = _extract_mcp_result(
                    await _mcp_call(
                        client,
                        "filings_statements",
                        {"source_key": "alpha", "periodicity": "quarterly"},
                        subject="alice",
                    )
                )
                assert quarterly["periods"] == ["2026-Q3"]
                q_rev = next(r for r in quarterly["rows"] if r["key"] == "revenue")
                # Must pick standalone 3M (30_000), not 9M YTD (85_000)
                assert q_rev["values"]["2026-Q3"]["val"] == 30_000

                # 5. filings_facts per-concept limit + forms filter
                facts_rows = _extract_mcp_result(
                    await _mcp_call(
                        client,
                        "filings_facts",
                        {
                            "concepts": ["Revenues", "NetIncomeLoss"],
                            "source_keys": ["ALPH"],
                            "forms": ["10-K"],
                            "limit_per_company": 1,
                        },
                        subject="alice",
                    )
                )
                assert {r["concept"] for r in facts_rows} == {"Revenues", "NetIncomeLoss"}
                assert all(r["form"] == "10-K" for r in facts_rows)

                # 6. Multi-user isolation: bob cannot access alpha via any new tool
                for tool, args in [
                    ("filings_outline", {"document_id": "doc-alpha-2025"}),
                    ("filings_diff", {"document_id": "doc-alpha-2025"}),
                    ("filings_statements", {"source_key": "alpha"}),
                ]:
                    resp = await _mcp_call(client, tool, args, subject="bob")
                    assert resp.status_code == 200
                    assert resp.json()["result"]["isError"] is True
    finally:
        store.close()


def test_web_ui_filters_and_pptx_filename() -> None:
    doc = DocumentRecord(
        document_id="doc-deck",
        source_key="alpha",
        adapter=SourceAdapter.EARNINGS_WATCH,
        external_id="deck-1",
        form_type="presentation",
        form_family=FormFamily.PRESENTATION,
        title="Q3 Deck",
        filing_date="2026-10-30",
        source_url="https://example.invalid/deck.pptx",
        source_sha256="a" * 64,
        source_mime="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        source_bytes=1234,
    )
    assert _sanitize_download_filename(doc).endswith(".pptx")

    index_html = (WEB_STATIC_DIR / "index.html").read_text(encoding="utf-8")
    app_js = (WEB_STATIC_DIR / "assets" / "app.js").read_text(encoding="utf-8")
    for fam in ("presentation", "transcript", "databook", "webcast", "circular", "offering"):
        assert f'value="{fam}"' in index_html
        assert f'"{fam}"' in app_js
    assert "isPdfRaw" in app_js


@pytest.mark.asyncio
async def test_company_facts_ttl_skips_redundant_refetch(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    calls = 0

    class _FakeTargetsClient:
        async def fetch_targets(self) -> LibraryTargetsPayload:
            return LibraryTargetsPayload(
                schema=2,
                generated_at="2026-11-29T00:00:00Z",
                companies=[
                    CompanyTarget(
                        source_key="alpha",
                        ticker="ALPH",
                        name="Alpha Corp",
                        sec_cik=100001,
                    )
                ],
                scopes=[PersonScope(person="alice", source_keys=["alpha"])],
            )

    class _FakeSecAdapter(SecEdgarAdapter):
        async def discover(self, company: CompanyTarget, *, today: date | None = None) -> list[Any]:
            del company, today
            return []

        async def fetch_company_facts(self, cik: int) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            return {"cik": cik, "facts": {"us-gaap": {}}}

    try:
        sec = _FakeSecAdapter(user_agent="FilingsTest/0.1 (test@example.com)")
        cfg = SyncConfig(company_facts_ttl_seconds=86400.0)
        res1 = await sync_once(
            store=store,
            cas=cas,
            targets_client=_FakeTargetsClient(),  # type: ignore[arg-type]
            extractor_client=ExtractorClient.in_process(),
            config=cfg,
            sec_adapter=sec,
        )
        assert res1.facts_updated == 1
        assert calls == 1

        res2 = await sync_once(
            store=store,
            cas=cas,
            targets_client=_FakeTargetsClient(),  # type: ignore[arg-type]
            extractor_client=ExtractorClient.in_process(),
            config=cfg,
            sec_adapter=sec,
        )
        assert res2.facts_updated == 0
        assert calls == 1
    finally:
        store.close()


@pytest.mark.asyncio
async def test_hub_unavailable_fails_closed_for_new_service_methods(tmp_path: Path) -> None:
    class _FailingResolver:
        async def allowed_source_keys(self, person: str) -> set[str]:
            raise HubUnavailableError(f"hub down for {person}")

    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        svc = FilingsService(store, cas, _FailingResolver())
        with pytest.raises(HubUnavailableError):
            await svc.outline("alice", "doc-1")
        with pytest.raises(HubUnavailableError):
            await svc.diff("alice", "doc-1")
        with pytest.raises(HubUnavailableError):
            await svc.statements("alice", "alpha")
    finally:
        store.close()


@pytest.mark.asyncio
async def test_diff_without_prior_raises_not_found(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        store.upsert_company(CompanyTarget(source_key="solo", ticker="SOLO", name="Solo Corp"))
        _seed_doc(
            store,
            cas,
            document_id="doc-solo-1",
            source_key="solo",
            external_id="s-1",
            form_type="10-K",
            form_family=FormFamily.ANNUAL_REPORT,
            title="Solo 10-K",
            filing_date="2026-02-01",
            sections=[ExtractedSection(locator="item:1", title="Item 1", ordinal=0, markdown="hi")],
        )
        svc = FilingsService(store, cas, StaticScopeResolver({"alice": ["solo"]}))
        with pytest.raises(DocumentNotFoundError):
            await svc.diff("alice", "doc-solo-1")
    finally:
        store.close()
