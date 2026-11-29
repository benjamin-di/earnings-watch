"""Read-only reader for an optional shared SQLite news archive."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import unicodedata
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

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
    """Return ``(name_terms, ticker_terms)`` for matching a company in archive FTS5.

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
    """Search a read-only SQLite news archive for articles matching a company.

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
        log.warning("news archive unavailable at %s: %s", archive_path, exc)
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
        log.warning("news archive search failed: %s", exc)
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
        log.warning("news archive unavailable at %s: %s", archive_path, exc)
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
        log.warning("news archive read failed for %s: %s", article_id, exc)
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


def _normalize_news_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def lookup_archived_articles_by_urls(
    archive_path: Path | None,
    urls: Sequence[str],
) -> dict[str, dict[str, Any]]:
    """Look up archived articles matching ``articles.canonical_url`` or ``fetches.final_url``.

    Returns a mapping from requested URL to article metadata dict. Never raises on
    missing or unreadable archives.
    """
    if archive_path is None:
        return {}
    clean_urls = list(dict.fromkeys(u.strip() for u in urls if isinstance(u, str) and u.strip()))[
        :200
    ]
    if not clean_urls:
        return {}

    query_variants: list[str] = []
    seen_variants: set[str] = set()
    norm_to_requested: dict[str, list[str]] = {}
    for u in clean_urls:
        norm = _normalize_news_url(u)
        norm_to_requested.setdefault(norm, []).append(u)
        for cand in (u, norm, norm.rstrip("/")):
            if cand and cand not in seen_variants:
                seen_variants.add(cand)
                query_variants.append(cand)

    try:
        conn = _open_readonly(archive_path)
    except (sqlite3.Error, OSError) as exc:
        log.warning("news archive unavailable at %s: %s", archive_path, exc)
        return {}
    if conn is None:
        return {}

    placeholders = ",".join("?" for _ in query_variants)
    sql = f"""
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
        WHERE a.canonical_url IN ({placeholders}) OR f.final_url IN ({placeholders})
    """
    try:
        with closing(conn):
            rows = conn.execute(sql, (*query_variants, *query_variants)).fetchall()
    except sqlite3.Error as exc:
        log.warning("news archive URL lookup failed: %s", exc)
        return {}

    matched: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            authors = json.loads(row["authors_json"] or "[]")
            if not isinstance(authors, list):
                authors = []
        except (TypeError, ValueError):
            authors = []
        body = str(row["body_markdown"] or "")
        canonical = str(row["canonical_url"] or "")
        final = str(row["final_url"] or "")
        article_doc = {
            "id": str(row["id"]),
            "provider": str(row["provider"] or ""),
            "url": canonical or final,
            "headline": str(row["headline"] or ""),
            "authors": [str(a) for a in authors if a],
            "published": str(row["published"]) if row["published"] else None,
            "section": str(row["section"]) if row["section"] else None,
            "word_count": int(row["word_count"] or 0),
            "retrieved_at": str(row["retrieved_at"] or ""),
            "snippet": _make_snippet(body),
        }
        for candidate_url in (canonical, final):
            if not candidate_url:
                continue
            if candidate_url in clean_urls and candidate_url not in matched:
                matched[candidate_url] = article_doc
            norm_cand = _normalize_news_url(candidate_url)
            for req_url in norm_to_requested.get(norm_cand, ()):
                matched.setdefault(req_url, article_doc)
    return matched


def build_company_news_feed(
    archive_path: Path | None,
    *,
    verified_links: Sequence[dict[str, Any]],
    name: str,
    issuer: str = "",
    ticker: str = "",
    source_key: str = "",
    limit: int = 25,
) -> tuple[bool, list[dict[str, Any]], list[dict[str, Any]]]:
    """Merge verified company news links with archive FTS hits, splitting body-only mentions.

    Returns ``(news_archive_available, articles, mentions)``.
    """
    bounded_limit = max(1, min(int(limit), 100))
    link_urls = [
        str(link.get("canonical_url") or "") for link in verified_links if link.get("canonical_url")
    ]
    archive_by_url = lookup_archived_articles_by_urls(archive_path, link_urls) if link_urls else {}

    articles: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()

    for link in verified_links:
        raw_url = str(link.get("canonical_url") or "").strip()
        if not raw_url:
            continue
        norm_url = _normalize_news_url(raw_url)
        hit = archive_by_url.get(raw_url)
        if hit is not None:
            hit_id = str(hit["id"])
            if hit_id in seen_ids:
                continue
            seen_ids.add(hit_id)
            if hit.get("url"):
                seen_urls.add(_normalize_news_url(str(hit["url"])))
        elif norm_url in seen_urls:
            continue
        seen_urls.add(norm_url)
        articles.append(
            {
                "id": hit["id"] if hit else None,
                "provider": (
                    (hit["provider"] if hit and hit.get("provider") else "")
                    or str(link.get("provider") or "")
                ),
                "url": (hit["url"] if hit and hit.get("url") else raw_url),
                "headline": str(link.get("headline") or "") or (hit["headline"] if hit else ""),
                "authors": hit["authors"] if hit else [],
                "published": link.get("published_at") or (hit["published"] if hit else None),
                "section": hit["section"] if hit else None,
                "word_count": int(hit["word_count"]) if hit else 0,
                "retrieved_at": (hit["retrieved_at"] if hit else "")
                or str(link.get("linked_at") or ""),
                "linked_at": str(link.get("linked_at") or ""),
                "snippet": hit["snippet"] if hit else "",
                "gist": str(link.get("gist") or ""),
                "story_key": str(link.get("story_key") or ""),
                "origin": str(link.get("origin") or "digest"),
                "verified": True,
                "has_full_text": hit is not None,
                "headline_match": True,
            }
        )

    archive_ok, archive_hits = search_company_articles(
        archive_path,
        name=name,
        issuer=issuer,
        ticker=ticker,
        source_key=source_key,
        limit=bounded_limit,
    )

    mentions: list[dict[str, Any]] = []
    for item in archive_hits:
        aid = str(item.get("id") or "")
        aurl = str(item.get("url") or "")
        norm_aurl = _normalize_news_url(aurl) if aurl else ""
        if (aid and aid in seen_ids) or (norm_aurl and norm_aurl in seen_urls):
            continue
        if aid:
            seen_ids.add(aid)
        if norm_aurl:
            seen_urls.add(norm_aurl)
        enriched = {
            **item,
            "gist": "",
            "story_key": "",
            "verified": False,
            "has_full_text": True,
        }
        if item.get("headline_match"):
            articles.append(enriched)
        else:
            mentions.append(enriched)

    def _sort_key(entry: dict[str, Any]) -> tuple[str, str]:
        ts = str(
            entry.get("published") or entry.get("retrieved_at") or entry.get("linked_at") or ""
        )
        return (ts, str(entry.get("id") or entry.get("url") or ""))

    articles.sort(key=_sort_key, reverse=True)
    mentions.sort(key=_sort_key, reverse=True)
    return archive_ok, articles[:bounded_limit], mentions[:bounded_limit]
