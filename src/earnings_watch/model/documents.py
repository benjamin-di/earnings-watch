"""Unified document category taxonomy across official registries and issuer IR pages."""

from __future__ import annotations

import re
from enum import StrEnum
from urllib.parse import unquote, urlsplit


class DocumentCategory(StrEnum):
    """Unified category taxonomy across official registries and issuer IR pages."""

    ANNUAL_REPORT = "annual_report"
    INTERIM_REPORT = "interim_report"
    QUARTERLY_REPORT = "quarterly_report"
    RESULTS_RELEASE = "results_release"
    FINANCIAL_STATEMENTS = "financial_statements"
    PRESENTATION = "presentation"
    TRANSCRIPT = "transcript"
    DATABOOK = "databook"
    AUDIO_REPLAY = "audio_replay"
    WEBCAST_PAGE = "webcast_page"
    CURRENT_REPORT = "current_report"
    PROXY = "proxy"
    CIRCULAR = "circular"
    OFFERING = "offering"
    BOARD_MEETING = "board_meeting"
    AGM_NOTICE = "agm_notice"
    DIVIDEND_NOTICE = "dividend_notice"
    OTHER = "other"


_LEGACY_ROLE_MAP: dict[str, DocumentCategory] = {
    "release": DocumentCategory.RESULTS_RELEASE,
    "results_release": DocumentCategory.RESULTS_RELEASE,
    "earnings_release": DocumentCategory.RESULTS_RELEASE,
    "press_release": DocumentCategory.RESULTS_RELEASE,
    "statements": DocumentCategory.FINANCIAL_STATEMENTS,
    "financial_statements": DocumentCategory.FINANCIAL_STATEMENTS,
    "presentation": DocumentCategory.PRESENTATION,
    "slides": DocumentCategory.PRESENTATION,
    "deck": DocumentCategory.PRESENTATION,
    "transcript": DocumentCategory.TRANSCRIPT,
    "prepared_remarks": DocumentCategory.TRANSCRIPT,
    "call_transcript": DocumentCategory.TRANSCRIPT,
    "databook": DocumentCategory.DATABOOK,
    "spreadsheet": DocumentCategory.DATABOOK,
    "audio_replay": DocumentCategory.AUDIO_REPLAY,
    "audio": DocumentCategory.AUDIO_REPLAY,
    "replay": DocumentCategory.AUDIO_REPLAY,
    "webcast_audio": DocumentCategory.AUDIO_REPLAY,
    "webcast_page": DocumentCategory.WEBCAST_PAGE,
    "webcast": DocumentCategory.WEBCAST_PAGE,
    "annual_report": DocumentCategory.ANNUAL_REPORT,
    "interim_report": DocumentCategory.INTERIM_REPORT,
    "quarterly_report": DocumentCategory.QUARTERLY_REPORT,
    "current_report": DocumentCategory.CURRENT_REPORT,
    "proxy": DocumentCategory.PROXY,
    "circular": DocumentCategory.CIRCULAR,
    "offering": DocumentCategory.OFFERING,
    "board_meeting": DocumentCategory.BOARD_MEETING,
    "agm_notice": DocumentCategory.AGM_NOTICE,
    "dividend_notice": DocumentCategory.DIVIDEND_NOTICE,
    "other": DocumentCategory.OTHER,
}


def normalize_document_category(raw: str | DocumentCategory | None) -> DocumentCategory:
    """Map canonical or legacy role names (e.g. 'release', 'statements', 'slides') to enum."""
    if isinstance(raw, DocumentCategory):
        return raw
    key = (raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    return _LEGACY_ROLE_MAP.get(key, DocumentCategory.OTHER)


_GENERIC_IR_TITLES: frozenset[str] = frozenset(
    {
        "pdf",
        "html",
        "htm",
        "transcript",
        "webcast",
        "replay",
        "audio",
        "video",
        "download",
        "view",
        "here",
        "click here",
        "link",
        "slides",
        "presentation",
        "news release",
        "press release",
        "listen to webcast",
        "watch webcast",
        "webcast replay",
        "earnings call transcript",
        "earnings release",
        "financial results",
        "document",
        "report",
    }
)

_GENERIC_BOILERPLATE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^for\s+(?:a|the)\s+(?:pdf|html|audio|video|text)\s+version\b", re.I),
    re.compile(r"\bplease\s+click\s+here\b", re.I),
    re.compile(r"^click\s+here\s+(?:to|for)\b", re.I),
    re.compile(
        r"^download\s+(?:the\s+)?(?:pdf|html|file|document|transcript|presentation|slides|report)\s*$",
        re.I,
    ),
)

