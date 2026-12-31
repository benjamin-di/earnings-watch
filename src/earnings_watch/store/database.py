"""SQLite ownership and transactions. No other package module imports sqlite3."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from earnings_watch.engine.cadence import ESTIMATE_EVIDENCE, is_estimate
from earnings_watch.engine.dividend_dates import states_dividend_date
from earnings_watch.engine.result_links import result_documents
from earnings_watch.errors import EarningsError
from earnings_watch.model.events import Event
from earnings_watch.model.sources import Source
from earnings_watch.symbols import (
    is_valid_exchange,
    is_valid_isin,
    is_valid_ticker,
    normalize_exchange,
    parse_symbol,
    validate_ir_url,
)

Row = dict[str, Any]
SCHEMA = 3
MAX_PENDING_REGISTRATIONS = 100
MAX_DAILY_REGISTRATIONS = 100


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def encode(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def digest(value: Any) -> str:
    return hashlib.sha256(encode(value).encode()).hexdigest()


_BOOKKEEPING_FIELDS = frozenset(
    {
        "first_seen",
        "last_verified",
        "history",
        # The quote and its timing receipts are re-read nightly and vary in whitespace or length.
        # Whatever they prove (date, clock, status, dispute) is compared through its own field.
        "evidence",
        "timing",
        "timing_disputes",
    }
)


def event_fingerprint(doc: Row) -> str:
    """Identity of what a reader sees; changes to it create a revision."""
    visible = {k: v for k, v in doc.items() if k not in _BOOKKEEPING_FIELDS}
    visible["timing"] = _timing_facts([doc["timing"]] if doc.get("timing") else [])
    visible["timing_disputes"] = _timing_facts(doc.get("timing_disputes") or [])
    return digest(visible)


def _timing_facts(candidates: list[Row]) -> list[tuple[Any, ...]]:
    """What each timing candidate claims, without its quote and the day it was re-read."""
    keys = ("kind", "release_time", "release_tz", "withdrawn")
    return sorted({tuple(c.get(k) for k in keys) for c in candidates}, key=repr)


@contextmanager
def connect(path: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    uri = path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
    db = sqlite3.connect(uri, uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=5000")
    if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA:
        db.close()
        raise EarningsError("temporarily_unavailable", "unsupported database schema")
    if not write:
        db.execute("PRAGMA query_only=ON")
    try:
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db
        if write:
            db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def _validate_calendar_key_file(secret: Path) -> None:
    try:
        st = secret.stat()
    except OSError as exc:
        raise EarningsError(
            "temporarily_unavailable", f"calendar.key is unreadable: {exc}"
        ) from exc
    if not secret.is_file() or st.st_size <= 0:
        raise EarningsError("temporarily_unavailable", "calendar.key is empty or invalid")


def _ensure_calendar_key(path: Path) -> None:
    secret = path.parent / "calendar.key"
    if secret.exists():
        _validate_calendar_key_file(secret)
        return
    fd, name = tempfile.mkstemp(prefix=".calendar.key.init.", dir=path.parent)
    staged = Path(name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(secrets.token_bytes(32))
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(staged, 0o600)
        try:
            os.link(staged, secret)
        except FileExistsError:
            _validate_calendar_key_file(secret)
            return
        except OSError as exc:
            raise EarningsError(
                "temporarily_unavailable", f"could not publish calendar key: {exc}"
            ) from exc
    finally:
        staged.unlink(missing_ok=True)


def _ensure_wal(db: sqlite3.Connection) -> None:
    try:
        db.execute("PRAGMA busy_timeout=5000").fetchall()
        rows = db.execute("PRAGMA journal_mode=WAL").fetchall()
    except sqlite3.OperationalError as exc:
        raise EarningsError("temporarily_unavailable", f"could not enable WAL mode: {exc}") from exc
    mode = str(rows[0][0]).lower() if rows else ""
    if mode != "wal":
        raise EarningsError("temporarily_unavailable", f"could not enable WAL mode (got {mode!r})")


def _cleanup_sqlite_files(base: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(f"{base}{suffix}").unlink(missing_ok=True)


def initialize(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _ensure_calendar_key(path)
    if path.exists():
        _upgrade(path)
        with connect(path):
            return
    # Stage schema + WAL setup in a sibling temp file, then publish via os.link so
    # an interrupted init never leaves a 0-byte or half-initialized DB at `path`.
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.init.", dir=path.parent)
    staged = Path(name)
    try:
        os.fchmod(fd, 0o600)
        os.close(fd)
        db = sqlite3.connect(staged, timeout=5)
        try:
            db.executescript(Path(__file__).with_name("schema.sql").read_text())
            db.execute("INSERT INTO metadata VALUES('database_id',?)", (secrets.token_hex(16),))
            db.commit()
            _ensure_wal(db)
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            db.close()
        os.chmod(staged, 0o600)
        try:
            os.link(staged, path)
        except FileExistsError:
            _upgrade(path)
            with connect(path):
                return
        except OSError as exc:
            raise EarningsError(
                "temporarily_unavailable", f"could not publish initialized database: {exc}"
            ) from exc
    finally:
        _cleanup_sqlite_files(staged)


def _normalize_news_link_url(url: str) -> str:
    from urllib.parse import urlsplit, urlunsplit

    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def _ensure_news_links_table(db: sqlite3.Connection) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS company_news_links (
            source_key TEXT NOT NULL REFERENCES sources(key) ON DELETE CASCADE,
            url_hash TEXT NOT NULL,
            canonical_url TEXT NOT NULL,
            provider TEXT NOT NULL DEFAULT '',
            headline TEXT NOT NULL DEFAULT '',
            published_at TEXT,
            gist TEXT NOT NULL DEFAULT '',
            story_key TEXT NOT NULL DEFAULT '',
            origin TEXT NOT NULL DEFAULT 'digest',
            linked_at TEXT NOT NULL,
            PRIMARY KEY (source_key, url_hash)
        )
        """
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_company_news_links_source_pub "
        "ON company_news_links(source_key, published_at DESC, linked_at DESC)"
    )


def _ensure_peer_groups_table(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS peer_group_members (group_name TEXT NOT NULL, source_key TEXT NOT NULL REFERENCES sources(key) ON DELETE CASCADE, added_at TEXT NOT NULL, PRIMARY KEY(group_name, source_key))"
    )


