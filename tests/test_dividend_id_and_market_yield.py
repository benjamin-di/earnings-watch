"""Behavioral tests for Slice 1: dividend ID disambiguation, TTM yield, and US upcoming dividend hints."""

from __future__ import annotations

import sys
import types
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from earnings_watch.engine.market import build_market_summary
from earnings_watch.market_sync import _fetch_upcoming_us_dividend, _sync_single_source
from earnings_watch.model.events import EventType
from earnings_watch.model.sources import (
    FetchStrategy,
    PeriodScheme,
    Source,
    canonical_period,
    same_day_dedupe_key,
)
from earnings_watch.settings import Settings
from earnings_watch.store.market import (
    init_market_db,
    read_all_upcoming_dividends,
    read_upcoming_dividend,
    upsert_upcoming_dividend,
)


def _source(**kwargs: Any) -> Source:
    defaults: dict[str, Any] = dict(
        key="acme-corp",
        issuer="Acme Corp",
        ticker="ALPHA",
        name="Acme Corp",
        calendar_url="https://example.com/ir",
        fetch=FetchStrategy.PLAIN,
        period_scheme=PeriodScheme.CALENDAR_Q,
        fy_end_month=12,
    )
    defaults.update(kwargs)
    return Source(**defaults)


def test_dividend_canonical_period_uses_year_month_instead_of_year_collapse() -> None:
    src = _source()
    p_mar = canonical_period("Dividend", src, EventType.DIVIDEND, date(2026, 3, 15))
    p_jun = canonical_period("Dividend", src, EventType.DIVIDEND, date(2026, 6, 15))
    p_sep = canonical_period("Dividend", src, EventType.DIVIDEND, date(2026, 9, 15))
    p_dec = canonical_period("Dividend", src, EventType.DIVIDEND, date(2026, 12, 15))
    assert [p_mar, p_jun, p_sep, p_dec] == [
        "2026-03-dividend",
        "2026-06-dividend",
        "2026-09-dividend",
        "2026-12-dividend",
    ]
    assert (
        canonical_period("2026 dividend payment", src, EventType.DIVIDEND, date(2026, 6, 20))
        == "2026-06-pay-dividend"
    )
    assert (
        canonical_period("Special ex-dividend", src, EventType.DIVIDEND, date(2026, 9, 10))
        == "2026-09-special-ex-dividend"
    )
    assert (
        canonical_period("FY2026 Interim Dividend", src, EventType.DIVIDEND, date(2026, 11, 23))
        == "2026-11-interim-dividend"
    )
    assert (
        canonical_period("2026 record date dividend", src, EventType.DIVIDEND, date(2026, 5, 14))
        == "2026-05-record-dividend"
    )


def test_dividend_canonical_period_preserves_explicit_quarter_ordinal_and_month() -> None:
    src = _source()
    assert (
        canonical_period("Q2 2026 Dividend", src, EventType.DIVIDEND, date(2026, 6, 15))
        == "2026Q2-dividend"
    )
    assert (
        canonical_period("Second interim dividend 2026", src, EventType.DIVIDEND, date(2026, 8, 1))
        == "2026Q2-interim-dividend"
    )
    assert (
        canonical_period("December 2026 dividend", src, EventType.DIVIDEND, date(2026, 12, 15))
        == "2026-12-dividend"
    )


def test_same_day_dedupe_key_distinguishes_ex_record_pay_and_unqualified() -> None:
    day = date(2026, 6, 15)
    k_ex = same_day_dedupe_key(EventType.DIVIDEND, "2026-06-ex-dividend", day)
    k_record = same_day_dedupe_key(EventType.DIVIDEND, "2026-06-record-dividend", day)
    k_pay = same_day_dedupe_key(EventType.DIVIDEND, "2026-06-pay-dividend", day)
    k_unq = same_day_dedupe_key(EventType.DIVIDEND, "2026-06-dividend", day)
    k_unq_interim = same_day_dedupe_key(EventType.DIVIDEND, "2026-06-interim-dividend", day)
    k_special_ex = same_day_dedupe_key(EventType.DIVIDEND, "2026-06-special-ex-dividend", day)

    assert len({k_ex, k_record, k_pay, k_unq}) == 4
    assert k_unq == ("dividend", "2026-06-15", "regular:unqualified")
    assert k_ex == ("dividend", "2026-06-15", "regular:ex")
    assert k_unq == k_unq_interim
    assert k_special_ex != k_ex


