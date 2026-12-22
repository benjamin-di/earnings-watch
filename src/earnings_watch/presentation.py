"""Answer-shaped local projections; no research or external account access."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .labels import format_event_summary, format_event_title
from .store.accounts import effective_follows, profile

__all__ = [
    "format_event_summary",
    "format_event_title",
    "present",
    "group_upcoming",
    "group_upcoming_calendar",
    "format_utc_slot",
]


def present(
    event,
    person,
    library,
    *,
    sources_by_key: dict[str, Any] | None = None,
    documents: list[dict[str, Any]] | None = None,
):
    data = dict(event)
    certainty = {
        "ir-confirmed": "Confirmed by the issuer",
        "secondary": "Reported",
        "expected": "Expected",
    }.get(event["status"], "Past")
    if event["status"] == "ir-confirmed" and event.get("date_precision") == "tentative":
        certainty = "Issuer date, not final"
    tz = profile(person.path, person.person)["timezone"]
    when = datetime.fromisoformat(event["date"]).strftime("%a %d %b")
    if event.get("release_time") and event.get("release_tz") and not event.get("timing_issue"):
        dt = (
            datetime.fromisoformat(event["date"] + "T" + event["release_time"])
            .replace(tzinfo=ZoneInfo(event["release_tz"]))
            .astimezone(ZoneInfo(tz))
        )
        when = dt.strftime("%a %d %b, %H:%M") + " " + tz
    elif event.get("time_hint"):
        when += {
            "BMO": ", before market open",
            "AMC": ", after market close",
            "DURING": ", during market hours",
        }.get(event["time_hint"], "")
    precision = event.get("date_precision")
    if precision == "week_of":
        when = f"Week of {when} (tentative)"
    elif precision == "month":
        when = datetime.fromisoformat(event["date"]).strftime("%b %Y") + " (month estimate)"
    elif precision == "tentative":
        when = f"{when} (tentative)"
    followed = [
        r
        for r in effective_follows(person.path, person.person)
        if r["source_key"] == event["issuer_key"]
    ]
    if sources_by_key is None:
        sources_by_key = {s.key: s for s in library.sources()}
    source = sources_by_key.get(event["issuer_key"])
    company_name = source.name if source is not None else event["ticker"]
    summary = format_event_summary(event["period"], event["type"])
    title = format_event_title(event["ticker"], event["period"], event["type"])
    if event.get("status") == "expected":
        title = f"[Est.] {title}"
    data.update(
        company_name=company_name,
        summary=summary,
        title=title,
        when=when,
        certainty=certainty,
        why_followed=sorted(
            {"holding" if r["origin"].startswith("holdings:") else "watchlist" for r in followed}
        ),
        documents=[
            {k: d.get(k) for k in ("title", "role", "url")}
            for d in (library.result_documents() if documents is None else documents)
            if d["event_id"] == event["id"] and d["verified"]
        ],
    )
    return data


def group_upcoming(
    events: list[dict[str, Any]], *, today: date | None = None
) -> dict[str, list[dict[str, Any]]]:
    """Bucket upcoming events into this_week (0-7d), next_week (8-14d), and later (15d+)."""
    ref = today or datetime.now(timezone.utc).date()
    week1 = ref + timedelta(days=7)
    week2 = ref + timedelta(days=14)
    buckets: dict[str, list[dict[str, Any]]] = {"this_week": [], "next_week": [], "later": []}
    for event in events:
        event_date = date.fromisoformat(event["date"])
        if event_date <= week1:
            buckets["this_week"].append(event)
        elif event_date <= week2:
            buckets["next_week"].append(event)
        else:
            buckets["later"].append(event)
    return buckets


def group_upcoming_calendar(
    events: list[dict[str, Any]], *, today: date | None = None
) -> list[tuple[str, list[dict[str, Any]]]]:
    """Bucket upcoming events into This week (0-7d), Next week (8-14d), then month buckets."""
    ref = today or datetime.now(timezone.utc).date()
    week1 = ref + timedelta(days=7)
    week2 = ref + timedelta(days=14)
    this_week: list[dict[str, Any]] = []
    next_week: list[dict[str, Any]] = []
    months: dict[tuple[int, int], tuple[str, list[dict[str, Any]]]] = {}
    for event in events:
        event_date = date.fromisoformat(event["date"])
        if event_date <= week1:
            this_week.append(event)
        elif event_date <= week2:
            next_week.append(event)
        else:
            ym = (event_date.year, event_date.month)
            if ym not in months:
                months[ym] = (event_date.strftime("%B %Y"), [])
            months[ym][1].append(event)
    groups: list[tuple[str, list[dict[str, Any]]]] = []
    if this_week:
        groups.append(("This week", this_week))
    if next_week:
        groups.append(("Next week", next_week))
    for ym in sorted(months):
        groups.append(months[ym])
    return groups


def format_utc_slot(
    hour: int, minute: int, timezone_name: str, *, ref_date: date | None = None
) -> str:
    """Format a recurring UTC delivery time (HH:MM UTC) in the user's local timezone."""
    day = ref_date or datetime.now(timezone.utc).date()
    utc_dt = datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc)
    local_dt = utc_dt.astimezone(ZoneInfo(timezone_name))
    tz_abbr = local_dt.tzname() or timezone_name
    return f"{local_dt.strftime('%H:%M')} {tz_abbr}"
