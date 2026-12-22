"""The latest result against the year before: only like is compared with like."""

from __future__ import annotations

import json
from typing import Any

import pytest

from earnings_watch.engine.result_links import with_newer_report
from filings_library.results_summary import compare, prior_year_period, summarize_results


def _statements(
    rows: dict[str, dict[str, Any]],
    *,
    ends: dict[str, str] | None = None,
    template: str = "corporate",
    unit: str = "USD",
    **extra: Any,
) -> dict[str, Any]:
    ends = ends or {"2026-Q3": "2026-09-30", "2026-Q2": "2026-06-30", "2025-Q3": "2025-09-30"}
    shaped = []
    for key, values in rows.items():
        cells = {
            p: v if isinstance(v, dict) else {"val": v, "unit": unit, "document_id": f"doc-{p}"}
            for p, v in values.items()
        }
        shaped.append({"key": key, "label": key, "unit": unit, "values": cells})
    return {
        "template": template,
        "periods": list(ends),
        "period_meta": {p: {"period_end": e} for p, e in ends.items()},
        "rows": shaped,
        **extra,
    }


def _line(summary: dict[str, Any] | None, key: str) -> dict[str, Any]:
    assert summary is not None
    return next(line for line in summary["lines"] if line["key"] == key)


def test_newest_result_is_compared_with_the_same_quarter_a_year_earlier() -> None:
    summary = summarize_results(
        _statements({"revenue": {"2026-Q3": 120.0, "2026-Q2": 500.0, "2025-Q3": 100.0}})
    )
    assert summary is not None
    assert (summary["period"], summary["compared_with"]) == ("2026-Q3", "2025-Q3")
    line = _line(summary, "revenue")
    assert (line["value"], line["prior"], line["change_pct"]) == (120.0, 100.0, 20.0)
    assert line["document_id"] == "doc-2026-Q3"


def test_a_balance_sheet_alone_is_not_a_result() -> None:
    rows = {
        "revenue": {"2026-Q2": 5.0},
        "total_assets": {"2026-Q3": 900.0},
        "operating_cash_flow": {"2026-Q3": 4.0},
    }
    summary = summarize_results(_statements(rows))
    assert summary is not None and summary["period"] == "2026-Q2"
    assert summarize_results(_statements({"total_assets": {"2026-Q3": 900.0}})) is None


@pytest.mark.parametrize(
    ("prior_end", "compared"),
    [("2025-09-30", True), ("2025-09-27", True), ("2025-10-04", True), ("2025-06-30", False)],
)
def test_a_changed_fiscal_year_is_not_compared(prior_end: str, compared: bool) -> None:
    ends = {"2026-Q3": "2026-09-30", "2025-Q3": prior_end}
    summary = summarize_results(
        _statements({"revenue": {"2026-Q3": 2.0, "2025-Q3": 1.0}}, ends=ends)
    )
    assert summary is not None
    assert ("change_pct" in _line(summary, "revenue")) is compared
    assert summary["compared_with"] == ("2025-Q3" if compared else None)


def test_amounts_in_another_currency_are_not_compared() -> None:
    rows = {
        "revenue": {
            "2026-Q3": {"val": 2.0, "unit": "USD"},
            "2025-Q3": {"val": 1.0, "unit": "EUR"},
        }
    }
    assert "prior" not in _line(summarize_results(_statements(rows)), "revenue")


@pytest.mark.parametrize(
    ("value", "prior", "unit", "cost", "expected"),
    [
        (120.0, 100.0, "USD", False, {"change_pct": 20.0}),
        (0.0, 100.0, "USD", False, {"change_pct": -100.0}),
        (5.0, -100.0, "USD", False, {"note": "turned positive"}),
        (0.0, -5.0, "USD", False, {"note": "break-even"}),
        (-5.0, 100.0, "USD", False, {"note": "turned negative"}),
        (-50.0, -100.0, "USD", False, {"note": "less negative"}),
        (-150.0, -100.0, "USD", False, {"note": "more negative"}),
        (5.0, 0.0, "USD", False, {}),
        (-120.0, -100.0, "EUR", True, {"change_pct": 20.0}),
        (120.0, 100.0, "EUR", True, {"change_pct": 20.0}),
        (-5.0, 100.0, "EUR", True, {}),
        (0.142, 0.147, "ratio", False, {"change_pp": -0.5}),
        (31.8, 30.5, "%", False, {"change_pp": 1.3}),
    ],
)
def test_change_is_percent_points_or_words(
    value: float, prior: float, unit: str, cost: bool, expected: dict[str, Any]
) -> None:
    assert compare(value, prior, unit, cost=cost) == expected


