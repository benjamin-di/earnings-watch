"""Unified document category taxonomy across official registries and issuer IR pages."""

from __future__ import annotations

from enum import StrEnum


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
