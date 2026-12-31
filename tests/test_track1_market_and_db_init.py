"""Fail-first regression tests for atomic issuer market sync and safe earnings.db init/WAL recovery."""

from __future__ import annotations

import errno
import os
import sqlite3
import sys
import types
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from eod_market_data import Bar, Batch, CorporateAction, ReplaceWindow

from earnings_watch import market_sync
from earnings_watch.errors import EarningsError
from earnings_watch.model.sources import FetchStrategy, PeriodScheme, Source
from earnings_watch.settings import Settings
from earnings_watch.store.database import (
    _upgrade,
    add_person,
    connect,
    database_id,
    initialize,
    integrity,
    restore,
)
from earnings_watch.store.market import (
    MarketCacheError,
    init_market_db,
    read_bars,
    read_corporate_actions,
    read_instrument,
    read_latest_bar_date,
    read_upcoming_dividend,
    upsert_instrument,
)


def _us_source(key: str = "acme", ticker: str = "ACME") -> Source:
    return Source(
        key=key,
        issuer="Acme Corp",
        ticker=ticker,
        name="Acme Corp",
        exchange="XNYS",
        isin="US0000000001",
        sec_cik=100001,
        calendar_url="https://issuer.example/ir",
        fetch=FetchStrategy.PLAIN,
        period_scheme=PeriodScheme.CALENDAR_Q,
        fy_end_month=12,
    )


def _journal_mode(path: Path) -> str:
    with closing(sqlite3.connect(path)) as conn:
        return str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()


def _stub_market_providers(monkeypatch: pytest.MonkeyPatch, fetch_fn: Any) -> None:
    """Stub optional yfinance/twelvedata provider modules so tests run without pandas installed."""
    fake_td = types.SimpleNamespace(fetch_twelvedata=lambda *a, **k: None)
    monkeypatch.setitem(sys.modules, "eod_market_data.providers.twelvedata", fake_td)
    fake_providers_pkg = types.ModuleType("eod_market_data.providers")
    fake_providers_pkg.twelvedata = fake_td  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "eod_market_data.providers", fake_providers_pkg)

    class _FakeYFinanceSource:
        def fetch(self, task: Any) -> Batch:
            return fetch_fn(self, task)

    fake_yf = types.ModuleType("eod_market_data.sources.yfinance")
    fake_yf.YFinanceSource = _FakeYFinanceSource  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "eod_market_data.sources.yfinance", fake_yf)


