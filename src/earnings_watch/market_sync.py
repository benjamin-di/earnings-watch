"""Worker-only EOD market-data synchronization backed by `eod-market-data`.

Lazily imports `eod_market_data` and `yfinance` so the read-only `serve` image
never needs pandas or exchange-calendars installed.
"""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .engine.market import normalize_currency_scale, resolve_market_identity
from .model.sources import Source
from .settings import Settings
from .store.database import LibraryReader
from .store.market import (
    MarketCacheError,
    init_market_db,
    read_fx_rate,
    read_latest_bar_date,
    read_upcoming_dividend,
    upsert_bars,
    upsert_corporate_actions,
    upsert_fx_rate,
    upsert_instrument,
    upsert_upcoming_dividend,
)

_FX_SYNC_PAIRS: tuple[tuple[str, str], ...] = (
    ("USD", "EUR"),
    ("USD", "GBP"),
    ("USD", "HKD"),
    ("USD", "CNY"),
    ("USD", "AUD"),
    ("USD", "KRW"),
    ("HKD", "CNY"),
)

log = logging.getLogger(__name__)


def _expected_session(market_exchange: str | None, market_symbol: str) -> date:
    """Resolve latest completed session via `eod_market_data.calendar`, falling back to UTC weekday."""
    try:
        from eod_market_data import calendar as market_calendar

        cal_code = market_exchange or market_calendar.calendar_of("", market_symbol)
        if cal_code:
            return market_calendar.expected_session_for(cal_code)
    except Exception:
        pass
    today = datetime.now(timezone.utc).date()
    # Conservative weekday fallback when venue calendar is unknown.
    cursor = today - timedelta(days=1)
    while cursor.weekday() >= 5:
        cursor -= timedelta(days=1)
    return cursor


def _fetch_fast_snapshot(symbol: str) -> tuple[str | None, float | None, float | None]:
    """Return `(currency, market_cap, shares_outstanding)` from yfinance `fast_info`."""
    try:
        import yfinance as yf

        fi = yf.Ticker(symbol).fast_info
        raw_ccy = fi.get("currency")
        raw_mcap = fi.get("marketCap")
        raw_shares = fi.get("shares")
        mcap_val = (
            float(raw_mcap)
            if raw_mcap is not None and math.isfinite(float(raw_mcap)) and float(raw_mcap) > 0
            else None
        )
        shares_val = (
            float(raw_shares)
            if raw_shares is not None and math.isfinite(float(raw_shares)) and float(raw_shares) > 0
            else None
        )
        return (str(raw_ccy) if raw_ccy else None), mcap_val, shares_val
    except Exception as exc:
        log.debug("yfinance fast_info unavailable for %s: %s", symbol, exc)
        return None, None, None


def _to_iso_date(value: Any) -> str | None:
    if value is None:
        return None
    try:
        if isinstance(value, datetime):
            iso = value.date().isoformat()
            return iso if len(iso) == 10 else None
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, str):
            raw = value.strip()
            if len(raw) >= 10:
                return date.fromisoformat(raw[:10]).isoformat()
    except (ValueError, TypeError):
        return None
    return None


def _fetch_upcoming_us_dividend(symbol: str) -> tuple[str | None, str | None]:
    """Return `(ex_date, pay_date)` ISO strings from yfinance `calendar` for US listings."""
    try:
        import yfinance as yf

        cal = yf.Ticker(symbol).calendar
        if not isinstance(cal, Mapping):
            return None, None
        ex_date = _to_iso_date(cal.get("Ex-Dividend Date"))
        pay_date = _to_iso_date(cal.get("Dividend Date"))
        return ex_date, pay_date
    except Exception as exc:
        log.debug("yfinance calendar unavailable for %s: %s", symbol, exc)
        return None, None


