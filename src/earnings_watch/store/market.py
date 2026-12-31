"""Public-only EOD market-data SQLite store (`/data/market.sqlite3`) backed by `eod-market-data` MarketDB.

Strictly separated from personal holdings/portfolio state. Serving code reads
this database in read-only mode (zero pandas/yfinance deps; degrades cleanly
when absent or uninitialized); worker sync owns all writes.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

from eod_market_data import (
    Bar,
    BasisMismatchError,
    Batch,
    CorporateAction,
    IngestResult,
    Instrument,
    MarketDataError,
    MarketDB,
    Point,
    ReadStore,
    ReplaceWindow,
    SnapshotError,
)
from eod_market_data.schema import APPLICATION_ID, verify_readable_schema

from ..errors import EarningsError

DEFAULT_BAR_POLICY = ["manual", "lse", "euronext", "hkex", "nasdaq", "twelvedata", "yfinance"]

_CONFLICT_MESSAGE = (
    "Cannot safely open the market cache. Preserve the database and journal files "
    "and inspect a copy before retrying."
)

# SQLite stores the original definitions without IF NOT EXISTS. Match the
# entire catalog, including checks and index predicates, before adopting a
# database that has no application ID. Version 0.29 added the dividend table.
_LEGACY_028 = {
    """CREATE TABLE market_instruments (
    source_key TEXT PRIMARY KEY,
    market_symbol TEXT NOT NULL DEFAULT '',
    market_exchange TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'unmapped',
    market_cap REAL,
    shares_outstanding REAL,
    provider TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
)""",
    """CREATE TABLE market_bars (
    source_key TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    close_raw REAL NOT NULL,
    adj_close REAL NOT NULL,
    volume REAL NOT NULL DEFAULT 0.0,
    currency TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (source_key, trade_date)
)""",
    """CREATE INDEX idx_market_bars_source_date
    ON market_bars(source_key, trade_date DESC)""",
    """CREATE TABLE market_corporate_actions (
    source_key TEXT NOT NULL,
    action_date TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('split', 'dividend')),
    value REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (source_key, action_date, kind)
)""",
    """CREATE INDEX idx_market_actions_source_date
    ON market_corporate_actions(source_key, action_date DESC)""",
}
_LEGACY_029 = _LEGACY_028 | {
    """CREATE TABLE market_upcoming_dividends (
    source_key TEXT NOT NULL,
    ex_date TEXT,
    pay_date TEXT,
    provider TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (source_key)
)""",
}
_EOD_TABLES = {
    "instruments",
    "identifiers",
    "ingest_runs",
    "eod_bars",
    "eod_points",
    "corporate_actions",
    "source_policy",
}


class MarketCacheError(EarningsError):
    """Raised when the market cache cannot be safely inspected or initialized."""


@dataclass(frozen=True)
class BarReadResult:
    bars: list[dict[str, Any]]
    basis_mismatch: bool = False


def _cache_error(exc: sqlite3.Error) -> MarketCacheError:
    # Extended SQLite error codes keep the primary code in the low byte.
    if getattr(exc, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return MarketCacheError(
            "temporarily_unavailable",
            "Market cache busy. Preserve the files and retry after the lock clears.",
        )
    return MarketCacheError("conflict", _CONFLICT_MESSAGE)


def _recognized_cache(conn: sqlite3.Connection) -> bool:
    conn.execute("BEGIN")
    app_id = conn.execute("PRAGMA application_id").fetchone()[0]
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if app_id == APPLICATION_ID and version > 0:
        # Check support in the installed EOD library within the same snapshot.
        try:
            verify_readable_schema(conn)
        except SnapshotError as exc:
            if isinstance(exc.__cause__, sqlite3.Error):
                raise _cache_error(exc.__cause__) from exc
            raise
        tables = conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")
        return _EOD_TABLES.issubset(name for (name,) in tables)
    if app_id or version:
        return False

    # MarketDB adopts *any* unversioned database. Limit that to an empty
    # schema or one of our two historical formats, leaving old rows in place.
    rows = conn.execute("SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL")
    definitions = {sql for (sql,) in rows}
    return not definitions or definitions in (_LEGACY_028, _LEGACY_029)


def _validate_existing_market_db(path: Path) -> None:
    try:
        main = os.lstat(path)
    except FileNotFoundError:
        main = None
    if main is not None and not stat.S_ISREG(main.st_mode):
        raise MarketCacheError("conflict", _CONFLICT_MESSAGE)
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            sidecar = os.lstat(f"{path}{suffix}")
        except FileNotFoundError:
            continue
        if not main or not main.st_size or not stat.S_ISREG(sidecar.st_mode):
            raise MarketCacheError("conflict", _CONFLICT_MESSAGE)
    if main is None:
        return

    uri = f"{path.absolute().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
        if not _recognized_cache(conn):
            raise MarketCacheError("conflict", _CONFLICT_MESSAGE)


def _ingest(db: MarketDB, batch: Batch) -> IngestResult:
    try:
        return db.ingest(batch)
    except sqlite3.Error as exc:
        raise _cache_error(exc) from exc


def _open_read(path: Path) -> ReadStore | None:
    if not path.is_file():
        return None
    try:
        return ReadStore.open(path)
    except (SnapshotError, MarketDataError, sqlite3.Error):
        return None


def _normalize_provider_slug(raw: str) -> tuple[str, str]:
    low = (raw or "").strip().lower()
    if low.startswith("yfinance"):
        return ("yfinance", "split_adjusted")
    if low.startswith("twelvedata") or low.startswith("twelve data"):
        return ("twelvedata", "split_adjusted")
    if low.startswith("lse"):
        return ("lse", "unadjusted")
    if low.startswith("euronext"):
        return ("euronext", "unadjusted")
    if low.startswith("hkex"):
        return ("hkex", "unadjusted")
    if low.startswith("nasdaq"):
        return ("nasdaq", "split_adjusted")
    return (low or "yfinance", "split_adjusted")


def init_market_db(path: Path) -> MarketDB:
    """Validate and initialize `MarketDB` at `path` in place without deleting existing files."""
    try:
        _validate_existing_market_db(path)
        db = MarketDB(path)
        db.set_source_policy("bars", DEFAULT_BAR_POLICY)
        db.set_source_policy("default", DEFAULT_BAR_POLICY)
    except sqlite3.Error as exc:
        raise _cache_error(exc) from exc
    except (SnapshotError, OSError) as exc:
        raise MarketCacheError("conflict", _CONFLICT_MESSAGE) from exc
    return db


def _build_bar_objs(source_key: str, bars: Iterable[dict[str, Any]]) -> list[Bar]:
    bar_objs: list[Bar] = []
    for b in bars:
        prov_slug, default_basis = _normalize_provider_slug(str(b.get("provider", "")))
        basis = str(b.get("basis") or default_basis)
        vol_raw = b.get("volume")
        vol = float(vol_raw) if vol_raw is not None else None
        bar_objs.append(
            Bar(
                instrument_id=source_key,
                trade_date=date.fromisoformat(str(b["trade_date"])[:10]),
                provider=prov_slug,
                open=float(b["open"]) if b.get("open") is not None else None,
                high=float(b["high"]) if b.get("high") is not None else None,
                low=float(b["low"]) if b.get("low") is not None else None,
                close=float(b["close_raw"]),
                volume=vol,
                basis=basis,
            )
        )
    return bar_objs


def _build_action_objs(source_key: str, actions: Iterable[dict[str, Any]]) -> list[CorporateAction]:
    act_objs: list[CorporateAction] = []
    for a in actions:
        kind = str(a["kind"])
        prov_slug, _ = _normalize_provider_slug(str(a.get("provider", "")))
        d = date.fromisoformat(str(a["action_date"])[:10])
        val = float(a["value"])
        if kind == "split":
            frac = Fraction(val).limit_denominator(1000)
            act_objs.append(
                CorporateAction(
                    instrument_id=source_key,
                    action_date=d,
                    kind="split",
                    provider=prov_slug,
                    ratio_num=frac.numerator,
                    ratio_den=frac.denominator,
                    unit_basis=str(a.get("unit_basis") or "split_adjusted"),
                )
            )
        elif kind == "dividend":
            ccy = str(a.get("currency") or "").strip().upper()
            if len(ccy) != 3:
                continue
            act_objs.append(
                CorporateAction(
                    instrument_id=source_key,
                    action_date=d,
                    kind="dividend",
                    provider=prov_slug,
                    amount=val,
                    currency=ccy,
                    unit_basis=str(a.get("unit_basis") or "split_adjusted"),
                )
            )
    return act_objs


def _build_instrument_and_points(
    path: Path,
    *,
    source_key: str,
    market_symbol: str,
    market_exchange: str,
    currency: str,
    status: str,
    market_cap: float | None,
    shares_outstanding: float | None,
    provider: str,
    updated_at: str,
    upcoming_dividend: tuple[str | None, str | None] | None = None,
) -> tuple[Instrument, list[Point]]:
    existing_meta: dict[str, Any] = {}
    ro = _open_read(path)
    if ro is not None:
        try:
            existing_meta = dict(ro.get_instrument(source_key).meta)
        except MarketDataError:
            existing_meta = {}

    ccy = (currency or "").strip().upper()
    if len(ccy) != 3 or not ccy.isalpha() or ccy in {"GBX", "ZAC", "ILA"}:
        ccy = ""
    meta: dict[str, Any] = {
        **existing_meta,
        "market_symbol": market_symbol,
        "market_exchange": market_exchange,
        "status": status,
        "provider": provider,
        "updated_at": updated_at,
    }
    if market_cap is not None:
        meta["market_cap"] = market_cap
    if shares_outstanding is not None:
        meta["shares_outstanding"] = shares_outstanding
    if upcoming_dividend is not None:
        ex_date, pay_date = upcoming_dividend
        if ex_date or pay_date:
            meta["upcoming_dividend"] = {
                "source_key": source_key,
                "ex_date": ex_date,
                "pay_date": pay_date,
                "provider": provider,
                "updated_at": updated_at,
            }

    obs_date = (
        date.fromisoformat(updated_at[:10]) if len(updated_at) >= 10 else datetime.now(UTC).date()
    )
    prov_slug, _ = _normalize_provider_slug(provider)
    points: list[Point] = []
    if market_cap is not None and market_cap > 0:
        points.append(Point(source_key, obs_date, prov_slug, "market_cap", float(market_cap)))
    if shares_outstanding is not None and shares_outstanding > 0:
        points.append(
            Point(source_key, obs_date, prov_slug, "shares_outstanding", float(shares_outstanding))
        )

    inst = Instrument(
        instrument_id=source_key,
        kind="equity",
        price_unit="currency",
        currency=ccy,
        mic=market_exchange.strip().upper() or None,
        name=source_key,
        meta=meta,
    )
    return inst, points


def upsert_market_session(
    path: Path,
    *,
    source_key: str,
    market_symbol: str,
    market_exchange: str,
    currency: str,
    status: str,
    market_cap: float | None,
    shares_outstanding: float | None,
    provider: str,
    updated_at: str,
    bars: Iterable[dict[str, Any]] = (),
    actions: Iterable[dict[str, Any]] = (),
    replace_windows: tuple[ReplaceWindow, ...] = (),
    upcoming_dividend: tuple[str | None, str | None] | None = None,
) -> IngestResult:
    """Atomically ingest instrument metadata, points, bars, actions, and upcoming dividend."""
    db = init_market_db(path)
    inst, points = _build_instrument_and_points(
        path,
        source_key=source_key,
        market_symbol=market_symbol,
        market_exchange=market_exchange,
        currency=currency,
        status=status,
        market_cap=market_cap,
        shares_outstanding=shares_outstanding,
        provider=provider,
        updated_at=updated_at,
        upcoming_dividend=upcoming_dividend,
    )
    bar_objs = _build_bar_objs(source_key, bars)
    act_objs = _build_action_objs(source_key, actions)
    return _ingest(
        db,
        Batch(
            source="earnings-watch",
            instruments=(inst,),
            points=tuple(points),
            bars=tuple(bar_objs),
            actions=tuple(act_objs),
            replace_windows=replace_windows,
        ),
    )


def upsert_instrument(
    path: Path,
    *,
    source_key: str,
    market_symbol: str,
    market_exchange: str,
    currency: str,
    status: str,
    market_cap: float | None,
    shares_outstanding: float | None,
    provider: str,
    updated_at: str,
) -> None:
    db = init_market_db(path)
    inst, points = _build_instrument_and_points(
        path,
        source_key=source_key,
        market_symbol=market_symbol,
        market_exchange=market_exchange,
        currency=currency,
        status=status,
        market_cap=market_cap,
        shares_outstanding=shares_outstanding,
        provider=provider,
        updated_at=updated_at,
    )
    _ingest(db, Batch(source="earnings-watch", instruments=(inst,), points=tuple(points)))


def upsert_bars(
    path: Path,
    source_key: str,
    bars: Iterable[dict[str, Any]],
    *,
    replace_windows: tuple[ReplaceWindow, ...] = (),
) -> int:
    bar_objs = _build_bar_objs(source_key, bars)
    if not bar_objs:
        return 0
    db = init_market_db(path)
    res = _ingest(
        db,
        Batch(source="earnings-watch", bars=tuple(bar_objs), replace_windows=replace_windows),
    )
    return res.bars_upserted


def upsert_corporate_actions(path: Path, source_key: str, actions: Iterable[dict[str, Any]]) -> int:
    act_objs = _build_action_objs(source_key, actions)
    if not act_objs:
        return 0
    db = init_market_db(path)
    res = _ingest(db, Batch(source="earnings-watch", actions=tuple(act_objs)))
    return res.actions_upserted


def _instrument_dict(inst: Instrument) -> dict[str, Any]:
    meta = inst.meta
    return {
        "source_key": inst.instrument_id,
        "market_symbol": str(meta.get("market_symbol") or ""),
        "market_exchange": str(meta.get("market_exchange") or inst.mic or ""),
        "currency": inst.currency,
        "status": str(meta.get("status") or "unmapped"),
        "market_cap": meta.get("market_cap"),
        "shares_outstanding": meta.get("shares_outstanding"),
        "provider": str(meta.get("provider") or ""),
        "updated_at": str(meta.get("updated_at") or ""),
    }


def read_instrument(path: Path, source_key: str) -> dict[str, Any] | None:
    ro = _open_read(path)
    if ro is None:
        return None
    try:
        return _instrument_dict(ro.get_instrument(source_key))
    except (MarketDataError, sqlite3.Error):
        return None


def read_all_instruments(path: Path) -> dict[str, dict[str, Any]]:
    ro = _open_read(path)
    if ro is None:
        return {}
    try:
        return {inst.instrument_id: _instrument_dict(inst) for inst in ro.list_instruments()}
    except (MarketDataError, sqlite3.Error):
        return {}


def _bar_dicts(bars: Sequence[Any]) -> list[dict[str, Any]]:
    return [
        {
            "trade_date": b.trade_date.isoformat(),
            "close_raw": b.close,
            "adj_close": b.close,
            "volume": b.volume if b.volume is not None else 0.0,
            "currency": b.currency,
            "provider": b.provider,
            "basis": "split_adjusted",
        }
        for b in bars
    ]


def read_bars_checked(
    path: Path, source_key: str, *, since_date: str | None = None
) -> BarReadResult:
    """Keep the store's provider policy for both prices and corporate actions."""
    ro = _open_read(path)
    if ro is None:
        return BarReadResult([])
    start = date.fromisoformat(since_date[:10]) if since_date else None
    try:
        bars = ro.series(source_key, start=start, adjustment="split")
    except BasisMismatchError:
        return BarReadResult([], basis_mismatch=True)
    except (MarketDataError, sqlite3.Error):
        return BarReadResult([])
    return BarReadResult(_bar_dicts(bars))