def test_build_market_summary_ttm_dividend_and_yield() -> None:
    instrument = {
        "market_symbol": "ALPHA",
        "market_exchange": "XNYS",
        "currency": "USD",
        "status": "ok",
        "market_cap": 10_000_000_000.0,
        "provider": "yfinance (ALPHA)",
    }

    # Empty bars returns None for both TTM fields.
    empty_summary = build_market_summary(instrument, [], [])
    assert empty_summary is not None
    assert empty_summary["ttm_dividend"] is None
    assert empty_summary["ttm_yield_pct"] is None

    bars = [
        {"trade_date": "2026-11-26", "close_raw": 98.0, "adj_close": 98.0, "volume": 1000.0},
        {"trade_date": "2026-11-27", "close_raw": 100.0, "adj_close": 100.0, "volume": 1200.0},
    ]

    # Boundary: action on exact (latest_date - 365 days) is excluded (`< action_date <= latest_date`).
    boundary_only = [
        {"action_date": "2025-11-27", "kind": "dividend", "value": 1.0},
        {"action_date": "2026-11-28", "kind": "dividend", "value": 1.0},  # future > latest_date
        {"action_date": "2026-06-01", "kind": "split", "value": 2.0},  # non-dividend
    ]
    no_div_summary = build_market_summary(instrument, bars, boundary_only)
    assert no_div_summary is not None
    assert no_div_summary["ttm_dividend"] is None
    assert no_div_summary["ttm_yield_pct"] is None

    # Four quarterly dividends inside (2025-11-27, 2026-11-27] totaling 3.25 on $100 close -> 3.25%.
    actions = [
        {"action_date": "2025-11-27", "kind": "dividend", "value": 0.75},  # excluded (exact 365d)
        {"action_date": "2025-11-28", "kind": "dividend", "value": 0.75},  # included
        {"action_date": "2026-03-01", "kind": "dividend", "value": 0.80},  # included
        {"action_date": "2026-06-01", "kind": "dividend", "value": 0.85},  # included
        {"action_date": "2026-11-27", "kind": "dividend", "value": 0.85},  # included (== latest)
        {"action_date": "2026-04-01", "kind": "split", "value": 2.0},  # ignored
    ]
    summary = build_market_summary(instrument, bars, actions)
    assert summary is not None
    assert summary["ttm_dividend"] == 3.25
    assert summary["ttm_yield_pct"] == 3.25


def test_upcoming_dividend_store_roundtrip(tmp_path: Path) -> None:
    db = tmp_path / "market.sqlite3"
    assert read_upcoming_dividend(db, "acme-corp") is None
    assert read_all_upcoming_dividends(db) == {}

    init_market_db(db)
    assert read_upcoming_dividend(db, "acme-corp") is None

    upsert_upcoming_dividend(
        db,
        source_key="acme-corp",
        ex_date="2026-12-10",
        pay_date="2026-12-28",
        provider="yfinance (ALPHA)",
        updated_at="2026-11-30T00:00:00+00:00",
    )
    row = read_upcoming_dividend(db, "acme-corp")
    assert row is not None
    assert row["ex_date"] == "2026-12-10"
    assert row["pay_date"] == "2026-12-28"
    assert row["provider"] == "yfinance (ALPHA)"

    # Overwrite on conflict.
    upsert_upcoming_dividend(
        db,
        source_key="acme-corp",
        ex_date="2026-12-12",
        pay_date=None,
        provider="yfinance (ALPHA)",
        updated_at="2026-11-30T01:00:00+00:00",
    )
    all_rows = read_all_upcoming_dividends(db)
    assert set(all_rows.keys()) == {"acme-corp"}
    assert all_rows["acme-corp"]["ex_date"] == "2026-12-12"
    assert all_rows["acme-corp"]["pay_date"] is None


def test_fetch_upcoming_us_dividend_reads_calendar_only(monkeypatch: pytest.MonkeyPatch) -> None:
    accessed: list[str] = []

    class _FakeTicker:
        def __init__(self, symbol: str) -> None:
            self.symbol = symbol

        @property
        def calendar(self) -> dict[str, Any]:
            accessed.append("calendar")
            return {
                "Ex-Dividend Date": date(2026, 12, 10),
                "Dividend Date": datetime(2026, 12, 28, 14, 0, tzinfo=timezone.utc),
            }

        @property
        def info(self) -> dict[str, Any]:
            raise AssertionError("info must never be accessed")

    fake_yf = types.SimpleNamespace(Ticker=_FakeTicker)
    monkeypatch.setitem(sys.modules, "yfinance", fake_yf)

    ex_date, pay_date = _fetch_upcoming_us_dividend("ALPHA")
    assert (ex_date, pay_date) == ("2026-12-10", "2026-12-28")
    assert accessed == ["calendar"]


