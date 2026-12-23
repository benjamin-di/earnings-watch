"""Pure cadence-based projection for unconfirmed upcoming earnings dates."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date, timedelta
from typing import Any

from earnings_watch.model.events import Event, EventStatus, EventType, NoticeDate
from earnings_watch.model.sources import PeriodScheme, Source, event_id

ESTIMATE_EVIDENCE = "Estimated from issuer historical reporting cadence"
_PERIOD_RE = re.compile(r"^(?P<year>20\d{2})(?P<kind>FQ|Q|H)(?P<n>[1-4])$")


def _advance_period(period: str, steps: int) -> str:
    match = _PERIOD_RE.match(period)
    if match is None:
        return period
    year = int(match.group("year"))
    kind = match.group("kind")
    n = int(match.group("n"))
    per_year = 2 if kind == "H" else 4
    total = (year * per_year + (n - 1)) + steps
    next_year, next_idx = divmod(total, per_year)
    return f"{next_year}{kind}{next_idx + 1}"


def _period_for_date(projected_date: date, source: Source) -> str:
    lag_days = 75 if source.period_scheme == PeriodScheme.HALF_YEAR else 50
    approx_end = projected_date - timedelta(days=lag_days)
    month = approx_end.month
    year = approx_end.year
    elapsed = (month - source.fy_end_month - 1) % 12 + 1
    fiscal_year = year if month <= source.fy_end_month else year + 1
    if source.period_scheme == PeriodScheme.HALF_YEAR:
        half = 1 if elapsed <= 6 else 2
        return f"{fiscal_year}H{half}"
    quarter = (elapsed - 1) // 3 + 1
    suffix = "FQ" if source.period_scheme == PeriodScheme.FISCAL_Q else "Q"
    return f"{fiscal_year}{suffix}{quarter}"


def _period_end(period: str, source: Source) -> date | None:
    """Last day of `period` in the issuer's fiscal calendar."""
    match = _PERIOD_RE.match(period)
    if match is None:
        return None
    months = 6 if match.group("kind") == "H" else 3
    before_year_end = 12 - months * int(match.group("n"))
    months_total = int(match.group("year")) * 12 + source.fy_end_month - 1 - before_year_end
    year, month = divmod(months_total + 1, 12)
    return date(year, month + 1, 1) - timedelta(days=1)


def is_estimate(event: Event) -> bool:
    return event.status == EventStatus.EXPECTED and event.evidence.startswith(ESTIMATE_EVIDENCE)


def with_estimate(events: Iterable[Event], estimate: Event | None) -> list[Event]:
    """`events` with `estimate` as the issuer's only one; without a new estimate, unchanged.

    An issuer has one next results day. An earlier guess at it, under another period or date, is
    replaced and never stays beside the new one.
    """
    if estimate is None:
        return list(events)
    kept = [ev for ev in events if not is_estimate(ev) or ev.date < estimate.first_seen]
    if any(ev.id == estimate.id for ev in kept):
        return sorted(kept, key=lambda ev: (ev.date, ev.id))
    held = next((ev for ev in events if ev.id == estimate.id), None)
    if held is not None:
        estimate = estimate.model_copy(update={"first_seen": held.first_seen})
    return sorted([*kept, estimate], key=lambda ev: (ev.date, ev.id))


def _is_annual_period(period: str) -> bool:
    match = _PERIOD_RE.match(period)
    if match is None:
        return False
    kind = match.group("kind")
    n = int(match.group("n"))
    return (kind == "H" and n == 2) or (kind in {"Q", "FQ"} and n == 4)


def _prior_year_anchor(
    past_dates: list[date],
    target: date,
    *,
    today: date,
    tolerance_days: int = 45,
) -> date | None:
    """Return a prior-year same-quarter/half date aligned to its ISO weekday (+364d) if one fits."""
    best: tuple[int, date] | None = None
    for prior in past_dates:
        delta = (target - prior).days
        if abs(delta - 365) <= tolerance_days:
            aligned = prior + timedelta(days=364)
            if aligned >= today:
                distance = abs(delta - 365)
                if best is None or distance < best[0]:
                    best = (distance, aligned)
    return best[1] if best is not None else None


# Nobody reports sooner after the end of a period; a results day before that is the last period's.
_SOONEST_RESULTS = timedelta(days=10)


