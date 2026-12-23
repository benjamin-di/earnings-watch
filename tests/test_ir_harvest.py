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


def test_generic_ir_title_and_normalize_ir_title_helpers() -> None:
    from earnings_watch.model.documents import (
        is_generic_ir_title,
        is_sec_periodic_ir_mirror,
        normalize_ir_title,
    )

    # Generic tokens & boilerplate phrases
    for generic in (
        None,
        "",
        "   ",
        "PDF",
        "(PDF)",
        "html",
        "Transcript",
        "Webcast",
        "Listen to Webcast",
        "Click here",
        "For a PDF version of the transcript, please click here.",
        "Please click here",
        "Earnings Call Transcript",
        "Financial Results",
        "News Release",
        "Document",
        "Report",
    ):
        assert is_generic_ir_title(generic) is True, f"expected generic: {generic!r}"

    for specific in (
        "2026 Q3 Earnings Call",
        "GOOG 10-Q Q3 2026",
        "Investor Day 2026",
        "Q3 2026 Results Transcript (PDF)",
    ):
        assert is_generic_ir_title(specific) is False, f"expected specific: {specific!r}"

    # Preserves context_title (ev_title) over generic raw_title ("Transcript" / boilerplate)
    assert (
        normalize_ir_title(
            "Transcript",
            context_title="2026 Q3 Earnings Call",
            url="https://cdn.example.net/files/jqywhtp3.pdf",
            category="transcript",
        )
        == "2026 Q3 Earnings Call"
    )
    assert (
        normalize_ir_title(
            "For a PDF version of the transcript, please click here.",
            context_title="2026 Q3 Earnings Call",
            url="https://cdn.example.net/files/transcript.pdf",
            category="transcript",
        )
        == "2026 Q3 Earnings Call"
    )

    # Humanizes semantic URL stems and preserves acronyms / SEC form hyphens
    assert (
        normalize_ir_title(
            "PDF",
            url="https://cdn.example.net/files/GOOG-10-Q-Q3-2026.pdf",
            category="quarterly_report",
        )
        == "GOOG 10-Q Q3 2026"
    )
    assert (
        normalize_ir_title(
            "Transcript",
            url="https://cdn.example.net/files/2026_Q3_Earnings_Transcript.pdf",
            category="transcript",
        )
        == "2026 Q3 Earnings Transcript"
    )

    # Rejects opaque URL stems (starthere.jsp, jqywhtp3, UUIDs, hex, pure digits)
    for opaque_url in (
        "https://event.webcasts.com/starthere.jsp?ei=123",
        "https://cdn.example.net/files/jqywhtp3.pdf",
        "https://cdn.example.net/files/550e8400-e29b-41d4-a716-446655440000.pdf",
        "https://cdn.example.net/files/deadbeef01.pdf",
        "https://cdn.example.net/files/12345678.pdf",
        "https://cdn.example.net/files/guest_book.html",
    ):
        normalized = normalize_ir_title("PDF", url=opaque_url, category="presentation")
        assert "starthere" not in normalized.lower()
        assert "jqywhtp3" not in normalized.lower()
        assert "550e8400" not in normalized.lower()
        assert "deadbeef01" not in normalized.lower()
        assert "12345678" not in normalized.lower()
        assert "guest" not in normalized.lower()

    # SEC periodic IR mirror detection
    assert (
        is_sec_periodic_ir_mirror("https://ir.example.com/files/GOOG-10-Q-Q3-2026.pdf", "PDF")
        == "quarterly_report"
    )
    assert (
        is_sec_periodic_ir_mirror("https://ir.example.com/files/doc.pdf", "Form 10-K Annual Report")
        == "annual_report"
    )
    assert (
        is_sec_periodic_ir_mirror("https://ir.example.com/files/fy2025-20-f.pdf", "")
        == "annual_report"
    )
    assert (
        is_sec_periodic_ir_mirror(
            "https://ir.example.com/files/q3-earnings-release.pdf", "Q3 Release"
        )
        is None
    )


