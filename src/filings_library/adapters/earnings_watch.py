"""Earnings Watch verified-document fast-path adapter (`refetchable=False`)."""

from __future__ import annotations

import re
from datetime import date, timedelta
from urllib.parse import urlparse

from earnings_watch.model.documents import (
    DocumentCategory,
    is_generic_ir_title,
    is_sec_periodic_ir_mirror,
    normalize_document_category,
    normalize_ir_title,
)

from filings_library.adapters import FilingCandidate
from filings_library.models import CompanyTarget, FormFamily, SourceAdapter
from filings_library.url_safety import (
    HostResolver,
    UnsafeUrlError,
    validate_public_https_url,
)

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DIRECT_AUDIO_EXTENSIONS = (".mp3", ".m4a", ".wav", ".ogg", ".opus")
_WEBCAST_ONLY_HOSTS = frozenset(
    {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "vimeo.com", "player.vimeo.com"}
)


def is_direct_audio_url(url: str) -> bool:
    """Return True only for direct downloadable audio files (never YouTube/Vimeo/HLS)."""
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    if host in _WEBCAST_ONLY_HOSTS or host.endswith(".youtube.com") or host.endswith(".vimeo.com"):
        return False
    path = parsed.path.lower()
    if path.endswith(".m3u8"):
        return False
    return path.endswith(DIRECT_AUDIO_EXTENSIONS)


def classify_webcast_vendor(url: str) -> str:
    """Classify a webcast/replay URL into a normalized vendor family for coverage reporting."""
    raw = (url or "").strip()
    if not raw:
        return "other"
    if is_direct_audio_url(raw):
        return "direct_audio"
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower().rstrip(".")
    path = (parsed.path or "").lower()
    if host in {"youtube.com", "youtu.be"} or host.endswith(".youtube.com"):
        return "youtube"
    if host == "vimeo.com" or host.endswith(".vimeo.com"):
        return "vimeo"
    if host == "media-server.com" or host.endswith(".media-server.com"):
        return "media_server"
    if (
        host in {"q4inc.com", "q4cdn.com"}
        or host.endswith(".q4inc.com")
        or host.endswith(".q4cdn.com")
    ):
        return "q4inc"
    if host == "webcasts.com" or host.endswith(".webcasts.com"):
        return "webcasts_com"
    if host == "summitcast.com" or host.endswith(".summitcast.com"):
        return "summitcast"
    if host == "on24.com" or host.endswith(".on24.com"):
        return "on24"
    if "/event-details/" in path or "/events/" in path or "/investor" in path:
        return "official_event_page"
    return "other"


_CATEGORY_TO_FAMILY: dict[DocumentCategory, FormFamily] = {
    DocumentCategory.RESULTS_RELEASE: FormFamily.RESULTS_RELEASE,
    DocumentCategory.FINANCIAL_STATEMENTS: FormFamily.FINANCIAL_STATEMENTS,
    DocumentCategory.PRESENTATION: FormFamily.PRESENTATION,
    DocumentCategory.TRANSCRIPT: FormFamily.TRANSCRIPT,
    DocumentCategory.DATABOOK: FormFamily.DATABOOK,
    DocumentCategory.ANNUAL_REPORT: FormFamily.ANNUAL_REPORT,
    DocumentCategory.INTERIM_REPORT: FormFamily.INTERIM_REPORT,
    DocumentCategory.QUARTERLY_REPORT: FormFamily.QUARTERLY_REPORT,
    DocumentCategory.CURRENT_REPORT: FormFamily.CURRENT_REPORT,
    DocumentCategory.PROXY: FormFamily.PROXY,
    DocumentCategory.CIRCULAR: FormFamily.CIRCULAR,
    DocumentCategory.OFFERING: FormFamily.OFFERING,
    DocumentCategory.AUDIO_REPLAY: FormFamily.TRANSCRIPT,
    DocumentCategory.WEBCAST_PAGE: FormFamily.WEBCAST,
}


def _guess_mime(url: str) -> str:
    lower = url.split("?", 1)[0].lower()
    if lower.endswith(".pdf"):
        return "application/pdf"
    if lower.endswith(".pptx"):
        return "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    if lower.endswith(".xlsx"):
        return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    if lower.endswith((".htm", ".html")):
        return "text/html"
    if lower.endswith(".xhtml"):
        return "application/xhtml+xml"
    if lower.endswith(".mp3"):
        return "audio/mpeg"
    if lower.endswith(".m4a"):
        return "audio/mp4"
    if lower.endswith(".wav"):
        return "audio/wav"
    if lower.endswith(".ogg"):
        return "audio/ogg"
    if lower.endswith(".opus"):
        return "audio/opus"
    if lower.endswith(".mp4"):
        return "video/mp4"
    return ""


