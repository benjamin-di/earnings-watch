"""Fail-first regression tests for Slice A: admission, atomic persistence, and schema safety."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest

from filings_library import cli
from filings_library.adapters import FilingCandidate
from filings_library.cas import ContentAddressedStore
from filings_library.extractor.app import ExtractorClient
from filings_library.models import (
    ArtifactKind,
    CompanyTarget,
    DocumentRecord,
    ExtractedDocument,
    ExtractedSection,
    FormFamily,
    LibraryTargetsPayload,
    PersonScope,
    SourceAdapter,
)
from filings_library.store import SCHEMA_VERSION, FilingsStore
from filings_library.worker import SyncConfig, _REPORT_LINK, _WEBCAST_LINK, sync_once


class _StubTargetsClient:
    def __init__(self, companies: list[CompanyTarget]) -> None:
        self._companies = companies

    async def fetch_targets(self) -> LibraryTargetsPayload:
        return LibraryTargetsPayload(
            schema=1,
            generated_at="2026-11-30T00:00:00Z",
            companies=self._companies,
            scopes=[
                PersonScope(person="tester", source_keys=[c.source_key for c in self._companies])
            ],
        )


class _StubAdapter:
    def __init__(self, candidates: list[FilingCandidate]) -> None:
        self._candidates = candidates

    async def discover(
        self, company: CompanyTarget, *, today: date | None = None
    ) -> list[FilingCandidate]:
        del today
        return [c for c in self._candidates if c.source_key == company.source_key]


class _EmptyAdapter:
    async def discover(
        self, company: CompanyTarget, *, today: date | None = None
    ) -> list[FilingCandidate]:
        del company, today
        return []


class _StubSecAdapter:
    user_agent = "ExampleAgent test@example.com"

    def __init__(
        self,
        *,
        candidates: list[FilingCandidate] | None = None,
        facts_json: dict[str, Any] | None = None,
    ) -> None:
        self._candidates = candidates or []
        self._facts_json = facts_json

    async def discover(
        self, company: CompanyTarget, *, today: date | None = None
    ) -> list[FilingCandidate]:
        del today
        return [c for c in self._candidates if c.source_key == company.source_key]

    async def fetch_company_facts(self, cik: int) -> dict[str, Any]:
        del cik
        assert self._facts_json is not None
        return self._facts_json


def _seed_routine_doc(
    store: FilingsStore,
    cas: ContentAddressedStore,
    *,
    source_key: str,
    doc_id: str = "doc-routine-1",
    external_id: str = "ext-routine-1",
    form_type: str = "8-K",
    title: str = "Routine Current Report",
    filing_date: str = "2026-01-15",
    raw_bytes: bytes = b"routine current report raw bytes",
    md_text: str = "Routine current report markdown body.",
) -> DocumentRecord:
    raw_sha = cas.put_bytes(raw_bytes)
    md_bytes = md_text.encode("utf-8")
    md_sha = cas.put_bytes(md_bytes)
    rec = DocumentRecord(
        document_id=doc_id,
        source_key=source_key,
        adapter=SourceAdapter.SEC_EDGAR,
        external_id=external_id,
        form_type=form_type,
        form_family=FormFamily.CURRENT_REPORT,
        title=title,
        filing_date=filing_date,
        source_url=f"https://www.sec.gov/Archives/edgar/data/100001/{doc_id}.htm",
        source_sha256=raw_sha,
        source_mime="text/html",
        source_bytes=len(raw_bytes),
        converter_id="html-ixbrl",
        converter_version="1.0.0",
        markdown_sha256=md_sha,
    )
    with store.transaction():
        store.put_artifact(
            source_sha256=raw_sha,
            kind="markdown",
            converter_id="html-ixbrl",
            converter_version="1.0.0",
            artifact_sha256=md_sha,
            byte_size=len(md_bytes),
        )
        store.upsert_document(rec)
        store.replace_sections(
            doc_id,
            [
                ExtractedSection(
                    locator="section:0",
                    title=title,
                    ordinal=0,
                    markdown=md_text,
                )
            ],
        )
    return rec


# ---------------------------------------------------------------------------
# 1. Deferred transactional eviction & exact admission
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["404", "timeout"])
async def test_cap1_http_failure_preserves_stored_routine_report(
    tmp_path: Path, failure_mode: str
) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        company = CompanyTarget(
            source_key="alpha-co",
            ticker="ALPH",
            exchange="XNAS",
            name="Alpha Co",
            sec_cik=100001,
        )
        store.upsert_company(company)
        seeded = _seed_routine_doc(store, cas, source_key="alpha-co")

        annual_cand = FilingCandidate(
            source_key="alpha-co",
            adapter=SourceAdapter.EARNINGS_WATCH,
            external_id="ew-10k-2026",
            form_type="10-K",
            form_family=FormFamily.ANNUAL_REPORT,
            title="Alpha FY2026 Annual Report",
            filing_date="2026-03-01",
            period_end="2025-12-31",
            source_url="https://example.com/alpha/10k-2026.html",
            source_mime="text/html",
        )

        def _handler(request: httpx.Request) -> httpx.Response:
            if failure_mode == "timeout":
                raise httpx.ReadTimeout("timed out", request=request)
            return httpx.Response(404, request=request)

        res = await sync_once(
            store=store,
            cas=cas,
            targets_client=_StubTargetsClient([company]),  # type: ignore[arg-type]
            extractor_client=ExtractorClient.in_process(),
            config=SyncConfig(per_issuer_max_docs=1, enable_webcast_asr=False),
            earnings_watch_adapter=_StubAdapter([annual_cand]),  # type: ignore[arg-type]
            hkex_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            esef_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            asx_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            download_transport=httpx.MockTransport(_handler),
            url_resolver=lambda _host, _port: ["93.184.216.34"],
            today=date(2026, 3, 15),
        )
        assert res.documents_ingested == 0
        assert len(res.errors) == 1
        # Zero loss: stored routine report must still exist with its sections.
        assert store.count_documents_for_issuer("alpha-co") == 1
        assert store.get_document(seeded.document_id) is not None
        assert len(store.get_sections(seeded.document_id)) == 1
    finally:
        store.close()


@pytest.mark.asyncio
async def test_cap1_http_200_replaces_routine_report_atomically(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        company = CompanyTarget(
            source_key="alpha-co",
            ticker="ALPH",
            exchange="XNAS",
            name="Alpha Co",
            sec_cik=100001,
        )
        store.upsert_company(company)
        seeded = _seed_routine_doc(store, cas, source_key="alpha-co")

        annual_cand = FilingCandidate(
            source_key="alpha-co",
            adapter=SourceAdapter.EARNINGS_WATCH,
            external_id="ew-10k-2026",
            form_type="10-K",
            form_family=FormFamily.ANNUAL_REPORT,
            title="Alpha FY2026 Annual Report",
            filing_date="2026-03-01",
            period_end="2025-12-31",
            source_url="https://example.com/alpha/10k-2026.html",
            source_mime="text/html",
        )
        html_body = b"<html><body><h1>FY2026 Annual Report</h1><p>Revenue $100M.</p></body></html>"

        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=html_body,
                headers={"content-type": "text/html"},
                request=request,
            )

        res = await sync_once(
            store=store,
            cas=cas,
            targets_client=_StubTargetsClient([company]),  # type: ignore[arg-type]
            extractor_client=ExtractorClient.in_process(),
            config=SyncConfig(per_issuer_max_docs=1, enable_webcast_asr=False),
            earnings_watch_adapter=_StubAdapter([annual_cand]),  # type: ignore[arg-type]
            hkex_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            esef_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            asx_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            download_transport=httpx.MockTransport(_handler),
            url_resolver=lambda _host, _port: ["93.184.216.34"],
            today=date(2026, 3, 15),
        )
        assert res.documents_ingested == 1
        assert res.errors == []
        assert store.count_documents_for_issuer("alpha-co") == 1
        assert store.get_document(seeded.document_id) is None
        docs = store.list_documents(["alpha-co"])
        assert [d.form_family for d in docs] == [FormFamily.ANNUAL_REPORT]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_esef_link_upgrade_at_cap1_succeeds_without_eviction(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        peer = CompanyTarget(
            source_key="eu-bank",
            ticker="EUBK",
            exchange="XETR",
            name="EU Bank AG",
            followed=False,
        )
        esef_cand = FilingCandidate(
            source_key="eu-bank",
            adapter=SourceAdapter.ESEF_XBRL,
            external_id="fxo-2025-en",
            form_type="ESEF",
            form_family=FormFamily.ANNUAL_REPORT,
            title="EU Bank FY2025 Annual Report",
            filing_date="2026-03-01",
            period_end="2025-12-31",
            source_url="https://filings.xbrl.org/eu-bank/2025/report.xhtml",
            source_mime="application/xhtml+xml",
        )
        # Step 1: Unfollowed peer sync stores the ESEF report-link at cap=1.
        res_peer = await sync_once(
            store=store,
            cas=cas,
            targets_client=_StubTargetsClient([peer]),  # type: ignore[arg-type]
            extractor_client=ExtractorClient.in_process(),
            config=SyncConfig(per_issuer_max_docs=1, enable_webcast_asr=False),
            earnings_watch_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            hkex_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            esef_adapter=_StubAdapter([esef_cand]),  # type: ignore[arg-type]
            asx_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            url_resolver=lambda _host, _port: ["93.184.216.34"],
            today=date(2026, 3, 15),
        )
        assert res_peer.documents_ingested == 1
        docs_before = store.list_documents(["eu-bank"])
        assert len(docs_before) == 1
        assert docs_before[0].converter_id == _REPORT_LINK

        # Step 2: Company becomes followed; upgrade must succeed at cap=1 with 0 doc-count delta.
        followed = CompanyTarget(
            source_key="eu-bank",
            ticker="EUBK",
            exchange="XETR",
            name="EU Bank AG",
            followed=True,
        )
        full_xhtml = (
            b"<html><body><h1>EU Bank FY2025 Full Report</h1><p>CET1 15.2%.</p></body></html>"
        )

        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=full_xhtml,
                headers={"content-type": "text/html"},
                request=request,
            )

        res_followed = await sync_once(
            store=store,
            cas=cas,
            targets_client=_StubTargetsClient([followed]),  # type: ignore[arg-type]
            extractor_client=ExtractorClient.in_process(),
            config=SyncConfig(per_issuer_max_docs=1, enable_webcast_asr=False),
            earnings_watch_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            hkex_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            esef_adapter=_StubAdapter([esef_cand]),  # type: ignore[arg-type]
            asx_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            download_transport=httpx.MockTransport(_handler),
            url_resolver=lambda _host, _port: ["93.184.216.34"],
            today=date(2026, 3, 15),
        )
        assert res_followed.documents_ingested == 1
        assert res_followed.documents_skipped_quota == 0
        assert res_followed.errors == []
        docs_after = store.list_documents(["eu-bank"])
        assert len(docs_after) == 1
        assert docs_after[0].document_id == docs_before[0].document_id
        assert docs_after[0].converter_id != _REPORT_LINK
    finally:
        store.close()


@pytest.mark.asyncio
async def test_amendment_never_evicts_its_own_base_document(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        company = CompanyTarget(
            source_key="alpha-co",
            ticker="ALPH",
            exchange="XNAS",
            name="Alpha Co",
            sec_cik=100001,
        )
        store.upsert_company(company)
        base_doc = _seed_routine_doc(
            store,
            cas,
            source_key="alpha-co",
            doc_id="doc-8k-base",
            external_id="0001-26-000001:8k.htm",
            form_type="8-K",
            title="Alpha 8-K Base Filing",
            filing_date="2026-02-01",
        )
        # An 8-K/A with results_release family (eligible to evict routine current_reports)
        # must NEVER evict its own superseded base 8-K!
        amend_cand = FilingCandidate(
            source_key="alpha-co",
            adapter=SourceAdapter.SEC_EDGAR,
            external_id="0001-26-000002:8ka.htm",
            form_type="8-K/A",
            form_family=FormFamily.RESULTS_RELEASE,
            title="Alpha 8-K/A Amendment",
            filing_date="2026-02-10",
            source_url="https://www.sec.gov/Archives/edgar/data/100001/8ka.htm",
            source_mime="text/html",
            is_amendment=True,
            base_form_type="8-K",
        )
        html_body = b"<html><body><h1>8-K/A</h1><p>Amended results.</p></body></html>"

        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=html_body,
                headers={"content-type": "text/html"},
                request=request,
            )

        res = await sync_once(
            store=store,
            cas=cas,
            targets_client=_StubTargetsClient([company]),  # type: ignore[arg-type]
            extractor_client=ExtractorClient.in_process(),
            config=SyncConfig(per_issuer_max_docs=1, enable_webcast_asr=False),
            earnings_watch_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            sec_adapter=_StubSecAdapter(candidates=[amend_cand], facts_json={"facts": {}}),  # type: ignore[arg-type]
            hkex_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            esef_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            asx_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            download_transport=httpx.MockTransport(_handler),
            url_resolver=lambda _host, _port: ["93.184.216.34"],
            today=date(2026, 3, 15),
        )
        assert res.documents_ingested == 0
        assert res.documents_skipped_quota >= 1
        assert store.count_documents_for_issuer("alpha-co") == 1
        assert store.get_document(base_doc.document_id) is not None
    finally:
        store.close()


@pytest.mark.asyncio
async def test_quota_rejection_rolls_back_eviction_cleanly(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        company = CompanyTarget(
            source_key="alpha-co",
            ticker="ALPH",
            exchange="XNAS",
            name="Alpha Co",
        )
        store.upsert_company(company)
        raw_routine = b"R" * 400
        md_routine = "M" * 100
        seeded = _seed_routine_doc(
            store,
            cas,
            source_key="alpha-co",
            raw_bytes=raw_routine,
            md_text=md_routine,
        )
        # Existing CAS = 500 bytes. Incoming doc is 400 raw + ~50 md = ~450 bytes.
        # Global cap = 700 bytes: even if routine DB row (500 bytes) were evicted,
        # CAS still holds the 500-byte blob on disk, so 500 + 450 = 950 > 700!
        annual_cand = FilingCandidate(
            source_key="alpha-co",
            adapter=SourceAdapter.EARNINGS_WATCH,
            external_id="ew-10k-big",
            form_type="10-K",
            form_family=FormFamily.ANNUAL_REPORT,
            title="Alpha FY2026 Annual Report",
            filing_date="2026-03-01",
            source_url="https://example.com/alpha/10k-big.html",
            source_mime="text/html",
        )
        html_body = b"<html><body><p>" + (b"A" * 380) + b"</p></body></html>"

        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=html_body,
                headers={"content-type": "text/html"},
                request=request,
            )

        res = await sync_once(
            store=store,
            cas=cas,
            targets_client=_StubTargetsClient([company]),  # type: ignore[arg-type]
            extractor_client=ExtractorClient.in_process(),
            config=SyncConfig(
                per_issuer_max_docs=1,
                global_cap_bytes=700,
                per_issuer_cap_bytes=10_000,
                enable_webcast_asr=False,
            ),
            earnings_watch_adapter=_StubAdapter([annual_cand]),  # type: ignore[arg-type]
            hkex_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            esef_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            asx_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            download_transport=httpx.MockTransport(_handler),
            url_resolver=lambda _host, _port: ["93.184.216.34"],
            today=date(2026, 3, 15),
        )
        assert res.documents_ingested == 0
        assert res.documents_skipped_quota == 1
        assert store.count_documents_for_issuer("alpha-co") == 1
        assert store.get_document(seeded.document_id) is not None
        assert len(store.get_sections(seeded.document_id)) == 1
    finally:
        store.close()


@pytest.mark.asyncio
async def test_per_issuer_cap_allows_replacement_after_victim_eviction(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        company = CompanyTarget(
            source_key="alpha-co",
            ticker="ALPH",
            exchange="XNAS",
            name="Alpha Co",
        )
        store.upsert_company(company)
        seeded = _seed_routine_doc(
            store,
            cas,
            source_key="alpha-co",
            raw_bytes=b"R" * 600,
            md_text="M" * 200,
        )
        # Existing issuer usage = 800 bytes. Per-issuer cap = 1000 bytes.
        # Incoming annual report ~500 bytes: 800 + 500 > 1000 before eviction,
        # but 500 <= 1000 after evicting the 800-byte routine victim!
        annual_cand = FilingCandidate(
            source_key="alpha-co",
            adapter=SourceAdapter.EARNINGS_WATCH,
            external_id="ew-10k-fit",
            form_type="10-K",
            form_family=FormFamily.ANNUAL_REPORT,
            title="Alpha FY2026 Annual Report",
            filing_date="2026-03-01",
            source_url="https://example.com/alpha/10k-fit.html",
            source_mime="text/html",
        )
        html_body = b"<html><body><p>" + (b"B" * 250) + b"</p></body></html>"

        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=html_body,
                headers={"content-type": "text/html"},
                request=request,
            )

        res = await sync_once(
            store=store,
            cas=cas,
            targets_client=_StubTargetsClient([company]),  # type: ignore[arg-type]
            extractor_client=ExtractorClient.in_process(),
            config=SyncConfig(
                per_issuer_max_docs=1,
                global_cap_bytes=100_000,
                per_issuer_cap_bytes=1000,
                enable_webcast_asr=False,
            ),
            earnings_watch_adapter=_StubAdapter([annual_cand]),  # type: ignore[arg-type]
            hkex_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            esef_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            asx_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            download_transport=httpx.MockTransport(_handler),
            url_resolver=lambda _host, _port: ["93.184.216.34"],
            today=date(2026, 3, 15),
        )
        assert res.documents_ingested == 1
        assert res.documents_skipped_quota == 0
        assert store.get_document(seeded.document_id) is None
        assert store.count_documents_for_issuer("alpha-co") == 1
    finally:
        store.close()


@pytest.mark.asyncio
async def test_asr_coexists_with_webcast_bookmark_and_respects_cap(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        company = CompanyTarget(
            source_key="alpha-co",
            ticker="ALPH",
            exchange="XNAS",
            name="Alpha Co",
        )
        store.upsert_company(company)
        # Seed a webcast bookmark + a routine current_report (cap=2)
        webcast_url = "https://example.com/alpha/q4-call.mp3"
        link_sha = hashlib.sha256(webcast_url.encode("utf-8")).hexdigest()
        md_bytes = (
            f"## Q4 Call\n\nOfficial webcast replay: [{webcast_url}]({webcast_url})\n".encode(
                "utf-8"
            )
        )
        md_sha = cas.put_bytes(md_bytes)
        webcast_doc = DocumentRecord(
            document_id="doc-webcast-stub",
            source_key="alpha-co",
            adapter=SourceAdapter.EARNINGS_WATCH,
            external_id="ew-call-1",
            form_type="webcast_replay",
            form_family=FormFamily.WEBCAST,
            title="Q4 Earnings Call",
            filing_date="2026-03-01",
            source_url=webcast_url,
            source_sha256=link_sha,
            source_mime="text/html",
            source_bytes=len(md_bytes),
            refetchable=False,
            converter_id=_WEBCAST_LINK,
            converter_version="1.0.0",
            markdown_sha256=md_sha,
        )
        store.upsert_document(webcast_doc)
        routine_doc = _seed_routine_doc(store, cas, source_key="alpha-co")

        # Enqueue an ASR job sharing the SAME source_url as the webcast bookmark
        store.enqueue_job(
            "audio_transcribe",
            {
                "source_key": "alpha-co",
                "external_id": "ew-call-1:asr",
                "source_url": webcast_url,
                "title": "Q4 Earnings Call Transcript",
                "filing_date": "2026-03-01",
                "period_end": "2025-12-31",
            },
        )

        async def _fake_transcriber(_raw: bytes, _fname: str) -> tuple[bytes, ExtractedDocument]:
            return (
                b'{"segments":[{"text":"Revenue grew 15%."}]}',
                ExtractedDocument(
                    converter_id="parakeet-tdt",
                    converter_version="1.0.0",
                    locator_kind="section",
                    markdown="Revenue grew 15%.",
                    sections=[
                        ExtractedSection(
                            locator="chunk:0",
                            title="Transcript",
                            ordinal=0,
                            markdown="Revenue grew 15%.",
                        )
                    ],
                ),
            )

        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=b"ID3fake-mp3-audio-bytes",
                headers={"content-type": "audio/mpeg"},
                request=request,
            )

        res = await sync_once(
            store=store,
            cas=cas,
            targets_client=_StubTargetsClient([company]),  # type: ignore[arg-type]
            extractor_client=ExtractorClient.in_process(),
            config=SyncConfig(per_issuer_max_docs=2, enable_webcast_asr=False),
            earnings_watch_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            hkex_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            esef_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            asx_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            download_transport=httpx.MockTransport(_handler),
            url_resolver=lambda _host, _port: ["93.184.216.34"],
            transcriber=_fake_transcriber,
            today=date(2026, 3, 15),
        )
        assert res.transcriptions_completed == 1
        assert res.errors == []
        # At cap=2, ASR transcript evicted the routine current_report and coexists with webcast stub
        assert store.count_documents_for_issuer("alpha-co") == 2
        assert store.get_document(routine_doc.document_id) is None
        assert store.get_document(webcast_doc.document_id) is not None
        asr_doc = store.get_document_by_external_id(
            "alpha-co", SourceAdapter.EARNINGS_WATCH, "ew-call-1:asr"
        )
        assert asr_doc is not None
        assert asr_doc.supersedes_document_id == webcast_doc.document_id
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Atomic SEC companyfacts publication
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sec_companyfacts_rollback_on_observations_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        company = CompanyTarget(
            source_key="alpha-co",
            ticker="ALPH",
            exchange="XNAS",
            name="Alpha Co",
            sec_cik=100001,
        )
        store.upsert_company(company)
        old_sha = cas.put_bytes(b'{"facts":{}}')
        store.upsert_company_facts("alpha-co", 100001, old_sha)
        # Backdate fetched_at so TTL forces a refresh
        with store.transaction():
            store.conn.execute(
                "UPDATE company_facts SET fetched_at = '2020-01-01T00:00:00Z' WHERE source_key = ?",
                ("alpha-co",),
            )
        before = store.get_company_facts("alpha-co")
        assert before is not None

        def _boom(_obs: Any) -> int:
            raise RuntimeError("injected observation write failure")

        monkeypatch.setattr(store, "upsert_financial_observations", _boom)

        new_facts = {
            "cik": 100001,
            "facts": {
                "us-gaap": {
                    "Revenues": {
                        "units": {
                            "USD": [
                                {
                                    "val": 5000,
                                    "start": "2025-01-01",
                                    "end": "2025-12-31",
                                    "fy": 2025,
                                    "fp": "FY",
                                    "form": "10-K",
                                    "filed": "2026-02-15",
                                    "accn": "000100001-26-000001",
                                }
                            ]
                        }
                    }
                }
            },
        }
        res = await sync_once(
            store=store,
            cas=cas,
            targets_client=_StubTargetsClient([company]),  # type: ignore[arg-type]
            extractor_client=ExtractorClient.in_process(),
            config=SyncConfig(enable_webcast_asr=False),
            earnings_watch_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            sec_adapter=_StubSecAdapter(facts_json=new_facts),  # type: ignore[arg-type]
            hkex_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            esef_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            asx_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            url_resolver=lambda _host, _port: ["93.184.216.34"],
            today=date(2026, 3, 15),
        )
        assert res.facts_updated == 0
        assert any("companyfacts" in e for e in res.errors)
        after = store.get_company_facts("alpha-co")
        assert after is not None
        assert after["fetched_at"] == before["fetched_at"]
        assert after["facts_sha256"] == before["facts_sha256"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. Per-issuer atomic capital-returns --rebuild
# ---------------------------------------------------------------------------


def test_capital_returns_rebuild_rollback_on_injected_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        store.upsert_company(
            CompanyTarget(
                source_key="alpha-us",
                ticker="ALPH",
                exchange="XNAS",
                name="Alpha Corp",
                isin="US0000000001",
                sec_cik=100001,
            )
        )
        _seed_routine_doc(
            store,
            cas,
            source_key="alpha-us",
            doc_id="doc-div-1",
            md_text=(
                "Alpha Corp declared a quarterly cash dividend of $0.50 per share, "
                "payable on December 23, 2026 to shareholders of record on December 9, 2026."
            ),
        )
        store.upsert_dividend_declarations(
            [
                {
                    "source_key": "alpha-us",
                    "kind": "regular",
                    "dedupe_date": "2026-06-15",
                    "amount": 0.45,
                    "currency": "USD",
                    "ex_date": "2026-06-15",
                    "pay_date": "2026-06-30",
                    "document_id": "prior-doc",
                }
            ]
        )
    finally:
        store.close()

    def _boom(self: FilingsStore, rows: Any) -> int:
        del self, rows
        raise RuntimeError("injected dividend upsert failure")

    monkeypatch.setattr(FilingsStore, "upsert_dividend_declarations", _boom)

    rc = cli.main(["backfill-capital-returns", "--data-dir", str(tmp_path), "--rebuild"])
    assert rc == 1

    # Prior issuer capital-return rows must remain completely intact!
    surviving = FilingsStore.read_dividend_declarations_readonly(
        tmp_path / "filings.sqlite3", ["alpha-us"]
    )
    assert len(surviving) == 1
    assert surviving[0]["dedupe_date"] == "2026-06-15"
    assert surviving[0]["amount"] == pytest.approx(0.45)


def test_capital_returns_global_rebuild_clears_zero_row_issuers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        store.upsert_company(
            CompanyTarget(
                source_key="alpha-us",
                ticker="ALPH",
                exchange="XNAS",
                name="Alpha Corp",
                isin="US0000000001",
                sec_cik=100001,
            )
        )
        store.upsert_company(
            CompanyTarget(
                source_key="orphan-co",
                ticker="ORPH",
                exchange="XNAS",
                name="Orphan Corp",
            )
        )
        _seed_routine_doc(
            store,
            cas,
            source_key="alpha-us",
            doc_id="doc-alpha-div",
            md_text=(
                "Alpha Corp declared a quarterly cash dividend of $0.50 per share, "
                "payable on December 23, 2026 to shareholders of record on December 9, 2026."
            ),
        )
        # Orphan issuer has stale dividend + buyback rows, but no eligible documents producing rows.
        store.upsert_dividend_declarations(
            [
                {
                    "source_key": "orphan-co",
                    "kind": "regular",
                    "dedupe_date": "2026-05-01",
                    "amount": 0.10,
                    "currency": "USD",
                    "ex_date": "2026-05-01",
                    "document_id": "gone-doc",
                }
            ]
        )
        store.upsert_buyback_events(
            [
                {
                    "source_key": "orphan-co",
                    "program_key": "2026-usd-100m",
                    "event_kind": "authorized",
                    "dedupe_date": "2026-12-31",
                    "authorized_amount": 100_000_000.0,
                    "currency": "USD",
                    "document_id": "gone-bb-doc",
                }
            ]
        )
    finally:
        store.close()

    rc = cli.main(["backfill-capital-returns", "--data-dir", str(tmp_path), "--rebuild", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["documents_scanned"] == 1
    assert out["dividends_extracted"] == 1
    assert out["dividends_stored"] == 1
    assert out["buybacks_stored"] == 0

    assert (
        len(
            FilingsStore.read_dividend_declarations_readonly(
                tmp_path / "filings.sqlite3", ["alpha-us"]
            )
        )
        == 1
    )
    assert (
        FilingsStore.read_dividend_declarations_readonly(
            tmp_path / "filings.sqlite3", ["orphan-co"]
        )
        == []
    )
    assert (
        FilingsStore.read_buyback_events_readonly(tmp_path / "filings.sqlite3", ["orphan-co"]) == []
    )


# ---------------------------------------------------------------------------
# 4. Schema version guard, read-only CAS, filings-library init, and RO CLI
# ---------------------------------------------------------------------------


def test_rw_open_future_schema_version_raises_without_downgrade(tmp_path: Path) -> None:
    db_path = tmp_path / "future.sqlite3"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA user_version = 999;")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(
        RuntimeError, match=rf"Unsupported filings schema version 999 > {SCHEMA_VERSION}"
    ):
        FilingsStore(db_path)

    # Verify DB was NOT downgraded or mutated.
    verify_conn = sqlite3.connect(str(db_path))
    try:
        version = int(verify_conn.execute("PRAGMA user_version;").fetchone()[0])
        assert version == 999
    finally:
        verify_conn.close()


def test_readonly_cas_put_bytes_raises_permission_error(tmp_path: Path) -> None:
    cas = ContentAddressedStore(tmp_path / "cas-ro", readonly=True)
    with pytest.raises(PermissionError, match="read-only"):
        cas.put_bytes(b"should not be written")
    assert not (tmp_path / "cas-ro").exists()


def test_cli_init_idempotent_and_readonly_commands_fail_cleanly_on_missing_db(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing_dir = tmp_path / "uninitialized"

    # Read-only CLI commands fail cleanly with exit 1 and create no files on missing DB.
    for argv in (
        ["status", "--data-dir", str(missing_dir), "--all", "--json"],
        ["search", "revenue", "--data-dir", str(missing_dir), "--all", "--json"],
    ):
        rc = cli.main(argv)
        assert rc == 1
        err = capsys.readouterr().err
        assert "filings-library init" in err
        assert "filings-library sync" in err
        assert not missing_dir.exists()

    # filings-library init creates DB + CAS and is idempotent.
    rc1 = cli.main(["init", "--data-dir", str(missing_dir), "--json"])
    assert rc1 == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["schema_version"] == SCHEMA_VERSION
    assert (missing_dir / "filings.sqlite3").is_file()
    assert (missing_dir / "objects" / "sha256").is_dir()

    rc2 = cli.main(["init", "--data-dir", str(missing_dir), "--json"])
    assert rc2 == 0
    capsys.readouterr()

    # Now status and search succeed read-only.
    rc_status = cli.main(["status", "--data-dir", str(missing_dir), "--all", "--json"])
    assert rc_status == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["company_count"] == 0

    rc_search = cli.main(["search", "revenue", "--data-dir", str(missing_dir), "--all", "--json"])
    assert rc_search == 0
    assert json.loads(capsys.readouterr().out) == []


def test_admit_and_persist_blocks_late_link_downgrading_full_document(tmp_path: Path) -> None:
    """An existing full filing cannot be downgraded by a late ESEF link or duplicate external_id."""
    from filings_library.worker import (
        _REPORT_LINK,
        _admit_and_persist_document,
        _make_document_id,
        _store_link,
    )

    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        store.upsert_company(
            CompanyTarget(source_key="eu-bank", ticker="EUBK", exchange="XPAR", name="EU Bank")
        )
        raw_pdf = b"%PDF-1.4\nfull annual report bytes"
        raw_sha = hashlib.sha256(raw_pdf).hexdigest()
        md_bytes = b"# Annual Report 2025\n\nFull extracted notes."
        md_sha = hashlib.sha256(md_bytes).hexdigest()
        doc_id = _make_document_id("eu-bank", str(SourceAdapter.ESEF_XBRL), "esef-2025")

        full_doc = DocumentRecord(
            document_id=doc_id,
            source_key="eu-bank",
            adapter=SourceAdapter.ESEF_XBRL,
            external_id="esef-2025",
            form_type="ESEF",
            form_family=FormFamily.ANNUAL_REPORT,
            title="Annual Report 2025",
            filing_date="2026-03-01",
            period_end="2025-12-31",
            language="en",
            source_url="https://filings.xbrl.org/eu-bank/2025.zip",
            source_sha256=raw_sha,
            source_mime="application/pdf",
            source_bytes=len(raw_pdf),
            refetchable=True,
            is_amendment=False,
            converter_id="pdf-text",
            converter_version="1.0.0",
            markdown_sha256=md_sha,
            page_count=42,
        )
        cfg = SyncConfig()
        outcome = _admit_and_persist_document(
            store=store,
            cas=cas,
            doc_record=full_doc,
            sections=[
                ExtractedSection(
                    locator="page:1",
                    title="Overview",
                    ordinal=0,
                    markdown="Full extracted notes.",
                    ocr_used=False,
                )
            ],
            artifacts=[
                (raw_sha, ArtifactKind.MARKDOWN, "pdf-text", "1.0.0", md_sha, len(md_bytes))
            ],
            cfg=cfg,
            global_cap_bytes=cfg.global_cap_bytes,
            ref_date=date(2026, 4, 1),
            cas_blobs=(raw_pdf, md_bytes),
            allow_link_upgrade=True,
        )
        assert outcome == "ingested"

        # Late ESEF link with the same external_id must return "existing" and leave PDF + sections intact.
        late_cand = FilingCandidate(
            source_key="eu-bank",
            adapter=SourceAdapter.ESEF_XBRL,
            external_id="esef-2025",
            form_type="ESEF",
            form_family=FormFamily.ANNUAL_REPORT,
            title="Annual Report 2025",
            filing_date="2026-03-01",
            period_end="2025-12-31",
            source_url="https://filings.xbrl.org/eu-bank/2025-link.html",
            source_mime="text/html",
            language="en",
            refetchable=False,
        )
        link_outcome = _store_link(
            store,
            cas,
            late_cand,
            _REPORT_LINK,
            "Annual report at the ESEF index",
            cfg=cfg,
            global_cap_bytes=cfg.global_cap_bytes,
            ref_date=date(2026, 4, 1),
        )
        assert link_outcome == "existing"

        # Direct transactional call attempting link downgrade even with allow_link_upgrade=True is refused.
        link_doc = full_doc.model_copy(
            update={"converter_id": _REPORT_LINK, "source_mime": "text/html", "source_bytes": 10}
        )
        direct_outcome = _admit_and_persist_document(
            store=store,
            cas=cas,
            doc_record=link_doc,
            sections=[
                ExtractedSection(
                    locator="section:document",
                    title="Stub",
                    ordinal=0,
                    markdown="stub",
                    ocr_used=False,
                )
            ],
            artifacts=[],
            cfg=cfg,
            global_cap_bytes=cfg.global_cap_bytes,
            ref_date=date(2026, 4, 1),
            allow_link_upgrade=True,
        )
        assert direct_outcome == "existing"

        stored = store.get_document(doc_id)
        assert stored is not None
        assert stored.converter_id == "pdf-text"
        assert stored.source_bytes == len(raw_pdf)
        sections = store.get_sections(doc_id)
        assert len(sections) == 1
        assert sections[0].markdown == "Full extracted notes."

        # Explicit link-to-full upgrade when allow_link_upgrade=True IS permitted.
        link_only_cand = replace(late_cand, external_id="esef-2024", period_end="2024-12-31")
        assert (
            _store_link(
                store,
                cas,
                link_only_cand,
                _REPORT_LINK,
                "Annual report at the ESEF index",
                cfg=cfg,
                global_cap_bytes=cfg.global_cap_bytes,
                ref_date=date(2026, 4, 1),
            )
            == "ingested"
        )
        upgrade_id = _make_document_id("eu-bank", str(SourceAdapter.ESEF_XBRL), "esef-2024")
        upgrade_doc = full_doc.model_copy(
            update={
                "document_id": upgrade_id,
                "external_id": "esef-2024",
                "period_end": "2024-12-31",
                "source_url": "https://filings.xbrl.org/eu-bank/2024.zip",
            }
        )
        # Blocked when allow_link_upgrade=False
        assert (
            _admit_and_persist_document(
                store=store,
                cas=cas,
                doc_record=upgrade_doc,
                sections=[
                    ExtractedSection(
                        locator="page:1",
                        title="2024",
                        ordinal=0,
                        markdown="Full 2024 report.",
                        ocr_used=False,
                    )
                ],
                artifacts=[],
                cfg=cfg,
                global_cap_bytes=cfg.global_cap_bytes,
                ref_date=date(2026, 4, 1),
                allow_link_upgrade=False,
            )
            == "existing"
        )
        # Allowed when allow_link_upgrade=True
        assert (
            _admit_and_persist_document(
                store=store,
                cas=cas,
                doc_record=upgrade_doc,
                sections=[
                    ExtractedSection(
                        locator="page:1",
                        title="2024",
                        ordinal=0,
                        markdown="Full 2024 report.",
                        ocr_used=False,
                    )
                ],
                artifacts=[],
                cfg=cfg,
                global_cap_bytes=cfg.global_cap_bytes,
                ref_date=date(2026, 4, 1),
                allow_link_upgrade=True,
            )
            == "ingested"
        )
        upgraded = store.get_document(upgrade_id)
        assert upgraded is not None and upgraded.converter_id == "pdf-text"
    finally:
        store.close()