def _sync_single_source(
    settings: Settings,
    source: Source,
    *,
    backfill_years: int = 5,
    force: bool = False,
) -> dict[str, Any]:
    from eod_market_data import ReadStore
    from eod_market_data.providers import twelvedata as td_provider
    from eod_market_data.sources.base import FetchTarget, FetchTask
    from eod_market_data.sources.yfinance import YFinanceSource

    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    symbol, mic = resolve_market_identity(source)
    if not symbol:
        upsert_instrument(
            settings.market_db,
            source_key=source.key,
            market_symbol="",
            market_exchange=source.market_exchange or source.exchange or "",
            currency="",
            status="unmapped",
            market_cap=None,
            shares_outstanding=None,
            provider="",
            updated_at=now_iso,
        )
        return {"source_key": source.key, "status": "unmapped", "bars_upserted": 0}

    expected = _expected_session(mic, symbol)
    latest_existing = read_latest_bar_date(settings.market_db, source.key)
    if not force and latest_existing and latest_existing >= expected.isoformat():
        # Still refresh US upcoming dividend calendar once per UTC day even when bars are fresh.
        if "." not in symbol:
            existing_up = read_upcoming_dividend(settings.market_db, source.key)
            if existing_up is None or str(existing_up.get("updated_at") or "")[:10] < now_iso[:10]:
                up_ex, up_pay = _fetch_upcoming_us_dividend(symbol)
                if up_ex or up_pay:
                    upsert_upcoming_dividend(
                        settings.market_db,
                        source_key=source.key,
                        ex_date=up_ex,
                        pay_date=up_pay,
                        provider=f"yfinance ({symbol})",
                        updated_at=now_iso,
                    )
        return {
            "source_key": source.key,
            "symbol": symbol,
            "status": "fresh",
            "latest": latest_existing,
            "bars_upserted": 0,
        }

    if latest_existing and not force:
        start = date.fromisoformat(latest_existing) - timedelta(days=7)
    else:
        start = expected - timedelta(days=365 * backfill_years)

    raw_ccy, raw_mcap, shares = _fetch_fast_snapshot(symbol)
    norm_ccy, _, norm_mcap = normalize_currency_scale(raw_ccy, None, raw_mcap)
    quote_divisor = 100.0 if (raw_ccy or "").strip() in {"GBp", "GBX", "GBx"} else 1.0

    # Propagate earliest stored bar date so YFinanceSource replaces full history on split detection.
    cfg: dict[str, Any] = {"quote_divisor": quote_divisor}
    if settings.market_db.is_file():
        try:
            cov = ReadStore.open(settings.market_db).coverage(source.key, provider="yfinance")
            if cov.get("min_date"):
                cfg["history_start"] = cov["min_date"]
        except Exception:
            pass

    yf_src = YFinanceSource()
    tgt = FetchTarget(source.key, symbol, mic=mic, currency=norm_ccy, config=cfg)
    batch = yf_src.fetch(FetchTask("yfinance", (tgt,), start, expected))

    provider_label = f"yfinance ({symbol})"
    bars_to_write: list[dict[str, Any]] = [
        {
            "trade_date": b.trade_date.isoformat(),
            "open": b.open,
            "high": b.high,
            "low": b.low,
            "close_raw": b.close,
            "adj_close": b.close,
            "volume": b.volume if b.volume is not None else 0.0,
            "currency": norm_ccy,
            "provider": provider_label,
            "basis": b.basis,
        }
        for b in batch.bars
    ]
    actions_to_write: list[dict[str, Any]] = [
        {
            "action_date": a.action_date.isoformat(),
            "kind": a.kind,
            "value": (a.ratio_num / a.ratio_den)
            if (a.kind == "split" and a.ratio_num and a.ratio_den)
            else (a.amount or 0.0),
            "currency": a.currency or norm_ccy,
            "provider": provider_label,
            "unit_basis": a.unit_basis,
        }
        for a in batch.actions
    ]

    # Optional US gap-fill via Twelve Data when key is configured and latest session is missing.
    have_dates = {b["trade_date"] for b in bars_to_write}
    if (
        expected.isoformat() not in have_dates
        and norm_ccy in {"USD", ""}
        and "." not in symbol
        and os.environ.get("TWELVEDATA_API_KEY")
    ):
        td_df = td_provider.fetch_twelvedata(symbol, expected - timedelta(days=5), expected)
        if td_df is not None and len(td_df) > 0:
            for trade_dt, row in td_df.iterrows():
                ds = trade_dt.isoformat()
                if ds in have_dates:
                    continue
                close_val = float(row["Close"])
                if not math.isfinite(close_val) or close_val <= 0:
                    continue
                bars_to_write.append(
                    {
                        "trade_date": ds,
                        "close_raw": close_val,
                        "adj_close": close_val,
                        "volume": float(row.get("Volume") or 0.0),
                        "currency": norm_ccy or "USD",
                        "provider": f"twelvedata ({symbol})",
                        "basis": "split_adjusted",
                    }
                )
                have_dates.add(ds)

    upserted_bars = upsert_bars(
        settings.market_db, source.key, bars_to_write, replace_windows=batch.replace_windows
    )
    upserted_actions = upsert_corporate_actions(settings.market_db, source.key, actions_to_write)
    if norm_ccy == "USD" and "." not in symbol:
        ex_date, pay_date = _fetch_upcoming_us_dividend(symbol)
        if ex_date or pay_date:
            upsert_upcoming_dividend(
                settings.market_db,
                source_key=source.key,
                ex_date=ex_date,
                pay_date=pay_date,
                provider=provider_label,
                updated_at=now_iso,
            )
    final_status = "ok" if (upserted_bars > 0 or latest_existing) else "error"
    upsert_instrument(
        settings.market_db,
        source_key=source.key,
        market_symbol=symbol,
        market_exchange=mic or "",
        currency=norm_ccy,
        status=final_status,
        market_cap=norm_mcap,
        shares_outstanding=shares,
        provider=provider_label,
        updated_at=now_iso,
    )
    return {
        "source_key": source.key,
        "symbol": symbol,
        "exchange": mic or "",
        "status": final_status,
        "bars_upserted": upserted_bars,
        "actions_upserted": upserted_actions,
    }


