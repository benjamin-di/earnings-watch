"""Wave 2 (Slices 3 + 4) tests: identifier self-enrichment, IR site-mapper, empty-anchor harvest, and ID-keyed asset download."""

from __future__ import annotations

import socket
from datetime import date
from typing import Any

import httpx

from conftest import event, source
from earnings_watch.connections import create_app
from earnings_watch.llm.runner import AgentResult
from earnings_watch.maintenance import Maintenance
from earnings_watch.providers.base import Capture
from earnings_watch.store.database import Catalogue, PersonalStore
from earnings_watch.transport import Transport


def _public_resolver(host, port, type=0):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def _make_transport(
    hosts: set[str],
    handler,
    *,
    sec_contact: str = "ops@example.com",
    apex_domains: set[str] | None = None,
    max_bytes: int | None = None,
) -> Transport:
    kwargs: dict[str, Any] = {
        "pace": 0,
        "mock": httpx.MockTransport(handler),
        "resolver": _public_resolver,
        "sec_contact": sec_contact,
        "apex_domains": apex_domains,
    }
    if max_bytes is not None:
        kwargs["max_bytes"] = max_bytes
    return Transport(hosts, **kwargs)


class _StubRunner:
    def __init__(self, responses: list[dict[str, Any] | None]):
        self.responses = list(responses)
        self.tasks: list[Any] = []

    async def run(self, task, **kwargs):
        self.tasks.append(task)
        raw = self.responses.pop(0) if self.responses else None
        parsed = task.schema.model_validate(raw) if raw is not None else None
        return AgentResult(parsed=parsed, backend="stub")


class _StubBrowser:
    def __init__(
        self,
        *,
        capture_result: Capture | None = None,
        download_result: tuple[bytes, str] | None = None,
    ):
        self.capture_result = capture_result
        self.download_result = download_result
        self.read_calls: list[str] = []
        self.download_calls: list[str] = []

    async def read(self, url: str, **kwargs) -> Capture:
        self.read_calls.append(url)
        if self.capture_result is None:
            raise ValueError("no capture configured")
        return self.capture_result

    async def download(self, url: str) -> tuple[bytes, str]:
        self.download_calls.append(url)
        if self.download_result is None:
            raise ValueError("no download configured")
        return self.download_result


# ---------------------------------------------------------------------------
# 1. Extended resolve_sec_identity + GLEIF resolve_lei
# ---------------------------------------------------------------------------


async def test_resolve_sec_identity_from_verified_catalogue_urls(settings):
    from earnings_watch.providers.sec_edgar import resolve_sec_identity

    cat = Catalogue(settings.db)
    src = source(key="nordic", ticker="NORD", exchange="XSTO").model_copy(
        update={
            "issuer": "Nordic Widget Corp",
            "name": "Nordic Widget Corp",
            "calendar_url": "https://ir.nordicwidget.example/calendar",
            "sec_cik": None,
        }
    )
    cat.put_source(src)
    # Verified event whose source_url points to SEC EDGAR archives for CIK 0001234567
    ev = event(
        key="nordic",
        ticker="NORD",
        source_url="https://www.sec.gov/Archives/edgar/data/1234567/000123456726000010/form6k.htm",
    )
    cat.commit_issuer("nordic", [ev], run_id="seed-sec")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/submissions/CIK0001234567.json":
            return httpx.Response(
                200,
                json={
                    "name": "NORDIC WIDGET CORP",
                    "fiscalYearEnd": "1231",
                    "filings": {"recent": {"form": [], "filingDate": [], "items": []}},
                },
            )
        return httpx.Response(404)

    transport = _make_transport({"www.sec.gov", "data.sec.gov"}, handler)
    res = await resolve_sec_identity(
        transport, src, "ops@example.com", today=date(2026, 11, 28), catalogue=cat
    )
    assert res.sec_cik == 1234567
    assert res.fy_end_month == 12


async def test_resolve_sec_identity_rejects_mismatched_catalogue_cik(settings):
    from earnings_watch.providers.sec_edgar import resolve_sec_identity

    cat = Catalogue(settings.db)
    src = source(key="nordic", ticker="NORD", exchange="XSTO").model_copy(
        update={
            "issuer": "Nordic Widget Corp",
            "name": "Nordic Widget Corp",
            "calendar_url": "https://ir.nordicwidget.example/calendar",
            "sec_cik": None,
        }
    )
    cat.put_source(src)
    ev = event(
        key="nordic",
        ticker="NORD",
        source_url="https://www.sec.gov/Archives/edgar/data/9999999/000999999926000010/form6k.htm",
    )
    cat.commit_issuer("nordic", [ev], run_id="seed-sec")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/submissions/CIK0009999999.json":
            return httpx.Response(
                200,
                json={
                    "name": "UNRELATED HARDWARE LTD",
                    "fiscalYearEnd": "0331",
                    "filings": {"recent": {"form": [], "filingDate": [], "items": []}},
                },
            )
        return httpx.Response(404)

    transport = _make_transport({"www.sec.gov", "data.sec.gov"}, handler)
    res = await resolve_sec_identity(
        transport, src, "ops@example.com", today=date(2026, 11, 28), catalogue=cat
    )
    assert res.sec_cik is None


