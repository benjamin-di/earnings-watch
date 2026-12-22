"""Regression tests for brief change curation, entitlement stripping, label humanization, and email rendering."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import source
from earnings_watch.labels import (
    format_document_role,
    format_event_summary,
    format_event_title,
    format_status_label,
)
from earnings_watch.model.events import (
    Event,
    EventStatus,
    EventType,
    TimeHint,
)
from earnings_watch.notify import notices
from earnings_watch.outbox import deliver, enqueue
from earnings_watch.render import render_email
from earnings_watch.settings import Settings
from earnings_watch.store import accounts
from earnings_watch.store.database import Catalogue, PersonalStore, connect, sync_holdings


def _make_event(
    issuer_key: str,
    ticker: str,
    *,
    period: str = "2026Q4",
    ev_type: EventType = EventType.EARNINGS,
    ev_date: date = date(2026, 12, 15),
    status: EventStatus = EventStatus.IR_CONFIRMED,
    release_time: str | None = None,
    release_tz: str | None = None,
    verified_on: date = date(2026, 11, 28),
    evidence_text: str = "Issuer IR calendar",
    source_url: str = "https://issuer.example/ir",
) -> Event:
    return Event(
        id=f"{ev_type.value}:{issuer_key}:{period}",
        issuer_key=issuer_key,
        ticker=ticker,
        type=ev_type,
        period=period,
        date=ev_date,
        status=status,
        release_time=release_time,
        release_tz=release_tz,
        source_url=source_url,
        evidence=evidence_text,
        first_seen=datetime(2026, 11, 20, 0, 0, tzinfo=timezone.utc),
        last_verified=datetime.combine(verified_on, datetime.min.time(), tzinfo=timezone.utc),
    )


def test_label_humanization_handles_real_world_slugs():
    assert format_event_summary("2026", "cmd") == "2026 Capital Markets Day"
    assert format_event_summary("2026-egm", "agm") == "2026 EGM"
    assert (
        format_event_summary("2026-interim-pay-dividend", "dividend")
        == "2026 Interim Dividend (Pay Date)"
    )
    assert (
        format_event_summary("2026-interim-record-dividend", "dividend")
        == "2026 Interim Dividend (Record Date)"
    )
    assert (
        format_event_summary("2026-interim-ex-dividend", "dividend")
        == "2026 Interim Dividend (Ex-Date)"
    )
    assert format_event_summary("2026-12-01-conference", "conference") == "2026-12-01 Conference"
    assert (
        format_event_summary("2026-12-01-conference", "conference", omit_iso_date=True)
        == "Conference"
    )
    assert (
        format_event_summary("2026Q4-fixed-income", "earnings-call")
        == "2026Q4 Fixed Income Earnings Call"
    )
    assert format_event_title("ALPHA", "2026-egm", "agm") == "ALPHA · 2026 EGM"
    assert format_status_label("ir-confirmed") == "Confirmed"
    assert format_document_role("release") == "Earnings Release"
    assert format_document_role("press_release") == "Press Release"


def test_brief_curates_dedupes_drops_past_and_suppresses_non_material_updates(seeded):
    PersonalStore(seeded.db, "alice").watch("ALPHA", "XNAS")
    prof = accounts.profile(seeded.db, "alice")
    accounts.preferences(
        seeded.db,
        "alice",
        prof["revision"],
        prof["settings"] | {"results": False, "brief": True, "weekly_brief": True, "hour": 7},
        "Asia/Hong_Kong",
    )

    t0 = datetime(2026, 11, 25, 0, 0, tzinfo=timezone.utc)
    t_now = datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc)  # 08:00 HKT

    cat = Catalogue(seeded.db)
    # Baseline events before cutoff:
    # 1. Past event (already in October)
    # 2. Future event that will only get a metadata/evidence refresh (non-material)
    # 3. Future event that will be redated twice in the same window (must coalesce with original previous date)
    past_ev = _make_event("alpha", "ALPHA", period="2026Q3", ev_date=date(2026, 10, 28))
    stable_ev = _make_event("alpha", "ALPHA", period="2027Q1", ev_date=date(2027, 4, 20))
    redated_ev = _make_event("alpha", "ALPHA", period="2026Q4", ev_date=date(2027, 1, 28))
    cat.commit_issuer("alpha", [past_ev, stable_ev, redated_ev], run_id="seed-base")

    with connect(seeded.db, write=True) as db:
        max_seq = db.execute("SELECT max(seq) FROM event_revisions").fetchone()[0]
        db.execute("UPDATE event_revisions SET at=?", ((t0 - timedelta(hours=2)).isoformat(),))
        db.execute("UPDATE people SET notify_seq=? WHERE id='alice'", (max_seq,))
        for key in ("baseline:alice", "brief-cutoff:alice", "weekly-brief-cutoff:alice"):
            db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", (key, t0.isoformat()))

    # Window revisions:
    # - past_ev gets re-verified (updated, past date -> must be dropped)
    # - stable_ev moves to another source page (same timing_signature -> suppressed, counted once)
    # - redated_ev moves Jan 28 -> Jan 25 -> Jan 21 (coalesced to 1 redated entry with previous=Jan 28)
    cat.commit_issuer(
        "alpha",
        [
            _make_event(
                "alpha",
                "ALPHA",
                period="2026Q3",
                ev_date=date(2026, 10, 28),
                verified_on=date(2026, 11, 28),
                source_url="https://issuer.example/sweep-1",
            ),
            _make_event(
                "alpha",
                "ALPHA",
                period="2027Q1",
                ev_date=date(2027, 4, 20),
                verified_on=date(2026, 11, 28),
                source_url="https://issuer.example/sweep-1",
            ),
            _make_event("alpha", "ALPHA", period="2026Q4", ev_date=date(2027, 1, 25)),
        ],
        run_id="sweep-1",
    )
    cat.commit_issuer(
        "alpha",
        [
            _make_event(
                "alpha",
                "ALPHA",
                period="2026Q3",
                ev_date=date(2026, 10, 28),
                verified_on=date(2026, 11, 29),
                source_url="https://issuer.example/sweep-2",
            ),
            _make_event(
                "alpha",
                "ALPHA",
                period="2027Q1",
                ev_date=date(2027, 4, 20),
                verified_on=date(2026, 11, 29),
                source_url="https://issuer.example/sweep-2",
            ),
            _make_event("alpha", "ALPHA", period="2026Q4", ev_date=date(2027, 1, 21)),
        ],
        run_id="sweep-2",
    )
    with connect(seeded.db, write=True) as db:
        db.execute(
            "UPDATE event_revisions SET at=? WHERE seq>?",
            ((t_now - timedelta(hours=1)).isoformat(), max_seq),
        )
        latest_seq = db.execute("SELECT max(seq) FROM event_revisions").fetchone()[0]

    pending = notices(seeded, "alice", at=t_now)
    briefs = [p for _k, kind, p in pending if kind == "brief"]
    weeklies = [p for _k, kind, p in pending if kind == "weekly_brief"]
    assert len(briefs) == 1
    assert len(weeklies) == 1

    for payload in (briefs[0], weeklies[0]):
        changes = payload["changes"]
        assert len(changes) == 1
        ch = changes[0]
        assert ch["change"] == "redated"
        assert ch["doc"]["period"] == "2026Q4"
        assert ch["doc"]["date"] == "2027-01-21"
        assert ch["doc"]["issuer_name"] == "Example Components"
        assert ch["previous"]["date"] == "2027-01-28"
        assert payload["suppressed_updates_count"] == 1

    # Brief sequence still advances past all revisions including suppressed/past ones.
    assert briefs[0]["sequence"] == latest_seq

    rendered = render_email("brief", briefs[0], timezone_name="Asia/Hong_Kong")
    assert "Example Components" in rendered.html
    assert "Thu 28 Jan 2027 → Thu 21 Jan 2027" in rendered.html
    assert "1 routine refresh omitted." in rendered.html
    assert "2026Q3" not in rendered.html
    assert "2027Q1" not in rendered.html
    assert "<!--[if mso]>" in rendered.html
    assert "<!-- BRIEFS_FOOTER -->" not in rendered.html

    slotted = render_email("brief", briefs[0], timezone_name="Asia/Hong_Kong", footer_slot=True)
    assert "<!--[if mso]>" in slotted.html
    assert "<!-- BRIEFS_FOOTER -->" in slotted.html


def test_brief_skips_quiet_day_when_only_non_material_updates_occur(seeded):
    PersonalStore(seeded.db, "alice").watch("ALPHA", "XNAS")
    prof = accounts.profile(seeded.db, "alice")
    accounts.preferences(
        seeded.db,
        "alice",
        prof["revision"],
        prof["settings"] | {"results": False, "brief": True, "weekly_brief": False, "hour": 7},
        "UTC",
    )
    t0 = datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)
    t_now = datetime(2027, 1, 5, 8, 0, tzinfo=timezone.utc)
    cat = Catalogue(seeded.db)
    cat.commit_issuer(
        "alpha",
        [_make_event("alpha", "ALPHA", period="2027Q1", ev_date=date(2027, 4, 20))],
        run_id="base",
    )
    with connect(seeded.db, write=True) as db:
        max_seq = db.execute("SELECT max(seq) FROM event_revisions").fetchone()[0]
        db.execute("UPDATE event_revisions SET at=?", ((t0 - timedelta(hours=2)).isoformat(),))
        db.execute("UPDATE people SET notify_seq=? WHERE id='alice'", (max_seq,))
        for key in ("baseline:alice", "brief-cutoff:alice"):
            db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", (key, t0.isoformat()))

    # Only a non-material metadata refresh.
    cat.commit_issuer(
        "alpha",
        [
            _make_event(
                "alpha",
                "ALPHA",
                period="2027Q1",
                ev_date=date(2027, 4, 20),
                verified_on=date(2026, 11, 29),
                evidence_text="Re-verified",
            )
        ],
        run_id="refresh-only",
    )
    with connect(seeded.db, write=True) as db:
        db.execute(
            "UPDATE event_revisions SET at=? WHERE seq>?",
            ((t_now - timedelta(hours=1)).isoformat(), max_seq),
        )

    assert [n for n in notices(seeded, "alice", at=t_now) if n[1] == "brief"] == []


@pytest.mark.asyncio
async def test_outbox_strips_holding_from_changes_and_documents_when_revoked(seeded):
    PersonalStore(seeded.db, "alice").watch("ALPHA", "XNAS")
    sync_holdings(seeded.db, "alice", "portfolio", [{"ticker": "ALPHA", "exchange": "XNAS"}])
    prof = accounts.profile(seeded.db, "alice")
    accounts.preferences(
        seeded.db,
        "alice",
        prof["revision"],
        prof["settings"] | {"results": False, "brief": True, "weekly_brief": False, "hour": 7},
        "UTC",
    )
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    t_now = datetime(2026, 12, 5, 8, 0, tzinfo=timezone.utc)
    ev = _make_event("alpha", "ALPHA", period="2026Q4", ev_date=date(2026, 12, 6))
    cat = Catalogue(seeded.db)
    cat.commit_issuer("alpha", [ev], run_id="add-ev")
    cat.put_document(
        {
            "id": "doc-release-1",
            "event_id": ev.id,
            "role": "release",
            "title": "Q4 2026 Financial Results",
            "url": "https://issuer.example/q4-release.pdf",
            "verified": True,
            "first_seen": (t_now - timedelta(hours=1)).isoformat(),
        }
    )
    with connect(seeded.db, write=True) as db:
        for key in ("baseline:alice", "brief-cutoff:alice"):
            db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", (key, t0.isoformat()))
        db.execute("UPDATE event_revisions SET at=?", ((t_now - timedelta(hours=1)).isoformat(),))

    pending = [
        n for n in notices(seeded, "alice", at=t_now, include_holdings=True) if n[1] == "brief"
    ]
    assert len(pending) == 1
    key, kind, payload = pending[0]
    assert "holding" in payload["events"][0]["why_followed"]
    assert "holding" in payload["changes"][0]["doc"]["why_followed"]
    assert "holding" in payload["documents"][0]["why_followed"]

    enqueue(seeded.db, "alice", key, kind, payload)

    sent_payloads: list[dict] = []

    class _CaptureNotifier:
        async def send(self, _person, _key, _kind, delivered_payload):
            sent_payloads.append(delivered_payload)
            return "msg-1"

    # Deliver with include_holdings=False (simulates portfolio_admitted revoked after enqueue).
    res = await deliver(seeded.db, "alice", _CaptureNotifier(), include_holdings=False)
    assert res["sent"] == [key]
    delivered = sent_payloads[0]
    assert delivered["has_holdings"] is False
    assert "holding" not in delivered["events"][0].get("why_followed", [])
    assert "holding" not in delivered["changes"][0]["doc"].get("why_followed", [])
    assert "holding" not in delivered["documents"][0].get("why_followed", [])


def test_brief_footer_links_prefer_digests_external_url_and_reject_unsafe_urls(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path,
        public_url="https://earnings.example.com/",
        digests_external_url="https://briefs.example.com/",
    )
    rendered = render_email(
        "brief",
        {
            "day": "2026-11-29",
            "events": [],
            "changes": [],
            "documents": [],
            "app_url": settings.public_url.rstrip("/"),
            "manage_url": settings.digests_external_url.rstrip("/"),
        },
        timezone_name="Asia/Hong_Kong",
    )
    assert 'href="https://earnings.example.com"' in rendered.html
    assert 'href="https://briefs.example.com"' in rendered.html
    assert "Sun, 29 Nov 2026 · HKT" in rendered.html

    unsafe = render_email(
        "brief",
        {
            "day": "2026-11-29",
            "events": [],
            "changes": [],
            "documents": [],
            "app_url": "javascript:alert(1)",
            "manage_url": "http://insecure.example.com",
        },
        timezone_name="UTC",
    )
    assert "javascript:alert" not in unsafe.html
    assert "http://insecure.example.com" not in unsafe.html
    assert "http://insecure.example.com" not in unsafe.text


@pytest.mark.asyncio
async def test_outbox_revocation_strips_counts_and_resorts_holding_side_channel(seeded):
    Catalogue(seeded.db).put_source(source("beta", "BETA", "XNAS"))
    PersonalStore(seeded.db, "alice").watch("ALPHA", "XNAS")
    PersonalStore(seeded.db, "alice").watch("BETA", "XNAS")
    sync_holdings(seeded.db, "alice", "portfolio", [{"ticker": "ALPHA", "exchange": "XNAS"}])
    prof = accounts.profile(seeded.db, "alice")
    accounts.preferences(
        seeded.db,
        "alice",
        prof["revision"],
        prof["settings"] | {"results": False, "brief": True, "weekly_brief": False, "hour": 7},
        "UTC",
    )

    # Enqueue a brief where dual-followed holding ALPHA (updated, later date) was sorted ahead
    # of watchlist-only BETA (redated, earlier date) and includes count metadata + previous holding tag.
    payload = {
        "day": "2026-12-05",
        "has_holdings": True,
        "suppressed_updates_count": 7,
        "omitted_changes_count": 3,
        "events": [
            {
                "id": "earnings:alpha:2026Q4",
                "issuer_key": "alpha",
                "ticker": "ALPHA",
                "company_name": "Example Components",
                "period": "2026Q4",
                "type": "earnings",
                "date": "2026-12-06",
                "why_followed": ["holding", "watchlist"],
            },
            {
                "id": "earnings:beta:2026Q4",
                "issuer_key": "beta",
                "ticker": "BETA",
                "company_name": "Beta Synthetic",
                "period": "2026Q4",
                "type": "earnings",
                "date": "2026-12-06",
                "why_followed": ["watchlist"],
            },
        ],
        "changes": [
            {
                "change": "updated",
                "doc": {
                    "id": "earnings:alpha:2026Q4",
                    "issuer_key": "alpha",
                    "ticker": "ALPHA",
                    "period": "2026Q4",
                    "type": "earnings",
                    "date": "2027-02-10",
                    "why_followed": ["holding", "watchlist"],
                },
                "previous": {
                    "date": "2027-02-10",
                    "why_followed": ["holding", "watchlist"],
                },
            },
            {
                "change": "redated",
                "doc": {
                    "id": "earnings:beta:2026Q4",
                    "issuer_key": "beta",
                    "ticker": "BETA",
                    "period": "2026Q4",
                    "type": "earnings",
                    "date": "2027-01-15",
                    "why_followed": ["watchlist"],
                },
                "previous": {"date": "2027-01-20"},
            },
        ],
        "documents": [],
        "sequence": 1,
        "cutoff": "2026-12-05T08:00:00+00:00",
    }
    enqueue(seeded.db, "alice", "brief:2026-12-05", "brief", payload)

    delivered_payloads: list[dict] = []

    class _Capture:
        async def send(self, _person, _key, _kind, body):
            delivered_payloads.append(body)
            return "msg-revoked"

    res = await deliver(seeded.db, "alice", _Capture(), include_holdings=False)
    assert res["sent"] == ["brief:2026-12-05"]
    body = delivered_payloads[0]
    assert "suppressed_updates_count" not in body
    assert "omitted_changes_count" not in body
    # BETA (redated) must now sort ahead of ALPHA (updated) after holding priority is removed.
    assert [c["doc"]["ticker"] for c in body["changes"]] == ["BETA", "ALPHA"]
    assert "holding" not in body["changes"][1]["previous"].get("why_followed", [])

    rendered = render_email("brief", body, timezone_name="UTC")
    assert "Example Components" in rendered.html
    assert "routine refresh" not in rendered.html
    assert "additional calendar change" not in rendered.html


def test_brief_treats_time_hint_change_as_material(seeded):
    PersonalStore(seeded.db, "alice").watch("ALPHA", "XNAS")
    prof = accounts.profile(seeded.db, "alice")
    accounts.preferences(
        seeded.db,
        "alice",
        prof["revision"],
        prof["settings"] | {"results": False, "brief": True, "weekly_brief": False, "hour": 7},
        "UTC",
    )
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    t_now = datetime(2026, 12, 5, 8, 0, tzinfo=timezone.utc)
    cat = Catalogue(seeded.db)
    base_ev = _make_event("alpha", "ALPHA", period="2027Q1", ev_date=date(2027, 4, 20)).model_copy(
        update={"time_hint": TimeHint.BMO}
    )
    cat.commit_issuer("alpha", [base_ev], run_id="bmo-base")
    with connect(seeded.db, write=True) as db:
        max_seq = db.execute("SELECT max(seq) FROM event_revisions").fetchone()[0]
        db.execute("UPDATE event_revisions SET at=?", ((t0 - timedelta(hours=2)).isoformat(),))
        db.execute("UPDATE people SET notify_seq=? WHERE id='alice'", (max_seq,))
        for key in ("baseline:alice", "brief-cutoff:alice"):
            db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", (key, t0.isoformat()))

    amc_ev = base_ev.model_copy(update={"time_hint": TimeHint.AMC})
    cat.commit_issuer("alpha", [amc_ev], run_id="amc-update")
    with connect(seeded.db, write=True) as db:
        db.execute(
            "UPDATE event_revisions SET at=? WHERE seq>?",
            ((t_now - timedelta(hours=1)).isoformat(), max_seq),
        )

    briefs = [p for _k, kind, p in notices(seeded, "alice", at=t_now) if kind == "brief"]
    assert len(briefs) == 1
    assert len(briefs[0]["changes"]) == 1
    assert briefs[0]["changes"][0]["change"] == "updated"
    rendered = render_email("brief", briefs[0], timezone_name="UTC")
    assert "before market open → Tue 20 Apr 2027, after market close" in rendered.html


def test_monday_daily_brief_expands_upcoming_lookahead_to_seven_days_when_weekly_off(seeded):
    PersonalStore(seeded.db, "alice").watch("ALPHA", "XNAS")
    prof = accounts.profile(seeded.db, "alice")
    accounts.preferences(
        seeded.db,
        "alice",
        prof["revision"],
        prof["settings"] | {"results": False, "brief": True, "weekly_brief": False, "hour": 7},
        "UTC",
    )
    cat = Catalogue(seeded.db)
    # 2026-12-07 is a Monday; event on Saturday 2026-12-12 is +5 days out (outside 48h, inside 7d).
    ev_5d = _make_event("alpha", "ALPHA", period="2026Q4", ev_date=date(2026, 12, 12))
    cat.commit_issuer("alpha", [ev_5d], run_id="mon-7d")

    t_mon = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
    t_cutoff = datetime(2026, 12, 6, 8, 0, tzinfo=timezone.utc)
    with connect(seeded.db, write=True) as db:
        max_seq = db.execute("SELECT max(seq) FROM event_revisions").fetchone()[0]
        db.execute("UPDATE event_revisions SET at=?", ((t_cutoff - timedelta(days=2)).isoformat(),))
        db.execute("UPDATE people SET notify_seq=? WHERE id='alice'", (max_seq,))
        for key in ("baseline:alice", "brief-cutoff:alice", "weekly-brief-cutoff:alice"):
            db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", (key, t_cutoff.isoformat()))

    mon_briefs = [p for _k, kind, p in notices(seeded, "alice", at=t_mon) if kind == "brief"]
    assert len(mon_briefs) == 1
    assert mon_briefs[0].get("lookahead_days") == 7
    assert [e["ticker"] for e in mon_briefs[0]["events"]] == ["ALPHA"]
    # Changes remain scoped to 24h brief_cutoff (no 7-day duplicate recap).
    assert mon_briefs[0]["changes"] == []
    rendered_mon = render_email("brief", mon_briefs[0], timezone_name="UTC")
    assert "Upcoming events (next 7 days)" in rendered_mon.html
    assert "1 upcoming event (next 7 days)" in rendered_mon.text

    # Tuesday (2026-12-08) stays 48h: event on 2026-12-12 (+4 days) is not included.
    t_tue = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)
    tue_briefs = [p for _k, kind, p in notices(seeded, "alice", at=t_tue) if kind == "brief"]
    assert tue_briefs == []

    # Monday with weekly_brief=True keeps daily brief at 48h to avoid duplicating weekly.
    mon_both = [
        p
        for _k, kind, p in notices(
            seeded,
            "alice",
            at=t_mon,
            pref_override={"brief": True, "weekly_brief": True, "hour": 7},
        )
        if kind == "brief"
    ]
    assert mon_both == []
