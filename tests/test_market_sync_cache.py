"""CLI regression tests using a real WAL and an offline market provider."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from types import SimpleNamespace

import pytest

from earnings_watch import cli
from earnings_watch.maintenance import maintenance_lock
from earnings_watch.store.market import read_fx_rate, upsert_fx_rate

_DAY = "2025-01-08"

# Commit a price that hasn't been checkpointed, then keep the connection alive
# while another process tries to initialize the same store.
_WRITER = """
import sqlite3, sys

db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA locking_mode=" + sys.argv[2])
db.execute("PRAGMA wal_autocheckpoint=0")
db.execute("UPDATE eod_bars SET close=121 WHERE instrument_id='__fx:GBPZAR'")
db.commit()
db.execute("BEGIN EXCLUSIVE")
print("ready", flush=True)
sys.stdin.readline()
db.close()
"""


@pytest.fixture
def sync(settings, monkeypatch):
    monkeypatch.setenv("EARNINGS_WATCH_DATA_DIR", str(settings.data_dir))
    config = settings.data_dir / "test.toml"
    config.write_text("")
    return lambda *args: cli.main(["--config", str(config), "market-sync", *args])


@pytest.mark.parametrize("mode", ["NORMAL", "EXCLUSIVE"])
def test_market_sync_preserves_committed_wal_and_retries(settings, sync, monkeypatch, capsys, mode):
    db = settings.market_db
    upsert_fx_rate(db, base_ccy="GBP", quote_ccy="ZAR", rate=120, trade_date=_DAY)
    original = db.stat()
    requests = []

    def ticker(symbol):
        requests.append(symbol)
        return SimpleNamespace(fast_info={"lastPrice": 1.25})

    monkeypatch.setitem(sys.modules, "yfinance", SimpleNamespace(Ticker=ticker))
    with subprocess.Popen(
        [sys.executable, "-c", _WRITER, str(db), mode],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as writer:
        try:
            assert writer.stdout.readline().strip() == "ready"
            with closing(sqlite3.connect(db, timeout=0)) as reader:
                if mode == "EXCLUSIVE":
                    with pytest.raises(sqlite3.OperationalError) as failed:
                        reader.execute("PRAGMA application_id")
                    assert failed.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
                else:
                    assert reader.execute("SELECT close FROM eod_bars").fetchone() == (121,)
            status = sync()
        finally:
            writer.stdin.close()
    assert writer.returncode == 0
    assert db.stat().st_ino == original.st_ino
    with closing(sqlite3.connect(db)) as reopened:
        assert reopened.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert reopened.execute("SELECT close FROM eod_bars").fetchall() == [(121,)]
    assert status == 3 and not requests
    out, err = capsys.readouterr()
    assert not out and json.loads(err)["error"]["code"] == "temporarily_unavailable"
    assert sync() == 0
    assert requests and json.loads(capsys.readouterr().out)["fx_synced"] > 0
    assert read_fx_rate(db, "GBP", "ZAR") == (121, _DAY)


def test_market_sync_respects_maintenance_lock(settings, sync, capsys):
    with maintenance_lock(settings):
        assert sync() == 3
    assert not settings.market_db.exists()
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "temporarily_unavailable"


@pytest.mark.parametrize("stage", ["fx", "company", "provider_only"])
def test_market_sync_distinguishes_cache_conflict_from_provider_outage(
    seeded, sync, monkeypatch, capsys, stage
):
    # The provider runs after initial validation. Simulate a newer writer
    # upgrading the schema before the next FX or unmapped-company write.
    def ticker(symbol):
        if stage != "provider_only":
            with closing(sqlite3.connect(seeded.market_db)) as db:
                db.execute("PRAGMA user_version=999")
        if stage == "fx":
            return SimpleNamespace(fast_info={"lastPrice": 1.25})
        raise OSError("offline")

    monkeypatch.setitem(sys.modules, "yfinance", SimpleNamespace(Ticker=ticker))
    # This unmapped issuer needs no optional provider package.
    monkeypatch.setitem(sys.modules, "eod_market_data.providers", SimpleNamespace(twelvedata=None))
    status = sync("--source", "absent" if stage == "fx" else "alpha")
    out, err = capsys.readouterr()
    if stage == "provider_only":
        assert status == 0
        result = json.loads(out)
        assert result["fx_synced"] == 0 and result["counts"]["unmapped"] == 1
    else:
        assert status == 1 and not out
        assert json.loads(err)["error"]["code"] == "conflict"
        assert str(seeded.data_dir) not in err
        with closing(sqlite3.connect(seeded.market_db)) as db:
            assert db.execute("PRAGMA user_version").fetchone() == (999,)