async def test_resolve_sec_identity_unique_name_fallback_in_company_tickers():
    from earnings_watch.providers.sec_edgar import resolve_sec_identity

    src = source(key="solaris", ticker="SLRS-A", exchange="XNYS").model_copy(
        update={
            "issuer": "Solaris Photonics",
            "name": "Solaris Photonics Inc.",
            "sec_cik": None,
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/files/company_tickers.json":
            return httpx.Response(
                200,
                json={
                    "0": {"cik_str": 7654321, "ticker": "SLRS", "title": "Solaris Photonics Corp"},
                    "1": {"cik_str": 1111111, "ticker": "OTHR", "title": "Other Systems Inc"},
                },
            )
        if request.url.path == "/submissions/CIK0007654321.json":
            return httpx.Response(
                200,
                json={
                    "name": "Solaris Photonics Corp",
                    "fiscalYearEnd": "0930",
                    "filings": {"recent": {"form": [], "filingDate": [], "items": []}},
                },
            )
        return httpx.Response(404)

    transport = _make_transport({"www.sec.gov", "data.sec.gov"}, handler)
    res = await resolve_sec_identity(transport, src, "ops@example.com", today=date(2026, 11, 28))
    assert res.sec_cik == 7654321
    assert res.fy_end_month == 9


async def test_resolve_lei_by_isin_and_name_and_sweep_cooldown(settings, monkeypatch):
    from earnings_watch import maintenance as maint_mod
    from earnings_watch.providers.gleif import resolve_lei

    valid_lei = "5493001KJTIIGC8Y1R12"
    src_isin = source(key="alpha", ticker="ALPHA", exchange="XNAS").model_copy(
        update={"isin": "US0000000001", "lei": None}
    )
    seen_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_queries.append(str(request.url))
        if "filter%5Bisin%5D=US0000000001" in str(
            request.url
        ) or "filter[isin]=US0000000001" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": valid_lei,
                            "attributes": {
                                "lei": valid_lei,
                                "entity": {
                                    "legalName": {"name": "Example Components Inc."},
                                    "status": "ACTIVE",
                                },
                            },
                        }
                    ]
                },
            )
        if "Example" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": valid_lei,
                            "attributes": {
                                "lei": valid_lei,
                                "entity": {
                                    "legalName": {"name": "Example Components Corp"},
                                    "status": "ACTIVE",
                                },
                            },
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"data": []})

    transport = _make_transport({"api.gleif.org"}, handler)
    assert await resolve_lei(src_isin, transport=transport) == valid_lei
    assert len(seen_queries) == 1

    # Legal-name fallback when ISIN is unset
    src_no_isin = source(key="beta", ticker="BETA", exchange="XNAS").model_copy(
        update={"isin": None, "lei": None}
    )
    assert await resolve_lei(src_no_isin, transport=transport) == valid_lei
    assert len(seen_queries) == 2

    # Wire into Maintenance.sweep() with an injected sweep_transport that does NOT include api.gleif.org,
    # proving Maintenance constructs a dedicated GLEIF Transport and respects the 7-day cooldown.
    cat = Catalogue(settings.db)
    cat.put_source(
        src_isin.model_copy(
            update={
                "results_url": "https://issuer.example/results",
                "presentations_url": "https://issuer.example/presentations",
                "calendar_timezone": "America/New_York",
                "calendar_timezone_basis": "Test fixture",
            }
        )
    )
    PersonalStore(settings.db, "local").watch("ALPHA", "XNAS")

    gleif_hits = 0
    dedicated_gleif_hosts: list[set[str]] = []

    def gleif_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gleif_hits
        assert request.url.host == "api.gleif.org"
        gleif_hits += 1
        return httpx.Response(200, json={"data": []})

    def sweep_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host != "api.gleif.org"
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text="<html><body><h1>Investor Calendar</h1><p>Q4 2026 results on 2026-12-15.</p></body></html>",
        )

    real_transport_cls = Transport

    def _mock_transport_factory(hosts: set[str], **kwargs: Any) -> Transport:
        if "api.gleif.org" in hosts:
            dedicated_gleif_hosts.append(set(hosts))
            kwargs.setdefault("pace", 0)
            kwargs["mock"] = httpx.MockTransport(gleif_handler)
            kwargs["resolver"] = _public_resolver
        return real_transport_cls(hosts, **kwargs)

    monkeypatch.setattr(maint_mod, "Transport", _mock_transport_factory)

    # Deliberately omit api.gleif.org from the injected sweep_transport!
    sweep_transport = _make_transport({"issuer.example"}, sweep_handler)
    assert "api.gleif.org" not in sweep_transport.hosts

    runner = _StubRunner(
        [
            {"events": [], "complete": True, "page_relevant": True},
            {"events": [], "complete": True, "page_relevant": True},
        ]
    )
    maint = Maintenance(settings, runner=runner, transport=sweep_transport)
    await maint.sweep(force=True)
    first_sweep_hits = gleif_hits
    assert first_sweep_hits >= 1
    assert dedicated_gleif_hosts == [{"api.gleif.org"}]
    state1 = cat.state("fetch_state", "alpha")
    assert state1.get("lei_checked_at")

    # Second sweep within 7 days must NOT hit GLEIF again
    await maint.sweep(force=True)
    assert gleif_hits == first_sweep_hits


