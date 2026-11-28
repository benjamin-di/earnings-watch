"""Pure stdlib human-readable formatting for event titles, statuses, and document roles."""

from __future__ import annotations

import re

_TYPE_LABELS: dict[str, str] = {
    "earnings": "Results",
    "earnings-call": "Earnings Call",
    "agm": "AGM",
    "cmd": "Capital Markets Day",
    "capital-markets-day": "Capital Markets Day",
    "investor-day": "Investor Day",
    "dividend": "Dividend",
    "conference": "Conference",
    "trading-update": "Trading Update",
    "sales-update": "Sales Update",
    "production-report": "Production Report",
    "shareholder-meeting": "Shareholder Meeting",
}

_STATUS_LABELS: dict[str, str] = {
    "ir-confirmed": "Confirmed",
    "secondary": "Reported",
    "expected": "Expected",
    "past": "Past",
}

_DOC_ROLE_LABELS: dict[str, str] = {
    "release": "Earnings Release",
    "press-release": "Press Release",
    "presentation": "Presentation",
    "transcript": "Transcript",
    "filing": "Filing",
    "webcast": "Webcast",
    "supplement": "Supplement",
    "other": "Document",
}

_DIVIDEND_DATE_QUALIFIERS: dict[str, str] = {
    "pay": "Pay Date",
    "ex": "Ex-Date",
    "record": "Record Date",
}

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PERIOD_PREFIX_RE = re.compile(
    r"^(\d{4}(?:(?:F?Q[1-4]|H[12]|FY))?)[-\s_]+(.+)$",
    flags=re.IGNORECASE,
)


def _humanize_slug_words(slug: str) -> str:
    words = [w for w in re.split(r"[\s_-]+", slug.strip()) if w]
    acronyms = {"agm", "egm", "cmd", "fy", "q1", "q2", "q3", "q4", "h1", "h2"}
    out = []
    for word in words:
        low = word.lower()
        if low in acronyms or re.fullmatch(r"\d{4}(?:f?q[1-4]|h[12]|fy)", low):
            out.append(word.upper())
        else:
            out.append(word.capitalize())
    return " ".join(out)


def format_event_summary(period: str, event_type: str, *, omit_iso_date: bool = False) -> str:
    """Format a human-readable event summary without redundant period/type repetition."""
    raw_type = (event_type or "").strip().lower()
    type_label = _TYPE_LABELS.get(raw_type) or raw_type.replace("-", " ").title()
    clean_period = (period or "").strip()

    if clean_period and raw_type:
        # Strip trailing redundant type suffix from period slugs like "2027-dividend" or "2026-agm".
        suffix = re.escape(raw_type).replace(r"\-", r"[\s_-]+")
        stripped = re.sub(rf"(?:[\s_-]+|^){suffix}$", "", clean_period, flags=re.IGNORECASE).strip()
        if stripped:
            clean_period = stripped
        elif clean_period.lower().replace("_", "-") == raw_type:
            clean_period = ""

    # Handle EGM encoded under type="agm" (e.g. period="2026-egm", type="agm" -> "2026 EGM").
    if raw_type == "agm" and clean_period:
        egm_stripped = re.sub(r"(?:[\s_-]+|^)egm$", "", clean_period, flags=re.IGNORECASE).strip()
        if egm_stripped != clean_period:
            clean_period = egm_stripped
            type_label = "EGM"

    # Optionally strip redundant ISO-date prefix on conference slugs when date is rendered separately.
    if omit_iso_date and raw_type == "conference" and _ISO_DATE_RE.fullmatch(clean_period):
        clean_period = ""

    # Preserve standalone ISO dates (e.g. "2026-09-22 Conference") without hyphen-splitting them.
    if _ISO_DATE_RE.fullmatch(clean_period):
        return f"{clean_period} {type_label}" if type_label else clean_period

    # Humanize dividend qualifiers like "2026-interim-pay" -> "2026 Interim Dividend (Pay Date)".
    if raw_type == "dividend" and clean_period:
        match = _PERIOD_PREFIX_RE.match(clean_period)
        if match:
            head, tail = match.group(1), match.group(2)
            parts = [p for p in re.split(r"[\s_-]+", tail.strip()) if p]
            date_note = ""
            if parts and parts[-1].lower() in _DIVIDEND_DATE_QUALIFIERS:
                date_note = _DIVIDEND_DATE_QUALIFIERS[parts.pop().lower()]
            mid = _humanize_slug_words(" ".join(parts)) if parts else ""
            base = " ".join(p for p in (head, mid, type_label) if p)
            return f"{base} ({date_note})" if date_note else base

    # Humanize remaining hyphenated qualifiers after period tokens (e.g. "2026Q4-fixed-income").
    if clean_period:
        match = _PERIOD_PREFIX_RE.match(clean_period)
        if match:
            head, tail = match.group(1), match.group(2)
            clean_period = f"{head} {_humanize_slug_words(tail)}"

    if clean_period and type_label:
        return f"{clean_period} {type_label}"
    return clean_period or type_label


def format_event_title(ticker: str, period: str, event_type: str) -> str:
    """Format a scannable event title such as 'ALPHA · 2027 Dividend' or 'BETA · 2026 AGM'."""
    summary = format_event_summary(period, event_type)
    clean_ticker = (ticker or "").strip()
    if clean_ticker and summary:
        return f"{clean_ticker} · {summary}"
    return clean_ticker or summary


def format_status_label(status: str) -> str:
    raw = (status or "").strip().lower()
    if not raw:
        return ""
    return _STATUS_LABELS.get(raw, raw.replace("-", " ").title())


def format_document_role(role: str) -> str:
    raw = (role or "").strip().lower().replace("_", "-")
    if not raw:
        return ""
    return _DOC_ROLE_LABELS.get(raw, raw.replace("-", " ").title())
