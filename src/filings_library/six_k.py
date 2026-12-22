"""Read what a Form 6-K contains from its own text; most are filed under the title "6-K"."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from filings_library.periods import iso_date_to_fiscal_period

SIX_K_VERSION = "six-k-1"

_GENERIC_TITLE_RE = re.compile(
    r"^\s*(?:form\s*)?6-?k(?:/a)?\s*$|^(?:current\s+)?report\s+of\s+foreign\s+(?:private\s+)?issuer$",
    re.IGNORECASE,
)
_COVER_END_RE = re.compile(r"form\s+20-f[^\n]{0,14}form\s+40-f[^\n]*\n", re.IGNORECASE)
_BOILERPLATE_RE = re.compile(
    r"^(?:\d+|[-*_\s]+|ex(?:hibit)?s?[-\s]*\d*[.\d]*|\S+\.html?|yes\b.*|indicate\s+by\b.*"
    r"|(?:form\s+)?6-?k.*|form\s+20-?f.*|if\s+[“\"]yes.*|table\s+of\s+contents|explanatory\s+note"
    r"|incorporation\s+by\s+reference.*|exhibit\s+(?:index|no\.?|number).*|index\s+to\s+exhibits.*"
    r"|\(.*\)|82-.*|n/?a|execution\s+version|/?field:.*|document(?:\s+created\s+using.*)?|copyright\b.*|html\s+public.*"
    r"|(?:this\s+report|exhibits?\s+[\d., and]+to\s+this\s+report)\s+.*|the\s+report\s+comprises.*"
    r"|https?://.*|to\s+(?:the\s+)?(?:share|stock)holders\b.*|announcement\s+of\s+\S+(?:\s+plc)?"
    r"|(?:\d{1,2}\s+)?[a-z]+\s+(?:\d{1,2},?\s+)?20\d{2}"
    r"|(?:unit\s+)?\d[\w-]*,?\s.*\b(?:road|street|avenue|place|lane|floor)\b.*|.*,)$",
    re.IGNORECASE,
)
_COMPANY_NAME_RE = re.compile(
    r"^[\w&.’' -]{2,60}\b(?:plc|limited|ltd|n\.?v|inc|corp(?:oration)?)\b\.?(?:\s+6-?k)?"
    r"(?:\s+\(.*\))?$",
    re.IGNORECASE,
)
_SIGNATURE_RE = re.compile(r"^signatures?$|^pursuant\s+to\s+the\s+requirements\b", re.IGNORECASE)
_LISTED_EXHIBIT_RE = re.compile(
    r"^99\.\d+\s*[“\"]?(.+?)[”\"]?(?:,\s+(?:press\s+release|dated)\b.*)?$"
)
_REPORT_RE = re.compile(
    r"\b(quarterly|semi-?annual|half-?year(?:ly)?|annual)\s+(?:business\s+|financial\s+)?report\b"
    r"[\s\S]{0,80}?\bfrom\s+[A-Z][a-z]+\s+\d{1,2},\s+20\d{2}\s+to\s+([A-Z][a-z]+\s+\d{1,2},\s+20\d{2})",
    re.IGNORECASE,
)
_PRELIMINARY_RE = re.compile(
    r"\bpreliminary\s+results\b[\s\S]{0,400}?\bcurrent\s+period\s*\(\s*(first|second|third|fourth)"
    r"\s+quarter\b[^)|]*?(?:\(\d\))?\s*of\s+(20\d{2})",
    re.IGNORECASE,
)
_QUARTER = {"first": 1, "second": 2, "third": 3, "fourth": 4}
_FAMILY = {"quarterly": "quarterly_report", "annual": "annual_report"}
_MAX_TITLE = 140


@dataclass(frozen=True)
class SixK:
    title: str = ""
    form_family: str = ""
    fiscal_period: str = ""
    period_end: str = ""


def is_generic_title(title: str) -> bool:
    return bool(_GENERIC_TITLE_RE.match(title or ""))


def read_six_k(markdown: str, *, fy_end_month: int = 12, period_scheme: str = "calendar-q") -> SixK:
    """Return the heading, and for periodic reports the family and period, or empty fields."""
    covers = list(_COVER_END_RE.finditer(markdown[:20_000]))
    body = markdown[covers[-1].end() :] if covers else markdown
    title = _heading(body)
    head = body[:6_000]
    report = _REPORT_RE.search(head)
    if report is not None:
        try:
            end = datetime.strptime(report.group(2).replace(",", ""), "%B %d %Y").date().isoformat()
        except ValueError:
            return SixK(title=title)
        family = _FAMILY.get(report.group(1).lower(), "interim_report")
        period = iso_date_to_fiscal_period(
            end, form_family=family, fy_end_month=fy_end_month, period_scheme=period_scheme
        )
        return SixK(title, family, period or "", end)
    preliminary = _PRELIMINARY_RE.search(head)
    if preliminary is not None:
        quarter = _QUARTER[preliminary.group(1).lower()]
        return SixK(title, "results_release", f"{preliminary.group(2)}Q{quarter}", "")
    return SixK(title=title)


def _heading(body: str) -> str:
    """First line that says something about the content; empty when the filing is only images."""
    for raw in body[:12_000].splitlines():
        line = re.sub(r"\s+", " ", re.sub(r"^[#*•\s]+|[*\s]+$", "", raw)).strip()
        if _SIGNATURE_RE.match(line):
            return ""
        exhibit = _LISTED_EXHIBIT_RE.match(line)
        if exhibit is not None:
            line = exhibit.group(1).strip()
        if not line or line.startswith("|") or _BOILERPLATE_RE.match(line):
            continue
        if len(line) < 8 or _COMPANY_NAME_RE.match(line) or not re.search(r"[A-Za-z]{3}", line):
            continue
        if len(line) <= _MAX_TITLE:
            return line.rstrip(".:")
        return line[:_MAX_TITLE].rsplit(" ", 1)[0].rstrip(" ,;:.") + "…"
    return ""


def sync_six_k_metadata_for_company(company: Any, store: Any) -> int:
    """Correct stored 6-K titles, families and periods once per rule version."""
    meta_key = f"six_k:{company.source_key}"
    if store.get_meta(meta_key) == SIX_K_VERSION:
        return 0
    rows = store.conn.execute(
        """
        SELECT document_id, title FROM documents
        WHERE source_key = ? AND form_type LIKE '6-K%' AND form_family = 'current_report'
        """,
        (company.source_key,),
    ).fetchall()
    changed = 0
    for row in rows:
        sections = store.get_sections(str(row["document_id"]))
        found = read_six_k(
            "\n\n".join(s.markdown for s in sections[:6]),
            fy_end_month=company.fy_end_month,
            period_scheme=company.period_scheme,
        )
        title = found.title if found.title and is_generic_title(str(row["title"])) else ""
        if title or found.form_family:
            store.update_document_metadata(
                str(row["document_id"]),
                title=title or None,
                form_family=found.form_family or None,
                fiscal_period=found.fiscal_period or None,
                period_end=found.period_end or None,
            )
            changed += 1
    store.set_meta(meta_key, SIX_K_VERSION)
    return changed
