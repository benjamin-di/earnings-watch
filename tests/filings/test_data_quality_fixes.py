"""Regression tests for #13: 6-K classification, future/undated dates, and cap eviction."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest

from filings_library.adapters import FilingCandidate
from filings_library.adapters.earnings_watch import EarningsWatchAdapter
from filings_library.adapters.sec_edgar import classify_6k_family, is_routine_6k
from filings_library.cas import ContentAddressedStore
from filings_library.models import (
    CompanyTarget,
    DocumentRecord,
    ExtractedDocument,
    FormFamily,
    LibraryTargetsPayload,
    SourceAdapter,
    VerifiedDocumentHint,
)
from filings_library.store import FilingsStore
from filings_library.worker import SyncConfig, sync_once


def test_classify_6k_family_requires_positive_results_signal():
    # Nu Holdings: bare "6-K" with earnings/financials filename -> results_release;
    # bare "6-K" with date-only filename -> current_report.
    assert classify_6k_family("6-K", "nufs3q26_6k.htm") == FormFamily.RESULTS_RELEASE
    assert classify_6k_family("6-K", "nupr3q26_6k.htm") == FormFamily.RESULTS_RELEASE
    assert classify_6k_family("6-K", "nufs2q26_6k.htm") == FormFamily.RESULTS_RELEASE
    assert classify_6k_family("6-K", "nu20261112_6k.htm") == FormFamily.CURRENT_REPORT
    assert classify_6k_family("6-K", "nu20261023_6k.htm") == FormFamily.CURRENT_REPORT
    assert classify_6k_family("FORM 6-K", "generic.htm") == FormFamily.CURRENT_REPORT

    # NatWest: genuine results/annual report -> results_release;
    # dividend/redemption/final terms/registration/own shares/voting rights -> current_report.
    assert (
        classify_6k_family("NATWEST GROUP PLC 2024 ANNUAL RESULTS", "ex99-1.htm")
        == FormFamily.RESULTS_RELEASE
    )
    assert (
        classify_6k_family("NATWEST GROUP PLC - ANNUAL REPORT", "ex99-1.htm")
        == FormFamily.RESULTS_RELEASE
    )
    assert classify_6k_family("DIVIDEND DECLARATION", "ex99-1.htm") == FormFamily.CURRENT_REPORT
    assert classify_6k_family("NOTICE OF REDEMPTION", "ex99-1.htm") == FormFamily.CURRENT_REPORT
    assert (
        classify_6k_family("PUBLICATION OF FINAL TERMS", "ex99-1.htm") == FormFamily.CURRENT_REPORT
    )
    assert (
        classify_6k_family("NATWEST GROUP PLC FILING OF REGISTRATION STATEMENT", "ex99-1.htm")
        == FormFamily.CURRENT_REPORT
    )
    assert (
        classify_6k_family("TRANSACTION IN OWN SHARES", "ex99-1.htm") == FormFamily.CURRENT_REPORT
    )
    assert classify_6k_family("TOTAL VOTING RIGHTS", "ex99-1.htm") == FormFamily.CURRENT_REPORT
    assert is_routine_6k("DIVIDEND DECLARATION", "ex99-1.htm") is True
    assert is_routine_6k("NOTICE OF REDEMPTION", "ex99-1.htm") is True


@pytest.mark.asyncio
async def test_earnings_watch_adapter_rejects_future_filing_date():
    adapter = EarningsWatchAdapter(resolver=lambda _h, _p: ["93.184.216.34"])
    company = CompanyTarget(
        source_key="lumentum",
        ticker="LITE",
        exchange="XNAS",
        name="Lumentum",
        verified_documents=(
            VerifiedDocumentHint(
                id="doc-future-with-first-seen",
                title="Lumentum Announces Fiscal Fourth Quarter 2026 Financial Results",
                url="https://ir.example.com/q4-2026-results.pdf",
                role="results_release",
                category="results_release",
                published_date="2026-12-31",
                first_seen="2026-08-20T12:00:00Z",
            ),
            VerifiedDocumentHint(
                id="doc-future-no-fallback",
                title="Future Only Release",
                url="https://ir.example.com/future-only.pdf",
                role="results_release",
                category="results_release",
                published_date="2027-06-30",
            ),
        ),
    )

    cands = await adapter.discover(company, today=date(2026, 11, 29))
    by_id = {c.external_id: c for c in cands}
    # Bogus future published_date falls back to valid first_seen or "undated".
    assert by_id["doc-future-with-first-seen"].filing_date == "2026-08-20"
    assert by_id["doc-future-no-fallback"].filing_date == "undated"


def test_store_repairs_future_dates_reclassifies_6k_and_orders_undated_last(tmp_path: Path):
    db_path = tmp_path / "filings.sqlite3"
    store = FilingsStore(db_path)
    store.upsert_company(CompanyTarget(source_key="acme", ticker="ACME", name="Acme"))
    for doc_id, adapter, form_type, family, fdate, title, url in [
        (
            "d-future",
            SourceAdapter.EARNINGS_WATCH,
            "results_release",
            FormFamily.RESULTS_RELEASE,
            "2099-12-31",
            "Future Dated Release",
            "https://ir.example.com/future.pdf",
        ),
        (
            "d-undated",
            SourceAdapter.EARNINGS_WATCH,
            "presentation",
            FormFamily.PRESENTATION,
            "undated",
            "Undated Deck",
            "https://ir.example.com/deck.pdf",
        ),
        (
            "d-valid",
            SourceAdapter.SEC_EDGAR,
            "10-K",
            FormFamily.ANNUAL_REPORT,
            "2026-02-15",
            "2025 Annual Report",
            "https://www.sec.gov/Archives/edgar/data/1/1/10k.htm",
        ),
        (
            "d-6k-bare",
            SourceAdapter.SEC_EDGAR,
            "6-K",
            FormFamily.RESULTS_RELEASE,
            "2026-10-23",
            "6-K",
            "https://www.sec.gov/Archives/edgar/data/1/2/nu20261023_6k.htm",
        ),
        (
            "d-6k-results",
            SourceAdapter.SEC_EDGAR,
            "6-K",
            FormFamily.RESULTS_RELEASE,
            "2026-11-12",
            "6-K",
            "https://www.sec.gov/Archives/edgar/data/1/3/nufs3q26_6k.htm",
        ),
    ]:
        store.upsert_document(
            DocumentRecord(
                document_id=doc_id,
                source_key="acme",
                adapter=adapter,
                external_id=doc_id,
                form_type=form_type,
                form_family=family,
                title=title,
                filing_date=fdate,
                period_end=None,
                language="en",
                source_url=url,
                source_sha256="a" * 64,
                source_mime="text/html",
                source_bytes=100,
                refetchable=True,
                is_amendment=False,
                supersedes_document_id=None,
                converter_id="test",
                converter_version="1",
                markdown_sha256="b" * 64,
                page_count=1,
            )
        )
    store.close()

    # Re-open triggers idempotent data repairs.
    reopened = FilingsStore(db_path)
    try:
        assert reopened.get_document("d-future").filing_date == "undated"  # type: ignore[union-attr]
        assert reopened.get_document("d-6k-bare").form_family == FormFamily.CURRENT_REPORT  # type: ignore[union-attr]
        assert reopened.get_document("d-6k-results").form_family == FormFamily.RESULTS_RELEASE  # type: ignore[union-attr]

        listed = reopened.list_documents(["acme"], source_key="acme", limit=10)
        ids = [d.document_id for d in listed]
        # Dated filings sort newest-first; undated rows come AFTER all dated rows.
        assert ids[:3] == ["d-6k-results", "d-6k-bare", "d-valid"]
        assert set(ids[3:]) == {"d-future", "d-undated"}

        # `since` must not return "undated" rows.
        since_ids = [d.document_id for d in reopened.list_documents(["acme"], since="2026-01-01")]
        assert "d-undated" not in since_ids
        assert "d-future" not in since_ids
    finally:
        reopened.close()


class _FakeAdapter:
    user_agent = "Test/1.0 (test@example.com)"

    def __init__(self, cands: list[FilingCandidate]) -> None:
        self._cands = cands

    async def discover(
        self, _company: CompanyTarget, *, today: date | None = None
    ) -> list[FilingCandidate]:
        del today
        return list(self._cands)

    async def fetch_company_facts(self, _company: CompanyTarget) -> list[object]:
        return []


class _FakeTargetsClient:
    def __init__(self, companies: list[CompanyTarget]) -> None:
        self._companies = companies

    async def fetch_targets(self) -> LibraryTargetsPayload:
        return LibraryTargetsPayload(
            generated_at="2026-11-29T00:00:00Z", companies=tuple(self._companies)
        )


class _FakeExtractorClient:
    async def extract(self, _raw: bytes, *, mime_type: str, filename: str) -> ExtractedDocument:
        del mime_type, filename
        return ExtractedDocument(
            converter_id="test",
            converter_version="1",
            locator_kind="section",
            markdown="# Annual Report\n\nRevenue 15000\n",
            page_count=1,
        )


@pytest.mark.asyncio
async def test_worker_evicts_oldest_current_reports_when_cap_reached_for_annual_report(
    tmp_path: Path,
):
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path / "cas")
    company = CompanyTarget(source_key="natwest", ticker="NWG", name="NatWest", sec_cik=844150)
    store.upsert_company(company)

    # Fill issuer up to per_issuer_max_docs=2 with routine current_report 6-K noise.
    for idx, fdate in enumerate(("2025-01-01", "2025-02-01")):
        store.upsert_document(
            DocumentRecord(
                document_id=f"cr-{idx}",
                source_key="natwest",
                adapter=SourceAdapter.SEC_EDGAR,
                external_id=f"cr-{idx}",
                form_type="6-K",
                form_family=FormFamily.CURRENT_REPORT,
                title="TRANSACTION IN OWN SHARES",
                filing_date=fdate,
                period_end=None,
                language="en",
                source_url=f"https://www.sec.gov/Archives/edgar/data/1/{idx}/cr.htm",
                source_sha256="a" * 64,
                source_mime="text/html",
                source_bytes=100,
                refetchable=True,
                is_amendment=False,
                supersedes_document_id=None,
                converter_id="test",
                converter_version="1",
                markdown_sha256="b" * 64,
                page_count=1,
            )
        )

    new_annual = FilingCandidate(
        source_key="natwest",
        adapter=SourceAdapter.SEC_EDGAR,
        external_id="20f-2026",
        form_type="20-F",
        form_family=FormFamily.ANNUAL_REPORT,
        title="NatWest 2025 Form 20-F",
        filing_date="2026-02-20",
        period_end="2025-12-31",
        source_url="https://www.sec.gov/Archives/edgar/data/1/99/20f.htm",
        source_mime="text/html",
        language="en",
        refetchable=True,
        is_amendment=False,
    )

    transport = httpx.MockTransport(
        lambda _req: httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"<html><body><h1>Annual Report</h1><p>Revenue 15000</p></body></html>",
        )
    )
    cfg = SyncConfig(
        per_issuer_max_docs=2, per_issuer_cap_bytes=10_000_000, global_cap_bytes=100_000_000
    )
    res = await sync_once(
        store=store,
        cas=cas,
        targets_client=_FakeTargetsClient([company]),  # type: ignore[arg-type]
        extractor_client=_FakeExtractorClient(),  # type: ignore[arg-type]
        config=cfg,
        sec_adapter=_FakeAdapter([new_annual]),  # type: ignore[arg-type]
        hkex_adapter=_FakeAdapter([]),  # type: ignore[arg-type]
        esef_adapter=_FakeAdapter([]),  # type: ignore[arg-type]
        asx_adapter=_FakeAdapter([]),  # type: ignore[arg-type]
        earnings_watch_adapter=_FakeAdapter([]),  # type: ignore[arg-type]
        download_transport=transport,
        url_resolver=lambda _h, _p: ["93.184.216.34"],
        today=date(2026, 11, 29),
    )
    assert res.documents_ingested == 1
    assert store.count_documents_for_issuer("natwest") == 2
    docs = store.list_documents(["natwest"], source_key="natwest", limit=10)
    assert any(d.form_type == "20-F" for d in docs)
    # Oldest current_report ("cr-0", 2025-01-01) was evicted, newer ("cr-1") kept.
    assert store.get_document("cr-0") is None
    assert store.get_document("cr-1") is not None
    store.close()


def test_announcement_wrapper_2hop_extracts_direct_pdf_asset():
    from earnings_watch.ir_harvest import (
        _extract_announcement_pdf_assets,
        _is_announcement_detail_url,
    )
    from earnings_watch.model.sources import Source

    source = Source(
        key="acme-au",
        issuer="Acme Holdings",
        name="Acme Holdings",
        ticker="ACM",
        exchange="XASX",
        fetch="websearch",
        period_scheme="half-year",
        fy_end_month=6,
        calendar_url="https://investors.example.com/key-dates",
        presentations_url="https://investors.example.com/investor-presentations",
    )
    detail_url = "https://investors.example.com/announcements/abc123-fy26-results-presentation"
    assert _is_announcement_detail_url(source, detail_url) is True
    assert (
        _is_announcement_detail_url(source, "https://investors.example.com/announcements") is False
    )

    html_body = (
        "<html><body><main><h1>FY26 Results Presentation</h1>"
        '<script>window.__DATA__={"pdfUrl":"https://cdn.example.com/announcement-pdfs/asx/7692162.pdf"};</script>'
        "</main></body></html>"
    )
    extracted = _extract_announcement_pdf_assets(
        source,
        detail_url,
        html_body,
        category="presentation",
        published_date="2026-08-20",
        fallback_title="FY26 Results Presentation",
    )
    assert len(extracted) == 1
    assert extracted[0]["url"] == "https://cdn.example.com/announcement-pdfs/asx/7692162.pdf"
    assert extracted[0]["category"] == "presentation"
    assert extracted[0]["published_date"] == "2026-08-20"
    assert extracted[0]["title"] == "FY26 Results Presentation"


@pytest.mark.asyncio
async def test_worker_falls_back_to_ir_asset_on_429_and_connect_error(tmp_path: Path):
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path / "cas")
    company = CompanyTarget(source_key="acme", ticker="ACME", name="Acme Corp")
    store.upsert_company(company)

    cands = [
        FilingCandidate(
            source_key="acme",
            adapter=SourceAdapter.EARNINGS_WATCH,
            external_id="ir-429",
            form_type="presentation",
            form_family=FormFamily.PRESENTATION,
            title="FY26 Results Presentation",
            filing_date="2026-08-20",
            period_end=None,
            source_url="https://investors.example.com/announcements/fy26-results",
            source_mime="application/pdf",
            language="en",
            refetchable=False,
            is_amendment=False,
            ir_asset_id="asset429",
        ),
        FilingCandidate(
            source_key="acme",
            adapter=SourceAdapter.EARNINGS_WATCH,
            external_id="ir-tls",
            form_type="results_release",
            form_family=FormFamily.RESULTS_RELEASE,
            title="Q3 2026 Interim Report",
            filing_date="2026-11-05",
            period_end=None,
            source_url="https://ir.example.com/quarterly-results/q3-2026.pdf",
            source_mime="application/pdf",
            language="en",
            refetchable=False,
            is_amendment=False,
            ir_asset_id="assettls",
        ),
    ]

    class _FallbackTargetsClient(_FakeTargetsClient):
        def __init__(self, companies: list[CompanyTarget]) -> None:
            super().__init__(companies)
            self.downloaded: list[str] = []

        async def download_ir_asset(
            self, asset_id: str, *, max_bytes: int = 0, timeout: float | None = None
        ) -> tuple[bytes, str]:
            del max_bytes, timeout
            self.downloaded.append(asset_id)
            return f"%PDF-1.4 fake {asset_id}".encode(), "application/pdf"

    def _handler(req: httpx.Request) -> httpx.Response:
        if "fy26-results" in str(req.url):
            return httpx.Response(429, request=req)
        raise httpx.ConnectError("SSL: CERTIFICATE_VERIFY_FAILED", request=req)

    targets_client = _FallbackTargetsClient([company])
    res = await sync_once(
        store=store,
        cas=cas,
        targets_client=targets_client,  # type: ignore[arg-type]
        extractor_client=_FakeExtractorClient(),  # type: ignore[arg-type]
        config=SyncConfig(),
        sec_adapter=_FakeAdapter([]),  # type: ignore[arg-type]
        hkex_adapter=_FakeAdapter([]),  # type: ignore[arg-type]
        esef_adapter=_FakeAdapter([]),  # type: ignore[arg-type]
        asx_adapter=_FakeAdapter([]),  # type: ignore[arg-type]
        earnings_watch_adapter=_FakeAdapter(cands),  # type: ignore[arg-type]
        download_transport=httpx.MockTransport(_handler),
        url_resolver=lambda _h, _p: ["93.184.216.34"],
        today=date(2026, 11, 29),
    )
    assert res.documents_ingested == 2
    assert set(targets_client.downloaded) == {"asset429", "assettls"}
    store.close()


@pytest.mark.asyncio
async def test_harvest_2hop_retries_browser_ua_on_429_and_uses_browser_links(tmp_path: Path):
    from types import SimpleNamespace

    from earnings_watch.ir_harvest import harvest_ir_assets
    from earnings_watch.model.sources import Source
    from earnings_watch.store.database import Catalogue, initialize

    db_path = tmp_path / "earnings.db"
    initialize(db_path)
    cat = Catalogue(db_path)
    source = Source(
        key="acme-au",
        issuer="Acme Holdings",
        name="Acme Holdings",
        ticker="ACM",
        exchange="XASX",
        fetch="websearch",
        period_scheme="half-year",
        fy_end_month=6,
        calendar_url="https://investors.example.com/key-dates",
        presentations_url="https://investors.example.com/investor-presentations",
    )
    cat.put_source(source)
    ann_url = "https://investors.example.com/announcements/xyz-fy26-results"
    cat.put_ir_asset(
        {
            "id": "ann1",
            "source_key": "acme-au",
            "url": ann_url,
            "category": "presentation",
            "role": "presentation",
            "title": "FY26 Results Presentation",
            "published_date": "2026-08-20",
            "period": None,
            "evidence": "FY26 Results Presentation",
            "evidence_url": "https://investors.example.com/investor-presentations",
            "first_seen": "2026-11-29T00:00:00+00:00",
        }
    )

    class _UaTransport:
        async def get(self, url: str, **kwargs):
            if url == ann_url:
                if "Mozilla/5.0" not in str(kwargs.get("user_agent") or ""):
                    req = httpx.Request("GET", url)
                    raise httpx.HTTPStatusError("429", request=req, response=httpx.Response(429))
                return SimpleNamespace(
                    status=200,
                    url=url,
                    content_type="text/html; charset=utf-8",
                    body=b'<html><body><a href="https://cdn.example.com/announcement-pdfs/asx/999.pdf">PDF</a></body></html>',
                )
            return SimpleNamespace(status=304, url=url, content_type="text/html", body=b"")

    found, _ = await harvest_ir_assets(cat, source, _UaTransport())  # type: ignore[arg-type]
    assert any(a["url"] == "https://cdn.example.com/announcement-pdfs/asx/999.pdf" for a in found)

    # Also verify browser.read cap.links fallback when transport raises ConnectError.
    class _FailingTransport:
        async def get(self, url: str, **kwargs):
            del kwargs
            raise httpx.ConnectError("TLS failure", request=httpx.Request("GET", url))

    class _FakeBrowser:
        async def read(self, url: str, **kwargs):
            del kwargs
            return SimpleNamespace(
                url=url,
                text="FY26 Results",
                links=[
                    {
                        "url": "https://cdn.example.com/announcement-pdfs/asx/888.pdf",
                        "title": "FY26 PDF",
                    }
                ],
            )

    found_browser, _ = await harvest_ir_assets(
        cat,
        source,
        _FailingTransport(),
        browser=_FakeBrowser(),  # type: ignore[arg-type]
    )
    assert any(
        a["url"] == "https://cdn.example.com/announcement-pdfs/asx/888.pdf" for a in found_browser
    )
