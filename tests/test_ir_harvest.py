"""Tests for 2-phase IR asset harvesting, ir_assets persistence, and schema=2 library-targets."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest

from earnings_watch.connections import _library_targets_payload
from earnings_watch.ir_harvest import (
    classify_ir_delta,
    discover_q4_ir_assets,
    extract_link_manifest,
    harvest_ir_assets,
)
from earnings_watch.llm.runner import AgentResult, AgentTask
from earnings_watch.model.events import Event, EventStatus, EventType
from earnings_watch.model.sources import FetchStrategy, PeriodScheme, Source
from earnings_watch.polling import poll
from earnings_watch.settings import Settings
from earnings_watch.store.database import Catalogue, PersonalStore, add_person, initialize
from earnings_watch.transport import Transport


def _source() -> Source:
    return Source(
        key="example-corp",
        issuer="Example Corp",
        ticker="EXM",
        name="Example Corp",
        exchange="XNYS",
        calendar_url="https://investors.example.com/calendar",
        results_url="https://investors.example.com/results",
        presentations_url="https://investors.example.com/events-and-presentations",
        transcripts_url="https://investors.example.com/transcripts",
        fetch=FetchStrategy.PLAIN,
        period_scheme=PeriodScheme.CALENDAR_Q,
        fy_end_month=12,
    )


class _StubRunner:
    def __init__(self, payload: dict[str, object] | None) -> None:
        self.payload = payload
        self.calls: list[AgentTask] = []

    async def run(self, task: AgentTask, *, research_config: Path | None = None) -> AgentResult:
        del research_config
        self.calls.append(task)
        if self.payload is None:
            return AgentResult(parsed=None, backend="stub")
        return AgentResult(parsed=task.schema.model_validate(self.payload), backend="stub")


def test_extract_link_manifest_strips_chrome_and_diffs_seen_urls() -> None:
    nav = "\n".join(f'<a href="/nav/{i}">Nav {i}</a>' for i in range(120))
    html = f"""
    <html><body>
      <header><nav>{nav}</nav></header>
      <main>
        <table>
          <tr>
            <td>Nov 5, 2026</td>
            <td>Q3 2026 Earnings Presentation</td>
            <td><a href="https://cdn.example.net/99/Q3-Deck.pdf">PDF</a></td>
            <td><a href="https://cdn.example.net/99/Q3-Audio.mp3">Listen</a></td>
          </tr>
        </table>
      </main>
      <footer>{nav}</footer>
    </body></html>
    """
    manifest = extract_link_manifest("https://investors.example.com/events-and-presentations", html)
    assert [m.url for m in manifest] == [
        "https://cdn.example.net/99/Q3-Deck.pdf",
        "https://cdn.example.net/99/Q3-Audio.mp3",
    ]
    assert "Q3 2026 Earnings Presentation" in manifest[0].context
    assert manifest[0].text == "PDF"

    delta = extract_link_manifest(
        "https://investors.example.com/events-and-presentations",
        html,
        seen_urls=[m.url for m in manifest],
    )
    assert delta == ()


@pytest.mark.asyncio
async def test_classify_ir_delta_zero_calls_when_empty_and_rejects_hallucinations() -> None:
    src = _source()
    empty_runner = _StubRunner({"items": []})
    assets, calls = await classify_ir_delta(
        src, "https://investors.example.com/events-and-presentations", [], empty_runner
    )
    assert assets == []
    assert calls == 0
    assert empty_runner.calls == []

    html = """
    <main><ul>
      <li>Investor Day 2026 <a href="https://cdn.example.net/99/id-2026.pdf">Slides</a></li>
      <li>Q3 Call <a href="https://media.example.org/q3-replay.mp3">Replay</a></li>
    </ul></main>
    """
    manifest = extract_link_manifest("https://investors.example.com/events-and-presentations", html)
    runner = _StubRunner(
        {
            "items": [
                {
                    "url": "https://cdn.example.net/99/id-2026.pdf",
                    "category": "presentation",
                    "title": "Investor Day 2026",
                    "published_date": "2026-10-15",
                    "period": None,
                    "evidence": "Investor Day 2026",
                },
                {
                    "url": "https://media.example.org/q3-replay.mp3",
                    "category": "audio_replay",
                    "title": "Q3 Call Replay",
                    "published_date": "2026-11-05",
                    "period": "2026Q3",
                    "evidence": "Q3 Call",
                },
                {
                    "url": "https://cdn.example.net/99/hallucinated.pdf",
                    "category": "presentation",
                    "title": "Fake",
                    "published_date": "2026-11-05",
                    "period": None,
                    "evidence": "Investor Day 2026",
                },
            ]
        }
    )
    verified, used = await classify_ir_delta(
        src, "https://investors.example.com/events-and-presentations", manifest, runner
    )
    assert used == 1
    assert len(runner.calls) == 1
    assert runner.calls[0].kind == "json"
    assert runner.calls[0].max_turns == 1
    assert [v["category"] for v in verified] == ["presentation", "audio_replay"]


@pytest.mark.asyncio
async def test_polling_runs_ir_harvest_even_when_released_at_already_set(tmp_path: Path) -> None:
    db = tmp_path / "earnings.db"
    initialize(db)
    cat = Catalogue(db)
    src = _source()
    cat.put_source(src)
    today = datetime.now(timezone.utc).date()
    ev = Event(
        id=f"earnings:{src.key}:2026Q3",
        issuer_key=src.key,
        ticker=src.ticker,
        type=EventType.EARNINGS,
        period="2026Q3",
        date=today,
        status=EventStatus.IR_CONFIRMED,
        source_url=src.calendar_url,
        evidence="Q3 2026 earnings",
        first_seen=today,
        last_verified=today,
    )
    cat.commit_issuer(src.key, [ev], run_id="r1", authoritative=True)
    # Simulate SEC/HKEX already having found the press release earlier today.
    cat.set_state(
        "release_watch",
        ev.id,
        {
            "event_date": str(today),
            "released_at": datetime.now(timezone.utc).isoformat(),
            "attempts": 1,
        },
    )

    ir_calls: list[str] = []

    async def fake_ir_harvest(source, event_row):
        ir_calls.append(event_row["id"])
        return [{"id": "asset-1", "url": "https://cdn.example.net/99/deck.pdf"}]

    transport = Transport(
        hosts={"investors.example.com"},
        mock=httpx.MockTransport(lambda _req: httpx.Response(200, text="<html></html>")),
        resolver=lambda _h, _p, **_kw: [(2, 1, 6, "", ("93.184.216.34", 443))],
        pace=0.0,
    )
    count = await poll(
        cat,
        src,
        transport,
        ir_harvest=fake_ir_harvest,
        providers={"generic_ir"},
    )
    assert ir_calls == [ev.id]
    assert count >= 1


@pytest.mark.asyncio
async def test_ir_assets_persistence_and_library_targets_v2(tmp_path: Path) -> None:
    db = tmp_path / "earnings.db"
    initialize(db)
    cat = Catalogue(db)
    src = _source()
    cat.put_source(src)
    add_person(db, "alice")
    PersonalStore(db, "alice").watch(src.ticker, src.exchange or "", origin="manual")

    # Persist an Investor Day presentation with event_id=None
    cat.put_ir_asset(
        {
            "id": "asset-investor-day",
            "source_key": src.key,
            "event_id": None,
            "url": "https://cdn.example.net/99/investor-day-2026.pdf",
            "category": "presentation",
            "role": "presentation",
            "title": "Investor Day 2026",
            "published_date": "2026-10-15",
            "period": None,
            "evidence": "Investor Day 2026",
            "evidence_url": src.presentations_url or "",
        }
    )

    settings = Settings(data_dir=tmp_path)
    payload_v2 = await _library_targets_payload(settings, directory=None, schema_version=2)
    assert payload_v2["schema"] == 2
    comp = payload_v2["companies"][0]
    assert comp["ir_urls"]["presentations"] == src.presentations_url
    assert comp["ir_urls"]["transcripts"] == src.transcripts_url
    assert len(comp["ir_assets"]) == 1
    assert comp["ir_assets"][0]["published_date"] == "2026-10-15"
    assert comp["ir_assets"][0]["category"] == "presentation"

    # Verify schema=1 stays backward compatible
    payload_v1 = await _library_targets_payload(settings, directory=None, schema_version=1)
    assert payload_v1["schema"] == 1
    assert "ir_assets" not in payload_v1["companies"][0]


@pytest.mark.asyncio
async def test_harvest_ir_assets_persists_seen_urls_and_skips_llm_on_second_pass(
    tmp_path: Path,
) -> None:
    db = tmp_path / "earnings.db"
    initialize(db)
    cat = Catalogue(db)
    src = _source()
    cat.put_source(src)

    html = """
    <html><body><main>
      <div>Q3 2026 Slides <a href="https://cdn.example.net/99/q3-slides.pdf">PDF</a></div>
    </main></body></html>
    """
    transport = Transport(
        hosts={"investors.example.com"},
        mock=httpx.MockTransport(
            lambda _req: httpx.Response(200, text=html, headers={"content-type": "text/html"})
        ),
        resolver=lambda _h, _p, **_kw: [(2, 1, 6, "", ("93.184.216.34", 443))],
        pace=0.0,
    )
    runner = _StubRunner(
        {
            "items": [
                {
                    "url": "https://cdn.example.net/99/q3-slides.pdf",
                    "category": "presentation",
                    "title": "Q3 2026 Slides",
                    "published_date": "2026-11-05",
                    "period": "2026Q3",
                    "evidence": "Q3 2026 Slides",
                }
            ]
        }
    )
    found1, calls1 = await harvest_ir_assets(cat, src, transport, runner=runner)
    assert len(found1) == 1
    assert calls1 == 1

    # Second pass on unchanged HTML must make 0 LLM calls!
    found2, calls2 = await harvest_ir_assets(cat, src, transport, runner=runner)
    assert found2 == []
    assert calls2 == 0
    assert len(runner.calls) == 1


@pytest.mark.asyncio
async def test_q4_ir_assets_discovers_presentations_and_events() -> None:
    src = _source()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("GetPresentationList"):
            return httpx.Response(
                200,
                json={
                    "GetPresentationListResult": [
                        {
                            "Title": "Investor Day 2026",
                            "PresentationDate": "10/15/2026 09:00:00",
                            "DocumentPath": "https://cdn.example.net/99/id.pdf",
                        }
                    ]
                },
            )
        if request.url.path.endswith("GetEventList"):
            return httpx.Response(
                200,
                json={
                    "GetEventListResult": [
                        {
                            "Title": "Q3 2026 Earnings Call",
                            "StartDate": "11/05/2026 14:00:00",
                            "WebCastLink": "https://cdn.example.net/99/call.mp3",
                            "Attachments": [
                                {
                                    "Title": "Q3 Transcript",
                                    "Type": "Transcript",
                                    "Url": "https://cdn.example.net/99/q3-transcript.pdf",
                                }
                            ],
                        }
                    ]
                },
            )
        return httpx.Response(404)

    transport = Transport(
        hosts={"investors.example.com"},
        mock=httpx.MockTransport(handler),
        resolver=lambda _h, _p, **_kw: [(2, 1, 6, "", ("93.184.216.34", 443))],
        pace=0.0,
    )
    assets = await discover_q4_ir_assets(transport, src, today=date(2026, 11, 20))
    cats = {a["category"] for a in assets}
    assert cats == {"presentation", "transcript", "audio_replay"}


@pytest.mark.asyncio
async def test_maintenance_harvest_ir_backfill_and_missing_table_tolerance(tmp_path: Path) -> None:
    import sqlite3
    from earnings_watch.maintenance import Maintenance
    from earnings_watch.store.database import LibraryReader

    db = tmp_path / "earnings.db"
    initialize(db)
    # Verify LibraryReader.ir_assets() tolerates legacy DBs without ir_assets table
    with sqlite3.connect(db) as raw:
        raw.execute("DROP TABLE ir_assets")
    assert LibraryReader(db).ir_assets() == []

    # Re-initialize and test Maintenance.harvest_ir()
    initialize(db)
    cat = Catalogue(db)
    src = _source()
    cat.put_source(src)
    add_person(db, "alice")
    PersonalStore(db, "alice").watch(src.ticker, src.exchange or "", origin="manual")

    html = '<html><body><main><div>Q3 Deck <a href="https://cdn.example.net/99/q3.pdf">PDF</a></div></main></body></html>'
    transport = Transport(
        hosts={"investors.example.com"},
        mock=httpx.MockTransport(
            lambda _req: httpx.Response(200, text=html, headers={"content-type": "text/html"})
        ),
        resolver=lambda _h, _p, **_kw: [(2, 1, 6, "", ("93.184.216.34", 443))],
        pace=0.0,
    )
    runner = _StubRunner(
        {
            "items": [
                {
                    "url": "https://cdn.example.net/99/q3.pdf",
                    "category": "presentation",
                    "title": "Q3 Deck",
                    "published_date": "2026-11-05",
                    "period": "2026Q3",
                    "evidence": "Q3 Deck",
                }
            ]
        }
    )
    settings = Settings(data_dir=tmp_path)
    maint = Maintenance(settings, runner=runner, transport=transport)
    res = await maint.harvest_ir()
    assert res["sources"] == 1
    assert res["assets"] == 1
    assert res["calls"] == 1
    assert len(LibraryReader(db).ir_assets()) == 1


@pytest.mark.asyncio
async def test_harvest_includes_calendar_url_alongside_results_url(tmp_path: Path) -> None:
    db = tmp_path / "earnings.db"
    initialize(db)
    cat = Catalogue(db)
    src = Source(
        key="cal-webcast",
        issuer="Calendar Webcast Corp",
        ticker="CALW",
        name="Calendar Webcast Corp",
        calendar_url="https://investors.example.com/events",
        results_url="https://investors.example.com/results",
        fetch="plain",
        period_scheme="calendar-q",
        fy_end_month=12,
    )
    cat.put_source(src)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/results":
            return httpx.Response(
                200,
                text="<html><body><main><p>No links yet</p></main></body></html>",
                headers={"content-type": "text/html"},
            )
        if request.url.path == "/events":
            return httpx.Response(
                200,
                text=(
                    "<html><body><main>"
                    '<div>Q3 2026 Call <a href="https://events.example.net/attendee/123">Webcast</a></div>'
                    "</main></body></html>"
                ),
                headers={"content-type": "text/html"},
            )
        return httpx.Response(404)

    transport = Transport(
        hosts={"investors.example.com"},
        mock=httpx.MockTransport(handler),
        resolver=lambda _h, _p, **_kw: [(2, 1, 6, "", ("93.184.216.34", 443))],
        pace=0.0,
    )
    runner = _StubRunner(
        {
            "items": [
                {
                    "url": "https://events.example.net/attendee/123",
                    "category": "webcast_page",
                    "title": "Q3 2026 Earnings Call Webcast",
                    "published_date": "2026-11-05",
                    "period": "2026Q3",
                    "evidence": "Q3 2026 Call",
                }
            ]
        }
    )
    found, _ = await harvest_ir_assets(cat, src, transport, runner=runner, today=date(2026, 11, 10))
    assert any(a["url"] == "https://events.example.net/attendee/123" for a in found)


@pytest.mark.asyncio
async def test_harvest_2hop_event_detail_transcript_recheck_and_precache(tmp_path: Path) -> None:
    from earnings_watch.ir_harvest import read_cached_ir_asset

    db = tmp_path / "earnings.db"
    initialize(db)
    cat = Catalogue(db)
    src = Source(
        key="twohop",
        issuer="TwoHop Corp",
        ticker="TWOH",
        name="TwoHop Corp",
        calendar_url="https://investors.example.com/events",
        fetch="plain",
        period_scheme="calendar-q",
        fy_end_month=12,
    )
    cat.put_source(src)

    detail_state = {"has_pdf": False}
    pdf_bytes = b"%PDF-1.4 transcript content"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/events":
            return httpx.Response(
                200,
                text=(
                    "<html><body><main>"
                    '<div>Q3 2026 Call <a href="/events/event-details/2026/q3-call">Webcast & Transcript</a></div>'
                    "</main></body></html>"
                ),
                headers={"content-type": "text/html"},
            )
        if request.url.path == "/events/event-details/2026/q3-call":
            if not detail_state["has_pdf"]:
                return httpx.Response(
                    200,
                    text="<html><body><main><p>Call scheduled soon</p></main></body></html>",
                    headers={"content-type": "text/html"},
                )
            return httpx.Response(
                200,
                text=(
                    "<html><body><main>"
                    '<div class="EventPage-transcript">Transcript: '
                    '<a href="//cdn.example.com/files/q3-transcript.pdf">PDF</a></div>'
                    "</main></body></html>"
                ),
                headers={"content-type": "text/html"},
            )
        if request.url.path == "/files/q3-transcript.pdf":
            return httpx.Response(
                200,
                content=pdf_bytes,
                headers={"content-type": "application/pdf"},
            )
        return httpx.Response(404)

    transport = Transport(
        hosts={"investors.example.com", "cdn.example.com"},
        mock=httpx.MockTransport(handler),
        resolver=lambda _h, _p, **_kw: [(2, 1, 6, "", ("93.184.216.34", 443))],
        pace=0.0,
    )
    runner = _StubRunner(
        {
            "items": [
                {
                    "url": "https://investors.example.com/events/event-details/2026/q3-call",
                    "category": "webcast_page",
                    "title": "Q3 2026 Earnings Call",
                    "published_date": "2026-11-05",
                    "period": "2026Q3",
                    "evidence": "Q3 2026 Call",
                }
            ]
        }
    )

    # Pass 1 (pre-call): event-detail page saved, no transcript yet.
    found1, _ = await harvest_ir_assets(
        cat, src, transport, runner=runner, today=date(2026, 11, 5), data_dir=tmp_path
    )
    assert any(a["category"] == "webcast_page" for a in found1)
    assert not any(a["category"] == "transcript" for a in found1)

    # Pass 2 (T+2 post-call): even though URL is in ir_seen_urls, 2-hop recheck finds the PDF
    # and pre-caches it in data_dir/ir_asset_cache!
    detail_state["has_pdf"] = True
    found2, _ = await harvest_ir_assets(
        cat, src, transport, runner=runner, today=date(2026, 11, 7), data_dir=tmp_path
    )
    tx = [a for a in found2 if a["category"] == "transcript"]
    assert len(tx) == 1
    assert tx[0]["url"] == "https://cdn.example.com/files/q3-transcript.pdf"
    cached = read_cached_ir_asset(tmp_path, tx[0]["id"])
    assert cached is not None
    bin_path, media_type = cached
    assert media_type == "application/pdf"
    assert bin_path.read_bytes() == pdf_bytes


@pytest.mark.asyncio
async def test_detail_path_prepared_remarks_split_and_backfill_events(tmp_path: Path) -> None:
    from earnings_watch.ir_harvest import read_cached_ir_asset

    db = tmp_path / "earnings.db"
    initialize(db)
    cat = Catalogue(db)
    src = Source(
        key="detail-co",
        issuer="Detail Corp",
        ticker="DETL",
        name="Detail Corp",
        calendar_url="https://investors.example.com/news-events/ir-calendar",
        fetch="plain",
        period_scheme="calendar-q",
        fy_end_month=12,
    )
    cat.put_source(src)

    # Seed an older (>14d) event-detail webcast asset on /ir-calendar/detail/...
    cat.put_ir_asset(
        {
            "id": "old-detail-1",
            "source_key": "detail-co",
            "event_id": None,
            "url": "https://investors.example.com/news-events/ir-calendar/detail/20260423-q1-call",
            "category": "webcast_page",
            "role": "webcast_page",
            "title": "Q1 2026 Earnings Call",
            "published_date": "2026-04-23",
            "period": "2026Q1",
            "evidence": "Q1 2026 Earnings Call",
            "evidence_url": "https://investors.example.com/news-events/ir-calendar",
            "first_seen": "2026-04-23T12:00:00+00:00",
        }
    )

    pdf_bytes = b"%PDF-1.4 prepared remarks"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/news-events/ir-calendar":
            return httpx.Response(
                200,
                text="<html><body><main><p>Calendar</p></main></body></html>",
                headers={"content-type": "text/html"},
            )
        if request.url.path == "/news-events/ir-calendar/detail/20260423-q1-call":
            return httpx.Response(
                200,
                text=(
                    "<html><body><main>"
                    '<a href="https://cdn.example.com/prepared_remarks/1Q2026-Call.pdf">'
                    "Prepared Remarks PDF</a>"
                    "</main></body></html>"
                ),
                headers={"content-type": "text/html"},
            )
        if request.url.path == "/prepared_remarks/1Q2026-Call.pdf":
            return httpx.Response(
                200, content=pdf_bytes, headers={"content-type": "application/pdf"}
            )
        return httpx.Response(404)

    transport = Transport(
        hosts={"investors.example.com", "cdn.example.com"},
        mock=httpx.MockTransport(handler),
        resolver=lambda _h, _p, **_kw: [(2, 1, 6, "", ("93.184.216.34", 443))],
        pace=0.0,
    )

    # Without backfill_events, old (>14d) event-detail page is NOT re-crawled.
    found_normal, _ = await harvest_ir_assets(
        cat, src, transport, today=date(2026, 11, 29), data_dir=tmp_path
    )
    assert found_normal == []

    # With backfill_events=True, it IS crawled, classifies as prepared_remarks (not transcript),
    # and pre-caches the PDF!
    found_backfill, _ = await harvest_ir_assets(
        cat, src, transport, today=date(2026, 11, 29), data_dir=tmp_path, backfill_events=True
    )
    pr = [a for a in found_backfill if a["category"] == "prepared_remarks"]
    assert len(pr) == 1
    assert pr[0]["url"] == "https://cdn.example.com/prepared_remarks/1Q2026-Call.pdf"
    assert not any(a["category"] == "transcript" for a in found_backfill)
    cached = read_cached_ir_asset(tmp_path, pr[0]["id"])
    assert cached is not None
    assert cached[0].read_bytes() == pdf_bytes


@pytest.mark.asyncio
async def test_q4_presentation_403_does_not_trip_breaker_for_event_feed(tmp_path: Path) -> None:
    from earnings_watch.ir_harvest import discover_q4_ir_assets

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/feed/Presentation.svc/GetPresentationList":
            return httpx.Response(403, text="Forbidden")
        if request.url.path == "/feed/Event.svc/GetEventList":
            return httpx.Response(
                200,
                json={
                    "GetEventListResult": [
                        {
                            "Title": "Q3 2026 Earnings Call",
                            "StartDate": "10/29/2026 16:30:00",
                            "WebCastLink": "/files/doc_earnings/2026/q3/Full-Call.mp3",
                            "Attachments": [
                                {
                                    "Title": "Q3 2026 Earnings Call Transcript",
                                    "Url": "https://cdn.example.com/q3-2026-transcript.pdf",
                                }
                            ],
                        }
                    ]
                },
                headers={"content-type": "application/json"},
            )
        if request.url.path == "/overview/default.aspx":
            return httpx.Response(
                200,
                text="<html><body>ok</body></html>",
                headers={"content-type": "text/html"},
            )
        return httpx.Response(404)

    transport = Transport(
        hosts={"ir.example.com", "cdn.example.com"},
        mock=httpx.MockTransport(handler),
        resolver=lambda _h, _p, **_kw: [(2, 1, 6, "", ("93.184.216.34", 443))],
        pace=0.0,
    )
    src = Source(
        key="q4-403",
        issuer="Q4 Corp",
        ticker="Q4C",
        name="Q4 Corp",
        calendar_url="https://ir.example.com/overview/default.aspx",
        fetch="plain",
        period_scheme="calendar-q",
        fy_end_month=12,
    )

    items = await discover_q4_ir_assets(transport, src, today=date(2026, 11, 29))
    by_cat = {item["category"]: item for item in items}
    assert by_cat["transcript"]["url"] == "https://cdn.example.com/q3-2026-transcript.pdf"
    assert (
        by_cat["audio_replay"]["url"]
        == "https://ir.example.com/files/doc_earnings/2026/q3/Full-Call.mp3"
    )

    # Host breaker must remain closed for subsequent requests after Presentation.svc 403.
    resp = await transport.get("https://ir.example.com/overview/default.aspx")
    assert resp.status == 200


@pytest.mark.asyncio
async def test_deterministic_html_harvest_without_llm_and_no_sibling_leakage(
    tmp_path: Path,
) -> None:
    db = tmp_path / "earnings.db"
    initialize(db)
    cat = Catalogue(db)
    src = Source(
        key="eu-bank",
        issuer="Example Euro Bank",
        ticker="EEB",
        name="Example Euro Bank",
        calendar_url="https://ir.example.com/calendar",
        results_url="https://ir.example.com/results-centre",
        fetch="plain",
        period_scheme="calendar-q",
        fy_end_month=12,
    )
    cat.put_source(src)

    html_page = """
    <html><body><main>
      <div class="quarter-card">
        <h3>Q3 2026 Results</h3>
        <a href="/files/2026/Q3-2026-Media-Release.pdf">Media Release</a>
        <a href="/files/30102026/bank-q3-2026-transcript.pdf">Q3 2026 Results Transcript (PDF)</a>
        <a href="/files/2026/Q3-2026-Prepared-Remarks.pdf">Prepared remarks by CEO and CFO</a>
        <a href="/audio/bank261104.mp3">Q3 2026 Call Audio</a>
        <a href="https://edge.media-server.com/mmc/p/abc12345/">Conference Call</a>
      </div>
    </main></body></html>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/results-centre":
            return httpx.Response(200, text=html_page, headers={"content-type": "text/html"})
        return httpx.Response(404)

    transport = Transport(
        hosts={"ir.example.com"},
        mock=httpx.MockTransport(handler),
        resolver=lambda _h, _p, **_kw: [(2, 1, 6, "", ("93.184.216.34", 443))],
        pace=0.0,
    )

    found, calls = await harvest_ir_assets(
        cat, src, transport, runner=None, today=date(2026, 11, 29)
    )
    assert calls == 0
    by_url = {a["url"]: a for a in found}
    # Sibling Media Release in the same div must NOT be misclassified as transcript/prepared_remarks.
    assert "https://ir.example.com/files/2026/Q3-2026-Media-Release.pdf" not in by_url
    assert (
        by_url["https://ir.example.com/files/30102026/bank-q3-2026-transcript.pdf"]["category"]
        == "transcript"
    )
    assert (
        by_url["https://ir.example.com/files/30102026/bank-q3-2026-transcript.pdf"][
            "published_date"
        ]
        == "2026-10-30"
    )
    assert (
        by_url["https://ir.example.com/files/2026/Q3-2026-Prepared-Remarks.pdf"]["category"]
        == "prepared_remarks"
    )
    assert (
        by_url["https://ir.example.com/files/2026/Q3-2026-Prepared-Remarks.pdf"]["published_date"]
        == "2026-09-30"
    )
    assert by_url["https://ir.example.com/audio/bank261104.mp3"]["category"] == "audio_replay"
    assert by_url["https://ir.example.com/audio/bank261104.mp3"]["published_date"] == "2026-11-04"
    assert by_url["https://edge.media-server.com/mmc/p/abc12345/"]["category"] == "webcast_page"