def test_one_unconfirmed_side_makes_the_comparison_unconfirmed() -> None:
    ok, seen = (
        {"val": 2.0, "unit": "EUR", "verification_status": s} for s in ("verified", "unverified")
    )
    rows = {
        "net_interest_income": {"2026-Q3": ok, "2025-Q3": seen},
        "net_income": {"2026-Q3": ok, "2025-Q3": ok},
    }
    summary = summarize_results(_statements(rows, template="bank", unit="EUR"))
    assert _line(summary, "net_interest_income")["verification_status"] == "unverified"
    assert "verification_status" not in _line(summary, "net_income")


def test_a_margin_beyond_revenue_is_left_out() -> None:
    rows = {"revenue": {"2026-Q3": 1.0}, "operating_margin_pct": {"2026-Q3": -225.0}}
    summary = summarize_results(_statements(rows, unit="%"))
    assert summary is not None
    assert [line["key"] for line in summary["lines"]] == ["revenue"]


def _segments(
    *, ties: bool = True, regrouped: bool = False, unit: str = "USD", size: float = 1.0
) -> dict[str, Any]:
    def row(label: str, now: float, then: float, role: str = "part") -> dict[str, Any]:
        values = {"2026Q3": {"val": now * size}, "2025Q3": {"val": then * size}}
        return {"label": label, "role": role, "values": values}

    check = {"ties": ties, "gap": 0.0, "derived": False, "regrouped": regrouped}
    block = {
        "axis": "segment",
        "metric": "revenue",
        "unit": unit,
        "rows": [
            row("Cloud", 70.0, 40.0),
            row("of which AI", 30.0, 5.0, "detail"),
            row("Devices", 50.0, 60.0),
        ],
        "totals": {"2026Q3": 120.0 * size, "2025Q3": 100.0 * size},
        "checks": {"2026Q3": check, "2025Q3": check},
    }
    return {"available": True, "blocks": [block]}


def test_revenue_drivers_add_up_to_the_change() -> None:
    rows = {"revenue": {"2026-Q3": 120.0, "2025-Q3": 100.0}}
    summary = summarize_results(_statements(rows, segments=_segments()))
    assert summary is not None
    drivers = summary["revenue_drivers"]
    assert [(d["label"], d["change"]) for d in drivers["lines"]] == [
        ("Cloud", 30.0),
        ("Devices", -10.0),
    ]
    assert sum(d["change"] for d in drivers["lines"]) == drivers["total_change"] == 20.0


@pytest.mark.parametrize(
    "broken", [{"ties": False}, {"regrouped": True}, {"unit": "EUR"}, {"size": 2.0}]
)
def test_segments_that_do_not_explain_the_headline_are_left_out(broken: dict[str, Any]) -> None:
    rows = {"revenue": {"2026-Q3": 120.0, "2025-Q3": 100.0}}
    summary = summarize_results(_statements(rows, segments=_segments(**broken)))
    assert summary is not None and "revenue_drivers" not in summary


def test_prior_year_period_keeps_the_label() -> None:
    assert prior_year_period("2027-Q1") == "2026-Q1"
    assert prior_year_period("2026-H1") == "2025-H1"
    assert prior_year_period("2026-FY") is None


def test_a_later_published_report_is_named() -> None:
    results = {"period": "2026-H1", "lines": []}
    events = [
        {"type": "earnings", "period": "Q3 2026", "date": "2026-10-30", "status": "ir-confirmed"},
        {"type": "earnings", "period": "H1 2026", "date": "2026-08-01", "status": "ir-confirmed"},
        {"type": "agm", "period": "FY 2027", "date": "2026-11-30"},
    ]
    newer = with_newer_report(results, events)["newer_report"]
    assert (newer["period"], newer["date"]) == ("Q3 2026", "2026-10-30")
    assert "newer_report" not in with_newer_report(results, events[1:])


