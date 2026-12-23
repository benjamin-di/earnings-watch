"""2-phase IR asset harvester: Map Once, Classify Link Deltas in 1 Shot."""

from __future__ import annotations

import html
import json
import os
import re
import tempfile
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlencode, urljoin, urlsplit

from pydantic import BaseModel, Field

from earnings_watch.llm.runner import AgentRunner, AgentTask
from earnings_watch.model.documents import is_sec_periodic_ir_mirror, normalize_ir_title
from earnings_watch.model.sources import Source
from earnings_watch.model.urls import apex_domain, public_url, same_apex
from earnings_watch.providers.q4_ir import _parse_q4_datetime, is_q4_source
from earnings_watch.store.database import Catalogue, digest
from earnings_watch.transport import Transport

_CHROME_TAGS = frozenset(
    {"header", "nav", "footer", "script", "style", "noscript", "svg", "template"}
)
_CONTAINER_TAGS = frozenset({"tr", "li", "article", "section", "div"})
_DIRECT_MEDIA_EXT_RE = re.compile(r"\.(?:mp3|m4a|wav|ogg|opus|mp4)$", re.I)
_DIRECT_DOC_EXT_RE = re.compile(r"\.(?:pdf|xlsx?|pptx?|csv)$", re.I)
_ALLOWED_CATEGORIES = frozenset(
    {
        "presentation",
        "transcript",
        "prepared_remarks",
        "results_release",
        "financial_statements",
        "databook",
        "audio_replay",
        "webcast_page",
        "annual_report",
        "interim_report",
        "quarterly_report",
        "current_report",
    }
)
_MAX_SEEN_URLS = 1000
_DELTA_CHUNK_SIZE = 100
_MAX_EVENT_DETAIL_HOPS = 6
_MAX_EVENT_DETAIL_HOPS_BACKFILL = 25
_MAX_PRECACHE_PER_ISSUER = 6
_MAX_PRECACHE_PER_ISSUER_BACKFILL = 25
_EVENT_DETAIL_RECHECK_DAYS = 14
_EVENT_DETAIL_PATH_RE = re.compile(r"/(?:event-details|events|detail)(?:/|$)", re.I)
_ANNOUNCEMENT_DETAIL_PATH_RE = re.compile(r"/announcements?/[^/]+", re.I)
_ALLOWLISTED_WEBCAST_URL_RE = re.compile(
    r"^https://(?:edge\.media-server\.com/mmc/p/[A-Za-z0-9_-]+|events\.q4inc\.com/attendee/\d+)",
    re.I,
)
_ISO_DATE_RE = re.compile(r"(?<!\d)(20[1-3]\d)-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?!\d)")
_DD_MM_YYYY_RE = re.compile(
    r"(?<!\d)(0[1-9]|[12]\d|3[01])[./-](0[1-9]|1[0-2])[./-](20[1-3]\d)(?!\d)"
)
_DDMMYYYY_SEG_RE = re.compile(r"/(0[1-9]|[12]\d|3[01])(0[1-9]|1[0-2])(20[1-3]\d)(?:/|[._-])")
_YYMMDD_FILE_RE = re.compile(
    r"[A-Za-z](2[0-9]|1[5-9])(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?:\b|[_.-])"
)
_QUARTER_YEAR_RE = re.compile(r"\bQ([1-4])[\s_-]*(20[1-3]\d)\b", re.I)
_SHORT_QUARTER_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:([1-4])Q|Q([1-4]))(1[5-9]|2\d|3\d)(?![A-Za-z0-9])", re.I
)
_SHORT_MONTHS_RE = re.compile(r"(?<![A-Za-z0-9])(3M|6M|9M)(1[5-9]|2\d|3\d)(?![A-Za-z0-9])", re.I)
_QUARTER_END_MMDD = {"1": "03-31", "2": "06-30", "3": "09-30", "4": "12-31"}
_MAX_ARCHIVE_SUBHUBS = 3
_ARCHIVE_SUBHUB_RE = re.compile(
    r"/(?:financial[-_]?statements|financial[-_]?tables|results[-_]?announcements|"
    r"presentations|annual[-_]?reports|interim[-_]?reports|quarterly[-_]?reports|"
    r"financial[-_]?reports|databooks?)(?:/|$)",
    re.I,
)
_MAX_DETERMINISTIC_HTML_ASSETS = 80
_MAX_TOP_LEVEL_MANIFEST_LINKS = 500
_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_RAW_PDF_URL_RE = re.compile(r"https?://[^\s\"'<>]+\.pdf(?:\?[^\s\"'<>]*)?", re.I)
_ANNOUNCEMENT_PDF_CATEGORIES = frozenset(
    {
        "presentation",
        "results_release",
        "annual_report",
        "interim_report",
        "quarterly_report",
        "financial_statements",
        "databook",
        "current_report",
    }
)
_PRECACHE_CATEGORIES = frozenset(
    {
        "transcript",
        "prepared_remarks",
        "presentation",
        "results_release",
        "annual_report",
        "interim_report",
        "quarterly_report",
        "financial_statements",
        "current_report",
    }
)
_NON_HTML_EXT_RE = re.compile(
    r"\.(?:pdf|pptx?|xlsx?|csv|docx?|zip|mp3|m4a|wav|ogg|opus|mp4|m3u8|png|jpe?g|gif|svg)$",
    re.I,
)
_INLINE_TRANSCRIPT_RE = re.compile(
    r'(?:class=["\'][^"\']*transcript[^"\']*["\']|<h[1-4][^>]*>\s*transcript\s*</h[1-4]>)',
    re.I,
)
_EXCHANGE_PORTAL_DOMAINS = frozenset({"hkexnews.hk", "sec.gov", "asx.com.au", "markitdigital.com"})
MAX_IR_ASSET_BYTES = 25 * 1024 * 1024
MAX_IR_ASSET_CACHE_TOTAL_BYTES = 256 * 1024 * 1024
_ASSET_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def is_valid_asset_id(asset_id: str) -> bool:
    return bool(_ASSET_ID_RE.fullmatch(asset_id)) and asset_id not in {".", ".."}


def normalize_media_type(content_type: str | None) -> str:
    return (content_type or "").split(";", 1)[0].strip().lower() or "application/octet-stream"


def ir_asset_cache_paths(data_dir: Path, asset_id: str) -> tuple[Path, Path]:
    if not is_valid_asset_id(asset_id):
        raise ValueError("invalid asset_id")
    cache_dir = data_dir / "ir_asset_cache"
    return cache_dir / f"{asset_id}.bin", cache_dir / f"{asset_id}.meta.json"


def read_cached_ir_asset(
    data_dir: Path,
    asset_id: str,
    *,
    max_bytes: int = MAX_IR_ASSET_BYTES,
) -> tuple[Path, str] | None:
    if not is_valid_asset_id(asset_id):
        return None
    bin_path, meta_path = ir_asset_cache_paths(data_dir, asset_id)
    try:
        if bin_path.is_symlink() or meta_path.is_symlink():
            return None
        if not bin_path.is_file() or not meta_path.is_file():
            return None
        size = bin_path.stat().st_size
        if size > max_bytes:
            return None
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(meta, dict):
            return None
        raw_ct = meta.get("content_type")
        if not isinstance(raw_ct, str):
            return None
        return bin_path, normalize_media_type(raw_ct)
    except (OSError, ValueError):
        return None