def _sync_fx_rates(settings: Settings) -> int:
    """Best-effort sync of major FX pairs for cross-currency EV conversion."""
    synced = 0
    try:
        import yfinance as yf
    except Exception:
        return 0
    today_iso = datetime.now(timezone.utc).date().isoformat()
    for base, quote in _FX_SYNC_PAIRS:
        known = read_fx_rate(settings.market_db, base, quote)
        if known is not None and known[1] == today_iso:
            continue
        try:
            fi = yf.Ticker(f"{base}{quote}=X").fast_info
            last_price = fi.get("lastPrice") or fi.get("previousClose")
            if (
                last_price is not None
                and math.isfinite(float(last_price))
                and float(last_price) > 0
            ):
                upsert_fx_rate(
                    settings.market_db,
                    base_ccy=base,
                    quote_ccy=quote,
                    rate=float(last_price),
                    trade_date=today_iso,
                )
                synced += 1
        except MarketCacheError:
            raise
        except Exception as exc:
            log.debug("FX sync failed for %s/%s: %s", base, quote, exc)
    return synced


def sync_market_data(
    settings: Settings,
    *,
    source_keys: list[str] | None = None,
    backfill_years: int = 5,
    force: bool = False,
) -> dict[str, Any]:
    """Synchronize EOD market data for all active tracked sources into `settings.market_db`."""
    init_market_db(settings.market_db)
    reader = LibraryReader(settings.db)
    sources = reader.sources()
    if source_keys:
        wanted = {k.strip() for k in source_keys if k.strip()}
        sources = [s for s in sources if s.key in wanted or s.ticker in wanted]

    # First, and also when only some companies are asked for: the scheduled job always names them.
    fx_synced = _sync_fx_rates(settings)
    results: list[dict[str, Any]] = []
    counts = {"ok": 0, "fresh": 0, "unmapped": 0, "error": 0}
    for src in sources:
        try:
            item = _sync_single_source(settings, src, backfill_years=backfill_years, force=force)
        except MarketCacheError:
            raise
        except Exception as exc:
            log.warning("market_sync failed for %s: %s", src.key, exc)
            item = {"source_key": src.key, "status": "error", "error": str(exc)}
        st = str(item.get("status") or "error")
        counts[st] = counts.get(st, 0) + 1
        results.append(item)
    return {
        "database": str(settings.market_db),
        "total": len(results),
        "counts": counts,
        "fx_synced": fx_synced,
        "items": results,
    }