def _upgrade(path: Path) -> None:
    """Explicit initialization upgrades candidate databases in one transaction."""
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=5)
    try:
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 1:
            # A download receipt describes a past personal effect. Retiring the
            # current public document must neither erase it nor block retirement.
            db.execute("ALTER TABLE document_downloads RENAME TO document_downloads_v1")
            db.execute(
                "CREATE TABLE document_downloads (person TEXT NOT NULL REFERENCES people(id) ON DELETE CASCADE, document_id TEXT NOT NULL, path TEXT NOT NULL, sha256 TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY(person,document_id))"
            )
            db.execute("INSERT INTO document_downloads SELECT * FROM document_downloads_v1")
            db.execute("DROP TABLE document_downloads_v1")
            db.execute("CREATE INDEX event_revisions_event ON event_revisions(event_id,rev)")
            db.execute("PRAGMA user_version=2")
            version = 2
        if version == 2:
            db.execute(
                "CREATE TABLE profiles (person TEXT PRIMARY KEY REFERENCES people(id) ON DELETE CASCADE, label TEXT NOT NULL DEFAULT '', revision INTEGER NOT NULL DEFAULT 0, settings TEXT NOT NULL DEFAULT '{}', feed_nonce TEXT NOT NULL DEFAULT '', feed_sha256 TEXT UNIQUE, seen_seq INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE mutes (person TEXT NOT NULL REFERENCES people(id) ON DELETE CASCADE, ticker TEXT NOT NULL, exchange TEXT NOT NULL DEFAULT '', PRIMARY KEY(person,ticker,exchange))"
            )
            db.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("INSERT INTO profiles(person,created_at) SELECT id,? FROM people", (now(),))
            db.execute("INSERT INTO metadata VALUES('database_id',?)", (secrets.token_hex(16),))
            db.execute("PRAGMA user_version=3")
            version = 3
        if version == 3:
            db.execute(
                "CREATE TABLE IF NOT EXISTS ir_assets (id TEXT PRIMARY KEY, source_key TEXT NOT NULL REFERENCES sources(key) ON DELETE CASCADE, event_id TEXT REFERENCES events(id) ON DELETE SET NULL, url TEXT NOT NULL, category TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', published_date TEXT, period TEXT, evidence TEXT NOT NULL DEFAULT '', evidence_url TEXT NOT NULL DEFAULT '', first_seen TEXT NOT NULL, doc TEXT NOT NULL DEFAULT '{}', UNIQUE(source_key, url))"
            )
            db.execute("CREATE INDEX IF NOT EXISTS ir_assets_source ON ir_assets(source_key)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS coverage_verdicts (source_key TEXT NOT NULL REFERENCES sources(key) ON DELETE CASCADE, fiscal_period TEXT NOT NULL, slot TEXT NOT NULL, status TEXT NOT NULL, evidence_url TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL DEFAULT '', checked_at TEXT NOT NULL, next_retry_at TEXT NOT NULL, PRIMARY KEY(source_key, fiscal_period, slot))"
            )
            _ensure_news_links_table(db)
            _ensure_peer_groups_table(db)
        elif version != SCHEMA:
            raise EarningsError("temporarily_unavailable", "unsupported database schema")
        db.commit()
        _ensure_wal(db)
    except BaseException:
        if db.in_transaction:
            db.rollback()
        raise
    finally:
        db.close()


def backup(path: Path, destination: Path) -> None:
    if destination.resolve() == path.resolve() or destination.exists():
        raise EarningsError("invalid_argument", "backup destination must be a new file")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=".backup-", dir=destination.parent)
    os.close(fd)
    staged = Path(name)
    try:
        with connect(path) as db:
            target = sqlite3.connect(staged)
            try:
                db.backup(target)
            finally:
                target.close()
        # Publish only a complete backup, without replacing a concurrent backup.
        os.link(staged, destination)
    finally:
        staged.unlink(missing_ok=True)


def integrity(path: Path) -> str:
    with connect(path) as db:
        return str(db.execute("PRAGMA integrity_check").fetchone()[0])


def _next_revision(db: sqlite3.Connection, event_id: str, current: int = 0) -> int:
    historical = db.execute(
        "SELECT coalesce(max(rev),0) FROM event_revisions WHERE event_id=?", (event_id,)
    ).fetchone()[0]
    return max(current, historical) + 1


class LibraryReader:
    def __init__(self, path: Path):
        self.path = path

    def sources(self) -> list[Source]:
        with connect(self.path) as db:
            return [
                Source.model_validate_json(row[0])
                for row in db.execute("SELECT doc FROM sources ORDER BY key")
            ]

    def peer_groups(self) -> dict[str, list[str]]:
        """Companies the operator keeps for comparison, by group. Nobody follows them."""
        with connect(self.path) as db:
            try:
                rows = db.execute(
                    "SELECT group_name, source_key FROM peer_group_members ORDER BY 1, 2"
                ).fetchall()
            except sqlite3.OperationalError:
                return {}  # an older database, before its next explicit initialization
        groups: dict[str, list[str]] = {}
        for group, key in rows:
            groups.setdefault(group, []).append(key)
        return groups

    def peer_keys(self) -> set[str]:
        return {key for keys in self.peer_groups().values() for key in keys}

    def events(self) -> list[Row]:
        with connect(self.path) as db:
            return [
                {**json.loads(row["doc"]), "revision": row["rev"]}
                for row in db.execute("SELECT doc,rev FROM events ORDER BY date,id")
            ]

    def documents(self) -> list[Row]:
        with connect(self.path) as db:
            return [
                json.loads(row[0]) for row in db.execute("SELECT doc FROM documents ORDER BY id")
            ]

    def release_times(self) -> dict[str, str]:
        """When the regulator accepted each results filing, by event id."""
        with connect(self.path) as db:
            rows = db.execute("SELECT event_id,doc FROM release_watch").fetchall()
        found: dict[str, str] = {}
        for row in rows:
            doc = json.loads(row["doc"])
            at = doc.get("released_at") or doc.get("release_at")
            if at:
                found[row["event_id"]] = str(at)
        return found

    def result_documents(self) -> list[Row]:
        """Verified documents plus issuer files that match a results event by fiscal period."""
        documents = self.documents()
        have = {(d["event_id"], d["url"]) for d in documents}
        linked = result_documents(self.events(), self.ir_assets())
        return documents + [d for d in linked if (d["event_id"], d["url"]) not in have]

    def ir_assets(self, source_key: str | None = None) -> list[Row]:
        with connect(self.path) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ir_assets'"
            ).fetchone():
                return []
            if source_key is not None:
                rows = db.execute(
                    "SELECT doc FROM ir_assets WHERE source_key=? ORDER BY first_seen DESC, id ASC",
                    (source_key,),
                )
            else:
                rows = db.execute("SELECT doc FROM ir_assets ORDER BY first_seen DESC, id ASC")
            return [json.loads(row[0]) for row in rows]

    def ir_asset(self, asset_id: str) -> Row | None:
        if not asset_id or len(asset_id) > 64:
            return None
        with connect(self.path) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ir_assets'"
            ).fetchone():
                return None
            row = db.execute("SELECT doc FROM ir_assets WHERE id=?", (asset_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def coverage_verdicts(self, source_key: str | None = None) -> list[Row]:
        with connect(self.path) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coverage_verdicts'"
            ).fetchone():
                return []
            if source_key is not None:
                rows = db.execute(
                    "SELECT source_key, fiscal_period, slot, status, evidence_url, evidence, checked_at, next_retry_at FROM coverage_verdicts WHERE source_key=?",
                    (source_key,),
                )
            else:
                rows = db.execute(
                    "SELECT source_key, fiscal_period, slot, status, evidence_url, evidence, checked_at, next_retry_at FROM coverage_verdicts"
                )
            return [dict(r) for r in rows]

    def news_links(self, source_key: str, limit: int = 50) -> list[Row]:
        if not source_key:
            return []
        bounded = max(1, min(int(limit), 200))
        with connect(self.path) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='company_news_links'"
            ).fetchone():
                return []
            rows = db.execute(
                """
                SELECT source_key, url_hash, canonical_url, provider, headline,
                       published_at, gist, story_key, origin, linked_at
                FROM company_news_links
                WHERE source_key = ?
                ORDER BY COALESCE(NULLIF(published_at, ''), linked_at) DESC, linked_at DESC, url_hash ASC
                LIMIT ?
                """,
                (source_key, bounded),
            ).fetchall()
            return [dict(row) for row in rows]

    def changes(self, seq: int, limit: int) -> list[Row]:
        with connect(self.path) as db:
            return [
                dict(row) | {"doc": json.loads(row["doc"])}
                for row in db.execute(
                    "SELECT * FROM event_revisions WHERE seq>? ORDER BY seq LIMIT ?", (seq, limit)
                )
            ]

    def status(self) -> Row:
        with connect(self.path) as db:
            run = db.execute("SELECT * FROM runs ORDER BY started DESC LIMIT 1").fetchone()
            return {
                "sources": db.execute("SELECT count(*) FROM sources").fetchone()[0],
                "events": db.execute("SELECT count(*) FROM events").fetchone()[0],
                "documents": db.execute("SELECT count(*) FROM documents").fetchone()[0],
                "sequence": db.execute(
                    "SELECT coalesce(max(seq),0) FROM event_revisions"
                ).fetchone()[0],
                "last_run": dict(run) if run else None,
                "last_sweep": (
                    dict(sweep)
                    if (
                        sweep := db.execute(
                            "SELECT * FROM runs WHERE kind='sweep' ORDER BY started DESC LIMIT 1"
                        ).fetchone()
                    )
                    else None
                ),
                # The last completed check of every company. Retries cover only failed ones, and
                # an aborted run stopped early, so neither says the catalogue is current.
                "last_full_sweep": (
                    dict(full)
                    if (
                        full := db.execute(
                            """
                            SELECT * FROM runs
                            WHERE kind='sweep' AND ended IS NOT NULL
                              AND coalesce(json_extract(doc,'$.retry_attempt'),0)=0
                              AND coalesce(json_extract(doc,'$.aborted'),0)=0
                              AND coalesce(json_extract(doc,'$.partial'),0)=0
                            ORDER BY started DESC LIMIT 1
                            """
                        ).fetchone()
                    )
                    else None
                ),
            }