# ---------------------------------------------------------------------------
# 2. Agentic IR site-mapper with host corroboration + Q4 probe
# ---------------------------------------------------------------------------


async def test_discover_ir_hubs_corroboration_and_q4_probe(settings):
    from earnings_watch.heal import discover_ir_hubs

    cat = Catalogue(settings.db)
    src = source(key="acme", ticker="ACME", exchange="XNAS").model_copy(
        update={
            "issuer": "Acme Photonics",
            "name": "Acme Photonics Inc.",
            "calendar_url": "https://ir.acmephotonics.example/events",
            "results_url": None,
            "presentations_url": None,
            "transcripts_url": None,
            "announcements_url": None,
            "archive_url": None,
            "ir_platform": None,
            "calendar_timezone": None,
            "calendar_timezone_basis": None,
        }
    )
    cat.put_source(src)

    calendar_html = """
    <html><body>
      <h1>Acme Photonics Investor Events</h1>
      <p>All times in America/New_York.</p>
      <a href="/financials/quarterly-results">Quarterly Results</a>
      <a href="https://slides.external-cdn.example/acme/decks">External Linked Presentations</a>
    </body></html>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if "/feed/Event.svc/GetEventList" in request.url.path:
            return httpx.Response(200, json={"GetEventListResult": []})
        if request.url.path == "/events":
            return httpx.Response(200, headers={"content-type": "text/html"}, text=calendar_html)
        return httpx.Response(404)

    transport = _make_transport(
        {"ir.acmephotonics.example"},
        handler,
        apex_domains={"acmephotonics.example"},
    )
    runner = _StubRunner(
        [
            {
                # Corroborated same-apex + explicitly linked
                "results_url": "https://ir.acmephotonics.example/financials/quarterly-results",
                # Corroborated external host (explicitly linked from calendar_url)
                "presentations_url": "https://slides.external-cdn.example/acme/decks",
                # UNCORROBORATED external host -> MUST BE REJECTED
                "transcripts_url": "https://untrusted-aggregator.example/acme/transcripts",
                # UNCORROBORATED consumer newsroom subdomain -> MUST BE REJECTED
                "announcements_url": "https://newsroom.acmephotonics.example/press-releases",
                # Corroborated same-apex non-newsroom subdomain -> ACCEPTED
                "archive_url": "https://investors.acmephotonics.example/archive",
                "calendar_timezone": "America/New_York",
                "calendar_timezone_basis": "Stated on IR events page",
            }
        ]
    )

    changed = await discover_ir_hubs(src, cat, runner, transport=transport)
    assert changed is True

    updated = {s.key: s for s in cat.sources()}["acme"]
    assert updated.results_url == "https://ir.acmephotonics.example/financials/quarterly-results"
    assert updated.presentations_url == "https://slides.external-cdn.example/acme/decks"
    assert updated.transcripts_url is None
    assert updated.announcements_url is None
    assert updated.archive_url == "https://investors.acmephotonics.example/archive"
    assert updated.ir_platform == "q4"
    assert updated.calendar_timezone == "America/New_York"
    assert updated.calendar_timezone_basis == "Stated on IR events page"

    # Cooldown: calling again immediately returns False without running the agent
    runner2 = _StubRunner([])
    changed_again = await discover_ir_hubs(updated, cat, runner2, transport=transport)
    assert changed_again is False
    assert len(runner2.tasks) == 0


# ---------------------------------------------------------------------------
# 3. Empty-anchor manifest preservation + calendar_url fallback skipping exchanges
# ---------------------------------------------------------------------------


def test_extract_link_manifest_preserves_empty_anchor_links():
    from earnings_watch.ir_harvest import extract_link_manifest

    html_doc = """
    <html><body>
      <table>
        <tr>
          <td>Q3 2026 Financial Results Presentation</td>
          <td><a href="/docs/Q3_2026_Presentation.pdf"><img src="pdf.svg" /></a></td>
        </tr>
        <tr>
          <td>FY 2026 Supplemental Databook</td>
          <td><div class="icon-wrap"><a href="/files/FY2026_Databook.xlsx"></a></div></td>
        </tr>
      </table>
    </body></html>
    """
    entries = extract_link_manifest("https://issuer.example/results", html_doc)
    by_url = {e.url: e for e in entries}
    assert "https://issuer.example/docs/Q3_2026_Presentation.pdf" in by_url
    assert "https://issuer.example/files/FY2026_Databook.xlsx" in by_url

    pdf_entry = by_url["https://issuer.example/docs/Q3_2026_Presentation.pdf"]
    assert pdf_entry.text == "Q3_2026_Presentation.pdf"
    assert "Q3 2026 Financial Results Presentation" in pdf_entry.context
    assert "Q3_2026_Presentation.pdf" in pdf_entry.context

    xlsx_entry = by_url["https://issuer.example/files/FY2026_Databook.xlsx"]
    assert xlsx_entry.text == "FY2026_Databook.xlsx"
    assert "FY 2026 Supplemental Databook" in xlsx_entry.context


async def test_harvest_ir_assets_calendar_fallback_skips_exchange_portals(settings):
    from earnings_watch.ir_harvest import harvest_ir_assets

    cat = Catalogue(settings.db)
    # Regular issuer with only calendar_url set -> should harvest from calendar_url
    plain_src = source(key="plainco", ticker="PLN", exchange="XNAS").model_copy(
        update={
            "calendar_url": "https://plainco.example/events",
            "results_url": None,
            "presentations_url": None,
            "transcripts_url": None,
            "archive_url": None,
        }
    )
    cat.put_source(plain_src)

    fetched_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fetched_urls.append(str(request.url))
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=(
                "<html><body><div>Q3 2026 Earnings Deck "
                '<a href="/docs/Q3_2026_Deck.pdf"></a></div></body></html>'
            ),
        )

    transport = _make_transport({"plainco.example", "www1.hkexnews.hk", "www.sec.gov"}, handler)
    runner = _StubRunner(
        [
            {
                "items": [
                    {
                        "url": "https://plainco.example/docs/Q3_2026_Deck.pdf",
                        "category": "presentation",
                        "title": "Q3 2026 Earnings Deck",
                        "evidence": "Q3 2026 Earnings Deck",
                    }
                ]
            }
        ]
    )
    assets, calls = await harvest_ir_assets(cat, plain_src, transport, runner=runner)
    assert calls == 1
    assert len(assets) == 1
    assert fetched_urls == ["https://plainco.example/events"]

    # Exchange portal calendar_url (hkexnews.hk and sec.gov) -> must NOT fetch calendar_url
    fetched_urls.clear()
    hk_src = source(key="hkco", ticker="0700", exchange="XHKG").model_copy(
        update={
            "calendar_url": "https://www1.hkexnews.hk/search/titlesearch.xhtml",
            "results_url": None,
            "presentations_url": None,
            "transcripts_url": None,
            "archive_url": None,
        }
    )
    sec_src = source(key="secco", ticker="SECC", exchange="XNAS").model_copy(
        update={
            "calendar_url": "https://www.sec.gov/edgar/browse/?CIK=0000320193",
            "results_url": None,
            "presentations_url": None,
            "transcripts_url": None,
            "archive_url": None,
        }
    )
    cat.put_source(hk_src)
    cat.put_source(sec_src)
    for portal_src in (hk_src, sec_src):
        portal_assets, portal_calls = await harvest_ir_assets(
            cat, portal_src, transport, runner=_StubRunner([])
        )
        assert portal_assets == []
        assert portal_calls == 0
    assert fetched_urls == []


# ---------------------------------------------------------------------------
# 4. Authenticated ID-keyed internal WAF asset download endpoint
# ---------------------------------------------------------------------------


async def test_internal_ir_asset_download_auth_not_found_and_browser_fallback(seeded, monkeypatch):
    lib_tok = "l" * 40
    targets_tok = "t" * 40
    monkeypatch.setenv("TEST_LIBRARY_TARGETS_TOKEN", lib_tok)
    monkeypatch.setenv("TEST_TARGETS_TOKEN", targets_tok)
    seeded.library_targets_tokens_env = ["TEST_LIBRARY_TARGETS_TOKEN"]
    seeded.targets_tokens_env = ["TEST_TARGETS_TOKEN"]

    cat = Catalogue(seeded.db)
    cat.put_ir_asset(
        {
            "id": "asset_ok_001",
            "source_key": "alpha",
            "event_id": None,
            "url": "https://issuer.example/files/q3-deck.pdf",
            "category": "presentation",
            "title": "Q3 Deck",
            "evidence": "Q3 Deck",
            "evidence_url": "https://issuer.example/calendar",
        }
    )
    cat.put_ir_asset(
        {
            "id": "asset_waf_002",
            "source_key": "alpha",
            "event_id": None,
            "url": "https://issuer.example/files/waf-deck.pdf",
            "category": "presentation",
            "title": "WAF Deck",
            "evidence": "WAF Deck",
            "evidence_url": "https://issuer.example/calendar",
        }
    )

    pdf_bytes = b"%PDF-1.7\nhello world\n"
    waf_pdf_bytes = b"%PDF-1.7\nbrowser bypass bytes\n"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/files/q3-deck.pdf":
            return httpx.Response(
                200,
                headers={"content-type": "application/pdf"},
                content=pdf_bytes,
            )
        if request.url.path == "/files/waf-deck.pdf":
            return httpx.Response(403, text="WAF blocked")
        return httpx.Response(404)

    mock_transport = _make_transport({"issuer.example"}, handler)
    mock_browser = _StubBrowser(download_result=(waf_pdf_bytes, "application/pdf"))

    app = create_app(seeded, transport=mock_transport, browser=mock_browser)
    async with (
        app.earnings_app.router.lifespan_context(app.earnings_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client,
    ):
        # Missing, short, wrong, and targets_tokens_env bearer tokens must fail closed with 401
        for headers in (
            {},
            {"Authorization": "Bearer short"},
            {"Authorization": "Bearer " + "x" * 40},
            {"Authorization": "Bearer " + targets_tok},
        ):
            r = await client.get("/internal/ir-assets/asset_ok_001/download", headers=headers)
            assert r.status_code == 401

        auth_headers = {"Authorization": f"Bearer {lib_tok}"}

        # Unknown asset_id returns 404 (even if caller passes a ?url= query param!)
        r_missing = await client.get(
            "/internal/ir-assets/does_not_exist/download?url=https://evil.example/secret",
            headers=auth_headers,
        )
        assert r_missing.status_code == 404

        # Known verified asset streams bytes with Content-Type
        r_ok = await client.get(
            "/internal/ir-assets/asset_ok_001/download",
            headers=auth_headers,
        )
        assert r_ok.status_code == 200
        assert r_ok.content == pdf_bytes
        assert "application/pdf" in r_ok.headers["content-type"]

        # 403 from plain HTTP falls back to browser download
        r_waf = await client.get(
            "/internal/ir-assets/asset_waf_002/download",
            headers=auth_headers,
        )
        assert r_waf.status_code == 200
        assert r_waf.content == waf_pdf_bytes
        assert "application/pdf" in r_waf.headers["content-type"]
        assert mock_browser.download_calls == ["https://issuer.example/files/waf-deck.pdf"]

        # Unconfigured library_targets_tokens_env fails closed with 401
        seeded.library_targets_tokens_env = []
        r_unconf = await client.get(
            "/internal/ir-assets/asset_ok_001/download",
            headers=auth_headers,
        )
        assert r_unconf.status_code == 401


# ---------------------------------------------------------------------------
# 5. Review P1/P2 regressions: hub corroboration, browser allowlists,
#    issuer_hosts refresh, blob cache + 304 + no browser.read, and GMT -> UTC
# ---------------------------------------------------------------------------


async def test_discover_ir_hubs_blocks_newsroom_social_nav_and_host_smuggling(settings):
    from earnings_watch.heal import discover_ir_hubs

    cat = Catalogue(settings.db)
    src = source(key="acme2", ticker="ACM2", exchange="XNAS").model_copy(
        update={
            "issuer": "Acme Photonics",
            "name": "Acme Photonics Inc.",
            "calendar_url": "https://ir.acmephotonics.example/events",
            "results_url": None,
            "presentations_url": None,
            "transcripts_url": None,
            "announcements_url": None,
            "archive_url": None,
            "ir_platform": "generic",
            "calendar_timezone": "America/New_York",
            "calendar_timezone_basis": "Test",
        }
    )
    cat.put_source(src)

    calendar_html = """
    <html><body>
      <header>
        <nav>
          <a href="https://newsroom.acmephotonics.example/press-releases">Newsroom Nav</a>
          <a href="https://nav-only.external.example/ir">Nav Only External</a>
        </nav>
      </header>
      <main>
        <h1>Acme Photonics Investor Events</h1>
        <p>Official investor relations hub with quarterly presentations and financial reports.</p>
        <a href="https://slides.external-cdn.example/acme/decks">Presentations</a>
        <a href="https://newsroom.acmephotonics.example/press-releases">Newsroom Main</a>
        <a href="https://www.linkedin.com/company/acmephotonics">LinkedIn</a>
        <a href="https://www.sec.gov/edgar/browse/?CIK=0001234567">SEC Filings</a>
      </main>
    </body></html>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/events":
            return httpx.Response(200, headers={"content-type": "text/html"}, text=calendar_html)
        return httpx.Response(404)

    transport = _make_transport(
        {"ir.acmephotonics.example"},
        handler,
        apex_domains={"acmephotonics.example"},
    )
    runner = _StubRunner(
        [
            {
                # Same host as captured main-content link, DIFFERENT path -> MUST BE REJECTED
                "results_url": "https://slides.external-cdn.example/other-tenant/smuggled",
                # Exact URL match in main content -> ACCEPTED
                "presentations_url": "https://slides.external-cdn.example/acme/decks",
                # Consumer newsroom subdomain even when linked in nav AND main -> REJECTED
                "announcements_url": "https://newsroom.acmephotonics.example/press-releases",
                # Social/shared blocklist host even when exact URL in main -> REJECTED
                "transcripts_url": "https://www.linkedin.com/company/acmephotonics",
                # External link appearing ONLY in <nav> (stripped by extract_link_manifest) -> REJECTED
                "archive_url": "https://nav-only.external.example/ir",
            }
        ]
    )

    changed = await discover_ir_hubs(src, cat, runner, transport=transport)
    assert changed is True
    updated = {s.key: s for s in cat.sources()}["acme2"]
    assert updated.presentations_url == "https://slides.external-cdn.example/acme/decks"
    assert updated.results_url is None
    assert updated.announcements_url is None
    assert updated.transcripts_url is None
    assert updated.archive_url is None


