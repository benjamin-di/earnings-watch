"""Public-only EOD market-data SQLite store (`/data/market.sqlite3`).

Strictly separated from personal holdings/portfolio state. Serving code reads
this database in read-only mode (and gracefully degrades when absent); worker
sync owns all writes under WAL mode.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Any

MARKET_SCHEMA_VERSION = 1

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS market_instruments (
    source_key TEXT PRIMARY KEY,
    market_symbol TEXT NOT NULL DEFAULT '',
    market_exchange TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'unmapped',
    market_cap REAL,
    shares_outstanding REAL,
    provider TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS market_bars (
    source_key TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    close_raw REAL NOT NULL,
    adj_close REAL NOT NULL,
    volume REAL NOT NULL DEFAULT 0.0,
    currency TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (source_key, trade_date)
);

CREATE INDEX IF NOT EXISTS idx_market_bars_source_date
    ON market_bars(source_key, trade_date DESC);

CREATE TABLE IF NOT EXISTS market_corporate_actions (
    source_key TEXT NOT NULL,
    action_date TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('split', 'dividend')),
    value REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (source_key, action_date, kind)
);

CREATE INDEX IF NOT EXISTS idx_market_actions_source_date
    ON market_corporate_actions(source_key, action_date DESC);

CREATE TABLE IF NOT EXISTS market_upcoming_dividends (
    source_key TEXT NOT NULL,
    ex_date TEXT,
    pay_date TEXT,
    provider TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (source_key)
);
"""