class Catalogue(LibraryReader):
    """Maintenance writer. Never passed to serving code."""

    def overrides(self) -> list[Row]:
        with connect(self.path) as db:
            return [
                dict(row) | {"doc": json.loads(row["doc"])}
                for row in db.execute("SELECT * FROM overrides")
            ]

    def set_peer_group(self, group: str, keys: set[str]) -> None:
        """Replace the members of `group`; an empty set removes it. Follows never change."""
        with connect(self.path, write=True) as db:
            _ensure_peer_groups_table(db)
            known = {row[0] for row in db.execute("SELECT key FROM sources")}
            if missing := sorted(keys - known):
                raise EarningsError("invalid_argument", f"unknown companies: {', '.join(missing)}")
            held = {
                row[0]
                for row in db.execute(
                    "SELECT source_key FROM peer_group_members WHERE group_name=?", (group,)
                )
            }
            db.executemany(
                "DELETE FROM peer_group_members WHERE group_name=? AND source_key=?",
                [(group, key) for key in sorted(held - keys)],
            )
            db.executemany(
                "INSERT INTO peer_group_members VALUES(?,?,?)",
                [(group, key, now()) for key in sorted(keys - held)],
            )

    def put_source(self, source: Source, *, claim_requests: bool = True) -> None:
        """Store a company; by default it also answers the open requests that name it."""
        source_exchange = source.exchange or ""
        with connect(self.path, write=True) as db:
            db.execute(
                "INSERT INTO sources(key,ticker,exchange,doc) VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE SET ticker=excluded.ticker,exchange=excluded.exchange,doc=excluded.doc",
                (source.key, source.ticker, source_exchange, source.model_dump_json()),
            )
            registered = db.execute(
                "SELECT id,person,ticker,exchange,origin FROM follows WHERE source_key=?",
                (source.key,),
            ).fetchall()
            changed_people: set[str] = set()
            for row in registered:
                if row["ticker"] == source.ticker and row["exchange"] == source_exchange:
                    continue
                db.execute(
                    "DELETE FROM follows WHERE source_key IS NULL AND person=? AND ticker=? AND exchange=? AND origin=?",
                    (row["person"], source.ticker, source_exchange, row["origin"]),
                )
                duplicate = db.execute(
                    "SELECT id FROM follows WHERE person=? AND ticker=? AND exchange=? AND origin=? AND id!=?",
                    (row["person"], source.ticker, source_exchange, row["origin"], row["id"]),
                ).fetchone()
                if duplicate:
                    db.execute("DELETE FROM follows WHERE id=?", (row["id"],))
                else:
                    db.execute(
                        "UPDATE follows SET ticker=?, exchange=? WHERE id=?",
                        (source.ticker, source_exchange, row["id"]),
                    )
                changed_people.add(row["person"])
            for person in changed_people:
                db.execute("UPDATE profiles SET revision=revision+1 WHERE person=?", (person,))
            if not claim_requests:
                return
            pending = db.execute(
                "SELECT id,person,origin FROM follows WHERE source_key IS NULL AND (ticker=? OR (? IS NOT NULL AND json_extract(hints,'$.isin')=?)) AND (exchange='' OR exchange=?)",
                (source.ticker, source.isin, source.isin, source_exchange),
            ).fetchall()
            for row in pending:
                duplicate = db.execute(
                    "SELECT id FROM follows WHERE person=? AND ticker=? AND exchange=? AND origin=? AND id!=?",
                    (row["person"], source.ticker, source_exchange, row["origin"], row["id"]),
                ).fetchone()
                if duplicate:
                    db.execute("DELETE FROM follows WHERE id=?", (row["id"],))
                else:
                    db.execute(
                        "UPDATE follows SET source_key=?,ticker=?,exchange=?,state='registered',reason='' WHERE id=?",
                        (source.key, source.ticker, source_exchange, row["id"]),
                    )
                db.execute(
                    "UPDATE profiles SET revision=revision+1 WHERE person=?", (row["person"],)
                )

    def has_pending_registrations(self) -> bool:
        with connect(self.path) as db:
            return (
                db.execute("SELECT 1 FROM follows WHERE source_key IS NULL LIMIT 1").fetchone()
                is not None
            )

    def record_registration_error(self, ticker: str, exchange: str, reason: str) -> None:
        cleaned = reason.strip()[:240]
        with connect(self.path, write=True) as db:
            db.execute(
                "UPDATE follows SET reason=? WHERE source_key IS NULL AND ticker=? AND exchange=?",
                (cleaned, ticker, exchange),
            )

    def commit_issuer(
        self,
        source_key: str,
        events: list[Event],
        *,
        run_id: str,
        authoritative: bool = False,
        removal_cap: int = 3,
        today: date | None = None,
    ) -> None:
        today_iso = (today or datetime.now(timezone.utc).date()).isoformat()
        with connect(self.path, write=True) as db:
            old = {
                row["id"]: row
                for row in db.execute("SELECT * FROM events WHERE source_key=?", (source_key,))
            }
            missing = set(old) - {event.id for event in events}
            expired_expected = {
                event_id
                for event_id in missing
                if old[event_id]["date"] < today_iso
                and json.loads(old[event_id]["doc"]).get("status") == "expected"
            }
            # An issuer has one estimate; the one it replaces was never anybody's statement.
            replaced_estimates = {
                event_id
                for event_id in missing
                if (held := json.loads(old[event_id]["doc"])).get("status") == "expected"
                and str(held.get("evidence") or "").startswith(ESTIMATE_EVIDENCE)
                and any(is_estimate(event) for event in events)
            }
            # Accepted before the rule existed: the quote never stated a dividend date.
            unsupported = {
                event_id
                for event_id in missing
                if (held := json.loads(old[event_id]["doc"])).get("type") == "dividend"
                and not states_dividend_date(
                    date.fromisoformat(old[event_id]["date"]), str(held.get("evidence") or "")
                )
            }
            if (
                authoritative
                and len(missing - expired_expected - unsupported - replaced_estimates) > removal_cap
            ):
                raise EarningsError("temporarily_unavailable", "automatic removal cap exceeded")
            for event in events:
                if (
                    event.issuer_key != source_key
                    or event.id != f"{event.type}:{source_key}:{event.period}"
                ):
                    raise EarningsError(
                        "invalid_argument", "event identity disagrees with its source"
                    )
                doc = event.model_dump(mode="json")
                # Verification freshness must not create a revision or calendar churn.
                fingerprint = event_fingerprint(doc)
                prior = old.get(event.id)
                # Compare documents, not stored digests: those may predate the current field list.
                if prior and event_fingerprint(json.loads(prior["doc"])) == fingerprint:
                    db.execute(
                        "UPDATE events SET doc=?,fingerprint=? WHERE id=?",
                        (encode(doc), fingerprint, event.id),
                    )
                    continue
                rev = _next_revision(db, event.id, prior["rev"] if prior else 0)
                change = (
                    "added"
                    if prior is None
                    else "redated"
                    if prior["date"] != str(event.date)
                    else "updated"
                )
                db.execute(
                    "INSERT INTO events VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET date=excluded.date,rev=excluded.rev,fingerprint=excluded.fingerprint,doc=excluded.doc",
                    (event.id, source_key, str(event.date), rev, fingerprint, encode(doc)),
                )
                db.execute(
                    "INSERT INTO event_revisions(event_id,rev,change,doc,run_id,at) VALUES(?,?,?,?,?,?)",
                    (event.id, rev, change, encode(doc), run_id, now()),
                )
            from earnings_watch.model.sources import same_day_dedupe_key

            kept_non_earnings = {
                key
                for event in events
                if (key := same_day_dedupe_key(event.type, event.period, event.date)) is not None
            }
            superseded_same_day: set[str] = set()
            for old_id in missing:
                old_doc = json.loads(old[old_id]["doc"])
                old_key = same_day_dedupe_key(
                    old_doc.get("type", ""),
                    str(old_doc.get("period", "")),
                    old[old_id]["date"],
                )
                if old_key is not None and old_key in kept_non_earnings:
                    superseded_same_day.add(old_id)
            to_remove = (
                missing
                if authoritative
                else expired_expected | superseded_same_day | unsupported | replaced_estimates
            )
            for event_id in to_remove:
                row = old[event_id]
                db.execute(
                    "INSERT INTO event_revisions(event_id,rev,change,doc,run_id,at) VALUES(?,?,?,?,?,?)",
                    (
                        event_id,
                        _next_revision(db, event_id, row["rev"]),
                        "removed",
                        row["doc"],
                        run_id,
                        now(),
                    ),
                )
                db.execute("DELETE FROM events WHERE id=?", (event_id,))

    def state(self, table: str, key: str) -> Row:
        if table not in {"fetch_state", "heal_state", "release_watch"}:
            raise ValueError("unsupported state table")
        column = "event_id" if table == "release_watch" else "key"
        with connect(self.path) as db:
            row = db.execute(f"SELECT doc FROM {table} WHERE {column}=?", (key,)).fetchone()
            return json.loads(row[0]) if row else {}

    def set_state(self, table: str, key: str, doc: Row) -> None:
        if table not in {"fetch_state", "heal_state", "release_watch"}:
            raise ValueError("unsupported state table")
        with connect(self.path, write=True) as db:
            db.execute(f"INSERT OR REPLACE INTO {table} VALUES(?,?)", (key, encode(doc)))
            if table == "fetch_state" and key.startswith("cache:"):
                db.execute(
                    "DELETE FROM fetch_state WHERE key IN (SELECT key FROM fetch_state WHERE key LIKE 'cache:%' ORDER BY rowid DESC LIMIT -1 OFFSET 64)"
                )

    def put_cache(self, key: str, doc: Row, max_bytes: int) -> None:
        if not key.startswith("cache:"):
            raise ValueError("cache key must be namespaced")
        with connect(self.path, write=True) as db:
            db.execute("INSERT OR REPLACE INTO fetch_state VALUES(?,?)", (key, encode(doc)))
            rows = list(
                db.execute(
                    "SELECT key,length(CAST(doc AS BLOB)) AS size FROM fetch_state WHERE key LIKE 'cache:%' ORDER BY rowid DESC"
                )
            )
            used = 0
            for index, row in enumerate(rows):
                used += row["size"]
                if used > max_bytes or index >= 64:
                    db.execute("DELETE FROM fetch_state WHERE key=?", (row["key"],))

    def run(self, run_id: str, kind: str, doc: Row, *, exit_code: int | None = None) -> None:
        with connect(self.path, write=True) as db:
            db.execute(
                "INSERT INTO runs VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET ended=excluded.ended,exit=excluded.exit,doc=excluded.doc",
                (
                    run_id,
                    kind,
                    now(),
                    now() if exit_code is not None else None,
                    exit_code,
                    encode(doc),
                ),
            )

    def active_keys(self) -> set[str]:
        with connect(self.path) as db:
            return {
                row[0]
                for row in db.execute(
                    "SELECT DISTINCT source_key FROM follows WHERE source_key IS NOT NULL"
                )
            }

    def put_document(self, doc: Row) -> None:
        with connect(self.path, write=True) as db:
            existing = db.execute("SELECT doc FROM documents WHERE id=?", (doc["id"],)).fetchone()
            if existing:
                prior = json.loads(existing[0])
                doc = doc | {
                    "first_seen": prior["first_seen"],
                    "sha256": doc.get("sha256") or prior.get("sha256", ""),
                }
            db.execute(
                "INSERT INTO documents VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET sha256=excluded.sha256,doc=excluded.doc",
                (doc["id"], doc["event_id"], doc["url"], doc.get("sha256", ""), encode(doc)),
            )

    def put_ir_asset(self, asset: Row) -> None:
        with connect(self.path, write=True) as db:
            existing = db.execute(
                "SELECT doc FROM ir_assets WHERE source_key=? AND url=?",
                (asset["source_key"], asset["url"]),
            ).fetchone()
            if existing:
                prior = json.loads(existing[0])
                asset = asset | {
                    "id": prior["id"],
                    "first_seen": prior["first_seen"],
                }
            first_seen = asset.get("first_seen") or now()
            asset = asset | {"first_seen": first_seen}
            db.execute(
                """
                INSERT INTO ir_assets(
                    id, source_key, event_id, url, category, title,
                    published_date, period, evidence, evidence_url, first_seen, doc
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(source_key, url) DO UPDATE SET
                    event_id=COALESCE(excluded.event_id, ir_assets.event_id),
                    category=excluded.category,
                    title=excluded.title,
                    published_date=COALESCE(excluded.published_date, ir_assets.published_date),
                    period=COALESCE(excluded.period, ir_assets.period),
                    evidence=excluded.evidence,
                    evidence_url=excluded.evidence_url,
                    doc=excluded.doc
                """,
                (
                    asset["id"],
                    asset["source_key"],
                    asset.get("event_id"),
                    asset["url"],
                    asset["category"],
                    asset.get("title", ""),
                    asset.get("published_date"),
                    asset.get("period"),
                    asset.get("evidence", ""),
                    asset.get("evidence_url", ""),
                    first_seen,
                    encode(asset),
                ),
            )

    def put_coverage_verdict(
        self,
        *,
        source_key: str,
        fiscal_period: str,
        slot: str,
        status: str,
        evidence_url: str = "",
        evidence: str = "",
        checked_at: str | None = None,
        next_retry_at: str,
    ) -> None:
        with connect(self.path, write=True) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS coverage_verdicts (source_key TEXT NOT NULL REFERENCES sources(key) ON DELETE CASCADE, fiscal_period TEXT NOT NULL, slot TEXT NOT NULL, status TEXT NOT NULL, evidence_url TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL DEFAULT '', checked_at TEXT NOT NULL, next_retry_at TEXT NOT NULL, PRIMARY KEY(source_key, fiscal_period, slot))"
            )
            db.execute(
                """
                INSERT INTO coverage_verdicts(
                    source_key, fiscal_period, slot, status,
                    evidence_url, evidence, checked_at, next_retry_at
                ) VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(source_key, fiscal_period, slot) DO UPDATE SET
                    status=excluded.status,
                    evidence_url=excluded.evidence_url,
                    evidence=excluded.evidence,
                    checked_at=excluded.checked_at,
                    next_retry_at=excluded.next_retry_at
                """,
                (
                    source_key,
                    fiscal_period,
                    slot,
                    status,
                    evidence_url,
                    evidence,
                    checked_at or now(),
                    next_retry_at,
                ),
            )

    def record_download(self, person: str, doc: Row, path: Path, sha: str) -> None:
        with connect(self.path, write=True) as db:
            row = db.execute("SELECT doc FROM documents WHERE id=?", (doc["id"],)).fetchone()
            if row is None:
                raise EarningsError("not_found", "document is absent from the catalogue")
            updated = json.loads(row[0]) | {"sha256": sha}
            db.execute(
                "UPDATE documents SET sha256=?,doc=? WHERE id=?", (sha, encode(updated), doc["id"])
            )
            db.execute(
                "INSERT INTO document_downloads VALUES(?,?,?,?,?) ON CONFLICT(person,document_id) DO UPDATE SET path=excluded.path,sha256=excluded.sha256,at=excluded.at",
                (person, doc["id"], str(path), sha, now()),
            )

    def record_blob(self, sha: str, path: Path, size: int, max_bytes: int) -> list[Row]:
        with connect(self.path, write=True) as db:
            db.execute(
                "INSERT INTO blobs VALUES(?,?,?,?,?) ON CONFLICT(sha256) DO UPDATE SET last_used=excluded.last_used",
                (sha, size, str(path), now(), now()),
            )
            removed, used = [], 0
            for row in db.execute("SELECT * FROM blobs ORDER BY last_used DESC,sha256"):
                used += row["size"]
                if used > max_bytes:
                    removed.append(dict(row))
            for row in removed:
                db.execute("DELETE FROM blobs WHERE sha256=?", (row["sha256"],))
            return removed

    def blob_keys(self) -> set[str]:
        with connect(self.path) as db:
            return {row[0] for row in db.execute("SELECT sha256 FROM blobs")}

    def upsert_news_links(self, links: list[Row]) -> tuple[int, int]:
        """Upsert verified company news links. Unknown source_keys are skipped cleanly."""
        if not links:
            return 0, 0
        upserted = 0
        skipped = 0
        timestamp = now()
        with connect(self.path, write=True) as db:
            _ensure_news_links_table(db)
            known_sources = {str(row[0]) for row in db.execute("SELECT key FROM sources")}
            for item in links:
                source_key = str(item.get("source_key") or "").strip()
                canonical_url = str(item.get("canonical_url") or item.get("url") or "").strip()
                headline = str(item.get("headline") or "").strip()[:500]
                if (
                    not source_key
                    or source_key not in known_sources
                    or not canonical_url
                    or not headline
                ):
                    skipped += 1
                    continue
                norm_key_url = _normalize_news_link_url(canonical_url)
                url_hash = hashlib.sha256(norm_key_url.encode("utf-8")).hexdigest()[:32]
                provider = str(item.get("provider") or "").strip().lower()[:64]
                raw_pub = item.get("published_at")
                published_at = (
                    str(raw_pub).strip()[:64]
                    if raw_pub is not None and str(raw_pub).strip()
                    else None
                )
                gist = str(item.get("gist") or "").strip()[:1000]
                story_key = str(item.get("story_key") or "").strip()[:128]
                origin = str(item.get("origin") or "digest").strip()[:64] or "digest"
                linked_at = str(item.get("linked_at") or "").strip() or timestamp
                db.execute(
                    """
                    INSERT INTO company_news_links(
                        source_key, url_hash, canonical_url, provider, headline,
                        published_at, gist, story_key, origin, linked_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_key, url_hash) DO UPDATE SET
                        canonical_url=excluded.canonical_url,
                        provider=CASE WHEN excluded.provider != '' THEN excluded.provider ELSE company_news_links.provider END,
                        headline=CASE WHEN excluded.headline != '' THEN excluded.headline ELSE company_news_links.headline END,
                        published_at=COALESCE(NULLIF(excluded.published_at, ''), company_news_links.published_at),
                        gist=CASE WHEN excluded.gist != '' THEN excluded.gist ELSE company_news_links.gist END,
                        story_key=CASE WHEN excluded.story_key != '' THEN excluded.story_key ELSE company_news_links.story_key END,
                        origin=CASE WHEN excluded.origin != '' THEN excluded.origin ELSE company_news_links.origin END,
                        linked_at=excluded.linked_at
                    """,
                    (
                        source_key,
                        url_hash,
                        canonical_url,
                        provider,
                        headline,
                        published_at,
                        gist,
                        story_key,
                        origin,
                        linked_at,
                    ),
                )
                upserted += 1
        return upserted, skipped


