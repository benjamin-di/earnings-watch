"""Read-only reader for an optional shared Newsclip SQLite archive."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import unicodedata
from contextlib import closing
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_REQUIRED_TABLES = frozenset({"articles", "extractions", "fetches", "article_fts"})

_CORPORATE_SUFFIXES = (
    "incorporated",
    "corporation",
    "limited",
    "company",
    "holdings",
    "holding",
    "group",
    "ordinary shares",
    "class a",
    "class b",
    "class c",
    "p.l.c.",
    "plc",
    "n.v.",
    "nv",
    "s.a.",
    "sa",
    "ag",
    "se",
    "inc.",
    "inc",
    "corp.",
    "corp",
    "ltd.",
    "ltd",
    "co.",
    "co",
    "adr",
    "ads",
)
_SUFFIX_RE = re.compile(
    r"(?:[\s,]+(?:" + "|".join(re.escape(s) for s in _CORPORATE_SUFFIXES) + r"))+\s*$",
    re.IGNORECASE,
)
_PAREN_RE = re.compile(r"\(([^()]{2,40})\)")
_STOP_TERMS = frozenset(
    {
        "the",
        "and",
        "inc",
        "corp",
        "ltd",
        "limited",
        "company",
        "holdings",
        "holding",
        "group",
        "plc",
        "international",
        "global",
        "technologies",
        "technology",
        "systems",
        "services",
        "solutions",
        "financial",
        "capital",
        "partners",
        "ventures",
        "industries",
        "enterprises",
    }
)
# Well-known public parent-to-brand names where financial press commonly uses
# the operating brand name instead of the holding-company legal name.
_BRAND_ALIASES: dict[str, tuple[str, ...]] = {
    "alphabet": ("Google",),
    "meta platforms": ("Meta", "Facebook"),
    "taiwan semiconductor manufacturing": ("TSMC", "Taiwan Semiconductor"),
    "berkshire hathaway": ("Berkshire",),
}
_TICKER_RE = re.compile(r"^[A-Z]{3,6}(?:\.[A-Z])?$")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_NOISE_RE = re.compile(r"[#*_`>]+")
_WS_RE = re.compile(r"\s+")


def _strip_corporate_suffixes(text: str) -> str:
    cleaned = _WS_RE.sub(" ", (text or "").strip())
    while cleaned:
        updated = _SUFFIX_RE.sub("", cleaned).strip(" ,.-")
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned


def build_company_search_terms(
    name: str,
    *,
    issuer: str = "",
    ticker: str = "",
    source_key: str = "",
) -> tuple[list[str], list[str]]:
    """Return ``(name_terms, ticker_terms)`` for matching a company in Newsclip FTS5.

    ``name_terms`` are matched case-insensitively as whole words/phrases.
    ``ticker_terms`` are matched case-sensitively as whole tokens so uppercase
    tickers like ``COST`` or ``NOW`` do not false-positive on lowercase English.
    """
    name_terms: list[str] = []
    seen_lower: set[str] = set()

    def _add_name(raw: str) -> None:
        cleaned = _WS_RE.sub(" ", (raw or "").strip())
        if len(cleaned) < 3:
            return
        low = cleaned.lower()
        if low in _STOP_TERMS or low in seen_lower:
            return
        seen_lower.add(low)
        name_terms.append(cleaned)

    for raw in (name, issuer):
        if not raw:
            continue
        for match in _PAREN_RE.finditer(raw):
            _add_name(_strip_corporate_suffixes(match.group(1)))
        without_parens = _PAREN_RE.sub(" ", raw)
        stripped = _strip_corporate_suffixes(without_parens)
        _add_name(stripped)
        for alias in _BRAND_ALIASES.get(stripped.lower(), ()):
            _add_name(alias)

    if not name_terms and source_key:
        _add_name(source_key.replace("-", " "))

    ticker_terms: list[str] = []
    clean_ticker = (ticker or "").strip().upper()
    if _TICKER_RE.fullmatch(clean_ticker):
        ticker_terms.append(clean_ticker)

    return name_terms, ticker_terms


def _fts_phrase(term: str) -> str:
    normalized = unicodedata.normalize("NFC", term)
    tokens = re.findall(r"[^\W_]+", normalized, flags=re.UNICODE)
    if not tokens:
        return ""
    joined = " ".join(tokens).replace('"', '""')
    return f'"{joined}"'


def _word_boundary_match(term: str, text: str, *, case_sensitive: bool) -> bool:
    if not term or not text:
        return False
    flags = 0 if case_sensitive else re.IGNORECASE
    pattern = rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])"
    return re.search(pattern, text, flags=flags) is not None


def _make_snippet(body_markdown: str, *, max_chars: int = 220) -> str:
    if not body_markdown:
        return ""
    text = _MD_LINK_RE.sub(r"\1", body_markdown)
    text = _MD_NOISE_RE.sub(" ", text)
    text = _WS_RE.sub(" ", text).strip()
    if len(text) <= max_chars:
        return text
    clipped = text[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;:")
    return (clipped or text[:max_chars]) + "…"


def _open_readonly(archive_path: Path) -> sqlite3.Connection | None:
    if not archive_path.is_file():
        return None
    uri = archive_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    tables = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
        ).fetchall()
    }
    if not _REQUIRED_TABLES.issubset(tables):
        conn.close()
        return None
    return conn


def search_company_articles(
    archive_path: Path | None,
    *,
    name: str,
    issuer: str = "",
    ticker: str = "",
    source_key: str = "",
    limit: int = 25,
) -> tuple[bool, list[dict[str, Any]]]:
    """Search a read-only Newsclip SQLite archive for articles matching a company.

    Returns ``(archive_available, articles)``. Never raises on missing or
    unreadable archives; logs a warning and returns ``(False, [])``.
    """
    if archive_path is None:
        return False, []
    bounded_limit = max(1, min(int(limit), 100))
    name_terms, ticker_terms = build_company_search_terms(
        name, issuer=issuer, ticker=ticker, source_key=source_key
    )
    fts_clauses = [p for p in (_fts_phrase(t) for t in (*name_terms, *ticker_terms)) if p]
    try:
        conn = _open_readonly(archive_path)
    except (sqlite3.Error, OSError) as exc:
        log.warning("newsclip archive unavailable at %s: %s", archive_path, exc)
        return False, []
    if conn is None:
        return False, []
    if not fts_clauses:
        conn.close()
        return True, []

    fts_query = " OR ".join(dict.fromkeys(fts_clauses))
    candidate_limit = min(bounded_limit * 4, 200)
    sql = """
        SELECT
            a.id,
            a.provider,
            a.canonical_url,
            a.headline,
            a.authors_json,
            a.published,
            a.section,
            e.word_count,
            e.body_markdown,
            f.final_url,
            f.retrieved_at
        FROM article_fts
        JOIN articles a ON a.id = article_fts.article_id
        JOIN extractions e ON e.id = a.current_extraction_id
        JOIN fetches f ON f.id = e.fetch_id
        WHERE article_fts MATCH ?
        ORDER BY COALESCE(NULLIF(a.published, ''), f.retrieved_at) DESC, a.id
        LIMIT ?
    """
    try:
        with closing(conn):
            rows = conn.execute(sql, (fts_query, candidate_limit)).fetchall()
    except sqlite3.Error as exc:
        log.warning("newsclip archive search failed: %s", exc)
        return False, []

    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for row in rows:
        article_id = str(row["id"])
        if article_id in seen_ids:
            continue
        headline = str(row["headline"] or "")
        body = str(row["body_markdown"] or "")
        combined = f"{headline}\n{body}"
        name_hit_headline = any(
            _word_boundary_match(t, headline, case_sensitive=False) for t in name_terms
        )
        ticker_hit_headline = any(
            _word_boundary_match(t, headline, case_sensitive=True) for t in ticker_terms
        )
        headline_match = name_hit_headline or ticker_hit_headline
        if not headline_match:
            body_match = any(
                _word_boundary_match(t, combined, case_sensitive=False) for t in name_terms
            ) or any(_word_boundary_match(t, combined, case_sensitive=True) for t in ticker_terms)
            if not body_match:
                continue
        seen_ids.add(article_id)
        try:
            authors = json.loads(row["authors_json"] or "[]")
            if not isinstance(authors, list):
                authors = []
        except (TypeError, ValueError):
            authors = []
        results.append(
            {
                "id": article_id,
                "provider": str(row["provider"] or ""),
                "url": str(row["canonical_url"] or row["final_url"] or ""),
                "headline": headline,
                "authors": [str(a) for a in authors if a],
                "published": str(row["published"]) if row["published"] else None,
                "section": str(row["section"]) if row["section"] else None,
                "word_count": int(row["word_count"] or 0),
                "retrieved_at": str(row["retrieved_at"] or ""),
                "snippet": _make_snippet(body),
                "headline_match": headline_match,
            }
        )
        if len(results) >= bounded_limit:
            break
    return True, results


def get_archived_article(
    archive_path: Path | None,
    article_id: str,
) -> dict[str, Any] | None:
    """Return one complete archived article (including ``body_markdown``) or ``None``."""
    if archive_path is None or not (article_id or "").strip():
        return None
    try:
        conn = _open_readonly(archive_path)
    except (sqlite3.Error, OSError) as exc:
        log.warning("newsclip archive unavailable at %s: %s", archive_path, exc)
        return None
    if conn is None:
        return None
    sql = """
        SELECT
            a.id,
            a.provider,
            a.canonical_url,
            a.headline,
            a.authors_json,
            a.published,
            a.section,
            e.word_count,
            e.body_markdown,
            f.final_url,
            f.retrieved_at
        FROM articles a
        JOIN extractions e ON e.id = a.current_extraction_id
        JOIN fetches f ON f.id = e.fetch_id
        WHERE a.id = ?
    """
    try:
        with closing(conn):
            row = conn.execute(sql, (article_id.strip(),)).fetchone()
    except sqlite3.Error as exc:
        log.warning("newsclip archive read failed for %s: %s", article_id, exc)
        return None
    if row is None:
        return None
    try:
        authors = json.loads(row["authors_json"] or "[]")
        if not isinstance(authors, list):
            authors = []
    except (TypeError, ValueError):
        authors = []
    return {
        "id": str(row["id"]),
        "provider": str(row["provider"] or ""),
        "url": str(row["canonical_url"] or row["final_url"] or ""),
        "headline": str(row["headline"] or ""),
        "authors": [str(a) for a in authors if a],
        "published": str(row["published"]) if row["published"] else None,
        "section": str(row["section"]) if row["section"] else None,
        "word_count": int(row["word_count"] or 0),
        "body_markdown": str(row["body_markdown"] or ""),
        "retrieved_at": str(row["retrieved_at"] or ""),
    }
