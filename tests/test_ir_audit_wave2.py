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


async def test_resolve_lei_by_isin_and_name_and_sweep_cooldown(settings):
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

    # Wire into Maintenance.sweep() and verify 7-day cooldown in fetch_state["lei_checked_at"]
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

    def sweep_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gleif_hits
        if request.url.host == "api.gleif.org":
            gleif_hits += 1
            return httpx.Response(200, json={"data": []})
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text="<html><body><h1>Investor Calendar</h1><p>Q4 2026 results on 2026-12-15.</p></body></html>",
        )

    sweep_transport = _make_transport({"api.gleif.org", "issuer.example"}, sweep_handler)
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