def add_person(path: Path, person: str, *, token: str | None = None) -> None:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", person):
        raise EarningsError("invalid_argument", "invalid person id")
    if token is not None and len(token) < 32:
        raise EarningsError("invalid_argument", "tokens must contain at least 32 characters")
    with connect(path, write=True) as db:
        db.execute("DELETE FROM metadata WHERE key=?", ("blocked:" + person,))
        db.execute(
            "INSERT INTO people(id,display_name,token_sha256) VALUES(?,?,?)",
            (person, person, hashlib.sha256(token.encode()).hexdigest() if token else None),
        )
        db.execute(
            "INSERT INTO profiles(person,settings,created_at) VALUES(?,?,?)",
            (person, '{"results":true,"brief":false,"urgent":false,"hour":8}', now()),
        )


def people(path: Path) -> list[Row]:
    with connect(path) as db:
        return [
            dict(row)
            for row in db.execute("SELECT id,display_name,timezone FROM people ORDER BY id")
        ]


def token_hash(path: Path, person: str) -> str | None:
    with connect(path) as db:
        row = db.execute("SELECT token_sha256 FROM people WHERE id=?", (person,)).fetchone()
        return row[0] if row else None


# Public alias so callers outside store/ can handle database failures.
DatabaseError = sqlite3.Error