def test_web_card_shows_values_changes_and_what_is_unconfirmed() -> None:
    from test_web_frontend import _run_node

    rows = {
        "revenue": {"2026-Q3": 120e9, "2025-Q3": 100e9},
        "net_income": {
            "2026-Q3": {"val": -2e9, "unit": "USD", "verification_status": "unverified"},
            "2025-Q3": {"val": 3e9, "unit": "USD"},
        },
        "eps_diluted": {
            "2026-Q3": {"val": 25.0, "unit": "USD/shares"},
            "2025-Q3": {"val": 0.5, "unit": "USD/shares"},
        },
    }
    payload = json.dumps(summarize_results(_statements(rows, segments=_segments(size=1e9))))
    _run_node(
        f"""
        const html = app.renderLatestResultsHtml({payload});
        assert.ok(html.includes("Latest results · 2026-Q3 against 2025-Q3"));
        assert.ok(html.includes("+20.0%"));
        assert.ok(html.includes("turned negative"));
        assert.ok(html.includes("50×"));
        assert.equal(html.split("unconfirmed").length, 2);
        assert.ok(html.includes("Revenue change"));
        assert.equal(app.renderLatestResultsHtml(null), "");
        const cost = {{ period: "2026-Q3", lines: [{{ key: "loan_loss_provisions", label: "<b>", unit: "EUR", value: -1e8, change_pct: 50 }}] }};
        const costHtml = app.renderLatestResultsHtml(cost);
        assert.ok(!costHtml.includes("result-change pos"));
        assert.ok(!costHtml.includes("<b>"));
        """
    )


@pytest.mark.parametrize(
    ("event", "named"),
    [
        ({"status": "expected", "date_precision": "month"}, False),
        ({"status": "expected"}, False),
        ({"status": "ir-confirmed", "date_precision": "tentative"}, False),
        ({"status": "ir-confirmed", "date_precision": "exact"}, True),
        ({"status": "expected", "documents": [{"role": "release"}]}, True),
    ],
)
def test_an_estimated_date_is_not_a_publication(event: dict[str, Any], named: bool) -> None:
    results = {"period": "2026-H1", "lines": []}
    row = {"type": "earnings", "period": "Q3 2026", "date": "2026-10-01"} | event
    assert ("newer_report" in with_newer_report(results, [row])) is named


@pytest.mark.parametrize("label", ["Q3FY2026", "FY2026Q3", "Q3 FY2026", "9M 2026", "2026Q3"])
def test_the_same_quarter_in_another_spelling_is_not_newer(label: str) -> None:
    row = {"type": "earnings", "period": label, "date": "2026-10-30", "status": "ir-confirmed"}
    assert "newer_report" not in with_newer_report({"period": "2026-Q3", "lines": []}, [row])


def test_small_gaps_in_both_years_may_not_reverse_the_change() -> None:
    segments = _segments()
    block = segments["blocks"][0]
    block["totals"] = {"2026Q3": 1000.0, "2025Q3": 999.0}
    for row, now, then in zip(block["rows"], (600.0, 1.0, 396.0), (600.0, 1.0, 403.0), strict=True):
        row["values"] = {"2026Q3": {"val": now}, "2025Q3": {"val": then}}
    rows = {"revenue": {"2026-Q3": 1000.0, "2025-Q3": 999.0}}
    summary = summarize_results(_statements(rows, segments=segments))
    assert summary is not None and "revenue_drivers" not in summary


def test_segment_totals_near_the_headline_may_not_reverse_it() -> None:
    segments = _segments()
    block = segments["blocks"][0]
    block["totals"] = {"2026Q3": 1000.2, "2025Q3": 1000.4}
    for row, now, then in zip(block["rows"], (600.0, 1.0, 400.2), (600.1, 1.0, 400.3), strict=True):
        row["values"] = {"2026Q3": {"val": now}, "2025Q3": {"val": then}}
    rows = {"revenue": {"2026-Q3": 1000.6, "2025-Q3": 1000.0}}
    summary = summarize_results(_statements(rows, segments=segments))
    assert summary is not None and "revenue_drivers" not in summary


def test_a_renamed_segment_is_not_growth() -> None:
    segments = _segments()
    rows = segments["blocks"][0]["rows"]
    renamed = {**rows[0], "label": "Cloud and AI", "values": {"2026Q3": {"val": 70.0}}}
    rows[0]["values"] = {"2025Q3": {"val": 40.0}}
    rows.append(renamed)
    statements = _statements({"revenue": {"2026-Q3": 120.0, "2025-Q3": 100.0}}, segments=segments)
    summary = summarize_results(statements)
    assert summary is not None and "revenue_drivers" not in summary