def read_bars(
    path: Path, source_key: str, *, since_date: str | None = None
) -> list[dict[str, Any]]:
    return read_bars_checked(path, source_key, since_date=since_date).bars


def read_latest_bar_date(path: Path, source_key: str) -> str | None:
    ro = _open_read(path)
    if ro is None:
        return None
    try:
        latest = ro.latest(source_key)
        return latest.trade_date.isoformat() if latest is not None else None
    except (MarketDataError, sqlite3.Error):
        return None


def read_corporate_actions(
    path: Path, source_key: str, *, since_date: str | None = None
) -> list[dict[str, Any]]:
    ro = _open_read(path)
    if ro is None:
        return []
    try:
        acts = ro.actions(source_key)
    except (MarketDataError, sqlite3.Error):
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for a in acts:
        ad = a.action_date.isoformat()
        if since_date and ad < since_date:
            continue
        key = (ad, a.kind)
        if key in seen:
            continue
        seen.add(key)
        val = (
            (a.ratio_num / a.ratio_den)
            if (a.kind == "split" and a.ratio_num and a.ratio_den)
            else (a.amount or 0.0)
        )
        out.append(
            {
                "action_date": ad,
                "kind": a.kind,
                "value": float(val),
                "currency": a.currency,
                "provider": a.provider,
            }
        )
    return out