def test_market_sync_rolls_back_atomically_on_action_insert_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error during corporate-action insert must roll back bars, instrument, and upcoming dividend."""
    settings = Settings(data_dir=tmp_path)
    init_market_db(settings.market_db)
    src = _us_source()
    session_day = date(2026, 6, 10)

    def fake_fetch(self, task):
        return Batch(
            source="yfinance",
            bars=(
                Bar(
                    instrument_id=src.key,
                    trade_date=session_day,
                    provider="yfinance",
                    open=100.0,
                    high=102.0,
                    low=99.0,
                    close=101.5,
                    volume=5000.0,
                    basis="split_adjusted",
                ),
            ),
            actions=(
                CorporateAction(
                    instrument_id=src.key,
                    action_date=session_day,
                    kind="dividend",
                    provider="yfinance",
                    amount=0.75,
                    currency="USD",
                    unit_basis="split_adjusted",
                ),
            ),
        )

    monkeypatch.setattr(market_sync, "_expected_session", lambda mic, sym: session_day)
    monkeypatch.setattr(
        market_sync,
        "_fetch_fast_snapshot",
        lambda sym: ("USD", 25_000_000_000.0, 250_000_000.0),
    )
    monkeypatch.setattr(
        market_sync,
        "_fetch_upcoming_us_dividend",
        lambda sym: ("2026-09-10", "2026-09-25"),
    )
    _stub_market_providers(monkeypatch, fake_fetch)

    # Inject a real SQLite failure during corporate_actions insert inside MarketDB.ingest.
    with closing(sqlite3.connect(settings.market_db)) as conn:
        conn.execute(
            """
            CREATE TRIGGER fail_corporate_action_insert
            BEFORE INSERT ON corporate_actions
            BEGIN
                SELECT RAISE(ABORT, 'injected corporate action failure');
            END
            """
        )
        conn.commit()

    with pytest.raises(MarketCacheError):
        market_sync._sync_single_source(settings, src)

    # All financial data must be rolled back; only the failed ingest_runs audit row may exist.
    assert read_bars(settings.market_db, src.key) == []
    assert read_corporate_actions(settings.market_db, src.key) == []
    assert read_instrument(settings.market_db, src.key) is None
    assert read_upcoming_dividend(settings.market_db, src.key) is None
    assert read_latest_bar_date(settings.market_db, src.key) is None

    with closing(sqlite3.connect(settings.market_db)) as conn:
        statuses = [
            row[0] for row in conn.execute("SELECT status FROM ingest_runs ORDER BY run_id")
        ]
        assert "failed" in statuses
        conn.execute("DROP TRIGGER fail_corporate_action_insert")
        conn.commit()

    # Subsequent sync must retry and succeed rather than falsely reporting "fresh".
    result = market_sync._sync_single_source(settings, src)
    assert result["status"] == "ok"
    assert result["bars_upserted"] == 1
    assert result["actions_upserted"] == 1
    assert read_latest_bar_date(settings.market_db, src.key) == session_day.isoformat()
    assert len(read_corporate_actions(settings.market_db, src.key)) == 1
    up = read_upcoming_dividend(settings.market_db, src.key)
    assert up is not None
    assert up["ex_date"] == "2026-09-10"
    assert up["pay_date"] == "2026-09-25"


def test_single_batch_replace_windows_upcoming_dividend_and_empty_bar_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """replace_windows, upcoming_dividend, meta preservation, and empty-bar status work in one batch."""
    from earnings_watch.store.market import upsert_market_session

    settings = Settings(data_dir=tmp_path)
    init_market_db(settings.market_db)
    src = _us_source()

    # Seed instrument with an unrelated meta key and an old pre-split bar.
    upsert_instrument(
        settings.market_db,
        source_key=src.key,
        market_symbol="ACME",
        market_exchange="XNYS",
        currency="USD",
        status="ok",
        market_cap=10_000_000_000.0,
        shares_outstanding=100_000_000.0,
        provider="yfinance (ACME)",
        updated_at="2026-06-01T00:00:00+00:00",
    )
    with closing(sqlite3.connect(settings.market_db)) as conn:
        conn.execute(
            "UPDATE instruments SET meta_json = json_set(meta_json, '$.custom_tag', 'preserve-me') "
            "WHERE instrument_id = ?",
            (src.key,),
        )
        conn.commit()

    upsert_market_session(
        settings.market_db,
        source_key=src.key,
        market_symbol="ACME",
        market_exchange="XNYS",
        currency="USD",
        status="ok",
        market_cap=10_000_000_000.0,
        shares_outstanding=100_000_000.0,
        provider="yfinance (ACME)",
        updated_at="2026-06-01T00:00:00+00:00",
        bars=[
            {
                "trade_date": "2026-06-01",
                "close_raw": 200.0,
                "volume": 1000.0,
                "provider": "yfinance (ACME)",
                "basis": "split_adjusted",
            }
        ],
    )

    with closing(sqlite3.connect(settings.market_db)) as conn:
        runs_before = conn.execute("SELECT count(*) FROM ingest_runs").fetchone()[0]

    # Single-batch replace_window + actions + upcoming_dividend.
    session_day = date(2026, 6, 5)
    rw = ReplaceWindow(
        instrument_id=src.key,
        provider="yfinance",
        start_date=date(2026, 6, 1),
        end_date=session_day,
    )

    def fake_split_fetch(self, task):
        return Batch(
            source="yfinance",
            bars=(
                Bar(
                    instrument_id=src.key,
                    trade_date=date(2026, 6, 1),
                    provider="yfinance",
                    close=100.0,
                    volume=2000.0,
                    basis="split_adjusted",
                ),
                Bar(
                    instrument_id=src.key,
                    trade_date=session_day,
                    provider="yfinance",
                    close=105.0,
                    volume=2500.0,
                    basis="split_adjusted",
                ),
            ),
            actions=(
                CorporateAction(
                    instrument_id=src.key,
                    action_date=date(2026, 6, 2),
                    kind="split",
                    provider="yfinance",
                    ratio_num=2,
                    ratio_den=1,
                    unit_basis="split_adjusted",
                ),
            ),
            replace_windows=(rw,),
        )

    monkeypatch.setattr(market_sync, "_expected_session", lambda mic, sym: session_day)
    monkeypatch.setattr(
        market_sync,
        "_fetch_fast_snapshot",
        lambda sym: ("USD", 21_000_000_000.0, 200_000_000.0),
    )
    monkeypatch.setattr(
        market_sync,
        "_fetch_upcoming_us_dividend",
        lambda sym: ("2026-07-01", "2026-07-15"),
    )
    _stub_market_providers(monkeypatch, fake_split_fetch)

    res = market_sync._sync_single_source(settings, src)
    assert res["status"] == "ok"
    assert res["bars_upserted"] == 2
    assert res["actions_upserted"] == 1

    # Exactly ONE ingest_runs row added for the entire issuer sync.
    with closing(sqlite3.connect(settings.market_db)) as conn:
        runs_after = conn.execute("SELECT count(*) FROM ingest_runs").fetchone()[0]
        assert runs_after == runs_before + 1
        meta_json = conn.execute(
            "SELECT meta_json FROM instruments WHERE instrument_id = ?", (src.key,)
        ).fetchone()[0]
        assert '"custom_tag": "preserve-me"' in meta_json

    bars = read_bars(settings.market_db, src.key)
    assert [(b["trade_date"], b["close_raw"]) for b in bars] == [
        ("2026-06-01", 100.0),
        ("2026-06-05", 105.0),
    ]
    up = read_upcoming_dividend(settings.market_db, src.key)
    assert up is not None and up["ex_date"] == "2026-07-01"

    # Empty-bar status rules:
    # 1) With existing bars -> "ok"
    _stub_market_providers(monkeypatch, lambda self, task: Batch(source="yfinance"))
    res_existing = market_sync._sync_single_source(settings, src, force=True)
    assert res_existing["status"] == "ok"
    assert res_existing["bars_upserted"] == 0

    # 2) With no existing bars -> "error"
    src_empty = _us_source(key="emptyco", ticker="EMPT")
    res_empty = market_sync._sync_single_source(settings, src_empty)
    assert res_empty["status"] == "error"
    assert res_empty["bars_upserted"] == 0
    inst_empty = read_instrument(settings.market_db, src_empty.key)
    assert inst_empty is not None and inst_empty["status"] == "error"


def test_initialize_is_atomic_preserves_calendar_key_and_sets_wal(tmp_path: Path) -> None:
    """Fresh initialize() creates calendar.key before publish, uses 0o600 + WAL, leaves no temp files."""
    db_path = tmp_path / "earnings.db"
    key_path = tmp_path / "calendar.key"

    # Pre-existing calendar.key must be preserved byte-for-byte.
    existing_key = b"\xab" * 32
    key_path.write_bytes(existing_key)
    os.chmod(key_path, 0o600)

    previous = os.umask(0o022)
    try:
        initialize(db_path)
    finally:
        os.umask(previous)

    assert db_path.is_file()
    assert db_path.stat().st_mode & 0o777 == 0o600
    assert _journal_mode(db_path) == "wal"
    assert integrity(db_path) == "ok"
    assert len(database_id(db_path)) == 32
    assert key_path.read_bytes() == existing_key
    assert not list(tmp_path.glob(f".{db_path.name}.init.*"))


def test_initialize_failure_mid_schema_leaves_no_zero_byte_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failure during schema.sql execution must not publish a partial/0-byte earnings.db."""
    db_path = tmp_path / "earnings.db"
    original_read_text = Path.read_text

    def broken_schema(self: Path, *args, **kwargs) -> str:
        if self.name == "schema.sql":
            return "CREATE TABLE partial(id INTEGER); INVALID SQL SYNTAX HERE;"
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", broken_schema)

    with pytest.raises(sqlite3.Error):
        initialize(db_path)

    assert not db_path.exists()
    assert not list(tmp_path.glob(f".{db_path.name}.init.*"))
    # calendar.key was created safely before DB publish.
    key_path = tmp_path / "calendar.key"
    assert key_path.is_file()
    assert len(key_path.read_bytes()) == 32
    assert key_path.stat().st_mode & 0o777 == 0o600


