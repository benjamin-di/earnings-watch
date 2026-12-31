"""Bounded sync orchestrator (`sync_once`) and one-way Markdown export projection."""

from __future__ import annotations

import hashlib
import json
import os
import re
import ssl
import tempfile
import time
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

from filings_library.adapters import FilingCandidate
from filings_library.adapters.asx import AsxAdapter
from filings_library.adapters.earnings_watch import EarningsWatchAdapter, is_direct_audio_url
from filings_library.adapters.esef_xbrl import EsefXbrlAdapter
from filings_library.adapters.hkexnews import HkexnewsAdapter
from filings_library.adapters.sec_edgar import SecEdgarAdapter
from filings_library.bank_snapshot import refresh_bank_snapshot, stale_bank_snapshots
from filings_library.cas import ContentAddressedStore, SymlinkRejectedError
from filings_library.extractor.app import MAX_EXTRACT_BYTES, ExtractorClient
from filings_library.models import (
    CompanyTarget,
    ArtifactKind,
    DocumentRecord,
    ExtractedDocument,
    ExtractedSection,
    FormFamily,
    SourceAdapter,
)
from filings_library.six_k import SixK, is_generic_title, read_six_k
from filings_library.store import (
    DEFAULT_GLOBAL_CAP_BYTES,
    FilingsStore,
    canonicalize_source_url,
    current_report_priority,
)
from filings_library.targets_client import LibraryTargetsClient
from filings_library.tls_aia import build_aia_ssl_context, is_missing_issuer_ssl_error
from filings_library.transcribe import (
    ASR_FORM_TYPE,
    TranscriptionBusyError,
    TranscriptionError,
    UnsupportedHlsStreamError,
    normalize_audio_to_wav,
    normalize_stream_to_wav,
    parse_parakeet_segments,
    run_remote_parakeet,
    segments_to_extracted_document,
    ssh_parakeet_command,
)
from filings_library.url_safety import (
    ASX_ALLOWED_HOSTS,
    ESEF_ALLOWED_HOSTS,
    HKEX_ALLOWED_HOSTS,
    SEC_ALLOWED_HOSTS,
    HostResolver,
    validate_public_https_url,
)
from filings_library.webcast import (
    WebcastAccessDeniedError,
    WebcastCaptchaRequiredError,
    WebcastNotReadyError,
    is_resolvable_webcast_url,
    resolve_webcast_audio,
)
from filings_library.xbrl import (
    MAX_XBRL_XML_BYTES,
    SEC_PERIODIC_XBRL_FORMS,
    companyfacts_financial_accessions,
    merge_company_facts_supplements,
    parse_sec_xbrl_instance_xml,
)

_XBRL_XML_CONVERTER_ID = "sec-xbrl-xml"
_XBRL_XML_CONVERTER_VERSION = "1.0.0"


def _xbrl_xml_cache_key(cik: int, accn: str) -> str:
    return hashlib.sha256(f"{_XBRL_XML_CONVERTER_ID}:{int(cik)}:{accn}".encode("utf-8")).hexdigest()


def _list_sec_periodic_accessions(
    store: FilingsStore, source_key: str
) -> list[tuple[str, str, str, str | None]]:
    """Return unique indexed SEC periodic (10-K/20-F/40-F/10-Q + /A) accessions for `source_key`."""
    placeholders = ",".join("?" for _ in SEC_PERIODIC_XBRL_FORMS)
    rows = store.conn.execute(
        f"""
        SELECT external_id, form_type, filing_date, period_end
        FROM documents
        WHERE source_key = ?
          AND adapter = ?
          AND form_type IN ({placeholders})
        ORDER BY CASE WHEN filing_date = 'undated' THEN '' ELSE filing_date END DESC
        """,
        (source_key, SourceAdapter.SEC_EDGAR.value, *sorted(SEC_PERIODIC_XBRL_FORMS)),
    ).fetchall()
    seen: set[str] = set()
    out: list[tuple[str, str, str, str | None]] = []
    for row in rows:
        ext = str(row["external_id"] or "").strip()
        accn = ext.split(":", 1)[0].strip() if ":" in ext else ext
        if not accn or accn in seen:
            continue
        seen.add(accn)
        out.append(
            (
                accn,
                str(row["form_type"] or "").strip(),
                str(row["filing_date"] or "").strip(),
                str(row["period_end"]).strip() if row["period_end"] else None,
            )
        )
    return out


_SAFE_COMPONENT_RE = re.compile(r"[^A-Za-z0-9_-]+")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
MAX_DOWNLOAD_REDIRECTS = 5

_ADAPTER_ALLOWED_HOSTS: dict[SourceAdapter, frozenset[str] | None] = {
    SourceAdapter.SEC_EDGAR: SEC_ALLOWED_HOSTS,
    SourceAdapter.HKEXNEWS: HKEX_ALLOWED_HOSTS,
    SourceAdapter.ESEF_XBRL: ESEF_ALLOWED_HOSTS,
    SourceAdapter.ASX: ASX_ALLOWED_HOSTS,
    SourceAdapter.EARNINGS_WATCH: None,
}


DEFAULT_PER_ISSUER_CAP_BYTES = 5 * 1024 * 1024 * 1024  # 5 GiB
DEFAULT_PER_ISSUER_MAX_DOCS = 500
_GENERIC_MIME_TYPES = frozenset({"", "application/octet-stream", "binary/octet-stream"})

_GENERIC_TITLES = frozenset(
    {
        "",
        "earnings call transcript",
        "earnings call",
        "listen to webcast",
        "listen to the webcast",
        "webcast",
        "webcast replay",
        "audio replay",
        "transcript",
        "pdf",
        "download",
        "download pdf",
        "view",
        "view pdf",
        "click here",
        "listen",
        "replay",
    }
)

_SEC_8K_ITEM_LINE_RE = re.compile(
    r"^item\s+\d+(?:\.\d+)?\.?\s*(?:other events|regulation fd disclosure|results of operations|"
    r"financial statements and exhibits|financial statements)?\.?$",
    re.IGNORECASE,
)
_SEC_BOILERPLATE_PREFIXES = (
    "united states",
    "securities and exchange commission",
    "washington, d.c.",
    "form 8-k",
    "current report",
    "pursuant to section",
    "date of report",
    "commission file number",
    "exact name of registrant",
    "check the appropriate box",
    "emerging growth company",
    "indicate by check mark",
    "registrant's telephone",
    "registrant’s telephone",
    "signatures",
    "signature",
    "table of contents",
    "exhibit index",
    "exhibits",
    "other events",
    "regulation fd disclosure",
    "sec 873",
    "former name or former address",
    "title of each class",
    "trading symbol",
    "name of each exchange",
    "written communications pursuant",
    "soliciting material pursuant",
    "pre-commencement communications",
    "state or other jurisdiction",
    "address of principal executive",
)
_EX99_BOILERPLATE_LINES = frozenset(
    {
        "exhibit 99.1",
        "ex-99.1",
        "ex 99.1",
        "for immediate release",
        "press release",
        "news release",
        "earnings release",
    }
)
_SEC_TITLE_MAX_LEN = 130


def _is_generic_title(title: str | None) -> bool:
    from earnings_watch.model.documents import is_generic_ir_title

    cleaned = re.sub(r"\s+", " ", (title or "").strip()).lower().rstrip(".:!- ")
    return is_generic_ir_title(title) or cleaned in _GENERIC_TITLES


def _clean_md_line(line: str) -> str:
    text = line.strip()
    if (
        not text
        or text.startswith("<!--")
        or text.startswith("|")
        or set(text) <= {"-", "=", "*", "_"}
    ):
        return ""
    text = re.sub(r"^#{1,6}\s+", "", text)
    text = re.sub(r"^[*_]{1,3}(.+?)[*_]{1,3}$", r"\1", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _is_sec_boilerplate_line(text: str, *, is_ex99: bool = False) -> bool:
    low = text.lower().strip(" .:-")
    if len(low) < 10:
        return True
    if not any(ch.isalpha() for ch in low):
        return True
    if text.startswith(("☐", "☑", "☒", "[ ]", "[x]", "[X]")):
        return True
    if is_ex99:
        if low in _EX99_BOILERPLATE_LINES or re.match(r"^ex(?:hibit)?[\s-]*99\.?\d*$", low):
            return True
    else:
        if _SEC_8K_ITEM_LINE_RE.match(low):
            return True
        if any(low.startswith(prefix) for prefix in _SEC_BOILERPLATE_PREFIXES):
            return True
    return False


def _extract_first_headline(markdown: str, *, is_ex99: bool = False) -> str | None:
    for raw_line in markdown.splitlines():
        cleaned = _clean_md_line(raw_line)
        if not cleaned:
            continue
        if _is_sec_boilerplate_line(cleaned, is_ex99=is_ex99):
            continue
        return cleaned
    return None


def _truncate_title(text: str, max_len: int = _SEC_TITLE_MAX_LEN) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 3].rstrip(" ,;:-") + "..."


def _enrich_sec_title(form_type: str, title: str, extracted: ExtractedDocument) -> str:
    """Enrich generic SEC 8-K (Item 8.01 / 7.01) and 8-K EX-99.1 titles from extracted markdown."""
    upper_form = form_type.strip().upper()
    if upper_form in {"8-K", "8-K/A"} and (
        title.endswith("Other Events")
        or title.endswith("Regulation FD Disclosure")
        or title.strip().upper() in {"8-K", "8-K/A"}
    ):
        # Prefer lines from the substantive item:8.01 / item:7.01 section when present.
        headline: str | None = None
        for sec in extracted.sections:
            if sec.locator in {"item:8.01", "item:7.01"} or sec.locator.startswith(
                ("item:8.01-", "item:7.01-")
            ):
                headline = _extract_first_headline(sec.markdown, is_ex99=False)
                if headline:
                    break
        if not headline:
            headline = _extract_first_headline(extracted.markdown, is_ex99=False)
        if headline:
            return _truncate_title(f"{title}: {headline}")
        return title

    if upper_form == "8-K EX-99.1" and title.strip().upper().startswith("8-K"):
        headline = _extract_first_headline(extracted.markdown, is_ex99=True)
        if headline:
            suffix = " (8-K EX-99.1)"
            max_head = _SEC_TITLE_MAX_LEN - len(suffix)
            trimmed = _truncate_title(headline, max_len=max_head)
            return f"{trimmed}{suffix}"
        return title

    return title


