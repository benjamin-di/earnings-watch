"""Fail-first regression tests for Wave 1 (Slices 1 + 2) IR audit fixes."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest

from conftest import event, source
from earnings_watch.engine import cadence, coverage, reconcile, timing, verify
from earnings_watch.ir_harvest import (
    classify_ir_delta,
    discover_q4_ir_assets,
    harvest_ir_assets,
    is_direct_media_url,
)
from earnings_watch.llm.runner import AgentResult, AgentTask
from earnings_watch.model.events import (
    Event,
    EventStatus,
    EventType,
    ExtractClaim,
    TimingEvidence,
    TimingKind,
)
from earnings_watch.model.sources import (
    FetchStrategy,
    PeriodScheme,
    Source,
    canonical_period,
    same_day_dedupe_key,
)
from earnings_watch.providers import generic_ir, hkexnews, q4_ir
from earnings_watch.store.database import Catalogue, initialize
from earnings_watch.transport import Transport


def _resolver(*_a, **_kw):
    return [(2, 1, 6, "", ("93.184.216.34", 443))]


class _StubRunner:
    def __init__(self, responses: list[dict[str, object] | None]) -> None:
        self._responses = list(responses)
        self.calls: list[AgentTask] = []

    async def run(self, task: AgentTask, *, research_config: Path | None = None) -> AgentResult:
        del research_config
        self.calls.append(task)
        payload = self._responses.pop(0) if self._responses else None
        if payload is None:
            return AgentResult(parsed=None, backend="stub")
        return AgentResult(parsed=task.schema.model_validate(payload), backend="stub")


# --- 1. HKEX lookback window ---


@pytest.mark.asyncio
async def test_hkex_lookback_days_captures_prior_year_march_annual_results() -> None:
    assert hkexnews._HKEX_LOOKBACK_DAYS >= 420
    captured_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "result": json.dumps(
                    [
                        {
                            "LONG_TEXT": "[Final Results] Annual Results 2025",
                            "TITLE": "Annual Results 2025",
                            "DATE_TIME": "23/03/2026 18:00",
                            "FILE_LINK": "",
                        }
                    ]
                )
            },
        )

    src = Source(
        key="hk-bio",
        issuer="HK Bio Synthetic",
        ticker="02359",
        name="HK Bio Synthetic",
        exchange="XHKG",
        hkex_stock_id="99999",
        calendar_url="https://ir.hkbio.example/calendar",
        fetch=FetchStrategy.PLAIN,
        period_scheme=PeriodScheme.CALENDAR_Q,
        fy_end_month=12,
    )
    transport = Transport(
        hosts={"www1.hkexnews.hk"},
        mock=httpx.MockTransport(handler),
        resolver=_resolver,
        pace=0.0,
    )
    _, historical = await hkexnews.discover_hkex(transport, src, today=date(2026, 11, 28))
    assert date(2026, 3, 23) in historical
    assert captured_urls and "fromDate=20251004" in captured_urls[0]


# --- 2. Cadence FY/Q4 anchor wider tolerance ---


def test_cadence_anchors_audited_fy_results_with_wider_tolerance() -> None:
    src = source("hk-bio", "HKBIO")
    today = date(2026, 11, 28)
    past_q3 = event(
        "hk-bio",
        "HKBIO",
        period="2026Q3",
        id="earnings:hk-bio:2026Q3",
        date=date(2026, 10, 26),
        status=EventStatus.PAST,
    )
    projected = cadence.project_expected_earnings(
        src,
        [past_q3],
        today=today,
        historical_dates=[date(2026, 3, 23)],
    )
    assert projected is not None
    assert projected.period == "2026Q4"
    assert projected.date == date(2027, 3, 22)


def test_cadence_keeps_45d_tolerance_for_non_annual_quarters() -> None:
    # For Q1/Q2/Q3, a date 60 days off +365d should NOT anchor
    anchor = cadence._prior_year_anchor(
        [date(2026, 3, 23)],
        date(2027, 1, 25),
        today=date(2026, 11, 28),
    )
    assert anchor is None


# --- 3. Generic IR ICS link limit and year prioritization ---


def test_same_host_ics_urls_raises_limit_and_prioritizes_future_and_current_years() -> None:
    assert generic_ir._MAX_ICS_LINKS == 20
    links = [
        {"url": f"https://ir.bank.example/cal/event-2026-{i:02d}.ics", "title": f"2026 Event {i}"}
        for i in range(1, 22)
    ] + [
        {"url": "https://ir.bank.example/cal/q4-2027.ics", "title": "2027 Annual Results"},
        {"url": "https://ir.bank.example/cal/q1-2027.ics", "title": "2027 Q1 Results"},
    ]
    selected = generic_ir._same_host_ics_urls(
        "https://ir.bank.example/calendar",
        links,
        today=date(2026, 11, 28),
    )
    assert len(selected) == 20
    assert selected[0] == "https://ir.bank.example/cal/q4-2027.ics"
    assert selected[1] == "https://ir.bank.example/cal/q1-2027.ics"


# --- 4a. Fixed Income vs Analyst call separation ---


def test_fixed_income_call_does_not_collide_with_primary_analyst_call() -> None:
    src = source("euro-bank", "EUBK")
    today = date(2026, 11, 28)
    page = (
        "January 28, 2027 | Investor and Analyst Conference Call on Q4 2026 results at 11:00 CET.\n"
        "January 29, 2027 | Fixed Income Investor Conference Call on Q4 2026 results at 15:00 CET."
    )
    claims = [
        ExtractClaim(
            type=EventType.EARNINGS_CALL,
            period="Q4 2026",
            date=date(2027, 1, 28),
            release_time="11:00",
            release_tz="Europe/Berlin",
            evidence="January 28, 2027 | Investor and Analyst Conference Call on Q4 2026 results at 11:00 CET.",
        ),
        ExtractClaim(
            type=EventType.EARNINGS_CALL,
            period="Q4 2026",
            date=date(2027, 1, 29),
            release_time="15:00",
            release_tz="Europe/Berlin",
            evidence="January 29, 2027 | Fixed Income Investor Conference Call on Q4 2026 results at 15:00 CET.",
        ),
    ]
    res = verify.verify_claims(claims, src, page, today=today)
    assert not res.rejected
    by_id = {ev.id: ev for ev in res.events}
    assert "earnings-call:euro-bank:2026Q4" in by_id
    assert "earnings-call:euro-bank:2026Q4-fixed-income" in by_id
    assert by_id["earnings-call:euro-bank:2026Q4"].date == date(2027, 1, 28)
    assert by_id["earnings-call:euro-bank:2026Q4-fixed-income"].date == date(2027, 1, 29)
    assert by_id["earnings-call:euro-bank:2026Q4"].timing_issue is None

    # Fixed income calls must not synthesize bogus earnings events via results_from_calls
    derived = reconcile.results_from_calls(res.events, [], today=today)
    assert [ev.id for ev in derived] == ["earnings:euro-bank:2026Q4"]


# --- 4b. TZ alias canonicalization & dispute dedupe ---


def test_tz_aliases_canonicalize_and_identical_utc_instants_dedupe_in_disputes() -> None:
    day = date(2026, 11, 5)
    ev_edt = Event(
        id="earnings-call:alpha:2026Q3",
        issuer_key="alpha",
        ticker="ALPHA",
        type=EventType.EARNINGS_CALL,
        period="2026Q3",
        date=day,
        release_time="17:00",
        release_tz="EST",
        status=EventStatus.IR_CONFIRMED,
        source_url="https://ir.alpha.example/calendar",
        evidence="Q3 2026 call at 17:00 EST",
        first_seen=date(2026, 10, 1),
        last_verified=date(2026, 10, 1),
    )
    assert ev_edt.release_tz == "America/New_York"

    ev_cet = ev_edt.model_copy(update={"release_tz": "CET"})
    assert Event.model_validate(ev_cet.model_dump()).release_tz == "Europe/Berlin"

    west = TimingEvidence(
        kind=TimingKind.INVESTOR_CALL,
        source_url="https://ir.alpha.example/press-release",
        evidence="Q3 2026 call at 14:00 PT on 5 November 2026.",
        verified_on=date(2026, 10, 1),
        release_time="14:00",
        release_tz="PST",
    )
    east = TimingEvidence(
        kind=TimingKind.INVESTOR_CALL,
        source_url="https://ir.alpha.example/events",
        evidence="Q3 2026 call at 17:00 ET on Nov 5, 2026",
        verified_on=date(2026, 10, 2),
        release_time="17:00",
        release_tz="EST",
    )
    assert west.release_tz == "America/Los_Angeles"
    assert east.release_tz == "America/New_York"
    merged_disputes = timing.merge_timing_disputes(day, [west], [east])
    assert len(merged_disputes) == 1


# --- 4c. Freeze past events & clear unconfirmed timing_issue on verified release ---


def test_past_events_freeze_against_non_substantive_churn_and_clear_unconfirmed_issue(
    tmp_path: Path,
) -> None:
    today = date(2026, 11, 28)
    past_day = date(2026, 10, 29)
    now = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)

    old_past = event(
        "alpha",
        "ALPHA",
        period="2026Q3",
        id="earnings:alpha:2026Q3",
        date=past_day,
        status=EventStatus.PAST,
        release_time="17:00",
        release_tz="America/New_York",
        source_url="https://ir.alpha.example/calendar",
        evidence="Q3 2026 results published on 29 October 2026 at 17:00 EDT.",
        first_seen=date(2026, 10, 1),
        last_verified=date(2026, 10, 29),
    )
    # Non-substantive re-observation with different wording, URL, and equivalent TZ
    noisy_incoming = old_past.model_copy(
        update={
            "release_time": "14:00",
            "release_tz": "America/Los_Angeles",
            "source_url": "https://ir.alpha.example/archive",
            "evidence": "Third quarter 2026 results released Oct 29, 2026 at 2:00 PM PDT",
            "last_verified": today,
        }
    )
    merged = timing.merge_observation(old_past, noisy_incoming)
    assert merged.evidence == old_past.evidence
    assert merged.source_url == old_past.source_url
    assert merged.release_tz == old_past.release_tz

    db = tmp_path / "earnings.db"
    initialize(db)
    cat = Catalogue(db)
    cat.put_source(source("alpha", "ALPHA"))
    cat.commit_issuer("alpha", [old_past], run_id="r1", authoritative=True, today=today)
    reconciled, diff = reconcile.reconcile(
        [old_past],
        [noisy_incoming],
        authoritative_sources={"alpha"},
        active_source_keys={"alpha"},
        always_source_keys=set(),
        removal_overrides=set(),
        seed_mode=False,
        now=now,
    )
    assert not diff.has_signal
    assert reconciled[0].history == old_past.history
    cat.commit_issuer("alpha", reconciled, run_id="r2", authoritative=True, today=today)
    rows = cat.events()
    assert rows[0]["revision"] == 1

    # Past event with stale "Publication date unconfirmed..." clears when verified release arrives
    unconfirmed_past = old_past.model_copy(
        update={
            "release_time": None,
            "release_tz": None,
            "timing": None,
            "timing_issue": timing.CALL_ONLY_RESULTS,
            "evidence": "Q3 2026 investor call on 29 October 2026",
        }
    )
    verified_release = old_past.model_copy(
        update={
            "source_url": "https://www.sec.gov/Archives/edgar/data/1/8k.htm",
            "evidence": "Form 8-K: Q3 2026 financial results released on 29 October 2026.",
            "timing_issue": None,
            "last_verified": today,
        }
    )
    cleared = timing.merge_observation(unconfirmed_past, verified_release)
    assert cleared.timing_issue is None


# --- 4d. Dividend & CMD/Conference dedupe ---


def test_same_day_dividend_and_cmd_conference_dedupe() -> None:
    day = date(2026, 8, 20)
    k_generic = same_day_dedupe_key(EventType.DIVIDEND, "2026-interim-dividend", day)
    k_ex = same_day_dedupe_key(EventType.DIVIDEND, "2026-interim-ex-dividend", day)
    k_record = same_day_dedupe_key(EventType.DIVIDEND, "2026-interim-record-dividend", day)
    assert k_generic == k_ex
    assert k_ex != k_record

    k_cmd = same_day_dedupe_key(EventType.CMD, "2026", date(2026, 10, 15))
    k_conf = same_day_dedupe_key(EventType.CONFERENCE, "2026-10-15-conference", date(2026, 10, 15))
    assert k_cmd == k_conf

    cmd_ev = event(
        "alpha",
        "ALPHA",
        type=EventType.CMD,
        period="2026",
        id="cmd:alpha:2026",
        date=date(2026, 10, 15),
        status=EventStatus.IR_CONFIRMED,
    )
    conf_ev = event(
        "alpha",
        "ALPHA",
        type=EventType.CONFERENCE,
        period="2026-10-15-conference",
        id="conference:alpha:2026-10-15-conference",
        date=date(2026, 10, 15),
        status=EventStatus.IR_CONFIRMED,
    )
    final, _ = reconcile.reconcile(
        [],
        [conf_ev, cmd_ev],
        authoritative_sources={"alpha"},
        active_source_keys={"alpha"},
        always_source_keys=set(),
        removal_overrides=set(),
        seed_mode=True,
        now=datetime(2026, 9, 1, tzinfo=timezone.utc),
    )
    assert [ev.id for ev in final] == ["cmd:alpha:2026"]

    # Ordinal interim quarterly dividends must not collide on 2026-interim-dividend
    src = source("alpha", "ALPHA")
    p1 = canonical_period("First interim dividend 2026", src, EventType.DIVIDEND, date(2026, 5, 1))
    p2 = canonical_period("Second interim dividend 2026", src, EventType.DIVIDEND, date(2026, 8, 1))
    assert p1 != p2
    assert p1 != "2026-dividend" and p2 != "2026-dividend"


# --- 5a. ir_seen_urls masking & chunking ---


@pytest.mark.asyncio
async def test_harvest_ir_does_not_mask_seen_urls_on_no_runner_or_failed_classification(
    tmp_path: Path,
) -> None:
    db = tmp_path / "earnings.db"
    initialize(db)
    cat = Catalogue(db)
    src = Source(
        key="example-corp",
        issuer="Example Corp",
        ticker="EXM",
        name="Example Corp",
        exchange="XNYS",
        calendar_url="https://investors.example.com/calendar",
        presentations_url="https://investors.example.com/presentations",
        fetch=FetchStrategy.PLAIN,
        period_scheme=PeriodScheme.CALENDAR_Q,
        fy_end_month=12,
    )
    cat.put_source(src)
    html = '<html><body><main><div>Q3 2026 Deck <a href="https://cdn.example.net/q3.pdf">PDF</a></div></main></body></html>'
    transport = Transport(
        hosts={"investors.example.com"},
        mock=httpx.MockTransport(
            lambda _req: httpx.Response(200, text=html, headers={"content-type": "text/html"})
        ),
        resolver=_resolver,
        pace=0.0,
    )

    # 1) runner=None must NOT mark URLs as seen
    await harvest_ir_assets(cat, src, transport, runner=None)
    assert cat.state("fetch_state", src.key).get("ir_seen_urls") in (None, [])

    # 2) runner returning parsed=None must NOT mark URLs as seen
    failing_runner = _StubRunner([None])
    await harvest_ir_assets(cat, src, transport, runner=failing_runner)
    assert cat.state("fetch_state", src.key).get("ir_seen_urls") in (None, [])

    # 3) subsequent successful run sees the URL and classifies it
    ok_runner = _StubRunner(
        [
            {
                "items": [
                    {
                        "url": "https://cdn.example.net/q3.pdf",
                        "category": "presentation",
                        "title": "Q3 2026 Deck",
                        "published_date": "2026-11-05",
                        "period": "2026Q3",
                        "evidence": "Q3 2026 Deck",
                    }
                ]
            }
        ]
    )
    found, calls = await harvest_ir_assets(cat, src, transport, runner=ok_runner)
    assert len(found) == 1
    assert calls == 1
    assert "https://cdn.example.net/q3.pdf" in cat.state("fetch_state", src.key)["ir_seen_urls"]


@pytest.mark.asyncio
async def test_classify_ir_delta_chunks_manifests_over_100_links() -> None:
    from earnings_watch.ir_harvest import LinkManifestEntry

    src = source("alpha", "ALPHA")
    manifest = tuple(
        LinkManifestEntry(
            url=f"https://cdn.example.net/doc-{i}.pdf",
            text=f"Doc {i}",
            context=f"Q3 2026 Doc {i}",
        )
        for i in range(135)
    )
    runner = _StubRunner(
        [
            {
                "items": [
                    {
                        "url": "https://cdn.example.net/doc-0.pdf",
                        "category": "presentation",
                        "title": "Doc 0",
                        "evidence": "Q3 2026 Doc 0",
                    }
                ]
            },
            {
                "items": [
                    {
                        "url": "https://cdn.example.net/doc-134.pdf",
                        "category": "presentation",
                        "title": "Doc 134",
                        "evidence": "Q3 2026 Doc 134",
                    }
                ]
            },
        ]
    )
    verified, calls = await classify_ir_delta(src, src.calendar_url, manifest, runner)
    assert calls == 2
    assert len(runner.calls) == 2
    chunk0 = json.loads(runner.calls[0].prompt)["links"]
    chunk1 = json.loads(runner.calls[1].prompt)["links"]
    assert len(chunk0) == 100
    assert len(chunk1) == 35
    assert {v["url"] for v in verified} == {
        "https://cdn.example.net/doc-0.pdf",
        "https://cdn.example.net/doc-134.pdf",
    }


# --- 5b. is_direct_media_url ---


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://cdn.example.net/q3.mp3", True),
        ("https://cdn.example.net/q3.m4a", True),
        ("https://cdn.example.net/q3.wav", True),
        ("https://cdn.example.net/q3.ogg", True),
        ("https://cdn.example.net/q3.opus", True),
        ("https://cdn.example.net/q3.mp4", True),
        ("https://cdn.example.net/stream/master.m3u8", False),
        ("https://www.youtube.com/watch?v=abc123", False),
        ("https://youtu.be/abc123", False),
        ("https://vimeo.com/123456", False),
        ("https://player.vimeo.com/video/123456", False),
    ],
)
def test_is_direct_media_url_excludes_html_video_hosts_and_hls(url: str, expected: bool) -> None:
    assert is_direct_media_url(url) is expected


# --- 5c. Q4 FinancialReport.svc & expanded attachments & is_q4_source ---


@pytest.mark.asyncio
async def test_q4_ir_assets_discovers_financial_reports_databooks_and_webcast_attachments() -> None:
    src = Source(
        key="q4-corp",
        issuer="Q4 Corp Synthetic",
        ticker="Q4C",
        name="Q4 Corp Synthetic",
        exchange="XNYS",
        calendar_url="https://ir.q4corp.example/calendar",
        ir_platform="q4",
        fetch=FetchStrategy.PLAIN,
        period_scheme=PeriodScheme.CALENDAR_Q,
        fy_end_month=12,
    )
    assert q4_ir.is_q4_source(src)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("GetFinancialReportList"):
            return httpx.Response(
                200,
                json={
                    "GetFinancialReportListResult": [
                        {
                            "ReportTitle": "Q3 2026 Financial Results",
                            "ReportSubType": "Third Quarter",
                            "ReportDate": "11/05/2026 08:00:00",
                            "Documents": [
                                {
                                    "DocumentTitle": "Q3 2026 Earnings Release",
                                    "DocumentCategory": "Earnings Release",
                                    "DocumentPath": "https://cdn.example.net/q3-release.pdf",
                                },
                                {
                                    "DocumentTitle": "Q3 2026 Financial Databook",
                                    "DocumentCategory": "Supplemental",
                                    "DocumentPath": "https://cdn.example.net/q3-databook.xlsx",
                                },
                                {
                                    "DocumentTitle": "2025 Annual Report",
                                    "DocumentCategory": "Annual Report",
                                    "DocumentPath": "https://cdn.example.net/ar-2025.pdf",
                                },
                            ],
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
                            "WebCastLink": "https://www.youtube.com/watch?v=q3replay",
                            "Attachments": [
                                {
                                    "Title": "Q3 Webcast Replay",
                                    "Type": "Webcast",
                                    "Url": "https://events.example.net/q3-webcast",
                                },
                                {
                                    "Title": "Q3 Results Release",
                                    "Type": "Press Release",
                                    "Url": "https://cdn.example.net/q3-pr.pdf",
                                },
                            ],
                        }
                    ]
                },
            )
        return httpx.Response(404)

    transport = Transport(
        hosts={"ir.q4corp.example"},
        mock=httpx.MockTransport(handler),
        resolver=_resolver,
        pace=0.0,
    )
    assets = await discover_q4_ir_assets(transport, src, today=date(2026, 11, 20))
    by_url = {a["url"]: a["category"] for a in assets}
    assert by_url["https://cdn.example.net/q3-release.pdf"] == "results_release"
    assert by_url["https://cdn.example.net/q3-databook.xlsx"] == "databook"
    assert by_url["https://cdn.example.net/ar-2025.pdf"] == "annual_report"
    assert by_url["https://events.example.net/q3-webcast"] == "webcast_page"
    assert by_url["https://www.youtube.com/watch?v=q3replay"] == "webcast_page"


# --- 6. Coverage Ledger ---


def test_artifact_coverage_reports_expected_present_and_missing_per_issuer() -> None:
    today = date(2026, 11, 28)
    s_complete = source("alpha", "ALPHA")
    s_gaps = source("beta", "BETA")

    events = [
        event(
            "alpha",
            "ALPHA",
            period="2026Q3",
            id="earnings:alpha:2026Q3",
            date=date(2026, 10, 29),
            status=EventStatus.PAST,
        ),
        event(
            "alpha",
            "ALPHA",
            period="2026Q4",
            id="earnings:alpha:2026Q4",
            date=date(2027, 1, 28),
            status=EventStatus.IR_CONFIRMED,
        ),
        event(
            "beta",
            "BETA",
            period="2026Q3",
            id="earnings:beta:2026Q3",
            date=date(2026, 11, 5),
            status=EventStatus.PAST,
        ),
    ]
    documents = [
        {
            "event_id": "earnings:alpha:2026Q3",
            "kind": "press-release",
            "title": "Q3 2026 Earnings Release",
            "url": "https://ir.alpha.example/q3-release.pdf",
        },
        {
            "event_id": "earnings:beta:2026Q3",
            "kind": "press-release",
            "title": "Beta Q3 Release",
            "url": "https://ir.beta.example/q3.pdf",
        },
    ]
    ir_assets = [
        {
            "source_key": "alpha",
            "category": "presentation",
            "period": "2026Q3",
            "published_date": "2026-10-29",
            "url": "https://ir.alpha.example/q3-deck.pdf",
        },
        {
            "source_key": "alpha",
            "category": "databook",
            "period": "2026Q3",
            "published_date": "2026-10-29",
            "url": "https://ir.alpha.example/q3-databook.xlsx",
        },
        {
            "source_key": "alpha",
            "category": "transcript",
            "period": "2026Q3",
            "published_date": "2026-10-30",
            "url": "https://ir.alpha.example/q3-transcript.pdf",
        },
    ]

    ledger = coverage.artifact_coverage(
        [s_complete, s_gaps],
        events,
        documents,
        ir_assets,
        today=today,
    )
    by_key = {row.key: row for row in ledger}
    assert by_key["alpha"].missing == ()
    assert set(by_key["alpha"].present) == {
        "calendar",
        "results_release",
        "presentation",
        "databook",
        "transcript_or_webcast",
    }
    assert by_key["beta"].present == ("results_release",)
    assert set(by_key["beta"].missing) == {
        "calendar",
        "presentation",
        "databook",
        "transcript_or_webcast",
    }
