"""SQLite WAL metadata, sections, FTS5 search index, jobs, and quota store."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from filings_library.models import (
    ArtifactKind,
    CompanyTarget,
    DocumentRecord,
    ExtractedSection,
    FormFamily,
    SourceAdapter,
)

SCHEMA_VERSION = 1
PILLAR_REPORT_WINDOW = timedelta(days=183)
DEFAULT_GLOBAL_CAP_BYTES = 100 * 1024 * 1024 * 1024  # 100 GiB
MIN_QUERY_LIMIT = 1
MAX_QUERY_LIMIT = 200

_COMMA_NUMBER_RE = re.compile(r"(?<!\d)\d{1,3}(?:,\d{3})+(?:\.\d+)?(?!\d)")


def utc_now_iso() -> str:
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def current_report_priority(
    title: str, period_end: str | None, filing_date: str, today: date
) -> tuple[bool, str]:
    """Rank current reports identically for admission and eviction.

    A fiscal label alone cannot date a disclosure. Only a calendar date
    supports protection or a fallback for an unknown publication date.
    """
    published = "" if filing_date == "undated" else filing_date
    if period_end and "pillar 3" in title.lower():
        try:
            end = date.fromisoformat(period_end)
        except ValueError:
            return False, published
        if period_end == end.isoformat() and end <= today:
            return today - end <= PILLAR_REPORT_WINDOW, published or period_end
    return False, published


def canonicalize_source_url(url: str) -> str:
    """Normalize a source URL for cross-adapter deduplication (lowercase scheme/host, no fragment)."""
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    port = parsed.port
    if port is not None and not (
        (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
    ):
        netloc = f"{host}:{port}"
    else:
        netloc = host
    return urlunsplit((scheme, netloc, parsed.path, parsed.query, ""))


def extract_normalized_numbers(text: str) -> str:
    """Return space-separated comma-stripped tokens for formatted numbers in `text`.

    For example, `"Revenue was $22,594.50 million"` produces `"22594.50 22594"`.
    """
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _COMMA_NUMBER_RE.finditer(text):
        stripped = match.group(0).replace(",", "")
        if stripped not in seen:
            seen.add(stripped)
            tokens.append(stripped)
        if "." in stripped:
            int_part = stripped.split(".", 1)[0]
            if int_part not in seen:
                seen.add(int_part)
                tokens.append(int_part)
    return " ".join(tokens)


class QuotaExceededError(RuntimeError):
    """Raised when adding bytes would exceed global or per-issuer storage quotas."""


@dataclass(frozen=True)
class QuotaStatus:
    allowed: bool
    global_used_bytes: int
    global_cap_bytes: int
    issuer_used_bytes: int
    issuer_cap_bytes: int | None
    reason: str | None = None


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS companies (
    source_key TEXT PRIMARY KEY,
    ticker TEXT NOT NULL,
    exchange TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    isin TEXT,
    sec_cik INTEGER,
    hkex_stock_id TEXT,
    lei TEXT,
    fy_end_month INTEGER NOT NULL DEFAULT 12,
    period_scheme TEXT NOT NULL DEFAULT 'calendar-q',
    ir_urls_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS documents (
    document_id TEXT PRIMARY KEY,
    source_key TEXT NOT NULL REFERENCES companies(source_key) ON DELETE CASCADE,
    adapter TEXT NOT NULL,
    external_id TEXT NOT NULL,
    form_type TEXT NOT NULL,
    form_family TEXT NOT NULL,
    title TEXT NOT NULL,
    filing_date TEXT NOT NULL,
    period_end TEXT,
    fiscal_period TEXT,
    language TEXT NOT NULL DEFAULT 'en',
    source_url TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    source_mime TEXT NOT NULL,
    source_bytes INTEGER NOT NULL,
    refetchable INTEGER NOT NULL DEFAULT 1,
    is_amendment INTEGER NOT NULL DEFAULT 0,
    supersedes_document_id TEXT REFERENCES documents(document_id) ON DELETE SET NULL,
    converter_id TEXT,
    converter_version TEXT,
    markdown_sha256 TEXT,
    page_count INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE(source_key, adapter, external_id)
);

CREATE INDEX IF NOT EXISTS idx_documents_source_key_date
    ON documents(source_key, filing_date DESC);

CREATE INDEX IF NOT EXISTS idx_documents_supersedes
    ON documents(supersedes_document_id);

CREATE INDEX IF NOT EXISTS idx_documents_source_key_sha
    ON documents(source_key, source_sha256);

CREATE INDEX IF NOT EXISTS idx_documents_source_key_url
    ON documents(source_key, source_url);

CREATE TABLE IF NOT EXISTS artifacts (
    source_sha256 TEXT NOT NULL,
    kind TEXT NOT NULL,
    converter_id TEXT NOT NULL,
    converter_version TEXT NOT NULL,
    artifact_sha256 TEXT NOT NULL,
    byte_size INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(source_sha256, kind, converter_id, converter_version)
);

CREATE TABLE IF NOT EXISTS sections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,
    locator TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    ordinal INTEGER NOT NULL,
    markdown TEXT NOT NULL,
    ocr_used INTEGER NOT NULL DEFAULT 0,
    UNIQUE(document_id, locator)
);

CREATE INDEX IF NOT EXISTS idx_sections_doc_ordinal
    ON sections(document_id, ordinal);

CREATE VIRTUAL TABLE IF NOT EXISTS fts_chunks USING fts5(
    title,
    body,
    normalized_numbers,
    document_id UNINDEXED,
    source_key UNINDEXED,
    locator UNINDEXED,
    tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS company_facts (
    source_key TEXT PRIMARY KEY REFERENCES companies(source_key) ON DELETE CASCADE,
    cik INTEGER NOT NULL,
    facts_sha256 TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    lease_owner TEXT,
    lease_expires_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_status_lease
    ON jobs(status, lease_expires_at);

CREATE TABLE IF NOT EXISTS sec_index_cache (
    cik INTEGER NOT NULL,
    accession_number TEXT NOT NULL,
    index_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY(cik, accession_number)
);

CREATE TABLE IF NOT EXISTS financial_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT NOT NULL REFERENCES companies(source_key) ON DELETE CASCADE,
    statement TEXT NOT NULL,
    metric_key TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    fiscal_year INTEGER NOT NULL,
    fiscal_period TEXT NOT NULL,
    period_end TEXT NOT NULL,
    duration TEXT NOT NULL,
    basis TEXT NOT NULL DEFAULT 'reported',
    value REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT '',
    scale INTEGER NOT NULL DEFAULT 1,
    decimals INTEGER,
    document_id TEXT NOT NULL DEFAULT '',
    locator TEXT NOT NULL DEFAULT '',
    tier INTEGER NOT NULL DEFAULT 1,
    source_method TEXT NOT NULL DEFAULT 'sec_xbrl',
    concept TEXT NOT NULL DEFAULT '',
    verification_status TEXT NOT NULL DEFAULT 'verified',
    filed_date TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    UNIQUE(source_key, statement, metric_key, fiscal_year, fiscal_period, duration, basis, source_method, document_id)
);

CREATE INDEX IF NOT EXISTS idx_fin_obs_company_period
    ON financial_observations(source_key, fiscal_year DESC, fiscal_period);

CREATE INDEX IF NOT EXISTS idx_fin_obs_doc
    ON financial_observations(document_id);

CREATE TABLE IF NOT EXISTS financial_mappings (
    source_key TEXT NOT NULL REFERENCES companies(source_key) ON DELETE CASCADE,
    source_kind TEXT NOT NULL,
    signature TEXT NOT NULL DEFAULT '',
    template_kind TEXT NOT NULL DEFAULT 'corporate',
    mapping_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(source_key, source_kind, signature)
);

CREATE TABLE IF NOT EXISTS esef_json_cache (
    fxo_id TEXT PRIMARY KEY,
    source_key TEXT NOT NULL REFERENCES companies(source_key) ON DELETE CASCADE,
    period_end TEXT,
    facts_sha256 TEXT NOT NULL,
    fact_count INTEGER NOT NULL DEFAULT 0,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS filing_statement_trees (
    document_id TEXT PRIMARY KEY REFERENCES documents(document_id) ON DELETE CASCADE,
    source_key TEXT NOT NULL REFERENCES companies(source_key) ON DELETE CASCADE,
    accession TEXT NOT NULL,
    form_type TEXT NOT NULL DEFAULT '',
    filing_date TEXT NOT NULL DEFAULT '',
    period_end TEXT NOT NULL DEFAULT '',
    tree_sha256 TEXT NOT NULL,
    statement_kinds_json TEXT NOT NULL DEFAULT '[]',
    fetched_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_stmt_trees_company_period
    ON filing_statement_trees(source_key, period_end DESC, filing_date DESC);

CREATE TABLE IF NOT EXISTS dividend_declarations (
    id TEXT PRIMARY KEY,
    source_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    dedupe_date TEXT NOT NULL,
    amount REAL,
    currency TEXT NOT NULL DEFAULT '',
    declaration_date TEXT,
    ex_date TEXT,
    ex_date_basis TEXT NOT NULL DEFAULT 'stated',
    record_date TEXT,
    pay_date TEXT,
    document_id TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    source_sha256 TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    filing_date TEXT,
    extracted_at TEXT NOT NULL,
    UNIQUE(source_key, kind, dedupe_date)
);

CREATE INDEX IF NOT EXISTS idx_dividend_decl_source_dates
    ON dividend_declarations(source_key, ex_date, pay_date);

CREATE TABLE IF NOT EXISTS buyback_events (
    id TEXT PRIMARY KEY,
    source_key TEXT NOT NULL,
    program_key TEXT NOT NULL,
    event_kind TEXT NOT NULL,
    dedupe_date TEXT NOT NULL,
    authorized_amount REAL,
    currency TEXT NOT NULL DEFAULT '',
    max_shares REAL,
    announced_date TEXT,
    window_start TEXT,
    window_end TEXT,
    window_note TEXT NOT NULL DEFAULT '',
    document_id TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    source_sha256 TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    extracted_at TEXT NOT NULL,
    UNIQUE(source_key, document_id, event_kind, dedupe_date)
);

CREATE INDEX IF NOT EXISTS idx_buyback_events_source_date
    ON buyback_events(source_key, announced_date DESC, window_end DESC);
"""


