"""Verification tests for dual-DB unified server, per-path MCP auth, privacy scoping, and company brief."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import httpx
import pytest
from fastmcp import Client

from earnings_watch.connections import create_app
from earnings_watch.filings_bridge import InProcessScopeResolver, open_optional_filings_service
from earnings_watch.http_server import AuthenticatedApp
from earnings_watch.mcp_server import create as create_earnings_mcp
from earnings_watch.mcp_server import person_context, portfolio_admitted_context
from earnings_watch.model.sources import Source
from earnings_watch.settings import Settings
from earnings_watch.store.database import Catalogue, PersonalStore, add_person, initialize
from filings_library.cas import ContentAddressedStore
from filings_library.models import (
    CompanyTarget,
    DocumentRecord,
    ExtractedSection,
    FormFamily,
    SourceAdapter,
)
from filings_library.store import SCHEMA_VERSION, FilingsStore


def _seed_dual_dbs(tmp_path: Path) -> tuple[Settings, Path, Path]:
    ew_dir = tmp_path / "earnings"
    fl_dir = tmp_path / "filings"
    ew_dir.mkdir()
    fl_dir.mkdir()
    settings = Settings(
        data_dir=ew_dir,
        filings_data_dir=fl_dir,
        allowed_hosts=["localhost", "localhost", "127.0.0.1"],
        backend_tokens_env=["TEST_EW_MCP_TOKEN"],
        filings_backend_tokens_env=["TEST_FL_MCP_TOKEN"],
        directory_required=True,
    )
    initialize(settings.db)
    add_person(settings.db, "alice")
    add_person(settings.db, "bob")

    cat = Catalogue(settings.db)
    cat.put_source(
        Source(
            key="acme",
            issuer="Acme Corp",
            ticker="ACME",
            exchange="XNAS",
            name="Acme Corp",
            fetch="plain",
            period_scheme="calendar-q",
            fy_end_month=12,
            calendar_url="https://ir.example.com/calendar",
        )
    )
    cat.put_source(
        Source(
            key="beta",
            issuer="Beta Inc",
            ticker="BETA",
            exchange="XNYS",
            name="Beta Inc",
            fetch="plain",
            period_scheme="calendar-q",
            fy_end_month=12,
            calendar_url="https://ir.example.org/calendar",
        )
    )
    PersonalStore(settings.db, "alice").watch("ACME", "XNAS", origin="manual")
    PersonalStore(settings.db, "alice").watch("BETA", "XNYS", origin="holdings:ibkr")

    fstore = FilingsStore(fl_dir / "filings.sqlite3")
    cas = ContentAddressedStore(fl_dir)
    for key, ticker, name in (("acme", "ACME", "Acme Corp"), ("beta", "BETA", "Beta Inc")):
        fstore.upsert_company(
            CompanyTarget(source_key=key, ticker=ticker, exchange="XNAS", name=name)
        )
        raw_html = f"<html><body><script>alert(1)</script><p>{name} 10-K</p></body></html>".encode()
        raw_sha = cas.put_bytes(raw_html)
        md_sha = cas.put_bytes(f"# {name}\n\nRevenue grew 15%.".encode())
        fstore.upsert_document(
            DocumentRecord(
                document_id=f"doc-{key}-10k",
                source_key=key,
                adapter=SourceAdapter.SEC_EDGAR,
                external_id=f"ext-{key}-10k",
                form_type="10-K",
                form_family=FormFamily.ANNUAL_REPORT,
                title=f"{name} Annual Report",
                filing_date="2026-02-15",
                period_end="2025-12-31",
                language="en",
                source_url=f"https://www.sec.gov/Archives/{key}/10k.htm",
                source_sha256=raw_sha,
                source_mime="text/html",
                source_bytes=len(raw_html),
                converter_id="html",
                converter_version="1.0",
                markdown_sha256=md_sha,
            )
        )
        fstore.replace_sections(
            f"doc-{key}-10k",
            [
                ExtractedSection(
                    locator="section:1",
                    title="Overview",
                    ordinal=0,
                    markdown=f"# {name}\n\nRevenue grew 15%.",
                    ocr_used=False,
                )
            ],
        )
        news_sha = cas.put_bytes(b"news body")
        fstore.upsert_document(
            DocumentRecord(
                document_id=f"doc-{key}-8k",
                source_key=key,
                adapter=SourceAdapter.SEC_EDGAR,
                external_id=f"ext-{key}-8k",
                form_type="8-K",
                form_family=FormFamily.CURRENT_REPORT,
                title=f"{name} Material Event",
                filing_date="2026-03-01",
                period_end=None,
                language="en",
                source_url=f"https://www.sec.gov/Archives/{key}/8k.htm",
                source_sha256=news_sha,
                source_mime="text/html",
                source_bytes=9,
                converter_id="html",
                converter_version="1.0",
                markdown_sha256=news_sha,
            )
        )
    fstore.close()
    return settings, ew_dir, fl_dir


def test_filings_store_open_readonly_sidecars_absent_and_schema_guard(tmp_path: Path):
    settings, _, fl_dir = _seed_dual_dbs(tmp_path)
    db_path = fl_dir / "filings.sqlite3"
    # Ensure WAL/SHM sidecars are absent after clean close.
    for suffix in ("-wal", "-shm"):
        Path(str(db_path) + suffix).unlink(missing_ok=True)

    ro = FilingsStore.open_readonly(db_path)
    try:
        docs = ro.list_documents(["acme"], limit=10)
        assert len(docs) == 2
        with pytest.raises(sqlite3.OperationalError):
            ro.conn.execute("DELETE FROM documents")
    finally:
        ro.close()

    # Concurrent rebuild_fts on rw store while earnings.db writes succeed with zero lock clash.
    rw = FilingsStore(db_path)
    try:
        rw.rebuild_fts()
        PersonalStore(settings.db, "bob").watch("ACME", "XNAS", origin="manual")
        assert len(PersonalStore(settings.db, "bob").follows()) == 1
    finally:
        rw.close()

    # Fail closed when filings DB has a newer OR uninitialized (0) user_version.
    for bad_ver in (SCHEMA_VERSION + 1, 0):
        conn = sqlite3.connect(str(db_path))
        conn.execute(f"PRAGMA user_version = {bad_ver};")
        conn.close()
        with pytest.raises(RuntimeError, match="Unsupported filings schema version"):
            FilingsStore.open_readonly(db_path)

    # ContentAddressedStore(readonly=True) never tries to create missing directories.
    missing_cas_root = tmp_path / "ro-missing-cas"
    missing_cas_root.mkdir()
    ro_cas = ContentAddressedStore(missing_cas_root, readonly=True)
    assert not ro_cas.objects_dir.exists()


def test_open_optional_filings_service_tolerates_missing_db(tmp_path: Path):
    settings = Settings(data_dir=tmp_path / "ew", filings_data_dir=tmp_path / "empty-filings")
    assert open_optional_filings_service(settings) is None


async def test_inprocess_scope_resolver_enforces_directory_and_portfolio_admission(tmp_path: Path):
    settings, _, _ = _seed_dual_dbs(tmp_path)

    class FakeDirectory:
        def __init__(self, profiles: dict[str, dict]):
            self.profiles = profiles

        async def resolve(self, subject: str) -> dict:
            return self.profiles[subject]

    # Non-portfolio-admitted user must not see holdings-derived company `beta`.
    resolver = InProcessScopeResolver(
        settings,
        directory=FakeDirectory(
            {
                "alice": {"admitted": True, "disabled": False, "portfolio_admitted": False},
                "bob": {"admitted": True, "disabled": True, "portfolio_admitted": True},
            }
        ),
    )
    assert await resolver.allowed_source_keys("alice") == {"acme"}
    assert await resolver.allowed_source_keys("bob") == set()

    # Portfolio-admitted user sees both manual and holdings follows.
    resolver_full = InProcessScopeResolver(
        settings,
        directory=FakeDirectory(
            {"alice": {"admitted": True, "disabled": False, "portfolio_admitted": True}}
        ),
    )
    assert await resolver_full.allowed_source_keys("alice") == {"acme", "beta"}


async def test_per_path_mcp_auth_rejects_cross_token_use(tmp_path: Path, monkeypatch):
    settings, _, _ = _seed_dual_dbs(tmp_path)
    ew_tok = "e" * 40
    fl_tok = "f" * 40
    monkeypatch.setenv("TEST_EW_MCP_TOKEN", ew_tok)
    monkeypatch.setenv("TEST_FL_MCP_TOKEN", fl_tok)

    class FakeDirectory:
        async def resolve(self, subject: str) -> dict:
            return {"admitted": True, "disabled": False, "portfolio_admitted": True}

    app = AuthenticatedApp(settings, "gateway", directory=FakeDirectory())
    init_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1.0"},
        },
    }
    headers_base = {"Accept": "application/json, text/event-stream"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        # Filings token MUST be rejected on /mcp and /monitor/mcp.
        r1 = await client.post(
            "/mcp",
            json=init_body,
            headers={
                **headers_base,
                "Authorization": f"Bearer {fl_tok}",
                "X-Fleet-Subject": "alice",
            },
        )
        assert r1.status_code == 401
        r2 = await client.post(
            "/monitor/mcp",
            json=init_body,
            headers={**headers_base, "Authorization": f"Bearer {fl_tok}"},
        )
        assert r2.status_code == 401

        # Earnings token MUST be rejected on /filings/mcp.
        r3 = await client.post(
            "/filings/mcp",
            json=init_body,
            headers={
                **headers_base,
                "Authorization": f"Bearer {ew_tok}",
                "X-Fleet-Subject": "alice",
            },
        )
        assert r3.status_code == 401

        # Filings token without X-Fleet-Subject returns 403.
        r4 = await client.post(
            "/filings/mcp",
            json=init_body,
            headers={**headers_base, "Authorization": f"Bearer {fl_tok}"},
        )
        assert r4.status_code == 403

        # Duplicate Authorization or X-Fleet-Subject headers MUST fail closed.
        dup_auth_status: list[int] = []
        dup_subj_status: list[int] = []

        async def _send_auth(msg):
            if msg["type"] == "http.response.start":
                dup_auth_status.append(msg["status"])

        async def _send_subj(msg):
            if msg["type"] == "http.response.start":
                dup_subj_status.append(msg["status"])

        async def _recv():
            return {"type": "http.request", "body": b"{}", "more_body": False}

        await app(
            {
                "type": "http",
                "method": "POST",
                "path": "/filings/mcp",
                "headers": [
                    (b"host", b"localhost"),
                    (b"authorization", b"Bearer invalid"),
                    (b"authorization", f"Bearer {fl_tok}".encode()),
                    (b"x-fleet-subject", b"alice"),
                ],
            },
            _recv,
            _send_auth,
        )
        assert dup_auth_status == [401]

        await app(
            {
                "type": "http",
                "method": "POST",
                "path": "/filings/mcp",
                "headers": [
                    (b"host", b"localhost"),
                    (b"authorization", f"Bearer {fl_tok}".encode()),
                    (b"x-fleet-subject", b"bob"),
                    (b"x-fleet-subject", b"alice"),
                ],
            },
            _recv,
            _send_subj,
        )
        assert dup_subj_status == [403]

        # Valid filings token + subject reaches filings MCP cleanly.
        async with app.app.router.lifespan_context(app.app):
            r5 = await client.post(
                "/filings/mcp",
                json=init_body,
                headers={
                    **headers_base,
                    "Authorization": f"Bearer {fl_tok}",
                    "X-Fleet-Subject": "alice",
                },
            )
            assert r5.status_code == 200
            assert r5.headers.get("cache-control") == "no-store"


async def test_company_brief_mcp_full_and_degraded_modes(tmp_path: Path):
    settings, _, _ = _seed_dual_dbs(tmp_path)
    p_tok = person_context.set("alice")
    a_tok = portfolio_admitted_context.set(False)
    try:
        async with Client(create_earnings_mcp(settings)) as client:
            res = await client.call_tool("earnings_company_brief", {"company": "ACME"})
            payload = json.loads(res.content[0].text)
            assert payload["ok"] is True
            assert payload["company"]["source_key"] == "acme"
            assert payload["calendar"]["available"] is True
            assert payload["filings"]["available"] is True
            assert payload["filings"]["document_count"] == 2
            assert payload["filings"]["pack_coverage"]["slots"]["filing"] is True
            assert "period_coverage" in payload["filings"]
            assert "overdue_count" in payload["filings"]["period_coverage"]
            assert "annual_report" in payload["filings"]["latest_by_family"]
            first_ann = payload["filings"]["latest_by_family"]["annual_report"][0]
            assert first_ann["display_form_type"]
            assert first_ann["source_url"]
            assert payload["filings"]["financials"]["has_facts"] is False
            assert payload["news"]["available"] is True
            assert payload["news"]["mode"] == "regulatory_v0"
            assert len(payload["news"]["items"]) == 1

            # Selective include returns only requested sections.
            res_sel = await client.call_tool(
                "earnings_company_brief",
                {"company": "ACME", "include": ["calendar"], "response_format": "concise"},
            )
            payload_sel = json.loads(res_sel.content[0].text)
            assert payload_sel["calendar"]["available"] is True
            assert "filings" not in payload_sel
            assert "news" not in payload_sel

            # Non-portfolio-admitted user cannot brief holdings-only `BETA`.
            with pytest.raises(Exception, match="not_found"):
                await client.call_tool("earnings_company_brief", {"company": "BETA"})

        # Corrupt filings DB surfaces structured filings_read_failed error rather than silent available=False.
        corrupt_dir = tmp_path / "corrupt-filings"
        corrupt_dir.mkdir()
        (corrupt_dir / "filings.sqlite3").write_text("not a sqlite db", encoding="utf-8")
        corrupt_settings = settings.model_copy(update={"filings_data_dir": corrupt_dir})
        async with Client(create_earnings_mcp(corrupt_settings)) as client:
            res_corrupt = await client.call_tool("earnings_company_brief", {"company": "acme"})
            payload_corrupt = json.loads(res_corrupt.content[0].text)
            assert payload_corrupt["filings"] == {
                "available": False,
                "error": "filings_read_failed",
            }

        # Standalone mode (no filings DB) degrades cleanly to available: False.
        standalone = settings.model_copy(update={"filings_data_dir": None})
        async with Client(create_earnings_mcp(standalone)) as client:
            res2 = await client.call_tool("earnings_company_brief", {"company": "acme"})
            payload2 = json.loads(res2.content[0].text)
            assert payload2["calendar"]["available"] is True
            assert payload2["filings"] == {"available": False}
            assert payload2["news"] == {"available": False}
    finally:
        portfolio_admitted_context.reset(a_tok)
        person_context.reset(p_tok)


async def test_unified_web_raw_html_is_attachment_only_and_calendar_news_work(tmp_path: Path):
    settings, _, _ = _seed_dual_dbs(tmp_path)
    settings = settings.model_copy(update={"directory_required": False})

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
        # Raw HTML MUST be served as attachment (never inline text/html) on the write origin.
        raw_resp = await client.get("/api/documents/doc-acme-10k/raw")
        assert raw_resp.status_code == 200
        assert raw_resp.headers["content-disposition"].startswith("attachment;")
        assert raw_resp.headers["content-type"].startswith("application/octet-stream")
        assert "sandbox" in raw_resp.headers["content-security-policy"]

        # Unified per-company Calendar + News v0 endpoints work behind the same auth.
        cal_resp = await client.get("/api/companies/acme/calendar")
        assert cal_resp.status_code == 200
        assert cal_resp.json()["company"]["source_key"] == "acme"
        assert cal_resp.json()["calendar"]["available"] is True

        news_resp = await client.get("/api/companies/acme/news")
        assert news_resp.status_code == 200
        news_data = news_resp.json()
        assert news_data["mode"] == "regulatory_v0"
        assert len(news_data["items"]) == 1

    # Disabled/unadmitted subject MUST get 403 across /filings, /d/{id}, /api/me, and /api/companies.
    class DisabledDirectory:
        async def resolve(self, subject: str) -> dict:
            return {"admitted": False, "disabled": True, "portfolio_admitted": False}

    app_denied = create_app(
        settings.model_copy(update={"directory_required": True}),
        "gateway",
        auth=FakeAuth(),
        directory=DisabledDirectory(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_denied), base_url="http://localhost"
    ) as client:
        for path in ("/filings", "/d/doc-acme-10k", "/api/me", "/api/companies"):
            resp = await client.get(path)
            assert resp.status_code == 403, f"expected 403 on {path}, got {resp.status_code}"


async def test_embedded_filings_shell_and_ssr_cross_links(tmp_path: Path):
    import re
    from datetime import date, timedelta

    from earnings_watch.model.events import Event
    from earnings_watch.ui import HUB_CSP

    settings, _, _ = _seed_dual_dbs(tmp_path)
    settings = settings.model_copy(update={"directory_required": False})

    # Seed an upcoming event for acme and a queued company without a source_key for alice.
    today = date.today()
    upcoming_day = today + timedelta(days=5)
    Catalogue(settings.db).commit_issuer(
        "acme",
        [
            Event(
                id="earnings:acme:2026-Q1",
                issuer_key="acme",
                ticker="ACME",
                type="earnings",
                period="2026-Q1",
                status="ir-confirmed",
                date=upcoming_day,
                source_url="https://ir.example.com/q1",
                evidence="IR calendar",
                first_seen=today,
                last_verified=today,
            )
        ],
        run_id="seed-1",
    )
    PersonalStore(settings.db, "alice").watch("QUEUEDCO", "XNAS", origin="manual")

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
        # 1. Embedded /filings and /d/<id> HTML shell checks
        for spa_path in ("/filings", "/d/doc-acme-10k"):
            spa = await client.get(spa_path)
            assert spa.status_code == 200
            body = spa.text
            assert 'data-spa-base="/filings"' in body
            assert "Earnings Watch" in body
            assert "<title>Companies · Earnings Watch</title>" in body
            assert ">Companies</a>" in body
            assert ">Calendar</a>" in body
            assert body.index('href="/filings"') < body.index('href="/?view=upcoming"')
            assert 'class="suite-manage"' in body
            assert "<span>Manage</span></a>" in body
            assert ">Portfolio</a>" not in body
            assert 'href="/?view=calendar"' not in body
            assert 'data-view="reader"' not in body
            assert ">Reader<" not in body
            # Zero inline <script> blocks (every <script> tag must carry a src attribute and empty body).
            scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", body, flags=re.S | re.I)
            assert scripts, "expected external module script"
            for attrs, inner in scripts:
                assert "src=" in attrs
                assert inner.strip() == ""

        # 2. /api/me reports embedded shell metadata
        me = await client.get("/api/me")
        assert me.status_code == 200
        assert me.json()["spa_base"] == "/filings"
        assert me.json()["embedded"] is True

        # 3. Bare / redirects to /filings (Companies) when filings is enabled
        root_resp = await client.get("/", follow_redirects=False)
        assert root_resp.status_code == 303
        assert root_resp.headers["location"] == "/filings"
        assert root_resp.headers["cache-control"] == "no-store"

        # 3b. SSR Calendar tab: Companies-first nav order, Subscribe (.ics) popover, cross-link, and HUB_CSP
        upcoming = await client.get("/?view=upcoming")
        assert upcoming.status_code == 200
        assert upcoming.headers["content-security-policy"] == HUB_CSP
        up_html = upcoming.text
        assert 'href="/filings?company=acme"' in up_html
        assert 'class="event-company-link"' in up_html
        assert (
            up_html.index('href="/filings"')
            < up_html.index('href="/?view=upcoming"')
            < up_html.index('href="/?view=companies"')
        )
        assert 'href="/?view=calendar"' not in up_html
        assert ">Calendar</a>" in up_html
        assert ">Companies</a>" in up_html
        assert 'class="suite-manage"' in up_html
        assert "<span>Manage</span></a>" in up_html
        assert ">Portfolio</a>" not in up_html
        assert 'popovertarget="calendar-sync-popover"' in up_html
        assert 'id="calendar-sync-popover" popover' in up_html
        assert '<details class="calendar-reset-details">' in up_html

        # Unlisted /?view=calendar route still works for bookmarks.
        legacy_cal = await client.get("/?view=calendar")
        assert legacy_cal.status_code == 200
        assert 'id="calendar-link"' in legacy_cal.text

        # 4. SSR Manage (Tracked companies) tab: cross-link for registered source_key, plain span for queued company
        watchlist = await client.get("/?view=companies")
        assert watchlist.status_code == 200
        assert watchlist.headers["content-security-policy"] == HUB_CSP
        wl_html = watchlist.text
        assert "<h1>Tracked companies</h1>" in wl_html
        assert 'class="suite-manage" href="/?view=companies" aria-current="page"' in wl_html
        assert 'popovertarget="request-company-popover">+ Add company</button>' in wl_html
        assert 'id="req-ticker" name="ticker" list="companies"' in wl_html
        assert 'data-company-filter="all"' in wl_html
        assert '<a class="company-name-link" href="/filings?company=acme">Acme Corp</a>' in wl_html
        assert '<span class="company-name">QUEUEDCO</span>' in wl_html
        assert "/filings?company=QUEUEDCO" not in wl_html


async def test_company_brief_calendar_fields_and_unified_api_companies(tmp_path: Path):
    from datetime import date, timedelta

    from earnings_watch.model.events import Event
    from earnings_watch.store.market import upsert_bars, upsert_instrument

    settings, _, _ = _seed_dual_dbs(tmp_path)
    settings = settings.model_copy(update={"directory_required": False})

    # Add a third tracked company `gamma` in earnings.db with 0 documents in filings.sqlite3.
    cat = Catalogue(settings.db)
    cat.put_source(
        Source(
            key="gamma",
            issuer="Gamma Holdings",
            ticker="GAMMA",
            exchange="XLON",
            name="Gamma Holdings",
            fetch="plain",
            period_scheme="calendar-q",
            fy_end_month=12,
            calendar_url="https://ir.gamma.example/calendar",
        )
    )
    PersonalStore(settings.db, "alice").watch("GAMMA", "XLON", origin="manual")

    today = date.today()
    # An overlapping adjusted quote cannot substitute for the preferred raw close.
    upsert_instrument(
        settings.market_db,
        source_key="acme",
        market_symbol="ACME.L",
        market_exchange="XLON",
        currency="GBP",
        status="ok",
        market_cap=None,
        shares_outstanding=None,
        provider="lse",
        updated_at=today.isoformat() + "T00:00:00+00:00",
    )
    yesterday = (today - timedelta(days=1)).isoformat()
    upsert_bars(
        settings.market_db,
        "acme",
        [
            {"trade_date": yesterday, "close_raw": 100, "provider": "lse", "basis": "unadjusted"},
            {
                "trade_date": yesterday,
                "close_raw": 50,
                "provider": "yfinance",
                "basis": "split_adjusted",
            },
            {
                "trade_date": today.isoformat(),
                "close_raw": 50,
                "provider": "yfinance",
                "basis": "split_adjusted",
            },
        ],
    )
    upcoming_day = today + timedelta(days=5)
    cat.commit_issuer(
        "acme",
        [
            Event(
                id="earnings:acme:2026Q1",
                issuer_key="acme",
                ticker="ACME",
                type="earnings",
                period="2026Q1",
                status="ir-confirmed",
                date=upcoming_day,
                release_time="14:00",
                release_tz="America/New_York",
                source_url="https://ir.example.com/q1",
                evidence="IR calendar",
                first_seen=today,
                last_verified=today,
            )
        ],
        run_id="seed-cal-1",
    )
    cat.put_document(
        {
            "id": "doc-ew-acme-rel",
            "event_id": "earnings:acme:2026Q1",
            "url": "https://ir.example.com/q1-release.pdf",
            "title": "Q1 Release",
            "role": "release",
            "verified": True,
            "sha256": "",
            "first_seen": f"{today.isoformat()}T00:00:00+00:00",
        }
    )
    cat.put_ir_asset(
        {
            "id": "asset-acme-deck",
            "source_key": "acme",
            "category": "presentation",
            "title": "Q1 Investor Deck",
            "url": "https://ir.example.com/q1-deck.pdf",
            "published_date": today.isoformat(),
            "first_seen": f"{today.isoformat()}T00:00:00+00:00",
        }
    )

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
        # 1. company_brief_calendar emits full timing/source/doc fields + backwards-compat aliases.
        cal_resp = await client.get("/api/companies/acme/calendar")
        assert cal_resp.status_code == 200
        cal_data = cal_resp.json()["calendar"]
        assert cal_data["available"] is True
        assert len(cal_data["upcoming"]) == 1
        ev = cal_data["upcoming"][0]
        assert ev["summary"] == "2026Q1 Results"
        assert ev["when"]
        assert ev["certainty"] == "Confirmed by the issuer"
        assert ev["release_time"] == "14:00"
        assert ev["release_tz"] == "America/New_York"
        assert ev["source_url"] == "https://ir.example.com/q1"
        assert ev["time"] == "14:00"
        assert ev["timezone"] == "America/New_York"
        assert ev["evidence_url"] == "https://ir.example.com/q1"
        assert len(ev["documents"]) == 1
        assert ev["documents"][0]["title"] == "Q1 Release"
        assert len(cal_data["ir_assets"]) == 1
        assert cal_data["ir_assets"][0]["title"] == "Q1 Investor Deck"

        # 2. Unified /api/companies includes 0-doc tracked company `gamma` alongside indexed companies.
        comp_resp = await client.get("/api/companies")
        assert comp_resp.status_code == 200
        payload = comp_resp.json()
        assert payload["company_count"] == 3
        assert payload["covered_companies"] == 2
        names = [c["name"] for c in payload["companies"]]
        assert names == ["Acme Corp", "Beta Inc", "Gamma Holdings"]

        by_key = {c["source_key"]: c for c in payload["companies"]}
        market = (await client.get("/api/companies/acme/market")).json()
        assert market["status"] == "adjusted_unavailable" and market["series"] == []
        for summary in (market["summary"], by_key["acme"]["market"]):
            assert summary["status"] == "adjusted_unavailable"
            assert summary["price_basis"] == "unavailable" and summary["close"] is None
        assert by_key["acme"]["is_holding"] is False
        assert by_key["acme"]["is_watchlist"] is True
        assert by_key["acme"]["document_count"] == 2
        assert by_key["acme"]["next_event"] is not None
        assert by_key["acme"]["next_event"]["date"] == upcoming_day.isoformat()
        assert by_key["acme"]["next_event"]["summary"] == "2026Q1 Results"
        assert by_key["acme"]["next_event"]["status"] == "ir-confirmed"
        assert by_key["acme"]["next_event"]["type"] == "earnings"

        assert by_key["beta"]["is_holding"] is True
        assert by_key["beta"]["is_watchlist"] is False
        assert by_key["beta"]["next_event"] is None

        assert by_key["gamma"]["document_count"] == 0
        assert by_key["gamma"]["has_company_facts"] is False
        assert by_key["gamma"]["adapters"] == []
        assert by_key["gamma"]["latest_filing_date"] is None
        assert by_key["gamma"]["is_holding"] is False
        assert by_key["gamma"]["is_watchlist"] is True
        assert by_key["gamma"]["next_event"] is None


async def test_company_brief_ffd_only_company_facts_reports_has_facts_false(tmp_path: Path):
    settings, _, _ = _seed_dual_dbs(tmp_path)
    assert settings.filings_data_dir is not None
    fstore = FilingsStore(settings.filings_data_dir / "filings.sqlite3")
    fcas = ContentAddressedStore(settings.filings_data_dir)
    try:
        ffd_only = {
            "cik": 2130999,
            "facts": {
                "ffd": {
                    "TtlOfferingAmt": {
                        "units": {
                            "USD": [
                                {
                                    "val": 5000000000,
                                    "filed": "2026-11-19",
                                    "form": "S-1/A",
                                    "accn": "0001628280-26-000008",
                                }
                            ]
                        }
                    }
                }
            },
        }
        ffd_sha = fcas.put_bytes(json.dumps(ffd_only).encode("utf-8"))
        fstore.upsert_company_facts("acme", 2130999, ffd_sha)
    finally:
        fstore.close()

    p_tok = person_context.set("alice")
    a_tok = portfolio_admitted_context.set(False)
    try:
        async with Client(create_earnings_mcp(settings)) as client:
            res = await client.call_tool("earnings_company_brief", {"company": "ACME"})
            payload = json.loads(res.content[0].text)
            assert payload["filings"]["financials"]["has_facts"] is False
    finally:
        portfolio_admitted_context.reset(a_tok)
        person_context.reset(p_tok)
