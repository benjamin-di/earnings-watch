"""Deterministic tests for EOD market-data store, pure engine math, and API/MCP surfaces."""

from __future__ import annotations

from pathlib import Path

from earnings_watch.engine.market import (
    build_market_payload,
    build_market_summary,
    compute_adjusted_series,
    compute_earnings_reactions,
    compute_returns_and_range,
    normalize_currency_scale,
    resolve_market_identity,
)
from earnings_watch.model.sources import FetchStrategy, PeriodScheme, Source
from earnings_watch.store.market import (
    init_market_db,
    read_all_instruments,
    read_bars,
    read_corporate_actions,
    read_instrument,
    read_latest_bar_date,
    upsert_bars,
    upsert_corporate_actions,
    upsert_instrument,
)


def _source(**kwargs) -> Source:
    defaults = dict(
        key="example",
        issuer="Example Corp",
        ticker="EXMP",
        name="Example Corp",
        calendar_url="https://example.com/ir",
        fetch=FetchStrategy.PLAIN,
        period_scheme=PeriodScheme.CALENDAR_Q,
        fy_end_month=12,
    )
    defaults.update(kwargs)
    return Source(**defaults)


def test_gbp_pence_normalization_scales_both_price_and_market_cap():
    """Repro for live BARC.L fast_info returning GBp for both lastPrice and marketCap."""
    ccy, price, mcap = normalize_currency_scale("GBp", 411.05, 5_451_415_791_618.0)
    assert ccy == "GBP"
    assert price is not None and abs(price - 4.1105) < 1e-6
    assert mcap is not None and abs(mcap - 54_514_157_916.18) < 1.0

    ccy2, price2, mcap2 = normalize_currency_scale("GBX", 600.0, 4_800_000_000_000.0)
    assert ccy2 == "GBP"
    assert price2 == 6.0
    assert mcap2 == 48_000_000_000.0

    ccy3, price3, mcap3 = normalize_currency_scale("USD", 150.5, 3_600_000_000_000.0)
    assert (ccy3, price3, mcap3) == ("USD", 150.5, 3_600_000_000_000.0)


def test_resolve_market_identity_respects_explicit_and_never_guesses_bond_isins():
    # Explicit override always wins.
    s_explicit = _source(
        key="eu-bank",
        ticker="EUBK",
        isin="XS2819840120",
        market_symbol="EB.VI",
        market_exchange="XWBO",
    )
    assert resolve_market_identity(s_explicit) == ("EB.VI", "XWBO")

    # Bond ISIN without explicit market_symbol stays unmapped (never guessed).
    s_bond = _source(key="bond-issuer", ticker="BOND", isin="XS2819840120")
    assert resolve_market_identity(s_bond) == (None, None)

    # Unambiguous XHKG 5-digit ticker -> 4-digit exchange-suffixed symbol.
    s_xhkg = _source(key="xhkg-co", ticker="02359", hkex_stock_id="12345")
    expected_xhkg = "2359" + "." + "HK"
    assert resolve_market_identity(s_xhkg) == (expected_xhkg, "XHKG")

    # Unambiguous US equity (SEC CIK + US ISIN + bare ticker).
    s_us = _source(key="us-co", ticker="EXMP", isin="US1234567890", sec_cik=123456)
    assert resolve_market_identity(s_us) == ("EXMP", "XNYS")

    # Explicit US MIC + SEC CIK + bare ticker maps even without an ISIN (manual watchlist IPO).
    s_us_no_isin = _source(key="us-ipo", ticker="NEWC", exchange="XNAS", isin=None, sec_cik=2130999)
    assert resolve_market_identity(s_us_no_isin) == ("NEWC", "XNAS")

    # Bond ISIN (XS...) stays unmapped even when an exchange and SEC CIK are set.
    s_us_bond = _source(
        key="us-bond", ticker="BOND", exchange="XNAS", isin="XS2819840120", sec_cik=2130998
    )
    assert resolve_market_identity(s_us_bond) == (None, None)

    # Explicit XASX listing.
    s_au = _source(key="au-co", ticker="EHL", exchange="XASX")
    assert resolve_market_identity(s_au) == ("EHL.AX", "XASX")