def test_sync_single_source_fetches_upcoming_dividend_only_for_us_listings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(data_dir=tmp_path)
    init_market_db(settings.market_db)

    class _FakeDF:
        def __init__(self, rows: list[tuple[date, dict[str, Any]]]) -> None:
            self._rows = rows

        def __len__(self) -> int:
            return len(self._rows)

        def iterrows(self):
            return iter(self._rows)

    price_df = _FakeDF([(date(2026, 11, 27), {"Close": 100.0, "Volume": 1000.0})])
    empty_div_df = _FakeDF([])

    fake_yf_provider = types.SimpleNamespace(
        fetch_prices=lambda symbol, start, end: price_df,
        fetch_dividends=lambda symbol, start, end: empty_div_df,
    )
    fake_td_provider = types.SimpleNamespace(fetch_twelvedata=lambda *a, **k: None)
    fake_providers_pkg = types.ModuleType("eod_market_data.providers")
    fake_providers_pkg.yfinance = fake_yf_provider  # type: ignore[attr-defined]
    fake_providers_pkg.twelvedata = fake_td_provider  # type: ignore[attr-defined]
    fake_eod_pkg = types.ModuleType("eod_market_data")
    fake_eod_pkg.providers = fake_providers_pkg  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "eod_market_data", fake_eod_pkg)
    monkeypatch.setitem(sys.modules, "eod_market_data.providers", fake_providers_pkg)
    monkeypatch.setitem(sys.modules, "eod_market_data.providers.yfinance", fake_yf_provider)
    monkeypatch.setitem(sys.modules, "eod_market_data.providers.twelvedata", fake_td_provider)

    monkeypatch.setattr(
        "earnings_watch.market_sync._expected_session", lambda mic, sym: date(2026, 11, 27)
    )

    upcoming_calls: list[str] = []

    def _fake_upcoming(symbol: str) -> tuple[str | None, str | None]:
        upcoming_calls.append(symbol)
        return ("2026-12-10", "2026-12-28")

    monkeypatch.setattr("earnings_watch.market_sync._fetch_upcoming_us_dividend", _fake_upcoming)

    # 1. US listing (USD, no dot) -> fetches and upserts upcoming dividend.
    monkeypatch.setattr(
        "earnings_watch.market_sync._fetch_fast_snapshot",
        lambda sym: ("USD", 5_000_000_000.0, 50_000_000.0),
    )
    us_src = _source(
        key="alpha-us",
        ticker="ALPHA",
        isin="US1234567890",
        sec_cik=123456,
    )
    res_us = _sync_single_source(settings, us_src, force=True)
    assert res_us["status"] == "ok"
    assert upcoming_calls == ["ALPHA"]
    row_us = read_upcoming_dividend(settings.market_db, "alpha-us")
    assert row_us is not None
    assert row_us["ex_date"] == "2026-12-10"
    assert row_us["pay_date"] == "2026-12-28"

    # 2. Non-US listing (GBP with dot) -> must NOT fetch upcoming dividend.
    monkeypatch.setattr(
        "earnings_watch.market_sync._fetch_fast_snapshot",
        lambda sym: ("GBp", 500_000_000_000.0, 100_000_000.0),
    )
    uk_src = _source(
        key="beta-uk",
        ticker="BETA",
        market_symbol="BETA.L",
        market_exchange="XLON",
    )
    res_uk = _sync_single_source(settings, uk_src, force=True)
    assert res_uk["status"] == "ok"
    assert upcoming_calls == ["ALPHA"]
    assert read_upcoming_dividend(settings.market_db, "beta-uk") is None

    # 3. Dotted USD listing (e.g. GAMMA.TO) -> must NOT fetch upcoming dividend.
    monkeypatch.setattr(
        "earnings_watch.market_sync._fetch_fast_snapshot",
        lambda sym: ("USD", 2_000_000_000.0, 20_000_000.0),
    )
    dotted_src = _source(
        key="gamma-ca",
        ticker="GAMMA",
        market_symbol="GAMMA.TO",
        market_exchange="XTSE",
    )
    res_ca = _sync_single_source(settings, dotted_src, force=True)
    assert res_ca["status"] == "ok"
    assert upcoming_calls == ["ALPHA"]
    assert read_upcoming_dividend(settings.market_db, "gamma-ca") is None
