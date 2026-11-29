"""Tests for optional read-only shared news-archive integration in Filings UI & MCP."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import httpx

from earnings_watch.connections import create_app
from earnings_watch.model.sources import FetchStrategy, PeriodScheme, Source
from earnings_watch.settings import Settings
from earnings_watch.store.database import Catalogue, PersonalStore, add_person, initialize
from earnings_watch.store.news_archive import (
    build_company_search_terms,
    get_archived_article,
    search_company_articles,
)


def _create_synthetic_news_archive_db(path: Path, articles: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE articles (
                id TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                provider_article_id TEXT NOT NULL,
                canonical_url TEXT NOT NULL,
                headline TEXT NOT NULL,
                authors_json TEXT NOT NULL,
                published TEXT,
                section TEXT,
                current_extraction_id INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE fetches (
                id INTEGER PRIMARY KEY,
                provider TEXT NOT NULL,
                provider_article_id TEXT,
                article_id TEXT,
                requested_url TEXT NOT NULL,
                final_url TEXT NOT NULL,
                http_status INTEGER NOT NULL,
                content_type TEXT,
                retry_after REAL,
                retrieved_at TEXT NOT NULL,
                session_cookie_present INTEGER NOT NULL,
                raw_sha256 TEXT NOT NULL,
                evidence_sha256 TEXT NOT NULL,
                raw_html_gzip BLOB NOT NULL,
                assessment_json TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                seen_count INTEGER NOT NULL DEFAULT 1,
                serving_transport TEXT
            );
            CREATE TABLE extractions (
                id INTEGER PRIMARY KEY,
                article_id TEXT NOT NULL,
                fetch_id INTEGER NOT NULL,
                extractor_name TEXT NOT NULL,
                extractor_version TEXT NOT NULL,
                policy_version TEXT NOT NULL,
                assessment_schema_version INTEGER NOT NULL,
                body_markdown TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                word_count INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE VIRTUAL TABLE article_fts USING fts5(
                article_id UNINDEXED,
                headline,
                body_markdown,
                tokenize = 'unicode61'
            );
            PRAGMA user_version = 4;
            """
        )
        for idx, item in enumerate(articles, start=1):
            aid = item["id"]
            provider = item["provider"]
            url = item["url"]
            headline = item["headline"]
            body = item["body_markdown"]
            published = item.get("published")
            retrieved_at = item.get("retrieved_at", "2026-11-28T12:00:00Z")
            authors = json.dumps(item.get("authors", []))
            section = item.get("section")
            words = len(body.split())
            conn.execute(
                """
                INSERT INTO articles(
                    id, provider, provider_article_id, canonical_url, headline,
                    authors_json, published, section, current_extraction_id,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    aid,
                    provider,
                    aid,
                    url,
                    headline,
                    authors,
                    published,
                    section,
                    retrieved_at,
                    retrieved_at,
                ),
            )
            conn.execute(
                """
                INSERT INTO fetches(
                    id, provider, provider_article_id, article_id, requested_url, final_url,
                    http_status, content_type, retry_after, retrieved_at, session_cookie_present,
                    raw_sha256, evidence_sha256, raw_html_gzip, assessment_json,
                    first_seen_at, last_seen_at, seen_count, serving_transport
                ) VALUES (?, ?, ?, ?, ?, ?, 200, 'text/html', NULL, ?, 1, 'a', 'b', X'', '{}', ?, ?, 1, 'http')
                """,
                (idx, provider, aid, aid, url, url, retrieved_at, retrieved_at, retrieved_at),
            )
            conn.execute(
                """
                INSERT INTO extractions(
                    id, article_id, fetch_id, extractor_name, extractor_version,
                    policy_version, assessment_schema_version, body_markdown,
                    metadata_json, word_count, created_at
                ) VALUES (?, ?, ?, 'test', '1', '1', 1, ?, '{}', ?, ?)
                """,
                (idx, aid, idx, body, words, retrieved_at),
            )
            conn.execute(
                "UPDATE articles SET current_extraction_id = ? WHERE id = ?",
                (idx, aid),
            )
            conn.execute(
                "INSERT INTO article_fts(rowid, article_id, headline, body_markdown) VALUES (?, ?, ?, ?)",
                (idx, aid, headline, body),
            )
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.commit()
    finally:
        conn.close()
    return path


def test_build_company_search_terms_handles_suffixes_aliases_and_tickers() -> None:
    names, tickers = build_company_search_terms(
        "Alphabet Inc.", issuer="Alphabet Inc.", ticker="GOOGL", source_key="alphabet"
    )
    assert "Alphabet" in names
    assert "Google" in names
    assert tickers == ["GOOGL"]

    # Short or numeric tickers must not be searched as bare full-text tokens.
    names2, tickers2 = build_company_search_terms(
        "Tencent Holdings Limited", ticker="0700", source_key="tencent"
    )
    assert "Tencent" in names2
    assert tickers2 == []

    _, tickers3 = build_company_search_terms("AT&T Inc.", ticker="T", source_key="att")
    assert tickers3 == []


def test_search_and_get_articles_on_readonly_filesystem_and_ticker_case(tmp_path: Path) -> None:
    ro_dir = tmp_path / "ro-news-archive"
    db_path = _create_synthetic_news_archive_db(
        ro_dir / "archive.sqlite3",
        [
            {
                "id": "example-wire:2026/11/28/alphabet-cloud",
                "provider": "bloomberg",
                "url": "https://news.example.com/2026/11/28/alphabet-cloud",
                "headline": "Google expands cloud capacity across regions",
                "authors": ["Jane Analyst"],
                "published": "2026-11-28T10:00:00Z",
                "section": "Tech",
                "body_markdown": "Alphabet subsidiary Google reported strong cloud demand.",
            },
            {
                "id": "example-wire:2026/11/20/cost-inflation",
                "provider": "ft",
                "url": "https://news.example.com/2026/11/20/cost-inflation",
                "headline": "Rising energy cost pressures retailers",
                "authors": [],
                "published": "2026-11-20T08:00:00Z",
                "body_markdown": "The lower cost of shipping helped margins.",
            },
            {
                "id": "example-wire:2026/11/25/costco-ticker",
                "provider": "wsj",
                "url": "https://news.example.com/2026/11/25/costco-ticker",
                "headline": "Wholesale clubs report steady traffic",
                "authors": ["Sam Reporter"],
                "published": "2026-11-25T09:00:00Z",
                "body_markdown": "Shares of COST rose after monthly sales beat consensus.",
            },
        ],
    )

    os.chmod(db_path, 0o444)
    os.chmod(ro_dir, 0o555)
    try:
        available, hits = search_company_articles(
            db_path, name="Alphabet Inc.", ticker="GOOGL", source_key="alphabet"
        )
        assert available is True
        assert [h["id"] for h in hits] == ["example-wire:2026/11/28/alphabet-cloud"]
        assert hits[0]["headline_match"] is True
        assert hits[0]["authors"] == ["Jane Analyst"]

        # Uppercase ticker COST must match COST, never lowercase "cost".
        available_c, cost_hits = search_company_articles(
            db_path, name="Costco Wholesale Corp.", ticker="COST", source_key="costco"
        )
        assert available_c is True
        assert [h["id"] for h in cost_hits] == ["example-wire:2026/11/25/costco-ticker"]

        full = get_archived_article(db_path, "example-wire:2026/11/28/alphabet-cloud")
        assert full is not None
        assert "strong cloud demand" in full["body_markdown"]
        assert get_archived_article(db_path, "nonexistent:id") is None
    finally:
        os.chmod(ro_dir, 0o700)
        os.chmod(db_path, 0o600)

    # Missing or invalid archive returns (False, []) cleanly.
    assert search_company_articles(tmp_path / "missing.sqlite3", name="Alphabet") == (False, [])
    assert search_company_articles(None, name="Alphabet") == (False, [])


async def test_web_company_news_and_article_endpoints_use_news_archive(
    tmp_path: Path,
) -> None:
    from filings_library.cas import ContentAddressedStore
    from filings_library.models import (
        CompanyTarget,
        DocumentRecord,
        FormFamily,
        SourceAdapter,
    )
    from filings_library.store import FilingsStore

    earnings_dir = tmp_path / "earnings"
    filings_dir = tmp_path / "filings"
    archive_db = _create_synthetic_news_archive_db(
        tmp_path / "news-archive" / "archive.sqlite3",
        [
            {
                "id": "cnbc:2026/11/28/google-compute.html",
                "provider": "cnbc",
                "url": "https://news.example.com/2026/11/28/google-compute.html",
                "headline": "Google signs long-term compute agreement",
                "authors": ["Alex Writer"],
                "published": "2026-11-28T15:30:00Z",
                "section": "Markets",
                "body_markdown": "## Overview\n\nAlphabet's Google unit signed a multi-year compute deal.",
            }
        ],
    )

    settings = Settings(
        data_dir=earnings_dir,
        filings_data_dir=filings_dir,
        news_archive_path=archive_db,
        directory_required=False,
    )
    initialize(settings.db)
    add_person(settings.db, "alice")
    Catalogue(settings.db).put_source(
        Source(
            key="alphabet",
            issuer="Alphabet Inc.",
            ticker="GOOGL",
            name="Alphabet Inc.",
            exchange="XNAS",
            calendar_url="https://ir.alphabet.example/calendar",
            fetch=FetchStrategy.PLAIN,
            period_scheme=PeriodScheme.CALENDAR_Q,
            fy_end_month=12,
        )
    )
    PersonalStore(settings.db, "alice").watch("GOOGL", "XNAS", origin="manual")

    filings_dir.mkdir(parents=True, exist_ok=True)
    fstore = FilingsStore(filings_dir / "filings.sqlite3")
    cas = ContentAddressedStore(filings_dir)
    fstore.upsert_company(
        CompanyTarget(source_key="alphabet", ticker="GOOGL", exchange="XNAS", name="Alphabet Inc.")
    )
    raw_bytes = b"<html><body>8-K release</body></html>"
    sha = cas.put_bytes(raw_bytes)
    fstore.upsert_document(
        DocumentRecord(
            document_id="doc-alphabet-8k",
            source_key="alphabet",
            adapter=SourceAdapter.SEC_EDGAR,
            external_id="0001-26-000001",
            form_type="8-K",
            form_family=FormFamily.CURRENT_REPORT,
            title="Current Report 8-K",
            filing_date="2026-11-27",
            period_end=None,
            source_url="https://sec.example/8k",
            source_sha256=sha,
            source_bytes=len(raw_bytes),
            source_mime="text/html",
        )
    )
    fstore.close()

    class FakeAuth:
        def identity(self, request):
            return {"sub": "alice", "name": "Alice"}

        def suite(self, request):
            return None

        def routes(self, prefix: str = "/connections"):
            return []

        def middleware(self, app):
            return app

        def origin_ok(self, request):
            return True

    app = create_app(settings, "gateway", auth=FakeAuth())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        resp = await client.get("/api/companies/alphabet/news")
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["mode"] == "archive_and_regulatory"
        assert payload["news_archive_available"] is True
        assert len(payload["articles"]) == 1
        assert payload["articles"][0]["id"] == "cnbc:2026/11/28/google-compute.html"
        assert payload["articles"][0]["provider"] == "cnbc"
        assert len(payload["items"]) == 1

        # Unfollowed company must be rejected with 404.
        denied_comp = await client.get("/api/companies/secret-co/news")
        assert denied_comp.status_code == 404

        # Article detail endpoint handles IDs with colons and slashes safely via query param.
        art_resp = await client.get(
            "/api/news-article", params={"id": "cnbc:2026/11/28/google-compute.html"}
        )
        assert art_resp.status_code == 200
        art = art_resp.json()
        assert art["headline"] == "Google signs long-term compute agreement"
        assert "multi-year compute deal" in art["body_markdown"]

        missing_art = await client.get("/api/news-article", params={"id": "cnbc:missing"})
        assert missing_art.status_code == 404
