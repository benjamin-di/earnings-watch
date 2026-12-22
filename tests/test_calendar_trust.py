"""Calendar entries must say what the issuer said, link the results, and stay quiet otherwise."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from earnings_watch import open as open_service
from earnings_watch.engine.dividend_dates import states_dividend_date
from earnings_watch.engine.market import compute_earnings_reactions
from earnings_watch.engine.result_links import published_recently, report_key
from earnings_watch.engine.verify import annual_report_only, verify_claims
from earnings_watch.model.events import Event, EventStatus, EventType, ExtractClaim
from earnings_watch.model.sources import FetchStrategy, PeriodScheme, Source
from earnings_watch.settings import Settings
from earnings_watch.store.database import Catalogue, PersonalStore, add_person, initialize

NEW_CLASS_QUOTE = (
    "Example intends to file an amended certificate of incorporation to establish the Class C "
    "stock, with an effective date of January 19, 2027. The Board has also declared a one-time "
    "stock dividend of one share of Class C stock. The record date and payment date of the stock "
    "dividend will be determined by the Board at a later date."
)


def _source(key: str = "alpha", ticker: str = "ALPH") -> Source:
    return Source(
        key=key,
        issuer=f"{ticker} Inc",
        ticker=ticker,
        name=f"{ticker} Inc",
        exchange="XNYS",
        calendar_url=f"https://ir.{key}.example/events",
        fetch=FetchStrategy.WEBSEARCH,
        period_scheme=PeriodScheme.CALENDAR_Q,
        fy_end_month=12,
    )


def _event(kind: EventType, period: str, day: date, evidence: str, **extra) -> Event:
    return Event(
        id=f"{kind}:alpha:{period}",
        issuer_key="alpha",
        ticker="ALPH",
        type=kind,
        period=period,
        date=day,
        status=extra.pop("status", EventStatus.IR_CONFIRMED),
        source_url="https://ir.alpha.example/events",
        evidence=evidence,
        first_seen=date(2026, 11, 1),
        last_verified=extra.pop("last_verified", date(2026, 12, 1)),
        **extra,
    )


@pytest.fixture
def library(tmp_path: Path) -> tuple[Settings, Catalogue]:
    settings = Settings(data_dir=tmp_path)
    initialize(settings.db)
    catalogue = Catalogue(settings.db)
    catalogue.put_source(_source())
    add_person(settings.db, "owner")
    PersonalStore(settings.db, "owner").watch("ALPH", "XNYS")
    return settings, catalogue


@pytest.mark.parametrize(
    ("quote", "day", "expected"),
    [
        (NEW_CLASS_QUOTE, date(2027, 1, 19), False),
        ("23 November 2026 | Ex-dividend date interim dividend", date(2026, 11, 23), True),
        (
            "The Board declared a quarterly cash dividend of $0.15 per share, payable in cash on "
            "January 13, 2027, to shareholders of record as of the close of business on "
            "December 28, 2026. The company also reported strong demand across all its markets.",
            date(2027, 1, 13),
            True,
        ),
    ],
)
def test_dividend_dates_need_a_quote_that_states_them(quote: str, day: date, expected: bool):
    assert states_dividend_date(day, quote) is expected


def test_stored_dividend_without_a_stated_date_is_retired(library):
    settings, catalogue = library
    bad = _event(EventType.DIVIDEND, "2027-dividend", date(2027, 1, 19), NEW_CLASS_QUOTE)
    with sqlite3.connect(settings.db) as db:
        db.execute(
            "INSERT INTO events VALUES(?,?,?,?,?,?)",
            (bad.id, "alpha", str(bad.date), 1, "x", bad.model_dump_json()),
        )
    catalogue.commit_issuer("alpha", [], run_id="r1", authoritative=False)
    assert catalogue.events() == []


PAGE = (
    "February 18| Preliminary FY 2026 results\nweek of March 15| Publication of Annual Report 2026"
)


def test_annual_report_line_does_not_move_the_results_date():
    claims = [
        ExtractClaim(type="earnings", period="2026Q4", date=date(2027, 3, 15), evidence=line)
        if "March" in line
        else ExtractClaim(type="earnings", period="2026Q4", date=date(2027, 2, 18), evidence=line)
        for line in ("March 15| Publication of Annual Report 2026", PAGE.splitlines()[0])
    ]
    result = verify_claims(claims, _source(), PAGE, today=date(2026, 12, 22))
    assert [(e.date, e.timing_issue) for e in result.events] == [(date(2027, 2, 18), None)]
    # An issuer that only publishes an annual report keeps that date.
    assert not annual_report_only(
        "March 15| Annual Report 2026", "March 15| Annual Report 2026", "2026Q4"
    )


def test_rereading_the_same_facts_creates_no_revision(library):
    _settings, catalogue = library
    day = date(2027, 2, 9)
    for run, quote in enumerate(
        ("### 9 February 2027\n\nFY 2026 results", "9 February 2027 FY results")
    ):
        catalogue.commit_issuer(
            "alpha",
            [
                _event(
                    EventType.EARNINGS, "2026Q4", day, quote, last_verified=date(2026, 12, 1 + run)
                )
            ],
            run_id=f"r{run}",
        )
    (stored,) = catalogue.events()
    assert stored["revision"] == 1
    assert stored["evidence"] == "9 February 2027 FY results"
    assert stored["last_verified"] == "2026-12-02"
    moved = _event(EventType.EARNINGS, "2026Q4", day + timedelta(days=1), "10 February 2027")
    catalogue.commit_issuer("alpha", [moved], run_id="r3")
    assert catalogue.events()[0]["revision"] == 2


@pytest.mark.parametrize(
    ("label", "key"),
    [
        ("Q3 2026", (2026, 9)),
        ("9M 2026", (2026, 9)),
        ("2026Q3", (2026, 9)),
        ("2027FQ1", (2027, 3)),
        ("H1 2026", (2026, 6)),
        ("FY 2025", (2025, 12)),
        ("2026H2", (2026, 12)),
        ("2026-12-01-conference", None),
        (None, None),
    ],
)
def test_period_spellings_resolve_to_one_report(label, key):
    assert report_key(label) == key


def _asset(url: str, category: str, period: str, published: str | None = None) -> dict:
    return {
        "id": url,
        "source_key": "alpha",
        "event_id": None,
        "url": f"https://ir.alpha.example/{url}",
        "category": category,
        "title": url,
        "period": period,
        "published_date": published,
        "evidence": url,
        "evidence_url": "https://ir.alpha.example/results",
        "first_seen": "2026-11-05T08:00:00+00:00",
    }


def test_results_event_shows_the_issuers_own_documents(library):
    settings, catalogue = library
    day = datetime.now(timezone.utc).date() - timedelta(days=3)
    catalogue.commit_issuer(
        "alpha",
        [_event(EventType.EARNINGS, "2026Q3", day, "results", status=EventStatus.PAST)],
        run_id="r1",
    )
    for asset in (
        _asset("release.pdf", "results_release", "9M 2026", str(day)),
        _asset("slides.pdf", "presentation", "Q3 2026"),
        _asset("old.pdf", "results_release", "Q3 2025"),
        _asset("early.pdf", "results_release", "Q3 2026", str(day - timedelta(days=40))),
    ):
        catalogue.put_ir_asset(asset)
    (event,) = open_service(settings, person="owner").recent(days=14)["events"]
    assert [(d["role"], d["title"]) for d in event["documents"]] == [
        ("release", "release.pdf"),
        ("presentation", "slides.pdf"),
    ]


def test_alerts_ignore_documents_harvested_for_old_results():
    today = date(2026, 12, 22)
    assert published_recently({"date": "2026-12-20"}, today)
    assert not published_recently({"date": "2026-10-28"}, today)
    assert not published_recently({"date": "2027-01-28"}, today)


def test_dividend_ids_from_the_calendar_can_be_looked_up(library, monkeypatch):
    settings, _catalogue = library
    service = open_service(settings, person="owner")
    projected = {
        "id": "dividend-decl:alpha:1:pay",
        "issuer_key": "alpha",
        "type": "dividend",
        "date": "2027-01-25",
    }
    monkeypatch.setattr(
        type(service), "_merged_dividend_events", lambda self, base, **_kw: [*base, projected]
    )
    result = service.get_events(["dividend-decl:alpha:1:pay", "earnings:alpha:none"])
    assert [e["id"] for e in result["events"]] == ["dividend-decl:alpha:1:pay"]
    assert result["not_found"] == ["earnings:alpha:none"]


def _bars(closes: dict[str, float]) -> list[dict]:
    return [
        {"trade_date": d, "tr_close": c, "split_close": c, "close_raw": c}
        for d, c in closes.items()
    ]


BARS = _bars({"2026-12-16": 100.0, "2026-12-17": 110.0, "2026-12-18": 99.0})
CALL = {
    "id": "earnings-call:alpha:Q1",
    "issuer_key": "alpha",
    "type": "earnings-call",
    "period": "Q1",
    "date": "2026-12-17",
    "release_time": "14:30",
    "release_tz": "America/Denver",
}
RELEASE = {
    "id": "e1",
    "issuer_key": "alpha",
    "type": "earnings",
    "period": "Q1",
    "date": "2026-12-17",
}


@pytest.mark.parametrize(
    ("event", "filed_at", "with_call", "timing", "move"),
    [
        # Accepted 16:02 New York, call 16:30 New York: the move is the next session alone.
        ({}, "2026-12-17T21:02:00+00:00", True, "AMC", -10.0),
        ({}, "2026-12-17T21:02:00+00:00", False, "uncertain", -1.0),
        ({}, "2026-12-17T11:45:00+00:00", False, "BMO", 10.0),
        # 14:30 in Denver is after the New York close, not midday.
        ({"release_time": "14:30", "release_tz": "America/Denver"}, "", False, "AMC", -10.0),
        ({}, "", True, "uncertain", -1.0),
    ],
)
def test_price_reaction_uses_the_session_the_market_could_react_in(
    event, filed_at, with_call, timing, move
):
    events = [{**RELEASE, **event}, *([CALL] if with_call else [])]
    (reaction,), _avg = compute_earnings_reactions(
        BARS, events, exchange="XNYS", release_times={"e1": filed_at}
    )
    assert (reaction["timing"], reaction["move_1d_pct"]) == (timing, pytest.approx(move))


def test_tentative_dates_are_not_labelled_as_confirmed(library):
    settings, catalogue = library
    day = datetime.now(timezone.utc).date() + timedelta(days=20)
    catalogue.commit_issuer(
        "alpha",
        [_event(EventType.EARNINGS, "2026Q4", day, "results", date_precision="tentative")],
        run_id="r1",
    )
    (event,) = open_service(settings, person="owner").upcoming(days=60)["events"]
    assert event["certainty"] == "Issuer date, not final"
    assert json.dumps(event)


# Regressions from the independent review of the first version of these rules.


def test_annual_report_with_results_wording_is_the_results_date():
    page = (
        "February 12, 2026 | Full year 2025 results\n"
        "March 15, 2027 | Annual report 2026 and earnings release"
    )
    line = page.splitlines()[1]
    claim = ExtractClaim(type="earnings", period="2026Q4", date=date(2027, 3, 15), evidence=line)
    result = verify_claims([claim], _source(), page, today=date(2026, 12, 22))
    assert [e.date for e in result.events] == [date(2027, 3, 15)]
    # Last year's results line does not date this year's results either.
    assert not annual_report_only("March 15, 2027 | Annual report 2026", page, "2026Q4")


def test_dividend_date_in_a_spelling_the_check_cannot_locate_is_kept(library):
    _settings, catalogue = library
    quote = (
        "The Board of Directors declared a quarterly cash dividend of $0.50 per share on the "
        "common stock, payable on 01/15/2027 to all shareholders of record at the close of "
        "business on 12/28/2026, as stated in the company's announcement."
    )
    assert states_dividend_date(date(2027, 1, 15), quote)
    event = _event(EventType.DIVIDEND, "2027-01-dividend", date(2027, 1, 15), quote)
    catalogue.commit_issuer("alpha", [event], run_id="r1")
    catalogue.commit_issuer("alpha", [], run_id="r2", authoritative=False)
    assert [e["id"] for e in catalogue.events()] == [event.id]


@pytest.mark.parametrize(
    "label", ["FY2026 Q3", "Q3 FY2026", "FY 2026 9M", "3Q FY2026", "FY2026 3Q"]
)
def test_fiscal_year_prefix_does_not_turn_a_quarter_into_a_year(label):
    assert report_key(label) == (2026, 9)


def test_release_is_placed_on_the_venues_own_calendar_day():
    # 06:00 on 17 December in Hong Kong is 17:00 on 16 December in New York.
    event = {**RELEASE, "release_time": "06:00", "release_tz": "Asia/Hong_Kong"}
    (reaction,), _avg = compute_earnings_reactions(BARS, [event], exchange="XNYS")
    assert (reaction["timing"], reaction["move_1d_pct"]) == ("AMC", pytest.approx(10.0))


def test_a_changed_disputed_time_is_a_visible_change():
    from earnings_watch.store.database import event_fingerprint

    def doc(time: str, quote: str) -> dict:
        dispute = {"kind": "publication", "release_time": time, "release_tz": "Europe/Berlin"}
        return {"date": "2027-01-28", "timing_disputes": [{**dispute, "evidence": quote}]}

    assert event_fingerprint(doc("10:00", "a")) == event_fingerprint(doc("10:00", "b"))
    assert event_fingerprint(doc("10:00", "a")) != event_fingerprint(doc("11:00", "a"))


def test_the_same_file_found_twice_is_not_a_follow_up(library):
    from earnings_watch.notify import _one_per_file

    stored = {"id": "a", "event_id": "e", "url": "https://www.ir.alpha.example/q3.pdf"}
    harvested = {"id": "b", "event_id": "e", "url": "https://ir.alpha.example/q3.pdf/"}
    other = {"id": "c", "event_id": "e", "url": "https://ir.alpha.example/q3.pdf?lang=de"}
    tracked = {"id": "d", "event_id": "e", "url": "https://ir.alpha.example/q3.pdf?utm_source=ir"}
    assert [d["id"] for d in _one_per_file([stored, harvested, tracked, other])] == ["a", "c"]
    mirror = {"id": "m", "event_id": "e", "url": "https://cdn.example/x", "sha256": "f00"}
    assert len(_one_per_file([{**stored, "sha256": "f00"}, mirror])) == 1
    # The role that triggers the alert survives the merge.
    (merged,) = _one_per_file([{**stored, "role": "filing"}, {**harvested, "role": "release"}])
    assert merged["role"] == "release"


def test_undecided_wording_elsewhere_does_not_delete_a_stated_dividend():
    quote = (
        "The Board declared a quarterly cash dividend of $0.50 per share on the common stock, "
        "payable on 01/15/2027 to shareholders of record at the close of business on 12/28/2026. "
        "The date of the annual meeting will be announced at a later date."
    )
    assert states_dividend_date(date(2027, 1, 15), quote)


@pytest.mark.parametrize(
    ("other_line", "only_report"),
    [
        ("August 5, 2026 | Preliminary H1 2026 results", False),
        ("February 18 | FY2026 results", True),
    ],
)
def test_only_full_year_results_make_the_annual_report_secondary(other_line, only_report):
    line = "March 15, 2027 | Annual report 2026"
    assert annual_report_only(line, f"{other_line}\n{line}", "2026Q4") is only_report


def test_a_clock_outranks_a_home_market_hint():
    event = {**RELEASE, "release_time": "06:00", "release_tz": "Asia/Hong_Kong"}
    event["time_hint"] = "BMO"
    (reaction,), _avg = compute_earnings_reactions(BARS, [event], exchange="XNYS")
    assert (reaction["timing"], reaction["move_1d_pct"]) == ("AMC", pytest.approx(10.0))


def _filing(form: str, family: str, filed: str, covers: str | None = None, **more: str) -> dict:
    return {
        "document_id": f"{form}-{filed}",
        "source_key": "acme",
        "form_type": form,
        "form_family": family,
        "filing_date": filed,
        "period_end": filed,
        "covers": covers,
        "source_url": f"https://example.com/{form}/{filed}",
    } | more


def _filed(event: dict, filings: list[dict], *linked: dict) -> list[tuple[str, str]]:
    from earnings_watch.engine.result_links import filed_result_documents

    base = {"id": "e", "issuer_key": "acme", "type": "earnings"}
    return [(d["role"], d["id"]) for d in filed_result_documents([base | event], filings, linked)]


def test_the_regulators_copy_fills_in_a_missing_release_and_report() -> None:
    event = {"period": "2027FQ1", "date": "2026-11-02"}
    filings = [
        _filing("8-K EX-99.1", "results_release", "2026-11-02"),
        _filing("8-K EX-99.2", "results_release", "2026-11-02"),
        _filing("8-K EX-99.1", "results_release", "2026-08-11"),
        _filing("10-Q", "quarterly_report", "2026-11-03", "2027Q1"),
        _filing("10-Q", "quarterly_report", "2026-11-03", "2027Q1", source_key="other"),
        _filing("10-Q", "quarterly_report", "undated"),
    ]
    release, report = ("release", "8-K EX-99.1-2026-11-02"), ("filing", "10-Q-2026-11-03")
    assert _filed(event, filings) == [release, report]
    known = {"event_id": "e", "role": "release", "url": "https://example.com/r", "verified": True}
    assert _filed(event, filings, known) == [report]
    # An unconfirmed link does not count as having the document.
    assert _filed(event, filings, known | {"verified": False}) == [release, report]
    assert not _filed(event | {"type": "agm"}, filings)


def test_a_filed_document_must_cover_the_period_of_the_results() -> None:
    late_year = [
        _filing("10-K", "annual_report", "2026-04-15", "2025FY"),
        _filing("10-Q", "quarterly_report", "2026-05-08", "2026Q1"),
    ]
    assert _filed({"period": "FY 2025", "date": "2026-04-14"}, late_year) == [
        ("filing", "10-K-2026-04-15")
    ]
    assert not _filed({"period": "FY 2025", "date": "2026-04-14"}, late_year[1:])
    same_day = [
        _filing("6-K", "results_release", "2026-04-29", "2025FY"),
        _filing("6-K", "results_release", "2026-04-30", "2026Q1"),
    ]
    quarter = {"period": "Q1 2026", "date": "2026-04-29"}
    assert _filed(quarter, same_day) == [("release", "6-K-2026-04-30")]
    assert not _filed(quarter, [_filing("6-K", "results_release", "2026-04-29")])


def test_an_exhibit_that_could_belong_to_two_results_is_left_out() -> None:
    from earnings_watch.engine.result_links import filed_result_documents

    base = {"issuer_key": "acme", "type": "earnings"}
    on_time = base | {"id": "q3", "period": "Q3 2026", "date": "2026-11-09"}
    exhibits = [
        _filing("8-K EX-99.1", "results_release", "2026-11-09"),
        _filing("8-K EX-99.1", "results_release", "2026-11-10"),
    ]
    for day in ("2026-11-06", "2026-11-08"):  # Also across a weekend.
        late = base | {"id": "q2", "period": "Q2 2026", "date": day}
        assert not filed_result_documents([late, on_time], exhibits, [])
    assert len(filed_result_documents([on_time], exhibits, [])) == 1


def test_the_filed_period_comes_from_a_stated_period_end(tmp_path) -> None:
    from filings_library.models import CompanyTarget
    from filings_library.store import FilingsStore

    path = tmp_path / "f.sqlite3"
    store = FilingsStore(path)
    store.upsert_company(
        CompanyTarget(
            source_key="acme",
            ticker="ACME",
            name="Acme",
            fy_end_month=6,
            period_scheme="fiscal-q",
        )
    )
    for identifier, end in (("a", "2026-09-26"), ("b", "2026-11-03")):
        store.conn.execute(
            "INSERT INTO documents (document_id, source_key, adapter, external_id, form_type, "
            "form_family, title, filing_date, period_end, source_url, source_sha256, "
            "source_mime, source_bytes, created_at) VALUES "
            "(?, 'acme', 'sec_edgar', ?, '10-Q', 'quarterly_report', '10-Q', '2026-11-03', ?, "
            "'https://example.com/q', 'x', 'text/html', 1, '')",
            (identifier, identifier, end),
        )
    store.conn.commit()
    store.close()
    rows = FilingsStore.read_result_filings_readonly(path, ["acme"], since="2026-01-01")
    assert {r["document_id"]: r["covers"] for r in rows} == {"a": "2027Q1", "b": None}