def read_all_bars_checked_for_summary(path: Path, *, since_date: str) -> dict[str, BarReadResult]:
    """Batch-read recent bars and basis status across all issuers for `/api/companies` summaries."""
    ro = _open_read(path)
    if ro is None:
        return {}
    out: dict[str, BarReadResult] = {}
    for inst in ro.list_instruments():
        res = read_bars_checked(path, inst.instrument_id, since_date=since_date)
        if res.bars or res.basis_mismatch:
            out[inst.instrument_id] = res
    return out


def read_all_bars_for_summary(path: Path, *, since_date: str) -> dict[str, list[dict[str, Any]]]:
    """Batch-read recent bars across all issuers for compact `/api/companies` summaries."""
    return {
        key: res.bars
        for key, res in read_all_bars_checked_for_summary(path, since_date=since_date).items()
        if res.bars
    }


def read_all_actions_for_summary(path: Path, *, since_date: str) -> dict[str, list[dict[str, Any]]]:
    ro = _open_read(path)
    if ro is None:
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    for inst in ro.list_instruments():
        acts = read_corporate_actions(path, inst.instrument_id, since_date=since_date)
        if acts:
            out[inst.instrument_id] = acts
    return out


def upsert_upcoming_dividend(
    path: Path,
    *,
    source_key: str,
    ex_date: str | None,
    pay_date: str | None,
    provider: str,
    updated_at: str,
) -> None:
    db = init_market_db(path)
    ro = _open_read(path)
    existing: Instrument | None = None
    if ro is not None:
        try:
            existing = ro.get_instrument(source_key)
        except MarketDataError:
            existing = None
    meta = dict(existing.meta) if existing is not None else {}
    meta["upcoming_dividend"] = {
        "source_key": source_key,
        "ex_date": ex_date,
        "pay_date": pay_date,
        "provider": provider,
        "updated_at": updated_at,
    }
    inst = Instrument(
        instrument_id=source_key,
        kind=existing.kind if existing else "equity",
        price_unit=existing.price_unit if existing else "currency",
        currency=existing.currency if existing else "",
        mic=existing.mic if existing else None,
        name=existing.name if existing else source_key,
        meta=meta,
    )
    _ingest(db, Batch(source="earnings-watch", instruments=(inst,)))