def test_a_margin_is_only_as_good_as_its_two_lines() -> None:
    ok = {"val": 100.0, "unit": "USD", "verification_status": "verified"}
    seen = {"val": 30.0, "unit": "USD", "verification_status": "unverified"}
    rows = {
        "revenue": {"2026-Q3": ok},
        "operating_income": {"2026-Q3": seen},
        "operating_margin_pct": {"2026-Q3": {"val": 30.0, "unit": "%"}},
    }
    summary = summarize_results(_statements(rows))
    assert _line(summary, "operating_margin_pct")["verification_status"] == "unverified"
    assert "verification_status" not in _line(summary, "revenue")


def test_a_value_dated_in_another_period_is_left_out() -> None:
    rows = {
        "revenue": {"2026-Q3": 5.0, "2025-Q3": 4.0},
        "net_income": {
            "2026-Q3": {"val": 20.0, "unit": "USD", "end": "2026-07-20"},
            "2025-Q3": {"val": 10.0, "unit": "USD", "end": "2025-09-30"},
        },
    }
    summary = summarize_results(_statements(rows))
    assert summary is not None and [ln["key"] for ln in summary["lines"]] == ["revenue"]


def test_a_margin_needs_both_lines_of_the_same_period() -> None:
    stray = {"val": 30.0, "unit": "USD", "end": "2026-07-20"}
    rows = {
        "revenue": {"2026-Q3": 100.0},
        "operating_income": {"2026-Q3": stray},
        "operating_margin_pct": {"2026-Q3": {"val": 30.0, "unit": "%"}},
    }
    summary = summarize_results(_statements(rows))
    assert summary is not None and [ln["key"] for ln in summary["lines"]] == ["revenue"]


def _observation(metric: str, value: float, fy: int, fp: str, duration: str, **more: Any) -> Any:
    ends = {"Q1": "03-31", "Q2": "06-30", "H1": "06-30", "Q3": "09-30", "FY": "12-31"}
    return {
        "source_key": "synth",
        "statement": "pnl",
        "metric_key": metric,
        "label": metric,
        "fiscal_year": fy,
        "fiscal_period": fp,
        "period_end": f"{fy}-{ends[fp]}",
        "duration": duration,
        "basis": "reported",
        "value": value,
        "currency": "USD",
        "scale": 1,
        "decimals": 0,
        "document_id": "d",
        "locator": "",
        "tier": 2,
        "source_method": "pdf_tree",
        "concept": f"pdf:{metric}",
        "verification_status": "verified",
        "filed_date": f"{fy}-12-31",
    } | more


def test_derived_figures_take_the_weakest_status_of_their_inputs() -> None:
    from filings_library.financials import derive_missing_observations

    weak = {"verification_status": "unverified"}
    derived = derive_missing_observations(
        [
            _observation("revenue", 100.0, 2026, "FY", "12M"),
            _observation("revenue", 80.0, 2026, "Q3", "9M", **weak),
            _observation("operating_cash_flow", 12.0, 2026, "Q1", "3M", statement="cf"),
            _observation("capex", 8.0, 2026, "Q1", "3M", statement="cf", **weak),
            _observation("net_income", 9.0, 2026, "FY", "12M"),
            _observation("net_income", 7.0, 2026, "Q3", "9M"),
        ]
    )
    status = {(d["metric_key"], d["fiscal_period"]): d["verification_status"] for d in derived}
    assert status[("revenue", "Q4")] == "unverified"
    assert status[("free_cash_flow", "Q1")] == "unverified"
    assert status[("net_income", "Q4")] == "verified"


def test_an_operating_measure_never_replaces_a_half_year_result() -> None:
    from filings_library.financials import build_financial_statements

    kpi = {"statement": "kpi", "metric_key": "kpi:remaining_performance_obligations"}
    statements = build_financial_statements(
        [
            _observation("revenue", 80.0, 2025, "H1", "6M"),
            _observation("revenue", 100.0, 2026, "H1", "6M"),
            _observation("x", 7.0, 2026, "Q2", "instant", **kpi),
            _observation("x", 9.0, 2026, "Q3", "instant", **kpi),
        ],
        periodicity="quarterly",
    )
    assert statements["periods"] == ["2026-H1", "2025-H1"]
    summary = summarize_results(statements)
    assert summary is not None and summary["period"] == "2026-H1"
    assert _line(summary, "revenue")["change_pct"] == 25.0
    assert _line(summary, "kpi:remaining_performance_obligations")["value"] == 7.0