def _connect_rw(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _connect_ro(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    try:
        uri = f"file:{path.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn
    except sqlite3.Error:
        return None


def init_market_db(path: Path) -> None:
    conn = _connect_rw(path)
    try:
        conn.executescript(_SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()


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
    init_market_db(path)
    conn = _connect_rw(path)
    try:
        conn.execute(
            """
            INSERT INTO market_instruments (
                source_key, market_symbol, market_exchange, currency, status,
                market_cap, shares_outstanding, provider, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_key) DO UPDATE SET
                market_symbol = excluded.market_symbol,
                market_exchange = excluded.market_exchange,
                currency = excluded.currency,
                status = excluded.status,
                market_cap = excluded.market_cap,
                shares_outstanding = excluded.shares_outstanding,
                provider = excluded.provider,
                updated_at = excluded.updated_at
            """,
            (
                source_key,
                market_symbol,
                market_exchange,
                currency,
                status,
                market_cap,
                shares_outstanding,
                provider,
                updated_at,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def upsert_bars(path: Path, source_key: str, bars: Iterable[dict[str, Any]]) -> int:
    rows = [
        (
            source_key,
            str(b["trade_date"]),
            float(b["close_raw"]),
            float(b.get("adj_close", b["close_raw"])),
            float(b.get("volume", 0.0)),
            str(b.get("currency", "")),
            str(b.get("provider", "")),
        )
        for b in bars
    ]
    if not rows:
        return 0
    init_market_db(path)
    conn = _connect_rw(path)
    try:
        conn.executemany(
            """
            INSERT INTO market_bars (
                source_key, trade_date, close_raw, adj_close, volume, currency, provider
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_key, trade_date) DO UPDATE SET
                close_raw = excluded.close_raw,
                adj_close = excluded.adj_close,
                volume = excluded.volume,
                currency = excluded.currency,
                provider = excluded.provider
            """,
            rows,
        )
        conn.commit()
        return len(rows)
    finally:
        conn.close()


def upsert_corporate_actions(path: Path, source_key: str, actions: Iterable[dict[str, Any]]) -> int:
    rows = [
        (
            source_key,
            str(a["action_date"]),
            str(a["kind"]),
            float(a["value"]),
            str(a.get("currency", "")),
            str(a.get("provider", "")),
        )
        for a in actions
    ]
    if not rows:
        return 0
    init_market_db(path)
    conn = _connect_rw(path)
    try:
        conn.executemany(
            """
            INSERT INTO market_corporate_actions (
                source_key, action_date, kind, value, currency, provider
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_key, action_date, kind) DO UPDATE SET
                value = excluded.value,
                currency = excluded.currency,
                provider = excluded.provider
            """,
            rows,
        )
        conn.commit()
        return len(rows)
    finally:
        conn.close()


def read_instrument(path: Path, source_key: str) -> dict[str, Any] | None:
    conn = _connect_ro(path)
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT * FROM market_instruments WHERE source_key = ?", (source_key,)
        ).fetchone()
        return dict(row) if row is not None else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def read_all_instruments(path: Path) -> dict[str, dict[str, Any]]:
    conn = _connect_ro(path)
    if conn is None:
        return {}
    try:
        rows = conn.execute("SELECT * FROM market_instruments").fetchall()
        return {str(r["source_key"]): dict(r) for r in rows}
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def read_bars(
    path: Path, source_key: str, *, since_date: str | None = None
) -> list[dict[str, Any]]:
    conn = _connect_ro(path)
    if conn is None:
        return []
    try:
        if since_date:
            rows = conn.execute(
                """
                SELECT trade_date, close_raw, adj_close, volume, currency, provider
                FROM market_bars
                WHERE source_key = ? AND trade_date >= ?
                ORDER BY trade_date ASC
                """,
                (source_key, since_date),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT trade_date, close_raw, adj_close, volume, currency, provider
                FROM market_bars
                WHERE source_key = ?
                ORDER BY trade_date ASC
                """,
                (source_key,),
            ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def read_latest_bar_date(path: Path, source_key: str) -> str | None:
    conn = _connect_ro(path)
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT MAX(trade_date) AS latest FROM market_bars WHERE source_key = ?",
            (source_key,),
        ).fetchone()
        return str(row["latest"]) if row is not None and row["latest"] else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def read_corporate_actions(
    path: Path, source_key: str, *, since_date: str | None = None
) -> list[dict[str, Any]]:
    conn = _connect_ro(path)
    if conn is None:
        return []
    try:
        if since_date:
            rows = conn.execute(
                """
                SELECT action_date, kind, value, currency, provider
                FROM market_corporate_actions
                WHERE source_key = ? AND action_date >= ?
                ORDER BY action_date ASC, kind ASC
                """,
                (source_key, since_date),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT action_date, kind, value, currency, provider
                FROM market_corporate_actions
                WHERE source_key = ?
                ORDER BY action_date ASC, kind ASC
                """,
                (source_key,),
            ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def read_all_bars_for_summary(path: Path, *, since_date: str) -> dict[str, list[dict[str, Any]]]:
    """Batch-read recent bars across all issuers for compact `/api/companies` summaries."""
    conn = _connect_ro(path)
    if conn is None:
        return {}
    try:
        rows = conn.execute(
            """
            SELECT source_key, trade_date, close_raw, adj_close, volume, currency, provider
            FROM market_bars
            WHERE trade_date >= ?
            ORDER BY source_key ASC, trade_date ASC
            """,
            (since_date,),
        ).fetchall()
        out: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            out.setdefault(str(r["source_key"]), []).append(dict(r))
        return out
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def read_all_actions_for_summary(path: Path, *, since_date: str) -> dict[str, list[dict[str, Any]]]:
    conn = _connect_ro(path)
    if conn is None:
        return {}
    try:
        rows = conn.execute(
            """
            SELECT source_key, action_date, kind, value, currency, provider
            FROM market_corporate_actions
            WHERE action_date >= ?
            ORDER BY source_key ASC, action_date ASC
            """,
            (since_date,),
        ).fetchall()
        out: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            out.setdefault(str(r["source_key"]), []).append(dict(r))
        return out
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def upsert_upcoming_dividend(
    path: Path,
    *,
    source_key: str,
    ex_date: str | None,
    pay_date: str | None,
    provider: str,
    updated_at: str,
) -> None:
    init_market_db(path)
    conn = _connect_rw(path)
    try:
        conn.execute(
            """
            INSERT INTO market_upcoming_dividends (
                source_key, ex_date, pay_date, provider, updated_at
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(source_key) DO UPDATE SET
                ex_date = excluded.ex_date,
                pay_date = excluded.pay_date,
                provider = excluded.provider,
                updated_at = excluded.updated_at
            """,
            (source_key, ex_date, pay_date, provider, updated_at),
        )
        conn.commit()
    finally:
        conn.close()


def read_upcoming_dividend(path: Path, source_key: str) -> dict[str, Any] | None:
    conn = _connect_ro(path)
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT * FROM market_upcoming_dividends WHERE source_key = ?",
            (source_key,),
        ).fetchone()
        return dict(row) if row is not None else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def read_all_upcoming_dividends(path: Path) -> dict[str, dict[str, Any]]:
    conn = _connect_ro(path)
    if conn is None:
        return {}
    try:
        rows = conn.execute("SELECT * FROM market_upcoming_dividends").fetchall()
        return {str(r["source_key"]): dict(r) for r in rows}
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