def _read_six_k(
    extracted: ExtractedDocument, title: str, *, fy_end_month: int, period_scheme: str
) -> tuple[str, SixK]:
    """Return the filing's own heading when the index only says "6-K", plus its report type."""
    found = read_six_k(extracted.markdown, fy_end_month=fy_end_month, period_scheme=period_scheme)
    use_heading = bool(found.title) and is_generic_title(title)
    return (_truncate_title(found.title) if use_heading else title), found


@dataclass(frozen=True)
class SyncConfig:
    backfill_years: int = 3
    global_cap_bytes: int = DEFAULT_GLOBAL_CAP_BYTES
    per_issuer_cap_bytes: int = DEFAULT_PER_ISSUER_CAP_BYTES
    per_issuer_max_docs: int = DEFAULT_PER_ISSUER_MAX_DOCS
    sec_user_agent: str | None = None
    download_timeout: float = 60.0
    max_download_bytes: int = MAX_EXTRACT_BYTES
    parakeet_ssh_config: str | None = None
    max_transcriptions_per_sync: int = 5
    enable_webcast_asr: bool = False
    webcast_guestbook_email: str | None = None
    company_facts_ttl_seconds: float = 86400.0
    # Companies nobody follows change slowly and must never hold up the followed ones.
    peer_refresh_seconds: float = 43200.0
    peer_budget_seconds: float = 900.0
    peer_retry_seconds: float = 3600.0
    # The newest report also states the year before, which is all a comparison needs.
    peer_backfill_years: int = 2
    peer_max_statement_reports: int = 1