def _facts(concept: str, entries: list[tuple[str, float, str]]) -> dict[str, Any]:
    return {
        concept: {
            "units": {
                "USD": [
                    {"end": end, "val": val, "form": form, "filed": end, "accn": f"a-{end}"}
                    for end, val, form in entries
                ]
            }
        }
    }


def test_operating_measures_come_from_filed_tags() -> None:
    from filings_library.financials import build_financial_statements
    from filings_library.xbrl import extract_sec_observations

    spans = (
        ("2025-01-01", "2025-03-31", "10-Q"),
        ("2025-01-01", "2025-12-31", "10-K"),
        ("2026-01-01", "2026-03-31", "10-Q"),
    )
    revenue = {
        "Revenues": {
            "units": {
                "USD": [
                    {
                        "start": start,
                        "end": end,
                        "val": 10.0,
                        "form": form,
                        "filed": end,
                        "accn": f"a-{end}",
                    }
                    for start, end, form in spans
                ]
            }
        }
    }
    facts = {
        "facts": {
            "us-gaap": revenue
            | _facts(
                "RevenueRemainingPerformanceObligation",
                [
                    ("2025-03-31", 100.0, "10-Q"),
                    ("2025-10-31", 12.0, "10-K"),  # A note may add a date of its own.
                    ("2025-12-31", 150.0, "10-K"),
                    ("2026-03-31", 180.0, "10-Q"),
                ],
            )
            | _facts("PurchaseObligation", [("2025-03-31", 5.0, "10-Q")])
            | _facts(
                "PurchaseCommitmentRemainingMinimumAmountCommitted", [("2026-03-31", 50.0, "10-Q")]
            )
        }
    }
    statements = build_financial_statements(
        extract_sec_observations(facts, source_key="synth"), periodicity="quarterly"
    )
    rows = {r["key"]: r for r in statements["rows"]}
    backlog = rows["kpi:remaining_performance_obligations"]
    assert backlog["section"] == "kpi"
    # The year-end value of the annual report is the fourth-quarter value.
    assert {p: c["val"] for p, c in backlog["values"].items()} == {
        "2026-Q1": 180.0,
        "2025-Q4": 150.0,
        "2025-Q1": 100.0,
    }
    summary = summarize_results(statements)
    assert _line(summary, "kpi:remaining_performance_obligations")["change_pct"] == 80.0
    # Another tag may be another measure: shown, not compared.
    assert "prior" not in _line(summary, "kpi:purchase_commitments")


def test_an_amount_over_a_span_is_not_a_period_end_balance() -> None:
    from filings_library.xbrl import extract_sec_observations

    entry = {"start": "2026-01-01", "end": "2026-03-31", "val": 1.0, "form": "10-Q", "accn": "a"}
    entry["filed"] = "2026-04-30"
    facts = {
        "facts": {
            "us-gaap": {c: {"units": {"USD": [entry]}} for c in ("Revenues", "PurchaseObligation")}
        }
    }
    keys = {o["metric_key"] for o in extract_sec_observations(facts, source_key="synth")}
    assert keys == {"revenue"}


async def test_a_failing_summary_leaves_the_statements_standing(tmp_path, monkeypatch) -> None:
    from filings_library import service as service_module
    from filings_library.cas import ContentAddressedStore
    from filings_library.models import CompanyTarget
    from filings_library.store import FilingsStore

    store = FilingsStore(tmp_path / "f.sqlite3")
    store.upsert_company(CompanyTarget(source_key="synth", ticker="SYN", name="Synth"))
    store.upsert_financial_observations(
        [_observation("revenue", v, y, "Q3", "3M") for y, v in ((2025, 80.0), (2026, 100.0))]
    )
    service = service_module.FilingsService(
        store,
        ContentAddressedStore(tmp_path),
        service_module.StaticScopeResolver({"me": {"synth"}}),
    )

    async def ask() -> Any:
        return await service.statements("me", "synth", include_latest_results=True)

    assert _line((await ask())["latest_results"], "revenue")["change_pct"] == 25.0
    store.upsert_financial_observations([_observation("revenue", 120.0, 2026, "Q3", "3M")])
    assert _line((await ask())["latest_results"], "revenue")["change_pct"] == 50.0

    def broken(_statements: Any) -> Any:
        raise ValueError("bad")

    monkeypatch.setattr(service_module, "summarize_results", broken)
    store.upsert_financial_observations([_observation("revenue", 130.0, 2026, "Q3", "3M")])
    payload = await ask()
    assert payload["latest_results"] is None
    assert payload["has_facts"] is True
    store.close()