def _scoped_sequence(db: sqlite3.Connection, event_ids: list[str]) -> int:
    return int(
        db.execute(
            "SELECT coalesce(max(seq),0) FROM event_revisions WHERE event_id IN (SELECT value FROM json_each(?))",
            (json.dumps(event_ids),),
        ).fetchone()[0]
    )


class PersonalStore:
    def __init__(self, path: Path, person: str):
        self.path, self.person = path, person
        with connect(path) as db:
            if not db.execute("SELECT 1 FROM people WHERE id=?", (person,)).fetchone():
                raise EarningsError("unauthorized", "unknown person")

    def follows(self) -> list[Row]:
        with connect(self.path) as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT f.source_key,f.ticker,f.exchange,f.origin,f.state,f.reason,f.hints,"
                    "coalesce(json_extract(s.doc,'$.name'),json_extract(f.hints,'$.name'),'') AS company_name "
                    "FROM follows f LEFT JOIN sources s ON s.key=f.source_key "
                    "WHERE f.person=? ORDER BY f.ticker,f.exchange,f.origin",
                    (self.person,),
                )
            ]

    def watch(
        self,
        ticker: str,
        exchange: str = "",
        *,
        origin: str = "manual",
        isin: str | None = None,
        name: str | None = None,
        ir_url: str | None = None,
        revision: int | None = None,
    ) -> Row:
        raw_input = ticker.strip()
        explicit_exchange = normalize_exchange(exchange)
        if explicit_exchange and not is_valid_exchange(explicit_exchange):
            raise EarningsError("invalid_argument", "invalid ticker or exchange")
        if isin and not is_valid_isin(isin):
            raise EarningsError("invalid_argument", "invalid ISIN")
        cleaned_ir_url = validate_ir_url(ir_url) if ir_url and ir_url.strip() else None
        with connect(self.path, write=True) as db:
            check_revision(db, self.person, revision)
            matches: list[sqlite3.Row] = []
            # Check exact company-name match before symbol parsing so names with ':' or '.CO' match cleanly.
            if raw_input:
                needle = raw_input.casefold()
                all_sources = list(
                    db.execute(
                        "SELECT key,ticker,exchange,json_extract(doc,'$.name') AS name FROM sources "
                        "WHERE (?='' OR exchange=?)",
                        (explicit_exchange, explicit_exchange),
                    )
                )
                matches = [r for r in all_sources if (r["name"] or "").casefold() == needle]
            if matches:
                parsed_ticker, parsed_exchange = matches[0]["ticker"], matches[0]["exchange"]
            else:
                parsed_ticker, parsed_exchange = parse_symbol(ticker, exchange)
                if isin is None and is_valid_isin(parsed_ticker):
                    isin = parsed_ticker
                if parsed_exchange and not is_valid_exchange(parsed_exchange):
                    raise EarningsError("invalid_argument", "invalid ticker or exchange")
                matches = list(
                    db.execute(
                        "SELECT key,ticker,exchange,json_extract(doc,'$.name') AS name FROM sources "
                        "WHERE (ticker=? OR json_extract(doc,'$.isin')=?) AND (?='' OR exchange=?)",
                        (parsed_ticker, isin or parsed_ticker, parsed_exchange, parsed_exchange),
                    )
                )
                # Only allow substring company-name fallback when the input is not a valid ticker/ISIN,
                # so short real tickers (e.g. ON, MP, T, APP) are never hijacked by existing company names.
                if (
                    not matches
                    and raw_input
                    and not is_valid_ticker(parsed_ticker)
                    and not is_valid_isin(parsed_ticker)
                ):
                    needle = raw_input.casefold()
                    all_sources = list(
                        db.execute(
                            "SELECT key,ticker,exchange,json_extract(doc,'$.name') AS name FROM sources "
                            "WHERE (?='' OR exchange=?)",
                            (explicit_exchange, explicit_exchange),
                        )
                    )
                    matches = [r for r in all_sources if needle in (r["name"] or "").casefold()]
            if len(matches) > 1:
                return {"state": "ambiguous", "candidates": [dict(row) for row in matches]}
            if matches:
                parsed_ticker, parsed_exchange = matches[0]["ticker"], matches[0]["exchange"]
            elif not is_valid_ticker(parsed_ticker):
                if raw_input and " " in raw_input:
                    raise EarningsError(
                        "invalid_argument",
                        f"No tracked company matched '{raw_input}'. To start tracking a new company, enter its ticker (e.g. NVDA, 7203.T) or ISIN.",
                    )
                raise EarningsError("invalid_argument", "invalid ticker or exchange")
            existing = db.execute(
                "SELECT id,state,hints,origin FROM follows WHERE person=? AND ticker=? AND exchange=? AND origin=?",
                (self.person, parsed_ticker, parsed_exchange, origin),
            ).fetchone()
            # When updating an IR URL hint, also find an existing queued holding (e.g. holdings:upload)
            # owned by this person so we update it in place instead of creating a duplicate manual row.
            if existing is None and cleaned_ir_url and not matches:
                existing = db.execute(
                    "SELECT id,state,hints,origin FROM follows WHERE person=? AND ticker=? AND exchange=? AND state='queued' ORDER BY id ASC LIMIT 1",
                    (self.person, parsed_ticker, parsed_exchange),
                ).fetchone()
            if existing:
                if existing["state"] == "queued" and cleaned_ir_url:
                    hints = json.loads(existing["hints"] or "{}")
                    if hints.get("ir_url") == cleaned_ir_url and (
                        not name or hints.get("name") == name
                    ):
                        return {"state": "queued", "source_key": None, "updated": False}
                    day = now()[:10]
                    quota = db.execute(
                        "SELECT used FROM registration_quotas WHERE person=? AND day=?",
                        (self.person, day),
                    ).fetchone()
                    if quota and quota[0] >= MAX_DAILY_REGISTRATIONS:
                        raise EarningsError("over_cap", "daily registration limit reached")
                    db.execute(
                        "INSERT INTO registration_quotas VALUES(?,?,1) ON CONFLICT(person,day) DO UPDATE SET used=used+1",
                        (self.person, day),
                    )
                    hints["ir_url"] = cleaned_ir_url
                    hints["hint_updated_at"] = now()
                    if name:
                        hints["name"] = name
                    db.execute(
                        "UPDATE follows SET hints=?,reason='' WHERE id=?",
                        (encode(hints), existing["id"]),
                    )
                    db.execute(
                        "UPDATE profiles SET revision=revision+1 WHERE person=?", (self.person,)
                    )
                    return {"state": "queued", "source_key": None, "updated": True}
                return {"state": existing["state"]}
            if (
                db.execute(
                    "SELECT count(*) FROM follows WHERE person=?", (self.person,)
                ).fetchone()[0]
                >= 200
            ):
                raise EarningsError("over_cap", "follow limit reached")
            if not matches:
                if (
                    db.execute(
                        "SELECT count(*) FROM follows WHERE person=? AND state='queued'",
                        (self.person,),
                    ).fetchone()[0]
                    >= MAX_PENDING_REGISTRATIONS
                ):
                    raise EarningsError(
                        "over_cap",
                        f"at most {MAX_PENDING_REGISTRATIONS} company requests can be pending at once",
                    )
                quota = db.execute(
                    "SELECT used FROM registration_quotas WHERE person=? AND day=?",
                    (self.person, now()[:10]),
                ).fetchone()
                if quota and quota[0] >= MAX_DAILY_REGISTRATIONS:
                    raise EarningsError("over_cap", "daily registration limit reached")
                db.execute(
                    "INSERT INTO registration_quotas VALUES(?,?,1) ON CONFLICT(person,day) DO UPDATE SET used=used+1",
                    (self.person, now()[:10]),
                )
            key = matches[0]["key"] if matches else None
            state = "registered" if key else "queued"
            hints_doc: dict[str, Any] = {"isin": isin, "name": name}
            if cleaned_ir_url:
                hints_doc["ir_url"] = cleaned_ir_url
            db.execute(
                "INSERT INTO follows(person,source_key,ticker,exchange,origin,state,hints,added_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    self.person,
                    key,
                    parsed_ticker,
                    parsed_exchange,
                    origin,
                    state,
                    encode(hints_doc),
                    now(),
                ),
            )
            db.execute("UPDATE profiles SET revision=revision+1 WHERE person=?", (self.person,))
            return {"state": state, "source_key": key}

    def unwatch(
        self,
        ticker: str,
        exchange: str | None = None,
        *,
        revision: int | None = None,
        include_holdings: bool = True,
    ) -> Row:
        parsed_ticker, parsed_exchange = parse_symbol(ticker, "" if exchange is None else exchange)
        wildcard = exchange is None and parsed_exchange == ""
        with connect(self.path, write=True) as db:
            check_revision(db, self.person, revision)
            if wildcard:
                holding = (
                    db.execute(
                        "SELECT 1 FROM follows WHERE person=? AND ticker=? AND origin LIKE 'holdings:%'",
                        (self.person, parsed_ticker),
                    ).fetchone()
                    if include_holdings
                    else None
                )
                removed = db.execute(
                    "DELETE FROM follows WHERE person=? AND ticker=? AND origin='manual'",
                    (self.person, parsed_ticker),
                ).rowcount
            else:
                holding = (
                    db.execute(
                        "SELECT 1 FROM follows WHERE person=? AND ticker=? AND exchange=? AND origin LIKE 'holdings:%'",
                        (self.person, parsed_ticker, parsed_exchange),
                    ).fetchone()
                    if include_holdings
                    else None
                )
                removed = db.execute(
                    "DELETE FROM follows WHERE person=? AND ticker=? AND exchange=? AND origin='manual'",
                    (self.person, parsed_ticker, parsed_exchange),
                ).rowcount
            # Holdings and the watchlist are separate lists: only an unwatch that
            # removed no manual follow means "stop showing this holding".
            if holding and not removed:
                db.execute(
                    "INSERT OR IGNORE INTO mutes VALUES(?,?,?)",
                    (self.person, parsed_ticker, parsed_exchange),
                )
            db.execute("UPDATE profiles SET revision=revision+1 WHERE person=?", (self.person,))
        if holding and not removed:
            return {"state": "muted"}
        return {"state": "removed"} | ({"still_held": True} if holding else {})

    def ledger(self, sink: str) -> tuple[int, list[Row]]:
        with connect(self.path) as db:
            row = db.execute(
                "SELECT rev FROM calendar_versions WHERE person=? AND sink=?", (self.person, sink)
            ).fetchone()
            entries = [
                dict(r)
                for r in db.execute(
                    "SELECT key,fingerprint,provider_id FROM calendar_ledger WHERE person=? AND sink=? ORDER BY key",
                    (self.person, sink),
                )
            ]
            return row[0] if row else 0, entries

    def calendar_snapshot(self, sink: str, event_ids: list[str] | None = None) -> Row:
        with connect(self.path) as db:
            follows = [
                dict(row)
                for row in db.execute(
                    "SELECT source_key,ticker,exchange,origin,state FROM follows WHERE person=? ORDER BY ticker,exchange,origin",
                    (self.person,),
                )
            ]
            selected = set(event_ids or []) | {
                r[0].removeprefix("earnings-watch:")
                for r in db.execute(
                    "SELECT key FROM calendar_ledger WHERE person=? AND sink=?", (self.person, sink)
                )
            }
            events = [
                json.loads(row["doc"]) | {"revision": row["rev"]}
                for row in db.execute("SELECT doc,rev,source_key FROM events ORDER BY date,id")
                if json.loads(row["doc"])["id"] in selected
            ]
            version = db.execute(
                "SELECT rev FROM calendar_versions WHERE person=? AND sink=?", (self.person, sink)
            ).fetchone()
            ledger = [
                dict(row)
                for row in db.execute(
                    "SELECT key,fingerprint,provider_id FROM calendar_ledger WHERE person=? AND sink=? ORDER BY key",
                    (self.person, sink),
                )
            ]
            return {
                "events": events,
                "follows": digest(follows),
                "ledger": ledger,
                "ledger_rev": version[0] if version else 0,
                "event_sequences": {
                    row[0]: row[1]
                    for row in db.execute(
                        "SELECT event_id,max(seq) FROM event_revisions WHERE event_id IN (SELECT value FROM json_each(?)) GROUP BY event_id",
                        (json.dumps(sorted(selected)),),
                    )
                },
            }

    def acknowledge(self, plan: Row, results: list[Row], handle_hash: str) -> Row:
        with connect(self.path, write=True) as db:
            existing = db.execute(
                "SELECT doc FROM calendar_acks WHERE person=? AND handle_sha256=?",
                (self.person, handle_hash),
            ).fetchone()
            if existing:
                return json.loads(existing[0])
            row = db.execute(
                "SELECT rev FROM calendar_versions WHERE person=? AND sink=?",
                (self.person, plan["sink"]),
            ).fetchone()
            # Only revisions of the planned events can invalidate already-applied writes.
            if isinstance(plan.get("scope"), list):
                seq = _scoped_sequence(db, plan["scope"])
            else:
                seq = db.execute("SELECT coalesce(max(seq),0) FROM event_revisions").fetchone()[0]
            follows = [
                dict(row)
                for row in db.execute(
                    "SELECT source_key,ticker,exchange,origin,state FROM follows WHERE person=? ORDER BY ticker,exchange,origin",
                    (self.person,),
                )
            ]
            if (
                (row[0] if row else 0) != plan["ledger_rev"]
                or seq != plan["sequence"]
                or digest(follows) != plan["follows"]
            ):
                raise EarningsError(
                    "plan_stale", "calendar or catalogue changed; request a new plan"
                )
            ops = {op["key"]: op for op in plan["operations"]}
            applied, rejected, seen = [], [], set()
            for result in results:
                key = result.get("key")
                if key not in ops or key in seen:
                    raise EarningsError("invalid_argument", "unknown or duplicate operation key")
                seen.add(key)
                op = ops[key]
                if result.get("status") != "applied":
                    rejected.append(key)
                    continue
                if op["action"] == "delete":
                    db.execute(
                        "DELETE FROM calendar_ledger WHERE person=? AND sink=? AND key=?",
                        (self.person, plan["sink"], key),
                    )
                else:
                    if not result.get("provider_id"):
                        raise EarningsError(
                            "invalid_argument", "applied writes require a provider_id"
                        )
                    db.execute(
                        "INSERT OR REPLACE INTO calendar_ledger VALUES(?,?,?,?,?,?)",
                        (
                            self.person,
                            plan["sink"],
                            key,
                            op["fingerprint"],
                            result["provider_id"],
                            now(),
                        ),
                    )
                applied.append(key)
            db.execute(
                "INSERT INTO calendar_versions VALUES(?,?,1) ON CONFLICT(person,sink) DO UPDATE SET rev=rev+1",
                (self.person, plan["sink"]),
            )
            response = {"applied": applied, "rejected": rejected}
            db.execute(
                "INSERT INTO calendar_acks VALUES(?,?,?)",
                (self.person, handle_hash, encode(response)),
            )
            return response