@pytest.mark.asyncio
async def test_q4_event_list_skips_future_events_and_preserves_ev_title() -> None:
    src = _source()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("GetEventList"):
            return httpx.Response(
                200,
                json={
                    "GetEventListResult": [
                        {
                            "Title": "2026 Q3 Earnings Call",
                            "StartDate": "11/05/2026 14:00:00",
                            "WebCastLink": "https://events.q4inc.com/attendee/111111",
                            "Attachments": [
                                {
                                    "Title": "For a PDF version of the transcript, please click here.",
                                    "Type": "Transcript",
                                    "Url": "https://cdn.example.net/99/transcript.pdf",
                                }
                            ],
                        },
                        {
                            "Title": "Upcoming Tech Conference (Dec 1)",
                            "StartDate": "12/01/2026 09:00:00",
                            "WebCastLink": "https://events.q4inc.com/attendee/999999",
                            "Attachments": [
                                {
                                    "Title": "Conference Slides",
                                    "Type": "Presentation",
                                    "Url": "https://cdn.example.net/99/future-slides.pdf",
                                }
                            ],
                        },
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
    assets = await discover_q4_ir_assets(transport, src, today=date(2026, 11, 29))
    urls = {a["url"] for a in assets}
    assert "https://events.q4inc.com/attendee/999999" not in urls
    assert "https://cdn.example.net/99/future-slides.pdf" not in urls
    tx = [a for a in assets if a["category"] == "transcript"]
    assert len(tx) == 1
    assert tx[0]["title"] == "2026 Q3 Earnings Call"


@pytest.mark.asyncio
async def test_q4_financial_report_list_classifies_10q_period_and_normalizes_title() -> None:
    src = _source()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("GetFinancialReportList"):
            return httpx.Response(
                200,
                json={
                    "GetFinancialReportListResult": [
                        {
                            "ReportTitle": "Q3 2026 Form 10-Q",
                            "ReportSubType": "Quarterly Report",
                            "ReportDate": "09/30/2026 00:00:00",
                            "Documents": [
                                {
                                    "DocumentTitle": "PDF",
                                    "DocumentCategory": "Financials",
                                    "DocumentPath": "https://cdn.example.net/99/GOOG-10-Q-Q3-2026.pdf",
                                }
                            ],
                        },
                        {
                            "ReportTitle": "",
                            "ReportSubType": "Quarterly",
                            "ReportDate": "06/30/2026 00:00:00",
                            "Documents": [
                                {
                                    "DocumentTitle": "PDF",
                                    "DocumentCategory": "",
                                    "DocumentPath": "https://cdn.example.net/99/GOOG-10-Q-Q2-2026.pdf",
                                }
                            ],
                        },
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
    assets = await discover_q4_ir_assets(transport, src, today=date(2026, 11, 29))
    by_url = {a["url"]: a for a in assets}

    q3 = by_url["https://cdn.example.net/99/GOOG-10-Q-Q3-2026.pdf"]
    assert q3["category"] == "quarterly_report"
    assert q3["title"] == "Q3 2026 Form 10-Q"
    assert q3["period"] == "2026-09-30"
    assert q3["published_date"] is None

    q2 = by_url["https://cdn.example.net/99/GOOG-10-Q-Q2-2026.pdf"]
    assert q2["category"] == "quarterly_report"
    assert q2["title"] == "GOOG 10-Q Q2 2026"
    assert q2["period"] == "2026-06-30"
    assert q2["published_date"] is None


@pytest.mark.asyncio
async def test_earnings_watch_adapter_hygiene_future_webcasts_sec_mirrors_and_titles() -> None:
    from filings_library.adapters.earnings_watch import EarningsWatchAdapter
    from filings_library.models import CompanyTarget, FormFamily, VerifiedDocumentHint

    def _resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    sec_company = CompanyTarget(
        source_key="alphabet",
        ticker="GOOG",
        exchange="XNAS",
        name="Alphabet Inc.",
        sec_cik=1652044,
        ir_assets=[
            VerifiedDocumentHint(
                id="wc-tomorrow",
                event_id="",
                url="https://events.q4inc.com/attendee/1001",
                title="Upcoming Conference (+1d)",
                category="webcast_page",
                role="webcast_page",
                published_date="2026-11-30",
            ),
            VerifiedDocumentHint(
                id="wc-plus2",
                event_id="",
                url="https://events.q4inc.com/attendee/1002",
                title="Upcoming Conference (+2d)",
                category="webcast_page",
                role="webcast_page",
                published_date="2026-12-01",
            ),
            VerifiedDocumentHint(
                id="wc-past",
                event_id="",
                url="https://events.q4inc.com/attendee/1003",
                title="Q3 2026 Earnings Call",
                category="webcast_page",
                role="webcast_page",
                published_date="2026-10-29",
            ),
            VerifiedDocumentHint(
                id="ir-10q-mirror",
                event_id="",
                url="https://ir.example.com/assets/EXM-10-Q-Q3-2026.pdf",
                title="PDF",
                category="results_release",
                role="results_release",
                published_date="2026-10-29",
            ),
            VerifiedDocumentHint(
                id="ir-transcript",
                event_id="",
                url="https://ir.example.com/assets/2026_Q3_Earnings_Transcript.pdf",
                title="Transcript",
                category="transcript",
                role="transcript",
                published_date="2026-10-29",
            ),
        ],
    )
    adapter = EarningsWatchAdapter(resolver=_resolver)
    cands = await adapter.discover(sec_company, today=date(2026, 11, 29))
    ids = {c.external_id for c in cands}
    assert "wc-tomorrow" not in ids
    assert "wc-plus2" not in ids
    assert "ir-10q-mirror" not in ids
    assert ids == {"wc-past", "ir-transcript"}

    by_id = {c.external_id: c for c in cands}
    assert by_id["ir-transcript"].title == "2026 Q3 Earnings Transcript"
    assert by_id["wc-past"].form_family == FormFamily.WEBCAST

    # Non-SEC company keeps 10-Q IR mirror, reclassified from results_release -> quarterly_report
    non_sec_company = CompanyTarget(
        source_key="non-sec-co",
        ticker="NSEC",
        exchange="XLON",
        name="Non SEC Corp",
        sec_cik=None,
        ir_assets=[
            VerifiedDocumentHint(
                id="ir-10q-nonsec",
                event_id="",
                url="https://ir.example.com/files/NSEC-10-Q-Q3-2026.pdf",
                title="PDF",
                category="results_release",
                role="results_release",
                published_date="2026-10-29",
            ),
        ],
    )
    non_sec_cands = await adapter.discover(non_sec_company, today=date(2026, 11, 29))
    assert len(non_sec_cands) == 1
    assert non_sec_cands[0].form_family == FormFamily.QUARTERLY_REPORT
    assert non_sec_cands[0].form_type == "quarterly_report"
    assert non_sec_cands[0].title == "NSEC 10-Q Q3 2026"


def test_classify_q4_doc_current_report_and_precedence() -> None:
    from earnings_watch.ir_harvest import _classify_q4_doc

    # Without allow_current_report=True, Q4 financial reports are never preempted.
    assert (
        _classify_q4_doc(
            "Share Buyback Programme Update", "", "https://ir.example.com/news/buyback.pdf"
        )
        is None
    )

    # Material corporate announcements classify as current_report when enabled.
    assert (
        _classify_q4_doc(
            "Share Buyback Programme Update",
            "",
            "https://ir.example.com/news/buyback.pdf",
            allow_current_report=True,
        )
        == "current_report"
    )
    assert (
        _classify_q4_doc(
            "Interim Dividend Declaration",
            "",
            "https://ir.example.com/news/dividend.pdf",
            allow_current_report=True,
        )
        == "current_report"
    )
    assert (
        _classify_q4_doc(
            "Q4 Trading Update",
            "",
            "https://ir.example.com/news/trading-update.pdf",
            allow_current_report=True,
        )
        == "current_report"
    )
    assert (
        _classify_q4_doc(
            "EUR 500m Bond Issuance",
            "",
            "https://ir.example.com/news/bond-issuance.pdf",
            allow_current_report=True,
        )
        == "current_report"
    )
    assert (
        _classify_q4_doc(
            "Acquisition of Beta Technologies",
            "",
            "https://ir.example.com/news/acquisition.pdf",
            allow_current_report=True,
        )
        == "current_report"
    )
    assert (
        _classify_q4_doc(
            "Regulatory Announcement (RNS) - Directorate Change",
            "",
            "https://ir.example.com/news/rns-123.pdf",
            allow_current_report=True,
        )
        == "current_report"
    )

    # Regression (P1): ordinary English words containing 'rns' or non-corporate phrases must NOT match.
    for false_positive in (
        "Shareholder Returns Overview",
        "Company Earns Sustainability Award",
        "Governance Concerns FAQ",
        "Waste Disposal Policy",
        "Talent Acquisition Careers",
        "Dividend Calculator Tool",
        "Community CSR Sustainability Blog",
    ):
        assert (
            _classify_q4_doc(
                false_positive,
                "",
                "https://ir.example.com/page",
                allow_current_report=True,
            )
            is None
        ), f"false positive for: {false_positive}"

    # Existing categories retain precedence.
    assert (
        _classify_q4_doc(
            "Q3 2026 Financial Results and Dividend Update",
            "",
            "https://ir.example.com/results/q3.pdf",
            allow_current_report=True,
        )
        == "results_release"
    )
    assert (
        _classify_q4_doc(
            "Annual Report 2026 and Dividend Policy",
            "",
            "https://ir.example.com/reports/ar-2026.pdf",
            allow_current_report=True,
        )
        == "annual_report"
    )
    assert (
        _classify_q4_doc(
            "Acquisition Strategy Presentation",
            "",
            "https://ir.example.com/decks/acq-slides.pdf",
            allow_current_report=True,
        )
        == "presentation"
    )
    assert (
        _classify_q4_doc(
            "Merger Call Transcript",
            "",
            "https://ir.example.com/transcripts/merger.pdf",
            allow_current_report=True,
        )
        == "transcript"
    )


@pytest.mark.asyncio
async def test_ir_announcements_current_report_llm_deterministic_and_e2e_news(
    tmp_path: Path,
) -> None:
    from filings_library.adapters.earnings_watch import EarningsWatchAdapter
    from filings_library.cas import ContentAddressedStore
    from filings_library.models import (
        CompanyTarget,
        DocumentRecord,
        FormFamily,
        VerifiedDocumentHint,
    )
    from filings_library.store import FilingsStore

    from earnings_watch.connections import create_app

    src = Source(
        key="example-corp",
        issuer="Example Corp",
        ticker="EXM",
        name="Example Corp",
        exchange="XNYS",
        calendar_url="https://investors.example.com/calendar",
        results_url="https://investors.example.com/results",
        announcements_url="https://investors.example.com/announcements",
        fetch=FetchStrategy.PLAIN,
        period_scheme=PeriodScheme.CALENDAR_Q,
        fy_end_month=12,
    )

    # 1. LLM delta classification accepts current_report and instructs on announcements.
    ann_html = """
    <html><body><main>
      <ul>
        <li>2026-11-20 <a href="https://investors.example.com/files/2026-11-20-buyback.pdf">Share Buyback Announcement</a></li>
        <li>2026-11-18 <a href="https://investors.example.com/files/2026-11-18-dividend.pdf">Special Dividend Notice</a></li>
        <li>2026-11-15 <a href="https://investors.example.com/files/2026-11-15-q3-results.pdf">Q3 2026 Financial Results</a></li>
        <li>2026-11-10 <a href="https://investors.example.com/blog/earth-day">CSR Earth Day Blog</a></li>
      </ul>
    </main></body></html>
    """
    manifest = extract_link_manifest(src.announcements_url or "", ann_html)
    runner = _StubRunner(
        {
            "items": [
                {
                    "url": "https://investors.example.com/files/2026-11-20-buyback.pdf",
                    "category": "current_report",
                    "title": "Share Buyback Announcement",
                    "published_date": "2026-11-20",
                    "period": None,
                    "evidence": "Share Buyback Announcement",
                },
                {
                    "url": "https://investors.example.com/files/2026-11-15-q3-results.pdf",
                    "category": "results_release",
                    "title": "Q3 2026 Financial Results",
                    "published_date": "2026-11-15",
                    "period": "2026Q3",
                    "evidence": "Q3 2026 Financial Results",
                },
            ]
        }
    )
    verified, calls = await classify_ir_delta(src, src.announcements_url or "", manifest, runner)
    assert calls == 1
    assert "current_report" in runner.calls[0].system
    assert {v["url"]: v["category"] for v in verified} == {
        "https://investors.example.com/files/2026-11-20-buyback.pdf": "current_report",
        "https://investors.example.com/files/2026-11-15-q3-results.pdf": "results_release",
    }

    # 2. Deterministic harvest_ir_assets on announcements_url picks up current_report without LLM.
    earnings_dir = tmp_path / "earnings"
    filings_dir = tmp_path / "filings"
    settings = Settings(
        data_dir=earnings_dir,
        filings_data_dir=filings_dir,
        directory_required=False,
    )
    initialize(settings.db)
    cat = Catalogue(settings.db)
    cat.put_source(src)
    add_person(settings.db, "alice")
    PersonalStore(settings.db, "alice").watch("EXM", "XNYS", origin="manual")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/announcements":
            return httpx.Response(200, text=ann_html, headers={"content-type": "text/html"})
        return httpx.Response(404)

    transport = Transport(
        hosts={"investors.example.com"},
        mock=httpx.MockTransport(handler),
        resolver=lambda _h, _p, **_kw: [(2, 1, 6, "", ("93.184.216.34", 443))],
        pace=0.0,
    )
    found, det_calls = await harvest_ir_assets(
        cat, src, transport, runner=None, today=date(2026, 11, 29)
    )
    assert det_calls == 0
    found_by_url = {a["url"]: a for a in found}
    assert (
        found_by_url["https://investors.example.com/files/2026-11-20-buyback.pdf"]["category"]
        == "current_report"
    )
    assert (
        found_by_url["https://investors.example.com/files/2026-11-18-dividend.pdf"]["category"]
        == "current_report"
    )
    assert "https://investors.example.com/blog/earth-day" not in found_by_url

    # 3. End-to-end: /internal/library-targets?schema=2 -> EarningsWatchAdapter -> FilingsStore -> /api/companies/{source_key}/news
    payload_v2 = await _library_targets_payload(settings, directory=None, schema_version=2)
    comp_dict = payload_v2["companies"][0]
    ir_hints = [VerifiedDocumentHint.model_validate(a) for a in comp_dict["ir_assets"]]
    target = CompanyTarget(
        source_key=comp_dict["source_key"],
        ticker=comp_dict["ticker"],
        exchange=comp_dict["exchange"],
        name=comp_dict["name"],
        ir_assets=ir_hints,
    )
    adapter = EarningsWatchAdapter(resolver=lambda _host, _port: ["93.184.216.34"])
    candidates = await adapter.discover(target, today=date(2026, 11, 29))
    assert len(candidates) == 3
    assert sum(1 for c in candidates if c.form_family == FormFamily.CURRENT_REPORT) == 2
    assert sum(1 for c in candidates if c.form_family == FormFamily.RESULTS_RELEASE) == 1

    filings_dir.mkdir(parents=True, exist_ok=True)
    fstore = FilingsStore(filings_dir / "filings.sqlite3")
    cas = ContentAddressedStore(filings_dir)
    fstore.upsert_company(target)
    pdf_bytes = b"%PDF-1.4 buyback announcement"
    sha = cas.put_bytes(pdf_bytes)
    for idx, cand in enumerate(candidates, start=1):
        fstore.upsert_document(
            DocumentRecord(
                document_id=f"doc-ir-cr-{idx}",
                source_key=cand.source_key,
                adapter=cand.adapter,
                external_id=cand.external_id,
                form_type=cand.form_type,
                form_family=cand.form_family,
                title=cand.title,
                filing_date=cand.filing_date,
                period_end=cand.period_end,
                source_url=cand.source_url,
                source_sha256=sha,
                source_bytes=len(pdf_bytes),
                source_mime="application/pdf",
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
        news_resp = await client.get("/api/companies/example-corp/news")
        assert news_resp.status_code == 200
        items = news_resp.json()["items"]
        assert len(items) == 2
        assert {it["title"] for it in items} == {
            "Share Buyback Announcement",
            "Special Dividend Notice",
        }


def test_manifest_propagates_icon_only_card_links_to_enclosing_article_heading() -> None:
    """Icon-only <a> inside a short metadata <div> should inherit sibling <h2> from the card."""
    html = """
    <html><body><main>
      <article app-report-card="" class="report-card">
        <div class="card-body">
          <div class="flex items-center justify-between">
            <span class="card-body-date">Q3| 04/11/2026</span>
            <a href="https://bank.example.com/-/media/Files/Press-Releases/EXB-9M26-Results-Press-Release-E_vF.pdf"
               aria-label="EXB-9M26-Results-Press-Release-E_vF" target="_blank">
              <span class="icon-box"><svg><path d="M0 0"/></svg></span>
            </a>
          </div>
          <h2 class="card-header">3Q26 Results Press Release</h2>
        </div>
      </article>
    </main></body></html>
    """
    manifest = extract_link_manifest(
        "https://bank.example.com/en/group/investor-relations/financial-statements-annual-interim/results-announcements",
        html,
    )
    assert len(manifest) == 1
    assert manifest[0].text == "EXB-9M26-Results-Press-Release-E_vF"
    assert "3Q26 Results Press Release" in manifest[0].context
    assert "Q3| 04/11/2026" in manifest[0].context


@pytest.mark.asyncio
async def test_deterministic_pdf_xlsx_harvest_self_heals_poisoned_seen_urls_and_preserves_row_isolation(
    tmp_path: Path,
) -> None:
    """Deterministic doc harvest recovers poisoned ir_seen_urls without misclassifying sibling table links."""
    db_path = tmp_path / "earnings.db"
    initialize(db_path)
    cat = Catalogue(db_path)
    src = Source(
        key="example-bank",
        issuer="Example Bank",
        ticker="EXB",
        name="Example Bank",
        calendar_url="https://bank.example.com/en/group/investor-relations/financial-calendar",
        results_url="https://bank.example.com/en/group/investor-relations/financial-statements-annual-interim/results-announcements",
        presentations_url="https://bank.example.com/en/group/investor-relations/financial-statements-annual-interim/presentations",
        transcripts_url="https://bank.example.com/en/group/investor-relations/financial-statements-annual-interim/audio-video-files",
        archive_url="https://bank.example.com/en/group/investor-relations/financial-statements-annual-interim",
        fetch=FetchStrategy.PLAIN,
        period_scheme=PeriodScheme.CALENDAR_Q,
        fy_end_month=12,
    )
    cat.put_source(src)

    # Simulate previously poisoned ir_seen_urls where all PDFs and an MP3 were marked seen with 0 ir_assets.
    poisoned_pr = "https://bank.example.com/-/media/Files/Press-Releases/EXB-9M26-Results-Press-Release-E_vF.pdf"
    poisoned_pres = (
        "https://bank.example.com/-/media/Files/Presentations/EXB-3Q26-Results-Presentation-vF.pdf"
    )
    poisoned_mp3 = "https://bank.example.com/-/media/Files/Conference-Calls/exb261104.mp3"
    cat.set_state(
        "fetch_state",
        src.key,
        {"ir_seen_urls": [poisoned_pr, poisoned_pres, poisoned_mp3]},
    )

    pages: dict[str, str] = {
        src.results_url: f"""
        <main>
          <article class="report-card">
            <div class="card-body">
              <div class="flex">
                <span>Q3| 04/11/2026</span>
                <a href="{poisoned_pr}" aria-label="EXB-9M26-Results-Press-Release-E_vF"><svg/></a>
              </div>
              <h2>3Q26 Results Press Release</h2>
            </div>
          </article>
          <table>
            <tr>
              <td><a href="https://bank.example.com/docs/Q326-Results-Announcement.pdf">Bank Results Announcement (PDF)</a></td>
              <td><a href="https://bank.example.com/docs/Q326-Tables.xlsx">Financial Tables (XLS)</a></td>
              <td><a href="https://bank.example.com/docs/Q326-Generic.pdf">PDF</a></td>
              <td><a href="https://bank.example.com/docs/Q326-Remarks.pdf">Prepared remarks by CEO</a></td>
            </tr>
          </table>
        </main>
        """,
        src.presentations_url: f"""
        <main>
          <article class="report-card">
            <div class="card-body">
              <div class="flex">
                <span>Q3| 04/11/2026</span>
                <a href="{poisoned_pres}" aria-label="EXB-3Q26-Results-Presentation-vF"><svg/></a>
              </div>
              <h2>3Q26 Results Presentation</h2>
            </div>
          </article>
        </main>
        """,
        src.transcripts_url: f"""
        <main>
          <article class="report-card">
            <div class="card-body">
              <div class="flex">
                <span>Q3| 04/11/2026</span>
                <a href="{poisoned_mp3}" aria-label="exb261104"><svg/></a>
              </div>
              <h2>3Q26 Conference Call</h2>
            </div>
          </article>
        </main>
        """,
        src.archive_url: """
        <main>
          <nav>
            <a href="https://bank.example.com/en/group/investor-relations/financial-statements-annual-interim/financial-statements">Financial Statements</a>
            <a href="https://bank.example.com/en/group/investor-relations/financial-statements-annual-interim/financial-tables">Financial Tables</a>
          </nav>
        </main>
        """,
        "https://bank.example.com/en/group/investor-relations/financial-statements-annual-interim/financial-statements": """
        <main>
          <article class="report-card">
            <div class="card-body">
              <div class="flex">
                <span>Q3| 30/09/2026</span>
                <a href="https://bank.example.com/-/media/Files/Financial-Statements-30-09-2026-EN.pdf" aria-label="Financial-Statements-30-09-2026-EN"><svg/></a>
              </div>
              <h2>Interim Financial Statements 30/09/2026</h2>
            </div>
          </article>
        </main>
        """,
        "https://bank.example.com/en/group/investor-relations/financial-statements-annual-interim/financial-tables": """
        <main>
          <article class="report-card">
            <div class="card-body">
              <div class="flex">
                <span>Q3| 04/11/2026</span>
                <a href="https://bank.example.com/-/media/Files/EXB-Quarterly-PL-and-BS-data-3Q26.xlsx" aria-label="EXB-Quarterly-PL-and-BS-data-3Q26"><svg/></a>
              </div>
              <h2>Financial Tables 3Q26</h2>
            </div>
          </article>
        </main>
        """,
        src.calendar_url: "<main><p>Calendar</p></main>",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = pages.get(str(request.url))
        if body is None:
            return httpx.Response(404, text="not found")
        return httpx.Response(200, text=body, headers={"content-type": "text/html; charset=utf-8"})

    transport = Transport(
        {"bank.example.com"},
        mock=httpx.MockTransport(handler),
        resolver=lambda host, port, type=None: [(2, 1, 6, "", ("93.184.216.34", 443))],
        pace=0,
    )
    found, _ = await harvest_ir_assets(cat, src, transport, runner=None, today=date(2026, 11, 30))
    by_url = {a["url"]: a for a in found}

    # Previously poisoned URLs self-heal via deterministic pass.
    assert by_url[poisoned_pr]["category"] == "results_release"
    assert by_url[poisoned_pr]["period"] == "2026Q3"
    assert by_url[poisoned_pres]["category"] == "presentation"
    assert by_url[poisoned_pres]["period"] == "2026Q3"
    assert by_url[poisoned_mp3]["category"] == "audio_replay"
    assert by_url[poisoned_mp3]["published_date"] == "2026-11-04"

    # Sibling table-row isolation: Results Announcement != databook, generic "PDF" != prepared_remarks.
    assert (
        by_url["https://bank.example.com/docs/Q326-Results-Announcement.pdf"]["category"]
        == "results_release"
    )
    assert by_url["https://bank.example.com/docs/Q326-Tables.xlsx"]["category"] == "databook"
    assert (
        by_url["https://bank.example.com/docs/Q326-Remarks.pdf"]["category"] == "prepared_remarks"
    )
    assert "https://bank.example.com/docs/Q326-Generic.pdf" not in by_url

    # 1-hop IR sub-hub discovery from archive_url harvests financial-statements and financial-tables.
    fs_url = "https://bank.example.com/-/media/Files/Financial-Statements-30-09-2026-EN.pdf"
    tbl_url = "https://bank.example.com/-/media/Files/EXB-Quarterly-PL-and-BS-data-3Q26.xlsx"
    assert by_url[fs_url]["category"] == "financial_statements"
    assert by_url[fs_url]["published_date"] == "2026-09-30"
    assert by_url[tbl_url]["category"] == "databook"
    assert by_url[tbl_url]["period"] == "2026Q3"


@pytest.mark.asyncio
async def test_llm_empty_chunk_does_not_poison_doc_urls_on_dedicated_hub(tmp_path: Path) -> None:
    """When LLM returns [] for a results_url chunk containing PDFs, nav links are seen but PDFs are not poisoned."""
    db_path = tmp_path / "earnings.db"
    initialize(db_path)
    cat = Catalogue(db_path)
    src = Source(
        key="poison-guard",
        issuer="Poison Guard",
        ticker="PGD",
        name="Poison Guard",
        calendar_url="https://ir.example.com/calendar",
        results_url="https://ir.example.com/results",
        fetch=FetchStrategy.PLAIN,
        period_scheme=PeriodScheme.CALENDAR_Q,
        fy_end_month=12,
    )
    cat.put_source(src)

    opaque_pdf = "https://ir.example.com/files/doc-999123.pdf"
    nav_link = "https://ir.example.com/about-us"
    html_body = f"""
    <main>
      <a href="{nav_link}">About Us</a>
      <a href="{opaque_pdf}">Download Q3 Document</a>
    </main>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == src.results_url:
            return httpx.Response(200, text=html_body, headers={"content-type": "text/html"})
        return httpx.Response(200, text="<main/>", headers={"content-type": "text/html"})

    transport = Transport(
        {"ir.example.com"},
        mock=httpx.MockTransport(handler),
        resolver=lambda host, port, type=None: [(2, 1, 6, "", ("93.184.216.34", 443))],
        pace=0,
    )
    empty_runner = _StubRunner({"items": []})
    await harvest_ir_assets(cat, src, transport, runner=empty_runner, today=date(2026, 11, 30))

    seen = set(cat.state("fetch_state", src.key).get("ir_seen_urls") or [])
    assert nav_link in seen
    assert opaque_pdf not in seen


@pytest.mark.asyncio
async def test_harvest_current_prudential_disclosures_from_official_results(tmp_path: Path) -> None:
    db = tmp_path / "earnings.db"
    initialize(db)
    cat = Catalogue(db)
    src = _source()
    cat.put_source(src)
    visits: list[str] = []
    hub = "/investor/Regulatory-Reporting/"
    reports = {
        "Pillar-3-Report-3Q26.pdf": "Example Corp Pillar 3 Report Q3 2026",
        "Pillar3_30092026.pdf": "PDF",
        "20261105-quarterly-pillar-3-disclosures-30-september-2026.xlsx": "Quarterly disclosures",
    }

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        visits.append(path)
        if path == "/results":
            body = f'<nav><a href="https://other.example.org/regulatory-reporting">External</a><a href="{hub}">Regulatory reporting</a></nav>'
        elif path == hub:
            rows = reports | {
                "Subsidiary-Pillar-3-Report-3Q26.pdf": "PDF",
                "Pillar-3-Report-2Q26.pdf": "Example Corp USA Pillar 3 Report Q2 2026",
                "Pillar3_30092025.pdf": "Older",
                "Pillar3_31122026.pdf": "Future",
                "Pillar3_31092026.pdf": "Invalid",
                "Pillar3_30062026.pdf": "Pillar 3 Report Q1 2026",
                "https://other.example.org/Pillar3_31032026.pdf": "External",
            }
            body = "".join(f'<p><a href="{url}">{label}</a></p>' for url, label in rows.items())
        else:
            body = ""
        return httpx.Response(
            200, text=f"<html><body>{body}</body></html>", headers={"content-type": "text/html"}
        )

    transport = Transport(
        hosts={"investors.example.com"},
        mock=httpx.MockTransport(respond),
        resolver=lambda _h, _p, **_kw: [(2, 1, 6, "", ("93.184.216.34", 443))],
        pace=0.0,
    )
    found, calls = await harvest_ir_assets(
        cat, src, transport, today=date(2026, 11, 30), event_id="other-event"
    )
    assert calls == 0
    assert {a["url"].split("/")[-1] for a in found} == set(reports)
    assert visits.count(hub) == 1
    for asset in cat.ir_assets(src.key):
        assert asset["category"] == "current_report"
        assert asset["period"] == "2026-09-30"
        assert asset["event_id"] is None
        assert "Pillar 3" in asset["title"]
        assert asset["evidence_url"].endswith(hub)
    assert await harvest_ir_assets(cat, src, transport, today=date(2026, 11, 30)) == ([], 0)