@dataclass
class SyncResult:
    companies_synced: int = 0
    documents_ingested: int = 0
    documents_skipped_existing: int = 0
    documents_skipped_quota: int = 0
    documents_skipped_resting: int = 0
    transcriptions_queued: int = 0
    transcriptions_completed: int = 0
    facts_updated: int = 0
    # Seconds per company: finding documents, and everything else.
    seconds: dict[str, dict[str, float]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def _make_document_id(source_key: str, adapter: str, external_id: str) -> str:
    raw = f"{source_key}|{adapter}|{external_id}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


_WEBCAST_LINK = "webcast-bookmark"
_REPORT_LINK = "report-link"


class _QuotaRollback(Exception):
    """Sentinel raised inside `store.transaction()` to roll back eviction/writes on quota rejection."""


def _can_evict_routine_reports(
    form_family: FormFamily,
    title: str,
    period_end: str | None,
    filing_date: str,
    ref_date: date,
) -> bool:
    """Return True if this filing is periodic (or a protected Pillar 3 report) and may evict routine reports."""
    if form_family != FormFamily.CURRENT_REPORT:
        return True
    protected, _when = current_report_priority(title, period_end, filing_date, ref_date)
    return protected


def _early_quota_allows(
    store: FilingsStore,
    *,
    additional_bytes: int,
    source_key: str,
    global_cap_bytes: int,
    per_issuer_cap_bytes: int,
    per_issuer_max_docs: int,
    cas_bytes: int,
    can_evict: bool,
    existing_doc: DocumentRecord | None,
    ref_date: date,
    exclude_document_ids: Collection[str] = (),
) -> bool:
    """Pre-download / pre-persist byte check that allows replacements fitting after victim eviction."""
    global_usage = store.storage_usage()["total_bytes"]
    effective_global = max(global_usage, cas_bytes)
    if effective_global + additional_bytes > global_cap_bytes:
        return False

    issuer_usage = store.storage_usage(source_key)["total_bytes"]
    if existing_doc is not None:
        # In-place upgrade replaces the existing row's tracked source_bytes (and possibly its artifact).
        adjusted_issuer = max(0, issuer_usage - existing_doc.source_bytes)
        return adjusted_issuer + additional_bytes <= per_issuer_cap_bytes

    if can_evict and store.count_documents_for_issuer(source_key) >= per_issuer_max_docs:
        freed = store.oldest_evictable_current_report_bytes(
            source_key, today=ref_date, exclude_document_ids=exclude_document_ids
        )
        adjusted_issuer = max(0, issuer_usage - freed)
        return adjusted_issuer + additional_bytes <= per_issuer_cap_bytes

    return issuer_usage + additional_bytes <= per_issuer_cap_bytes


def _admit_and_persist_document(
    *,
    store: FilingsStore,
    cas: ContentAddressedStore,
    doc_record: DocumentRecord,
    sections: Sequence[ExtractedSection],
    artifacts: Sequence[tuple[str, ArtifactKind | str, str, str, str, int]],
    cfg: SyncConfig,
    global_cap_bytes: int,
    ref_date: date,
    cas_blobs: Sequence[bytes] = (),
    warnings: Sequence[str] = (),
    base_form_type: str | None = None,
    check_url_dedup: bool = True,
    check_sha256_dedup: bool = True,
    supersede_webcast_stub: bool = False,
    check_official_transcript: bool = False,
    allow_link_upgrade: bool = False,
) -> str:
    """Atomically recheck dedup/supersession, evict at most one routine victim if needed,
    persist artifacts/document/sections, and enforce final global + per-issuer quotas.

    Returns `"ingested"` or `"existing"`. Raises `_QuotaRollback` (rolling back all writes
    and any eviction) if capacity or byte quotas are exceeded.
    """
    source_key = doc_record.source_key
    with store.transaction():
        if check_official_transcript and store.has_official_transcript(
            source_key=source_key,
            period_end=doc_record.period_end,
            filing_date=doc_record.filing_date,
        ):
            return "existing"

        existing_doc = store.get_document_by_external_id(
            source_key, doc_record.adapter, doc_record.external_id
        )
        if existing_doc is not None:
            is_allowed_link_upgrade = (
                allow_link_upgrade
                and existing_doc.converter_id == _REPORT_LINK
                and doc_record.converter_id not in (_REPORT_LINK, _WEBCAST_LINK)
            )
            if not is_allowed_link_upgrade:
                return "existing"
        else:
            if check_url_dedup and store.has_document_by_url(source_key, doc_record.source_url):
                return "existing"
            if check_sha256_dedup and store.has_document_by_sha256(
                source_key, doc_record.source_sha256
            ):
                return "existing"

        supersedes_id = doc_record.supersedes_document_id
        if supersedes_id is None:
            if doc_record.is_amendment and base_form_type:
                supersedes_id = store.find_superseded_document_id(
                    source_key=source_key,
                    base_form_type=base_form_type,
                    period_end=doc_record.period_end,
                    before_filing_date=doc_record.filing_date,
                )
            elif doc_record.form_family == FormFamily.TRANSCRIPT and doc_record.form_type not in {
                ASR_FORM_TYPE,
                "prepared_remarks",
            }:
                supersedes_id = store.find_asr_transcript_to_supersede(
                    source_key=source_key,
                    period_end=doc_record.period_end,
                    filing_date=doc_record.filing_date,
                )

        stub_id: str | None = None
        if supersede_webcast_stub:
            stub_id = store.find_webcast_stub_by_url(
                source_key, doc_record.source_url, exclude_document_id=doc_record.document_id
            )

        global_tracked_before = store.storage_usage()["total_bytes"]
        if (
            existing_doc is None
            and store.count_documents_for_issuer(source_key) >= cfg.per_issuer_max_docs
        ):
            can_evict = _can_evict_routine_reports(
                doc_record.form_family,
                doc_record.title,
                doc_record.period_end,
                doc_record.filing_date,
                ref_date,
            )
            if not can_evict:
                raise _QuotaRollback(f"Per-issuer document cap reached for {source_key}")
            exclude_ids: set[str] = set()
            if supersedes_id:
                exclude_ids.add(supersedes_id)
            if stub_id:
                exclude_ids.add(stub_id)
            evicted = store.evict_oldest_current_reports(
                source_key,
                limit=1,
                today=ref_date,
                exclude_document_ids=exclude_ids,
            )
            if (
                evicted == 0
                or store.count_documents_for_issuer(source_key) >= cfg.per_issuer_max_docs
            ):
                raise _QuotaRollback(f"No eligible routine victim to evict for {source_key}")
        global_tracked_after_evict = store.storage_usage()["total_bytes"]
        evicted_tracked_bytes = max(0, global_tracked_before - global_tracked_after_evict)

        final_doc = (
            doc_record.model_copy(update={"supersedes_document_id": supersedes_id})
            if supersedes_id != doc_record.supersedes_document_id
            else doc_record
        )
        for src_sha, art_kind, conv_id, conv_ver, art_sha, byte_size in artifacts:
            store.put_artifact(
                source_sha256=src_sha,
                kind=art_kind,
                converter_id=conv_id,
                converter_version=conv_ver,
                artifact_sha256=art_sha,
                byte_size=byte_size,
            )
        store.upsert_document(final_doc)
        store.replace_sections(final_doc.document_id, sections)
        if warnings:
            store.set_document_warnings(final_doc.document_id, warnings)
        if stub_id is not None:
            store.mark_superseded(stub_id, final_doc.document_id)

        issuer_used_after = store.storage_usage(source_key)["total_bytes"]
        global_tracked_after = store.storage_usage()["total_bytes"]
        pending_cas_bytes = 0
        seen_blob_shas: set[str] = set()
        for blob in cas_blobs:
            blob_sha = hashlib.sha256(blob).hexdigest()
            if blob_sha not in seen_blob_shas and not cas.has(blob_sha):
                seen_blob_shas.add(blob_sha)
                pending_cas_bytes += len(blob)
        cas_bytes_after = cas.total_bytes() + pending_cas_bytes
        # Evicted DB rows do not reclaim CAS bytes on disk; never credit them globally.
        effective_global = max(global_tracked_after + evicted_tracked_bytes, cas_bytes_after)
        if effective_global > global_cap_bytes:
            raise _QuotaRollback(
                f"Global storage cap exceeded: {effective_global} > {global_cap_bytes}"
            )
        if issuer_used_after > cfg.per_issuer_cap_bytes:
            raise _QuotaRollback(
                f"Per-issuer storage cap exceeded for {source_key}: "
                f"{issuer_used_after} > {cfg.per_issuer_cap_bytes}"
            )
        # Write CAS blobs only after admission & quota checks pass, before SQLite commits.
        for blob in cas_blobs:
            cas.put_bytes(blob)
    return "ingested"


def _store_link(
    store: FilingsStore,
    cas: ContentAddressedStore,
    cand: FilingCandidate,
    kind: str,
    words: str,
    *,
    cfg: SyncConfig,
    global_cap_bytes: int,
    ref_date: date,
) -> str:
    """Store where a document is instead of the document, under transactional admission."""
    doc_id = _make_document_id(cand.source_key, str(cand.adapter), cand.external_id)
    md_text = f"## {cand.title}\n\n{words}: [{cand.source_url}]({cand.source_url})\n"
    md_bytes = md_text.encode("utf-8")
    existing_doc = store.get_document_by_external_id(
        cand.source_key, cand.adapter, cand.external_id
    )
    if existing_doc is not None:
        return "existing"
    can_evict = _can_evict_routine_reports(
        cand.form_family, cand.title, cand.period_end, cand.filing_date, ref_date
    )
    if not _early_quota_allows(
        store,
        additional_bytes=len(md_bytes),
        source_key=cand.source_key,
        global_cap_bytes=global_cap_bytes,
        per_issuer_cap_bytes=cfg.per_issuer_cap_bytes,
        per_issuer_max_docs=cfg.per_issuer_max_docs,
        cas_bytes=cas.total_bytes(),
        can_evict=can_evict,
        existing_doc=existing_doc,
        ref_date=ref_date,
    ):
        raise _QuotaRollback(f"Storage quota exceeded for link {cand.external_id}")
    md_sha256 = hashlib.sha256(md_bytes).hexdigest()
    link_sha256 = hashlib.sha256(cand.source_url.encode("utf-8")).hexdigest()
    doc_record = DocumentRecord(
        document_id=doc_id,
        source_key=cand.source_key,
        adapter=cand.adapter,
        external_id=cand.external_id,
        form_type=cand.form_type,
        form_family=cand.form_family,
        title=cand.title,
        filing_date=cand.filing_date,
        period_end=cand.period_end,
        language=cand.language,
        source_url=cand.source_url,
        source_sha256=link_sha256,
        source_mime="text/html",
        source_bytes=len(md_bytes),
        refetchable=False,
        is_amendment=cand.is_amendment,
        converter_id=kind,
        converter_version="1.0.0",
        markdown_sha256=md_sha256,
        page_count=None,
    )
    return _admit_and_persist_document(
        store=store,
        cas=cas,
        doc_record=doc_record,
        sections=[
            ExtractedSection(
                locator="section:webcast" if kind == _WEBCAST_LINK else "section:document",
                title=cand.title,
                ordinal=0,
                markdown=md_text,
                ocr_used=False,
            )
        ],
        artifacts=[
            (
                link_sha256,
                ArtifactKind.MARKDOWN,
                kind,
                "1.0.0",
                md_sha256,
                len(md_bytes),
            )
        ],
        cfg=cfg,
        global_cap_bytes=global_cap_bytes,
        ref_date=ref_date,
        cas_blobs=(md_bytes,),
        base_form_type=cand.base_form_type,
    )


def _rest_key(cand: FilingCandidate) -> str:
    return f"document_rest:{cand.source_key}:{cand.adapter}:{cand.external_id}"


def _is_resting(store: FilingsStore, cand: FilingCandidate) -> bool:
    """Whether the file at this address was fetched lately for nothing."""
    try:
        rest = json.loads(store.get_meta(_rest_key(cand)) or "{}")
    except ValueError:
        return False
    return rest.get("url") == cand.source_url and float(rest.get("until") or 0) > time.time()


def _let_rest(store: FilingsStore, cand: FilingCandidate, *, days: float, reason: str) -> None:
    """Fetching the same unusable file in every pass costs minutes and the issuer's patience."""
    rest = {
        "url": cand.source_url,
        "until": time.time() + days * 86400,
        "reason": reason[:200],
    }
    store.set_meta(_rest_key(cand), json.dumps(rest))


def _rest_days(exc: Exception) -> float:
    """A file of a kind we cannot read stays that way; a reader that stopped may do better."""
    if isinstance(exc, httpx.HTTPStatusError):
        return {415: 7.0, 503: 0.5}.get(exc.response.status_code, 0.0)
    return 7.0 if isinstance(exc, ValueError) else 0.0


def _filename_from_url(url: str) -> str:
    parsed = urlparse(url)
    name = Path(parsed.path).name
    return name or "document"


def _sanitize_path_component(value: str, *, fallback: str) -> str:
    stripped = (value or "").strip()
    if not stripped or stripped in {".", ".."}:
        return fallback
    cleaned = _SAFE_COMPONENT_RE.sub("_", stripped).strip("_")
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    return cleaned


def _sanitize_media_download_error(media_url: str, exc: Exception) -> TranscriptionError:
    """Return a sanitized TranscriptionError preserving only host, HTTP status, and error class."""
    host = (urlparse(media_url).hostname or "<unknown>").lower()
    if isinstance(exc, httpx.HTTPStatusError):
        return TranscriptionError(
            f"Webcast media HTTP {exc.response.status_code} from {host} ({type(exc).__name__})"
        )
    return TranscriptionError(f"Webcast media download failed from {host} ({type(exc).__name__})")


async def _download_bytes(
    url: str,
    *,
    sec_user_agent: str | None,
    transport: httpx.AsyncBaseTransport | None,
    timeout: float,
    max_bytes: int = MAX_EXTRACT_BYTES,
    allowed_hosts: Collection[str] | None = None,
    resolver: HostResolver | None = None,
    max_redirects: int = MAX_DOWNLOAD_REDIRECTS,
    _ssl_context: ssl.SSLContext | None = None,
) -> tuple[bytes, str]:
    current_url = url
    client_kwargs: dict[str, object] = {
        "transport": transport,
        "timeout": timeout,
        "follow_redirects": False,
    }
    if _ssl_context is not None and transport is None:
        client_kwargs["verify"] = _ssl_context
    async with httpx.AsyncClient(**client_kwargs) as client:  # type: ignore[arg-type]
        for hop in range(max_redirects + 1):
            validated_url = validate_public_https_url(
                current_url,
                allowed_hosts=allowed_hosts,
                resolver=resolver,
            )
            host = (urlparse(validated_url).hostname or "").lower().rstrip(".")
            headers: dict[str, str] = {}
            if sec_user_agent and (host == "sec.gov" or host.endswith(".sec.gov")):
                headers["User-Agent"] = sec_user_agent

            try:
                async with client.stream("GET", validated_url, headers=headers) as resp:
                    if resp.status_code in _REDIRECT_STATUSES and "location" in resp.headers:
                        if hop >= max_redirects:
                            raise ValueError(f"Exceeded max redirects ({max_redirects}) for {url}")
                        current_url = urljoin(validated_url, resp.headers["location"])
                        continue

                    resp.raise_for_status()

                    content_length = resp.headers.get("content-length")
                    if content_length is not None:
                        try:
                            declared_size = int(content_length.strip())
                        except ValueError:
                            declared_size = -1
                        if declared_size > max_bytes:
                            raise ValueError(
                                f"Download Content-Length {declared_size} exceeds max_bytes ({max_bytes})"
                            )

                    buf = bytearray()
                    async for chunk in resp.aiter_bytes():
                        if len(buf) + len(chunk) > max_bytes:
                            raise ValueError(f"Download body exceeded max_bytes ({max_bytes})")
                        buf.extend(chunk)

                    content_type = (
                        resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    )
                    return bytes(buf), content_type
            except httpx.ConnectError as exc:
                if _ssl_context is None and transport is None and is_missing_issuer_ssl_error(exc):
                    parsed_hop = urlparse(validated_url)
                    aia_ctx = await build_aia_ssl_context(
                        host,
                        port=parsed_hop.port or 443,
                        timeout=min(timeout, 15.0),
                        resolver=resolver,
                    )
                    if aia_ctx is not None:
                        return await _download_bytes(
                            validated_url,
                            sec_user_agent=sec_user_agent,
                            transport=None,
                            timeout=timeout,
                            max_bytes=max_bytes,
                            allowed_hosts=allowed_hosts,
                            resolver=resolver,
                            max_redirects=max_redirects - hop,
                            _ssl_context=aia_ctx,
                        )
                raise

    raise ValueError(f"Exceeded max redirects ({max_redirects}) for {url}")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(256 * 1024):
            h.update(chunk)
    return h.hexdigest()


async def _drain_audio_transcriptions(
    *,
    store: FilingsStore,
    cas: ContentAddressedStore,
    cfg: SyncConfig,
    result: SyncResult,
    download_transport: httpx.AsyncBaseTransport | None,
    url_resolver: HostResolver | None,
    transcriber: Callable[[bytes, str], Awaitable[tuple[bytes, ExtractedDocument]]] | None,
    followed: Collection[str],
    today: date | None = None,
) -> None:
    ref_date = today or date.today()

    def _is_transcribable(url: str) -> bool:
        return is_direct_audio_url(url) or (
            cfg.enable_webcast_asr and is_resolvable_webcast_url(url)
        )

    store.retire_non_direct_audio_jobs(_is_transcribable)
    ssh_cfg = (
        cfg.parakeet_ssh_config or os.environ.get("FILINGS_PARAKEET_WORKER_SSH_CONFIG", "").strip()
    )
    if transcriber is None and not ssh_cfg:
        return

    attempted = 0
    leased = 0
    seen_job_ids: set[int] = set()
    max_leases = max(cfg.max_transcriptions_per_sync * 20, 50)
    while attempted < cfg.max_transcriptions_per_sync and leased < max_leases:
        job = store.lease_job("filings-worker-asr", lease_seconds=1800, exclude_ids=seen_job_ids)
        if job is None:
            break
        if job["kind"] != "audio_transcribe":
            # Re-queue non-ASR jobs for their dedicated handler without burning attempts
            store.conn.execute(
                "UPDATE jobs SET status='pending', attempts=MAX(0, attempts-1), lease_owner=NULL, lease_expires_at=NULL WHERE id=?",
                (job["id"],),
            )
            break
        seen_job_ids.add(int(job["id"]))
        leased += 1
        payload = job["payload"]
        source_key = str(payload["source_key"])
        if source_key not in followed:
            # Removed rather than closed: a closed job would hold back a new one after a re-follow.
            store.conn.execute("DELETE FROM jobs WHERE id = ?", (job["id"],))
            continue
        external_id = str(payload["external_id"])
        source_url = str(payload["source_url"])
        title = str(payload.get("title") or "Earnings Call Transcript")
        filing_date = str(payload.get("filing_date") or "undated")
        period_end = payload.get("period_end")
        try:
            if store.has_official_transcript(
                source_key=source_key, period_end=period_end, filing_date=filing_date
            ):
                store.complete_job(job["id"], note="skipped: official transcript already exists")
                continue

            if is_direct_audio_url(source_url):
                attempted += 1
                try:
                    raw_bytes, fetched_mime = await _download_bytes(
                        source_url,
                        sec_user_agent=cfg.sec_user_agent,
                        transport=download_transport,
                        timeout=max(cfg.download_timeout, 180.0),
                        max_bytes=cfg.max_download_bytes,
                        allowed_hosts=None,
                        resolver=url_resolver,
                    )
                except Exception as exc:
                    raise _sanitize_media_download_error(source_url, exc) from exc
                audio_sha256 = hashlib.sha256(raw_bytes).hexdigest()
                source_bytes = len(raw_bytes)
                if transcriber is not None:
                    asr_json_bytes, extracted = await transcriber(
                        raw_bytes, _filename_from_url(source_url)
                    )
                else:
                    scratch_root = Path(os.environ.get("TMPDIR", "/scratch"))
                    scratch_dir = (
                        scratch_root if scratch_root.exists() else Path(tempfile.gettempdir())
                    )
                    with tempfile.TemporaryDirectory(
                        prefix="filings-asr-", dir=scratch_dir
                    ) as tmpdir:
                        tdir = Path(tmpdir)
                        raw_path = tdir / "input.media"
                        wav_path = tdir / "audio.wav"
                        out_json = tdir / "segments.json"
                        raw_path.write_bytes(raw_bytes)
                        await normalize_audio_to_wav(raw_path, wav_path)
                        prov = await run_remote_parakeet(
                            wav_path, out_json, command=ssh_parakeet_command(ssh_cfg)
                        )
                        asr_json_bytes = out_json.read_bytes()
                        segments = parse_parakeet_segments(asr_json_bytes)
                        extracted = segments_to_extracted_document(
                            segments,
                            converter_version=f"{prov.engine_version}+{prov.model_sha256[:12]}",
                        )
            else:
                try:
                    resolved = await resolve_webcast_audio(
                        source_url,
                        transport=download_transport,
                        resolver=url_resolver,
                        guestbook_email=cfg.webcast_guestbook_email,
                    )
                except (
                    WebcastNotReadyError,
                    WebcastCaptchaRequiredError,
                    WebcastAccessDeniedError,
                ) as exc:
                    store.complete_job(job["id"], note=f"{type(exc).__name__}: {exc}")
                    continue
                attempted += 1
                if resolved.title and _is_generic_title(title):
                    title = resolved.title
                fetched_mime = "application/vnd.apple.mpegurl" if resolved.is_hls else "audio/wav"
                if transcriber is not None:
                    media_ref = resolved.media_url.encode("utf-8")
                    audio_sha256 = hashlib.sha256(media_ref).hexdigest()
                    source_bytes = len(media_ref)
                    asr_json_bytes, extracted = await transcriber(
                        media_ref, _filename_from_url(resolved.media_url)
                    )
                else:
                    scratch_root = Path(os.environ.get("TMPDIR", "/scratch"))
                    scratch_dir = (
                        scratch_root if scratch_root.exists() else Path(tempfile.gettempdir())
                    )
                    with tempfile.TemporaryDirectory(
                        prefix="filings-asr-", dir=scratch_dir
                    ) as tmpdir:
                        tdir = Path(tmpdir)
                        wav_path = tdir / "audio.wav"
                        out_json = tdir / "segments.json"
                        if resolved.is_hls:
                            await normalize_stream_to_wav(
                                resolved.media_url,
                                wav_path,
                                transport=download_transport,
                                resolver=url_resolver,
                            )
                            audio_sha256 = _sha256_file(wav_path)
                            source_bytes = wav_path.stat().st_size
                        else:
                            try:
                                raw_bytes, resolved_mime = await _download_bytes(
                                    resolved.media_url,
                                    sec_user_agent=cfg.sec_user_agent,
                                    transport=download_transport,
                                    timeout=max(cfg.download_timeout, 180.0),
                                    max_bytes=cfg.max_download_bytes,
                                    allowed_hosts=None,
                                    resolver=url_resolver,
                                )
                            except Exception as exc:
                                raise _sanitize_media_download_error(
                                    resolved.media_url, exc
                                ) from exc
                            if resolved_mime:
                                fetched_mime = resolved_mime
                            raw_path = tdir / "input.media"
                            raw_path.write_bytes(raw_bytes)
                            await normalize_audio_to_wav(raw_path, wav_path)
                            audio_sha256 = hashlib.sha256(raw_bytes).hexdigest()
                            source_bytes = len(raw_bytes)
                        prov = await run_remote_parakeet(
                            wav_path, out_json, command=ssh_parakeet_command(ssh_cfg)
                        )
                        asr_json_bytes = out_json.read_bytes()
                        segments = parse_parakeet_segments(asr_json_bytes)
                        extracted = segments_to_extracted_document(
                            segments,
                            converter_version=f"{prov.engine_version}+{prov.model_sha256[:12]}",
                        )

            md_bytes = extracted.markdown.encode("utf-8")
            existing_asr = store.get_document_by_external_id(
                source_key, SourceAdapter.EARNINGS_WATCH, external_id
            )
            if not _early_quota_allows(
                store,
                additional_bytes=len(asr_json_bytes) + len(md_bytes),
                source_key=source_key,
                global_cap_bytes=cfg.global_cap_bytes,
                per_issuer_cap_bytes=cfg.per_issuer_cap_bytes,
                per_issuer_max_docs=cfg.per_issuer_max_docs,
                cas_bytes=cas.total_bytes(),
                can_evict=True,
                existing_doc=existing_asr,
                ref_date=ref_date,
            ):
                store.fail_job(job["id"], "quota_exceeded")
                result.documents_skipped_quota += 1
                continue

            # Discard raw audio; hash raw ASR JSON + Markdown and write to CAS on admission.
            asr_sha256 = hashlib.sha256(asr_json_bytes).hexdigest()
            md_sha256 = hashlib.sha256(md_bytes).hexdigest()
            doc_id = _make_document_id(source_key, str(SourceAdapter.EARNINGS_WATCH), external_id)
            doc_record = DocumentRecord(
                document_id=doc_id,
                source_key=source_key,
                adapter=SourceAdapter.EARNINGS_WATCH,
                external_id=external_id,
                form_type=ASR_FORM_TYPE,
                form_family=FormFamily.TRANSCRIPT,
                title=title,
                filing_date=filing_date,
                period_end=period_end,
                language="en",
                source_url=source_url,
                source_sha256=audio_sha256,
                source_mime=fetched_mime or "audio/mpeg",
                source_bytes=source_bytes,
                refetchable=False,
                is_amendment=False,
                supersedes_document_id=None,
                converter_id=extracted.converter_id,
                converter_version=extracted.converter_version,
                markdown_sha256=md_sha256,
                page_count=None,
            )
            try:
                outcome = _admit_and_persist_document(
                    store=store,
                    cas=cas,
                    doc_record=doc_record,
                    sections=extracted.sections,
                    artifacts=[
                        (
                            audio_sha256,
                            ArtifactKind.ASR_JSON,
                            extracted.converter_id,
                            extracted.converter_version,
                            asr_sha256,
                            len(asr_json_bytes),
                        ),
                        (
                            audio_sha256,
                            ArtifactKind.MARKDOWN,
                            extracted.converter_id,
                            extracted.converter_version,
                            md_sha256,
                            len(md_bytes),
                        ),
                    ],
                    cfg=cfg,
                    global_cap_bytes=cfg.global_cap_bytes,
                    ref_date=ref_date,
                    cas_blobs=(asr_json_bytes, md_bytes),
                    check_url_dedup=False,
                    check_sha256_dedup=False,
                    supersede_webcast_stub=True,
                    check_official_transcript=True,
                )
            except _QuotaRollback as exc:
                store.fail_job(job["id"], str(exc))
                result.documents_skipped_quota += 1
                continue
            if outcome == "existing":
                store.complete_job(job["id"], note="skipped: official transcript already exists")
                continue
            store.complete_job(job["id"])
            result.transcriptions_completed += 1
            result.documents_ingested += 1
        except TranscriptionBusyError:
            # Worker busy (exit 75): re-queue without burning an attempt and stop draining
            store.conn.execute(
                "UPDATE jobs SET status='pending', attempts=MAX(0, attempts-1), lease_owner=NULL, lease_expires_at=NULL WHERE id=?",
                (job["id"],),
            )
            store.conn.commit()
            break
        except UnsupportedHlsStreamError as exc:
            store.complete_job(job["id"], note=f"UnsupportedHlsStreamError: {exc}")
            continue
        except Exception as exc:
            store.fail_job(job["id"], str(exc))
            result.errors.append(f"transcribe {external_id}: {exc}")


def _refresh_bank_snapshot(
    store: FilingsStore, cas: ContentAddressedStore, source_key: str, result: SyncResult
) -> None:
    try:
        refresh_bank_snapshot(store, cas, source_key)
    except Exception as exc:
        result.errors.append(f"{source_key}/bank_snapshot: {exc}")


_WEBCAST_FORM_TYPES = frozenset({"webcast_replay", "earnings_call_audio_replay"})
_PEER_SYNCED_META = "peer_synced:"


def _peers_due(
    store: FilingsStore, peers: Sequence[CompanyTarget], cfg: SyncConfig
) -> list[CompanyTarget]:
    """Peers whose last pass is old enough, longest waiting first."""
    now = time.time()
    waiting: list[tuple[float, str, CompanyTarget]] = []
    for peer in peers:
        try:
            last = float(store.get_meta(_PEER_SYNCED_META + peer.source_key) or 0.0)
        except ValueError:
            last = 0.0
        if not 0 <= now - last < cfg.peer_refresh_seconds:
            waiting.append((last, peer.source_key, peer))
    return [peer for _last, _key, peer in sorted(waiting, key=lambda item: item[:2])]


async def sync_once(
    *,
    store: FilingsStore,
    cas: ContentAddressedStore,
    targets_client: LibraryTargetsClient,
    extractor_client: ExtractorClient,
    config: SyncConfig | None = None,
    sec_adapter: SecEdgarAdapter | None = None,
    hkex_adapter: HkexnewsAdapter | None = None,
    esef_adapter: EsefXbrlAdapter | None = None,
    asx_adapter: AsxAdapter | None = None,
    earnings_watch_adapter: EarningsWatchAdapter | None = None,
    download_transport: httpx.AsyncBaseTransport | None = None,
    url_resolver: HostResolver | None = None,
    transcriber: Callable[[bytes, str], Awaitable[tuple[bytes, ExtractedDocument]]] | None = None,
    today: date | None = None,
) -> SyncResult:
    """Run one bounded sync pass across all companies returned by `targets_client`."""
    cfg = config or SyncConfig()
    result = SyncResult()

    payload = await targets_client.fetch_targets()

    ew = earnings_watch_adapter or EarningsWatchAdapter(resolver=url_resolver)
    sec = sec_adapter
    if sec is None and cfg.sec_user_agent:
        sec = SecEdgarAdapter(
            user_agent=cfg.sec_user_agent,
            backfill_years=cfg.backfill_years,
            transport=download_transport,
            resolver=url_resolver,
            store=store,
        )
    hkex = hkex_adapter or HkexnewsAdapter(
        backfill_years=cfg.backfill_years,
        transport=download_transport,
        resolver=url_resolver,
    )
    esef = esef_adapter or EsefXbrlAdapter(
        store=store,
        backfill_years=cfg.backfill_years,
        transport=download_transport,
        resolver=url_resolver,
    )
    asx = asx_adapter or AsxAdapter(
        backfill_years=cfg.backfill_years,
        transport=download_transport,
        resolver=url_resolver,
    )

    sec_ua = sec.user_agent if sec is not None else cfg.sec_user_agent

    followed = [company for company in payload.companies if company.followed]
    peers = _peers_due(store, [c for c in payload.companies if not c.followed], cfg)
    peers_started: float | None = None
    # Lines written by an earlier version would be recomputed on every visit until their turn comes.
    for key in stale_bank_snapshots(store, store.company_keys()):
        _refresh_bank_snapshot(store, cas, key, result)

    for company in [*followed, *peers]:
        if not company.followed:
            if peers_started is None:
                peers_started = time.monotonic()
            elif time.monotonic() - peers_started >= cfg.peer_budget_seconds:
                break
            # Written first, so a company that breaks the pass waits its turn like the others.
            store.set_meta(_PEER_SYNCED_META + company.source_key, str(time.time()))
        # Peers fill at most half of the store, so that they never take the last room from a
        # followed company.
        global_cap = cfg.global_cap_bytes if company.followed else cfg.global_cap_bytes // 2
        store.upsert_company(company)
        result.companies_synced += 1

        started = time.monotonic()
        spent = result.seconds.setdefault(company.source_key, {})
        candidates: list[FilingCandidate] = []
        # Priority order: Earnings Watch hub (verified_documents + ir_assets),
        # then official regulatory registries (SEC, HKEX, ESEF, ASX).
        adapter_list: list[tuple[str, object]] = [("earnings_watch", ew)]
        if sec is not None:
            adapter_list.append(("sec_edgar", sec))
        adapter_list.append(("hkexnews", hkex))
        # Companies on US annual and quarterly forms do not file with the ESEF index.
        asks_esef = not (company.sec_cik and store.files_us_reports(company.source_key))
        if asks_esef:
            adapter_list.append(("esef_xbrl", esef))
        adapter_list.append(("asx", asx))

        for adapter_name, adapter in adapter_list:
            asked = time.monotonic()
            try:
                discovered = await adapter.discover(company, today=today)  # type: ignore[attr-defined]
                candidates.extend(discovered)
            except Exception as exc:
                result.errors.append(f"{company.source_key}/{adapter_name}: {exc}")
            spent[adapter_name] = round(time.monotonic() - asked, 1)

        # Deduplicate against existing DB entries and canonical URLs within this batch first.
        ref_date = today or date.today()
        if not company.followed:
            oldest = (ref_date - timedelta(days=366 * cfg.peer_backfill_years)).isoformat()
            candidates = [
                c
                for c in candidates
                if (c.period_end or c.filing_date) >= oldest
                and c.form_type not in _WEBCAST_FORM_TYPES
                and not is_direct_audio_url(c.source_url)
            ]
        max_allowed_date = (ref_date + timedelta(days=2)).isoformat()
        pending_candidates: list[FilingCandidate] = []
        upgrade_keys: set[tuple[str, SourceAdapter, str]] = set()
        seen_batch_urls: set[str] = set()
        for cand in candidates:
            existing = store.get_document_by_external_id(
                cand.source_key, cand.adapter, cand.external_id
            )
            if (
                existing is not None
                and existing.converter_id == _REPORT_LINK
                and company.followed
                and not _is_resting(store, cand)
            ):
                # Someone follows the company by now: the report takes the place of its link.
                upgrade_keys.add((cand.source_key, cand.adapter, cand.external_id))
                pending_candidates.append(cand)
                continue
            if existing is not None:
                if cand.adapter == SourceAdapter.EARNINGS_WATCH:
                    eff_fdate = cand.filing_date
                    if (
                        eff_fdate
                        and eff_fdate != "undated"
                        and len(eff_fdate) == 10
                        and eff_fdate[4:5] == "-"
                        and eff_fdate > max_allowed_date
                    ):
                        eff_fdate = "undated"
                    new_title = (
                        existing.title
                        if _is_generic_title(cand.title) and not _is_generic_title(existing.title)
                        else cand.title
                    )
                    if existing.form_type == ASR_FORM_TYPE or (
                        existing.converter_id == "webcast-bookmark"
                        and cand.form_type == "earnings_call_audio_replay"
                    ):
                        new_form_type = existing.form_type
                        new_form_family = existing.form_family
                    else:
                        new_form_type = cand.form_type
                        new_form_family = cand.form_family
                    store.update_document_metadata(
                        existing.document_id,
                        title=new_title,
                        filing_date=eff_fdate,
                        period_end=cand.period_end,
                        form_family=new_form_family,
                        form_type=new_form_type,
                        sync_webcast_section=(existing.converter_id == "webcast-bookmark"),
                    )
                elif cand.adapter == SourceAdapter.SEC_EDGAR:
                    if (
                        existing.title.strip().upper() == existing.form_type.strip().upper()
                        and cand.title.strip()
                        and cand.title.strip().upper() != existing.form_type.strip().upper()
                    ):
                        store.update_document_metadata(existing.document_id, title=cand.title)
                result.documents_skipped_existing += 1
                continue
            canon_url = canonicalize_source_url(cand.source_url)
            if (canon_url and canon_url in seen_batch_urls) or store.has_document_by_url(
                cand.source_key, cand.source_url
            ):
                result.documents_skipped_existing += 1
                continue
            if canon_url:
                seen_batch_urls.add(canon_url)
            if _is_resting(store, cand):
                result.documents_skipped_resting += 1
                continue
            pending_candidates.append(cand)

        # Apply per_issuer_max_docs budget prioritizing non-CURRENT_REPORT filings first
        # and newest-first within each tier so routine 6-K/8-K spam never starves annual,
        # quarterly, or results filings.
        sanitized_pending: list[FilingCandidate] = []
        for cand in pending_candidates:
            if (
                cand.filing_date
                and cand.filing_date != "undated"
                and len(cand.filing_date) == 10
                and cand.filing_date[4:5] == "-"
                and cand.filing_date > max_allowed_date
            ):
                cand = replace(cand, filing_date="undated")
            sanitized_pending.append(cand)
        pending_candidates = sanitized_pending

        # Periodic prudential reports can be filed as current reports. Rank recent
        # ones alongside dated statements so an old backlog cannot starve them.
        def priority(c: FilingCandidate) -> tuple[bool, str, str]:
            if c.form_family == FormFamily.CURRENT_REPORT:
                periodic, when = current_report_priority(
                    c.title, c.period_end, c.filing_date, ref_date
                )
            else:
                periodic, when = True, "" if c.filing_date == "undated" else c.filing_date
            return periodic, when, c.external_id

        # Zero-delta upgrades (e.g. unfollowed ESEF report-link -> full report) are
        # selected independently of free doc slots and never require eviction.
        upgrade_candidates: list[FilingCandidate] = []
        periodic_new: list[FilingCandidate] = []
        routine_new: list[FilingCandidate] = []
        for cand in pending_candidates:
            if (cand.source_key, cand.adapter, cand.external_id) in upgrade_keys:
                upgrade_candidates.append(cand)
            elif priority(cand)[0]:
                periodic_new.append(cand)
            else:
                routine_new.append(cand)

        existing_count = store.count_documents_for_issuer(company.source_key)
        free_slots = max(0, cfg.per_issuer_max_docs - existing_count)
        eligible_victims = store.count_evictable_current_reports(company.source_key, today=ref_date)
        periodic_budget = min(cfg.per_issuer_max_docs, free_slots + eligible_victims)

        periodic_new.sort(key=priority, reverse=True)
        selected_periodic = periodic_new[:periodic_budget]
        remaining_free_slots = max(0, free_slots - len(selected_periodic))

        routine_new.sort(key=priority, reverse=True)
        selected_routine = routine_new[:remaining_free_slots]

        result.documents_skipped_quota += (len(periodic_new) - len(selected_periodic)) + (
            len(routine_new) - len(selected_routine)
        )
        selected_candidates = upgrade_candidates + selected_periodic + selected_routine

        # Process the selected batch oldest-first (and base forms before amendments)
        # so amendment `supersedes_document_id` links still resolve cleanly.
        selected_candidates.sort(key=lambda c: (c.is_amendment, c.filing_date, c.external_id))
        sec_docs_ingested_for_company = 0

        for cand in selected_candidates:
            existing_doc = store.get_document_by_external_id(
                cand.source_key, cand.adapter, cand.external_id
            )
            can_evict = _can_evict_routine_reports(
                cand.form_family, cand.title, cand.period_end, cand.filing_date, ref_date
            )
            exclude_victim_ids: set[str] = set()
            if cand.is_amendment and cand.base_form_type:
                base_id = store.find_superseded_document_id(
                    source_key=company.source_key,
                    base_form_type=cand.base_form_type,
                    period_end=cand.period_end,
                    before_filing_date=cand.filing_date,
                )
                if base_id is not None:
                    exclude_victim_ids.add(base_id)

            if (
                existing_doc is None
                and not is_direct_audio_url(cand.source_url)
                and store.count_documents_for_issuer(company.source_key) >= cfg.per_issuer_max_docs
            ):
                if (
                    not can_evict
                    or store.count_evictable_current_reports(
                        company.source_key,
                        today=ref_date,
                        exclude_document_ids=exclude_victim_ids,
                    )
                    == 0
                ):
                    result.documents_skipped_quota += 1
                    continue

            if is_direct_audio_url(cand.source_url):
                if store.has_official_transcript(
                    source_key=company.source_key,
                    period_end=cand.period_end,
                    filing_date=cand.filing_date,
                ):
                    result.documents_skipped_existing += 1
                    continue
                if store.has_recent_audio_job(company.source_key, cand.external_id):
                    result.documents_skipped_existing += 1
                    continue
                queued_id = store.enqueue_job_if_absent(
                    "audio_transcribe",
                    {
                        "source_key": cand.source_key,
                        "external_id": cand.external_id,
                        "source_url": cand.source_url,
                        "title": cand.title,
                        "filing_date": cand.filing_date,
                        "period_end": cand.period_end,
                    },
                )
                if queued_id is not None:
                    result.transcriptions_queued += 1
                continue

            if cand.form_type in _WEBCAST_FORM_TYPES:
                replay = replace(
                    cand,
                    form_type="webcast_replay",
                    form_family=FormFamily.WEBCAST,
                    is_amendment=False,
                )
                try:
                    outcome = _store_link(
                        store,
                        cas,
                        replay,
                        _WEBCAST_LINK,
                        "Official webcast replay",
                        cfg=cfg,
                        global_cap_bytes=global_cap,
                        ref_date=ref_date,
                    )
                except _QuotaRollback:
                    result.documents_skipped_quota += 1
                    continue
                if outcome == "ingested":
                    result.documents_ingested += 1
                else:
                    result.documents_skipped_existing += 1
                continue

            if cand.adapter == SourceAdapter.ESEF_XBRL and not company.followed:
                # The figures come in small files of their own. The report itself is often over
                # 100 MB, and nobody reads it here unless someone follows the company.
                try:
                    outcome = _store_link(
                        store,
                        cas,
                        cand,
                        _REPORT_LINK,
                        "Annual report at the ESEF index",
                        cfg=cfg,
                        global_cap_bytes=global_cap,
                        ref_date=ref_date,
                    )
                except _QuotaRollback:
                    result.documents_skipped_quota += 1
                    continue
                if outcome == "ingested":
                    result.documents_ingested += 1
                else:
                    result.documents_skipped_existing += 1
                continue

            try:
                raw_bytes, fetched_mime = await _download_bytes(
                    cand.source_url,
                    sec_user_agent=sec_ua,
                    transport=download_transport,
                    timeout=cfg.download_timeout,
                    max_bytes=cfg.max_download_bytes,
                    allowed_hosts=_ADAPTER_ALLOWED_HOSTS.get(cand.adapter),
                    resolver=url_resolver,
                )
            except (httpx.HTTPStatusError, httpx.ConnectError) as exc:
                download_ir_asset = getattr(targets_client, "download_ir_asset", None)
                should_fallback = isinstance(exc, httpx.ConnectError) or (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.status_code in {403, 429}
                )
                if (
                    should_fallback
                    and cand.adapter == SourceAdapter.EARNINGS_WATCH
                    and cand.ir_asset_id
                    and callable(download_ir_asset)
                ):
                    try:
                        raw_bytes, fetched_mime = await targets_client.download_ir_asset(
                            cand.ir_asset_id,
                            max_bytes=cfg.max_download_bytes,
                            timeout=cfg.download_timeout,
                        )
                    except Exception as fallback_exc:
                        result.errors.append(
                            f"download {cand.source_url}: {exc}; "
                            f"ir_asset fallback {cand.ir_asset_id}: {fallback_exc}"
                        )
                        continue
                else:
                    result.errors.append(f"download {cand.source_url}: {exc}")
                    continue
            except Exception as exc:
                result.errors.append(f"download {cand.source_url}: {exc}")
                continue

            # ASX displayAnnouncement.do serves an HTML terms gate containing a hidden `pdfURL`.
            if (
                cand.adapter == SourceAdapter.ASX
                and cand.source_mime == "application/pdf"
                and not raw_bytes.lstrip().startswith(b"%PDF")
            ):
                from filings_library.adapters.asx import (
                    is_asx_terms_gate_html,
                    resolve_asx_pdf_url,
                )

                html_text = raw_bytes.decode("utf-8", errors="replace")
                resolved_pdf = resolve_asx_pdf_url(html_text, resolver=url_resolver)
                if resolved_pdf:
                    try:
                        raw_bytes, fetched_mime = await _download_bytes(
                            resolved_pdf,
                            sec_user_agent=sec_ua,
                            transport=download_transport,
                            timeout=cfg.download_timeout,
                            max_bytes=cfg.max_download_bytes,
                            allowed_hosts=_ADAPTER_ALLOWED_HOSTS.get(cand.adapter),
                            resolver=url_resolver,
                        )
                    except Exception as exc:
                        result.errors.append(f"download resolved ASX pdf {resolved_pdf}: {exc}")
                        continue
                if not raw_bytes.lstrip().startswith(b"%PDF") and is_asx_terms_gate_html(
                    raw_bytes.decode("utf-8", errors="replace")
                ):
                    result.errors.append(
                        f"skipped ASX terms-gate HTML ({fetched_mime}) for {cand.source_url}"
                    )
                    continue

            raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            if existing_doc is None and store.has_document_by_sha256(
                company.source_key, raw_sha256
            ):
                _let_rest(store, cand, days=7.0, reason="same content as a stored document")
                result.documents_skipped_existing += 1
                continue

            if not _early_quota_allows(
                store,
                additional_bytes=len(raw_bytes),
                source_key=company.source_key,
                global_cap_bytes=global_cap,
                per_issuer_cap_bytes=cfg.per_issuer_cap_bytes,
                per_issuer_max_docs=cfg.per_issuer_max_docs,
                cas_bytes=cas.total_bytes(),
                can_evict=can_evict,
                existing_doc=existing_doc,
                ref_date=ref_date,
                exclude_document_ids=exclude_victim_ids,
            ):
                result.documents_skipped_quota += 1
                continue

            mime_type = (
                fetched_mime
                if fetched_mime not in _GENERIC_MIME_TYPES
                else (cand.source_mime or fetched_mime or "application/octet-stream")
            )
            filename = _filename_from_url(cand.source_url)

            try:
                extracted = await extractor_client.extract(
                    raw_bytes, mime_type=mime_type, filename=filename
                )
            except Exception as exc:
                result.errors.append(f"extract {cand.external_id}: {exc}")
                if days := _rest_days(exc):
                    _let_rest(store, cand, days=days, reason=str(exc))
                continue

            doc_title = cand.title
            if cand.adapter == SourceAdapter.SEC_EDGAR:
                doc_title = _enrich_sec_title(cand.form_type, doc_title, extracted)
                if cand.form_type.upper().startswith("6-K"):
                    doc_title, six_k = _read_six_k(
                        extracted,
                        doc_title,
                        fy_end_month=company.fy_end_month,
                        period_scheme=company.period_scheme,
                    )
                    if six_k.form_family and cand.form_family == FormFamily.CURRENT_REPORT:
                        cand = replace(
                            cand,
                            form_family=FormFamily(six_k.form_family),
                            period_end=six_k.period_end or six_k.fiscal_period or cand.period_end,
                        )

            can_evict = _can_evict_routine_reports(
                cand.form_family, doc_title, cand.period_end, cand.filing_date, ref_date
            )
            md_bytes = extracted.markdown.encode("utf-8")
            if not _early_quota_allows(
                store,
                additional_bytes=len(raw_bytes) + len(md_bytes),
                source_key=company.source_key,
                global_cap_bytes=global_cap,
                per_issuer_cap_bytes=cfg.per_issuer_cap_bytes,
                per_issuer_max_docs=cfg.per_issuer_max_docs,
                cas_bytes=cas.total_bytes(),
                can_evict=can_evict,
                existing_doc=existing_doc,
                ref_date=ref_date,
                exclude_document_ids=exclude_victim_ids,
            ):
                result.documents_skipped_quota += 1
                continue

            source_sha256 = raw_sha256
            md_sha256 = hashlib.sha256(md_bytes).hexdigest()

            doc_id = _make_document_id(cand.source_key, str(cand.adapter), cand.external_id)
            doc_record = DocumentRecord(
                document_id=doc_id,
                source_key=cand.source_key,
                adapter=cand.adapter,
                external_id=cand.external_id,
                form_type=cand.form_type,
                form_family=cand.form_family,
                title=doc_title,
                filing_date=cand.filing_date,
                period_end=cand.period_end,
                language=cand.language,
                source_url=cand.source_url,
                source_sha256=source_sha256,
                source_mime=mime_type,
                source_bytes=len(raw_bytes),
                refetchable=cand.refetchable,
                is_amendment=cand.is_amendment,
                supersedes_document_id=None,
                converter_id=extracted.converter_id,
                converter_version=extracted.converter_version,
                markdown_sha256=md_sha256,
                page_count=extracted.page_count,
            )
            try:
                outcome = _admit_and_persist_document(
                    store=store,
                    cas=cas,
                    doc_record=doc_record,
                    sections=extracted.sections,
                    artifacts=[
                        (
                            source_sha256,
                            ArtifactKind.MARKDOWN,
                            extracted.converter_id,
                            extracted.converter_version,
                            md_sha256,
                            len(md_bytes),
                        )
                    ],
                    cfg=cfg,
                    global_cap_bytes=global_cap,
                    ref_date=ref_date,
                    cas_blobs=(raw_bytes, md_bytes),
                    warnings=extracted.warnings,
                    base_form_type=cand.base_form_type,
                    allow_link_upgrade=company.followed,
                )
            except _QuotaRollback:
                result.documents_skipped_quota += 1
                continue
            except Exception as exc:
                result.errors.append(f"persist {cand.external_id}: {exc}")
                continue
            if outcome == "existing":
                result.documents_skipped_existing += 1
                continue
            # Deterministic capital returns extraction (dividends & buybacks)
            try:
                from filings_library.capital_returns import (
                    extract_and_store_capital_returns,
                    is_us_domestic_issuer,
                )

                extract_and_store_capital_returns(
                    store,
                    doc_record.model_dump(),
                    extracted.markdown,
                    is_us_issuer=is_us_domestic_issuer(company, form_type=doc_record.form_type),
                )
            except Exception as exc:
                result.errors.append(f"{company.source_key}/capital_returns: {exc}")
            # Tier 2 deterministic databook extraction (openpyxl with merged-header forward-fill)
            if (
                cand.form_family in (FormFamily.DATABOOK, FormFamily.FINANCIAL_STATEMENTS)
                and "spreadsheetml" in (doc_record.source_mime or "").lower()
            ):
                try:
                    from filings_library.databook_sync import store_databook_observations

                    store_databook_observations(
                        store, company, document_id=doc_id, xlsx_bytes=raw_bytes
                    )
                except Exception as exc:
                    result.errors.append(f"{company.source_key}/databook_extract: {exc}")
            result.documents_ingested += 1
            if cand.adapter == SourceAdapter.SEC_EDGAR:
                sec_docs_ingested_for_company += 1

        # Fetch SEC XBRL companyfacts if company has a CIK and SEC adapter is active.
        if sec is not None and company.sec_cik is not None:
            periodic_docs = _list_sec_periodic_accessions(store, company.source_key)
            should_fetch_facts = True
            if sec_docs_ingested_for_company == 0 and cfg.company_facts_ttl_seconds > 0:
                existing_facts = store.get_company_facts(company.source_key)
                if existing_facts is not None and cas.has(str(existing_facts["facts_sha256"])):
                    fetched_raw = str(existing_facts.get("fetched_at") or "").strip()
                    if fetched_raw:
                        try:
                            from datetime import UTC, datetime

                            fetched_dt = datetime.fromisoformat(fetched_raw.replace("Z", "+00:00"))
                            if fetched_dt.tzinfo is None:
                                fetched_dt = fetched_dt.replace(tzinfo=UTC)
                            age_s = (datetime.now(tz=UTC) - fetched_dt).total_seconds()
                            if 0 <= age_s < cfg.company_facts_ttl_seconds:
                                should_fetch_facts = False
                        except ValueError:
                            pass
                    if not should_fetch_facts and periodic_docs:
                        try:
                            cached_facts = json.loads(
                                cas.get_bytes(str(existing_facts["facts_sha256"])).decode("utf-8")
                            )
                            cached_accns = companyfacts_financial_accessions(cached_facts)
                            for accn, _form, _fdate, _pend in periodic_docs:
                                if accn in cached_accns:
                                    continue
                                cache_key = _xbrl_xml_cache_key(company.sec_cik, accn)
                                if (
                                    store.get_artifact(
                                        source_sha256=cache_key,
                                        kind=ArtifactKind.FACTS_JSON,
                                        converter_id=_XBRL_XML_CONVERTER_ID,
                                        converter_version=_XBRL_XML_CONVERTER_VERSION,
                                    )
                                    is None
                                ):
                                    should_fetch_facts = True
                                    break
                        except Exception:
                            should_fetch_facts = True
            if should_fetch_facts:
                try:
                    facts_json = await sec.fetch_company_facts(company.sec_cik)
                    if periodic_docs:
                        covered_accns = companyfacts_financial_accessions(facts_json)
                        supplements: list[dict[str, object]] = []
                        for accn, form_type, filing_date, period_end in periodic_docs:
                            if accn in covered_accns:
                                continue
                            cache_key = _xbrl_xml_cache_key(company.sec_cik, accn)
                            cached_art = store.get_artifact(
                                source_sha256=cache_key,
                                kind=ArtifactKind.FACTS_JSON,
                                converter_id=_XBRL_XML_CONVERTER_ID,
                                converter_version=_XBRL_XML_CONVERTER_VERSION,
                            )
                            supp: dict[str, object] | None = None
                            if cached_art is not None and cas.has(
                                str(cached_art["artifact_sha256"])
                            ):
                                try:
                                    loaded = json.loads(
                                        cas.get_bytes(str(cached_art["artifact_sha256"])).decode(
                                            "utf-8"
                                        )
                                    )
                                    if isinstance(loaded, dict):
                                        supp = loaded
                                except Exception:
                                    supp = None
                            if supp is None:
                                xml_bytes = await sec.fetch_xbrl_instance_xml(
                                    company.sec_cik, accn, max_bytes=MAX_XBRL_XML_BYTES
                                )
                                if xml_bytes is None:
                                    supp = {
                                        "accn": accn,
                                        "form": form_type,
                                        "filed": filing_date,
                                        "skipped_reason": "missing_xml",
                                        "facts": {},
                                    }
                                else:
                                    supp = parse_sec_xbrl_instance_xml(
                                        xml_bytes,
                                        accn=accn,
                                        form=form_type,
                                        filed=filing_date,
                                        expected_cik=company.sec_cik,
                                        period_end=period_end,
                                    )
                                supp_bytes = json.dumps(supp, sort_keys=True).encode("utf-8")
                                supp_sha = cas.put_bytes(supp_bytes)
                                store.put_artifact(
                                    source_sha256=cache_key,
                                    kind=ArtifactKind.FACTS_JSON,
                                    converter_id=_XBRL_XML_CONVERTER_ID,
                                    converter_version=_XBRL_XML_CONVERTER_VERSION,
                                    artifact_sha256=supp_sha,
                                    byte_size=len(supp_bytes),
                                )
                            if isinstance(supp.get("facts"), dict) and supp["facts"]:
                                supplements.append(supp)
                        if supplements:
                            facts_json = merge_company_facts_supplements(facts_json, supplements)

                    facts_bytes = json.dumps(facts_json, sort_keys=True).encode("utf-8")
                    facts_quota = store.check_quota(
                        len(facts_bytes),
                        source_key=company.source_key,
                        global_cap_bytes=global_cap,
                        per_issuer_cap_bytes=cfg.per_issuer_cap_bytes,
                        cas_bytes=cas.total_bytes(),
                    )
                    if facts_quota.allowed:
                        from filings_library.xbrl import extract_sec_observations

                        accn_rows = store.conn.execute(
                            """
                            SELECT document_id, external_id
                            FROM documents
                            WHERE source_key = ?
                              AND form_family IN ('annual_report', 'quarterly_report', 'interim_report', 'financial_statements')
                            ORDER BY CASE WHEN filing_date = 'undated' THEN '' ELSE filing_date END DESC
                            """,
                            (company.source_key,),
                        ).fetchall()
                        doc_id_by_accn: dict[str, str] = {}
                        for ar in accn_rows:
                            ext = str(ar["external_id"] or "")
                            did = str(ar["document_id"])
                            doc_id_by_accn.setdefault(ext, did)
                            if ":" in ext:
                                doc_id_by_accn.setdefault(ext.split(":", 1)[0], did)
                        sec_obs = extract_sec_observations(
                            facts_json,
                            source_key=company.source_key,
                            fy_end_month=company.fy_end_month,
                            period_scheme=company.period_scheme,
                            doc_id_by_accn=doc_id_by_accn,
                        )
                        facts_sha256 = cas.put_bytes(facts_bytes)
                        with store.transaction():
                            store.put_artifact(
                                source_sha256=facts_sha256,
                                kind=ArtifactKind.FACTS_JSON,
                                converter_id="sec-companyfacts",
                                converter_version="1.0.0",
                                artifact_sha256=facts_sha256,
                                byte_size=len(facts_bytes),
                            )
                            store.upsert_company_facts(
                                company.source_key, company.sec_cik, facts_sha256
                            )
                            store.upsert_financial_observations(sec_obs)
                        result.facts_updated += 1
                    else:
                        result.documents_skipped_quota += 1
                except Exception as exc:
                    result.errors.append(f"{company.source_key}/companyfacts: {exc}")

            # Sync SEC As-Reported linkbase statement trees for newest unparsed 10-K/10-Q/20-F docs.
            if cfg.sec_user_agent:
                try:
                    from filings_library.sec_statements import sync_sec_statement_trees_for_company

                    await sync_sec_statement_trees_for_company(
                        company,
                        store,
                        cas,
                        user_agent=cfg.sec_user_agent,
                        transport=download_transport,
                        resolver=url_resolver,
                        max_filings=6,
                    )
                except Exception as exc:
                    result.errors.append(f"{company.source_key}/sec_statements: {exc}")
                try:
                    from filings_library.segment_sync import sync_segments_for_company

                    await sync_segments_for_company(
                        company,
                        store,
                        cas,
                        user_agent=cfg.sec_user_agent,
                        transport=download_transport,
                        resolver=url_resolver,
                    )
                except Exception as exc:
                    result.errors.append(f"{company.source_key}/segments: {exc}")

        # Fetch ESEF OIM xBRL-JSON numeric facts for EU/UK LEI issuers (rate-limited, cached per fxo_id).
        if asks_esef and company.lei:
            try:
                from filings_library.esef_facts import sync_esef_json_for_company

                esef_written = await sync_esef_json_for_company(
                    company,
                    store,
                    cas,
                    transport=download_transport,
                    resolver=url_resolver,
                    max_filings=4 if company.followed else cfg.peer_backfill_years,
                )
                if esef_written > 0:
                    result.facts_updated += 1
            except Exception as exc:
                result.errors.append(f"{company.source_key}/esef_json: {exc}")

            try:
                from filings_library.esef_statements import sync_esef_statement_trees_for_company

                await sync_esef_statement_trees_for_company(
                    company,
                    store,
                    cas,
                    transport=download_transport,
                    resolver=url_resolver,
                    max_filings=4 if company.followed else cfg.peer_max_statement_reports,
                )
            except Exception as exc:
                result.errors.append(f"{company.source_key}/esef_statements: {exc}")

        # Deterministic databook Balance Sheet tree (newest edition)
        try:
            from filings_library.databook_statements import (
                sync_databook_statement_trees_for_company,
            )

            sync_databook_statement_trees_for_company(company, store, cas)
        except Exception as exc:
            result.errors.append(f"{company.source_key}/databook_statements: {exc}")

        # Deterministic PDF primary statement trees for non-SEC issuers without XBRL trees
        if not company.sec_cik:
            try:
                from filings_library.pdf_statements import sync_pdf_statement_trees_for_company

                sync_pdf_statement_trees_for_company(company, store, cas, max_filings=6)
            except Exception as exc:
                result.errors.append(f"{company.source_key}/pdf_statements: {exc}")

        # Pre-render WebP page images + CropBox-normalized bbox indices for PDF statement pages
        try:
            from filings_library.pdf_proof import sync_pdf_proof_artifacts_for_company

            sync_pdf_proof_artifacts_for_company(company, store, cas)
        except Exception as exc:
            result.errors.append(f"{company.source_key}/pdf_proof: {exc}")

        # Read titles, types and periods of 6-K filings from their text
        try:
            from filings_library.six_k import sync_six_k_metadata_for_company

            sync_six_k_metadata_for_company(company, store)
        except Exception as exc:
            result.errors.append(f"{company.source_key}/six_k: {exc}")

        # Rebuild dividends and buybacks after a rule change
        try:
            from filings_library.capital_returns import sync_capital_returns_for_company

            sync_capital_returns_for_company(company, store)
        except Exception as exc:
            result.errors.append(f"{company.source_key}/capital_returns: {exc}")

        # Rebuild spreadsheet observations after an extractor upgrade or once XBRL is available
        try:
            from filings_library.databook_sync import sync_databook_observations_for_company

            sync_databook_observations_for_company(company, store, cas)
        except Exception as exc:
            result.errors.append(f"{company.source_key}/databook_observations: {exc}")

        # Deterministic HTML pipe-table statements (424B4/S-1/F-1/6-K) when XBRL trees are absent
        try:
            from filings_library.html_statements import sync_html_statement_trees_for_company
            from filings_library.pdf_statements import has_any_xbrl_statement_tree

            if not has_any_xbrl_statement_tree(store, cas, company.source_key):
                sync_html_statement_trees_for_company(company, store, cas, max_filings=6)
        except Exception as exc:
            result.errors.append(f"{company.source_key}/html_statements: {exc}")

        # Confirm workbook figures with the issuer's own results releases
        try:
            from filings_library.release_receipts import sync_release_receipts_for_company

            sync_release_receipts_for_company(company.source_key, store)
        except Exception as exc:
            result.errors.append(f"{company.source_key}/release_receipts: {exc}")

        # Quarters of foreign issuers, who tag only their annual reports
        try:
            from filings_library.interim_tables import sync_interim_tables_for_company

            sync_interim_tables_for_company(company, store)
        except Exception as exc:
            result.errors.append(f"{company.source_key}/interim_tables: {exc}")

        # Project tier-2 PDF/HTML statement trees into canonical financial_observations
        try:
            from filings_library.tree_projection import sync_projected_observations_for_company

            sync_projected_observations_for_company(company, store, cas)
        except Exception as exc:
            result.errors.append(f"{company.source_key}/tree_projection: {exc}")
        _refresh_bank_snapshot(store, cas, company.source_key, result)
        if not company.followed and any(
            e.startswith(f"{company.source_key}/") for e in result.errors
        ):
            # Something did not answer: ask again soon instead of after the full interval.
            store.set_meta(
                _PEER_SYNCED_META + company.source_key,
                str(time.time() - cfg.peer_refresh_seconds + cfg.peer_retry_seconds),
            )
        spent["total"] = round(time.monotonic() - started, 1)

    if cfg.enable_webcast_asr:
        _enqueue_resolvable_webcasts(
            store=store, cfg=cfg, result=result, followed={c.source_key for c in followed}
        )

    await _drain_audio_transcriptions(
        store=store,
        cas=cas,
        cfg=cfg,
        result=result,
        download_transport=download_transport,
        url_resolver=url_resolver,
        transcriber=transcriber,
        followed={c.source_key for c in followed},
        today=today,
    )

    return result


def _enqueue_resolvable_webcasts(
    *,
    store: FilingsStore,
    cfg: SyncConfig,
    result: SyncResult,
    followed: Collection[str],
) -> None:
    """Enqueue ASR jobs for resolvable webcast bookmarks lacking an official or ASR transcript."""
    if cfg.max_transcriptions_per_sync <= 0:
        return
    rows = store.conn.execute(
        """
        SELECT source_key, external_id, title, filing_date, period_end, source_url
        FROM documents
        WHERE form_type = 'webcast_replay'
          AND source_url IS NOT NULL
        ORDER BY CASE WHEN filing_date = 'undated' THEN '' ELSE filing_date END DESC,
                 document_id DESC
        """
    ).fetchall()
    enqueued = 0
    for row in rows:
        if enqueued >= cfg.max_transcriptions_per_sync:
            break
        source_url = str(row["source_url"] or "").strip()
        if not is_resolvable_webcast_url(source_url):
            continue
        source_key = str(row["source_key"])
        if source_key not in followed:
            continue
        asr_external_id = f"{row['external_id']}:asr"
        if (
            store.get_document_by_external_id(
                source_key, str(SourceAdapter.EARNINGS_WATCH), asr_external_id
            )
            is not None
        ):
            continue
        filing_date = str(row["filing_date"] or "undated")
        period_end = row["period_end"]
        if store.has_official_transcript(
            source_key=source_key, period_end=period_end, filing_date=filing_date
        ):
            continue
        if store.has_recent_audio_job(source_key, asr_external_id):
            continue
        queued_id = store.enqueue_job_if_absent(
            "audio_transcribe",
            {
                "source_key": source_key,
                "external_id": asr_external_id,
                "source_url": source_url,
                "title": str(row["title"] or "Earnings Call Transcript"),
                "filing_date": filing_date,
                "period_end": period_end,
            },
        )
        if queued_id is not None:
            result.transcriptions_queued += 1
            enqueued += 1


def export_markdown(
    store: FilingsStore,
    cas: ContentAddressedStore,
    out_dir: Path | str,
    *,
    allowed_source_keys: Collection[str] | None = None,
) -> list[Path]:
    """One-way disposable Markdown projection from CAS/SQLite to `out_dir`.

    Never reads back into SQLite. Rejects symlinks and path traversal.
    """
    target_root = Path(out_dir)
    if target_root.is_symlink():
        raise SymlinkRejectedError(f"Export output directory must not be a symlink: {target_root}")
    target_root.mkdir(parents=True, exist_ok=True)
    if target_root.is_symlink():
        raise SymlinkRejectedError(f"Export output directory must not be a symlink: {target_root}")
    resolved_root = target_root.resolve()

    if allowed_source_keys is None:
        rows = store.conn.execute("SELECT source_key FROM companies ORDER BY source_key").fetchall()
        keys = [str(r["source_key"]) for r in rows]
    else:
        keys = sorted(set(allowed_source_keys))

    docs = store.list_all_documents(keys)
    written: list[Path] = []

    for doc in docs:
        if doc.markdown_sha256 and cas.has(doc.markdown_sha256):
            md_text = cas.get_bytes(doc.markdown_sha256).decode("utf-8", errors="replace")
        else:
            sections = store.get_sections(doc.document_id)
            md_text = "\n\n".join(s.markdown for s in sections) + "\n"

        safe_key = _sanitize_path_component(doc.source_key, fallback="issuer")
        safe_date = _sanitize_path_component(doc.filing_date, fallback="undated")
        safe_family = _sanitize_path_component(str(doc.form_family.value), fallback="other")
        safe_doc_id = _sanitize_path_component(doc.document_id, fallback="doc")

        issuer_dir = target_root / safe_key
        if issuer_dir.is_symlink():
            raise SymlinkRejectedError(
                f"Export issuer directory must not be a symlink: {issuer_dir}"
            )
        issuer_dir.mkdir(parents=True, exist_ok=True)
        if issuer_dir.is_symlink():
            raise SymlinkRejectedError(
                f"Export issuer directory must not be a symlink: {issuer_dir}"
            )
        if not issuer_dir.resolve().is_relative_to(resolved_root):
            raise ValueError(f"Export issuer directory escapes out_dir: {issuer_dir}")

        out_path = issuer_dir / f"{safe_date}_{safe_family}_{safe_doc_id}.md"
        if out_path.is_symlink():
            raise SymlinkRejectedError(f"Export target file must not be a symlink: {out_path}")
        if not out_path.resolve().is_relative_to(resolved_root):
            raise ValueError(f"Export target file escapes out_dir: {out_path}")

        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=issuer_dir,
                prefix=".export_",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(md_text)
                tmp_file.flush()
            if out_path.is_symlink():
                raise SymlinkRejectedError(f"Export target file must not be a symlink: {out_path}")
            os.replace(tmp_path, out_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

        written.append(out_path)

    return written