def restore(path: Path, source: Path) -> None:
    if integrity(source) != "ok":
        raise EarningsError("invalid_argument", "restore source failed integrity check")
    # Secure creation and SQLite must use the same target for dangling symlinks.
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Stage a private copy, rotate database_id, validate, and switch it to WAL
    # before touching `destination` so no fallible mutation runs after publication.
    staged_fd, staged_name = tempfile.mkstemp(prefix=f".{path.name}.restore.", dir=path.parent)
    staged = Path(staged_name)
    created_destination = False
    try:
        os.fchmod(staged_fd, 0o600)
        os.close(staged_fd)
        staged_db = sqlite3.connect(staged, timeout=5)
        try:
            staged_db.execute("PRAGMA busy_timeout=5000")
            try:
                with connect(source) as origin:
                    origin.backup(staged_db)
                _ensure_wal(staged_db)
                new_id = secrets.token_hex(16)
                cur = staged_db.execute(
                    "UPDATE metadata SET value=? WHERE key='database_id'",
                    (new_id,),
                )
                if cur.rowcount != 1:
                    raise EarningsError(
                        "temporarily_unavailable",
                        "restore source missing database_id metadata",
                    )
                staged_db.commit()
                if staged_db.execute("PRAGMA user_version").fetchall()[0][0] != SCHEMA:
                    raise EarningsError("temporarily_unavailable", "unsupported database schema")
                id_rows = staged_db.execute(
                    "SELECT value FROM metadata WHERE key='database_id'"
                ).fetchall()
                if len(id_rows) != 1 or str(id_rows[0][0]) != new_id:
                    raise EarningsError(
                        "temporarily_unavailable",
                        "staged restore database_id verification failed",
                    )
                integrity_rows = staged_db.execute("PRAGMA integrity_check").fetchall()
                if len(integrity_rows) != 1 or str(integrity_rows[0][0]) != "ok":
                    raise EarningsError(
                        "temporarily_unavailable", "staged restore failed integrity check"
                    )
            except sqlite3.OperationalError as exc:
                if staged_db.in_transaction:
                    staged_db.rollback()
                raise EarningsError(
                    "temporarily_unavailable", f"restore staging failed: {exc}"
                ) from exc

            # Use the backup API so existing readers and WAL handles stay valid.
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                created_destination = True
                os.fchmod(fd, 0o600)
                os.close(fd)

            destination = sqlite3.connect(path, timeout=5)
            try:
                destination.execute("PRAGMA busy_timeout=5000")
                # Ensure destination is in WAL mode before backup() so a DELETE-mode reader
                # holding a shared lock fails fast instead of hanging sqlite3.backup() forever.
                _ensure_wal(destination)
                deadline = time.monotonic() + 5.0
                prev_remaining: int | None = None

                def _progress(status: int, remaining: int, _total: int) -> None:
                    nonlocal deadline, prev_remaining
                    if status == sqlite3.SQLITE_DONE:
                        return
                    if status == sqlite3.SQLITE_OK and (
                        prev_remaining is None or remaining < prev_remaining
                    ):
                        prev_remaining = remaining
                        deadline = time.monotonic() + 5.0
                        return
                    if time.monotonic() > deadline:
                        raise TimeoutError("restore backup timed out waiting for database lock")

                try:
                    staged_db.backup(destination, pages=50, progress=_progress, sleep=0.05)
                except (sqlite3.OperationalError, TimeoutError) as exc:
                    if destination.in_transaction:
                        destination.rollback()
                    raise EarningsError(
                        "temporarily_unavailable", f"restore blocked: {exc}"
                    ) from exc
            finally:
                destination.close()
        finally:
            staged_db.close()
    except BaseException:
        if created_destination:
            _cleanup_sqlite_files(path)
        raise
    finally:
        _cleanup_sqlite_files(staged)