def test_split_and_dividend_adjusted_returns_handle_8_for_1_split():
    """Verify 8:1 stock split continuity and dividend total-return adjustment."""
    bars = [
        {"trade_date": "2025-12-31", "close_raw": 800.0, "adj_close": 800.0, "volume": 100.0},
        {"trade_date": "2026-11-19", "close_raw": 640.0, "adj_close": 640.0, "volume": 100.0},
        # 8:1 split on 2026-11-20: economic close stays flat (640 / 8 = 80.0).
        {"trade_date": "2026-11-20", "close_raw": 80.0, "adj_close": 80.0, "volume": 800.0},
        # $2.00 dividend on 2026-11-24; stock drops ex-div by $2 -> 0% economic return.
        {"trade_date": "2026-11-24", "close_raw": 78.0, "adj_close": 78.0, "volume": 500.0},
        {"trade_date": "2026-11-25", "close_raw": 85.8, "adj_close": 85.8, "volume": 600.0},
    ]
    actions = [
        {"action_date": "2026-11-20", "kind": "split", "value": 8.0},
        {"action_date": "2026-11-24", "kind": "dividend", "value": 2.0},
    ]
    series = compute_adjusted_series(bars, actions)
    # Split-adjusted closes on 2026-11-19 and 2026-11-20 must match (80.0 vs 80.0).
    assert abs(series[1]["split_close"] - 80.0) < 1e-6
    assert abs(series[2]["split_close"] - 80.0) < 1e-6
    # Ex-div drop of $2 on $80 stock is 0% total return between 2026-11-20 and 2026-11-24.
    assert abs(series[2]["tr_close"] - series[3]["tr_close"]) < 1e-6

    metrics = compute_returns_and_range(series)
    assert metrics["as_of"] == "2026-11-25"
    assert metrics["close"] == 85.8
    # 1D move: 78.0 -> 85.8 = +10.0%
    assert metrics["change_1d_pct"] == 10.0
    assert metrics["high_52w"] == 100.0  # 800 / 8
    assert metrics["low_52w"] == 78.0


def test_bmo_amc_and_uncertain_earnings_reactions():
    bars = [
        {"trade_date": "2026-01-20", "close_raw": 100.0, "adj_close": 100.0, "volume": 10.0},
        {"trade_date": "2026-01-21", "close_raw": 110.0, "adj_close": 110.0, "volume": 20.0},
        {"trade_date": "2026-01-22", "close_raw": 121.0, "adj_close": 121.0, "volume": 20.0},
        {"trade_date": "2026-01-23", "close_raw": 120.0, "adj_close": 120.0, "volume": 10.0},
        {"trade_date": "2026-01-26", "close_raw": 115.0, "adj_close": 115.0, "volume": 10.0},
        {"trade_date": "2026-01-27", "close_raw": 125.0, "adj_close": 125.0, "volume": 10.0},
    ]
    series = compute_adjusted_series(bars, [])
    events = [
        {
            "id": "earnings:EXMP:2025Q4",
            "type": "earnings",
            "date": "2026-01-21",
            "period": "2025Q4",
            "time_hint": "BMO",
        },
        {
            "id": "earnings:EXMP:2025Q3",
            "type": "earnings",
            "date": "2026-01-21",
            "period": "2025Q3",
            "time_hint": "AMC",
        },
        {
            "id": "earnings:EXMP:2025Q2",
            "type": "earnings",
            "date": "2026-01-21",
            "period": "2025Q2",
        },
    ]
    reactions, avg_abs = compute_earnings_reactions(series, events)
    by_period = {r["period"]: r for r in reactions}

    # BMO on 01-21: T-1 (01-20: 100) -> T (01-21: 110) = +10.0%
    assert by_period["2025Q4"]["pre_date"] == "2026-01-20"
    assert by_period["2025Q4"]["post_date"] == "2026-01-21"
    assert by_period["2025Q4"]["move_1d_pct"] == 10.0

    # AMC on 01-21: T (01-21: 110) -> T+1 (01-22: 121) = +10.0%
    assert by_period["2025Q3"]["pre_date"] == "2026-01-21"
    assert by_period["2025Q3"]["post_date"] == "2026-01-22"
    assert by_period["2025Q3"]["move_1d_pct"] == 10.0

    # Uncertain clock on 01-21: T-1 (01-20: 100) -> T+1 (01-22: 121) = +21.0%
    assert by_period["2025Q2"]["pre_date"] == "2026-01-20"
    assert by_period["2025Q2"]["post_date"] == "2026-01-22"
    assert by_period["2025Q2"]["move_1d_pct"] == 21.0
    assert avg_abs == round((10.0 + 10.0 + 21.0) / 3.0, 2)