def read_upcoming_dividend(path: Path, source_key: str) -> dict[str, Any] | None:
    ro = _open_read(path)
    if ro is None:
        return None
    try:
        up = ro.get_instrument(source_key).meta.get("upcoming_dividend")
        return dict(up) if isinstance(up, dict) else None
    except (MarketDataError, sqlite3.Error):
        return None


def read_all_upcoming_dividends(path: Path) -> dict[str, dict[str, Any]]:
    ro = _open_read(path)
    if ro is None:
        return {}
    out: dict[str, dict[str, Any]] = {}
    try:
        for inst in ro.list_instruments():
            up = inst.meta.get("upcoming_dividend")
            if isinstance(up, dict):
                out[inst.instrument_id] = dict(up)
    except (MarketDataError, sqlite3.Error):
        return {}
    return out


def upsert_fx_rate(
    path: Path,
    *,
    base_ccy: str,
    quote_ccy: str,
    rate: float,
    trade_date: str,
    provider: str = "yfinance",
) -> None:
    """Persist a daily FX rate (`1 base_ccy = rate quote_ccy`) under `__fx:{BASE}{QUOTE}`."""
    if rate <= 0:
        return
    base = base_ccy.strip().upper()
    quote = quote_ccy.strip().upper()
    inst_id = f"__fx:{base}{quote}"
    db = init_market_db(path)
    inst = Instrument(
        instrument_id=inst_id,
        kind="fx",
        price_unit="currency",
        currency=quote,
        mic=None,
        name=f"{base}/{quote}",
        meta={"base_ccy": base, "quote_ccy": quote},
    )
    bar = Bar(
        instrument_id=inst_id,
        trade_date=date.fromisoformat(trade_date[:10]),
        provider=provider,
        close=float(rate),
        basis="unadjusted",
    )
    _ingest(db, Batch(source="earnings-watch", instruments=(inst,), bars=(bar,)))