def sync_holdings(path: Path, person: str, feed: str, entries: list[Row]) -> Row:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", feed) or len(entries) > 200:
        raise EarningsError("invalid_argument", "invalid feed or holdings budget")
    normalized = {parse_symbol(str(r["ticker"]), str(r.get("exchange") or "")) for r in entries}
    if any(
        not is_valid_ticker(ticker) or (exchange and not is_valid_exchange(exchange))
        for ticker, exchange in normalized
    ):
        raise EarningsError("invalid_argument", "invalid holdings identity")
    origin = "holdings:" + feed
    with connect(path, write=True) as db:
        if not db.execute("SELECT 1 FROM people WHERE id=?", (person,)).fetchone():
            raise EarningsError("not_found", "person not found")
        others = db.execute(
            "SELECT count(*) FROM follows WHERE person=? AND origin!=?", (person, origin)
        ).fetchone()[0]
        if others + len(normalized) > 200:
            raise EarningsError("over_cap", "follow limit reached")
        prepared_map: dict[tuple[str, str], tuple[str, str, str, str, str, str, str]] = {}
        for ticker, exchange in sorted(normalized):
            matches = list(
                db.execute(
                    "SELECT key, exchange FROM sources WHERE ticker=? AND (?='' OR exchange=?)",
                    (ticker, exchange, exchange),
                )
            )
            if len(matches) > 1:
                raise EarningsError("ambiguous", "holdings ticker requires an exchange")
            if not matches:
                raise EarningsError("not_found", "import sources before synchronizing holdings")
            canonical_exchange = matches[0][1]
            prepared_map[(ticker, canonical_exchange)] = (
                person,
                matches[0][0],
                ticker,
                canonical_exchange,
                origin,
                "registered",
                now(),
            )
        prepared = list(prepared_map.values())
        db.execute("DELETE FROM follows WHERE person=? AND origin=?", (person, origin))
        db.executemany(
            "INSERT INTO follows(person,source_key,ticker,exchange,origin,state,added_at) VALUES(?,?,?,?,?,?,?)",
            prepared,
        )
        db.execute("UPDATE profiles SET revision=revision+1 WHERE person=?", (person,))
        db.execute(
            "INSERT OR REPLACE INTO metadata VALUES(?,?)",
            ("holdings:" + person + ":" + feed, now()),
        )
    return {"feed": feed, "follows": len(prepared)}


def legacy_blocked(path: Path, person: str) -> bool:
    """Unreviewed legacy effects block every new external-effect projection."""
    with connect(path) as db:
        return bool(
            db.execute(
                "SELECT 1 FROM deliveries WHERE person=? AND key='legacy-state' AND state='unknown'",
                (person,),
            ).fetchone()
        )


def check_revision(db, person: str, revision: int | None) -> None:
    if revision is not None:
        row = db.execute("SELECT revision FROM profiles WHERE person=?", (person,)).fetchone()
        if row is None or row[0] != revision:
            raise EarningsError("conflict", "This page changed. Refresh before saving.")


def database_id(path: Path) -> str:
    with connect(path) as db:
        return db.execute("SELECT value FROM metadata WHERE key='database_id'").fetchone()[0]