def test_market_sqlite_store_roundtrip_and_unmapped_payload(tmp_path: Path):
    db = tmp_path / "market.sqlite3"
    # Read-only helpers degrade cleanly when DB does not exist yet.
    assert read_instrument(db, "missing") is None
    assert read_bars(db, "missing") == []
    assert read_latest_bar_date(db, "missing") is None

    init_market_db(db)
    upsert_instrument(
        db,
        source_key="example",
        market_symbol="EXMP",
        market_exchange="XNYS",
        currency="USD",
        status="ok",
        market_cap=12_500_000_000.0,
        shares_outstanding=100_000_000.0,
        provider="yfinance (EXMP)",
        updated_at="2026-11-30T00:00:00+00:00",
    )
    assert (
        upsert_bars(
            db,
            "example",
            [
                {
                    "trade_date": "2026-11-26",
                    "close_raw": 120.0,
                    "adj_close": 120.0,
                    "volume": 1000.0,
                    "currency": "USD",
                    "provider": "yfinance (EXMP)",
                },
                {
                    "trade_date": "2026-11-27",
                    "close_raw": 125.0,
                    "adj_close": 125.0,
                    "volume": 1500.0,
                    "currency": "USD",
                    "provider": "yfinance (EXMP)",
                },
            ],
        )
        == 2
    )
    assert (
        upsert_corporate_actions(
            db,
            "example",
            [
                {
                    "action_date": "2026-11-27",
                    "kind": "dividend",
                    "value": 0.5,
                    "currency": "USD",
                    "provider": "yfinance (EXMP)",
                }
            ],
        )
        == 1
    )

    inst = read_instrument(db, "example")
    assert inst is not None and inst["market_symbol"] == "EXMP"
    assert "example" in read_all_instruments(db)
    assert read_latest_bar_date(db, "example") == "2026-11-27"
    bars = read_bars(db, "example")
    acts = read_corporate_actions(db, "example")
    payload = build_market_payload(
        source_key="example",
        instrument=inst,
        bars=bars,
        actions=acts,
        events=[],
        range_key="1y",
    )
    assert payload["status"] == "ok"
    assert payload["summary"]["close"] == 125.0
    assert len(payload["markers"]) == 1 and payload["markers"][0]["code"] == "D"

    # Unmapped issuer degrades cleanly.
    unmapped = build_market_payload(
        source_key="private-co",
        instrument=None,
        bars=[],
        actions=[],
        events=[],
    )
    assert unmapped["status"] == "unmapped"
    assert unmapped["series"] == []


def test_mcp_market_data_and_company_brief_enrichment(tmp_path: Path):
    """Verify earnings_market_data and earnings_company_brief read market.sqlite3 cleanly."""
    import asyncio

    from earnings_watch.mcp_server import create, person_context
    from earnings_watch.settings import Settings
    from earnings_watch.store.database import Catalogue, add_person, initialize, sync_holdings

    settings = Settings(data_dir=tmp_path)
    initialize(settings.db)
    add_person(settings.db, "alice")
    src = _source(
        key="example",
        ticker="EXMP",
        name="Example Corp",
        isin="US1234567890",
        sec_cik=123456,
    )
    Catalogue(settings.db).put_source(src)
    sync_holdings(settings.db, "alice", "portfolio", [{"ticker": "EXMP", "exchange": ""}])

    init_market_db(settings.market_db)
    upsert_instrument(
        settings.market_db,
        source_key="example",
        market_symbol="EXMP",
        market_exchange="XNYS",
        currency="USD",
        status="ok",
        market_cap=50_000_000_000.0,
        shares_outstanding=500_000_000.0,
        provider="yfinance (EXMP)",
        updated_at="2026-11-30T00:00:00+00:00",
    )
    upsert_bars(
        settings.market_db,
        "example",
        [
            {
                "trade_date": "2026-11-26",
                "close_raw": 100.0,
                "adj_close": 100.0,
                "volume": 1000.0,
                "currency": "USD",
                "provider": "yfinance (EXMP)",
            },
            {
                "trade_date": "2026-11-27",
                "close_raw": 105.0,
                "adj_close": 105.0,
                "volume": 1200.0,
                "currency": "USD",
                "provider": "yfinance (EXMP)",
            },
        ],
    )

    server = create(settings)
    token = person_context.set("alice")
    try:
        mkt_tool = asyncio.run(server.get_tool("earnings_market_data"))
        brief_tool = asyncio.run(server.get_tool("earnings_company_brief"))
        assert mkt_tool is not None and brief_tool is not None

        mkt = mkt_tool.fn(company="EXMP", period="1y")
        assert mkt["status"] == "ok"
        assert mkt["summary"]["close"] == 105.0
        assert mkt["summary"]["change_1d_pct"] == 5.0

        brief = brief_tool.fn(company="EXMP")
        assert brief["market"]["available"] is True
        assert brief["market"]["summary"]["close"] == 105.0
        assert brief["market"]["summary"]["market_cap"] == 50_000_000_000.0
    finally:
        person_context.reset(token)