async def test_discover_ir_hubs_passes_allow_hosts_and_apex_to_browser_read(settings):
    from earnings_watch.heal import discover_ir_hubs

    cat = Catalogue(settings.db)
    src = source(key="wafco", ticker="WAFC", exchange="XNAS").model_copy(
        update={
            "calendar_url": "https://ir.wafco.example/events",
            "results_url": None,
            "presentations_url": None,
            "ir_platform": "generic",
        }
    )
    cat.put_source(src)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="WAF blocked")

    transport = _make_transport({"ir.wafco.example"}, handler, apex_domains={"wafco.example"})

    recorded_kwargs: list[dict[str, Any]] = []

    class _AllowlistBrowser:
        async def read(self, url: str, **kwargs: Any) -> Capture:
            recorded_kwargs.append({"url": url, **kwargs})
            return Capture(
                url=url,
                text="WAFCo Investor Events page with full details for shareholders.",
                links=({"url": "https://ir.wafco.example/results", "title": "Results"},),
            )

    runner = _StubRunner([{"results_url": "https://ir.wafco.example/results"}])
    changed = await discover_ir_hubs(
        src, cat, runner, transport=transport, browser=_AllowlistBrowser()
    )
    assert changed is True
    assert len(recorded_kwargs) == 1
    assert recorded_kwargs[0]["allow_hosts"] == {"ir.wafco.example"}
    assert recorded_kwargs[0]["allow_apex"] == {"wafco.example"}


