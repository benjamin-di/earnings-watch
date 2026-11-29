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


async def test_internal_targets_source_key_and_news_links_endpoint_auth_validation_idempotency(
    tmp_path: Path, monkeypatch
) -> None:
    token = "test-targets-token-0123456789abcdef"
    monkeypatch.setenv("EARNINGS_TARGETS_TOKEN", token)
    auth_headers = {"Authorization": f"Bearer {token}"}

    settings = Settings(
        data_dir=tmp_path / "earnings",
        directory_required=False,
        targets_tokens_env=["EARNINGS_TARGETS_TOKEN"],
    )
    initialize(settings.db)
    add_person(settings.db, "alice")
    cat = Catalogue(settings.db)
    cat.put_source(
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
    ps = PersonalStore(settings.db, "alice")
    ps.watch("GOOGL", "XNAS", origin="manual")
    ps.watch("UNREG", "XNYS", origin="manual")

    app = create_app(settings, "gateway")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        # 1. GET /internal/targets includes source_key (str for registered, None for queued).
        t_resp = await client.get("/internal/targets", headers=auth_headers)
        assert t_resp.status_code == 200
        companies = {c["ticker"]: c for c in t_resp.json()["people"][0]["companies"]}
        assert companies["GOOGL"]["source_key"] == "alphabet"
        assert companies["UNREG"]["source_key"] is None

        # 2. Auth checks on POST /internal/news-links.
        assert (await client.post("/internal/news-links", json={"links": []})).status_code == 401
        assert (
            await client.post(
                "/internal/news-links",
                json={"links": []},
                headers={"Authorization": "Bearer wrong-token-0123456789abcdef0123456789"},
            )
        ).status_code == 401

        # 3. Malformed JSON, invalid shape, >200 items, oversized payload -> 400.
        bad_json = await client.post(
            "/internal/news-links",
            content=b"{not-json",
            headers={**auth_headers, "Content-Type": "application/json"},
        )
        assert bad_json.status_code == 400
        bad_shape = await client.post(
            "/internal/news-links", json={"links": "not-a-list"}, headers=auth_headers
        )
        assert bad_shape.status_code == 400
        too_many = await client.post(
            "/internal/news-links",
            json={
                "links": [
                    {
                        "source_key": "alphabet",
                        "url": f"https://news.example.com/a/{i}",
                        "headline": f"Story {i}",
                    }
                    for i in range(201)
                ]
            },
            headers=auth_headers,
        )
        assert too_many.status_code == 400
        oversized = await client.post(
            "/internal/news-links",
            content=b" " * (512 * 1024 + 16),
            headers={**auth_headers, "Content-Type": "application/json"},
        )
        assert oversized.status_code == 413

        # 4. Valid links upserted, unsafe/invalid/unknown-source skipped, fields clamped.
        long_headline = "H" * 600
        long_gist = "G" * 1200
        long_provider = "ReutersWire" + "X" * 80
        post_resp = await client.post(
            "/internal/news-links",
            headers=auth_headers,
            json={
                "links": [
                    {
                        "source_key": "alphabet",
                        "url": "https://news.example.com/2026/11/28/alphabet-deal",
                        "provider": long_provider,
                        "headline": long_headline,
                        "published_at": "2026-11-28T14:00:00Z",
                        "gist": long_gist,
                        "story_key": "story-" + "k" * 200,
                        "origin": "origin-" + "o" * 100,
                    },
                    # Private IP URL -> skipped
                    {
                        "source_key": "alphabet",
                        "url": "https://127.0.0.1/secret",
                        "headline": "Localhost",
                    },
                    # HTTP URL -> skipped
                    {
                        "source_key": "alphabet",
                        "url": "http://news.example.com/insecure",
                        "headline": "Insecure",
                    },
                    # javascript: URL -> skipped
                    {
                        "source_key": "alphabet",
                        "url": "javascript:alert(1)",
                        "headline": "XSS",
                    },
                    # Missing headline -> skipped
                    {
                        "source_key": "alphabet",
                        "url": "https://news.example.com/empty-headline",
                        "headline": "   ",
                    },
                    # Unknown source_key -> skipped
                    {
                        "source_key": "unknown-issuer",
                        "url": "https://news.example.com/unknown",
                        "headline": "Unknown company",
                    },
                ]
            },
        )
        assert post_resp.status_code == 200
        assert post_resp.json() == {"ok": True, "upserted": 1, "skipped": 5}

        stored = cat.news_links("alphabet")
        assert len(stored) == 1
        assert len(stored[0]["headline"]) == 500
        assert len(stored[0]["gist"]) == 1000
        assert len(stored[0]["provider"]) == 64
        assert stored[0]["provider"] == stored[0]["provider"].lower()
        assert len(stored[0]["story_key"]) == 128
        assert len(stored[0]["origin"]) == 64

        # 5. Idempotent re-post updates in place without duplicating rows.
        repost = await client.post(
            "/internal/news-links",
            headers=auth_headers,
            json={
                "links": [
                    {
                        "source_key": "alphabet",
                        "url": "https://news.example.com/2026/11/28/alphabet-deal",
                        "provider": "FT",
                        "headline": "Updated Alphabet Deal Headline",
                        "gist": "Updated concise brief gist.",
                    }
                ]
            },
        )
        assert repost.status_code == 200
        assert repost.json() == {"ok": True, "upserted": 1, "skipped": 0}
        stored2 = cat.news_links("alphabet")
        assert len(stored2) == 1
        assert stored2[0]["headline"] == "Updated Alphabet Deal Headline"
        assert stored2[0]["gist"] == "Updated concise brief gist."
        assert stored2[0]["provider"] == "ft"


async def test_news_links_archive_enrichment_and_mentions_split_in_web_and_mcp(
    tmp_path: Path,
) -> None:
    from fastmcp import Client

    from earnings_watch.mcp_server import create as create_mcp
    from earnings_watch.store.news_archive import lookup_archived_articles_by_urls
    from filings_library.models import CompanyTarget
    from filings_library.store import FilingsStore

    earnings_dir = tmp_path / "earnings"
    filings_dir = tmp_path / "filings"
    archive_db = _create_synthetic_news_archive_db(
        tmp_path / "news-archive" / "archive.sqlite3",
        [
            # 1. Archived article that will be linked via company_news_links (by canonical_url)
            {
                "id": "ft:2026/11/28/alphabet-linked",
                "provider": "ft",
                "url": "https://news.example.com/2026/11/28/alphabet-linked",
                "headline": "Google announces major data center expansion",
                "authors": ["Pat Writer"],
                "published": "2026-11-28T16:00:00Z",
                "section": "Tech",
                "body_markdown": "Alphabet subsidiary Google plans three new regions.",
            },
            # 2. Unlinked archive article with headline_match=True -> stays in articles
            {
                "id": "wsj:2026/11/27/google-chips",
                "provider": "wsj",
                "url": "https://news.example.com/2026/11/27/google-chips",
                "headline": "Google unveils next-generation accelerator chips",
                "authors": [],
                "published": "2026-11-27T12:00:00Z",
                "body_markdown": "Custom silicon lowers inference cost for cloud workloads.",
            },
            # 3. Unlinked archive article with headline_match=False (body-only mention) -> mentions
            {
                "id": "reuters:2026/11/26/cloud-roundup",
                "provider": "reuters",
                "url": "https://news.example.com/2026/11/26/cloud-roundup",
                "headline": "Enterprise cloud spending accelerates in Q4",
                "authors": [],
                "published": "2026-11-26T09:00:00Z",
                "body_markdown": "Analysts noted Google and rivals expanded enterprise contracts.",
            },
        ],
    )
    # Also test fetches.final_url matching by updating final_url on the first fetch row.
    conn = sqlite3.connect(archive_db)
    try:
        conn.execute(
            "UPDATE fetches SET final_url = ? WHERE article_id = ?",
            (
                "https://news.example.com/final/alphabet-linked",
                "ft:2026/11/28/alphabet-linked",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    # Verify lookup_archived_articles_by_urls matches both canonical_url and final_url.
    found_map = lookup_archived_articles_by_urls(
        archive_db,
        [
            "https://news.example.com/2026/11/28/alphabet-linked",
            "https://news.example.com/final/alphabet-linked",
            "https://news.example.com/not-archived",
        ],
    )
    assert found_map["https://news.example.com/2026/11/28/alphabet-linked"]["id"] == (
        "ft:2026/11/28/alphabet-linked"
    )
    assert found_map["https://news.example.com/final/alphabet-linked"]["id"] == (
        "ft:2026/11/28/alphabet-linked"
    )
    assert "https://news.example.com/not-archived" not in found_map

    settings = Settings(
        data_dir=earnings_dir,
        filings_data_dir=filings_dir,
        news_archive_path=archive_db,
        directory_required=False,
    )
    initialize(settings.db)
    add_person(settings.db, "local")
    cat = Catalogue(settings.db)
    cat.put_source(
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
    PersonalStore(settings.db, "local").watch("GOOGL", "XNAS", origin="manual")
    cat.upsert_news_links(
        [
            {
                "source_key": "alphabet",
                "canonical_url": "https://news.example.com/2026/11/28/alphabet-linked",
                "provider": "ft",
                "headline": "Google announces major data center expansion",
                "published_at": "2026-11-28T16:00:00Z",
                "gist": "Three new cloud regions announced for 2027.",
                "story_key": "alphabet-dc-2026",
            },
            {
                "source_key": "alphabet",
                "canonical_url": "https://news.example.com/2026/11/29/unarchived-brief",
                "provider": "bloomberg",
                "headline": "Alphabet explores European grid partnership",
                "published_at": "2026-11-29T08:00:00Z",
                "gist": "Early-stage clean power talks reported.",
                "story_key": "alphabet-grid-2026",
            },
        ]
    )

    filings_dir.mkdir(parents=True, exist_ok=True)
    fstore = FilingsStore(filings_dir / "filings.sqlite3")
    fstore.upsert_company(
        CompanyTarget(source_key="alphabet", ticker="GOOGL", exchange="XNAS", name="Alphabet Inc.")
    )
    fstore.close()

    class FakeAuth:
        def identity(self, request):
            return {"sub": "local", "name": "Local"}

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

        # Articles should have 3 items (unarchived verified, archived verified deduped, unlinked headline match)
        articles = payload["articles"]
        assert len(articles) == 3
        by_url = {a["url"]: a for a in articles}
        unarchived = by_url["https://news.example.com/2026/11/29/unarchived-brief"]
        assert unarchived["id"] is None
        assert unarchived["verified"] is True
        assert unarchived["has_full_text"] is False
        assert unarchived["gist"] == "Early-stage clean power talks reported."

        linked_archived = by_url["https://news.example.com/2026/11/28/alphabet-linked"]
        assert linked_archived["id"] == "ft:2026/11/28/alphabet-linked"
        assert linked_archived["verified"] is True
        assert linked_archived["has_full_text"] is True
        assert linked_archived["gist"] == "Three new cloud regions announced for 2027."

        unlinked_headline = by_url["https://news.example.com/2026/11/27/google-chips"]
        assert unlinked_headline["id"] == "wsj:2026/11/27/google-chips"
        assert unlinked_headline["verified"] is False
        assert unlinked_headline["has_full_text"] is True

        # Body-only archive hit must be in mentions, not articles.
        mentions = payload["mentions"]
        assert [m["id"] for m in mentions] == ["reuters:2026/11/26/cloud-roundup"]
        assert mentions[0]["headline_match"] is False

    # Same split & enrichment in earnings_company_brief MCP tool.
    async with Client(create_mcp(settings)) as mcp_client:
        res = await mcp_client.call_tool("earnings_company_brief", {"company": "alphabet"})
        news = res.data["news"]
        assert news["available"] is True
        assert news["mode"] == "archive_and_regulatory"
        assert news["news_archive_available"] is True
        assert len(news["articles"]) == 3
        assert [m["id"] for m in news["mentions"]] == ["reuters:2026/11/26/cloud-roundup"]
        mcp_by_url = {a["url"]: a for a in news["articles"]}
        assert mcp_by_url["https://news.example.com/2026/11/28/alphabet-linked"]["verified"] is True
        assert (
            mcp_by_url["https://news.example.com/2026/11/28/alphabet-linked"]["has_full_text"]
            is True
        )
        assert mcp_by_url["https://news.example.com/2026/11/29/unarchived-brief"]["id"] is None
        assert (
            mcp_by_url["https://news.example.com/2026/11/29/unarchived-brief"]["has_full_text"]
            is False
        )


def test_initialize_upgrades_existing_v3_db_with_company_news_links(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy-v3.db"
    initialize(db_path)
    # Simulate an older v3 DB before company_news_links existed.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DROP TABLE company_news_links")
        conn.commit()
    finally:
        conn.close()
    # Regression (P1): upsert_news_links must self-heal a v3 DB lacking the table
    # without requiring an explicit `earnings-watch init`, and normalize URL case/slash.
    Catalogue(db_path).put_source(
        Source(
            key="alphabet",
            issuer="Alphabet Inc.",
            ticker="GOOG",
            name="Alphabet",
            exchange="XNAS",
            calendar_url="https://ir.alphabet.example/calendar",
            fetch=FetchStrategy.PLAIN,
            period_scheme=PeriodScheme.CALENDAR_Q,
            fy_end_month=12,
        )
    )
    upserted, skipped = Catalogue(db_path).upsert_news_links(
        [
            {
                "source_key": "alphabet",
                "canonical_url": "https://News.Example.com/story/1/",
                "headline": "Story 1",
                "provider": "ft",
            },
            {
                "source_key": "alphabet",
                "canonical_url": "https://news.example.com/story/1",
                "headline": "Story 1 Updated",
                "provider": "ft",
            },
        ]
    )
    assert (upserted, skipped) == (2, 0)
    conn = sqlite3.connect(db_path)
    try:
        count = conn.execute("SELECT COUNT(*) FROM company_news_links").fetchone()[0]
        assert count == 1
    finally:
        conn.close()