def test_split_adjusted_bars_not_double_adjusted_and_legacy_db_rotation(tmp_path: Path):
    """Mutant proofs: split_adjusted bars never double-adjust, legacy DB rotates cleanly, and zero pandas import."""
    import sqlite3
    import subprocess
    import sys

    # 1. Mutant proof: split_adjusted bars + 8:1 split must keep 80.0 (not 10.0).
    bars = [
        {
            "trade_date": "2026-11-19",
            "close_raw": 80.0,
            "adj_close": 80.0,
            "volume": 800.0,
            "basis": "split_adjusted",
        },
        {
            "trade_date": "2026-11-20",
            "close_raw": 80.0,
            "adj_close": 80.0,
            "volume": 800.0,
            "basis": "split_adjusted",
        },
    ]
    actions = [{"action_date": "2026-11-20", "kind": "split", "value": 8.0}]
    series = compute_adjusted_series(bars, actions)
    assert abs(series[0]["split_close"] - 80.0) < 1e-9
    assert abs(series[1]["split_close"] - 80.0) < 1e-9

    # 2. Legacy application_id=0 DB degrades gracefully on read and rotates cleanly on init_market_db.
    legacy = tmp_path / "market.sqlite3"
    conn = sqlite3.connect(str(legacy))
    conn.execute("CREATE TABLE market_bars (source_key TEXT, trade_date TEXT, close_raw REAL)")
    conn.commit()
    conn.close()
    assert read_instrument(legacy, "example") is None
    assert read_bars(legacy, "example") == []
    init_market_db(legacy)
    assert read_all_instruments(legacy) == {}

    # 3. Serve-image zero-pandas guarantee: store.market imports cleanly with pandas/yfinance blocked.
    src_dir = Path(__file__).resolve().parents[1] / "src"
    code = (
        "import sys\n"
        "class _Block:\n"
        "    def find_spec(self, name, path, target=None):\n"
        "        if name.split('.')[0] in {'pandas', 'numpy', 'yfinance', 'exchange_calendars'}:\n"
        "            raise ImportError(f'blocked {name}')\n"
        "sys.meta_path.insert(0, _Block())\n"
        f"sys.path.insert(0, {str(src_dir)!r})\n"
        "import earnings_watch.store.market\n"
        "print('NO_PANDAS_OK')\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "NO_PANDAS_OK" in proc.stdout


def test_read_fx_rate_normalizes_rmb_to_cny(tmp_path: Path):
    """Verify legacy RMB currency codes normalize to ISO CNY on both src and dst."""
    from earnings_watch.store.market import read_fx_rate, upsert_fx_rate

    db = tmp_path / "market.sqlite3"
    init_market_db(db)
    upsert_fx_rate(
        db,
        base_ccy="HKD",
        quote_ccy="CNY",
        rate=0.92,
        trade_date="2026-11-27",
    )

    res_dst = read_fx_rate(db, "HKD", "RMB")
    assert res_dst is not None
    assert abs(res_dst[0] - 0.92) < 1e-9
    assert res_dst[1] == "2026-11-27"

    res_src = read_fx_rate(db, "RMB", "HKD")
    assert res_src is not None
    assert abs(res_src[0] - (1.0 / 0.92)) < 1e-9

    assert read_fx_rate(db, "RMB", "CNY") == (1.0, "")


def _seed_split(db: Path, key: str, providers: tuple[str, str]) -> None:
    init_market_db(db)
    upsert_instrument(
        db,
        source_key=key,
        market_symbol="MIXD.L",
        market_exchange="XLON",
        currency="GBP",
        status="ok",
        market_cap=1_000_000_000.0,
        shares_outstanding=20_000_000.0,
        provider=providers[0],
        updated_at="2026-06-03T00:00:00+00:00",
    )
    upsert_bars(
        db,
        key,
        [
            {
                "trade_date": f"2026-06-0{day}",
                "close_raw": 100.0 if day == 1 and provider == "lse" else 50.0,
                "provider": provider,
                "basis": "unadjusted" if provider == "lse" else "split_adjusted",
            }
            for day, provider in enumerate(providers, 1)
        ],
    )
    upsert_corporate_actions(
        db,
        key,
        [{"action_date": "2026-06-02", "kind": "split", "value": 2.0, "provider": "yfinance"}],
    )


def test_mixed_basis_across_2_for_1_split_never_returns_raw_as_adjusted(tmp_path: Path):
    import pytest

    from earnings_watch.store.market import read_all_bars_checked_for_summary

    db = tmp_path / "market.sqlite3"
    _seed_split(db, "mixed", ("lse", "yfinance"))
    assert read_bars(db, "mixed") == []
    for provider in ("lse", "yfinance"):
        _seed_split(db, provider, (provider, provider))
        bars = read_bars(db, provider)
        assert [b["close_raw"] for b in bars] == [50, 50]
        payload = build_market_payload(
            source_key=provider,
            instrument=read_instrument(db, provider),
            bars=bars,
            actions=read_corporate_actions(db, provider),
            events=[],
        )
        assert [p["close"] for p in payload["series"]] == [50, 50]
        assert payload["summary"]["change_1d_pct"] == 0
    summaries = read_all_bars_checked_for_summary(db, since_date="2026-01-01")
    assert summaries["mixed"].basis_mismatch and not summaries["mixed"].bars
    assert not summaries["lse"].basis_mismatch
    with pytest.raises(ValueError, match="mixed bar bases"):
        compute_adjusted_series(
            [
                {"trade_date": "2026-06-01", "close_raw": 100.0, "basis": "unadjusted"},
                {"trade_date": "2026-06-02", "close_raw": 50.0, "basis": "split_adjusted"},
            ],
            [],
        )


def test_mcp_market_data_reports_adjusted_unavailable_on_mixed_basis(tmp_path: Path):
    """MCP market endpoints surface adjusted_unavailable rather than a false -50% drop."""
    import asyncio

    from earnings_watch.mcp_server import create, person_context
    from earnings_watch.settings import Settings
    from earnings_watch.store.database import Catalogue, add_person, initialize, sync_holdings

    settings = Settings(data_dir=tmp_path)
    initialize(settings.db)
    add_person(settings.db, "alice")
    src = _source(key="mixed-co", ticker="MIXD", name="Mixed Corp", isin="GB0000000001")
    Catalogue(settings.db).put_source(src)
    sync_holdings(settings.db, "alice", "portfolio", [{"ticker": "MIXD", "exchange": ""}])

    _seed_split(settings.market_db, "mixed-co", ("lse", "yfinance"))

    server = create(settings)
    token = person_context.set("alice")
    try:
        mkt_tool = asyncio.run(server.get_tool("earnings_market_data"))
        brief_tool = asyncio.run(server.get_tool("earnings_company_brief"))
        assert mkt_tool is not None and brief_tool is not None

        mkt = mkt_tool.fn(company="MIXD", period="1y")
        assert mkt["status"] == "adjusted_unavailable"
        assert mkt["price_basis"] == "unavailable"
        assert mkt["series"] == []
        assert mkt["summary"]["close"] is None

        brief = brief_tool.fn(company="MIXD")
        assert brief["market"]["available"] is False
        assert brief["market"]["status"] == "adjusted_unavailable"
        assert brief["market"]["price_basis"] == "unavailable"
        assert brief["market"]["summary"]["price_basis"] == "unavailable"
    finally:
        person_context.reset(token)


def test_basis_mismatch_takes_precedence_over_stale_bars():
    bars = [{"trade_date": "2026-06-01", "close_raw": 100.0}]
    summary = build_market_summary(None, bars, [], basis_mismatch=True)
    payload = build_market_payload(
        source_key="mixed", instrument=None, bars=bars, actions=[], events=[], basis_mismatch=True
    )
    assert summary == payload["summary"]
    assert summary and summary["price_basis"] == "unavailable" and summary["close"] is None
    assert payload["status"] == "adjusted_unavailable" and payload["series"] == []