async def test_maintenance_sweep_skips_discover_ir_hubs_for_exchange_portals(settings):
    cat = Catalogue(settings.db)
    hk_src = source(key="hkportal", ticker="0700", exchange="XHKG").model_copy(
        update={
            "calendar_url": "https://www1.hkexnews.hk/search/titlesearch.xhtml",
            "results_url": None,
            "presentations_url": None,
            "calendar_timezone": None,
            "lei": "5493001KJTIIGC8Y1R12",
        }
    )
    cat.put_source(hk_src)
    PersonalStore(settings.db, "local").watch("0700", "XHKG")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text="<html><body><h1>HKEX Portal</h1></body></html>",
        )

    sweep_transport = _make_transport({"www1.hkexnews.hk"}, handler)
    runner = _StubRunner(
        [
            {"events": [], "complete": True, "page_relevant": True},
        ]
    )
    maint = Maintenance(settings, runner=runner, transport=sweep_transport)
    await maint.sweep(force=True)
    # Only the calendar extraction task should have run; discover_ir_hubs must NOT run.
    assert all(task.schema.__name__ != "IrHubProposal" for task in runner.tasks)


async def test_maintenance_sweep_includes_hub_urls_in_issuer_hosts_and_refreshes_discovered(
    settings, monkeypatch
):
    from earnings_watch import maintenance as maint_mod

    cat = Catalogue(settings.db)
    src = source(key="hubco", ticker="HUBC", exchange="XNAS").model_copy(
        update={
            "calendar_url": "https://ir.hubco.example/events",
            "results_url": None,
            "presentations_url": None,
            "transcripts_url": "https://transcripts.hubpartner.example/t",
            "archive_url": "https://archive.hubpartner.example/a",
            "ir_platform": "generic",
            "calendar_timezone": "America/New_York",
            "calendar_timezone_basis": "Test",
            "lei": "5493001KJTIIGC8Y1R12",
        }
    )
    cat.put_source(src)
    cat.commit_issuer(
        "hubco",
        [
            event(
                key="hubco",
                ticker="HUBC",
                source_url="https://ir.hubco.example/events",
            )
        ],
        run_id="seed-hubco",
    )
    PersonalStore(settings.db, "local").watch("HUBC", "XNAS")

    fetched_urls: list[str] = []
    created_transports: list[Transport] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fetched_urls.append(str(request.url))
        if request.url.host == "ir.hubco.example":
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                text=(
                    "<html><body><main><h1>HubCo Investor Calendar</h1>"
                    "<p>Official investor relations events and presentations page.</p>"
                    '<a href="https://slides.new-cdn.example/hubco/decks">Presentations</a>'
                    "</main></body></html>"
                ),
            )
        if request.url.host == "slides.new-cdn.example":
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                text=(
                    "<html><body><div>Q4 2026 Presentation "
                    '<a href="https://slides.new-cdn.example/hubco/q4-2026.pdf">PDF</a>'
                    "</div></body></html>"
                ),
            )
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<html></html>")

    real_transport_cls = Transport

    def _mock_transport_factory(hosts: set[str], **kwargs: Any) -> Transport:
        kwargs["pace"] = 0
        kwargs["mock"] = httpx.MockTransport(handler)
        kwargs["resolver"] = _public_resolver
        t = real_transport_cls(hosts, **kwargs)
        created_transports.append(t)
        return t

    monkeypatch.setattr(maint_mod, "Transport", _mock_transport_factory)

    runner = _StubRunner(
        [
            # 1) Calendar extraction
            {"events": [], "complete": True, "page_relevant": True},
            # 2) discover_ir_hubs proposal
            {"presentations_url": "https://slides.new-cdn.example/hubco/decks"},
            # 3) harvest_ir_assets delta classification for newly discovered presentations_url
            {
                "items": [
                    {
                        "url": "https://slides.new-cdn.example/hubco/q4-2026.pdf",
                        "category": "presentation",
                        "title": "Q4 2026 Presentation",
                        "evidence": "Q4 2026 Presentation",
                    }
                ]
            },
        ]
    )
    maint = Maintenance(settings, runner=runner)
    await maint.sweep(force=True)

    assert created_transports
    sweep_t = created_transports[0]
    # Initial transcripts_url & archive_url hosts were included in issuer_hosts
    assert "transcripts.hubpartner.example" in sweep_t.hosts
    assert "archive.hubpartner.example" in sweep_t.hosts
    # Newly discovered presentations_url host was added before harvest_ir_assets ran in the same sweep
    assert "slides.new-cdn.example" in sweep_t.hosts
    assert "https://slides.new-cdn.example/hubco/decks" in fetched_urls