def read_fx_rate(path: Path, from_ccy: str, to_ccy: str) -> tuple[float, str] | None:
    """Return `(rate, trade_date)` converting `1 from_ccy -> rate to_ccy`, or `None` if absent."""
    src = from_ccy.strip().upper()
    dst = to_ccy.strip().upper()
    if src == "RMB":
        src = "CNY"
    if dst == "RMB":
        dst = "CNY"
    if not src or not dst:
        return None
    if src == dst:
        return (1.0, "")
    ro = _open_read(path)
    if ro is None:
        return None

    def _direct(a: str, b: str) -> tuple[float, str] | None:
        try:
            latest = ro.latest(f"__fx:{a}{b}")
        except (MarketDataError, sqlite3.Error):
            return None
        if latest is not None and latest.close > 0:
            return (float(latest.close), latest.trade_date.isoformat())
        return None

    direct = _direct(src, dst)
    if direct is not None:
        return direct
    inv = _direct(dst, src)
    if inv is not None and inv[0] > 0:
        return (1.0 / inv[0], inv[1])
    if src != "USD" and dst != "USD":
        leg1 = _direct(src, "USD")
        if leg1 is None:
            inv1 = _direct("USD", src)
            if inv1 is not None and inv1[0] > 0:
                leg1 = (1.0 / inv1[0], inv1[1])
        leg2 = _direct("USD", dst)
        if leg2 is None:
            inv2 = _direct(dst, "USD")
            if inv2 is not None and inv2[0] > 0:
                leg2 = (1.0 / inv2[0], inv2[1])
        if leg1 is not None and leg2 is not None:
            return (leg1[0] * leg2[0], min(leg1[1], leg2[1]))
    return None
