"""One estimate per issuer, never before the end of the period it is about."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from conftest import event, source
from earnings_watch.engine.cadence import (
    _period_end,
    is_estimate,
    project_expected_earnings,
    with_estimate,
)
from earnings_watch.maintenance import _discover_layer1
from earnings_watch.model.events import Event, EventStatus, EventType, NoticeDate
from earnings_watch.providers.asx import _collect_entries
from earnings_watch.model.sources import PeriodScheme, Source
from earnings_watch.store.database import Catalogue

TODAY = date(2026, 12, 22)


def _source(scheme: str = "calendar-q", fy_end: int = 12) -> Source:
    return source().model_copy(
        update={"period_scheme": PeriodScheme(scheme), "fy_end_month": fy_end}
    )


def _results(period: str, on: date, status: EventStatus = EventStatus.PAST) -> Event:
    return event(period=period, id=f"earnings:alpha:{period}", date=on, status=status)


@pytest.mark.parametrize(
    ("scheme", "fy_end", "period", "end"),
    [
        ("calendar-q", 12, "2026Q4", date(2026, 12, 31)),
        ("calendar-q", 12, "2027Q1", date(2027, 3, 31)),
        ("half-year", 12, "2026H1", date(2026, 6, 30)),
        ("half-year", 6, "2027H1", date(2026, 12, 31)),
        ("fiscal-q", 1, "2027FQ4", date(2027, 1, 31)),
        ("fiscal-q", 8, "2027FQ2", date(2027, 2, 28)),
        ("fiscal-q", 6, "2027FQ2", date(2026, 12, 31)),
    ],
)
def test_the_end_of_a_period_follows_the_fiscal_year(scheme, fy_end, period, end) -> None:
    assert _period_end(period, _source(scheme, fy_end)) == end


def test_notices_between_results_do_not_move_the_estimate() -> None:
    """A foreign issuer files notices all the time; only its results set the rhythm."""
    reported = [_results("2026Q3", date(2026, 11, 12))]
    filed = [date(2026, 2, 25), *(date(2026, 11, 20) + timedelta(days=5 * n) for n in range(7))]
    notices = [NoticeDate(d.year, d.month, d.day) for d in filed]
    estimate = project_expected_earnings(_source(), reported, today=TODAY, historical_dates=notices)
    assert estimate is not None
    assert (estimate.period, estimate.date) == ("2026Q4", date(2027, 2, 24))


def test_results_announced_but_not_yet_read_are_not_expected_again() -> None:
    """The exchange lists the annual results a day before the issuer's page is read."""
    results = _results("2026H1", date(2026, 2, 26))
    call = _results("2026H2", date(2026, 8, 20)).model_copy(
        update={"id": "agm:alpha:2026", "type": EventType.AGM}
    )
    estimate = project_expected_earnings(
        _source("half-year", 6),
        [results, call],
        today=date(2026, 8, 21),
        historical_dates=[date(2026, 2, 26), date(2026, 8, 20)],
    )
    assert estimate is not None
    assert (estimate.period, estimate.date) == ("2027H1", date(2027, 2, 25))


def test_late_annual_results_do_not_skip_the_first_quarter() -> None:
    """They come days before the next quarter ends, which they cannot be about."""
    estimate = project_expected_earnings(
        _source(),
        [_results("2025Q3", date(2025, 10, 23))],
        today=date(2026, 3, 20),
        historical_dates=[date(2025, 4, 30), date(2025, 7, 30), date(2026, 3, 19)],
    )
    assert estimate is not None
    assert (estimate.period, estimate.date) == ("2026Q1", date(2026, 4, 29))


@pytest.mark.parametrize(
    ("headline", "results"),
    [
        ("Notice of FY26 Full Year Results Release Date and Webcast", False),
        ("FY26 Full Year Results - Briefing Details", False),
        ("Alpha to announce Half Year Results on 26 February", False),
        ("Appendix 4E and Annual Report", True),
        ("FY26 Full Year Results Presentation", True),
        ("Half Year Results Announcement", True),
        ("Appendix 4D and Interim Results to 31 December 2025", True),
    ],
)
def test_a_notice_of_the_results_date_is_no_results_day(headline, results) -> None:
    day = date(2026, 7, 30)
    assert _collect_entries([(day, headline)], today=TODAY)[1] == ({day} if results else set())


