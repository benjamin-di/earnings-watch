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
_ROLE_ORDER = {role: idx for idx, role in enumerate(ROLE_BY_CATEGORY.values())}


def report_key(period: object) -> tuple[int, int] | None:
    """Return `(fiscal year, months covered)` for any period spelling, else None."""
    text = str(period or "").upper().replace("FQ", "Q")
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


def published_recently(event: Mapping[str, Any], today: date, *, days: int = 5) -> bool:
    """Alerts cover fresh results only, never documents harvested later for old ones."""
    day = date.fromisoformat(str(event["date"]))
    return today - timedelta(days=days) <= day <= today