def test_initialize_handles_concurrent_link_race_and_validates_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulated FileExistsError on os.link cleans temp files and validates the concurrent winner."""
    winner_src = tmp_path / "winner_src" / "earnings.db"
    initialize(winner_src)
    winner_id = database_id(winner_src)

    db_path = tmp_path / "race" / "earnings.db"
    original_link = os.link

    def racing_link(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        if Path(dst) == db_path:
            # Another process publishes the winner just before our os.link runs.
            original_link(winner_src, db_path)
        original_link(src, dst)

    monkeypatch.setattr("earnings_watch.store.database.os.link", racing_link)

    initialize(db_path)
    assert database_id(db_path) == winner_id
    assert _journal_mode(db_path) == "wal"
    assert not list(db_path.parent.glob(f".{db_path.name}.init.*"))


def test_initialize_handles_concurrent_corrupt_winner_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the FileExistsError race winner is a 0-byte/unversioned file, initialize fails closed."""
    db_path = tmp_path / "race_bad" / "earnings.db"
    original_link = os.link

    def racing_corrupt_link(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        if Path(dst) == db_path:
            db_path.write_bytes(b"")
        original_link(src, dst)

    monkeypatch.setattr("earnings_watch.store.database.os.link", racing_corrupt_link)

    with pytest.raises(EarningsError) as exc_info:
        initialize(db_path)
    assert exc_info.value.code == "temporarily_unavailable"
    assert not list(db_path.parent.glob(f".{db_path.name}.init.*"))


@pytest.mark.parametrize("err_no", [errno.EXDEV, errno.ENOTSUP, errno.EPERM])
def test_initialize_cleans_up_and_raises_earnings_error_on_link_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, err_no: int
) -> None:
    """Non-FileExistsError OSError from os.link cleans up temp files and raises EarningsError."""
    db_path = tmp_path / "earnings.db"

    def failing_link(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        raise OSError(err_no, os.strerror(err_no))

    monkeypatch.setattr("earnings_watch.store.database.os.link", failing_link)

    with pytest.raises(EarningsError) as exc_info:
        initialize(db_path)
    assert exc_info.value.code == "temporarily_unavailable"
    assert not db_path.exists()
    assert not list(tmp_path.glob(f".{db_path.name}.init.*"))


def test_restore_from_delete_mode_backup_ends_in_wal_with_rotated_id(tmp_path: Path) -> None:
    """Restoring a real DELETE-mode SQLite backup to a fresh path leaves destination in WAL mode."""
    src = tmp_path / "source.db"
    initialize(src)
    orig_id = database_id(src)

    # Convert source backup into real DELETE journal mode.
    with closing(sqlite3.connect(src)) as conn:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    assert _journal_mode(src) == "delete"

    dest = tmp_path / "restored.db"
    restore(dest, src)

    assert _journal_mode(dest) == "wal"
    assert integrity(dest) == "ok"
    assert database_id(dest) != orig_id
    assert dest.stat().st_mode & 0o777 == 0o600


def test_restore_fails_cleanly_when_delete_mode_reader_blocks_wal_conversion(
    tmp_path: Path,
) -> None:
    """An active DELETE-mode reader holding a shared lock on destination fails cleanly."""
    src = tmp_path / "source.db"
    initialize(src)
    dest = tmp_path / "dest.db"
    initialize(dest)
    with closing(sqlite3.connect(dest)) as conn:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)

    # Hold a read transaction on the DELETE-mode destination to block WAL conversion.
    with closing(sqlite3.connect(dest.as_uri() + "?mode=ro", uri=True)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT value FROM metadata").fetchall()
        with pytest.raises(EarningsError) as exc_info:
            restore(dest, src)
        assert exc_info.value.code == "temporarily_unavailable"


def test_upgrade_enables_wal_and_rejects_unsupported_schema_before_mutating_journal_mode(
    tmp_path: Path,
) -> None:
    """_upgrade() converts valid DELETE-mode DBs to WAL, and rejects invalid versions untouched."""
    valid_db = tmp_path / "valid.db"
    initialize(valid_db)
    with closing(sqlite3.connect(valid_db)) as conn:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    assert _journal_mode(valid_db) == "delete"

    _upgrade(valid_db)
    assert _journal_mode(valid_db) == "wal"
    with connect(valid_db):
        pass

    # Unsupported schema versions (0 and 99) must be rejected BEFORE mutating journal mode.
    for bad_version in (0, 99):
        bad_db = tmp_path / f"bad_v{bad_version}.db"
        with closing(sqlite3.connect(bad_db)) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("CREATE TABLE stub(x INTEGER)")
            conn.execute(f"PRAGMA user_version={bad_version}")
            conn.commit()
        assert _journal_mode(bad_db) == "delete"

        with pytest.raises(EarningsError) as exc_info:
            _upgrade(bad_db)
        assert exc_info.value.code == "temporarily_unavailable"
        assert _journal_mode(bad_db) == "delete"


def test_restore_into_wal_destination_preserves_active_wal_reader(tmp_path: Path) -> None:
    """Restoring a DELETE-mode backup into a WAL destination preserves active WAL readers."""
    src = tmp_path / "source.db"
    initialize(src)
    add_person(src, "bob")
    with closing(sqlite3.connect(src)) as conn:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)

    dest = tmp_path / "dest.db"
    initialize(dest)
    add_person(dest, "alice")

    with closing(sqlite3.connect(dest.as_uri() + "?mode=ro", uri=True)) as reader:
        reader.execute("BEGIN")
        before = [r[0] for r in reader.execute("SELECT id FROM people").fetchall()]
        assert before == ["alice"]

        restore(dest, src)

        # Active WAL reader still sees its consistent pre-restore snapshot.
        during = [r[0] for r in reader.execute("SELECT id FROM people").fetchall()]
        assert during == ["alice"]
        reader.commit()

        after = [r[0] for r in reader.execute("SELECT id FROM people").fetchall()]
        assert after == ["bob"]

    assert _journal_mode(dest) == "wal"
    assert integrity(dest) == "ok"


