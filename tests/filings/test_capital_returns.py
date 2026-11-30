"""Behavioral tests for deterministic capital returns extraction, storage, CLI, and service API."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest

from filings_library.adapters import FilingCandidate
from filings_library.capital_returns import (
    derive_active_buybacks,
    extract_buyback_events,
    extract_dividend_declarations,
    is_us_domestic_issuer,
)
from filings_library.cas import ContentAddressedStore
from filings_library.cli import main as cli_main
from filings_library.extractor.app import ExtractorClient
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
from filings_library.worker import SyncConfig, sync_once


def _make_doc_meta(
    *,
    source_key: str = "acme-corp",
    document_id: str = "doc-001",
    form_type: str = "8-K",
    form_family: str = "current_report",
    title: str = "Current Report",
    filing_date: str = "2026-11-15",
    source_url: str = "https://example.com/filings/doc-001.htm",
) -> dict[str, Any]:
    return {
        "document_id": document_id,
        "source_key": source_key,
        "form_type": form_type,
        "form_family": form_family,
        "title": title,
        "filing_date": filing_date,
        "source_url": source_url,
        "source_sha256": hashlib.sha256(document_id.encode("utf-8")).hexdigest(),
    }


def _make_doc_record(
    *,
    doc_id: str,
    source_key: str,
    form_type: str,
    form_family: FormFamily,
    title: str,
    filing_date: str,
    adapter: SourceAdapter = SourceAdapter.SEC_EDGAR,
) -> DocumentRecord:
    sha = hashlib.sha256(f"{source_key}:{doc_id}".encode("utf-8")).hexdigest()
    return DocumentRecord(
        document_id=doc_id,
        source_key=source_key,
        adapter=adapter,
        external_id=f"ext-{doc_id}",
        form_type=form_type,
        form_family=form_family,
        title=title,
        filing_date=filing_date,
        source_url=f"https://example.com/filings/{doc_id}.htm",
        source_sha256=sha,
        source_mime="text/html",
        source_bytes=512,
        converter_id="html-ixbrl",
        converter_version="1.0.0",
    )


# ---------------------------------------------------------------------------
# 1. US domestic issuer classification
# ---------------------------------------------------------------------------


def test_is_us_domestic_issuer_excludes_fpi_and_non_us() -> None:
    us_co = CompanyTarget(
        source_key="alpha-us",
        ticker="ALPHA",
        exchange="XNAS",
        name="Alpha Corp",
        isin="US0000000001",
        sec_cik=100001,
    )
    uk_co = CompanyTarget(
        source_key="beta-uk",
        ticker="BETA",
        exchange="XLON",
        name="Beta PLC",
        isin="GB0000000002",
        sec_cik=None,
    )
    adr_fpi = CompanyTarget(
        source_key="gamma-adr",
        ticker="GAMMA",
        exchange="XNYS",
        name="Gamma Holdings Ltd",
        isin="KY0000000003",
        sec_cik=100003,
    )
    assert is_us_domestic_issuer(us_co, form_type="8-K") is True
    assert is_us_domestic_issuer(uk_co, form_type="RNS") is False
    # Foreign private issuer forms (6-K / 20-F) must never be treated as US T+1
    assert is_us_domestic_issuer(adr_fpi, form_type="6-K") is False
    assert is_us_domestic_issuer(adr_fpi, form_type="20-F") is False
    assert is_us_domestic_issuer(None, form_type="8-K") is False


# ---------------------------------------------------------------------------
# 2. Dividend extraction
# ---------------------------------------------------------------------------


def test_extract_dividend_us_t1_and_stated_dates() -> None:
    doc = _make_doc_meta(source_key="alpha-us", document_id="div-us-1", filing_date="2026-11-10")
    md = (
        "On November 10, 2026, the Board of Directors of Alpha Corp declared a quarterly cash "
        "dividend of $0.25 per share, payable on December 23, 2026 to shareholders of record "
        "as of December 9, 2026."
    )
    rows = extract_dividend_declarations(doc, md, is_us_issuer=True)
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "regular"
    assert row["amount"] == pytest.approx(0.25)
    assert row["currency"] == "USD"
    assert row["record_date"] == "2026-12-09"
    assert row["pay_date"] == "2026-12-23"
    # US T+1 derived ex_date == record_date
    assert row["ex_date"] == "2026-12-09"
    assert row["ex_date_basis"] == "derived_us_t1"
    assert row["dedupe_date"] == "2026-12-09"
    assert len(row["evidence"]) <= 360
    assert "$0.25" in row["evidence"]

    # Non-US issuer with the exact same text must NOT apply US T+1
    non_us_rows = extract_dividend_declarations(doc, md, is_us_issuer=False)
    assert len(non_us_rows) == 1
    assert non_us_rows[0]["ex_date"] is None
    assert non_us_rows[0]["ex_date_basis"] == "stated"
    assert non_us_rows[0]["dedupe_date"] == "2026-12-09"


def test_extract_dividend_stock_never_applies_us_t1() -> None:
    doc = _make_doc_meta(source_key="alpha-us", document_id="div-stock-1", filing_date="2026-11-10")
    md = (
        "Alpha Corp announced a Class C share distribution and stock dividend to stockholders "
        "of record on December 15, 2026, to be distributed on December 30, 2026."
    )
    rows = extract_dividend_declarations(doc, md, is_us_issuer=True)
    assert len(rows) == 1
    assert rows[0]["kind"] == "stock"
    assert rows[0]["ex_date"] is None
    assert rows[0]["ex_date_basis"] == "stated"
    assert rows[0]["record_date"] == "2026-12-15"
    assert rows[0]["pay_date"] == "2026-12-30"


@pytest.mark.parametrize(
    ("snippet", "expected_amount", "expected_currency", "expected_kind"),
    [
        (
            "The Board declared an interim dividend of 5.9 pence per ordinary share. "
            "Ex-dividend date: 14 May 2026. Record date: 15 May 2026. Payment date: 12 June 2026.",
            0.059,
            "GBP",
            "interim",
        ),
        (
            "The Board declared a final dividend of 5.9p per share. "
            "Shares will trade ex-dividend on 2026-08-13 and payment date is 2026-09-04.",
            0.059,
            "GBP",
            "final",
        ),
        (
            "Beta SA proposed a special cash dividend of €0.22 per share (total payout €500 million). "
            "Ex-dividend date: 23 December 2026. Payment date: 29 December 2026.",
            0.22,
            "EUR",
            "special",
        ),
        (
            "Gamma Ltd declared an interim dividend of HK$0.58 per share, payable on 2026-10-15 "
            "to shareholders of record on 2026-09-25.",
            0.58,
            "HKD",
            "interim",
        ),
        (
            "Delta Group declared a final dividend of RMB 0.50 per share with ex-dividend date "
            "10 July 2026 and pay date 28 July 2026.",
            0.50,
            "CNY",
            "final",
        ),
        (
            "Epsilon Inc declared a regular dividend of USD 1.73 per share, ex-date 2026-12-01, "
            "payment date 2026-12-18.",
            1.73,
            "USD",
            "regular",
        ),
    ],
)
def test_extract_dividend_currencies_and_kinds(
    snippet: str,
    expected_amount: float,
    expected_currency: str,
    expected_kind: str,
) -> None:
    doc = _make_doc_meta(form_family="results_release")
    rows = extract_dividend_declarations(doc, snippet, is_us_issuer=False)
    assert len(rows) == 1
    assert rows[0]["amount"] == pytest.approx(expected_amount)
    assert rows[0]["currency"] == expected_currency
    assert rows[0]["kind"] == expected_kind


def test_extract_dividend_gates_and_negatives() -> None:
    md = (
        "Board declared a quarterly cash dividend of $0.50 per share, "
        "payable on December 23, 2026 to shareholders of record on December 9, 2026."
    )
    # Ineligible form_family -> empty
    assert (
        extract_dividend_declarations(
            _make_doc_meta(form_family="annual_report"), md, is_us_issuer=True
        )
        == []
    )
    # No dividend keywords -> empty
    assert (
        extract_dividend_declarations(
            _make_doc_meta(), "Revenue increased 12% in Q3 2026.", is_us_issuer=True
        )
        == []
    )
    # Policy mention with no dates -> empty
    assert (
        extract_dividend_declarations(
            _make_doc_meta(),
            "Our dividend policy targets a 40% payout ratio over the cycle.",
            is_us_issuer=True,
        )
        == []
    )
    # Explicit no-dividend statement -> empty
    assert (
        extract_dividend_declarations(
            _make_doc_meta(),
            "The Board has not recommended a dividend for the period ending 2026-06-30.",
            is_us_issuer=False,
        )
        == []
    )


# ---------------------------------------------------------------------------
# 3. Buyback extraction & active derivation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "opening"),
    [
        ("Transaction in Own Shares", "Beta PLC announces that it purchased 120,000 shares today."),
        ("Purchase of Own Shares", "Gamma PLC purchased 50,000 ordinary shares for cancellation."),
        ("Purchase of Own Securities", "Delta Ltd announces daily repurchase of 10,000 shares."),
        ("Own Share Purchase", "Daily execution under existing mandate."),
        (
            "RNS Announcement",
            "Daily Share Buy-back Notice: 25,000 shares repurchased on 12 Oct 2026.",
        ),
    ],
)
def test_extract_buyback_excludes_daily_execution_notices(title: str, opening: str) -> None:
    doc = _make_doc_meta(title=title, form_family="current_report")
    md = f"{opening}\n\nThese purchases were made under the £500m share buyback programme."
    assert extract_buyback_events(doc, md) == []


def test_extract_buyback_uk_tranche_with_conditional_start() -> None:
    doc = _make_doc_meta(
        source_key="beta-uk",
        document_id="bb-uk-1",
        title="Commencement of £500m Share Buyback Programme",
        filing_date="2026-02-11",
    )
    md = (
        "Beta PLC announces the commencement of its £500m share buyback programme, "
        "following completion of the prior tranche, for up to 100 million ordinary shares.\n\n"
        "The programme will run from 11 February 2026 to 24 October 2026 and end no later than "
        "24 October 2026."
    )
    rows = extract_buyback_events(doc, md)
    assert len(rows) == 1
    row = rows[0]
    assert row["event_kind"] == "commenced"
    assert row["authorized_amount"] == pytest.approx(500_000_000.0)
    assert row["currency"] == "GBP"
    assert row["max_shares"] == pytest.approx(100_000_000.0)
    assert row["window_start"] == "2026-02-11"
    assert row["window_end"] == "2026-10-24"
    assert "following completion of the prior tranche" in row["window_note"].lower()
    assert row["program_key"] == "2026-gbp-500m"
    assert row["dedupe_date"] == "2026-10-24"


def test_extract_buyback_us_billion_authorization_and_extension() -> None:
    auth_doc = _make_doc_meta(
        source_key="alpha-us",
        document_id="bb-us-1",
        title="Item 8.01 Share Repurchase Program",
        filing_date="2026-04-20",
        form_family="results_release",
    )
    auth_md = (
        "On April 20, 2026, Alpha Corp's Board authorized a new $50 billion share repurchase "
        "program through December 31, 2027."
    )
    auth_rows = extract_buyback_events(auth_doc, auth_md)
    assert len(auth_rows) == 1
    assert auth_rows[0]["event_kind"] == "authorized"
    assert auth_rows[0]["authorized_amount"] == pytest.approx(50_000_000_000.0)
    assert auth_rows[0]["currency"] == "USD"
    assert auth_rows[0]["window_end"] == "2027-12-31"
    assert auth_rows[0]["program_key"] == "2026-usd-50b"

    # Euro billion format
    eu_doc = _make_doc_meta(
        source_key="gamma-eu",
        document_id="bb-eu-1",
        title="Extension of Share Buyback Programme",
        filing_date="2026-05-01",
    )
    eu_md = (
        "Gamma SE announced the extension of its €1.5bn share buy-back programme "
        "until 31 December 2026."
    )
    eu_rows = extract_buyback_events(eu_doc, eu_md)
    assert len(eu_rows) == 1
    assert eu_rows[0]["event_kind"] == "extended"
    assert eu_rows[0]["authorized_amount"] == pytest.approx(1_500_000_000.0)
    assert eu_rows[0]["currency"] == "EUR"
    assert eu_rows[0]["window_end"] == "2026-12-31"
    assert eu_rows[0]["program_key"] == "2026-eur-1.5b"


def test_derive_active_buybacks_lifecycle_and_expiry() -> None:
    as_of = date(2026, 11, 30)
    events = [
        # Program 1: commenced then completed -> excluded
        {
            "source_key": "beta-uk",
            "program_key": "2026-gbp-500m",
            "event_kind": "commenced",
            "authorized_amount": 500_000_000.0,
            "currency": "GBP",
            "announced_date": "2026-02-01",
            "window_end": "2026-12-31",
            "dedupe_date": "2026-12-31",
            "document_id": "d1",
            "extracted_at": "2026-02-01T10:00:00Z",
        },
        {
            "source_key": "beta-uk",
            "program_key": "2026-gbp-500m",
            "event_kind": "completed",
            "authorized_amount": 500_000_000.0,
            "currency": "GBP",
            "announced_date": "2026-09-15",
            "window_end": "2026-12-31",
            "dedupe_date": "2026-12-31",
            "document_id": "d2",
            "extracted_at": "2026-09-15T10:00:00Z",
        },
        # Program 2: authorized then extended -> active with extended window_end
        {
            "source_key": "alpha-us",
            "program_key": "2026-usd-2b",
            "event_kind": "authorized",
            "authorized_amount": 2_000_000_000.0,
            "currency": "USD",
            "announced_date": "2026-01-10",
            "window_end": "2026-12-31",
            "dedupe_date": "2026-12-31",
            "document_id": "d3",
            "extracted_at": "2026-01-10T10:00:00Z",
        },
        {
            "source_key": "alpha-us",
            "program_key": "2026-usd-2b",
            "event_kind": "extended",
            "authorized_amount": None,
            "currency": "",
            "announced_date": "2026-11-01",
            "window_end": "2027-06-30",
            "dedupe_date": "2027-06-30",
            "document_id": "d4",
            "extracted_at": "2026-11-01T10:00:00Z",
        },
        # Program 3: expired window_end -> excluded
        {
            "source_key": "gamma-eu",
            "program_key": "2025-eur-500m",
            "event_kind": "commenced",
            "authorized_amount": 500_000_000.0,
            "currency": "EUR",
            "announced_date": "2025-10-01",
            "window_end": "2026-10-31",
            "dedupe_date": "2026-10-31",
            "document_id": "d5",
            "extracted_at": "2025-10-01T10:00:00Z",
        },
        # Program 4: open-ended (no window_end), announced within 365d -> active
        {
            "source_key": "delta-us",
            "program_key": "2026-usd-1b",
            "event_kind": "authorized",
            "authorized_amount": 1_000_000_000.0,
            "currency": "USD",
            "announced_date": "2026-06-01",
            "window_end": None,
            "dedupe_date": "2026-06-01",
            "document_id": "d6",
            "extracted_at": "2026-06-01T10:00:00Z",
        },
        # Program 5: open-ended, stale (> 365d) -> excluded
        {
            "source_key": "delta-us",
            "program_key": "2024-usd-1b",
            "event_kind": "authorized",
            "authorized_amount": 1_000_000_000.0,
            "currency": "USD",
            "announced_date": "2024-05-01",
            "window_end": None,
            "dedupe_date": "2024-05-01",
            "document_id": "d7",
            "extracted_at": "2024-05-01T10:00:00Z",
        },
    ]

    active = derive_active_buybacks(events, as_of=as_of)
    keys = [(a["source_key"], a["program_key"]) for a in active]
    assert keys == [("alpha-us", "2026-usd-2b"), ("delta-us", "2026-usd-1b")]
    alpha = active[0]
    assert alpha["status"] == "extended"
    assert alpha["authorized_amount"] == pytest.approx(2_000_000_000.0)
    assert alpha["currency"] == "USD"
    assert alpha["window_end"] == "2027-06-30"
    assert alpha["event_count"] == 2


# ---------------------------------------------------------------------------
# 4. Store persistence & read-only graceful fallback
# ---------------------------------------------------------------------------


def test_store_upsert_list_and_readonly_missing_tables(tmp_path: Path) -> None:
    db_path = tmp_path / "filings.sqlite3"
    store = FilingsStore(db_path)
    try:
        div_rows = [
            {
                "source_key": "alpha-us",
                "kind": "regular",
                "dedupe_date": "2026-12-09",
                "amount": 0.25,
                "currency": "USD",
                "record_date": "2026-12-09",
                "ex_date": "2026-12-09",
                "ex_date_basis": "derived_us_t1",
                "pay_date": "2026-12-23",
                "document_id": "doc-1",
                "evidence": "Declared $0.25 per share.",
            },
            {
                "source_key": "beta-uk",
                "kind": "interim",
                "dedupe_date": "2026-08-14",
                "amount": 0.059,
                "currency": "GBP",
                "ex_date": "2026-08-14",
                "pay_date": "2026-09-10",
                "document_id": "doc-2",
                "evidence": "Interim dividend 5.9p.",
            },
        ]
        assert store.upsert_dividend_declarations(div_rows) == 2
        # Upsert again with stated ex_date -> idempotent count, updates basis
        assert (
            store.upsert_dividend_declarations(
                [
                    {
                        "source_key": "alpha-us",
                        "kind": "regular",
                        "dedupe_date": "2026-12-09",
                        "ex_date": "2026-12-09",
                        "ex_date_basis": "stated",
                    }
                ]
            )
            == 1
        )
        all_divs = store.list_dividend_declarations()
        assert len(all_divs) == 2
        alpha_div = next(d for d in all_divs if d["source_key"] == "alpha-us")
        assert alpha_div["amount"] == pytest.approx(0.25)
        assert alpha_div["ex_date_basis"] == "stated"

        filtered = store.list_dividend_declarations(
            ["alpha-us"], from_date="2026-12-01", to_date="2026-12-31"
        )
        assert len(filtered) == 1
        assert filtered[0]["source_key"] == "alpha-us"
        assert store.list_dividend_declarations([]) == []

        bb_rows = [
            {
                "source_key": "alpha-us",
                "program_key": "2026-usd-5b",
                "event_kind": "authorized",
                "dedupe_date": "2027-12-31",
                "authorized_amount": 5_000_000_000.0,
                "currency": "USD",
                "announced_date": "2026-11-01",
                "window_end": "2027-12-31",
                "document_id": "doc-bb-1",
                "evidence": "Authorized $5bn repurchase.",
            }
        ]
        assert store.upsert_buyback_events(bb_rows) == 1
        assert len(store.list_buyback_events(["alpha-us"])) == 1
        assert store.list_buyback_events([]) == []
    finally:
        store.close()

    # Pure read-only helpers
    assert len(FilingsStore.read_dividend_declarations_readonly(db_path, ["alpha-us"])) == 1
    assert len(FilingsStore.read_buyback_events_readonly(db_path, ["alpha-us"])) == 1
    assert FilingsStore.read_dividend_declarations_readonly(tmp_path / "missing.sqlite3") == []
    assert FilingsStore.read_buyback_events_readonly(tmp_path / "missing.sqlite3") == []

    # Simulate an older DB without the two new tables -> readonly returns [] gracefully
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DROP TABLE dividend_declarations")
        conn.execute("DROP TABLE buyback_events")
        conn.commit()
    finally:
        conn.close()

    ro = FilingsStore.open_readonly(db_path)
    try:
        assert ro.list_dividend_declarations() == []
        assert ro.list_buyback_events() == []
    finally:
        ro.close()


# ---------------------------------------------------------------------------
# 5. Worker ingest hook
# ---------------------------------------------------------------------------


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


@pytest.mark.asyncio
async def test_worker_ingest_extracts_capital_returns(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        company = CompanyTarget(
            source_key="alpha-us",
            ticker="ALPHA",
            exchange="XNAS",
            name="Alpha Corp",
            isin="US0000000001",
            sec_cik=100001,
        )
        html_body = (
            "<html><body><h1>Item 8.01 Other Events</h1>"
            "<p>On November 20, 2026, Alpha Corp declared a quarterly cash dividend of $0.40 per share, "
            "payable on December 28, 2026 to shareholders of record on December 14, 2026.</p>"
            "<p>Separately, the Board authorized a $3 billion share repurchase program through "
            "December 31, 2027.</p>"
            "</body></html>"
        ).encode("utf-8")

        cand = FilingCandidate(
            source_key="alpha-us",
            adapter=SourceAdapter.EARNINGS_WATCH,
            external_id="ew-capret-1",
            form_type="8-K",
            form_family=FormFamily.CURRENT_REPORT,
            title="Alpha Corp 8-K Capital Return",
            filing_date="2026-11-20",
            source_url="https://example.com/alpha/8k-capret.html",
            source_mime="text/html",
        )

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
            config=SyncConfig(enable_webcast_asr=False),
            earnings_watch_adapter=_StubAdapter([cand]),  # type: ignore[arg-type]
            hkex_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            esef_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            asx_adapter=_EmptyAdapter(),  # type: ignore[arg-type]
            download_transport=httpx.MockTransport(_handler),
            url_resolver=lambda _host, _port: ["93.184.216.34"],
            today=date(2026, 11, 30),
        )
        assert res.documents_ingested == 1
        assert res.errors == []

        divs = store.list_dividend_declarations(["alpha-us"])
        assert len(divs) == 1
        assert divs[0]["amount"] == pytest.approx(0.40)
        assert divs[0]["ex_date"] == "2026-12-14"
        assert divs[0]["ex_date_basis"] == "derived_us_t1"

        bbs = store.list_buyback_events(["alpha-us"])
        assert len(bbs) == 1
        assert bbs[0]["authorized_amount"] == pytest.approx(3_000_000_000.0)
        assert bbs[0]["window_end"] == "2027-12-31"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 6. CLI backfill-capital-returns & FilingsService scoped Read API
# ---------------------------------------------------------------------------


def test_cli_backfill_capital_returns_dry_run_and_apply(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    try:
        store.upsert_company(
            CompanyTarget(
                source_key="alpha-us",
                ticker="ALPHA",
                exchange="XNAS",
                name="Alpha Corp",
                isin="US0000000001",
                sec_cik=100001,
            )
        )
        store.upsert_company(
            CompanyTarget(
                source_key="beta-uk",
                ticker="BETA",
                exchange="XLON",
                name="Beta PLC",
                isin="GB0000000002",
            )
        )
        doc1 = _make_doc_record(
            doc_id="doc-alpha-1",
            source_key="alpha-us",
            form_type="8-K",
            form_family=FormFamily.CURRENT_REPORT,
            title="Alpha Q4 Dividend",
            filing_date="2026-11-18",
        )
        doc2 = _make_doc_record(
            doc_id="doc-beta-1",
            source_key="beta-uk",
            form_type="RNS",
            form_family=FormFamily.CURRENT_REPORT,
            title="Commencement of £250m Share Buyback Programme",
            filing_date="2026-11-19",
            adapter=SourceAdapter.EARNINGS_WATCH,
        )
        store.upsert_document(doc1)
        store.replace_sections(
            doc1.document_id,
            [
                ExtractedSection(
                    locator="section:0",
                    title="Dividend",
                    ordinal=0,
                    markdown=(
                        "Alpha Corp declared a quarterly cash dividend of $0.30 per share, "
                        "payable December 30, 2026 to shareholders of record December 15, 2026."
                    ),
                )
            ],
        )
        store.upsert_document(doc2)
        store.replace_sections(
            doc2.document_id,
            [
                ExtractedSection(
                    locator="section:0",
                    title="Buyback",
                    ordinal=0,
                    markdown=(
                        "Beta PLC announces commencement of a £250m share buyback programme "
                        "from 20 November 2026 to 30 June 2027."
                    ),
                )
            ],
        )
    finally:
        store.close()

    # Dry-run writes nothing
    rc = cli_main(["backfill-capital-returns", "--data-dir", str(tmp_path), "--dry-run", "--json"])
    assert rc == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["dry_run"] is True
    assert dry_out["documents_scanned"] == 2
    assert dry_out["dividends_extracted"] == 1
    assert dry_out["buybacks_extracted"] == 1
    assert dry_out["dividends_stored"] == 0
    assert dry_out["buybacks_stored"] == 0

    assert FilingsStore.read_dividend_declarations_readonly(tmp_path / "filings.sqlite3") == []
    assert FilingsStore.read_buyback_events_readonly(tmp_path / "filings.sqlite3") == []

    # Scoped backfill for alpha-us only
    rc = cli_main(
        [
            "backfill-capital-returns",
            "--data-dir",
            str(tmp_path),
            "--source-key",
            "alpha-us",
            "--json",
        ]
    )
    assert rc == 0
    alpha_out = json.loads(capsys.readouterr().out)
    assert alpha_out["documents_scanned"] == 1
    assert alpha_out["dividends_stored"] == 1
    assert alpha_out["buybacks_stored"] == 0

    # Full backfill
    rc = cli_main(["backfill-capital-returns", "--data-dir", str(tmp_path), "--json"])
    assert rc == 0
    full_out = json.loads(capsys.readouterr().out)
    assert full_out["documents_scanned"] == 2
    assert full_out["dividends_stored"] == 1
    assert full_out["buybacks_stored"] == 1


@pytest.mark.asyncio
async def test_service_capital_returns_enforces_scope(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        store.upsert_company(
            CompanyTarget(
                source_key="alpha-us",
                ticker="ALPHA",
                exchange="XNAS",
                name="Alpha Corp",
            )
        )
        store.upsert_company(
            CompanyTarget(
                source_key="beta-uk",
                ticker="BETA",
                exchange="XLON",
                name="Beta PLC",
            )
        )
        store.upsert_dividend_declarations(
            [
                {
                    "source_key": "alpha-us",
                    "kind": "regular",
                    "dedupe_date": "2099-03-15",
                    "amount": 0.35,
                    "currency": "USD",
                    "ex_date": "2099-03-15",
                    "pay_date": "2099-03-30",
                    "document_id": "d-a1",
                },
                {
                    "source_key": "beta-uk",
                    "kind": "interim",
                    "dedupe_date": "2099-04-10",
                    "amount": 0.10,
                    "currency": "GBP",
                    "ex_date": "2099-04-10",
                    "pay_date": "2099-04-28",
                    "document_id": "d-b1",
                },
            ]
        )
        store.upsert_buyback_events(
            [
                {
                    "source_key": "alpha-us",
                    "program_key": "2099-usd-1b",
                    "event_kind": "commenced",
                    "dedupe_date": "2099-12-31",
                    "authorized_amount": 1_000_000_000.0,
                    "currency": "USD",
                    "announced_date": "2099-01-10",
                    "window_end": "2099-12-31",
                    "document_id": "d-a2",
                },
                {
                    "source_key": "beta-uk",
                    "program_key": "2099-gbp-500m",
                    "event_kind": "commenced",
                    "dedupe_date": "2099-12-31",
                    "authorized_amount": 500_000_000.0,
                    "currency": "GBP",
                    "announced_date": "2099-01-15",
                    "window_end": "2099-12-31",
                    "document_id": "d-b2",
                },
            ]
        )

        resolver = StaticScopeResolver({"alice": ["alpha-us"], "bob": ["beta-uk"]})
        svc = FilingsService(store, cas, resolver)

        # Alice can query alpha-us (by source_key or ticker), NOT beta-uk
        alpha_data = await svc.get_company_capital_returns("alice", "ALPHA")
        assert alpha_data["source_key"] == "alpha-us"
        assert len(alpha_data["dividends"]) == 1
        assert len(alpha_data["buybacks"]) == 1
        assert len(alpha_data["active_buybacks"]) == 1

        with pytest.raises(DocumentNotFoundError):
            await svc.get_company_capital_returns("alice", "beta-uk")

        summary = await svc.list_capital_returns_summary("alice")
        assert list(summary.keys()) == ["alpha-us"]
        assert summary["alpha-us"]["next_dividend"]["amount"] == pytest.approx(0.35)
        assert len(summary["alpha-us"]["active_buybacks"]) == 1

        empty_summary = await svc.list_capital_returns_summary("charlie")
        assert empty_summary == {}
    finally:
        store.close()


def test_daily_cancellation_notice_after_6k_cover_is_excluded() -> None:
    """Daily LSE cancellation notices after 6-K cover boilerplate must not emit buyback events."""
    cover = "UNITED STATES SECURITIES AND EXCHANGE COMMISSION\n" + ("Form 6-K boilerplate.\n" * 40)
    body = (
        'Alpha Bank PLC (the "Company") announces that it has purchased for cancellation '
        "the following number of its ordinary shares of 25 pence each on the London Stock "
        "Exchange as part of its buy-back programme announced on 29 July 2026:\n\n"
        "| Date of purchase: | 2 November 2026 |\n"
        "| Highest price paid per share: | 4.25 |\n"
    )
    doc = {
        "document_id": "doc-daily-cancel",
        "source_key": "alpha-bank",
        "form_family": "current_report",
        "title": "6-K",
        "filing_date": "2026-11-02",
        "source_url": "https://sec.example.com/alpha-6k-daily",
        "source_sha256": "deadbeef",
    }
    assert extract_buyback_events(doc, cover + "\n\n" + body) == []


def test_dividend_rejects_far_future_clause_and_unscored_amounts() -> None:
    """Debt/M&A clauses >400d out or amounts far from 'per share'/'dividend' must not match."""
    markdown = (
        "Under the transaction agreement, the $8.7 fee is payable on December 31, 2026. "
        "Certain restrictions on dividends apply prior to closing."
    )
    doc = {
        "document_id": "doc-deal-clause",
        "source_key": "beta-tech",
        "form_family": "current_report",
        "title": "8-K · Item 1.01",
        "filing_date": "2025-04-14",
        "source_url": "https://sec.example.com/beta-8k",
        "source_sha256": "cafebabe",
    }
    assert extract_dividend_declarations(doc, markdown, is_us_issuer=True) == []


def test_dividend_does_not_backtrack_total_millions_and_prefers_pence_per_share() -> None:
    """'£955 million or 12.0 pence per ordinary share' must extract 0.12 GBP, never 95.0 GBP."""
    markdown = (
        "Alpha Bank plc announces an interim dividend for 2026 of £955 million or "
        "12.0 pence per ordinary share. The interim dividend will be paid on "
        "18 September 2026 to shareholders on the register on 14 August 2026."
    )
    doc = {
        "document_id": "doc-nwg-div",
        "source_key": "alpha-bank",
        "form_family": "results_release",
        "title": "Interim Results 2026",
        "filing_date": "2026-07-31",
        "source_url": "https://sec.example.com/alpha-6k",
        "source_sha256": "aaa111",
    }
    rows = extract_dividend_declarations(doc, markdown, is_us_issuer=False)
    assert len(rows) == 1
    assert rows[0]["amount"] == 0.12
    assert rows[0]["currency"] == "GBP"
    assert rows[0]["pay_date"] == "2026-09-18"
    assert rows[0]["ex_date"] is None


def test_dividend_extracts_will_pay_phrasing_and_skips_preferred_stock() -> None:
    """'will pay its next quarterly cash dividend of $0.25 per share on <date>' captures pay_date."""
    us_md = (
        "Gamma Corp will pay its next quarterly cash dividend of $0.25 per share on "
        "December 23, 2026, to all shareholders of record on December 2, 2026."
    )
    doc_us = {
        "document_id": "doc-gamma-q3",
        "source_key": "gamma-corp",
        "form_family": "results_release",
        "title": "Q3 Results",
        "filing_date": "2026-11-18",
        "source_url": "https://sec.example.com/gamma-8k",
        "source_sha256": "bbb222",
    }
    rows = extract_dividend_declarations(doc_us, us_md, is_us_issuer=True)
    assert len(rows) == 1
    assert rows[0]["amount"] == 0.25
    assert rows[0]["ex_date"] == "2026-12-02"
    assert rows[0]["pay_date"] == "2026-12-23"

    pref_md = (
        "In October 2026, the Board declared a quarterly cash dividend of $15.63 per share on "
        "each of our Series A and Series B mandatory convertible preferred stock, payable on "
        "November 15, 2026 to holders of record on November 1, 2026."
    )
    assert extract_dividend_declarations(doc_us, pref_md, is_us_issuer=True) == []


def test_buyback_skips_remaining_authorization_status_only_paragraphs() -> None:
    """Quarterly 'had $62.2 billion remaining under its share repurchase authorization' is not a new program."""
    status_md = (
        "During the first nine months of fiscal 2026, Gamma returned $37.0 billion to shareholders. "
        "As of the end of the third quarter, the company had $62.2 billion remaining under its "
        "share repurchase authorization."
    )
    doc = {
        "document_id": "doc-gamma-rem",
        "source_key": "gamma-corp",
        "form_family": "results_release",
        "title": "Q3 Results",
        "filing_date": "2026-11-18",
        "source_url": "https://sec.example.com/gamma-rem",
        "source_sha256": "ccc333",
    }
    assert extract_buyback_events(doc, status_md) == []


def test_eu_bank_undated_launch_completion_italian_and_share_cancellation() -> None:
    """Continental EU bank patterns: undated PDF launch, completed-over-begun, Italian miliardi, share cancellation."""
    # 1. Undated interim report with newly launched EUR 1.2bn tranche (began 4 September 2026)
    launch_md = (
        "Interim report as at 30 September 2026\n\n"
        "Delta Bank has launched another share buyback programme. Following approval by the ECB, "
        "the Board decided on 3 September 2026 to launch another share buyback programme of €1.2bn. "
        "The buyback began on 4 September 2026 and shares repurchased will be cancelled."
    )
    doc_launch = {
        "document_id": "doc-delta-q3",
        "source_key": "delta-bank",
        "form_family": "results_release",
        "title": "Interim report as at 30 September 2026",
        "filing_date": "undated",
        "source_url": "https://ir.delta-bank.example.com/q3-2026.pdf",
        "source_sha256": "ddd444",
    }
    ev_launch = extract_buyback_events(doc_launch, launch_md)
    assert len(ev_launch) == 1
    assert ev_launch[0]["event_kind"] == "commenced"
    assert ev_launch[0]["authorized_amount"] == 1_200_000_000.0
    assert ev_launch[0]["currency"] == "EUR"
    assert ev_launch[0]["window_start"] == "2026-09-04"
    assert ev_launch[0]["announced_date"] == "2026-09-03"
    assert ev_launch[0]["program_key"] == "2026-eur-1.2b"

    # 2. Completion report mentioning when the programme "had begun" must classify as completed
    comp_md = (
        "Delta Bank completed a share buyback. On 9 March 2026, Delta Bank successfully completed "
        "its sixth share buyback programme. Delta Bank had begun the buyback, with a volume of "
        "€524m, on 12 February 2026."
    )
    doc_comp = {**doc_launch, "document_id": "doc-delta-q1", "title": "Q1 2026 Interim Report"}
    ev_comp = extract_buyback_events(doc_comp, comp_md)
    assert len(ev_comp) == 1
    assert ev_comp[0]["event_kind"] == "completed"
    assert ev_comp[0]["authorized_amount"] == 524_000_000.0
    assert ev_comp[0]["announced_date"] == "2026-03-09"

    # 3. Italian buyback paragraph with "2,3 miliardi" and "concluso"
    it_md = (
        "Resoconto intermedio al 30 settembre 2026\n\n"
        "Nel corso del terzo trimestre è stato portato avanti e successivamente concluso il "
        "programma di acquisto di azioni proprie finalizzato all'annullamento (buyback), "
        "autorizzato dalla BCE e approvato dall'Assemblea del 30 aprile 2026 per un esborso "
        "complessivo massimo di 2,3 miliardi."
    )
    doc_it = {
        "document_id": "doc-epsilon-q3",
        "source_key": "epsilon-bank",
        "form_family": "results_release",
        "title": "Resoconto intermedio al 30 settembre 2026",
        "filing_date": "undated",
        "source_url": "https://ir.epsilon-bank.example.com/q3.pdf",
        "source_sha256": "eee555",
    }
    ev_it = extract_buyback_events(doc_it, it_md)
    assert len(ev_it) == 1
    assert ev_it[0]["event_kind"] == "completed"
    assert ev_it[0]["authorized_amount"] == 2_300_000_000.0
    assert ev_it[0]["currency"] == "EUR"
    assert ev_it[0]["announced_date"] == "2026-04-30"


def test_buyback_skips_progress_updates_and_remaining_amounts() -> None:
    """Quarterly progress updates ('repurchased and cancelled a further', 'purchased around', 'executed approx') must not emit new programs."""
    doc = {
        "document_id": "doc-prog",
        "source_key": "alpha-bank",
        "form_family": "results_release",
        "title": "Q3 2026 Results",
        "filing_date": "2026-10-25",
        "source_url": "https://sec.example.com/alpha-q3",
        "source_sha256": "fff666",
    }
    nwg_progress = (
        "As part of the ongoing on-market share buyback programme, Alpha Bank plc has "
        "repurchased and cancelled a further 23.99 million shares since December 2025 for a "
        "total consideration of £156.76 million."
    )
    asml_progress = (
        "Update share buyback program and dividend: In the third quarter, we purchased around "
        "€4.1 billion worth of shares under the current 2026-2028 share buyback program."
    )
    pren_progress = (
        "Alpha executed approximately $19 million of previously announced $40 million share "
        "buyback program."
    )
    assert extract_buyback_events(doc, nwg_progress) == []
    assert extract_buyback_events(doc, asml_progress) == []
    assert extract_buyback_events(doc, pren_progress) == []

    # When both remaining balance AND a new approval appear in the same paragraph, pick the new approval!
    nvda_mixed = (
        "As of the end of the second quarter, the company had $14.7 billion remaining under its "
        "share repurchase authorization. On August 26, 2025, the Board approved an additional "
        "$60 billion to its share repurchase authorization."
    )
    rows = extract_buyback_events({**doc, "filing_date": "2025-08-27"}, nvda_mixed)
    assert len(rows) == 1
    assert rows[0]["authorized_amount"] == 60_000_000_000.0