_OPAQUE_URL_STEMS: frozenset[str] = frozenset(
    {
        "starthere",
        "guest_book",
        "guestbook",
        "index",
        "default",
        "download",
        "document",
        "file",
        "view",
    }
)

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.I,
)
_HEX_RE = re.compile(r"^[0-9a-f]{8,}$", re.I)
_SEC_FORM_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])(10|20|40|6|8)[-_](k|q|f)(?![A-Za-z0-9])", re.I)
_UPPER_ACRONYM_RE = re.compile(
    r"^(?:f?q[1-4]|fy\d{2,4}|h[12]|9m|ai|ir|ceo|cfo|esg|gaap|sec|hkex|esef|xbrl|usd|eur|hkd|gbp|jpy)$",
    re.I,
)
_SEC_ANNUAL_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:10[-_\s]?k|20[-_\s]?f|40[-_\s]?f)(?![A-Za-z0-9])",
    re.I,
)
_SEC_QUARTERLY_RE = re.compile(r"(?<![A-Za-z0-9])10[-_\s]?q(?![A-Za-z0-9])", re.I)
_EDGE_PUNCT = " \t\r\n.,:;!?()[]{}\"'`~-_–—/\\|*"


def _clean_title_whitespace(raw: str | None) -> str:
    return " ".join((raw or "").split()).strip()


def is_generic_ir_title(title: str | None) -> bool:
    """Return True for empty, generic single/short labels, or boilerplate link text."""
    cleaned = _clean_title_whitespace(title)
    if not cleaned:
        return True
    stripped = cleaned.strip(_EDGE_PUNCT).lower()
    if not stripped or stripped in _GENERIC_IR_TITLES:
        return True
    return any(pat.search(cleaned) for pat in _GENERIC_BOILERPLATE_RES)


def _humanize_url_stem(url: str) -> str:
    """Return a humanized title from a semantic URL filename stem, or '' if opaque."""
    path = unquote(urlsplit(url or "").path or "").rstrip("/")
    if not path:
        return ""
    basename = path.rsplit("/", 1)[-1].strip()
    if not basename:
        return ""
    stem = (
        basename.rsplit(".", 1)[0] if "." in basename and not basename.startswith(".") else basename
    )
    stem = stem.strip()
    if not stem:
        return ""
    stem_lower = stem.lower()
    if (
        stem_lower in _OPAQUE_URL_STEMS
        or stem.isdigit()
        or _UUID_RE.fullmatch(stem)
        or _HEX_RE.fullmatch(stem)
    ):
        return ""

    # Preserve SEC form hyphens (e.g. 10-Q, 10-K, 20-F) before splitting on [-_]+.
    protected = _SEC_FORM_TOKEN_RE.sub(lambda m: f"{m.group(1)}\x00{m.group(2).upper()}", stem)
    raw_tokens = [tok.replace("\x00", "-") for tok in re.split(r"[-_\s]+", protected) if tok]
    if not raw_tokens:
        return ""

    if len(raw_tokens) == 1:
        only = raw_tokens[0]
        # Reject single opaque base62/alphanumeric IDs without a real alphabetic word >=3 chars.
        if not re.fullmatch(r"[A-Za-z]{3,}", only) or not re.search(r"[aeiouyAEIOUY]", only):
            return ""
    else:
        has_semantic_word = any(
            re.fullmatch(r"[A-Za-z]{3,}", tok)
            or _UPPER_ACRONYM_RE.fullmatch(tok)
            or re.fullmatch(r"(?:10|20|40|6|8)-[KQF]", tok, re.I)
            for tok in raw_tokens
        )
        if not has_semantic_word:
            return ""

    formatted: list[str] = []
    for tok in raw_tokens:
        if re.fullmatch(r"(?:10|20|40|6|8)-[KQF]", tok, re.I):
            formatted.append(tok.upper())
        elif _UPPER_ACRONYM_RE.fullmatch(tok):
            formatted.append(tok.upper())
        elif any(ch.isupper() for ch in tok):
            formatted.append(tok)
        elif tok.islower() and tok.isalpha():
            formatted.append(tok.capitalize())
        else:
            formatted.append(tok)

    candidate = " ".join(formatted).strip()
    if not candidate or is_generic_ir_title(candidate):
        return ""
    return candidate[:140]


def normalize_ir_title(
    raw_title: str | None,
    *,
    context_title: str = "",
    url: str = "",
    category: str = "",
) -> str:
    """Resolve a descriptive IR title from raw title, parent context, or semantic URL stem."""
    cleaned_raw = _clean_title_whitespace(raw_title)
    if cleaned_raw and not is_generic_ir_title(cleaned_raw):
        return cleaned_raw[:140]
    cleaned_ctx = _clean_title_whitespace(context_title)
    if cleaned_ctx and not is_generic_ir_title(cleaned_ctx):
        return cleaned_ctx[:140]
    from_url = _humanize_url_stem(url)
    if from_url:
        return from_url[:140]
    if cleaned_raw:
        return cleaned_raw[:140]
    if cleaned_ctx:
        return cleaned_ctx[:140]
    cleaned_cat = _clean_title_whitespace(category.replace("_", " "))
    return cleaned_cat.title()[:140] if cleaned_cat else ""


def is_sec_periodic_ir_mirror(url: str, title: str = "") -> str | None:
    """Identify IR mirror URLs/titles for SEC periodic reports (10-K/20-F/40-F or 10-Q)."""
    path = unquote(urlsplit(url or "").path or "").rstrip("/")
    basename = path.rsplit("/", 1)[-1] if path else ""
    haystack = f"{basename} {title or ''}"
    if _SEC_ANNUAL_RE.search(haystack):
        return "annual_report"
    if _SEC_QUARTERLY_RE.search(haystack):
        return "quarterly_report"
    return None