def _parse_raw_iso_date(raw: str | None) -> date | None:
    if not isinstance(raw, str):
        return None
    prefix = raw.strip()[:10]
    if not _ISO_DATE_RE.match(prefix):
        return None
    try:
        return date.fromisoformat(prefix)
    except ValueError:
        return None


def _parse_iso_date(raw: str | None, *, today: date | None = None) -> str:
    parsed = _parse_raw_iso_date(raw)
    if parsed is None:
        return "undated"
    if today is not None and parsed > today + timedelta(days=2):
        return "undated"
    return parsed.isoformat()


class EarningsWatchAdapter:
    """Ingests high-priority release-day `verified_documents` from `CompanyTarget`."""

    def __init__(self, *, resolver: HostResolver | None = None) -> None:
        self._resolver = resolver

    async def discover(
        self, company: CompanyTarget, *, today: date | None = None
    ) -> list[FilingCandidate]:
        ref_date = today or date.today()
        candidates: list[FilingCandidate] = []
        seen_urls: set[str] = set()
        ir_asset_id_by_url: dict[str, str] = {}
        for hint in company.ir_assets:
            raw_url = hint.url.strip()
            asset_id = hint.id.strip()
            if not raw_url or not asset_id:
                continue
            try:
                safe_url = validate_public_https_url(raw_url, resolver=self._resolver)
            except UnsafeUrlError:
                continue
            ir_asset_id_by_url.setdefault(safe_url, asset_id)

        hint_sources = [
            *((hint, True, False) for hint in company.verified_documents),
            *((hint, False, True) for hint in company.ir_assets),
        ]
        for hint, allow_first_seen_fallback, is_ir_asset in hint_sources:
            raw_url = hint.url.strip()
            if not raw_url:
                continue
            try:
                safe_url = validate_public_https_url(raw_url, resolver=self._resolver)
            except UnsafeUrlError:
                continue
            if safe_url in seen_urls:
                continue
            seen_urls.add(safe_url)
            ir_asset_id = (
                (hint.id.strip() or None) if is_ir_asset else ir_asset_id_by_url.get(safe_url)
            )
            category = normalize_document_category(hint.category or hint.role or "other")
            form_family = _CATEGORY_TO_FAMILY.get(category, FormFamily.RESULTS_RELEASE)
            fdate = (
                _parse_iso_date(hint.published_date, today=ref_date)
                if hint.published_date
                else "undated"
            )
            if fdate == "undated" and allow_first_seen_fallback:
                fdate = _parse_iso_date(hint.first_seen, today=ref_date)
            if category == DocumentCategory.AUDIO_REPLAY:
                if is_direct_audio_url(safe_url):
                    form_type = "earnings_call_audio_replay"
                    form_family = FormFamily.TRANSCRIPT
                else:
                    form_type = "webcast_replay"
                    form_family = FormFamily.WEBCAST
            elif category == DocumentCategory.WEBCAST_PAGE:
                form_type = "webcast_replay"
                form_family = FormFamily.WEBCAST
            else:
                form_type = hint.role or category.value or "results_release"

            if form_family == FormFamily.WEBCAST:
                raw_pub = _parse_raw_iso_date(hint.published_date)
                if raw_pub is not None and raw_pub > ref_date:
                    continue
                parsed_fdate = _parse_raw_iso_date(fdate)
                if parsed_fdate is not None and parsed_fdate > ref_date:
                    fdate = "undated"

            sec_mirror_cat = is_sec_periodic_ir_mirror(safe_url, hint.title or "")
            if sec_mirror_cat is not None:
                if company.sec_cik is not None:
                    continue
                if category == DocumentCategory.RESULTS_RELEASE:
                    category = normalize_document_category(sec_mirror_cat)
                    form_family = _CATEGORY_TO_FAMILY.get(category, form_family)
                    form_type = sec_mirror_cat

            normalized_title = normalize_ir_title(hint.title, url=safe_url, category=form_type)
            if not normalized_title or is_generic_ir_title(normalized_title):
                normalized_title = f"{company.name} {form_type}"

            candidates.append(
                FilingCandidate(
                    source_key=company.source_key,
                    adapter=SourceAdapter.EARNINGS_WATCH,
                    external_id=hint.id,
                    form_type=form_type,
                    form_family=form_family,
                    title=normalized_title,
                    filing_date=fdate,
                    period_end=hint.period,
                    source_url=safe_url,
                    source_mime=_guess_mime(safe_url),
                    language="en",
                    refetchable=False,
                    is_amendment=False,
                    ir_asset_id=ir_asset_id,
                )
            )
        return candidates