async def test_a_results_day_with_a_notice_stays_a_results_day(settings, monkeypatch) -> None:
    async def sec(*_: object, **__: object) -> tuple[dict[str, str], list[date]]:
        return {}, [NoticeDate(2026, 8, 20), NoticeDate(2026, 9, 1)]

    async def asx(*_: object, **__: object) -> tuple[dict[str, str], list[date]]:
        return {}, [date(2026, 8, 20)]

    monkeypatch.setattr("earnings_watch.providers.sec_edgar.discover_sec", sec)
    monkeypatch.setattr("earnings_watch.providers.asx.discover_asx", asx)
    listed = source().model_copy(update={"exchange": "XASX", "sec_cik": 1})
    asked = settings.model_copy(update={"sec_contact": "tests@example.com"})
    _, days = await _discover_layer1(listed, None, asked, today=TODAY)  # type: ignore[arg-type]
    assert [(str(d), type(d)) for d in days] == [("2026-08-20", date), ("2026-09-01", NoticeDate)]


@pytest.mark.parametrize(
    ("scheme", "fy_end"), [("calendar-q", 12), ("fiscal-q", 8), ("half-year", 6)]
)
def test_no_estimate_falls_before_the_end_of_its_period(scheme, fy_end) -> None:
    src = _source(scheme, fy_end)
    last = {"calendar-q": "2026Q3", "fiscal-q": "2027FQ1", "half-year": "2026H2"}[scheme]
    first_end = _period_end(last, src)
    assert first_end is not None
    for lag in range(15, 100, 5):
        for wait in range(0, 200, 9):
            for noise in (0, 20, 60, 300, 340, 390):
                on = first_end + timedelta(days=lag)
                today = on + timedelta(days=1 + wait)
                estimate = project_expected_earnings(
                    src,
                    [_results(last, on)],
                    today=today,
                    historical_dates=[today - timedelta(days=1 + noise)],
                )
                assert estimate is not None
                end = _period_end(estimate.period, src)
                assert end is not None and estimate.date > end, (lag, wait, noise)
                assert estimate.period != last


def test_a_new_estimate_replaces_the_old_ones(settings) -> None:
    src = _source()
    past = _results("2026Q3", date(2026, 11, 12))
    estimate = project_expected_earnings(src, [past], today=TODAY)
    assert estimate is not None
    wrong = estimate.model_copy(
        update={"id": "earnings:alpha:2027Q1", "period": "2027Q1", "date": date(2027, 2, 24)}
    )
    earlier = estimate.model_copy(
        update={"date": date(2027, 1, 28), "first_seen": date(2026, 11, 27)}
    )
    confirmed = _results("2027Q2", date(2027, 7, 30), EventStatus.IR_CONFIRMED)
    held = [past, earlier, wrong, confirmed]

    events = with_estimate(held, estimate)
    assert [e.id for e in events if is_estimate(e)] == [estimate.id]
    assert {past.id, confirmed.id} <= {e.id for e in events}
    kept = next(e for e in events if e.id == estimate.id)
    assert (kept.date, kept.first_seen) == (estimate.date, date(2026, 11, 27))
    assert with_estimate(held, None) == held

    catalogue = Catalogue(settings.db)
    catalogue.put_source(src)
    catalogue.commit_issuer("alpha", held, run_id="before", today=TODAY)
    catalogue.commit_issuer("alpha", events, run_id="after", today=TODAY)
    assert {e["id"]: e["date"] for e in catalogue.events()} == {
        past.id: "2026-11-12",
        estimate.id: str(estimate.date),
        confirmed.id: "2027-07-30",
    }


def test_a_partial_commit_without_an_estimate_removes_nothing(settings) -> None:
    src = _source()
    past = _results("2026Q3", date(2026, 11, 12))
    estimate = project_expected_earnings(src, [past], today=TODAY)
    assert estimate is not None
    catalogue = Catalogue(settings.db)
    catalogue.put_source(src)
    catalogue.commit_issuer("alpha", [past, estimate], run_id="one", today=TODAY)
    catalogue.commit_issuer("alpha", [past], run_id="two", today=TODAY)
    assert estimate.id in {e["id"] for e in catalogue.events()}
