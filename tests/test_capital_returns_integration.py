"""Integration tests for read-time capital returns merge, ICS preference toggle, and MCP brief."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from earnings_watch.composition import open_service
from earnings_watch.model.events import Event, EventStatus, EventType
from earnings_watch.model.sources import Source
from earnings_watch.settings import Settings
from earnings_watch.store import accounts
from earnings_watch.store.database import Catalogue, PersonalStore, initialize
from earnings_watch.store.market import init_market_db, upsert_upcoming_dividend
from filings_library.store import FilingsStore


def _make_settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    filings_dir = tmp_path / "filings"
    filings_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(data_dir=data_dir, filings_data_dir=filings_dir)
    initialize(settings.db)
    init_market_db(settings.market_db)
    return settings


def _seed_source(settings: Settings, key: str, ticker: str, name: str) -> None:
    cat = Catalogue(settings.db)
    cat.put_source(
        Source(
            key=key,
            issuer=name,
            name=name,
            ticker=ticker,
            exchange="XNYS",
            calendar_url=f"https://ir.{key}.example.com/calendar",
            fetch="plain",
            period_scheme="calendar-q",
            fy_end_month=12,
        )
    )


def test_read_time_merge_upcoming_ics_and_calendar_modes(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    _seed_source(settings, "alpha-corp", "ALPHA", "Alpha Corp")
    _seed_source(settings, "beta-inc", "BETA", "Beta Inc")

    accounts.provision(settings.db, "tester", "Tester")
    ps = PersonalStore(settings.db, "tester")
    ps.watch("ALPHA", "XNYS")
    ps.watch("BETA", "XNYS")

    today = date.today()
    ex_d = (today + timedelta(days=5)).isoformat()
    pay_d = (today + timedelta(days=20)).isoformat()
    mkt_ex = (today + timedelta(days=8)).isoformat()
    mkt_pay = (today + timedelta(days=22)).isoformat()

    # Seed a legacy dividend event on pay_d to verify deduplication (no duplicate on pay_d).
    cat = Catalogue(settings.db)
    legacy_ev = Event(
        id=f"dividend:alpha-corp:{pay_d[:7]}-dividend",
        issuer_key="alpha-corp",
        ticker="ALPHA",
        type=EventType.DIVIDEND,
        period=f"{pay_d[:7]}-dividend",
        date=date.fromisoformat(pay_d),
        status=EventStatus.IR_CONFIRMED,
        source_url="https://ir.alpha-corp.example.com/news",
        evidence=f"Payable on {pay_d}",
        first_seen=today,
        last_verified=today,
    )
    cat.commit_issuer("alpha-corp", [legacy_ev], run_id="test-run")

    # Seed structured dividend_declaration in filings.sqlite3 (single writer).
    assert settings.filings_data_dir is not None
    fstore = FilingsStore(settings.filings_data_dir / "filings.sqlite3")
    fstore.upsert_dividend_declarations(
        [
            {
                "id": "decl-alpha-1",
                "source_key": "alpha-corp",
                "kind": "regular",
                "dedupe_date": ex_d,
                "amount": 0.45,
                "currency": "USD",
                "declaration_date": today.isoformat(),
                "ex_date": ex_d,
                "ex_date_basis": "derived_us_t1",
                "record_date": ex_d,
                "pay_date": pay_d,
                "document_id": "doc-1",
                "source_url": "https://sec.example.com/alpha-8k",
                "source_sha256": "abc123",
                "evidence": f"Quarterly dividend of $0.45 payable on {pay_d} to holders of record {ex_d}",
                "filing_date": today.isoformat(),
                "extracted_at": today.isoformat(),
            }
        ]
    )

    # Seed US secondary hint in market.sqlite3 for beta-inc (no declaration) AND alpha-corp (covered).
    upsert_upcoming_dividend(
        settings.market_db,
        source_key="beta-inc",
        ex_date=mkt_ex,
        pay_date=mkt_pay,
        provider="yfinance (BETA)",
        updated_at=today.isoformat(),
    )
    upsert_upcoming_dividend(
        settings.market_db,
        source_key="alpha-corp",
        ex_date=ex_d,
        pay_date=pay_d,
        provider="yfinance (ALPHA)",
        updated_at=today.isoformat(),
    )

    svc = open_service(settings, "tester")
    up = svc.upcoming(days=45, types=["dividend"])
    events = up["events"]

    # ALPHA should have exactly 2 merged dividend rows (Ex-Date + Pay Date, legacy pay_d deduped).
    alpha_evs = [e for e in events if e["issuer_key"] == "alpha-corp"]
    assert len(alpha_evs) == 2
    assert {e["date"] for e in alpha_evs} == {ex_d, pay_d}
    ex_ev = next(e for e in alpha_evs if e["date"] == ex_d)
    assert "USD 0.45" in ex_ev["title"]
    assert "Derived Ex-Date" in ex_ev["title"]
    assert ex_ev["dividend_basis"] == "derived_us_t1"
    assert ex_ev["status"] == "secondary"

    # BETA should fall back to secondary market hint.
    beta_evs = [e for e in events if e["issuer_key"] == "beta-inc"]
    assert len(beta_evs) == 2
    assert {e["date"] for e in beta_evs} == {mkt_ex, mkt_pay}
    assert all(e["dividend_basis"] == "secondary" for e in beta_evs)

    # Default ICS mode is ex_and_pay -> includes both Ex-Date and Pay Date.
    ics_both = svc.calendar_ics()
    assert "Derived Ex-Date" in ics_both
    assert "Pay Date" in ics_both

    # Switch preference to ex_only -> Pay Date excluded, Ex-Date retained.
    prof = accounts.profile(settings.db, "tester")
    prefs = dict(prof["settings"])
    prefs["dividend_calendar_mode"] = "ex_only"
    accounts.preferences(settings.db, "tester", prof["revision"], prefs, prof["timezone"])
    ics_ex_only = svc.calendar_ics()
    assert "Derived Ex-Date" in ics_ex_only
    assert "Pay Date" not in ics_ex_only

    # Switch preference to off -> no dividend VEVENTs in ICS.
    prof2 = accounts.profile(settings.db, "tester")
    prefs2 = dict(prof2["settings"])
    prefs2["dividend_calendar_mode"] = "off"
    accounts.preferences(settings.db, "tester", prof2["revision"], prefs2, prof2["timezone"])
    ics_off = svc.calendar_ics()
    assert "Dividend" not in ics_off

    # Main earnings.sqlite3 `events` table was NEVER mutated by read-time merge.
    assert len(svc.library.events()) == 1