def write_cached_ir_asset(
    data_dir: Path,
    asset_id: str,
    data: bytes,
    content_type: str | None,
    *,
    max_bytes: int = MAX_IR_ASSET_BYTES,
    max_total_bytes: int = MAX_IR_ASSET_CACHE_TOTAL_BYTES,
) -> bool:
    if not is_valid_asset_id(asset_id) or len(data) > max_bytes:
        return False
    bin_path, meta_path = ir_asset_cache_paths(data_dir, asset_id)
    cache_dir = bin_path.parent
    media_type = normalize_media_type(content_type)
    try:
        cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(dir=cache_dir, prefix=f".{asset_id}.", delete=False) as tf:
            tf.write(data)
            tmp_bin = Path(tf.name)
        os.replace(tmp_bin, bin_path)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=cache_dir, prefix=f".{asset_id}.meta.", delete=False
        ) as mf:
            json.dump({"content_type": media_type}, mf)
            tmp_meta = Path(mf.name)
        os.replace(tmp_meta, meta_path)
        # Enforce bounded total cache size by evicting oldest .bin entries.
        entries: list[tuple[float, int, Path]] = []
        total_size = 0
        for candidate in cache_dir.glob("*.bin"):
            if candidate.is_symlink() or not candidate.is_file():
                continue
            st = candidate.stat()
            entries.append((st.st_mtime, st.st_size, candidate))
            total_size += st.st_size
        if total_size > max_total_bytes:
            entries.sort(key=lambda item: item[0])
            for _, sz, old_bin in entries:
                if total_size <= max_total_bytes:
                    break
                if old_bin == bin_path:
                    continue
                old_meta = old_bin.with_suffix(".meta.json")
                old_bin.unlink(missing_ok=True)
                old_meta.unlink(missing_ok=True)
                total_size -= sz
        return True
    except OSError:
        return False