async def test_internal_ir_asset_download_cache_redirects_304_media_type_and_no_browser_read(
    seeded, monkeypatch
):
    from earnings_watch.ir_harvest import MAX_IR_ASSET_BYTES, write_cached_ir_asset

    lib_tok = "c" * 40
    monkeypatch.setenv("TEST_LIBRARY_TARGETS_TOKEN", lib_tok)
    seeded.library_targets_tokens_env = ["TEST_LIBRARY_TARGETS_TOKEN"]

    cat = Catalogue(seeded.db)
    for aid, url in (
        ("asset_cached_001", "https://issuer.example/files/cached.pdf"),
        ("asset_redir_002", "https://issuer.example/files/redirect.pdf"),
        ("asset_304_003", "https://issuer.example/files/not-modified.pdf"),
        ("asset_403_004", "https://issuer.example/files/waf-only.pdf"),
    ):
        cat.put_ir_asset(
            {
                "id": aid,
                "source_key": "alpha",
                "event_id": None,
                "url": url,
                "category": "presentation",
                "title": aid,
                "evidence": aid,
                "evidence_url": "https://issuer.example/calendar",
            }
        )

    # Pre-populate disk cache for asset_cached_001 (simulating worker-cached blob)
    cached_bytes = b"%PDF-1.7\ncached-on-disk\n"
    assert write_cached_ir_asset(
        seeded.data_dir,
        "asset_cached_001",
        cached_bytes,
        "application/pdf; charset=binary",
    )

    outbound_urls: list[str] = []
    redir_bytes = b"%PDF-1.7\nsame-apex-cdn-pdf\n"

    def handler(request: httpx.Request) -> httpx.Response:
        outbound_urls.append(str(request.url))
        if request.url.host == "issuer.example" and request.url.path == "/files/redirect.pdf":
            return httpx.Response(
                302,
                headers={"location": "https://cdn.issuer.example/files/final.pdf"},
            )
        if request.url.host == "cdn.issuer.example" and request.url.path == "/files/final.pdf":
            return httpx.Response(
                200,
                headers={"content-type": "application/pdf; charset=binary"},
                content=redir_bytes,
            )
        if request.url.path == "/files/not-modified.pdf":
            return httpx.Response(304)
        if request.url.path == "/files/waf-only.pdf":
            return httpx.Response(403, text="WAF blocked")
        return httpx.Response(404)

    # Shared transport with empty initial hosts (relies on per-request allow_hosts + allow_apex!)
    shared_transport = _make_transport(set(), handler, max_bytes=MAX_IR_ASSET_BYTES)

    class _ReadOnlyBrowser:
        def __init__(self) -> None:
            self.read_calls: list[str] = []

        async def read(self, url: str) -> Capture:
            self.read_calls.append(url)
            return Capture(url=url, text="DOM text is not a PDF")

    ro_browser = _ReadOnlyBrowser()
    app = create_app(seeded, transport=shared_transport, browser=ro_browser)
    assert app.earnings_app.state.asset_transport is shared_transport
    assert shared_transport.max_bytes == 25 * 1024 * 1024

    auth_headers = {"Authorization": f"Bearer {lib_tok}"}
    async with (
        app.earnings_app.router.lifespan_context(app.earnings_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client,
    ):
        # 1. Cached blob is served directly with zero outbound HTTP calls and stripped media_type
        r_cached = await client.get(
            "/internal/ir-assets/asset_cached_001/download", headers=auth_headers
        )
        assert r_cached.status_code == 200
        assert r_cached.content == cached_bytes
        assert r_cached.headers["content-type"] == "application/pdf"
        assert outbound_urls == []

        # 2. Same-apex redirect succeeds on shared transport, strips media_type params, and populates cache
        r_redir = await client.get(
            "/internal/ir-assets/asset_redir_002/download", headers=auth_headers
        )
        assert r_redir.status_code == 200
        assert r_redir.content == redir_bytes
        assert r_redir.headers["content-type"] == "application/pdf"
        assert outbound_urls == [
            "https://issuer.example/files/redirect.pdf",
            "https://cdn.issuer.example/files/final.pdf",
        ]
        # Second request hits disk cache (no additional outbound fetch!)
        r_redir_again = await client.get(
            "/internal/ir-assets/asset_redir_002/download", headers=auth_headers
        )
        assert r_redir_again.status_code == 200
        assert r_redir_again.content == redir_bytes
        assert len(outbound_urls) == 2

        # 3. HTTP 304 returns 502 (never 200 OK with empty bytes)
        r_304 = await client.get("/internal/ir-assets/asset_304_003/download", headers=auth_headers)
        assert r_304.status_code == 502

        # 4. Browser without .download() must NEVER fall back to browser.read()
        r_403 = await client.get("/internal/ir-assets/asset_403_004/download", headers=auth_headers)
        assert r_403.status_code == 502
        assert ro_browser.read_calls == []

        # 5. Invalid asset_id rejected with 404
        r_bad = await client.get("/internal/ir-assets/bad$id!/download", headers=auth_headers)
        assert r_bad.status_code == 404


def test_canonicalize_tz_maps_gmt_to_utc_and_bst_to_london():
    from earnings_watch.model.events import EventType, ExtractClaim, canonicalize_tz

    assert canonicalize_tz("GMT") == "UTC"
    assert canonicalize_tz("gmt") == "UTC"
    assert canonicalize_tz("BST") == "Europe/London"
    claim = ExtractClaim(
        type=EventType.EARNINGS,
        period="2026Q2",
        date=date(2026, 7, 20),
        release_time="07:00",
        release_tz="GMT",
        evidence="Results at 07:00 GMT",
    )
    assert claim.release_tz == "UTC"


async def test_gleif_filters_branch_and_fund_and_prefers_exact_core_name():
    from earnings_watch.providers.gleif import resolve_lei

    src_bank = source(key="euro-bank", ticker="EUBK").model_copy(
        update={"issuer": "Nordic Bank", "name": "Nordic Bank"}
    )
    payload = {
        "data": [
            {
                "id": "52990000000000000001",
                "attributes": {
                    "lei": "52990000000000000001",
                    "entity": {
                        "legalName": {"name": "Nordic Bank-Stiftung"},
                        "status": "ACTIVE",
                        "category": "GENERAL",
                    },
                    "registration": {"status": "ISSUED"},
                },
            },
            {
                "id": "52990000000000000002",
                "attributes": {
                    "lei": "52990000000000000002",
                    "entity": {
                        "legalName": {"name": "NORDIC BANK Aktiengesellschaft"},
                        "status": "ACTIVE",
                        "category": "GENERAL",
                    },
                    "registration": {"status": "ISSUED"},
                },
            },
            {
                "id": "52990000000000000003",
                "attributes": {
                    "lei": "52990000000000000003",
                    "entity": {
                        "legalName": {"name": "Nordic Bank S.p.A."},
                        "status": "ACTIVE",
                        "category": "BRANCH",
                    },
                    "registration": {"status": "ISSUED"},
                },
            },
            {
                "id": "52990000000000000004",
                "attributes": {
                    "lei": "52990000000000000004",
                    "entity": {
                        "legalName": {"name": "Nordic Bank Finance B.V."},
                        "status": "ACTIVE",
                        "category": "GENERAL",
                    },
                    "registration": {"status": "ISSUED"},
                },
            },
        ]
    }
    transport = _make_transport(
        {"api.gleif.org"},
        lambda req: httpx.Response(200, json=payload),
    )
    lei = await resolve_lei(src_bank, transport=transport)
    assert lei == "52990000000000000002"


async def test_discover_ir_hubs_uses_sanitized_page_and_text_keys_and_includes_same_apex_nav(
    tmp_path,
):
    import json

    from earnings_watch.heal import IrHubProposal, discover_ir_hubs
    from earnings_watch.store.database import initialize

    db = tmp_path / "earnings.db"
    initialize(db)
    cat = Catalogue(db)
    src = source(key="nav-issuer", ticker="NAVI").model_copy(
        update={
            "issuer": "Nav Issuer",
            "name": "Nav Issuer",
            "calendar_url": "https://ir.nav-issuer.example/calendar",
        }
    )
    cat.put_source(src)

    html_doc = (
        "<html><body>"
        "<nav><a href='/presentations'>Presentations</a>"
        "<a href='https://evil.example/nav-spoof'>External Nav</a></nav>"
        "<main><h1>Financial Calendar</h1>"
        "<p>Annual results and investor briefings are published on this official IR portal.</p>"
        "</main></body></html>"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if "GetEventList" in str(req.url):
            return httpx.Response(404)
        return httpx.Response(200, text=html_doc, headers={"content-type": "text/html"})

    transport = _make_transport({"ir.nav-issuer.example"}, handler)

    seen_prompts: list[dict] = []

    class _Runner:
        async def run(self, task):
            seen_prompts.append(json.loads(task.prompt))
            return AgentResult(
                IrHubProposal(
                    presentations_url="https://ir.nav-issuer.example/presentations",
                    archive_url="https://evil.example/nav-spoof",
                ),
                "stub",
            )

    changed = await discover_ir_hubs(src, cat, _Runner(), transport=transport)
    assert changed is True
    assert len(seen_prompts) == 1
    assert "page" in seen_prompts[0]
    assert "page_text" not in seen_prompts[0]
    link_map = {item["url"]: item.get("text") for item in seen_prompts[0]["links"]}
    assert link_map.get("https://ir.nav-issuer.example/presentations") == "Presentations"
    assert "https://evil.example/nav-spoof" not in link_map

    saved = next(s for s in cat.sources() if s.key == "nav-issuer")
    assert saved.presentations_url == "https://ir.nav-issuer.example/presentations"
    assert saved.archive_url is None
