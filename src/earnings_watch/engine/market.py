"""Pure market-data calculations: currency scaling, total-return adjustment, and earnings reactions.

No network, filesystem, or SQLite imports — enforced by `scripts/check-boundaries.py`.
"""

from __future__ import annotations

import bisect
import math
import re
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..model.sources import Source

_BARE_US_TICKER_RE = re.compile(r"^[A-Z]{1,5}(?:[.-][A-Z])?$")

_RANGE_DAYS: dict[str, int | None] = {
    "1y": 365,
    "3y": 365 * 3,
    "5y": 365 * 5,
    "max": None,
}

_MAX_CHART_POINTS = 320


def normalize_currency_scale(
    currency: str | None,
    price: float | None,
    market_cap: float | None = None,
) -> tuple[str, float | None, float | None]:
    """Normalize pence-quoted currencies (`GBp` / `GBX`) to major units (`GBP`).

    Both `price` and `market_cap` are divided by 100 because Yahoo Finance's
    `fast_info.marketCap` on LSE listings is also returned in GBp.
    """
    raw_ccy = (currency or "").strip()
    if raw_ccy in {"GBp", "GBX", "GBx"}:
        norm_price = (price / 100.0) if (price is not None and math.isfinite(price)) else None
        norm_mcap = (
            (market_cap / 100.0) if (market_cap is not None and math.isfinite(market_cap)) else None
        )
        return "GBP", norm_price, norm_mcap
    norm_ccy = raw_ccy.upper()
    norm_price = price if (price is not None and math.isfinite(price)) else None
    norm_mcap = market_cap if (market_cap is not None and math.isfinite(market_cap)) else None
    return norm_ccy, norm_price, norm_mcap


def resolve_market_identity(source: Source) -> tuple[str | None, str | None]:
    """Return `(market_symbol, market_exchange)` for unambiguous issuers, else `(None, None)`.

    Never guesses from `source.isin` alone because bond/AT1 or GDR ISINs can be
    attached to an issuer whose primary equity trades on a different venue.
    """
    if source.market_symbol:
        return source.market_symbol.strip(), (source.market_exchange or source.exchange or None)

    ticker = (source.ticker or "").strip()
    exchange = (source.exchange or "").strip().upper()

    # Unambiguous XHKG listing when hkex_stock_id is set or exchange == XHKG.
    if (source.hkex_stock_id or exchange == "XHKG") and ticker.isdigit():
        suffix = "HK"
        return f"{int(ticker):04d}.{suffix}", "XHKG"

    # Unambiguous US equity: SEC CIK + bare US-style ticker with either an explicit US MIC
    # (when not a bond XS ISIN) or a US-prefixed ISIN when exchange is omitted.
    isin = (source.isin or "").strip().upper()
    us_mics = {"XNYS", "XNAS", "ARCX", "XASE", "BATS"}
    if (
        source.sec_cik is not None
        and _BARE_US_TICKER_RE.fullmatch(ticker)
        and (
            (exchange in us_mics and not isin.startswith("XS"))
            or (exchange == "" and isin.startswith("US"))
        )
    ):
        return ticker, (exchange or "XNYS")

    # Unambiguous Australian listing when exchange is explicitly XASX.
    if exchange == "XASX" and _BARE_US_TICKER_RE.fullmatch(ticker):
        return f"{ticker}.AX", "XASX"

    return None, None