def _is_exchange_portal(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    if not host:
        return False
    return any(host == dom or host.endswith("." + dom) for dom in _EXCHANGE_PORTAL_DOMAINS)


def _url_filename_label(url: str) -> str:
    path = unquote(urlsplit(url).path or "").rstrip("/")
    if not path or "/" not in path:
        return ""
    return path.rsplit("/", 1)[-1].strip()[:120]


def _build_manifest_entry(
    url: str, link_text: str, ctx: str, *, max_context_chars: int
) -> LinkManifestEntry:
    if link_text:
        return LinkManifestEntry(url=url, text=link_text, context=ctx or link_text)
    filename = _url_filename_label(url)
    effective_text = filename or ctx[:120]
    if ctx and filename and filename.casefold() not in ctx.casefold():
        effective_ctx = f"{ctx} {filename}"[:max_context_chars]
    else:
        effective_ctx = (ctx or filename)[:max_context_chars]
    return LinkManifestEntry(url=url, text=effective_text, context=effective_ctx)


def is_direct_media_url(url: str) -> bool:
    parsed = urlsplit(url)
    return bool(_DIRECT_MEDIA_EXT_RE.search(parsed.path))


def is_direct_doc_url(url: str) -> bool:
    parsed = urlsplit(url)
    return bool(_DIRECT_DOC_EXT_RE.search(parsed.path))


@dataclass(frozen=True)
class LinkManifestEntry:
    url: str
    text: str
    context: str


class _ManifestParser(HTMLParser):
    def __init__(self, base_url: str, *, max_context_chars: int = 180) -> None:
        super().__init__(convert_charrefs=True)
        self._base_url = base_url
        self._max_context_chars = max_context_chars
        self._skip_depth = 0
        self._containers: list[tuple[str, list[str], list[tuple[str, str, bool]]]] = []
        self._in_anchor_href: str | None = None
        self._anchor_text: list[str] = []
        self._anchor_fallback: str = ""
        self.entries: list[LinkManifestEntry] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _CHROME_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if lower in _CONTAINER_TAGS:
            self._containers.append((lower, [], []))
        elif lower == "a":
            attr_map = dict(attrs)
            href = (attr_map.get("href") or "").strip()
            if href and not href.startswith("#"):
                self._in_anchor_href = href
                self._anchor_text = []
                self._anchor_fallback = " ".join(
                    (attr_map.get("aria-label") or attr_map.get("title") or "").split()
                )[:120]

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_anchor_href is not None:
            self._anchor_text.append(data)
        for _, buf, _ in self._containers:
            buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _CHROME_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if lower == "a" and self._in_anchor_href is not None:
            raw_href = self._in_anchor_href
            visible_text = " ".join("".join(self._anchor_text).split())[:120]
            is_icon_only = not visible_text
            text = visible_text or self._anchor_fallback
            self._in_anchor_href = None
            self._anchor_text = []
            self._anchor_fallback = ""
            try:
                resolved = public_url(urljoin(self._base_url, raw_href))
            except ValueError:
                return
            if self._containers:
                self._containers[-1][2].append((resolved, text, is_icon_only))
            else:
                self.entries.append(
                    _build_manifest_entry(
                        resolved, text, text, max_context_chars=self._max_context_chars
                    )
                )
        elif lower in _CONTAINER_TAGS and self._containers:
            # Pop matching container (tolerant of unclosed tags)
            idx = len(self._containers) - 1
            while idx >= 0 and self._containers[idx][0] != lower:
                idx -= 1
            if idx < 0:
                return
            tag_name, text_buf, pending_links = self._containers.pop(idx)
            ctx = " ".join("".join(text_buf).split())[: self._max_context_chars]
            if pending_links and self._containers:
                # Propagate icon-only links out of empty or short metadata <div> wrappers
                # (e.g. date badge + download icon inside an <article> card) so sibling headings
                # in the enclosing card are included in context without affecting table rows.
                short_icon_wrapper = (
                    tag_name == "div"
                    and len(ctx) < 30
                    and all(icon_only for _, _, icon_only in pending_links)
                )
                if not ctx or short_icon_wrapper:
                    self._containers[-1][2].extend(pending_links)
                    return
            for resolved, link_text, _ in pending_links:
                self.entries.append(
                    _build_manifest_entry(
                        resolved, link_text, ctx, max_context_chars=self._max_context_chars
                    )
                )

    def finalize(self) -> None:
        while self._containers:
            _, text_buf, pending_links = self._containers.pop()
            ctx = " ".join("".join(text_buf).split())[: self._max_context_chars]
            for resolved, link_text, _ in pending_links:
                self.entries.append(
                    _build_manifest_entry(
                        resolved, link_text, ctx, max_context_chars=self._max_context_chars
                    )
                )


def extract_link_manifest(
    url: str,
    html_body: str,
    *,
    seen_urls: Collection[str] | None = None,
    max_links: int = 200,
    max_context_chars: int = 180,
) -> tuple[LinkManifestEntry, ...]:
    """Strip nav/header/footer chrome and return deduplicated new links with container context."""
    parser = _ManifestParser(url, max_context_chars=max_context_chars)
    parser.feed(html_body)
    parser.finalize()
    already_seen = set(seen_urls) if seen_urls else set()
    emitted: set[str] = set()
    result: list[LinkManifestEntry] = []
    for entry in parser.entries:
        if entry.url in emitted or entry.url in already_seen:
            continue
        emitted.add(entry.url)
        result.append(entry)
        if len(result) >= max_links:
            break
    return tuple(result)


def _source_hosts(source: Source) -> set[str]:
    return {
        h.lower()
        for u in (
            source.calendar_url,
            source.results_url,
            source.announcements_url,
            source.presentations_url,
            source.transcripts_url,
            source.archive_url,
        )
        if u and (h := urlsplit(u).hostname)
    }


def _is_official_page(source: Source, page_url: str) -> bool:
    try:
        norm = public_url(page_url)
    except ValueError:
        return False
    host = (urlsplit(norm).hostname or "").lower()
    if not host:
        return False
    registered = _source_hosts(source)
    return host in registered or any(same_apex(host, reg) for reg in registered)


class _DeltaItem(BaseModel):
    url: str
    category: str
    title: str
    published_date: str | None = None
    period: str | None = None
    evidence: str


class _DeltaBatch(BaseModel):
    items: list[_DeltaItem] = Field(default_factory=list, max_length=100)


async def _classify_ir_delta_chunk(
    source: Source,
    page_url: str,
    manifest: Sequence[LinkManifestEntry],
    runner: AgentRunner,
    *,
    event_id: str | None = None,
    model: str | None = None,
) -> tuple[list[dict[str, Any]], int, bool]:
    """Classify one chunk (<= 100 links) in 1 non-agentic JSON call, returning (assets, calls, ok)."""
    if not manifest or not _is_official_page(source, page_url):
        return [], 0, False

    by_url = {entry.url: entry for entry in manifest}
    compact_links = [
        {"url": entry.url, "text": entry.text, "context": entry.context} for entry in manifest
    ]
    result = await runner.run(
        AgentTask(
            kind="json",
            max_turns=1,
            system=(
                "Classify newly discovered investor-relations links for this issuer. "
                "Include only official presentation, transcript, results_release, databook, "
                "annual_report, interim_report, quarterly_report, current_report, "
                "audio_replay (direct downloadable .mp3/.m4a/.wav/.ogg/.opus/.mp4 files only), "
                "or webcast_page (HTML webcast/YouTube/Vimeo/HLS .m3u8 pages) links. "
                "Classify material non-earnings corporate announcements on announcements pages "
                "(dividends, share buybacks, M&A/acquisitions/disposals, bond/capital issuances, "
                "credit rating actions, trading updates, board/CEO changes, Pillar 3 regulatory "
                "capital disclosure reports, SREP / Pillar 2 (P2R) capital requirement announcements, "
                "and other regulatory disclosures) "
                "as current_report; keep earnings/results releases as results_release. "
                "Exclude generic marketing, CSR/ESG blog posts, navigation, legal, social, "
                "upcoming/future event registration links, and unrelated links. "
                "Whenever anchor text is generic (e.g. 'PDF', 'Transcript', 'Webcast', "
                "'Listen', 'Click here'), compose a concise descriptive event or report title "
                "from context. "
                "Quote evidence verbatim from text or context. Never invent URLs."
            ),
            prompt=json.dumps(
                {
                    "issuer": {"key": source.key, "ticker": source.ticker, "name": source.name},
                    "page_url": page_url,
                    "links": compact_links,
                }
            ),
            schema=_DeltaBatch,
            model=model,
        )
    )
    calls = 2 if result.repaired else 1
    if result.parsed is None:
        return [], calls, False

    parsed = _DeltaBatch.model_validate(result.parsed)
    now_iso = datetime.now(timezone.utc).isoformat()
    verified: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in parsed.items:
        try:
            norm_url = public_url(item.url)
        except ValueError:
            continue
        entry = by_url.get(norm_url)
        if entry is None or norm_url in seen:
            continue
        category = item.category.strip().lower().replace("-", "_").replace(" ", "_")
        if category not in _ALLOWED_CATEGORIES:
            continue
        if category == "audio_replay" and not is_direct_media_url(norm_url):
            category = "webcast_page"
        haystack = " ".join(f"{entry.text} {entry.context}".split()).casefold()
        needle = " ".join(item.evidence.split()).casefold()
        if not needle or needle not in haystack:
            continue
        seen.add(norm_url)
        verified.append(
            {
                "id": digest([source.key, norm_url])[:24],
                "source_key": source.key,
                "event_id": event_id,
                "url": norm_url,
                "category": category,
                "role": category,
                "title": (item.title.strip() or entry.text)[:120],
                "published_date": item.published_date,
                "period": item.period,
                "evidence": item.evidence[:500],
                "evidence_url": page_url,
                "first_seen": now_iso,
            }
        )
    return verified, calls, True


async def classify_ir_delta(
    source: Source,
    page_url: str,
    manifest: Sequence[LinkManifestEntry],
    runner: AgentRunner,
    *,
    event_id: str | None = None,
    model: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Classify newly discovered IR links in non-agentic JSON chunks of <= 100 links."""
    if not manifest or not _is_official_page(source, page_url):
        return [], 0
    verified: list[dict[str, Any]] = []
    total_calls = 0
    for start in range(0, len(manifest), _DELTA_CHUNK_SIZE):
        chunk = manifest[start : start + _DELTA_CHUNK_SIZE]
        items, calls, _ = await _classify_ir_delta_chunk(
            source,
            page_url,
            chunk,
            runner,
            event_id=event_id,
            model=model,
        )
        total_calls += calls
        verified.extend(items)
    return verified, total_calls


_CURRENT_REPORT_RE = re.compile(
    r"(?:"
    r"\bshare\s+(?:buyback|repurchase)\b"
    r"|\bbuyback(?:\s+program(?:me)?|\s+update|\s+announcement)?\b"
    r"|\bshare\s+cancellation\b"
    r"|\b(?:interim|final|special|quarterly|annual|cash)\s+dividend\b"
    r"|\bdividend\s+(?:declaration|announcement|notice|payment|update|policy)\b"
    r"|\btrading\s+update\b"
    r"|\b(?:bond|notes|debt|capital|tier\s*[12]|at1|mrel)\s+(?:issuance|offering|issue|raise|raising|redemption)\b"
    r"|\bcredit\s+rating\b"
    r"|\bregulatory\s+announcement\b"
    r"|\brns\b"
    r"|\b(?:board|directorate)\s+change\b"
    r"|\b(?:ceo|cfo|chair(?:man)?|director)\s+(?:appointment|resignation|retirement|succession)\b"
    r"|\b(?:acquisition\s+of|disposal\s+of|divestiture\s+of|sale\s+of|merger\s+with|proposed\s+acquisition|proposed\s+merger)\b"
    r"|\bform\s+[68]-k\b"
    r"|\bcurrent\s+report\b"
    r")",
    re.IGNORECASE,
)


def _classify_q4_doc(
    title: str, meta: str, url: str, *, allow_current_report: bool = False
) -> str | None:
    raw_meta = f"{title} {meta}".lower()
    path_lower = unquote(urlsplit(url).path or "").lower()
    fname_norm = re.sub(r"[-_]+", " ", _url_filename_label(url).lower())
    lower_meta = re.sub(r"[-_]+", " ", raw_meta)
    combined = f"{lower_meta} {fname_norm}"
    if "prepared remarks" in combined or "cfo commentary" in combined:
        return "prepared_remarks"
    if "transcript" in combined:
        return "transcript"
    if path_lower.endswith((".xlsx", ".xls", ".csv")) or any(
        k in lower_meta
        for k in (
            "databook",
            "data book",
            "supplemental",
            "spreadsheet",
            "excel",
            "financial tables",
            "fact sheet",
            "factbook",
        )
    ):
        return "databook"
    sec_cat = is_sec_periodic_ir_mirror(url, lower_meta)
    if sec_cat is not None:
        return sec_cat
    if any(
        k in combined or k in path_lower
        for k in ("annual report", "annual-report", "annual_report", "annual financial report")
    ):
        return "annual_report"
    if any(
        k in combined or k in path_lower
        for k in (
            "interim report",
            "interim-report",
            "interim_report",
            "half year report",
            "half-year report",
            "half-year-report",
        )
    ):
        return "interim_report"
    if any(
        k in combined or k in path_lower
        for k in ("quarterly report", "quarterly-report", "quarterly_report")
    ):
        return "quarterly_report"
    if any(
        k in combined
        for k in (
            "financial statements",
            "condensed financial statements",
            "interim financial statements",
            "consolidated financial statements",
        )
    ):
        return "financial_statements"
    if any(
        k in combined
        for k in (
            "press release",
            "earnings release",
            "news release",
            "results release",
            "results announcement",
            "financial results",
            "earnings announcement",
            "trading statement",
        )
    ):
        return "results_release"
    if any(k in combined for k in ("presentation", "slide", "deck")):
        return "presentation"
    if is_direct_media_url(url) or any(
        k in lower_meta for k in ("webcast", "replay", "audio", "video", "broadcast")
    ):
        return "audio_replay" if is_direct_media_url(url) else "webcast_page"
    if allow_current_report and _CURRENT_REPORT_RE.search(lower_meta):
        return "current_report"
    return None


async def discover_q4_ir_assets(
    transport: Transport,
    source: Source,
    *,
    today: date | None = None,
    lookback_days: int = 365,
) -> list[dict[str, Any]]:
    """Deterministically harvest presentations, transcripts, and webcasts from Q4 JSON feeds."""
    seed = source.presentations_url or source.results_url or source.calendar_url
    host = (urlsplit(seed).hostname or "").lower()
    if not host:
        return []
    base = f"https://{host}"
    ref_date = today or datetime.now(timezone.utc).date()
    cutoff = ref_date - timedelta(days=lookback_days)
    years = sorted(range(cutoff.year, ref_date.year + 1), reverse=True)
    now_iso = datetime.now(timezone.utc).isoformat()
    assets: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    async def _get_json(url: str) -> dict[str, Any] | None:
        try:
            try:
                resp = await transport.get(url, trip_breaker_on_403=False)
            except TypeError:
                resp = await transport.get(url)
        except Exception:
            return None
        if resp.status == 304 or not resp.body:
            return None
        try:
            data = json.loads(resp.body)
        except (ValueError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    for year in years:
        ev_url = f"{base}/feed/Event.svc/GetEventList?" + urlencode(
            {
                "LanguageId": 1,
                "eventDateFilter": 3,
                "pageSize": 50,
                "pageNumber": 0,
                "year": year,
            }
        )
        ev_payload = await _get_json(ev_url)
        for item in (ev_payload or {}).get("GetEventListResult") or []:
            if not isinstance(item, dict):
                continue
            ev_title = " ".join(html.unescape(str(item.get("Title") or "")).split())
            dt_info = _parse_q4_datetime(item.get("StartDate"))
            if not ev_title or dt_info is None or dt_info[0] < cutoff or dt_info[0] > ref_date:
                continue
            pub_date = dt_info[0].isoformat()
            for att in item.get("Attachments") or []:
                if not isinstance(att, dict):
                    continue
                raw_att_title = " ".join(html.unescape(str(att.get("Title") or "")).split())
                raw_att = str(att.get("Url") or "").strip()
                if not raw_att:
                    continue
                try:
                    att_url = public_url(urljoin(base, raw_att))
                except ValueError:
                    continue
                if att_url in seen_urls:
                    continue
                cat = _classify_q4_doc(
                    raw_att_title or ev_title, str(att.get("Type") or ""), att_url
                )
                if cat is None:
                    continue
                att_title = normalize_ir_title(
                    raw_att_title,
                    context_title=ev_title,
                    url=att_url,
                    category=cat,
                )
                seen_urls.add(att_url)
                assets.append(
                    {
                        "id": digest([source.key, att_url])[:24],
                        "source_key": source.key,
                        "event_id": None,
                        "url": att_url,
                        "category": cat,
                        "role": cat,
                        "title": att_title,
                        "published_date": pub_date,
                        "period": None,
                        "evidence": (raw_att_title or ev_title)[:500],
                        "evidence_url": ev_url,
                        "first_seen": now_iso,
                    }
                )
            raw_wc = str(item.get("WebCastLink") or "").strip()
            if raw_wc:
                try:
                    wc_url = public_url(urljoin(base, raw_wc))
                except ValueError:
                    wc_url = ""
                if wc_url and wc_url not in seen_urls:
                    seen_urls.add(wc_url)
                    cat = "audio_replay" if is_direct_media_url(wc_url) else "webcast_page"
                    assets.append(
                        {
                            "id": digest([source.key, wc_url])[:24],
                            "source_key": source.key,
                            "event_id": None,
                            "url": wc_url,
                            "category": cat,
                            "role": cat,
                            "title": ev_title[:120],
                            "published_date": pub_date,
                            "period": None,
                            "evidence": ev_title[:500],
                            "evidence_url": ev_url,
                            "first_seen": now_iso,
                        }
                    )

        pres_url = f"{base}/feed/Presentation.svc/GetPresentationList?" + urlencode(
            {
                "LanguageId": 1,
                "bodyType": 0,
                "presentationDateFilter": 3,
                "pageSize": 50,
                "pageNumber": 0,
                "year": year,
            }
        )
        payload = await _get_json(pres_url)
        for item in (payload or {}).get("GetPresentationListResult") or []:
            if not isinstance(item, dict):
                continue
            title = " ".join(html.unescape(str(item.get("Title") or "")).split())
            dt_info = _parse_q4_datetime(item.get("PresentationDate"))
            raw_doc = str(item.get("DocumentPath") or "").strip()
            if not title or dt_info is None or dt_info[0] < cutoff or not raw_doc:
                continue
            try:
                doc_url = public_url(urljoin(base, raw_doc))
            except ValueError:
                continue
            if doc_url in seen_urls:
                continue
            seen_urls.add(doc_url)
            assets.append(
                {
                    "id": digest([source.key, doc_url])[:24],
                    "source_key": source.key,
                    "event_id": None,
                    "url": doc_url,
                    "category": "presentation",
                    "role": "presentation",
                    "title": title[:120],
                    "published_date": dt_info[0].isoformat(),
                    "period": None,
                    "evidence": title[:500],
                    "evidence_url": pres_url,
                    "first_seen": now_iso,
                }
            )

        fr_url = f"{base}/feed/FinancialReport.svc/GetFinancialReportList?" + urlencode(
            {
                "LanguageId": 1,
                "pageSize": 50,
                "pageNumber": 0,
                "year": year,
            }
        )
        fr_payload = await _get_json(fr_url)
        for item in (fr_payload or {}).get("GetFinancialReportListResult") or []:
            if not isinstance(item, dict):
                continue
            report_title = " ".join(
                html.unescape(str(item.get("ReportTitle") or item.get("Title") or "")).split()
            )
            report_subtype = str(item.get("ReportSubType") or "")
            report_dt_info = _parse_q4_datetime(item.get("ReportDate"))
            filing_dt_info = _parse_q4_datetime(item.get("FilingDate"))
            doc_dt_info = _parse_q4_datetime(item.get("DocumentDate"))
            dt_info = report_dt_info or filing_dt_info or doc_dt_info
            if dt_info is not None and dt_info[0] < cutoff:
                continue
            fr_default_pub_date: str | None = (
                dt_info[0].isoformat() if dt_info is not None else None
            )
            raw_docs = list(item.get("Documents") or [])
            if not raw_docs and item.get("DocumentPath"):
                raw_docs = [
                    {
                        "DocumentTitle": report_title,
                        "DocumentCategory": report_subtype,
                        "DocumentPath": item.get("DocumentPath"),
                    }
                ]
            for doc in raw_docs:
                if not isinstance(doc, dict):
                    continue
                raw_doc_title = " ".join(
                    html.unescape(str(doc.get("DocumentTitle") or doc.get("Title") or "")).split()
                )
                raw_doc = str(doc.get("DocumentPath") or doc.get("Url") or "").strip()
                if not raw_doc:
                    continue
                try:
                    doc_url = public_url(urljoin(base, raw_doc))
                except ValueError:
                    continue
                doc_host = (urlsplit(doc_url).hostname or "").lower()
                if source.sec_cik is not None and (
                    doc_host == "sec.gov" or doc_host.endswith(".sec.gov")
                ):
                    continue
                if doc_url in seen_urls:
                    continue
                doc_meta = (
                    f"{report_title} {doc.get('DocumentCategory') or ''} "
                    f"{doc.get('DocumentType') or ''} {report_subtype}"
                )
                cat = _classify_q4_doc(raw_doc_title, doc_meta, doc_url)
                if cat is None:
                    combined_lower = f"{raw_doc_title} {report_title} {report_subtype}".lower()
                    if "annual" in combined_lower:
                        cat = "annual_report"
                    elif any(k in combined_lower for k in ("quarter", "results", "financial")):
                        cat = "results_release"
                    else:
                        continue
                doc_title = normalize_ir_title(
                    raw_doc_title,
                    context_title=report_title,
                    url=doc_url,
                    category=cat,
                )
                if not doc_title:
                    continue
                is_sec_periodic = (
                    is_sec_periodic_ir_mirror(doc_url, f"{raw_doc_title} {doc_meta}") is not None
                )
                if is_sec_periodic:
                    fr_period: str | None = (
                        report_dt_info[0].isoformat() if report_dt_info is not None else None
                    )
                    if filing_dt_info is not None and (
                        report_dt_info is None or filing_dt_info[0] != report_dt_info[0]
                    ):
                        fr_pub_date: str | None = filing_dt_info[0].isoformat()
                    else:
                        fr_pub_date = None
                else:
                    fr_period = None
                    fr_pub_date = fr_default_pub_date
                seen_urls.add(doc_url)
                assets.append(
                    {
                        "id": digest([source.key, doc_url])[:24],
                        "source_key": source.key,
                        "event_id": None,
                        "url": doc_url,
                        "category": cat,
                        "role": cat,
                        "title": doc_title,
                        "published_date": fr_pub_date,
                        "period": fr_period,
                        "evidence": (raw_doc_title or report_title or doc_title)[:500],
                        "evidence_url": fr_url,
                        "first_seen": now_iso,
                    }
                )
    return assets


def _is_event_detail_url(source: Source, url: str) -> bool:
    """Return True for official same-apex HTML event-detail pages suitable for 2-hop harvest."""
    if not _is_official_page(source, url) or _is_exchange_portal(url):
        return False
    parsed = urlsplit(url)
    path = parsed.path or ""
    if _NON_HTML_EXT_RE.search(path):
        return False
    return bool(_EVENT_DETAIL_PATH_RE.search(path))


def _is_announcement_detail_url(source: Source, url: str) -> bool:
    """Return True for official same-apex HTML announcement wrapper pages (e.g. InvestorHub)."""
    if not _is_official_page(source, url) or _is_exchange_portal(url):
        return False
    parsed = urlsplit(url)
    path = parsed.path or ""
    if _NON_HTML_EXT_RE.search(path):
        return False
    return bool(_ANNOUNCEMENT_DETAIL_PATH_RE.search(path))


def _extract_announcement_pdf_assets(
    source: Source,
    detail_url: str,
    html_body: str,
    *,
    category: str,
    event_id: str | None = None,
    published_date: str | None = None,
    period: str | None = None,
    fallback_title: str = "",
) -> list[dict[str, Any]]:
    """Extract direct PDF links embedded in an official HTML announcement wrapper page."""
    now_iso = datetime.now(timezone.utc).isoformat()
    assets: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    cat = category if category in _ALLOWED_CATEGORIES else "results_release"

    candidate_urls: list[tuple[str, str]] = []
    for entry in extract_link_manifest(detail_url, html_body, max_links=120):
        if urlsplit(entry.url).path.lower().endswith(".pdf"):
            candidate_urls.append((entry.url, entry.text.strip()))
    for raw_url in _RAW_PDF_URL_RE.findall(html_body or ""):
        try:
            clean_url = public_url(raw_url)
        except ValueError:
            continue
        candidate_urls.append((clean_url, ""))

    for pdf_url, link_text in candidate_urls:
        if pdf_url == detail_url or pdf_url in seen_urls:
            continue
        seen_urls.add(pdf_url)
        title = (fallback_title or link_text or cat.replace("_", " ").title())[:120]
        assets.append(
            {
                "id": digest([source.key, pdf_url])[:24],
                "source_key": source.key,
                "event_id": event_id,
                "url": pdf_url,
                "category": cat,
                "role": cat,
                "title": title,
                "published_date": published_date,
                "period": period,
                "evidence": (fallback_title or link_text or title)[:500],
                "evidence_url": detail_url,
                "first_seen": now_iso,
            }
        )
        if len(assets) >= 4:
            break
    return assets


def _within_recheck_window(raw_date: str | None, ref_date: date) -> bool:
    if not isinstance(raw_date, str) or len(raw_date) < 10:
        return False
    try:
        dt = date.fromisoformat(raw_date[:10])
    except ValueError:
        return False
    delta = (ref_date - dt).days
    return -1 <= delta <= _EVENT_DETAIL_RECHECK_DAYS


def _extract_event_detail_assets(
    source: Source,
    detail_url: str,
    html_body: str,
    *,
    event_id: str | None = None,
    published_date: str | None = None,
    period: str | None = None,
    fallback_title: str = "",
) -> list[dict[str, Any]]:
    """Deterministically extract official transcripts, decks, and media from an event-detail page."""
    manifest = extract_link_manifest(detail_url, html_body, max_links=120)
    now_iso = datetime.now(timezone.utc).isoformat()
    assets: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    has_transcript_link = False

    for entry in manifest:
        if entry.url == detail_url or entry.url in seen_urls:
            continue
        meta = f"{entry.text} {entry.context}"
        cat = _classify_q4_doc(meta, "", entry.url)
        if cat not in {
            "transcript",
            "prepared_remarks",
            "presentation",
            "audio_replay",
            "webcast_page",
            "databook",
        }:
            continue
        # Avoid re-emitting sibling event-detail links as recursive webcasts.
        if cat == "webcast_page" and _is_event_detail_url(source, entry.url):
            continue
        seen_urls.add(entry.url)
        if cat == "transcript":
            has_transcript_link = True
        title = (entry.text.strip() or fallback_title or cat.replace("_", " ").title())[:120]
        if title.lower() in {"here", "pdf", "download", "view", "click here"} and fallback_title:
            title = f"{fallback_title} ({cat.replace('_', ' ').title()})"[:120]
        assets.append(
            {
                "id": digest([source.key, entry.url])[:24],
                "source_key": source.key,
                "event_id": event_id,
                "url": entry.url,
                "category": cat,
                "role": cat,
                "title": title,
                "published_date": published_date,
                "period": period,
                "evidence": (entry.context or entry.text or title)[:500],
                "evidence_url": detail_url,
                "first_seen": now_iso,
            }
        )

    if not has_transcript_link and _INLINE_TRANSCRIPT_RE.search(html_body):
        assets.append(
            {
                "id": digest([source.key, detail_url])[:24],
                "source_key": source.key,
                "event_id": event_id,
                "url": detail_url,
                "category": "transcript",
                "role": "transcript",
                "title": (fallback_title or "Official Event Transcript")[:120],
                "published_date": published_date,
                "period": period,
                "evidence": (fallback_title or "Event page transcript")[:500],
                "evidence_url": detail_url,
                "first_seen": now_iso,
            }
        )
    return assets


def _infer_date_from_url_or_text(url: str, text: str) -> tuple[str | None, str | None]:
    """Infer `(published_date, period)` from unambiguous URL/filename or link-text tokens."""
    period: str | None = None
    haystack = f"{unquote(url)} {text}"
    qm = _QUARTER_YEAR_RE.search(haystack)
    if qm:
        period = f"{qm.group(2)}Q{qm.group(1)}"
    else:
        sqm = _SHORT_QUARTER_RE.search(haystack)
        if sqm:
            q_num = sqm.group(1) or sqm.group(2)
            period = f"20{sqm.group(3)}Q{q_num}"
        else:
            smm = _SHORT_MONTHS_RE.search(haystack)
            if smm:
                q_map = {"3M": "Q1", "6M": "Q2", "9M": "Q3"}
                period = f"20{smm.group(2)}{q_map[smm.group(1).upper()]}"

    for raw_match in (_ISO_DATE_RE.search(haystack),):
        if raw_match:
            try:
                dt = date(int(raw_match.group(1)), int(raw_match.group(2)), int(raw_match.group(3)))
                return dt.isoformat(), period
            except ValueError:
                pass

    ddmm = _DD_MM_YYYY_RE.search(haystack)
    if ddmm:
        try:
            dt = date(int(ddmm.group(3)), int(ddmm.group(2)), int(ddmm.group(1)))
            return dt.isoformat(), period
        except ValueError:
            pass

    dm = _DDMMYYYY_SEG_RE.search(url)
    if dm:
        try:
            dt = date(int(dm.group(3)), int(dm.group(2)), int(dm.group(1)))
            return dt.isoformat(), period
        except ValueError:
            pass

    ym = _YYMMDD_FILE_RE.search(urlsplit(url).path)
    if ym:
        try:
            dt = date(2000 + int(ym.group(1)), int(ym.group(2)), int(ym.group(3)))
            return dt.isoformat(), period
        except ValueError:
            pass

    if qm:
        return f"{qm.group(2)}-{_QUARTER_END_MMDD[qm.group(1)]}", period

    return None, period


def _same_page_url(url_a: str | None, url_b: str | None) -> bool:
    if not url_a or not url_b:
        return False
    a, b = urlsplit(url_a.strip()), urlsplit(url_b.strip())
    return (
        a.scheme.lower() == b.scheme.lower()
        and (a.hostname or "").lower() == (b.hostname or "").lower()
        and (a.path.rstrip("/") or "/") == (b.path.rstrip("/") or "/")
    )


def _menu_urls(page: str, manifest: Sequence[LinkManifestEntry], html_body: str) -> list[str]:
    """Include navigation links, which are intentionally absent from the document manifest."""
    from earnings_watch.providers.generic_ir import Links

    urls = [e.url for e in manifest]
    if html_body:
        parser = Links(page)
        parser.feed(html_body)
        urls.extend(item["url"] for item in parser.links if item.get("url"))
    return urls


def _regulatory_hub(page: str, manifest: Sequence[LinkManifestEntry], html_body: str) -> str | None:
    for url in _menu_urls(page, manifest, html_body):
        try:
            parts = urlsplit(public_url(url))
        except ValueError:
            continue
        section = parts.path.rstrip("/").split("/")[-1].casefold()
        if parts.hostname == urlsplit(page).hostname and section in {
            "regulatory-reporting",
            "pillar-3-disclosures",
            "3rd-pillar-basel",
        }:
            return url
    return None


def _pillar_period(filename: str) -> date | None:
    """Only bare report names. Entity prefixes can identify a subsidiary."""
    stem, _, ext = filename.lower().rpartition(".")
    if ext not in {"pdf", "xlsx"}:
        return None
    match = re.fullmatch(r"pillar-3-report-([1-4])q((?:20)?\d{2})", stem)
    if match:
        return date.fromisoformat(f"20{match[2][-2:]}-{_QUARTER_END_MMDD[match[1]]}")
    for pattern, fmt in (
        (r"pillar3_(\d{8})", "%d%m%Y"),
        (r"\d{8}-quarterly-pillar-3-disclosures-(\d{1,2}-[a-z]+-\d{4})", "%d-%B-%Y"),
    ):
        if match := re.fullmatch(pattern, stem):
            try:
                end = datetime.strptime(match[1], fmt).date()
            except ValueError:
                return None
            if end.isoformat()[5:] in _QUARTER_END_MMDD.values():
                return end
    return None


def _pillar_reports(
    source: Source,
    page: str,
    manifest: Sequence[LinkManifestEntry],
    today: date,
    known: set[str],
) -> list[dict[str, Any]]:
    """Bound the extra downloads and leave scope verification to the filing reader."""
    reports: list[dict[str, Any]] = []
    seen = set(known)
    for entry in manifest:
        try:
            url = public_url(entry.url)
        except ValueError:
            continue
        parts = urlsplit(url)
        if url in seen or parts.hostname != urlsplit(page).hostname:
            continue
        end = _pillar_period(unquote(parts.path.split("/")[-1]))
        if not end or not 0 <= (today - end).days <= 183:
            continue
        label = f"Q{end.month // 3} {end.year}"
        title = f"{source.name} Pillar 3 Report {label}"
        # Short download labels may contain no issuer name at all. A different named
        # entity or an inconsistent quarter must never be relabelled as the parent.
        text = " ".join(entry.context.split())
        if not (
            re.fullmatch(r"PDF(?: [\d,.]+ [KM]B)?|Quarterly disclosures", text, re.I)
            or text.casefold().removesuffix(" pdf") == title.casefold()
            or re.fullmatch(
                r"\d{1,2} [a-z]+ \d{4} Pillar 3 Disclosures \d{4} for the [a-z ]+ ended "
                + end.strftime("%d %B %Y")
                + r"(?: [\d,.]+ [KM]B)?",
                text,
                re.I,
            )
        ):
            continue
        seen.add(url)
        reports.append(
            dict(
                id=digest([source.key, url])[:24],
                source_key=source.key,
                event_id=None,
                url=url,
                category="current_report",
                role="current_report",
                title=title,
                period=end.isoformat(),
                published_date=None,
                evidence=text,
                evidence_url=page,
            )
        )
    return sorted(reports, key=lambda a: a["period"], reverse=True)[:3]


def _discover_archive_subhubs(
    source: Source,
    archive_url: str,
    manifest: Sequence[LinkManifestEntry],
    existing_pages: Collection[str],
    *,
    html_body: str = "",
) -> list[str]:
    """Discover up to `_MAX_ARCHIVE_SUBHUBS` same-apex IR section subpages linked from `archive_url`."""
    archive_path = (urlsplit(archive_url).path or "").rstrip("/")
    visited = {p.rstrip("/") for p in existing_pages}
    candidate_urls = _menu_urls(archive_url, manifest, html_body)
    subhubs: list[str] = []
    for cand in candidate_urls:
        if cand.rstrip("/") in visited or not _is_official_page(source, cand):
            continue
        if _is_exchange_portal(cand):
            continue
        parsed = urlsplit(cand)
        path = (parsed.path or "").rstrip("/")
        if not path or _NON_HTML_EXT_RE.search(path):
            continue
        is_child_under_archive = bool(archive_path) and path.startswith(archive_path + "/")
        if not (is_child_under_archive and _ARCHIVE_SUBHUB_RE.search(path + "/")):
            continue
        visited.add(path)
        visited.add(cand.rstrip("/"))
        subhubs.append(cand)
        if len(subhubs) >= _MAX_ARCHIVE_SUBHUBS:
            break
    return subhubs


def _single_date_from_context(context: str) -> str | None:
    """Return ISO date only when `context` contains a single unambiguous date token."""
    dates: set[str] = set()
    for m in _ISO_DATE_RE.finditer(context):
        try:
            dates.add(date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat())
        except ValueError:
            pass
    for m in _DD_MM_YYYY_RE.finditer(context):
        try:
            dates.add(date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat())
        except ValueError:
            pass
    return next(iter(dates)) if len(dates) == 1 else None


_DIRECT_DOC_DET_CATEGORIES = frozenset(
    {
        "results_release",
        "presentation",
        "databook",
        "annual_report",
        "interim_report",
        "quarterly_report",
        "financial_statements",
    }
)


def _extract_deterministic_html_assets(
    source: Source,
    page_url: str,
    manifest: Sequence[LinkManifestEntry],
    *,
    already_found_urls: set[str],
    llm_reviewed_urls: set[str] | None = None,
    is_announcements_page: bool | None = None,
    event_id: str | None = None,
) -> list[dict[str, Any]]:
    """Deterministically harvest transcripts, prepared remarks, audio, allowlisted webcasts,
    official direct PDF/XLSX/PPTX reports, and material corporate announcements on ``announcements_url``.

    Uses only each anchor's own `text` and `url` (never sibling `context`) so table/card rows
    containing multiple documents never misclassify sibling links.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    assets: list[dict[str, Any]] = []
    local_seen: set[str] = set()
    ann_page = (
        is_announcements_page
        if is_announcements_page is not None
        else _same_page_url(page_url, source.announcements_url)
    )
    reviewed = llm_reviewed_urls or set()
    allowed_det_cats = {"transcript", "prepared_remarks", "audio_replay", "webcast_page"}
    if ann_page:
        allowed_det_cats.add("current_report")

    for entry in manifest:
        if entry.url == page_url or entry.url in already_found_urls or entry.url in local_seen:
            continue
        cat = _classify_q4_doc(
            entry.text,
            "",
            entry.url,
            allow_current_report=ann_page and entry.url not in reviewed,
        )
        is_allowlisted_wc = bool(_ALLOWLISTED_WEBCAST_URL_RE.match(entry.url))
        if cat is None and is_allowlisted_wc:
            cat = "webcast_page"
        is_direct_doc_cat = cat in _DIRECT_DOC_DET_CATEGORIES and is_direct_doc_url(entry.url)
        if cat is None or (cat not in allowed_det_cats and not is_direct_doc_cat):
            continue
        if cat == "webcast_page" and not is_allowlisted_wc:
            continue

        local_seen.add(entry.url)
        pub_date, period = _infer_date_from_url_or_text(entry.url, entry.text)
        if pub_date is None and entry.context:
            pub_date = _single_date_from_context(entry.context)
        title = normalize_ir_title(entry.text, url=entry.url, category=cat)
        assets.append(
            {
                "id": digest([source.key, entry.url])[:24],
                "source_key": source.key,
                "event_id": event_id,
                "url": entry.url,
                "category": cat,
                "role": cat,
                "title": title,
                "published_date": pub_date,
                "period": period,
                "evidence": (entry.text or title)[:500],
                "evidence_url": page_url,
                "first_seen": now_iso,
            }
        )
        if len(assets) >= _MAX_DETERMINISTIC_HTML_ASSETS:
            break
    return assets


async def harvest_ir_assets(
    catalogue: Catalogue,
    source: Source,
    transport: Transport,
    *,
    runner: AgentRunner | None = None,
    browser: Any | None = None,
    event_id: str | None = None,
    dry_run: bool = False,
    model: str | None = None,
    today: date | None = None,
    data_dir: Path | None = None,
    backfill_events: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Run deterministic Q4 + delta-manifest 1-shot LLM IR asset harvest for one issuer."""
    found: list[dict[str, Any]] = []
    calls_used = 0
    ref_date = today or datetime.now(timezone.utc).date()

    if source.ir_platform == "q4" or is_q4_source(source):
        q4_assets = await discover_q4_ir_assets(transport, source, today=ref_date)
        if event_id:
            for a in q4_assets:
                a["event_id"] = a.get("event_id") or event_id
        found.extend(q4_assets)

    prev_state = catalogue.state("fetch_state", source.key)
    seen_list: list[str] = list(prev_state.get("ir_seen_urls") or [])
    seen_set = set(seen_list)
    existing_asset_urls = {str(a.get("url") or "") for a in catalogue.ir_assets(source.key)}

    page_urls: list[str] = []
    for raw in (
        source.presentations_url,
        source.transcripts_url,
        source.results_url,
        source.announcements_url,
        source.archive_url,
        source.calendar_url,
    ):
        if raw and raw not in page_urls and not _is_exchange_portal(raw):
            page_urls.append(raw)

    new_seen: list[str] = []
    hosts = _source_hosts(source)
    apex_domains = {apex for h in hosts if (apex := apex_domain(h))}
    max_pages = 6 + _MAX_ARCHIVE_SUBHUBS
    regulatory_hub = None
    page_idx = 0
    while page_idx < len(page_urls) and page_idx < max_pages:
        page_url = page_urls[page_idx]
        page_idx += 1
        html_body = ""
        final_url = page_url
        if source.render_mode == "browser" and browser is not None:
            try:
                cap = await browser.read(page_url, allow_apex=apex_domains, allow_hosts=hosts)
                final_url = cap.url
                full_manifest = tuple(
                    LinkManifestEntry(
                        url=str(item["url"]),
                        text=str(item.get("title") or "")[:120],
                        context=str(item.get("title") or "")[:180],
                    )
                    for item in cap.links
                    if isinstance(item, dict) and item.get("url")
                )
            except Exception:
                continue
        else:
            try:
                resp = await transport.get(page_url)
            except Exception:
                if browser is not None:
                    try:
                        cap = await browser.read(
                            page_url, allow_apex=apex_domains, allow_hosts=hosts
                        )
                        final_url = cap.url
                        full_manifest = tuple(
                            LinkManifestEntry(
                                url=str(item["url"]),
                                text=str(item.get("title") or "")[:120],
                                context=str(item.get("title") or "")[:180],
                            )
                            for item in cap.links
                            if isinstance(item, dict) and item.get("url")
                        )
                    except Exception:
                        continue
                else:
                    continue
            else:
                if resp.status == 304 or not resp.body:
                    continue
                if "html" not in resp.content_type.lower():
                    continue
                final_url = resp.url
                html_body = resp.body.decode("utf-8", errors="replace")
                full_manifest = extract_link_manifest(
                    final_url,
                    html_body,
                    seen_urls=None,
                    max_links=_MAX_TOP_LEVEL_MANIFEST_LINKS,
                )

        if page_url == regulatory_hub:
            if urlsplit(final_url).hostname == urlsplit(page_url).hostname:
                found.extend(
                    _pillar_reports(
                        source,
                        final_url,
                        full_manifest,
                        ref_date,
                        existing_asset_urls | {a["url"] for a in found},
                    )
                )
            continue
        if (
            source.fy_end_month == 12
            and source.period_scheme == "calendar-q"
            and _same_page_url(page_url, source.results_url)
            and urlsplit(final_url).hostname == urlsplit(page_url).hostname
        ):
            hub = _regulatory_hub(final_url, full_manifest, html_body)
            if hub and not any(_same_page_url(hub, u) for u in page_urls):
                regulatory_hub = hub
                page_urls.append(hub)
                max_pages += 1

        if _same_page_url(page_url, source.archive_url) or _same_page_url(
            final_url, source.archive_url
        ):
            for sub_url in _discover_archive_subhubs(
                source, final_url, full_manifest, page_urls, html_body=html_body
            ):
                if sub_url not in page_urls:
                    page_urls.append(sub_url)

        if not full_manifest:
            continue

        delta_manifest = tuple(entry for entry in full_manifest if entry.url not in seen_set)
        is_dedicated_doc_hub = any(
            _same_page_url(page_url, hub) or _same_page_url(final_url, hub)
            for hub in (source.results_url, source.presentations_url, source.transcripts_url)
            if hub
        )

        llm_reviewed_urls: set[str] = set()
        if runner is not None and delta_manifest:
            for start in range(0, len(delta_manifest), _DELTA_CHUNK_SIZE):
                chunk = delta_manifest[start : start + _DELTA_CHUNK_SIZE]
                classified, used, ok = await _classify_ir_delta_chunk(
                    source,
                    final_url,
                    chunk,
                    runner,
                    event_id=event_id,
                    model=model,
                )
                calls_used += used
                if not ok:
                    continue
                found.extend(classified)
                skip_doc_seen = is_dedicated_doc_hub and not classified
                for entry in chunk:
                    llm_reviewed_urls.add(entry.url)
                    if skip_doc_seen and (
                        is_direct_doc_url(entry.url) or is_direct_media_url(entry.url)
                    ):
                        continue
                    if entry.url not in seen_set:
                        seen_set.add(entry.url)
                        new_seen.append(entry.url)

        found_urls = {str(a.get("url") or "") for a in found} | existing_asset_urls
        is_ann_page = _same_page_url(page_url, source.announcements_url) or _same_page_url(
            final_url, source.announcements_url
        )
        det_assets = _extract_deterministic_html_assets(
            source,
            final_url,
            full_manifest,
            already_found_urls=found_urls,
            llm_reviewed_urls=llm_reviewed_urls,
            is_announcements_page=is_ann_page,
            event_id=event_id,
        )
        if det_assets:
            found.extend(det_assets)
            for asset in det_assets:
                aurl = str(asset.get("url") or "")
                if aurl:
                    existing_asset_urls.add(aurl)
                    if aurl not in seen_set:
                        seen_set.add(aurl)
                        new_seen.append(aurl)

    # Bounded 2-hop crawl on official same-apex event-detail and announcement wrapper pages.
    detail_candidates: list[dict[str, Any]] = []
    detail_urls_seen: set[str] = set()
    for asset in found:
        aurl = str(asset.get("url") or "")
        cat = str(asset.get("category") or "")
        if not aurl or aurl in detail_urls_seen:
            continue
        if (cat in {"webcast_page", "transcript"} and _is_event_detail_url(source, aurl)) or (
            cat in _ANNOUNCEMENT_PDF_CATEGORIES and _is_announcement_detail_url(source, aurl)
        ):
            detail_urls_seen.add(aurl)
            detail_candidates.append(asset)
    for existing in catalogue.ir_assets(source.key):
        aurl = str(existing.get("url") or "")
        cat = str(existing.get("category") or "")
        if not aurl or aurl in detail_urls_seen:
            continue
        is_event_hop = (
            cat in {"webcast_page", "transcript", "prepared_remarks"}
            and _is_event_detail_url(source, aurl)
            and (
                backfill_events
                or _within_recheck_window(
                    existing.get("published_date") or existing.get("first_seen"), ref_date
                )
            )
        )
        is_announcement_hop = cat in _ANNOUNCEMENT_PDF_CATEGORIES and _is_announcement_detail_url(
            source, aurl
        )
        if is_event_hop or is_announcement_hop:
            detail_urls_seen.add(aurl)
            detail_candidates.append(existing)

    max_hops = _MAX_EVENT_DETAIL_HOPS_BACKFILL if backfill_events else _MAX_EVENT_DETAIL_HOPS
    max_precache = (
        _MAX_PRECACHE_PER_ISSUER_BACKFILL if backfill_events else _MAX_PRECACHE_PER_ISSUER
    )
    fetched_bodies: dict[str, tuple[bytes, str]] = {}
    for cand in detail_candidates[:max_hops]:
        cand_url = str(cand.get("url") or "")
        detail_html = ""
        detail_final = cand_url
        try:
            try:
                resp = await transport.get(cand_url, user_agent=_BROWSER_USER_AGENT)
            except TypeError:
                resp = await transport.get(cand_url)
            if resp.status == 200 and resp.body and "html" in resp.content_type.lower():
                detail_final = resp.url
                detail_html = resp.body.decode("utf-8", errors="replace")
                fetched_bodies[cand_url] = (resp.body, resp.content_type)
                fetched_bodies[detail_final] = (resp.body, resp.content_type)
        except Exception:
            if browser is not None:
                try:
                    cap = await browser.read(cand_url, allow_apex=apex_domains, allow_hosts=hosts)
                    detail_final = cap.url
                    link_anchors = "".join(
                        f'<a href="{html.escape(str(item["url"]), quote=True)}">'
                        f"{html.escape(str(item.get('title') or ''))}</a>"
                        for item in (cap.links or ())
                        if isinstance(item, dict) and item.get("url")
                    )
                    detail_html = (cap.text or "") + ("\n" + link_anchors if link_anchors else "")
                except Exception:
                    continue
            else:
                continue
        if not detail_html:
            continue
        if _is_announcement_detail_url(source, cand_url):
            sub_assets = _extract_announcement_pdf_assets(
                source,
                detail_final,
                detail_html,
                category=str(cand.get("category") or "results_release"),
                event_id=cand.get("event_id") or event_id,
                published_date=cand.get("published_date"),
                period=cand.get("period"),
                fallback_title=str(cand.get("title") or ""),
            )
        else:
            sub_assets = _extract_event_detail_assets(
                source,
                detail_final,
                detail_html,
                event_id=cand.get("event_id") or event_id,
                published_date=cand.get("published_date"),
                period=cand.get("period"),
                fallback_title=str(cand.get("title") or ""),
            )
        found.extend(sub_assets)

    if not dry_run:
        for asset in found:
            catalogue.put_ir_asset(asset)
        if data_dir is not None:
            precached = 0
            for asset in found:
                aid = str(asset.get("id") or "")
                aurl = str(asset.get("url") or "")
                if not aid or not aurl:
                    continue
                if aurl in fetched_bodies and read_cached_ir_asset(data_dir, aid) is None:
                    body_bytes, ctype = fetched_bodies[aurl]
                    write_cached_ir_asset(data_dir, aid, body_bytes, ctype)
                    continue
                if (
                    asset.get("category") in _PRECACHE_CATEGORIES
                    and precached < max_precache
                    and read_cached_ir_asset(data_dir, aid) is None
                ):
                    precached += 1
                    try:
                        resp = await transport.get(aurl)
                        if resp.status == 200 and resp.body:
                            write_cached_ir_asset(data_dir, aid, resp.body, resp.content_type)
                    except Exception:
                        if browser is not None and hasattr(browser, "download"):
                            try:
                                dl = await browser.download(aurl, max_bytes=MAX_IR_ASSET_BYTES)
                                if isinstance(dl, tuple) and len(dl) == 2:
                                    write_cached_ir_asset(data_dir, aid, dl[0], str(dl[1] or ""))
                            except Exception:
                                pass
        if new_seen:
            merged_seen = (seen_list + new_seen)[-_MAX_SEEN_URLS:]
            updated_state = dict(prev_state)
            updated_state["ir_seen_urls"] = merged_seen
            catalogue.set_state("fetch_state", source.key, updated_state)

    return found, calls_used