def test_lines_of_different_periods_are_not_combined() -> None:
    from filings_library.financials import derive_missing_observations

    derived = derive_missing_observations(
        [
            _observation("operating_cash_flow", 25.0, 2026, "Q3", "3M", statement="cf"),
            _observation("capex", 10.0, 2026, "Q3", "3M", statement="cf", period_end="2026-07-20"),
        ]
    )
    assert not [d for d in derived if d["metric_key"] == "free_cash_flow"]


def test_the_fallback_calculation_follows_the_same_rules() -> None:
    from filings_library.financials import build_financial_statements

    weak = {"statement": "cf", "verification_status": "unverified"}

    def free_cash_flow(**capex: Any) -> list[Any]:
        statements = build_financial_statements(
            [
                _observation("revenue", 100.0, 2026, "Q3", "3M"),
                _observation(
                    "operating_income", 30.0, 2026, "Q3", "3M", **weak | {"statement": "pnl"}
                ),
                _observation("operating_cash_flow", 25.0, 2026, "Q3", "3M", statement="cf"),
                _observation("capex", 10.0, 2026, "Q3", "3M", **weak | capex),
            ],
            periodicity="quarterly",
        )
        margins = [r for r in statements["derived_rows"] if r["key"] == "operating_margin_pct"]
        assert margins[0]["values"]["2026-Q3"]["verification_status"] == "unverified"
        return [
            (c["val"], c.get("verification_status"))
            for r in [*statements["rows"], *statements["derived_rows"]]
            if r["key"] == "free_cash_flow"
            for c in r["values"].values()
        ]

    assert free_cash_flow() == [(15.0, "unverified")] * 2
    assert free_cash_flow(period_end="2026-07-20") == []


def test_a_measure_takes_the_closing_date_of_its_own_period() -> None:
    from filings_library.xbrl import extract_sec_observations

    def entry(end: str, val: float, start: str | None = None, form: str = "10-K") -> Any:
        row = {"end": end, "val": val, "form": form, "filed": "2026-02-01", "accn": "a"}
        return row | ({"start": start} if start else {})

    quarter = entry("2025-09-30", 10.0, "2025-07-01", "10-Q") | {"filed": "2025-10-30"}
    tags = {
        "Revenues": [quarter, entry("2025-12-31", 40.0, "2025-01-01")],
        "PurchaseObligation": [entry("2025-09-30", 12.0), entry("2025-12-31", 103.0)],
    }

    def measure(**chosen: Any) -> list[Any]:
        facts = {"facts": {"us-gaap": {c: {"units": {"USD": e}} for c, e in chosen.items()}}}
        return [
            (o["fiscal_period"], o["value"])
            for o in extract_sec_observations(facts, source_key="synth")
            if o["metric_key"] == "kpi:purchase_commitments"
        ]

    assert measure(**tags) == [("FY", 103.0)]
    tags["Revenues"] = [quarter]
    assert measure(**tags, Assets=[entry("2025-12-31", 500.0)]) == [("FY", 103.0)]


def test_a_measure_over_a_span_keeps_its_own_period() -> None:
    from filings_library.financials import build_financial_statements

    kpi = {"statement": "kpi", "metric_key": "kpi:bookings"}

    def bookings(*observations: Any) -> dict[str, float]:
        rows = build_financial_statements(list(observations), periodicity="quarterly")["rows"]
        cells = next((r["values"] for r in rows if r["key"] == "kpi:bookings"), {})
        return {p: c["val"] for p, c in cells.items()}

    quarter = _observation("revenue", 50.0, 2026, "Q2", "3M")
    half = _observation("revenue", 90.0, 2026, "H1", "6M")
    assert bookings(quarter, _observation("x", 80.0, 2026, "H1", "6M", **kpi)) == {}
    booked = _observation("x", 40.0, 2026, "Q2", "3M", **kpi)
    assert "2026-H1" not in bookings(half, booked)
    periods = build_financial_statements([half, booked], periodicity="quarterly")
    revenue = next(r for r in periods["rows"] if r["key"] == "revenue")
    assert revenue["values"]["2026-H1"]["val"] == 90.0
    assert bookings(quarter, _observation("x", 45.0, 2026, "Q3", "3M", **kpi)) == {"2026-Q3": 45.0}