class FilingsStore:
    """SQLite WAL store for filings metadata, sections, FTS5 chunks, artifacts, and jobs."""

    def __init__(self, db_path: Path | str, *, readonly: bool = False) -> None:
        self._db_path = Path(db_path)
        self._readonly = readonly
        if readonly:
            resolved = self._db_path.resolve()
            if not resolved.is_file():
                raise FileNotFoundError(f"Filings database does not exist: {resolved}")
            uri = f"{resolved.as_uri()}?mode=ro"
            self._conn = sqlite3.connect(
                uri,
                uri=True,
                timeout=5.0,
                isolation_level=None,
                check_same_thread=False,
            )
            self._conn.row_factory = sqlite3.Row
            try:
                self._conn.execute("PRAGMA busy_timeout = 5000;")
                self._conn.execute("PRAGMA query_only = ON;")
                row = self._conn.execute("PRAGMA user_version;").fetchone()
                version = int(row[0]) if row is not None else 0
                if version != SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Unsupported filings schema version {version} != {SCHEMA_VERSION}"
                    )
            except Exception:
                self._conn.close()
                raise
        else:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(
                str(self._db_path),
                timeout=5.0,
                isolation_level=None,
                check_same_thread=False,
            )
            self._conn.row_factory = sqlite3.Row
            try:
                row = self._conn.execute("PRAGMA user_version;").fetchone()
                version = int(row[0]) if row is not None else 0
                if version > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Unsupported filings schema version {version} > {SCHEMA_VERSION}"
                    )
                self._configure_pragmas()
                self._init_schema()
            except Exception:
                self._conn.close()
                raise

    @classmethod
    def open_readonly(cls, db_path: Path | str) -> FilingsStore:
        """Open an existing filings SQLite database strictly read-only without writes or migrations."""
        return cls(db_path, readonly=True)

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def _configure_pragmas(self) -> None:
        self._conn.execute("PRAGMA journal_mode = WAL;")
        self._conn.execute("PRAGMA busy_timeout = 5000;")
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._conn.execute("PRAGMA synchronous = NORMAL;")

    def _init_schema(self) -> None:
        self._conn.executescript(_SCHEMA_SQL)
        self._run_migrations()
        self._conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")

    def _applied_migrations(self) -> list[str]:
        row = self._conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'migrations_applied'"
        ).fetchone()
        if row is None:
            return []
        try:
            parsed = json.loads(str(row["value"]))
            return [str(x) for x in parsed] if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []

    def _has_migration(self, name: str) -> bool:
        return name in self._applied_migrations()

    def _mark_migration(self, name: str) -> None:
        applied = self._applied_migrations()
        if name not in applied:
            applied.append(name)
            self._conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('migrations_applied', ?)",
                (json.dumps(applied),),
            )

    def _run_migrations(self) -> None:
        """Run idempotent startup migrations on existing SQLite state."""
        from filings_library.adapters.sec_edgar import classify_6k_family

        with self._tx():
            # 0. Additive column for extractor warnings (preserves SCHEMA_VERSION == 1).
            doc_cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(documents)").fetchall()
            }
            if "extractor_warnings" not in doc_cols:
                self._conn.execute(
                    "ALTER TABLE documents ADD COLUMN extractor_warnings TEXT NOT NULL DEFAULT '[]'"
                )

            # 1. Purge leftover retired `issuer_ir` rows (documents, sections, FTS)
            #    and pending `ir_gap_backfill` jobs without touching CAS or other adapters.
            self._conn.execute(
                """
                DELETE FROM fts_chunks
                WHERE document_id IN (
                    SELECT document_id FROM documents WHERE adapter = 'issuer_ir'
                )
                """
            )
            self._conn.execute(
                """
                DELETE FROM sections
                WHERE document_id IN (
                    SELECT document_id FROM documents WHERE adapter = 'issuer_ir'
                )
                """
            )
            self._conn.execute("DELETE FROM documents WHERE adapter = 'issuer_ir'")
            self._conn.execute("DELETE FROM jobs WHERE kind = 'ir_gap_backfill'")

            # 2. Reclassify existing non-results SEC 6-K rows from results_release
            #    to current_report so they do not pollute or starve financial filings.
            rows = self._conn.execute(
                """
                SELECT document_id, title, source_url FROM documents
                WHERE adapter = 'sec_edgar'
                  AND form_type = '6-K'
                  AND form_family = 'results_release'
                """
            ).fetchall()
            to_reclassify = [
                (str(r["document_id"]),)
                for r in rows
                if classify_6k_family(
                    str(r["title"] or ""), Path(urlsplit(str(r["source_url"] or "")).path).name
                )
                == FormFamily.CURRENT_REPORT
            ]
            if to_reclassify:
                self._conn.executemany(
                    "UPDATE documents SET form_family = 'current_report' WHERE document_id = ?",
                    to_reclassify,
                )

            # 3. Reset bogus future ISO filing dates (> today + 2 days) to 'undated'.
            self._conn.execute(
                """
                UPDATE documents
                SET filing_date = 'undated'
                WHERE length(filing_date) = 10
                  AND substr(filing_date, 5, 1) = '-'
                  AND substr(filing_date, 8, 1) = '-'
                  AND filing_date > date('now', '+2 days')
                """
            )

            # 4. Clean legacy HTML entities / tags in HKEXnews form_type strings.
            from filings_library.adapters.hkexnews import clean_hkex_text

            hkex_rows = self._conn.execute(
                """
                SELECT document_id, form_type FROM documents
                WHERE adapter = 'hkexnews'
                  AND (form_type LIKE '%<%' OR form_type LIKE '%&%')
                """
            ).fetchall()
            cleaned_hkex = [
                (clean_hkex_text(str(r["form_type"] or "")), str(r["document_id"]))
                for r in hkex_rows
            ]
            cleaned_hkex = [(ft, did) for ft, did in cleaned_hkex if ft]
            if cleaned_hkex:
                self._conn.executemany(
                    "UPDATE documents SET form_type = ? WHERE document_id = ?",
                    cleaned_hkex,
                )

            # 5. Backfill ESEF language from source_url and chain duplicate revisions
            #    via supersedes_document_id so older copies are demoted in search.
            from filings_library.adapters.esef_xbrl import (
                _detect_esef_language,
                _parse_esef_revision,
            )

            esef_rows = self._conn.execute(
                """
                SELECT document_id, source_key, external_id, period_end, filing_date,
                       language, source_url, supersedes_document_id
                FROM documents
                WHERE adapter = 'esef_xbrl'
                """
            ).fetchall()
            lang_updates: list[tuple[str, str]] = []
            groups: dict[
                tuple[str, str, str], list[tuple[tuple[str, int, str], str, str | None]]
            ] = {}
            for r in esef_rows:
                doc_id = str(r["document_id"])
                cur_lang = str(r["language"] or "en")
                detected = _detect_esef_language(str(r["source_url"] or ""), {})
                effective_lang = detected if cur_lang == "en" and detected != "en" else cur_lang
                if effective_lang != cur_lang:
                    lang_updates.append((effective_lang, doc_id))
                period_key = str(r["period_end"] or r["filing_date"] or "")
                gkey = (str(r["source_key"]), period_key, effective_lang)
                ext_id = str(r["external_id"] or "")
                rank = (str(r["filing_date"] or ""), _parse_esef_revision(ext_id), ext_id)
                groups.setdefault(gkey, []).append((rank, doc_id, r["supersedes_document_id"]))
            if lang_updates:
                self._conn.executemany(
                    "UPDATE documents SET language = ? WHERE document_id = ?",
                    lang_updates,
                )
            sup_updates: list[tuple[str, str]] = []
            for items in groups.values():
                if len(items) < 2:
                    continue
                items.sort(key=lambda x: x[0])  # oldest -> newest
                for idx in range(1, len(items)):
                    prev_id = items[idx - 1][1]
                    cur_id = items[idx][1]
                    cur_sup = items[idx][2]
                    if cur_sup is None:
                        sup_updates.append((prev_id, cur_id))
            if sup_updates:
                self._conn.executemany(
                    "UPDATE documents SET supersedes_document_id = ? WHERE document_id = ?",
                    sup_updates,
                )

            # 6. One-shot v2_metadata_cleanup migration (tracked in schema_meta).
            if not self._has_migration("v2_metadata_cleanup"):
                # 6a. Reset existing webcast rows with filing_date > today to 'undated'.
                self._conn.execute(
                    """
                    UPDATE documents
                    SET filing_date = 'undated'
                    WHERE form_family = 'webcast'
                      AND length(filing_date) = 10
                      AND substr(filing_date, 5, 1) = '-'
                      AND substr(filing_date, 8, 1) = '-'
                      AND filing_date > date('now')
                    """
                )

                # 6b. Backfill bare SEC 10-K / 10-Q / 20-F / 40-F / DEF 14A titles with period_end.
                self._conn.execute(
                    """
                    UPDATE documents
                    SET title = form_type || ' (' || period_end || ')'
                    WHERE adapter = 'sec_edgar'
                      AND form_type IN (
                          '10-K', '10-K/A', '10-Q', '10-Q/A',
                          '20-F', '20-F/A', '40-F', '40-F/A', 'DEF 14A'
                      )
                      AND UPPER(TRIM(title)) = UPPER(TRIM(form_type))
                      AND period_end IS NOT NULL
                      AND TRIM(period_end) != ''
                    """
                )

                # 6c. Mark duplicate webcast_replay stubs as superseded when an ASR or
                #     official transcript already exists for the same (source_key, source_url).
                stub_rows = self._conn.execute(
                    """
                    SELECT document_id, source_key, source_url
                    FROM documents
                    WHERE form_family = 'webcast'
                      AND form_type = 'webcast_replay'
                    """
                ).fetchall()
                stub_by_url: dict[tuple[str, str], str] = {}
                for sr in stub_rows:
                    canon = canonicalize_source_url(str(sr["source_url"] or ""))
                    if canon:
                        stub_by_url[(str(sr["source_key"]), canon)] = str(sr["document_id"])

                if stub_by_url:
                    transcript_rows = self._conn.execute(
                        """
                        SELECT document_id, source_key, source_url
                        FROM documents
                        WHERE (form_family = 'transcript' OR form_type = 'earnings_call_transcript_asr')
                          AND supersedes_document_id IS NULL
                        """
                    ).fetchall()
                    webcast_sup_updates: list[tuple[str, str]] = []
                    for tr in transcript_rows:
                        canon = canonicalize_source_url(str(tr["source_url"] or ""))
                        stub_id = stub_by_url.get((str(tr["source_key"]), canon))
                        tr_id = str(tr["document_id"])
                        if stub_id is not None and stub_id != tr_id:
                            webcast_sup_updates.append((stub_id, tr_id))
                    if webcast_sup_updates:
                        self._conn.executemany(
                            "UPDATE documents SET supersedes_document_id = ? WHERE document_id = ?",
                            webcast_sup_updates,
                        )

                self._mark_migration("v2_metadata_cleanup")

            # 7. Additive companies(fy_end_month, period_scheme) & documents(fiscal_period)
            #    columns + idempotent canonical period backfill using per-company fiscal config.
            comp_cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(companies)").fetchall()
            }
            if "fy_end_month" not in comp_cols:
                self._conn.execute(
                    "ALTER TABLE companies ADD COLUMN fy_end_month INTEGER NOT NULL DEFAULT 12"
                )
            if "period_scheme" not in comp_cols:
                self._conn.execute(
                    "ALTER TABLE companies ADD COLUMN period_scheme TEXT NOT NULL DEFAULT 'calendar-q'"
                )
            doc_cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(documents)").fetchall()
            }
            if "fiscal_period" not in doc_cols:
                self._conn.execute("ALTER TABLE documents ADD COLUMN fiscal_period TEXT")
            from filings_library.periods import FISCAL_PERIOD_RULES, normalize_fiscal_period

            if self.get_meta("fiscal_period_rules") != FISCAL_PERIOD_RULES:
                # Releases labelled by their filing date are labelled again below.
                self._conn.execute(
                    """
                    UPDATE documents SET fiscal_period = NULL
                    WHERE form_family = 'results_release' AND period_end = filing_date
                    """
                )
                self._conn.execute(
                    "INSERT OR REPLACE INTO schema_meta(key, value) VALUES(?, ?)",
                    ("fiscal_period_rules", FISCAL_PERIOD_RULES),
                )
            unfilled = self._conn.execute(
                """
                SELECT d.document_id, d.form_family, d.filing_date, d.period_end, d.title,
                       COALESCE(c.fy_end_month, 12) AS fy_end_month,
                       COALESCE(c.period_scheme, 'calendar-q') AS period_scheme
                FROM documents d
                LEFT JOIN companies c ON c.source_key = d.source_key
                WHERE d.fiscal_period IS NULL OR d.fiscal_period = ''
                """
            ).fetchall()
            updates: list[tuple[str, str]] = []
            for row in unfilled:
                fp = normalize_fiscal_period(
                    period_end=row["period_end"],
                    title=row["title"],
                    filing_date=row["filing_date"],
                    form_family=str(row["form_family"] or ""),
                    fy_end_month=int(row["fy_end_month"] or 12),
                    period_scheme=str(row["period_scheme"] or "calendar-q"),
                )
                if fp:
                    updates.append((fp, str(row["document_id"])))
            if updates:
                self._conn.executemany(
                    "UPDATE documents SET fiscal_period = ? WHERE document_id = ?",
                    updates,
                )

    def get_meta(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: str) -> None:
        with self._tx():
            self._conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES(?, ?)", (key, value)
            )

    def delete_meta(self, key: str) -> None:
        with self._tx():
            self._conn.execute("DELETE FROM schema_meta WHERE key = ?", (key,))

    def schema_version(self) -> int:
        row = self._conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        return int(row["value"]) if row else 0

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> FilingsStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Run multiple store writes atomically in one `BEGIN IMMEDIATE` transaction."""
        with self._tx():
            yield

    @contextmanager
    def _tx(self) -> Iterator[None]:
        if self._conn.in_transaction:
            yield
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    # ------------------------------------------------------------------
    # Companies
    # ------------------------------------------------------------------
    def upsert_company(self, company: CompanyTarget) -> None:
        from filings_library.periods import normalize_fiscal_period

        now = utc_now_iso()
        with self._tx():
            prev = self._conn.execute(
                "SELECT fy_end_month, period_scheme FROM companies WHERE source_key = ?",
                (company.source_key,),
            ).fetchone()
            prev_fy = int(prev["fy_end_month"] or 12) if prev is not None else None
            prev_scheme = str(prev["period_scheme"] or "calendar-q") if prev is not None else None
            self._conn.execute(
                """
                INSERT INTO companies(
                    source_key, ticker, exchange, name, isin, sec_cik,
                    hkex_stock_id, lei, fy_end_month, period_scheme, ir_urls_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET
                    ticker = excluded.ticker,
                    exchange = excluded.exchange,
                    name = excluded.name,
                    isin = excluded.isin,
                    sec_cik = excluded.sec_cik,
                    hkex_stock_id = excluded.hkex_stock_id,
                    lei = excluded.lei,
                    fy_end_month = excluded.fy_end_month,
                    period_scheme = excluded.period_scheme,
                    ir_urls_json = excluded.ir_urls_json,
                    updated_at = excluded.updated_at
                """,
                (
                    company.source_key,
                    company.ticker,
                    company.exchange,
                    company.name,
                    company.isin,
                    company.sec_cik,
                    company.hkex_stock_id,
                    company.lei,
                    company.fy_end_month,
                    company.period_scheme,
                    json.dumps(company.ir_urls),
                    now,
                ),
            )
            if prev is not None and (prev_fy, prev_scheme) != (
                company.fy_end_month,
                company.period_scheme,
            ):
                doc_rows = self._conn.execute(
                    """
                    SELECT document_id, period_end, title, filing_date, form_family, fiscal_period
                    FROM documents
                    WHERE source_key = ?
                    """,
                    (company.source_key,),
                ).fetchall()
                updates: list[tuple[str, str]] = []
                for dr in doc_rows:
                    new_fp = normalize_fiscal_period(
                        period_end=dr["period_end"],
                        title=dr["title"],
                        filing_date=dr["filing_date"],
                        form_family=str(dr["form_family"] or ""),
                        fy_end_month=company.fy_end_month,
                        period_scheme=company.period_scheme,
                    )
                    if not new_fp:
                        continue
                    cur_fp = str(dr["fiscal_period"] or "").strip() or None
                    if cur_fp == new_fp:
                        continue
                    has_pe = bool(str(dr["period_end"] or "").strip())
                    prev_fp = normalize_fiscal_period(
                        period_end=dr["period_end"],
                        title=dr["title"],
                        filing_date=dr["filing_date"],
                        form_family=str(dr["form_family"] or ""),
                        fy_end_month=prev_fy if prev_fy is not None else 12,
                        period_scheme=prev_scheme or "calendar-q",
                    )
                    if has_pe or cur_fp is None or cur_fp == prev_fp:
                        updates.append((new_fp, str(dr["document_id"])))
                if updates:
                    self._conn.executemany(
                        "UPDATE documents SET fiscal_period = ? WHERE document_id = ?",
                        updates,
                    )

    def get_company(self, source_key: str) -> CompanyTarget | None:
        row = self._conn.execute(
            "SELECT * FROM companies WHERE source_key = ?", (source_key,)
        ).fetchone()
        if row is None:
            return None
        return self._row_to_company(row)

    def company_keys(self) -> list[str]:
        rows = self._conn.execute("SELECT source_key FROM companies ORDER BY source_key")
        return [str(row["source_key"]) for row in rows.fetchall()]

    def list_companies(self, allowed_source_keys: Collection[str]) -> list[CompanyTarget]:
        allowed = sorted(set(allowed_source_keys))
        if not allowed:
            return []
        placeholders = ",".join("?" for _ in allowed)
        rows = self._conn.execute(
            f"SELECT * FROM companies WHERE source_key IN ({placeholders}) ORDER BY source_key",
            allowed,
        ).fetchall()
        return [self._row_to_company(r) for r in rows]

    @staticmethod
    def _row_to_company(row: sqlite3.Row) -> CompanyTarget:
        keys = row.keys()
        return CompanyTarget(
            source_key=row["source_key"],
            ticker=row["ticker"],
            exchange=row["exchange"],
            name=row["name"],
            isin=row["isin"],
            sec_cik=row["sec_cik"],
            hkex_stock_id=row["hkex_stock_id"],
            lei=row["lei"],
            fy_end_month=int(row["fy_end_month"])
            if "fy_end_month" in keys and row["fy_end_month"]
            else 12,
            period_scheme=str(row["period_scheme"])
            if "period_scheme" in keys and row["period_scheme"]
            else "calendar-q",
            ir_urls=json.loads(row["ir_urls_json"] or "[]"),
        )

    # ------------------------------------------------------------------
    # Documents
    # ------------------------------------------------------------------
    def upsert_document(self, doc: DocumentRecord) -> None:
        from filings_library.periods import normalize_fiscal_period

        now = utc_now_iso()
        comp = self.get_company(doc.source_key)
        fiscal_period = normalize_fiscal_period(
            period_end=doc.period_end,
            title=doc.title,
            filing_date=doc.filing_date,
            form_family=str(doc.form_family),
            fy_end_month=comp.fy_end_month if comp is not None else 12,
            period_scheme=comp.period_scheme if comp is not None else "calendar-q",
        )
        with self._tx():
            self._conn.execute(
                """
                INSERT INTO documents(
                    document_id, source_key, adapter, external_id, form_type, form_family,
                    title, filing_date, period_end, fiscal_period, language, source_url,
                    source_sha256, source_mime, source_bytes, refetchable, is_amendment,
                    supersedes_document_id, converter_id, converter_version,
                    markdown_sha256, page_count, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_key, adapter, external_id) DO UPDATE SET
                    form_type = excluded.form_type,
                    form_family = excluded.form_family,
                    title = excluded.title,
                    filing_date = CASE
                        WHEN excluded.filing_date != 'undated' AND excluded.filing_date != ''
                            THEN excluded.filing_date
                        ELSE documents.filing_date
                    END,
                    period_end = excluded.period_end,
                    fiscal_period = COALESCE(NULLIF(documents.fiscal_period, ''), excluded.fiscal_period),
                    language = excluded.language,
                    source_url = excluded.source_url,
                    source_sha256 = excluded.source_sha256,
                    source_mime = excluded.source_mime,
                    source_bytes = excluded.source_bytes,
                    refetchable = excluded.refetchable,
                    is_amendment = excluded.is_amendment,
                    supersedes_document_id = excluded.supersedes_document_id,
                    converter_id = excluded.converter_id,
                    converter_version = excluded.converter_version,
                    markdown_sha256 = excluded.markdown_sha256,
                    page_count = excluded.page_count
                """,
                (
                    doc.document_id,
                    doc.source_key,
                    str(doc.adapter),
                    doc.external_id,
                    doc.form_type,
                    str(doc.form_family),
                    doc.title,
                    doc.filing_date,
                    doc.period_end,
                    fiscal_period,
                    doc.language,
                    doc.source_url,
                    doc.source_sha256,
                    doc.source_mime,
                    doc.source_bytes,
                    1 if doc.refetchable else 0,
                    1 if doc.is_amendment else 0,
                    doc.supersedes_document_id,
                    doc.converter_id,
                    doc.converter_version,
                    doc.markdown_sha256,
                    doc.page_count,
                    now,
                ),
            )

    def get_document(self, document_id: str) -> DocumentRecord | None:
        row = self._conn.execute(
            "SELECT * FROM documents WHERE document_id = ?", (document_id,)
        ).fetchone()
        return self._row_to_document(row) if row is not None else None

    def get_document_by_external_id(
        self, source_key: str, adapter: SourceAdapter | str, external_id: str
    ) -> DocumentRecord | None:
        row = self._conn.execute(
            """
            SELECT * FROM documents
            WHERE source_key = ? AND adapter = ? AND external_id = ?
            """,
            (source_key, str(adapter), external_id),
        ).fetchone()
        return self._row_to_document(row) if row is not None else None

    def update_document_metadata(
        self,
        document_id: str,
        *,
        title: str | None = None,
        filing_date: str | None = None,
        period_end: str | None = None,
        fiscal_period: str | None = None,
        form_family: FormFamily | str | None = None,
        form_type: str | None = None,
        sync_webcast_section: bool = False,
    ) -> bool:
        """Update mutable metadata columns on an existing document row."""
        existing = self.get_document(document_id)
        if existing is None:
            return False

        updates: dict[str, Any] = {}
        if title is not None and title != existing.title:
            updates["title"] = title
        if filing_date is not None and filing_date != existing.filing_date:
            updates["filing_date"] = filing_date
        if period_end is not None and period_end != existing.period_end:
            updates["period_end"] = period_end
        if fiscal_period is not None:
            cur_fp_row = self._conn.execute(
                "SELECT fiscal_period FROM documents WHERE document_id = ?",
                (document_id,),
            ).fetchone()
            if cur_fp_row is None or cur_fp_row["fiscal_period"] != fiscal_period:
                updates["fiscal_period"] = fiscal_period
        if form_family is not None and str(form_family) != str(existing.form_family):
            updates["form_family"] = str(form_family)
        if form_type is not None and form_type != existing.form_type:
            updates["form_type"] = form_type

        if not updates:
            return False

        set_clause = ", ".join(f"{col} = ?" for col in updates)
        params = [*updates.values(), document_id]
        with self._tx():
            self._conn.execute(
                f"UPDATE documents SET {set_clause} WHERE document_id = ?",
                params,
            )
            if (
                sync_webcast_section
                and existing.converter_id == "webcast-bookmark"
                and "title" in updates
            ):
                new_title = str(updates["title"])
                self._conn.execute(
                    "UPDATE sections SET title = ? WHERE document_id = ?",
                    (new_title, document_id),
                )
                self._conn.execute(
                    "DELETE FROM fts_chunks WHERE document_id = ?",
                    (document_id,),
                )
                sec_rows = self._conn.execute(
                    """
                    SELECT locator, title, markdown
                    FROM sections
                    WHERE document_id = ?
                    ORDER BY ordinal ASC, id ASC
                    """,
                    (document_id,),
                ).fetchall()
                for sr in sec_rows:
                    norm_nums = extract_normalized_numbers(f"{sr['title']}\n{sr['markdown']}")
                    self._conn.execute(
                        """
                        INSERT INTO fts_chunks(
                            title, body, normalized_numbers, document_id, source_key, locator
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            sr["title"],
                            sr["markdown"],
                            norm_nums,
                            document_id,
                            existing.source_key,
                            sr["locator"],
                        ),
                    )
        return True

    def mark_superseded(self, superseded_document_id: str, superseding_document_id: str) -> None:
        """Link `superseding_document_id` as superseding `superseded_document_id`."""
        with self._tx():
            self._conn.execute(
                "UPDATE documents SET supersedes_document_id = ? WHERE document_id = ?",
                (superseded_document_id, superseding_document_id),
            )

    def find_webcast_stub_by_url(
        self,
        source_key: str,
        source_url: str,
        *,
        exclude_document_id: str | None = None,
    ) -> str | None:
        """Return document_id of a `webcast_replay` bookmark matching canonical `(source_key, source_url)`."""
        target = canonicalize_source_url(source_url)
        if not target:
            return None
        rows = self._conn.execute(
            """
            SELECT document_id, source_url
            FROM documents
            WHERE source_key = ?
              AND form_family = 'webcast'
              AND form_type = 'webcast_replay'
            """,
            (source_key,),
        ).fetchall()
        for r in rows:
            doc_id = str(r["document_id"])
            if exclude_document_id is not None and doc_id == exclude_document_id:
                continue
            if canonicalize_source_url(str(r["source_url"] or "")) == target:
                return doc_id
        return None

    def list_documents(
        self,
        allowed_source_keys: Collection[str],
        *,
        source_key: str | None = None,
        form_family: FormFamily | str | None = None,
        form_families: Collection[FormFamily | str] | None = None,
        exclude_family: FormFamily | str | None = None,
        exclude_superseded_webcasts: bool = False,
        since: str | None = None,
        limit: int = 100,
    ) -> list[DocumentRecord]:
        allowed = sorted(set(allowed_source_keys))
        if not allowed:
            return []
        if source_key is not None:
            if source_key not in allowed:
                return []
            allowed = [source_key]

        clauses = [f"source_key IN ({','.join('?' for _ in allowed)})"]
        if exclude_superseded_webcasts:
            clauses.append(
                "NOT (form_family = 'webcast' AND EXISTS ("
                "SELECT 1 FROM documents d2 WHERE d2.supersedes_document_id = documents.document_id"
                "))"
            )
        params: list[Any] = list(allowed)
        families: list[str] = []
        if form_family is not None:
            families.append(str(form_family))
        if form_families:
            families.extend(str(f).strip() for f in form_families if str(f).strip())
        if families:
            unique_fams = sorted(set(families))
            clauses.append(f"form_family IN ({','.join('?' for _ in unique_fams)})")
            params.extend(unique_fams)
        if exclude_family is not None:
            clauses.append("form_family != ?")
            params.append(str(exclude_family))
        if since is not None:
            clauses.append("filing_date != 'undated' AND filing_date >= ?")
            params.append(since)
        bounded_limit = max(MIN_QUERY_LIMIT, min(int(limit), MAX_QUERY_LIMIT))
        params.append(bounded_limit)
        sql = (
            f"SELECT * FROM documents WHERE {' AND '.join(clauses)} "
            "ORDER BY CASE WHEN filing_date = 'undated' THEN '' ELSE filing_date END DESC, "
            "document_id ASC LIMIT ?"
        )
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_document(r) for r in rows]

    def list_all_documents(self, allowed_source_keys: Collection[str]) -> list[DocumentRecord]:
        """List all documents for internal bulk operations such as Markdown export."""
        allowed = sorted(set(allowed_source_keys))
        if not allowed:
            return []
        placeholders = ",".join("?" for _ in allowed)
        rows = self._conn.execute(
            f"SELECT * FROM documents WHERE source_key IN ({placeholders}) "
            "ORDER BY CASE WHEN filing_date = 'undated' THEN '' ELSE filing_date END DESC, "
            "document_id ASC",
            allowed,
        ).fetchall()
        return [self._row_to_document(r) for r in rows]

    def _eligible_current_report_victims(
        self,
        source_key: str,
        *,
        today: date | None = None,
        exclude_document_ids: Collection[str] = (),
    ) -> list[tuple[str, str]]:
        """Return `(sort_when, document_id)` for unprotected routine current_reports, oldest first."""
        ref_date = today or date.today()
        excluded = set(exclude_document_ids)
        rows = self._conn.execute(
            """
            SELECT document_id, title, period_end, filing_date FROM documents
            WHERE source_key = ? AND form_family = 'current_report'
            """,
            (source_key,),
        )
        eligible: list[tuple[str, str]] = []
        for row in rows:
            doc_id = str(row["document_id"])
            if doc_id in excluded:
                continue
            protected, when = current_report_priority(
                row["title"], row["period_end"], row["filing_date"], ref_date
            )
            if not protected:
                eligible.append((when, doc_id))
        eligible.sort()
        return eligible

    def count_evictable_current_reports(
        self,
        source_key: str,
        *,
        today: date | None = None,
        exclude_document_ids: Collection[str] = (),
    ) -> int:
        """Read-only count of routine `current_report` documents eligible for eviction."""
        return len(
            self._eligible_current_report_victims(
                source_key, today=today, exclude_document_ids=exclude_document_ids
            )
        )

    def oldest_evictable_current_report_bytes(
        self,
        source_key: str,
        *,
        today: date | None = None,
        exclude_document_ids: Collection[str] = (),
    ) -> int:
        """Return per-issuer tracked bytes freed if the oldest eligible routine victim is evicted."""
        eligible = self._eligible_current_report_victims(
            source_key, today=today, exclude_document_ids=exclude_document_ids
        )
        if not eligible:
            return 0
        victim_id = eligible[0][1]
        row = self._conn.execute(
            "SELECT source_sha256, source_bytes FROM documents WHERE document_id = ?",
            (victim_id,),
        ).fetchone()
        if row is None:
            return 0
        freed = int(row["source_bytes"] or 0)
        sha = str(row["source_sha256"] or "")
        if sha:
            other = self._conn.execute(
                """
                SELECT 1 FROM documents
                WHERE source_key = ? AND source_sha256 = ? AND document_id != ?
                LIMIT 1
                """,
                (source_key, sha, victim_id),
            ).fetchone()
            if other is None:
                art = self._conn.execute(
                    "SELECT COALESCE(SUM(byte_size), 0) AS total FROM artifacts WHERE source_sha256 = ?",
                    (sha,),
                ).fetchone()
                freed += int(art["total"] or 0) if art is not None else 0
        return freed

    def evict_oldest_current_reports(
        self,
        source_key: str,
        *,
        limit: int,
        today: date | None = None,
        exclude_document_ids: Collection[str] = (),
    ) -> int:
        """Keep recent Pillar 3 reports while making room for periodic filings."""
        if limit <= 0:
            return 0
        with self._tx():
            eligible = self._eligible_current_report_victims(
                source_key, today=today, exclude_document_ids=exclude_document_ids
            )
            doc_ids = [(doc_id,) for _, doc_id in eligible[:limit]]
            if not doc_ids:
                return 0
            self._conn.executemany("DELETE FROM fts_chunks WHERE document_id = ?", doc_ids)
            self._conn.executemany("DELETE FROM sections WHERE document_id = ?", doc_ids)
            self._conn.executemany("DELETE FROM documents WHERE document_id = ?", doc_ids)
            return len(doc_ids)

    def find_superseded_document_id(
        self,
        *,
        source_key: str,
        base_form_type: str,
        period_end: str | None,
        before_filing_date: str,
    ) -> str | None:
        """Find the latest non-amendment filing superseded by an amendment."""
        if period_end:
            row = self._conn.execute(
                """
                SELECT document_id FROM documents
                WHERE source_key = ?
                  AND form_type = ?
                  AND period_end = ?
                  AND is_amendment = 0
                  AND filing_date <= ?
                ORDER BY filing_date DESC
                LIMIT 1
                """,
                (source_key, base_form_type, period_end, before_filing_date),
            ).fetchone()
            return str(row["document_id"]) if row is not None else None
        row = self._conn.execute(
            """
            SELECT document_id FROM documents
            WHERE source_key = ?
              AND form_type = ?
              AND is_amendment = 0
              AND filing_date <= ?
            ORDER BY filing_date DESC
            LIMIT 1
            """,
            (source_key, base_form_type, before_filing_date),
        ).fetchone()
        return str(row["document_id"]) if row is not None else None

    def count_documents_for_issuer(self, source_key: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM documents WHERE source_key = ?", (source_key,)
        ).fetchone()
        return int(row["cnt"]) if row else 0

    def has_document_by_sha256(self, source_key: str, source_sha256: str) -> bool:
        """Return True if any adapter already stored `source_sha256` for `source_key`."""
        row = self._conn.execute(
            "SELECT 1 FROM documents WHERE source_key = ? AND source_sha256 = ? LIMIT 1",
            (source_key, source_sha256),
        ).fetchone()
        return row is not None

    def has_document_by_url(self, source_key: str, source_url: str) -> bool:
        """Return True if any adapter already stored canonical `source_url` for `source_key`."""
        exact = self._conn.execute(
            "SELECT 1 FROM documents WHERE source_key = ? AND source_url = ? LIMIT 1",
            (source_key, source_url),
        ).fetchone()
        if exact is not None:
            return True
        target = canonicalize_source_url(source_url)
        if not target:
            return False
        rows = self._conn.execute(
            "SELECT source_url FROM documents WHERE source_key = ?",
            (source_key,),
        ).fetchall()
        return any(canonicalize_source_url(str(r["source_url"])) == target for r in rows)

    def get_sec_index_cache(self, cik: int, accession_number: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT index_json FROM sec_index_cache WHERE cik = ? AND accession_number = ?",
            (int(cik), accession_number),
        ).fetchone()
        if row is None:
            return None
        try:
            parsed = json.loads(str(row["index_json"]))
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None

    def put_sec_index_cache(
        self, cik: int, accession_number: str, index_json: dict[str, Any]
    ) -> None:
        now = utc_now_iso()
        with self._tx():
            self._conn.execute(
                """
                INSERT OR REPLACE INTO sec_index_cache(cik, accession_number, index_json, fetched_at)
                VALUES (?, ?, ?, ?)
                """,
                (int(cik), accession_number, json.dumps(index_json, sort_keys=True), now),
            )

    def has_official_transcript(
        self,
        *,
        source_key: str,
        period_end: str | None = None,
        filing_date: str | None = None,
    ) -> bool:
        """Return True if a full official (non-ASR, non-prepared-remarks) transcript exists."""
        if period_end:
            row = self._conn.execute(
                """
                SELECT 1 FROM documents
                WHERE source_key = ?
                  AND form_family = 'transcript'
                  AND form_type NOT IN ('earnings_call_transcript_asr', 'prepared_remarks')
                  AND period_end = ?
                LIMIT 1
                """,
                (source_key, period_end),
            ).fetchone()
            if row is not None:
                return True
        if filing_date and filing_date != "undated":
            row = self._conn.execute(
                """
                SELECT 1 FROM documents
                WHERE source_key = ?
                  AND form_family = 'transcript'
                  AND form_type NOT IN ('earnings_call_transcript_asr', 'prepared_remarks')
                  AND filing_date = ?
                LIMIT 1
                """,
                (source_key, filing_date),
            ).fetchone()
            return row is not None
        return False

    def find_asr_transcript_to_supersede(
        self,
        *,
        source_key: str,
        period_end: str | None = None,
        filing_date: str | None = None,
    ) -> str | None:
        """Find a self-transcribed ASR transcript superseded by an official transcript."""
        if period_end:
            row = self._conn.execute(
                """
                SELECT document_id FROM documents
                WHERE source_key = ?
                  AND form_family = 'transcript'
                  AND form_type = 'earnings_call_transcript_asr'
                  AND period_end = ?
                ORDER BY filing_date DESC
                LIMIT 1
                """,
                (source_key, period_end),
            ).fetchone()
            if row is not None:
                return str(row["document_id"])
        if filing_date and filing_date != "undated":
            row = self._conn.execute(
                """
                SELECT document_id FROM documents
                WHERE source_key = ?
                  AND form_family = 'transcript'
                  AND form_type = 'earnings_call_transcript_asr'
                  AND filing_date = ?
                ORDER BY filing_date DESC
                LIMIT 1
                """,
                (source_key, filing_date),
            ).fetchone()
            return str(row["document_id"]) if row is not None else None
        return None

    @staticmethod
    def _row_to_document(row: sqlite3.Row) -> DocumentRecord:
        return DocumentRecord(
            document_id=row["document_id"],
            source_key=row["source_key"],
            adapter=SourceAdapter(row["adapter"]),
            external_id=row["external_id"],
            form_type=row["form_type"],
            form_family=FormFamily(row["form_family"]),
            title=row["title"],
            filing_date=row["filing_date"],
            period_end=row["period_end"],
            language=row["language"],
            source_url=row["source_url"],
            source_sha256=row["source_sha256"],
            source_mime=row["source_mime"],
            source_bytes=int(row["source_bytes"]),
            refetchable=bool(row["refetchable"]),
            is_amendment=bool(row["is_amendment"]),
            supersedes_document_id=row["supersedes_document_id"],
            converter_id=row["converter_id"],
            converter_version=row["converter_version"],
            markdown_sha256=row["markdown_sha256"],
            page_count=row["page_count"],
        )

    # ------------------------------------------------------------------
    # Artifacts
    # ------------------------------------------------------------------
    def put_artifact(
        self,
        *,
        source_sha256: str,
        kind: ArtifactKind | str,
        converter_id: str,
        converter_version: str,
        artifact_sha256: str,
        byte_size: int,
    ) -> None:
        now = utc_now_iso()
        with self._tx():
            self._conn.execute(
                """
                INSERT OR REPLACE INTO artifacts(
                    source_sha256, kind, converter_id, converter_version,
                    artifact_sha256, byte_size, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_sha256,
                    str(kind),
                    converter_id,
                    converter_version,
                    artifact_sha256,
                    byte_size,
                    now,
                ),
            )

    def get_artifact(
        self,
        *,
        source_sha256: str,
        kind: ArtifactKind | str,
        converter_id: str,
        converter_version: str,
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT * FROM artifacts
            WHERE source_sha256 = ? AND kind = ? AND converter_id = ? AND converter_version = ?
            """,
            (source_sha256, str(kind), converter_id, converter_version),
        ).fetchone()
        return dict(row) if row is not None else None

    # ------------------------------------------------------------------
    # Sections & FTS5
    # ------------------------------------------------------------------
    def replace_sections(self, document_id: str, sections: Sequence[ExtractedSection]) -> None:
        with self._tx():
            doc = self.get_document(document_id)
            if doc is None:
                raise KeyError(f"Unknown document_id: {document_id}")
            self._conn.execute("DELETE FROM sections WHERE document_id = ?", (document_id,))
            self._conn.execute("DELETE FROM fts_chunks WHERE document_id = ?", (document_id,))
            for sec in sections:
                self._conn.execute(
                    """
                    INSERT INTO sections(document_id, locator, title, ordinal, markdown, ocr_used)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        document_id,
                        sec.locator,
                        sec.title,
                        sec.ordinal,
                        sec.markdown,
                        1 if sec.ocr_used else 0,
                    ),
                )
                norm_nums = extract_normalized_numbers(f"{sec.title}\n{sec.markdown}")
                self._conn.execute(
                    """
                    INSERT INTO fts_chunks(
                        title, body, normalized_numbers, document_id, source_key, locator
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sec.title,
                        sec.markdown,
                        norm_nums,
                        document_id,
                        doc.source_key,
                        sec.locator,
                    ),
                )

    def get_sections(self, document_id: str) -> list[ExtractedSection]:
        rows = self._conn.execute(
            """
            SELECT locator, title, ordinal, markdown, ocr_used
            FROM sections
            WHERE document_id = ?
            ORDER BY ordinal ASC, id ASC
            """,
            (document_id,),
        ).fetchall()
        return [
            ExtractedSection(
                locator=r["locator"],
                title=r["title"],
                ordinal=int(r["ordinal"]),
                markdown=r["markdown"],
                ocr_used=bool(r["ocr_used"]),
            )
            for r in rows
        ]

    def rebuild_fts(self) -> int:
        """Atomically clear and deterministically repopulate `fts_chunks` from `sections`."""
        with self._tx():
            self._conn.execute("DELETE FROM fts_chunks;")
            rows = self._conn.execute(
                """
                SELECT s.document_id, d.source_key, s.locator, s.title, s.markdown
                FROM sections s
                JOIN documents d ON d.document_id = s.document_id
                ORDER BY s.document_id ASC, s.ordinal ASC, s.id ASC
                """
            ).fetchall()
            for r in rows:
                norm_nums = extract_normalized_numbers(f"{r['title']}\n{r['markdown']}")
                self._conn.execute(
                    """
                    INSERT INTO fts_chunks(
                        title, body, normalized_numbers, document_id, source_key, locator
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        r["title"],
                        r["markdown"],
                        norm_nums,
                        r["document_id"],
                        r["source_key"],
                        r["locator"],
                    ),
                )
        return len(rows)

    # ------------------------------------------------------------------
    # Company facts
    # ------------------------------------------------------------------
    def upsert_company_facts(self, source_key: str, cik: int, facts_sha256: str) -> None:
        now = utc_now_iso()
        with self._tx():
            self._conn.execute(
                """
                INSERT INTO company_facts(source_key, cik, facts_sha256, fetched_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET
                    cik = excluded.cik,
                    facts_sha256 = excluded.facts_sha256,
                    fetched_at = excluded.fetched_at
                """,
                (source_key, cik, facts_sha256, now),
            )

    def get_company_facts(self, source_key: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM company_facts WHERE source_key = ?", (source_key,)
        ).fetchone()
        return dict(row) if row is not None else None

    # ------------------------------------------------------------------
    # Leased job queue with retry & dead-letter bounds
    # ------------------------------------------------------------------
    def enqueue_job(self, kind: str, payload: dict[str, Any], *, max_attempts: int = 3) -> int:
        now = utc_now_iso()
        with self._tx():
            cur = self._conn.execute(
                """
                INSERT INTO jobs(kind, payload_json, status, attempts, max_attempts, created_at, updated_at)
                VALUES (?, ?, 'pending', 0, ?, ?, ?)
                """,
                (kind, json.dumps(payload, sort_keys=True), max(1, max_attempts), now, now),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def enqueue_job_if_absent(
        self, kind: str, payload: dict[str, Any], *, max_attempts: int = 3
    ) -> int | None:
        """Enqueue a pending/leased job only if no active job with identical kind+payload exists."""
        payload_json = json.dumps(payload, sort_keys=True)
        now = utc_now_iso()
        with self._tx():
            existing = self._conn.execute(
                """
                SELECT id FROM jobs
                WHERE kind = ? AND payload_json = ? AND status IN ('pending', 'leased')
                LIMIT 1
                """,
                (kind, payload_json),
            ).fetchone()
            if existing is not None:
                return None
            cur = self._conn.execute(
                """
                INSERT INTO jobs(kind, payload_json, status, attempts, max_attempts, created_at, updated_at)
                VALUES (?, ?, 'pending', 0, ?, ?, ?)
                """,
                (kind, payload_json, max(1, max_attempts), now, now),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def lease_job(
        self,
        owner: str,
        *,
        lease_seconds: int = 300,
        now: datetime | None = None,
        exclude_ids: set[int] | None = None,
    ) -> dict[str, Any] | None:
        current = now or datetime.now(tz=UTC)
        now_iso = current.strftime("%Y-%m-%dT%H:%M:%SZ")
        expires_iso = (current + timedelta(seconds=lease_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
        excluded = sorted(int(jid) for jid in (exclude_ids or ()))
        exclude_clause = ""
        params: list[Any] = [now_iso]
        if excluded:
            placeholders = ", ".join("?" for _ in excluded)
            exclude_clause = f" AND id NOT IN ({placeholders})"
            params.extend(excluded)
        with self._tx():
            self._conn.execute(
                """
                UPDATE jobs
                SET status = 'dead',
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    last_error = COALESCE(last_error, 'lease expired at max_attempts'),
                    updated_at = ?
                WHERE status = 'leased'
                  AND lease_expires_at <= ?
                  AND attempts >= max_attempts
                """,
                (now_iso, now_iso),
            )
            row = self._conn.execute(
                f"""
                SELECT * FROM jobs
                WHERE (
                    status = 'pending'
                    OR (status = 'leased' AND lease_expires_at <= ?)
                )
                  AND attempts < max_attempts
                  {exclude_clause}
                ORDER BY CASE
                           WHEN kind = 'audio_transcribe'
                            AND COALESCE(json_extract(payload_json, '$.filing_date'), '') NOT IN ('', 'undated')
                           THEN json_extract(payload_json, '$.filing_date')
                           ELSE ''
                         END DESC,
                         id ASC
                LIMIT 1
                """,
                tuple(params),
            ).fetchone()
            if row is None:
                return None
            new_attempts = int(row["attempts"]) + 1
            self._conn.execute(
                """
                UPDATE jobs
                SET status = 'leased',
                    attempts = ?,
                    lease_owner = ?,
                    lease_expires_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (new_attempts, owner, expires_iso, now_iso, row["id"]),
            )
            updated = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (row["id"],)).fetchone()
            assert updated is not None
            result = dict(updated)
            result["payload"] = json.loads(result["payload_json"])
            return result

    def has_recent_audio_job(
        self,
        source_key: str,
        external_id: str,
        *,
        done_cooldown_seconds: int = 86_400,
        dead_cooldown_seconds: int = 604_800,
        now: datetime | None = None,
    ) -> bool:
        """Return True if an audio_transcribe job for (source_key, external_id) is active or in cooldown."""
        current = now or datetime.now(tz=UTC)
        done_cutoff = (current - timedelta(seconds=done_cooldown_seconds)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        dead_cutoff = (current - timedelta(seconds=dead_cooldown_seconds)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        row = self._conn.execute(
            """
            SELECT 1 FROM jobs
            WHERE kind = 'audio_transcribe'
              AND json_extract(payload_json, '$.source_key') = ?
              AND json_extract(payload_json, '$.external_id') = ?
              AND (
                  status IN ('pending', 'leased')
                  OR (status = 'done' AND updated_at >= ?)
                  OR (status = 'dead' AND updated_at >= ?)
              )
            LIMIT 1
            """,
            (source_key, external_id, done_cutoff, dead_cutoff),
        ).fetchone()
        return row is not None

    def complete_job(self, job_id: int, *, note: str | None = None) -> None:
        now = utc_now_iso()
        with self._tx():
            if note is not None:
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'done', last_error = ?, lease_owner = NULL,
                        lease_expires_at = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (note[:2000], now, job_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'done', lease_owner = NULL, lease_expires_at = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (now, job_id),
                )

    def fail_job(self, job_id: int, error: str) -> str:
        """Record a job failure; returns `'pending'` if retryable or `'dead'` if exhausted."""
        now = utc_now_iso()
        with self._tx():
            row = self._conn.execute(
                "SELECT attempts, max_attempts FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown job_id: {job_id}")
            next_status = "dead" if int(row["attempts"]) >= int(row["max_attempts"]) else "pending"
            self._conn.execute(
                """
                UPDATE jobs
                SET status = ?, last_error = ?, lease_owner = NULL,
                    lease_expires_at = NULL, updated_at = ?
                WHERE id = ?
                """,
                (next_status, error[:2000], now, job_id),
            )
            return next_status

    def retire_non_direct_audio_jobs(self, is_direct_fn) -> int:
        """Retire legacy non-direct-audio `audio_transcribe` jobs (e.g. YouTube/Vimeo HTML)."""
        now = utc_now_iso()
        rows = self._conn.execute(
            """
            SELECT id, payload_json
            FROM jobs
            WHERE kind = 'audio_transcribe' AND status IN ('pending', 'dead')
            """
        ).fetchall()
        retired_ids: list[int] = []
        for row in rows:
            try:
                payload = json.loads(str(row["payload_json"] or "{}"))
            except ValueError:
                payload = {}
            url = str(payload.get("source_url") or "")
            if not is_direct_fn(url):
                retired_ids.append(int(row["id"]))
        if not retired_ids:
            return 0
        with self._tx():
            for job_id in retired_ids:
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'done',
                        last_error = 'superseded: non-direct-audio webcast bookmark',
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now, job_id),
                )
        return len(retired_ids)

    # ------------------------------------------------------------------
    # Storage usage & quotas
    # ------------------------------------------------------------------
    def storage_usage(self, source_key: str | None = None) -> dict[str, int]:
        """Return tracked raw + artifact bytes globally or for a specific issuer."""
        if source_key is None:
            raw_row = self._conn.execute(
                "SELECT COALESCE(SUM(source_bytes), 0) AS total FROM documents"
            ).fetchone()
            art_row = self._conn.execute(
                "SELECT COALESCE(SUM(byte_size), 0) AS total FROM artifacts"
            ).fetchone()
        else:
            raw_row = self._conn.execute(
                "SELECT COALESCE(SUM(source_bytes), 0) AS total FROM documents WHERE source_key = ?",
                (source_key,),
            ).fetchone()
            art_row = self._conn.execute(
                """
                SELECT COALESCE(SUM(a.byte_size), 0) AS total
                FROM artifacts a
                WHERE a.source_sha256 IN (
                    SELECT DISTINCT source_sha256 FROM documents WHERE source_key = ?
                )
                """,
                (source_key,),
            ).fetchone()
        raw_bytes = int(raw_row["total"]) if raw_row else 0
        artifact_bytes = int(art_row["total"]) if art_row else 0
        return {
            "raw_bytes": raw_bytes,
            "artifact_bytes": artifact_bytes,
            "total_bytes": raw_bytes + artifact_bytes,
        }

    def check_quota(
        self,
        additional_bytes: int,
        *,
        source_key: str | None = None,
        global_cap_bytes: int = DEFAULT_GLOBAL_CAP_BYTES,
        per_issuer_cap_bytes: int | None = None,
        cas_bytes: int | None = None,
    ) -> QuotaStatus:
        """Check whether `additional_bytes` fits within global and per-issuer caps."""
        global_usage = self.storage_usage()["total_bytes"]
        effective_global = max(global_usage, cas_bytes) if cas_bytes is not None else global_usage
        issuer_usage = self.storage_usage(source_key)["total_bytes"] if source_key else 0

        if effective_global + additional_bytes > global_cap_bytes:
            return QuotaStatus(
                allowed=False,
                global_used_bytes=effective_global,
                global_cap_bytes=global_cap_bytes,
                issuer_used_bytes=issuer_usage,
                issuer_cap_bytes=per_issuer_cap_bytes,
                reason=(
                    f"Global storage cap exceeded: {effective_global + additional_bytes} "
                    f"> {global_cap_bytes}"
                ),
            )
        if (
            source_key is not None
            and per_issuer_cap_bytes is not None
            and issuer_usage + additional_bytes > per_issuer_cap_bytes
        ):
            return QuotaStatus(
                allowed=False,
                global_used_bytes=effective_global,
                global_cap_bytes=global_cap_bytes,
                issuer_used_bytes=issuer_usage,
                issuer_cap_bytes=per_issuer_cap_bytes,
                reason=(
                    f"Per-issuer storage cap exceeded for {source_key}: "
                    f"{issuer_usage + additional_bytes} > {per_issuer_cap_bytes}"
                ),
            )
        return QuotaStatus(
            allowed=True,
            global_used_bytes=effective_global,
            global_cap_bytes=global_cap_bytes,
            issuer_used_bytes=issuer_usage,
            issuer_cap_bytes=per_issuer_cap_bytes,
        )

    def assert_quota(
        self,
        additional_bytes: int,
        *,
        source_key: str | None = None,
        global_cap_bytes: int = DEFAULT_GLOBAL_CAP_BYTES,
        per_issuer_cap_bytes: int | None = None,
        cas_bytes: int | None = None,
    ) -> QuotaStatus:
        status = self.check_quota(
            additional_bytes,
            source_key=source_key,
            global_cap_bytes=global_cap_bytes,
            per_issuer_cap_bytes=per_issuer_cap_bytes,
            cas_bytes=cas_bytes,
        )
        if not status.allowed:
            raise QuotaExceededError(status.reason or "Storage quota exceeded")
        return status

    # ------------------------------------------------------------------
    # Multi-tier financial observations, mappings, ESEF cache & warnings
    # ------------------------------------------------------------------
    def upsert_financial_observations(self, observations: Sequence[dict[str, Any]]) -> int:
        """Idempotently upsert canonical financial observations; returns count written."""
        if not observations:
            return 0
        now = utc_now_iso()
        rows: list[tuple[Any, ...]] = []
        for obs in observations:
            rows.append(
                (
                    str(obs["source_key"]),
                    str(obs["statement"]),
                    str(obs["metric_key"]),
                    str(obs.get("label") or ""),
                    int(obs["fiscal_year"]),
                    str(obs["fiscal_period"]).upper(),
                    str(obs["period_end"]),
                    str(obs["duration"]),
                    str(obs.get("basis") or "reported"),
                    float(obs["value"]),
                    str(obs.get("currency") or ""),
                    int(obs.get("scale") or 1),
                    int(obs["decimals"]) if obs.get("decimals") is not None else None,
                    str(obs.get("document_id") or ""),
                    str(obs.get("locator") or ""),
                    int(obs.get("tier") or 1),
                    str(obs.get("source_method") or "sec_xbrl"),
                    str(obs.get("concept") or ""),
                    str(obs.get("verification_status") or "verified"),
                    str(obs.get("filed_date") or ""),
                    now,
                )
            )
        with self._tx():
            self._conn.executemany(
                """
                INSERT INTO financial_observations (
                    source_key, statement, metric_key, label, fiscal_year, fiscal_period,
                    period_end, duration, basis, value, currency, scale, decimals,
                    document_id, locator, tier, source_method, concept,
                    verification_status, filed_date, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(
                    source_key, statement, metric_key, fiscal_year, fiscal_period,
                    duration, basis, source_method, document_id
                ) DO UPDATE SET
                    label = excluded.label,
                    period_end = excluded.period_end,
                    value = excluded.value,
                    currency = excluded.currency,
                    scale = excluded.scale,
                    decimals = excluded.decimals,
                    locator = excluded.locator,
                    tier = excluded.tier,
                    concept = excluded.concept,
                    verification_status = excluded.verification_status,
                    filed_date = excluded.filed_date,
                    updated_at = excluded.updated_at
                """,
                rows,
            )
        return len(rows)

    def replace_financial_observations(
        self,
        source_key: str,
        *,
        document_id: str,
        source_method: str,
        observations: Sequence[dict[str, Any]],
    ) -> int:
        """Atomically replace financial observations for `(source_key, document_id, source_method)`."""
        with self._tx():
            self._conn.execute(
                """
                DELETE FROM financial_observations
                WHERE source_key = ? AND document_id = ? AND source_method = ?
                """,
                (source_key, document_id, source_method),
            )
            return self.upsert_financial_observations(observations)

    def list_financial_observations(
        self,
        source_key: str,
        *,
        statements: Sequence[str] | None = None,
        basis: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return stored financial observations for `source_key`."""
        clauses = ["o.source_key = ?"]
        params: list[Any] = [source_key]
        if statements:
            placeholders = ", ".join("?" for _ in statements)
            clauses.append(f"o.statement IN ({placeholders})")
            params.extend(str(s) for s in statements)
        if basis:
            clauses.append("o.basis = ?")
            params.append(basis)
        sql = (
            "SELECT o.*, COALESCE(d.form_family, '') AS form_family "
            "FROM financial_observations o "
            "LEFT JOIN documents d ON d.document_id = o.document_id "
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY o.fiscal_year DESC, o.fiscal_period DESC, o.tier ASC, o.id DESC"
        )
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def has_financial_observations(self, source_key: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM financial_observations WHERE source_key = ? LIMIT 1",
            (source_key,),
        ).fetchone()
        return row is not None

    def has_statement_trees(self, source_key: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM filing_statement_trees WHERE source_key = ? LIMIT 1",
            (source_key,),
        ).fetchone()
        return row is not None

    def replace_financial_observations_for_document(
        self,
        document_id: str,
        source_method: str,
        observations: Sequence[Mapping[str, Any]],
    ) -> int:
        """Atomically replace all financial_observations for `(document_id, source_method)`."""
        now = utc_now_iso()
        rows: list[tuple[Any, ...]] = []
        for obs in observations:
            rows.append(
                (
                    str(obs["source_key"]),
                    str(obs["statement"]),
                    str(obs["metric_key"]),
                    str(obs.get("label") or ""),
                    int(obs["fiscal_year"]),
                    str(obs["fiscal_period"]).upper(),
                    str(obs["period_end"]),
                    str(obs["duration"]),
                    str(obs.get("basis") or "reported"),
                    float(obs["value"]),
                    str(obs.get("currency") or ""),
                    int(obs.get("scale") or 1),
                    int(obs["decimals"]) if obs.get("decimals") is not None else None,
                    str(obs.get("document_id") or document_id),
                    str(obs.get("locator") or ""),
                    int(obs.get("tier") or 1),
                    str(obs.get("source_method") or source_method),
                    str(obs.get("concept") or ""),
                    str(obs.get("verification_status") or "verified"),
                    str(obs.get("filed_date") or ""),
                    now,
                )
            )
        with self._tx():
            self._conn.execute(
                "DELETE FROM financial_observations WHERE document_id = ? AND source_method = ?",
                (document_id, source_method),
            )
            if rows:
                self._conn.executemany(
                    """
                    INSERT INTO financial_observations (
                        source_key, statement, metric_key, label, fiscal_year, fiscal_period,
                        period_end, duration, basis, value, currency, scale, decimals,
                        document_id, locator, tier, source_method, concept,
                        verification_status, filed_date, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(
                        source_key, statement, metric_key, fiscal_year, fiscal_period,
                        duration, basis, source_method, document_id
                    ) DO UPDATE SET
                        label = excluded.label,
                        period_end = excluded.period_end,
                        value = excluded.value,
                        currency = excluded.currency,
                        scale = excluded.scale,
                        decimals = excluded.decimals,
                        locator = excluded.locator,
                        tier = excluded.tier,
                        concept = excluded.concept,
                        verification_status = excluded.verification_status,
                        filed_date = excluded.filed_date,
                        updated_at = excluded.updated_at
                    """,
                    rows,
                )
        return len(rows)

    def delete_orphaned_tree_observations(
        self,
        source_key: str,
        source_methods: Sequence[str] = ("pdf_tree", "html_tree"),
    ) -> int:
        """Delete tree-projected observations whose `document_id` is no longer in `filing_statement_trees`."""
        methods = [str(m) for m in source_methods if str(m)]
        if not methods:
            return 0
        placeholders = ", ".join("?" for _ in methods)
        with self._tx():
            cur = self._conn.execute(
                f"""
                DELETE FROM financial_observations
                WHERE source_key = ?
                  AND source_method IN ({placeholders})
                  AND document_id NOT IN (
                      SELECT document_id FROM filing_statement_trees WHERE source_key = ?
                  )
                """,
                (source_key, *methods, source_key),
            )
        return int(cur.rowcount or 0)

    def upsert_financial_mapping(
        self,
        source_key: str,
        source_kind: str,
        *,
        signature: str = "",
        template_kind: str = "corporate",
        mapping: dict[str, Any],
    ) -> None:
        now = utc_now_iso()
        with self._tx():
            self._conn.execute(
                """
                INSERT INTO financial_mappings (
                    source_key, source_kind, signature, template_kind, mapping_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_key, source_kind, signature) DO UPDATE SET
                    template_kind = excluded.template_kind,
                    mapping_json = excluded.mapping_json,
                    updated_at = excluded.updated_at
                """,
                (
                    source_key,
                    source_kind,
                    signature,
                    template_kind,
                    json.dumps(mapping, sort_keys=True),
                    now,
                ),
            )

    def get_financial_mapping(
        self,
        source_key: str,
        source_kind: str,
        *,
        signature: str | None = None,
    ) -> dict[str, Any] | None:
        if signature is not None:
            row = self._conn.execute(
                """
                SELECT * FROM financial_mappings
                WHERE source_key = ? AND source_kind = ? AND signature = ?
                """,
                (source_key, source_kind, signature),
            ).fetchone()
        else:
            row = self._conn.execute(
                """
                SELECT * FROM financial_mappings
                WHERE source_key = ? AND source_kind = ?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (source_key, source_kind),
            ).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["mapping"] = json.loads(str(out.get("mapping_json") or "{}"))
        return out

    def upsert_filing_statement_tree(
        self,
        *,
        document_id: str,
        source_key: str,
        accession: str,
        form_type: str,
        filing_date: str,
        period_end: str,
        tree_sha256: str,
        statement_kinds: Sequence[str],
    ) -> None:
        now = utc_now_iso()
        with self._tx():
            self._conn.execute(
                """
                INSERT INTO filing_statement_trees (
                    document_id, source_key, accession, form_type, filing_date,
                    period_end, tree_sha256, statement_kinds_json, fetched_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(document_id) DO UPDATE SET
                    accession = excluded.accession,
                    form_type = excluded.form_type,
                    filing_date = excluded.filing_date,
                    period_end = excluded.period_end,
                    tree_sha256 = excluded.tree_sha256,
                    statement_kinds_json = excluded.statement_kinds_json,
                    fetched_at = excluded.fetched_at
                """,
                (
                    document_id,
                    source_key,
                    accession,
                    form_type,
                    filing_date,
                    period_end,
                    tree_sha256,
                    json.dumps(list(statement_kinds)),
                    now,
                ),
            )

    def get_filing_statement_tree(self, document_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM filing_statement_trees WHERE document_id = ?",
            (document_id,),
        ).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["statement_kinds"] = json.loads(str(out.get("statement_kinds_json") or "[]"))
        return out

    def list_filing_statement_trees(
        self,
        source_key: str,
        *,
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT * FROM filing_statement_trees
            WHERE source_key = ?
            ORDER BY period_end DESC, filing_date DESC
            LIMIT ?
            """,
            (source_key, max(1, int(limit))),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["statement_kinds"] = json.loads(str(item.get("statement_kinds_json") or "[]"))
            out.append(item)
        return out

    def repair_asx_gate_documents(
        self,
        *,
        source_key: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Remove ONLY ASX `text/html` documents whose text matches the ASX terms-gate marker."""
        from filings_library.adapters.asx import is_asx_terms_gate_html

        clauses = ["adapter = 'asx'", "LOWER(source_mime) LIKE '%html%'"]
        params: list[Any] = []
        if source_key:
            clauses.append("source_key = ?")
            params.append(source_key)
        rows = self._conn.execute(
            f"SELECT document_id, source_key, title, source_url FROM documents WHERE {' AND '.join(clauses)}",
            params,
        ).fetchall()
        matched: list[dict[str, str]] = []
        for row in rows:
            doc_id = str(row["document_id"])
            sec_rows = self._conn.execute(
                "SELECT markdown FROM sections WHERE document_id = ? ORDER BY ordinal LIMIT 3",
                (doc_id,),
            ).fetchall()
            sample = "\n".join(str(sr["markdown"] or "") for sr in sec_rows)
            if is_asx_terms_gate_html(sample):
                matched.append(
                    {
                        "document_id": doc_id,
                        "source_key": str(row["source_key"]),
                        "title": str(row["title"] or ""),
                    }
                )
        if not dry_run and matched:
            with self._tx():
                for item in matched:
                    did = item["document_id"]
                    self._conn.execute("DELETE FROM sections WHERE document_id = ?", (did,))
                    if self._has_table("fts_chunks"):
                        self._conn.execute("DELETE FROM fts_chunks WHERE document_id = ?", (did,))
                    if self._has_table("filing_statement_trees"):
                        self._conn.execute(
                            "DELETE FROM filing_statement_trees WHERE document_id = ?", (did,)
                        )
                    self._conn.execute("DELETE FROM documents WHERE document_id = ?", (did,))
        return {
            "matched": len(matched),
            "deleted": 0 if dry_run else len(matched),
            "dry_run": dry_run,
            "documents": matched,
        }

    def upsert_esef_json_cache(
        self,
        fxo_id: str,
        source_key: str,
        *,
        period_end: str | None,
        facts_sha256: str,
        fact_count: int,
    ) -> None:
        now = utc_now_iso()
        with self._tx():
            self._conn.execute(
                """
                INSERT INTO esef_json_cache (
                    fxo_id, source_key, period_end, facts_sha256, fact_count, fetched_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(fxo_id) DO UPDATE SET
                    source_key = excluded.source_key,
                    period_end = excluded.period_end,
                    facts_sha256 = excluded.facts_sha256,
                    fact_count = excluded.fact_count,
                    fetched_at = excluded.fetched_at
                """,
                (fxo_id, source_key, period_end, facts_sha256, int(fact_count), now),
            )

    def get_esef_json_cache(self, fxo_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM esef_json_cache WHERE fxo_id = ?",
            (fxo_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def list_esef_json_cache(self, source_key: str) -> list[tuple[str, str, str, str]]:
        """Stored ESEF reports as `(period_end, fxo_id, "", filing date)`, one per period."""
        rows = self._conn.execute(
            """
            SELECT c.period_end, c.fxo_id, COALESCE(d.filing_date, '') AS filed
            FROM esef_json_cache c
            LEFT JOIN documents d
              ON d.source_key = c.source_key AND d.external_id = c.fxo_id
            WHERE c.source_key = ?
            ORDER BY c.fetched_at
            """,
            (source_key,),
        ).fetchall()
        newest = {str(r["period_end"] or ""): r for r in rows}
        return [
            (period, str(r["fxo_id"]), "", "" if r["filed"] == "undated" else str(r["filed"]))
            for period, r in newest.items()
        ]

    def delete_sibling_esef_observations(
        self, source_key: str, reports: Mapping[str, tuple[str, str]]
    ) -> None:
        """Drop ESEF figures that newly written ones replace.

        `reports` holds the written reports: their index id, with period end and document id. Gone
        are the figures of other editions on the same period end, and those of the same report
        under another document, or from before its document was known. A report whose document is
        not stored has its figures under an empty document id, and keeps them.
        """
        with self._tx():
            for report, (period_end, document_id) in reports.items():
                self._conn.execute(
                    """
                    DELETE FROM financial_observations
                    WHERE source_key = ? AND source_method = 'esef_json'
                      AND CASE WHEN locator = ? THEN document_id <> ? ELSE
                          locator IN (
                              SELECT 'esef:' || fxo_id FROM esef_json_cache
                              WHERE source_key = ? AND period_end = ?
                          )
                          OR document_id IN (
                              SELECT document_id FROM documents
                              WHERE source_key = ? AND period_end = ?
                          )
                          OR (locator = '' AND document_id = '')
                      END
                    """,
                    (
                        source_key,
                        f"esef:{report}",
                        document_id,
                        *(source_key, period_end),
                        *(source_key, period_end),
                    ),
                )

    def tagged_total_assets(self, source_key: str) -> dict[str, float]:
        """Total assets by period end, as the issuer tagged them in its regulatory reports."""
        rows = self._conn.execute(
            """
            SELECT period_end, value FROM financial_observations
            WHERE source_key = ? AND metric_key = 'total_assets' AND value > 0
              AND source_method IN ('esef_json', 'sec_xbrl')
            ORDER BY filed_date, id
            """,
            (source_key,),
        ).fetchall()
        return {str(r["period_end"]): float(r["value"]) for r in rows}

    def tagged_perpetual_capital(self, source_key: str) -> dict[str, float]:
        """AT1 inside equity by period end, as tagged in the statement of changes in equity.

        Zero is an answer too: the bank has a column for it and nothing outstanding.
        """
        rows = self._conn.execute(
            """
            SELECT period_end, value FROM financial_observations
            WHERE source_key = ? AND metric_key = 'perpetual_capital' AND value >= 0
              AND source_method = 'esef_json'
            ORDER BY filed_date, id
            """,
            (source_key,),
        ).fetchall()
        return {str(r["period_end"]): float(r["value"]) for r in rows}

    def has_any_metric(self, source_key: str, metric_keys: Collection[str]) -> bool:
        keys = sorted(metric_keys)
        row = self._conn.execute(
            f"""
            SELECT 1 FROM financial_observations
            WHERE source_key = ? AND metric_key IN ({", ".join("?" for _ in keys)})
            LIMIT 1
            """,
            (source_key, *keys),
        ).fetchone()
        return row is not None

    def files_us_reports(self, source_key: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM documents WHERE source_key = ? AND form_type IN ('10-K', '10-Q') LIMIT 1",
            (source_key,),
        ).fetchone()
        return row is not None

    def set_document_warnings(self, document_id: str, warnings: Sequence[str]) -> None:
        """Persist extractor warnings on a document so truncations are never silent."""
        payload = json.dumps([str(w) for w in warnings if str(w).strip()])
        with self._tx():
            self._conn.execute(
                "UPDATE documents SET extractor_warnings = ? WHERE document_id = ?",
                (payload, document_id),
            )

    def get_document_warnings(self, document_id: str) -> list[str]:
        row = self._conn.execute(
            "SELECT extractor_warnings FROM documents WHERE document_id = ?",
            (document_id,),
        ).fetchone()
        if row is None:
            return []
        try:
            parsed = json.loads(str(row["extractor_warnings"] or "[]"))
            return [str(x) for x in parsed] if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []

    def append_document_warning(self, document_id: str, warning: str) -> None:
        """Idempotently append a structured warning tag to `documents.extractor_warnings`."""
        tag = str(warning or "").strip()
        if not tag:
            return
        existing = self.get_document_warnings(document_id)
        if tag in existing:
            return
        existing.append(tag)
        self.set_document_warnings(document_id, existing)

    # ------------------------------------------------------------------
    # Capital returns: dividend declarations and buyback events
    # ------------------------------------------------------------------
    def _has_table(self, table_name: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
        return row is not None

    def replace_capital_returns(
        self,
        source_key: str,
        *,
        dividends: Sequence[dict[str, Any]],
        buybacks: Sequence[dict[str, Any]],
    ) -> tuple[int, int]:
        """Replace all extracted dividends and buybacks of one issuer in one transaction."""
        with self._tx():
            for table in ("dividend_declarations", "buyback_events"):
                self._conn.execute(f"DELETE FROM {table} WHERE source_key = ?", (source_key,))
            div_written = self.upsert_dividend_declarations(dividends)
            bb_written = self.upsert_buyback_events(buybacks)
            return div_written, bb_written

    def upsert_dividend_declarations(self, rows: Sequence[dict[str, Any]]) -> int:
        """Idempotently upsert dividend declarations; returns count written."""
        if not rows:
            return 0
        now = utc_now_iso()
        params: list[tuple[Any, ...]] = []
        for row in rows:
            source_key = str(row["source_key"])
            kind = str(row["kind"])
            dedupe_date = str(row["dedupe_date"])
            row_id = (
                str(row.get("id") or "").strip()
                or hashlib.sha256(
                    f"div|{source_key}|{kind}|{dedupe_date}".encode("utf-8")
                ).hexdigest()[:24]
            )
            params.append(
                (
                    row_id,
                    source_key,
                    kind,
                    dedupe_date,
                    float(row["amount"]) if row.get("amount") is not None else None,
                    str(row.get("currency") or ""),
                    str(row["declaration_date"]) if row.get("declaration_date") else None,
                    str(row["ex_date"]) if row.get("ex_date") else None,
                    str(row.get("ex_date_basis") or "stated"),
                    str(row["record_date"]) if row.get("record_date") else None,
                    str(row["pay_date"]) if row.get("pay_date") else None,
                    str(row.get("document_id") or ""),
                    str(row.get("source_url") or ""),
                    str(row.get("source_sha256") or ""),
                    str(row.get("evidence") or ""),
                    str(row["filing_date"]) if row.get("filing_date") else None,
                    str(row.get("extracted_at") or now),
                )
            )
        with self._tx():
            self._conn.executemany(
                """
                INSERT INTO dividend_declarations (
                    id, source_key, kind, dedupe_date, amount, currency,
                    declaration_date, ex_date, ex_date_basis, record_date, pay_date,
                    document_id, source_url, source_sha256, evidence, filing_date, extracted_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_key, kind, dedupe_date) DO UPDATE SET
                    amount = COALESCE(excluded.amount, dividend_declarations.amount),
                    currency = CASE
                        WHEN excluded.currency != '' THEN excluded.currency
                        ELSE dividend_declarations.currency
                    END,
                    declaration_date = COALESCE(
                        excluded.declaration_date, dividend_declarations.declaration_date
                    ),
                    ex_date = COALESCE(excluded.ex_date, dividend_declarations.ex_date),
                    ex_date_basis = CASE
                        WHEN excluded.ex_date IS NOT NULL THEN excluded.ex_date_basis
                        ELSE dividend_declarations.ex_date_basis
                    END,
                    record_date = COALESCE(
                        excluded.record_date, dividend_declarations.record_date
                    ),
                    pay_date = COALESCE(excluded.pay_date, dividend_declarations.pay_date),
                    document_id = CASE
                        WHEN excluded.document_id != '' THEN excluded.document_id
                        ELSE dividend_declarations.document_id
                    END,
                    source_url = CASE
                        WHEN excluded.source_url != '' THEN excluded.source_url
                        ELSE dividend_declarations.source_url
                    END,
                    source_sha256 = CASE
                        WHEN excluded.source_sha256 != '' THEN excluded.source_sha256
                        ELSE dividend_declarations.source_sha256
                    END,
                    evidence = CASE
                        WHEN excluded.evidence != '' THEN excluded.evidence
                        ELSE dividend_declarations.evidence
                    END,
                    filing_date = COALESCE(
                        excluded.filing_date, dividend_declarations.filing_date
                    ),
                    extracted_at = excluded.extracted_at
                """,
                params,
            )
        return len(params)

    def list_dividend_declarations(
        self,
        source_keys: Sequence[str] | None = None,
        *,
        from_date: str | None = None,
        to_date: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """List stored dividend declarations; returns `[]` if the table is absent."""
        if not self._has_table("dividend_declarations"):
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if source_keys is not None:
            keys = sorted({str(k) for k in source_keys if str(k)})
            if not keys:
                return []
            placeholders = ", ".join("?" for _ in keys)
            clauses.append(f"source_key IN ({placeholders})")
            params.extend(keys)
        if from_date:
            clauses.append("dedupe_date >= ?")
            params.append(str(from_date))
        if to_date:
            clauses.append("dedupe_date <= ?")
            params.append(str(to_date))
        where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        bounded_limit = max(MIN_QUERY_LIMIT, min(int(limit), 1000))
        params.append(bounded_limit)
        sql = (
            "SELECT * FROM dividend_declarations "
            f"{where_sql}"
            "ORDER BY dedupe_date DESC, source_key ASC, kind ASC "
            "LIMIT ?"
        )
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def upsert_buyback_events(self, rows: Sequence[dict[str, Any]]) -> int:
        """Idempotently upsert append-only buyback events; returns count written."""
        if not rows:
            return 0
        now = utc_now_iso()
        params: list[tuple[Any, ...]] = []
        for row in rows:
            source_key = str(row["source_key"])
            document_id = str(row.get("document_id") or "")
            event_kind = str(row["event_kind"])
            dedupe_date = str(row["dedupe_date"])
            row_id = (
                str(row.get("id") or "").strip()
                or hashlib.sha256(
                    f"bb|{source_key}|{document_id}|{event_kind}|{dedupe_date}".encode("utf-8")
                ).hexdigest()[:24]
            )
            params.append(
                (
                    row_id,
                    source_key,
                    str(row["program_key"]),
                    event_kind,
                    dedupe_date,
                    float(row["authorized_amount"])
                    if row.get("authorized_amount") is not None
                    else None,
                    str(row.get("currency") or ""),
                    float(row["max_shares"]) if row.get("max_shares") is not None else None,
                    str(row["announced_date"]) if row.get("announced_date") else None,
                    str(row["window_start"]) if row.get("window_start") else None,
                    str(row["window_end"]) if row.get("window_end") else None,
                    str(row.get("window_note") or ""),
                    document_id,
                    str(row.get("source_url") or ""),
                    str(row.get("source_sha256") or ""),
                    str(row.get("evidence") or ""),
                    str(row.get("extracted_at") or now),
                )
            )
        with self._tx():
            self._conn.executemany(
                """
                INSERT INTO buyback_events (
                    id, source_key, program_key, event_kind, dedupe_date,
                    authorized_amount, currency, max_shares,
                    announced_date, window_start, window_end, window_note,
                    document_id, source_url, source_sha256, evidence, extracted_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_key, document_id, event_kind, dedupe_date) DO UPDATE SET
                    program_key = excluded.program_key,
                    authorized_amount = COALESCE(
                        excluded.authorized_amount, buyback_events.authorized_amount
                    ),
                    currency = CASE
                        WHEN excluded.currency != '' THEN excluded.currency
                        ELSE buyback_events.currency
                    END,
                    max_shares = COALESCE(excluded.max_shares, buyback_events.max_shares),
                    announced_date = COALESCE(
                        excluded.announced_date, buyback_events.announced_date
                    ),
                    window_start = COALESCE(excluded.window_start, buyback_events.window_start),
                    window_end = COALESCE(excluded.window_end, buyback_events.window_end),
                    window_note = CASE
                        WHEN excluded.window_note != '' THEN excluded.window_note
                        ELSE buyback_events.window_note
                    END,
                    source_url = CASE
                        WHEN excluded.source_url != '' THEN excluded.source_url
                        ELSE buyback_events.source_url
                    END,
                    source_sha256 = CASE
                        WHEN excluded.source_sha256 != '' THEN excluded.source_sha256
                        ELSE buyback_events.source_sha256
                    END,
                    evidence = CASE
                        WHEN excluded.evidence != '' THEN excluded.evidence
                        ELSE buyback_events.evidence
                    END,
                    extracted_at = excluded.extracted_at
                """,
                params,
            )
        return len(params)

    def list_buyback_events(
        self,
        source_keys: Sequence[str] | None = None,
        *,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """List stored buyback events; returns `[]` if the table is absent."""
        if not self._has_table("buyback_events"):
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if source_keys is not None:
            keys = sorted({str(k) for k in source_keys if str(k)})
            if not keys:
                return []
            placeholders = ", ".join("?" for _ in keys)
            clauses.append(f"source_key IN ({placeholders})")
            params.extend(keys)
        where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        bounded_limit = max(MIN_QUERY_LIMIT, min(int(limit), 1000))
        params.append(bounded_limit)
        sql = (
            "SELECT * FROM buyback_events "
            f"{where_sql}"
            "ORDER BY COALESCE(announced_date, dedupe_date) DESC, "
            "COALESCE(window_end, '') DESC, source_key ASC "
            "LIMIT ?"
        )
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    @classmethod
    def read_dividend_declarations_readonly(
        cls,
        db_path: Path | str,
        source_keys: Sequence[str] | None = None,
        *,
        from_date: str | None = None,
        to_date: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Pure read-only helper for external readers (e.g. `earnings_watch.service`)."""
        path = Path(db_path)
        if not path.is_file():
            return []
        store = cls.open_readonly(path)
        try:
            return store.list_dividend_declarations(
                source_keys, from_date=from_date, to_date=to_date, limit=limit
            )
        finally:
            store.close()

    @classmethod
    def read_result_filings_readonly(
        cls, db_path: Path | str, source_keys: Sequence[str], *, since: str
    ) -> list[dict[str, Any]]:
        """Results releases and periodic reports filed with the SEC since a date.

        `covers` is the fiscal period of the stated period end; without one it is None.
        """
        from filings_library.periods import iso_date_to_fiscal_period

        path = Path(db_path)
        if not path.is_file() or not source_keys:
            return []
        store = cls.open_readonly(path)
        try:
            marks = ",".join("?" * len(source_keys))
            rows = store.conn.execute(
                f"""
                SELECT d.document_id, d.source_key, d.form_type, d.form_family, d.filing_date,
                       d.period_end, d.source_url, c.fy_end_month, c.period_scheme
                FROM documents d JOIN companies c ON c.source_key = d.source_key
                WHERE d.source_key IN ({marks}) AND d.adapter = 'sec_edgar' AND d.filing_date >= ?
                  AND d.filing_date <> 'undated' AND d.source_url <> ''
                  AND d.form_family IN
                      ('results_release', 'quarterly_report', 'interim_report', 'annual_report')
                """,
                (*source_keys, since),
            ).fetchall()
            found = []
            for row in rows:
                end, filed = str(row["period_end"] or "")[:10], str(row["filing_date"])[:10]
                # Without a stated period, the index repeats the filing date as period end.
                stated = end and end < str(date.fromisoformat(filed) - timedelta(days=7))
                covers = (
                    iso_date_to_fiscal_period(
                        end,
                        form_family=str(row["form_family"]),
                        fy_end_month=int(row["fy_end_month"] or 12),
                        period_scheme=str(row["period_scheme"] or "calendar-q"),
                    )
                    if stated
                    else None
                )
                found.append(dict(row) | {"covers": covers})
            return found
        finally:
            store.close()

    @classmethod
    def read_buyback_events_readonly(
        cls,
        db_path: Path | str,
        source_keys: Sequence[str] | None = None,
        *,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Pure read-only helper for external readers (e.g. `earnings_watch.service`)."""
        path = Path(db_path)
        if not path.is_file():
            return []
        store = cls.open_readonly(path)
        try:
            return store.list_buyback_events(source_keys, limit=limit)
        finally:
            store.close()
