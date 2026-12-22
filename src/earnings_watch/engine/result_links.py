"""Join harvested issuer documents to the results event they belong to (pure)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import date, timedelta
from typing import Any

# Months of the fiscal year a period covers; "9M 2026", "Q3 2026" and "2026Q3" are one report.
_ELAPSED = {"Q1": 3, "3M": 3, "Q2": 6, "H1": 6, "6M": 6, "Q3": 9, "9M": 9}
_ELAPSED |= {"1Q": 3, "2Q": 6, "1H": 6, "3Q": 9, "4Q": 12, "2H": 12}
_ELAPSED |= {"Q4": 12, "H2": 12, "FY": 12, "12M": 12}
# "FY2026 Q3" names a quarter: the year prefix only counts when nothing narrower is given.
_LABEL_RE = re.compile(
    r"(Q[1-4]|H[12]|(?<!\d)(?:3M|6M|9M|[1-4]Q|[12]H))(?![A-Z0-9])", re.IGNORECASE
)
_YEAR_LABEL_RE = re.compile(r"(FY|12M)", re.IGNORECASE)
_YEAR_RE = re.compile(r"(?<!\d)(20\d{2})(?!\d)")

ROLE_BY_CATEGORY = {
    "results_release": "release",
    "presentation": "presentation",
    "quarterly_report": "filing",
    "interim_report": "filing",
    "annual_report": "filing",
    "databook": "databook",
    "transcript": "transcript",
}
_RELEASE_ROLES = {"release", "press-release"}
_ROLE_ORDER = {role: idx for idx, role in enumerate(ROLE_BY_CATEGORY.values())}


def report_key(period: object) -> tuple[int, int] | None:
    """Return `(fiscal year, months covered)` for any period spelling, else None."""
    text = str(period or "").upper().replace("FQ", "Q").replace("FY", " FY ")
    year, label = _YEAR_RE.search(text), None
    if year is None:  # "2026Q3" has no boundary after the year.
        year = re.match(r"(20\d{2})", text)
    if year is not None:
        rest = text[: year.start()] + " " + text[year.end() :]
        label = _LABEL_RE.search(rest) or _YEAR_LABEL_RE.search(rest)
    if year is None or label is None:
        return None
    return int(year.group(1)), _ELAPSED[label.group(1).upper()]


def result_documents(
    events: Iterable[Mapping[str, Any]],
    assets: Iterable[Mapping[str, Any]],
    *,
    per_event: int = 6,
) -> list[dict[str, Any]]:
    """Return document rows for published results that have no linked document of that role."""
    by_report: dict[tuple[str, tuple[int, int]], list[Mapping[str, Any]]] = {}
    for asset in assets:
        key = report_key(asset.get("period"))
        if key is not None and asset.get("category") in ROLE_BY_CATEGORY:
            by_report.setdefault((str(asset.get("source_key")), key), []).append(asset)
    rows: list[dict[str, Any]] = []
    for event in events:
        key = report_key(event.get("period"))
        if event.get("type") != "earnings" or key is None:
            continue
        day = date.fromisoformat(str(event["date"]))
        matched = []
        for asset in by_report.get((str(event.get("issuer_key")), key), []):
            published = str(asset.get("published_date") or "")[:10]
            try:
                offset = (date.fromisoformat(published) - day).days if published else None
            except ValueError:
                offset = None
            # A dated document must follow the results day; undated ones match by period alone.
            if offset is not None and not -1 <= offset <= 60:
                continue
            role = ROLE_BY_CATEGORY[str(asset["category"])]
            matched.append((_ROLE_ORDER[role], abs(offset) if offset is not None else 1, asset))
        matched.sort(key=lambda item: (item[0], item[1], str(item[2].get("url"))))
        for _order, _distance, asset in matched[:per_event]:
            rows.append(
                {
                    "id": str(asset["id"]),
                    "event_id": str(event["id"]),
                    "url": str(asset["url"]),
                    "role": ROLE_BY_CATEGORY[str(asset["category"])],
                    "title": str(asset.get("title") or ""),
                    "evidence": str(asset.get("evidence") or asset.get("title") or ""),
                    "evidence_url": str(asset.get("evidence_url") or asset["url"]),
                    "first_seen": str(asset.get("first_seen") or ""),
                    "verified": True,
                }
            )
    return rows


_REPORT_FAMILIES = {"quarterly_report", "interim_report", "annual_report"}


def filed_result_documents(
    events: Iterable[Mapping[str, Any]],
    filings: Iterable[Mapping[str, Any]],
    linked: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Add the regulator's copy of a release or report where the event has none of that role.

    The fiscal period must agree: companies file an old annual report on a results day, and the
    next quarter's report soon after late results. Only the results exhibit of an 8-K may leave
    its period open, because that form item exists for the results of the day; it is left out
    when the week before it saw two results, since a filing may follow days after the event.
    """
    roles: dict[str, set[str]] = {}
    for document in linked:
        if document.get("verified"):
            roles.setdefault(str(document["event_id"]), set()).add(str(document["role"]))
    by_issuer: dict[str, list[tuple[date, Mapping[str, Any]]]] = {}
    for filing in filings:
        try:
            filed = date.fromisoformat(str(filing.get("filing_date"))[:10])
        except ValueError:
            continue
        by_issuer.setdefault(str(filing["source_key"]), []).append((filed, filing))
    events = [e for e in events if e.get("type") == "earnings"]
    results_days: dict[str, dict[tuple[int, int] | None, date]] = {}
    for event in events:
        results_days.setdefault(str(event.get("issuer_key")), {})[
            report_key(event.get("period"))
        ] = date.fromisoformat(str(event["date"]))
    rows: list[dict[str, Any]] = []
    for event in events:
        about = report_key(event.get("period"))
        if about is None:
            continue
        day = date.fromisoformat(str(event["date"]))
        have = roles.get(str(event["id"]), set())
        found: dict[str, list[tuple[int, str, Mapping[str, Any], str]]] = {}
        for filed, filing in by_issuer.get(str(event.get("issuer_key")), []):
            wait = (filed - day).days
            form, family = str(filing.get("form_type") or ""), str(filing.get("form_family") or "")
            covers = report_key(filing.get("covers"))
            if covers is None:
                days = results_days[str(event.get("issuer_key"))].values()
                if not form.startswith("8-K") or sum(0 <= (filed - d).days <= 7 for d in days) > 1:
                    continue
            elif covers != about:
                continue
            if family == "results_release" and 0 <= wait <= 2 and not have & _RELEASE_ROLES:
                title = f"Results release filed {filed} ({form})"
                found.setdefault("release", []).append((wait, form, filing, title))
            elif family in _REPORT_FAMILIES and 0 <= wait <= 60 and "filing" not in have:
                title = f"{form} for the period ended {filing.get('period_end')}"
                found.setdefault("filing", []).append((wait, form, filing, title))
        for role, matches in found.items():
            _wait, _form, filing, title = min(matches, key=lambda m: (m[0], m[1]))
            url = str(filing["source_url"])
            rows.append(
                {
                    "id": str(filing["document_id"]),
                    "event_id": str(event["id"]),
                    "url": url,
                    "role": role,
                    "title": title,
                    "evidence": title,
                    "evidence_url": url,
                    "first_seen": str(filing.get("filing_date") or ""),
                    "verified": True,
                }
            )
    return rows


def published_recently(event: Mapping[str, Any], today: date, *, days: int = 5) -> bool:
    """Alerts cover fresh results only, never documents harvested later for old ones."""
    day = date.fromisoformat(str(event["date"]))
    return today - timedelta(days=days) <= day <= today


def with_newer_report(
    results: Mapping[str, Any], reported: Iterable[Mapping[str, Any]]
) -> dict[str, Any]:
    """Say when the issuer has already published a later period than the figures cover.

    An estimated date in the past is no evidence that anything was published.
    """
    covered = report_key(results.get("period"))
    newest: tuple[tuple[int, int], Mapping[str, Any]] | None = None
    for event in reported:
        published = event.get("documents") or (
            event.get("status") == "ir-confirmed"
            and event.get("date_precision") in (None, "", "exact", "day")
        )
        if event.get("type") != "earnings" or not published:
            continue
        key = report_key(event.get("period"))
        if key is not None and (newest is None or key > newest[0]):
            newest = (key, event)
    if covered is None or newest is None or newest[0] <= covered:
        return dict(results)
    event = newest[1]
    return {
        **results,
        "newer_report": {
            "period": event.get("period"),
            "date": event.get("date"),
            "note": "Published, but its figures are not in the library yet.",
        },
    }