def test_restore_succeeds_when_deadline_expires_on_final_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An expired deadline on SQLITE_DONE must not fail after SQLite already replaced dest."""
    src = tmp_path / "source.db"
    initialize(src)
    add_person(src, "bob")
    src_id = database_id(src)

    dest = tmp_path / "dest.db"
    initialize(dest)
    add_person(dest, "alice")

    ticks = iter([0.0, 100.0, 200.0, 300.0])
    monkeypatch.setattr(
        "earnings_watch.store.database.time.monotonic",
        lambda: next(ticks, 300.0),
    )

    restore(dest, src)

    assert _journal_mode(dest) == "wal"
    assert integrity(dest) == "ok"
    assert database_id(dest) != src_id
    with connect(dest) as db:
        assert [r[0] for r in db.execute("SELECT id FROM people").fetchall()] == ["bob"]


def test_restore_times_out_cleanly_when_wal_writer_locks_destination(
    tmp_path: Path,
) -> None:
    """A WAL writer lock blocking backup() fails closed without replacing destination."""
    src = tmp_path / "source.db"
    initialize(src)
    add_person(src, "bob")

    dest = tmp_path / "dest.db"
    initialize(dest)
    add_person(dest, "alice")
    orig_id = database_id(dest)

    with closing(sqlite3.connect(dest)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE metadata SET value=value WHERE key='database_id'")
        with pytest.raises(EarningsError) as exc_info:
            restore(dest, src)
        assert exc_info.value.code == "temporarily_unavailable"
        writer.rollback()

    assert _journal_mode(dest) == "wal"
    assert integrity(dest) == "ok"
    assert database_id(dest) == orig_id
    with connect(dest) as db:
        assert [r[0] for r in db.execute("SELECT id FROM people").fetchall()] == ["alice"]


def test_restore_staging_failure_during_id_rotation_leaves_destination_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An OperationalError during staged database_id rotation leaves destination completely untouched."""
    src = tmp_path / "source.db"
    initialize(src)
    add_person(src, "bob")

    dest = tmp_path / "dest.db"
    initialize(dest)
    add_person(dest, "alice")
    orig_id = database_id(dest)

    real_connect = sqlite3.connect

    class _FailRotationConn(sqlite3.Connection):
        def execute(self, sql: str, *args, **kwargs):
            if "UPDATE metadata SET value=?" in sql:
                raise sqlite3.OperationalError("injected rotation failure")
            return super().execute(sql, *args, **kwargs)

    def _wrapped_connect(target, *args, **kwargs):
        if ".restore." in str(target):
            return real_connect(target, *args, factory=_FailRotationConn, **kwargs)
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr("earnings_watch.store.database.sqlite3.connect", _wrapped_connect)

    with pytest.raises(EarningsError) as exc_info:
        restore(dest, src)
    assert exc_info.value.code == "temporarily_unavailable"

    # Destination must retain its original data, ID, and WAL mode, with no staged temp files left.
    assert _journal_mode(dest) == "wal"
    assert integrity(dest) == "ok"
    assert database_id(dest) == orig_id
    with connect(dest) as db:
        assert [r[0] for r in db.execute("SELECT id FROM people").fetchall()] == ["alice"]
    assert not list(tmp_path.glob(f".{dest.name}.restore.*"))