def compute_adjusted_series(
    bars: list[dict[str, Any]],
    actions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return chronologically sorted bars with split- and dividend-adjusted `tr_close` and `split_close`.

    `split_close` adjusts historical raw closes for subsequent stock splits so price
    charts and 52W ranges stay continuous across splits (e.g. 8:1).
    `tr_close` additionally reinvests cash dividends on ex-date for total return.
    """
    if not bars:
        return []
    ordered = sorted(bars, key=lambda b: str(b["trade_date"]))
    splits_by_date: dict[str, float] = {}
    divs_by_date: dict[str, float] = {}
    for act in actions:
        adate = str(act.get("action_date") or "")
        kind = str(act.get("kind") or "")
        val = float(act.get("value") or 0.0)
        if not adate or not math.isfinite(val) or val <= 0:
            continue
        if kind == "split":
            splits_by_date[adate] = splits_by_date.get(adate, 1.0) * val
        elif kind == "dividend":
            divs_by_date[adate] = divs_by_date.get(adate, 0.0) + val

    n = len(ordered)
    split_factors = [1.0] * n
    tr_factors = [1.0] * n

    # Walk backwards from most recent bar so the latest bar has factor == 1.0.
    # Only apply split ratios when bars are unadjusted (split_adjusted bars from
    # ReadStore/yfinance are already expressed in post-split share units).
    explicit_bases = {str(b.get("basis") or "unadjusted") for b in ordered}
    if len(explicit_bases) > 1:
        raise ValueError(
            f"Cannot compute adjusted series from mixed bar bases: {sorted(explicit_bases)}"
        )
    already_split_adjusted = all(b.get("basis") == "split_adjusted" for b in ordered)
    cum_split = 1.0
    cum_tr = 1.0
    for i in range(n - 1, -1, -1):
        split_factors[i] = cum_split
        tr_factors[i] = cum_tr
        d = str(ordered[i]["trade_date"])
        # Actions effective on date `d` apply to all dates strictly BEFORE `d`.
        split_ratio = splits_by_date.get(d)
        if not already_split_adjusted and split_ratio and split_ratio > 0:
            cum_split *= split_ratio
            cum_tr *= split_ratio
        div_amt = divs_by_date.get(d)
        if div_amt and div_amt > 0 and i > 0:
            prev_raw = float(ordered[i - 1]["close_raw"])
            if prev_raw > div_amt and prev_raw > 0:
                # Reinvestment adjustment: prior closes scale down by (prev_raw - div) / prev_raw.
                cum_tr *= prev_raw / (prev_raw - div_amt)

    out: list[dict[str, Any]] = []
    for i, b in enumerate(ordered):
        raw = float(b["close_raw"])
        out.append(
            {
                **b,
                "split_close": raw / split_factors[i] if split_factors[i] else raw,
                "tr_close": raw / tr_factors[i] if tr_factors[i] else raw,
            }
        )
    return out


def _pct_change(old: float | None, new: float | None) -> float | None:
    if old is None or new is None or old <= 0 or not (math.isfinite(old) and math.isfinite(new)):
        return None
    return round(((new / old) - 1.0) * 100.0, 2)


def _bar_on_or_before(
    series: list[dict[str, Any]], dates: list[str], target_iso: str
) -> dict[str, Any] | None:
    idx = bisect.bisect_right(dates, target_iso) - 1
    if idx < 0:
        return None
    return series[idx]


def compute_returns_and_range(
    series: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute 1D, 1M, YTD, 1Y total returns and 52-week split-adjusted range."""
    if not series:
        return {
            "as_of": None,
            "close": None,
            "change_1d_pct": None,
            "change_1m_pct": None,
            "change_ytd_pct": None,
            "change_1y_pct": None,
            "high_52w": None,
            "low_52w": None,
            "range_52w_pct": None,
        }
    dates = [str(b["trade_date"]) for b in series]
    latest = series[-1]
    latest_date = date.fromisoformat(str(latest["trade_date"]))
    latest_tr = float(latest["tr_close"])
    latest_split = float(latest["split_close"])

    prev_1d = series[-2] if len(series) >= 2 else None
    ref_1m = _bar_on_or_before(series, dates, (latest_date - timedelta(days=30)).isoformat())
    ref_ytd = _bar_on_or_before(series, dates, date(latest_date.year - 1, 12, 31).isoformat())
    ref_1y = _bar_on_or_before(series, dates, (latest_date - timedelta(days=365)).isoformat())

    cutoff_52w = (latest_date - timedelta(days=365)).isoformat()
    start_52w = bisect.bisect_left(dates, cutoff_52w)
    window_52w = [float(b["split_close"]) for b in series[start_52w:]]
    high_52w = max(window_52w) if window_52w else None
    low_52w = min(window_52w) if window_52w else None
    range_pct: float | None = None
    if high_52w is not None and low_52w is not None:
        if high_52w > low_52w:
            range_pct = round(
                max(0.0, min(100.0, ((latest_split - low_52w) / (high_52w - low_52w)) * 100.0)),
                1,
            )
        else:
            range_pct = 50.0

    return {
        "as_of": str(latest["trade_date"]),
        "close": round(float(latest["close_raw"]), 4),
        "change_1d_pct": _pct_change(float(prev_1d["tr_close"]), latest_tr) if prev_1d else None,
        "change_1m_pct": _pct_change(float(ref_1m["tr_close"]), latest_tr) if ref_1m else None,
        "change_ytd_pct": _pct_change(float(ref_ytd["tr_close"]), latest_tr) if ref_ytd else None,
        "change_1y_pct": _pct_change(float(ref_1y["tr_close"]), latest_tr) if ref_1y else None,
        "high_52w": round(high_52w, 4) if high_52w is not None else None,
        "low_52w": round(low_52w, 4) if low_52w is not None else None,
        "range_52w_pct": range_pct,
    }


# Regular session per listing venue: IANA zone, open, close (minutes after local midnight).
_US_SESSION = ("America/New_York", 9 * 60 + 30, 16 * 60)
_SESSIONS: dict[str, tuple[str, int, int]] = {
    **dict.fromkeys(("XNYS", "XNAS", "ARCX", "XASE", "BATS"), _US_SESSION),
    "XLON": ("Europe/London", 8 * 60, 16 * 60 + 30),
    "XETR": ("Europe/Berlin", 9 * 60, 17 * 60 + 30),
    "XPAR": ("Europe/Paris", 9 * 60, 17 * 60 + 30),
    "XAMS": ("Europe/Amsterdam", 9 * 60, 17 * 60 + 30),
    "XMIL": ("Europe/Rome", 9 * 60, 17 * 60 + 30),
    "MTAA": ("Europe/Rome", 9 * 60, 17 * 60 + 30),
    "XLIS": ("Europe/Lisbon", 8 * 60, 16 * 60 + 30),
    "XWBO": ("Europe/Vienna", 9 * 60, 17 * 60 + 30),
    "XATH": ("Europe/Athens", 10 * 60 + 15, 17 * 60 + 20),
    "ASEX": ("Europe/Athens", 10 * 60 + 15, 17 * 60 + 20),
    "XHKG": ("Asia/Hong_Kong", 9 * 60 + 30, 16 * 60),
    "XASX": ("Australia/Sydney", 10 * 60, 16 * 60),
}


def _session_position(moment: datetime, exchange: str) -> str:
    """Place an aware instant against the venue's regular session of its own local day."""
    session = _SESSIONS.get(exchange)
    if session is None:
        return "uncertain"
    zone, opens, closes = session
    local = moment.astimezone(ZoneInfo(zone))
    minute = local.hour * 60 + local.minute
    return "BMO" if minute < opens else "AMC" if minute >= closes else "DURING"


def _event_clock(ev: Mapping[str, Any]) -> datetime | None:
    raw, zone = str(ev.get("release_time") or ""), str(ev.get("release_tz") or "")
    if not raw or not zone:
        return None
    try:
        return datetime.fromisoformat(f"{ev['date']}T{raw}").replace(tzinfo=ZoneInfo(zone))
    except (KeyError, ValueError, ZoneInfoNotFoundError):
        return None


def _venue_day(ev: Mapping[str, Any], exchange: str) -> str:
    """Date of the release on the venue's own calendar; 06:00 in Hong Kong is still yesterday
    in New York."""
    clock = _event_clock(ev)
    if clock is None or exchange not in _SESSIONS:
        return str(ev["date"])
    return str(clock.astimezone(ZoneInfo(_SESSIONS[exchange][0])).date())


def _classify_event_timing(
    ev: Mapping[str, Any],
    *,
    exchange: str = "",
    filed_at: str = "",
    call: Mapping[str, Any] | None = None,
) -> str:
    """Return `BMO`, `AMC`, `DURING` or `uncertain` from evidence about the release itself.

    `filed_at` is when the regulator accepted the results filing. Issuers never publish after
    it, so acceptance before the open proves BMO. Acceptance after the close only suggests AMC;
    a results call that also starts after the close confirms it.
    """
    # "Before the market opens" refers to the issuer's home market; a clock is unambiguous.
    clock = _event_clock(ev)
    if clock is not None and exchange in _SESSIONS:
        return _session_position(clock, exchange)
    hint = str(ev.get("time_hint") or "").strip().upper()
    if hint in ("BMO", "AMC", "DURING"):
        return hint
    if clock is not None:
        return "BMO" if clock.hour < 12 else "AMC" if clock.hour >= 15 else "uncertain"
    try:
        accepted = datetime.fromisoformat(filed_at.replace("Z", "+00:00")) if filed_at else None
    except ValueError:
        accepted = None
    if accepted is None or accepted.tzinfo is None or exchange not in _SESSIONS:
        return "uncertain"
    if str(accepted.astimezone(ZoneInfo(_SESSIONS[exchange][0])).date()) != str(ev.get("date")):
        return "uncertain"
    position = _session_position(accepted, exchange)
    if position == "BMO":
        return "BMO"
    call_clock = _event_clock(call) if call is not None else None
    if position == "AMC" and call_clock is not None:
        if _session_position(call_clock, exchange) == "AMC":
            return "AMC"
    return "uncertain"


def compute_earnings_reactions(
    series: list[dict[str, Any]],
    events: list[dict[str, Any]],
    *,
    limit: int = 12,
    exchange: str = "",
    release_times: Mapping[str, str] | None = None,
) -> tuple[list[dict[str, Any]], float | None]:
    """Compute BMO/AMC-aware 1D, 5D, and 30D post-earnings moves for past earnings events."""
    if not series or not events:
        return [], None
    dates = [str(b["trade_date"]) for b in series]
    latest_bar_date = dates[-1]

    earnings_events = [
        ev
        for ev in events
        if str(ev.get("type") or "") == "earnings"
        and str(ev.get("date") or "")
        and str(ev.get("date") or "") <= latest_bar_date
    ]
    calls = {
        (str(ev.get("issuer_key") or ""), str(ev.get("period") or "")): ev
        for ev in events
        if str(ev.get("type") or "") == "earnings-call"
    }
    earnings_events.sort(key=lambda e: str(e.get("date") or ""), reverse=True)

    reactions: list[dict[str, Any]] = []
    abs_1d: list[float] = []

    for ev in earnings_events[:limit]:
        ev_date = str(ev["date"])
        venue_day = _venue_day(ev, exchange)
        timing = _classify_event_timing(
            ev,
            exchange=exchange,
            filed_at=str((release_times or {}).get(str(ev.get("id") or "")) or ""),
            call=calls.get((str(ev.get("issuer_key") or ""), str(ev.get("period") or ""))),
        )

        # Find index of first trading session on or after the release.
        idx_on_or_after = bisect.bisect_left(dates, venue_day)
        if idx_on_or_after >= len(dates):
            continue
        is_trading_day = dates[idx_on_or_after] == venue_day

        if timing in ("BMO", "DURING"):
            # Pre-close is strictly before ev_date; reaction close is first trading day >= ev_date.
            base_idx = idx_on_or_after - 1
            react_idx = idx_on_or_after
            window_label = f"{timing} (T-1 → T)"
        elif timing == "AMC":
            if is_trading_day:
                base_idx = idx_on_or_after
                react_idx = idx_on_or_after + 1
            else:
                # Released after close on a non-trading day: prior close → next session close.
                base_idx = idx_on_or_after - 1
                react_idx = idx_on_or_after
            window_label = "AMC (T → T+1)"
        else:
            # Uncertain/all-day clock: span pre-event close through post-event close.
            base_idx = idx_on_or_after - 1
            react_idx = (idx_on_or_after + 1) if is_trading_day else idx_on_or_after
            window_label = "2D window (T-1 → T+1)"

        if base_idx < 0 or react_idx >= len(series):
            continue

        base_bar = series[base_idx]
        react_bar = series[react_idx]
        base_tr = float(base_bar["tr_close"])
        move_1d = _pct_change(base_tr, float(react_bar["tr_close"]))

        idx_5d = min(react_idx + 4, len(series) - 1) if react_idx + 4 < len(series) else None
        idx_30d = min(react_idx + 20, len(series) - 1) if react_idx + 20 < len(series) else None
        move_5d = (
            _pct_change(base_tr, float(series[idx_5d]["tr_close"])) if idx_5d is not None else None
        )
        move_30d = (
            _pct_change(base_tr, float(series[idx_30d]["tr_close"]))
            if idx_30d is not None
            else None
        )

        if move_1d is not None:
            abs_1d.append(abs(move_1d))

        reactions.append(
            {
                "event_id": str(ev.get("id") or ""),
                "date": ev_date,
                "period": str(ev.get("period") or ""),
                "timing": timing,
                "window": window_label,
                "pre_date": str(base_bar["trade_date"]),
                "post_date": str(react_bar["trade_date"]),
                "pre_close": round(float(base_bar["split_close"]), 4),
                "post_close": round(float(react_bar["split_close"]), 4),
                "move_1d_pct": move_1d,
                "drift_5d_pct": move_5d,
                "drift_30d_pct": move_30d,
            }
        )

    avg_abs = round(sum(abs_1d) / len(abs_1d), 2) if abs_1d else None
    return reactions, avg_abs


def _downsample_points(
    points: list[dict[str, Any]], max_points: int = _MAX_CHART_POINTS
) -> list[dict[str, Any]]:
    if len(points) <= max_points:
        return points
    step = (len(points) - 1) / (max_points - 1)
    indices = {0, len(points) - 1}
    for i in range(1, max_points - 1):
        indices.add(int(round(i * step)))
    return [points[i] for i in sorted(indices)]


def build_market_summary(
    instrument: dict[str, Any] | None,
    bars: list[dict[str, Any]],
    actions: list[dict[str, Any]],
    *,
    basis_mismatch: bool = False,
) -> dict[str, Any] | None:
    """Compact market snapshot for `/api/companies` and `earnings_company_brief`."""
    if instrument is None and not bars and not basis_mismatch:
        return None
    status = str((instrument or {}).get("status") or ("ok" if bars else "unmapped"))
    if basis_mismatch or not bars:
        return {
            "status": "adjusted_unavailable" if basis_mismatch else status,
            "price_basis": "unavailable" if basis_mismatch else None,
            "market_symbol": (instrument or {}).get("market_symbol") or None,
            "market_exchange": (instrument or {}).get("market_exchange") or None,
            "currency": (instrument or {}).get("currency") or None,
            "close": None,
            "as_of": None,
            "change_1d_pct": None,
            "change_ytd_pct": None,
            "ttm_dividend": None,
            "ttm_yield_pct": None,
            "market_cap": (instrument or {}).get("market_cap"),
            "provider": (instrument or {}).get("provider") or None,
        }
    series = compute_adjusted_series(bars, actions)
    metrics = compute_returns_and_range(series)
    currency = str((instrument or {}).get("currency") or series[-1].get("currency") or "")
    provider = str(series[-1].get("provider") or (instrument or {}).get("provider") or "")

    latest_date = date.fromisoformat(str(series[-1]["trade_date"]))
    cutoff_date = latest_date - timedelta(days=365)
    ttm_div_events: list[tuple[date, float]] = []
    for act in actions:
        if str(act.get("kind") or "") != "dividend":
            continue
        adate_raw = str(act.get("action_date") or "").strip()
        if not adate_raw:
            continue
        try:
            adate = date.fromisoformat(adate_raw)
        except ValueError:
            continue
        if not (cutoff_date < adate <= latest_date):
            continue
        val = float(act.get("value") or 0.0)
        if math.isfinite(val) and val > 0:
            ttm_div_events.append((adate, val))
    ttm_div_events.sort(key=lambda item: item[0])
    # Calendar-shift guard: if an annual/semi-annual/quarterly ex-date shifts a few days
    # earlier year-over-year, a naive 365-day window captures both last year's and this
    # year's payout (2 instead of 1, 3 instead of 2, or 5 instead of 4 spanning >= 340 days).
    if (
        len(ttm_div_events) in (2, 3, 5)
        and (ttm_div_events[-1][0] - ttm_div_events[0][0]).days >= 340
    ):
        ttm_div_events = ttm_div_events[1:]
    ttm_divs = [val for _, val in ttm_div_events]
    ttm_dividend: float | None = round(sum(ttm_divs), 4) if ttm_divs else None
    close_val = metrics["close"]
    ttm_yield_pct: float | None = (
        round((ttm_dividend / close_val) * 100.0, 2)
        if (ttm_dividend is not None and close_val is not None and close_val > 0)
        else None
    )

    return {
        "status": status,
        "price_basis": "split_adjusted",
        "market_symbol": (instrument or {}).get("market_symbol") or None,
        "market_exchange": (instrument or {}).get("market_exchange") or None,
        "currency": currency or None,
        "close": metrics["close"],
        "as_of": metrics["as_of"],
        "change_1d_pct": metrics["change_1d_pct"],
        "change_1m_pct": metrics["change_1m_pct"],
        "change_ytd_pct": metrics["change_ytd_pct"],
        "change_1y_pct": metrics["change_1y_pct"],
        "high_52w": metrics["high_52w"],
        "low_52w": metrics["low_52w"],
        "range_52w_pct": metrics["range_52w_pct"],
        "ttm_dividend": ttm_dividend,
        "ttm_yield_pct": ttm_yield_pct,
        "market_cap": (instrument or {}).get("market_cap"),
        "provider": provider or None,
    }


def build_market_payload(
    *,
    source_key: str,
    instrument: dict[str, Any] | None,
    bars: list[dict[str, Any]],
    actions: list[dict[str, Any]],
    events: list[dict[str, Any]],
    range_key: str = "1y",
    release_times: Mapping[str, str] | None = None,
    basis_mismatch: bool = False,
) -> dict[str, Any]:
    """Build full JSON payload for `GET /api/companies/{source_key}/market`."""
    clean_range = range_key.strip().lower()
    if clean_range not in _RANGE_DAYS:
        clean_range = "1y"

    if basis_mismatch or not bars:
        status = str((instrument or {}).get("status") or "unmapped")
        return {
            "source_key": source_key,
            "status": "adjusted_unavailable" if basis_mismatch else status,
            "price_basis": "unavailable" if basis_mismatch else None,
            "range": clean_range,
            "instrument": instrument,
            "summary": build_market_summary(instrument, [], [], basis_mismatch=basis_mismatch),
            "series": [],
            "markers": [],
            "reactions": [],
            "avg_abs_earnings_move_pct": None,
        }

    series = compute_adjusted_series(bars, actions)
    summary = build_market_summary(instrument, bars, actions)
    reactions, avg_abs = compute_earnings_reactions(
        series,
        events,
        limit=12,
        exchange=str((instrument or {}).get("market_exchange") or ""),
        release_times=release_times,
    )

    dates = [str(b["trade_date"]) for b in series]
    latest_date = date.fromisoformat(dates[-1])
    days_back = _RANGE_DAYS[clean_range]
    if days_back is not None:
        cutoff = (latest_date - timedelta(days=days_back)).isoformat()
        start_idx = bisect.bisect_left(dates, cutoff)
    else:
        start_idx = 0
    window = series[start_idx:]
    min_date = str(window[0]["trade_date"]) if window else dates[0]

    chart_points = _downsample_points(
        [
            {
                "date": str(b["trade_date"]),
                "close": round(float(b["split_close"]), 4),
                "raw_close": round(float(b["close_raw"]), 4),
                "volume": float(b.get("volume") or 0.0),
            }
            for b in window
        ]
    )

    # Build verified event & corporate-action markers within the visible window.
    reaction_by_date = {r["date"]: r for r in reactions}
    markers: list[dict[str, Any]] = []
    for ev in events:
        if str(ev.get("type") or "") != "earnings":
            continue
        ev_date = str(ev.get("date") or "")
        if not ev_date or ev_date < min_date or ev_date > dates[-1]:
            continue
        r = reaction_by_date.get(ev_date)
        markers.append(
            {
                "kind": "earnings",
                "code": "E",
                "date": ev_date,
                "label": str(ev.get("period") or "Earnings"),
                "move_1d_pct": r["move_1d_pct"] if r else None,
                "event_id": str(ev.get("id") or ""),
            }
        )
    for act in actions:
        adate = str(act.get("action_date") or "")
        if not adate or adate < min_date or adate > dates[-1]:
            continue
        kind = str(act.get("kind") or "")
        val = float(act.get("value") or 0.0)
        if kind == "split":
            markers.append(
                {
                    "kind": "split",
                    "code": "S",
                    "date": adate,
                    "label": f"Split {val:g}:1",
                    "value": val,
                }
            )
        elif kind == "dividend":
            markers.append(
                {
                    "kind": "dividend",
                    "code": "D",
                    "date": adate,
                    "label": f"Div {val:g}",
                    "value": val,
                }
            )
    markers.sort(key=lambda m: (str(m["date"]), str(m["code"])))

    return {
        "source_key": source_key,
        "status": "ok",
        "price_basis": "split_adjusted",
        "range": clean_range,
        "instrument": {
            "market_symbol": (instrument or {}).get("market_symbol"),
            "market_exchange": (instrument or {}).get("market_exchange"),
            "currency": (summary or {}).get("currency"),
            "provider": (summary or {}).get("provider"),
            "updated_at": (instrument or {}).get("updated_at"),
        },
        "summary": summary,
        "series": chart_points,
        "markers": markers,
        "reactions": reactions,
        "avg_abs_earnings_move_pct": avg_abs,
    }