def project_expected_earnings(
    source: Source,
    events: list[Event] | tuple[Event, ...],
    *,
    today: date,
    historical_dates: Iterable[date] = (),
) -> Event | None:
    """Project the next unconfirmed earnings event from an issuer's historical reporting cadence.

    `historical_dates` can hold results days that `events` do not know yet. A period that ended
    before such a day has been reported on it, and the estimate moves on to the next one.
    """
    history = sorted(historical_dates)
    known = [ev for ev in events if ev.issuer_key == source.key and ev.type == EventType.EARNINGS]
    while True:
        estimate = _project(source, known, today=today, historical_dates=history)
        end = _period_end(estimate.period, source) if estimate is not None else None
        if estimate is None or end is None:
            return estimate
        latest = max(
            (ev.date for ev in known if ev.date < today and ev.status != EventStatus.EXPECTED),
            default=date.min,
        )
        reported = next(
            (
                day
                for day in history
                if not isinstance(day, NoticeDate)
                and max(end + _SOONEST_RESULTS, latest + timedelta(days=1)) <= day < today
            ),
            None,
        )
        if reported is None:
            return estimate
        known.append(
            estimate.model_copy(
                update={"date": reported, "status": EventStatus.PAST, "evidence": "Exchange notice"}
            )
        )


def _project(
    source: Source,
    events: Iterable[Event],
    *,
    today: date,
    historical_dates: Iterable[date],
) -> Event | None:
    issuer_earnings = [
        ev for ev in events if ev.issuer_key == source.key and ev.type == EventType.EARNINGS
    ]
    if any(ev.date >= today and ev.status == EventStatus.IR_CONFIRMED for ev in issuer_earnings):
        return None

    real_past_events = [
        ev
        for ev in issuer_earnings
        if ev.date < today
        and ev.status != EventStatus.EXPECTED
        and ESTIMATE_EVIDENCE not in ev.evidence
    ]
    past_set: set[date] = {ev.date for ev in real_past_events}
    history = [d for d in historical_dates if d < today]
    past_set.update(date.fromordinal(d.toordinal()) for d in history)
    if not past_set:
        return None
    past_dates = sorted(past_set)

    step_days = 182 if source.period_scheme == PeriodScheme.HALF_YEAR else 91
    # Known results days first: a foreign issuer files notices of all kinds between them.
    latest_known = max((ev.date for ev in real_past_events), default=past_dates[-1])
    candidate = latest_known + timedelta(days=step_days)
    while candidate < today - timedelta(days=35):
        candidate += timedelta(days=step_days)

    past_events = sorted(
        (ev for ev in real_past_events if _PERIOD_RE.match(ev.period)),
        key=lambda ev: ev.date,
    )
    existing_past_periods = {ev.period for ev in real_past_events}

    def _period_for_candidate(target_date: date) -> str:
        if past_events:
            latest = past_events[-1]
            steps = max(1, round((target_date - latest.date).days / step_days))
            cand_period = _advance_period(latest.period, steps)
        else:
            cand_period = _period_for_date(target_date, source)
        while cand_period in existing_past_periods:
            cand_period = _advance_period(cand_period, 1)
        return cand_period

    period = _period_for_candidate(candidate)
    tolerance = 75 if _is_annual_period(period) else 45
    anchored = _prior_year_anchor(past_dates, candidate, today=today, tolerance_days=tolerance)
    if anchored is not None:
        projected_date = anchored
    else:
        while candidate < today:
            candidate += timedelta(days=step_days)
        period = _period_for_candidate(candidate)
        tolerance = 75 if _is_annual_period(period) else 45
        projected_date = (
            _prior_year_anchor(past_dates, candidate, today=today, tolerance_days=tolerance)
            or candidate
        )

    # Results follow the end of their period. An earlier date belongs to the period before, or, if
    # that one is out already, comes too soon.
    end = _period_end(period, source)
    while end is not None and projected_date <= end:
        earlier = _advance_period(period, -1)
        if earlier not in existing_past_periods:
            period = earlier
        else:
            projected_date += timedelta(days=step_days)
        end = _period_end(period, source)

    extra: dict[str, Any] = {}
    if "date_precision" in Event.model_fields:
        extra["date_precision"] = "week_of"

    return Event(
        id=event_id(EventType.EARNINGS, source.key, period),
        issuer_key=source.key,
        ticker=source.ticker,
        type=EventType.EARNINGS,
        period=period,
        date=projected_date,
        status=EventStatus.EXPECTED,
        source_url=source.calendar_url,
        evidence=f"{ESTIMATE_EVIDENCE} (unconfirmed)",
        first_seen=today,
        last_verified=today,
        **extra,
    )
