"""Storage-level regression tests for non-destructive market cache initialization."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from eod_market_data import MarketDB
from eod_market_data.schema import APPLICATION_ID, SCHEMA_VERSION

from earnings_watch.store import market as market_store
from earnings_watch.store.market import (
    DEFAULT_BAR_POLICY,
    MarketCacheError,
    init_market_db,
    read_all_instruments,
    read_bars,
    read_fx_rate,
    read_instrument,
    upsert_fx_rate,
)

# Exact DDL from git show v0.28.0:src/earnings_watch/store/market.py
LEGACY_V028_SCHEMA_SQL = """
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
"""

# Exact DDL from git show v0.29.0:src/earnings_watch/store/market.py (v0.29..v0.37)
LEGACY_V029_SCHEMA_SQL = (
    LEGACY_V028_SCHEMA_SQL
    + """
CREATE TABLE IF NOT EXISTS market_upcoming_dividends (
    source_key TEXT NOT NULL,
    ex_date TEXT,
    pay_date TEXT,
    provider TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (source_key)
);
"""
)


def _seed_legacy_db(path: Path, schema_sql: str) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(schema_sql)
        conn.execute(
            "INSERT INTO market_bars (source_key, trade_date, close_raw, adj_close) VALUES ('example', '2026-01-14', 120.5, 120.5)"
        )
        if schema_sql == LEGACY_V029_SCHEMA_SQL:
            conn.execute(
                "INSERT INTO market_upcoming_dividends (source_key, ex_date, updated_at) VALUES ('example', '2026-02-01', '2026-01-15')"
            )
        conn.commit()


def _assert_refused(db: Path):
    original = db.read_bytes()
    inode = db.stat().st_ino
    with pytest.raises(MarketCacheError) as error:
        init_market_db(db)
    assert error.value.code == "conflict"
    assert str(db) not in error.value.message and "preserve" in error.value.message.lower()
    assert db.stat().st_ino == inode and db.read_bytes() == original


@pytest.mark.parametrize("initial", ["missing", "zero", "empty", "special"])
def test_new_and_existing_cache(tmp_path, initial):
    db = (
        tmp_path
        / ("nested" if initial != "special" else "dir?with#chars%and space")
        / "market.sqlite3"
    )
    if initial in ("zero", "empty"):
        db.parent.mkdir()
        db.touch()
        if initial == "empty":
            with closing(sqlite3.connect(db)) as conn:
                conn.executescript("CREATE TABLE scratch(id INTEGER); DROP TABLE scratch;")
    inode = db.stat().st_ino if db.exists() else None
    upsert_fx_rate(db, base_ccy="USD", quote_ccy="EUR", rate=0.92, trade_date="2026-12-26")
    if inode is not None:
        assert db.stat().st_ino == inode
    init_market_db(db)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT close FROM eod_bars").fetchall() == [(0.92,)]
        policies = dict(conn.execute("SELECT scope, providers_json FROM source_policy"))
        for scope in ("bars", "default"):
            assert json.loads(policies[scope]) == DEFAULT_BAR_POLICY


@pytest.mark.parametrize(
    "schema_sql", [LEGACY_V028_SCHEMA_SQL, LEGACY_V029_SCHEMA_SQL], ids=["v0.28", "v0.29-v0.37"]
)
def test_historical_cache_keeps_old_rows(tmp_path, schema_sql):
    db = tmp_path / "market.sqlite3"
    _seed_legacy_db(db, schema_sql)
    orig_ino = db.stat().st_ino

    assert read_instrument(db, "example") is None
    assert read_bars(db, "example") == []

    init_market_db(db)
    assert db.stat().st_ino == orig_ino
    assert read_all_instruments(db) == {}

    upsert_fx_rate(db, base_ccy="USD", quote_ccy="EUR", rate=0.92, trade_date="2026-12-26")
    init_market_db(db)
    assert db.stat().st_ino == orig_ino
    assert read_fx_rate(db, "USD", "EUR") == (0.92, "2026-12-26")

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        old_close = conn.execute(
            "SELECT close_raw FROM market_bars WHERE source_key = 'example'"
        ).fetchone()[0]
        assert old_close == 120.5
        if schema_sql == LEGACY_V029_SCHEMA_SQL:
            ex_date = conn.execute(
                "SELECT ex_date FROM market_upcoming_dividends WHERE source_key = 'example'"
            ).fetchone()[0]
            assert ex_date == "2026-02-01"


@pytest.mark.parametrize(
    "setup",
    [
        "CREATE TABLE market_bars (source_key TEXT, trade_date TEXT, close_raw REAL); INSERT INTO market_bars VALUES ('ex','2026-01-01',99)",
        "CREATE TABLE notes(body TEXT); INSERT INTO notes VALUES ('keep me')",
        "PRAGMA application_id=123; PRAGMA user_version=1",
        f"PRAGMA application_id={APPLICATION_ID}; PRAGMA user_version={SCHEMA_VERSION + 1}",
        f"PRAGMA application_id={APPLICATION_ID}",
        f"PRAGMA application_id={APPLICATION_ID}; PRAGMA user_version=-1",
        "PRAGMA user_version=1",
        f"PRAGMA application_id={APPLICATION_ID}; PRAGMA user_version=1; CREATE TABLE notes(body TEXT)",
        None,
    ],
    ids=[
        "incomplete",
        "unrelated",
        "foreign",
        "future",
        "no-version",
        "negative-version",
        "no-app-id",
        "missing-eod-tables",
        "malformed",
    ],
)
def test_refuse_unknown_database(tmp_path, setup):
    db = tmp_path / "market.sqlite3"
    if setup is None:
        db.write_bytes(b"not a sqlite database")
    else:
        with closing(sqlite3.connect(db)) as conn:
            conn.executescript(setup)
    _assert_refused(db)


@pytest.mark.parametrize(
    "mutation_sql",
    [
        "CREATE TABLE extra_table (id INTEGER PRIMARY KEY)",
        "CREATE VIEW extra_view AS SELECT source_key FROM market_bars",
        "CREATE TRIGGER extra_trigger AFTER INSERT ON market_bars BEGIN SELECT 1; END",
        "CREATE INDEX idx_extra ON market_bars(trade_date)",
        "DROP INDEX idx_market_bars_source_date",
        "DROP TABLE market_corporate_actions",
        "ALTER TABLE market_bars ADD COLUMN hidden AS (close_raw+1)",
        "DROP INDEX idx_market_bars_source_date; CREATE INDEX idx_market_bars_source_date ON market_bars(source_key, trade_date DESC) WHERE volume > 0",
    ],
    ids=[
        "extra-table",
        "view",
        "trigger",
        "extra-index",
        "missing-index",
        "partial",
        "generated-column",
        "partial-index",
    ],
)
def test_refuses_changed_legacy_schema(tmp_path, mutation_sql):
    db = tmp_path / "market.sqlite3"
    _seed_legacy_db(db, LEGACY_V029_SCHEMA_SQL)
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript(mutation_sql)
    _assert_refused(db)


@pytest.mark.parametrize("kind", ["symlink", "dangling", "directory", "unreadable"])
def test_refuses_ambiguous_path(tmp_path, monkeypatch, kind):
    db = tmp_path / "market.sqlite3"
    target = tmp_path / "target.sqlite3"
    if kind == "directory":
        db.mkdir()
    elif kind == "unreadable":
        original = os.lstat

        def deny(path, *args, **kwargs):
            if path == db:
                raise PermissionError("failed to stat")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(os, "lstat", deny)
    else:
        if kind == "symlink":
            init_market_db(target)
        db.symlink_to(target)
    with pytest.raises(MarketCacheError) as error:
        init_market_db(db)
    assert error.value.code == "conflict"
    assert not db.is_file() or db.is_symlink()
    assert target.exists() == (kind == "symlink")


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
@pytest.mark.parametrize("zero_length_main", [False, True], ids=["missing-main", "zero-main"])
def test_refuses_missing_or_zero_length_main_with_orphan_sidecar(
    tmp_path: Path, suffix: str, zero_length_main: bool
):
    db = tmp_path / "market.sqlite3"
    if zero_length_main:
        db.write_bytes(b"")
    sidecar = Path(f"{db}{suffix}")
    sidecar.write_bytes(b"leftover")

    with pytest.raises(MarketCacheError) as exc_info:
        init_market_db(db)
    assert exc_info.value.code == "conflict"
    assert sidecar.read_bytes() == b"leftover"
    if zero_length_main:
        assert db.is_file() and db.stat().st_size == 0
    else:
        assert not db.exists()


@pytest.mark.parametrize("stage", ["open", "second-header", "library-check", "ingest"])
@pytest.mark.parametrize(
    "code,expected",
    [
        (sqlite3.SQLITE_BUSY_RECOVERY, "temporarily_unavailable"),
        (sqlite3.SQLITE_LOCKED_SHAREDCACHE, "temporarily_unavailable"),
        (sqlite3.SQLITE_IOERR, "conflict"),
    ],
)
def test_cache_error_at_each_stage(tmp_path, monkeypatch, stage, code, expected):
    db = tmp_path / "market.sqlite3"
    init_market_db(db)
    connect = sqlite3.connect
    events = []

    def fail(where):
        events.append(where)
        exc = sqlite3.OperationalError(str(db))
        exc.sqlite_errorcode = code
        raise exc

    class Fault(sqlite3.Connection):
        checked = False

        def execute(self, sql, *args, **kwargs):
            if "user_version" in sql:
                assert self.in_transaction
                if stage == "second-header":
                    fail("second-header")
            if "application_id" in sql and stage == "library-check":
                if self.checked:
                    assert self.in_transaction
                    fail("library-check")
                self.checked = True
            return super().execute(sql, *args, **kwargs)

    def probe(database, **kwargs):
        assert kwargs["uri"] and database.endswith("?mode=ro")
        if stage == "open":
            fail("open")
        return connect(database, factory=Fault, **kwargs)

    if stage == "ingest":
        monkeypatch.setattr(MarketDB, "ingest", lambda *args: fail("ingest"))
    else:
        monkeypatch.setattr(sqlite3, "connect", probe)
        monkeypatch.setattr(
            market_store, "MarketDB", lambda *args: pytest.fail("writer after failed inspection")
        )
    with pytest.raises(MarketCacheError) as error:
        upsert_fx_rate(db, base_ccy="USD", quote_ccy="EUR", rate=0.92, trade_date="2026-12-26")
    assert events == [stage]
    assert error.value.code == expected and str(db) not in error.value.message


def test_interrupted_eod_schema_creation_on_legacy_cache_remains_recoverable_and_refused_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db = tmp_path / "market.sqlite3"
    _seed_legacy_db(db, LEGACY_V029_SCHEMA_SQL)
    orig_ino = db.stat().st_ino

    real_connect = MarketDB._connect

    def _interrupting_connect(self: MarketDB) -> sqlite3.Connection:
        conn = real_connect(self)

        def _authorizer(action, arg1, arg2, db_name, trigger_name):
            if action == sqlite3.SQLITE_CREATE_TABLE and arg1 == "eod_bars":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(_authorizer)
        return conn

    monkeypatch.setattr(MarketDB, "_connect", _interrupting_connect)
    with pytest.raises(MarketCacheError) as exc_info:
        init_market_db(db)
    assert exc_info.value.code == "conflict"

    monkeypatch.setattr(MarketDB, "_connect", real_connect)
    assert db.stat().st_ino == orig_ino
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA application_id").fetchone()[0] == 0
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        # Earlier EOD DDL succeeded before eod_bars was denied, creating a mixed untagged store.
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert "instruments" in tables
        assert "market_bars" in tables
        assert (
            conn.execute(
                "SELECT close_raw FROM market_bars WHERE source_key = 'example'"
            ).fetchone()[0]
            == 120.5
        )

    _assert_refused(db)


def test_refuse_linked_sidecar_even_with_current_store(tmp_path):
    db = tmp_path / "market.sqlite3"
    init_market_db(db)
    sidecar = Path(f"{db}-wal")
    target = tmp_path / "unrelated"
    target.write_bytes(b"unchanged")
    sidecar.symlink_to(target)
    _assert_refused(db)
    assert sidecar.is_symlink() and target.read_bytes() == b"unchanged"