def test_restore_rejects_backup_missing_database_id_without_modifying_destination(
    tmp_path: Path,
) -> None:
    """A schema-3 source missing its database_id metadata row fails closed without touching dest."""
    src = tmp_path / "source_no_id.db"
    initialize(src)
    add_person(src, "bob")
    with closing(sqlite3.connect(src)) as conn:
        conn.execute("DELETE FROM metadata WHERE key='database_id'")
        conn.commit()
    assert integrity(src) == "ok"

    dest = tmp_path / "dest.db"
    initialize(dest)
    add_person(dest, "alice")
    orig_id = database_id(dest)

    with pytest.raises(EarningsError) as exc_info:
        restore(dest, src)
    assert exc_info.value.code == "temporarily_unavailable"

    assert _journal_mode(dest) == "wal"
    assert integrity(dest) == "ok"
    assert database_id(dest) == orig_id
    with connect(dest) as db:
        assert [r[0] for r in db.execute("SELECT id FROM people").fetchall()] == ["alice"]
    assert not list(tmp_path.glob(f".{dest.name}.restore.*"))


def test_initialize_calendar_key_is_atomic_and_rejects_empty_existing_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Empty calendar.key fails closed; concurrent key race validates winner & preserves legacy keys."""
    # 1. Existing empty calendar.key must be rejected before publishing DB.
    empty_dir = tmp_path / "empty_key"
    empty_dir.mkdir()
    empty_key = empty_dir / "calendar.key"
    empty_key.write_bytes(b"")
    os.chmod(empty_key, 0o600)
    db_empty = empty_dir / "earnings.db"

    with pytest.raises(EarningsError) as exc_info:
        initialize(db_empty)
    assert exc_info.value.code == "temporarily_unavailable"
    assert not db_empty.exists()

    # 2. Concurrent os.link race where winner is a 0-byte key fails closed and cleans temp files.
    race_bad_dir = tmp_path / "race_empty_key"
    race_bad_dir.mkdir()
    race_bad_key = race_bad_dir / "calendar.key"
    race_bad_db = race_bad_dir / "earnings.db"
    original_link = os.link

    def _race_empty_link(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        if Path(dst) == race_bad_key:
            race_bad_key.write_bytes(b"")
        original_link(src, dst)

    monkeypatch.setattr("earnings_watch.store.database.os.link", _race_empty_link)
    with pytest.raises(EarningsError) as exc_info:
        initialize(race_bad_db)
    assert exc_info.value.code == "temporarily_unavailable"
    assert not race_bad_db.exists()
    assert not list(race_bad_dir.glob(".calendar.key.init.*"))

    # 3. Concurrent os.link race where winner is a valid legacy key preserves it byte-for-byte.
    race_ok_dir = tmp_path / "race_legacy_key"
    race_ok_dir.mkdir()
    race_ok_key = race_ok_dir / "calendar.key"
    race_ok_db = race_ok_dir / "earnings.db"
    legacy_key = b"legacy-key-16byt"

    def _race_legacy_link(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        if Path(dst) == race_ok_key:
            race_ok_key.write_bytes(legacy_key)
            os.chmod(race_ok_key, 0o600)
        original_link(src, dst)

    monkeypatch.setattr("earnings_watch.store.database.os.link", _race_legacy_link)
    initialize(race_ok_db)
    assert race_ok_key.read_bytes() == legacy_key
    assert race_ok_db.is_file()
    assert not list(race_ok_dir.glob(".calendar.key.init.*"))
