"""Revenue guidance: only the whole company, only the next quarter, only what is stated."""

from __future__ import annotations

import itertools
import json
from typing import Any

import pytest

from filings_library.adapters.sec_edgar import _first_ex99, parse_exhibit_types
from filings_library.guidance import add_guidance, next_quarter_revenue, verdict


@pytest.mark.parametrize(
    ("text", "low", "high"),
    [
        (
            "We expect fourth quarter 2026 total revenue to be in the range of $73-76 billion.",
            73e9,
            76e9,
        ),
        (
            "Fourth Quarter 2026 Guidance\n• Net sales are expected to be between $197.0 billion and "
            "$202.0 billion, or to grow between 9% and 12% compared with fourth quarter 2025.",
            197e9,
            202e9,
        ),
        (
            "Business Outlook\nGuidance for the fourth quarter\n| | GAAP |\n"
            "| Revenue | $68.0 billion ± $1.5 billion |",
            66.5e9,
            69.5e9,
        ),
        (
            "Outlook for the fourth quarter of fiscal 2027 is as follows:\n"
            "• Revenue is expected to be $65.0 billion, plus or minus 2%.",
            63.7e9,
            66.3e9,
        ),
        (
            "Expect fourth quarter 2027 revenue to be in the range of $950 million to $1.05 billion.",
            950e6,
            1050e6,
        ),
        (
            "Guidance for Q4\nTotal revenues are expected to grow between 30% and 34% in USD.",
            130e9,
            134e9,
        ),
        (
            "Q4 outlook\nTotal revenues are expected to grow between 30% and 34% in constant "
            "currency and USD.",
            130e9,
            134e9,
        ),
        (
            "Q4 outlook\nTotal revenues are expected to grow from 27% to 29% in constant currency and "
            "from 28% to 30% in USD.",
            128e9,
            130e9,
        ),
    ],
)
def test_usual_wordings(text: str, low: float, high: float) -> None:
    found = next_quarter_revenue(text, 3, year_ago=100e9)
    assert found is not None
    assert (found.low, found.high) == (low, high)
    assert found.quote in text


@pytest.mark.parametrize(
    "text",
    [
        "We expect fourth quarter 2026 cloud revenue to be in the range of $73-76 billion.",
        "We expect fourth quarter 2026 core sales to be in the range of $4.9 billion to $5 billion.",
        "We expect full-year 2026 total revenue to be in the range of $273-276 billion.",
        "We expect third quarter 2026 total revenue to be in the range of $73-76 billion.",
        "Total revenue was $73 billion to $76 billion in line with peers.",
        "In the fourth quarter we expect capital expenditures of $20-25 billion on revenue growth.",
        "We expect fourth quarter total revenue growth, with expenses of $20 billion to $22 billion.",
        "Q4 outlook\nTotal revenues are expected to grow between 30% and 34% in constant currency.",
        "We expect fourth quarter total revenue to be in the range of $5 billion to $50 billion.",
        "We expect fourth quarter total revenue of $73-76 billion.\n"
        "We now expect fourth quarter total revenue of $80-82 billion.",
        "",
    ],
)
def test_anything_else_is_not_guidance(text: str) -> None:
    assert next_quarter_revenue(text, 3, year_ago=100e9) is None


def test_no_combination_of_usual_sentences_yields_another_range() -> None:
    statements = (
        "We expect fourth quarter 2026 total revenue to be in the range of $73 billion to $76 billion",
        "For the fourth quarter, net sales are expected to be between $73.0 billion and $76.0 billion",
        "The Company expects Q4 revenue of $74.5 billion, plus or minus $1.5 billion",
        "Fourth quarter revenue is expected to be $74.5 billion ± $1.5 billion",
        "Fourth-quarter outlook: revenue of $73-$76 billion",
        "We are forecasting fourth-quarter 2026 revenue of $73.0 billion to $76.0 billion",
    )
    before = (
        "",
        "Revenue was $70.1 billion, up 12% year over year.",
        "Third quarter revenue exceeded the guidance range of $66 billion to $68 billion.",
        "Full year 2026 revenue is expected to be in the range of $280 billion to $290 billion.",
        "We expect fourth quarter cloud revenue of $20 billion to $21 billion.",
    )
    after = (
        ".",
        " and operating income of $20 billion to $22 billion.",
        ", compared with $60 billion to $62 billion a year ago.",
        ". We expect full year 2026 total expenses to be in the range of $116-118 billion.",
        ". For the first quarter of 2027 we expect revenue of $80 billion to $82 billion.",
    )
    for lead, statement, tail, gap in itertools.product(before, statements, after, (" ", "\n\n• ")):
        text = f"{lead}{gap}{statement}{tail}"
        found = next_quarter_revenue(text, 3, year_ago=100e9, years={2026})
        assert found is not None and (found.low, found.high) == (73e9, 76e9), text


@pytest.mark.parametrize("heading", ["", "Fourth Quarter 2026 Outlook\n"])
@pytest.mark.parametrize(
    "text",
    [
        "Third quarter revenue was within our guidance range of $66 billion to $68 billion.",
        "We expect 2026 total revenue to be in the range of $273 billion to $276 billion.",
        "In the fourth quarter of 2025, total revenue was expected to be $60 billion to $62 billion.",
        "Fourth quarter 2025 revenue is expected to be $60 billion to $62 billion.",
        "Analysts expect fourth quarter revenue of $73 billion to $76 billion.",
        "Excluding the divested business, fourth quarter revenue is expected to be $73-76 billion.",
        "Second half revenue is expected to be $140 billion to $150 billion.",
        "Data center revenue in the fourth quarter is expected to be $40 billion to $41 billion.",
        "Fourth quarter revenue is expected to grow 10% to 12% sequentially.",
        "Fourth quarter revenue is expected to grow 10% to 12% on a constant-currency basis.",
        "We expect fourth quarter revenue to be flat and adjusted EBITDA to be $700 to $800 million.",
        "Fourth quarter revenue is expected to grow 10% to 12% from Q3.",
        "Fourth quarter revenue growth is expected to be -2% to 3% year over year.",
        "We expect fourth quarter revenue growth of $200 million to $300 million.",
        "We expect fourth quarter revenue of $73 billion to $76 billion for the Cloud segment.",
        "We expect fourth quarter revenue of $73 billion to $76 billion in Canadian dollars.",
        "Revenue of $273 billion to $276 billion for the full year.",
        "Revenue of $273 billion to $276 billion, for fiscal 2026.",
        "Fourth quarter non-GAAP revenue is expected to be $73 billion to $76 billion.",
        "Fourth quarter revenue is expected to be C$73 billion to C$76 billion.",
        "Fourth quarter revenue is expected to be $73 billion to $76 billion, excluding the divestiture.",
    ],
)
def test_a_heading_never_turns_another_number_into_guidance(heading: str, text: str) -> None:
    assert next_quarter_revenue(heading + text, 3, year_ago=100e9, years={2026}) is None


@pytest.mark.parametrize(
    "heading",
    [
        "Fourth Quarter 2025 Outlook",
        "Fourth Quarter 2026 Cloud Segment Outlook",
        "Fourth Quarter 2026 Non-GAAP Outlook:",
    ],
)
def test_a_heading_for_another_year_or_part_is_no_heading(heading: str) -> None:
    statement = "Revenue is expected to be $49 billion to $51 billion."
    assert next_quarter_revenue(f"{heading}\n{statement}", 3, years={2026}) is None


def test_a_quarter_named_after_the_amount_counts() -> None:
    text = (
        "Fourth Quarter 2026 Outlook\nRevenue of $49 billion to $51 billion in the first quarter."
    )
    assert next_quarter_revenue(text, 3, years={2026}) is None


@pytest.mark.parametrize(
    "between",
    [
        "Financial Services Division",
        "Full Year 2026 Outlook",
        "Cloud segment",
        "Cloud segment:",
        "Fiscal 2027 guidance",
    ],
)
def test_a_heading_only_covers_its_own_section(between: str) -> None:
    statement = "Revenue is expected to be $49 billion to $51 billion."
    heading = "Fourth Quarter 2026 Outlook"
    assert next_quarter_revenue(f"{heading}\n{statement}", 3) is not None
    assert next_quarter_revenue(f"{heading}\nConsolidated Results:\n{statement}", 3) is not None
    assert next_quarter_revenue(f"{heading}\n{between}\n{statement}", 3) is None


@pytest.mark.parametrize(
    ("columns", "cells", "found"),
    [
        ("| Full Year 2026 | Q4 2026 |", "| $40-42 billion | $9-10 billion |", False),
        ("| Prior | Current |", "| $8-9 billion | $9-10 billion |", False),
        ("| Full Year 2026 | Q4 2026 |", "| $40-42 billion | n/a |", False),
        ("| Q4 2026 | Full Year 2026 |", "| $9-10 billion | n/a |", True),
        ("| GAAP | Non-GAAP |", "| $9-10 billion | $9-10 billion |", True),
    ],
)
def test_a_table_amount_belongs_to_its_column(columns: str, cells: str, found: bool) -> None:
    text = f"Fourth Quarter 2026 Outlook\n| {columns}\n| --- | --- | --- |\n| Revenue {cells}"
    guided = next_quarter_revenue(text, 3, years={2026})
    assert (guided is not None) is found
    if guided:
        assert (guided.low, guided.high) == (9e9, 10e9)


def test_a_heading_for_quarter_and_year_settles_nothing() -> None:
    text = "Q4 and Full Year 2026 Outlook\nRevenue is expected to be $40 billion to $42 billion."
    assert next_quarter_revenue(text, 3, years={2026}) is None


def test_verdict_counts_the_ends_as_within() -> None:
    span = {"low": 10.0, "high": 12.0}
    assert [verdict(v, span) for v in (9.9, 10.0, 12.0, 12.1)] == [
        "below",
        "within",
        "within",
        "above",
    ]


def _summary(unit: str = "USD") -> dict[str, Any]:
    return {
        "period": "2027-Q1",
        "period_end": "2026-10-02",
        "compared_with": "2026-Q1",
        "lines": [{"key": "revenue", "label": "Revenue", "unit": unit, "value": 11.0e9}],
        "revenue_history": {
            "2027-Q1": {"value": 11.0e9, "end": "2026-10-02"},
            "2026-Q4": {"value": 9.0e9, "end": "2026-07-03"},
            "2026-Q2": {"value": 3.0e9, "end": "2026-01-02"},
        },
    }


def test_a_result_meets_the_guidance_of_the_quarter_before() -> None:
    releases = {
        "2026-07-03": "Expect first quarter 2027 revenue to be in the range of $10.3 billion to $10.8 billion.",
        "2026-10-02": "Expect second quarter 2027 revenue to be in the range of $12 billion to $13 billion.",
    }
    summary = _summary()
    add_guidance(summary, lambda end: [{"document_id": f"doc-{end}", "text": releases[end]}])
    assert summary["guidance"]["verdict"] == "above"
    assert (summary["guidance"]["period"], summary["guidance"]["document_id"]) == (
        "2027-Q1",
        "doc-2026-07-03",
    )
    assert (summary["outlook"]["period"], summary["outlook"]["high"]) == ("2027-Q2", 13_000_000_000)
    assert "revenue_history" not in summary
    other = _summary("EUR")
    add_guidance(other, lambda end: [{"document_id": "d", "text": releases[end]}])
    assert set(other) == {"period", "period_end", "compared_with", "lines"}


def test_the_index_page_names_the_release_whatever_its_file_is_called() -> None:
    page = """<table class="tableFile"><tr><th>Seq</th></tr>
    <tr> <td scope="row">1</td> <td scope="row">8-K</td>
      <td scope="row"><a href="/ix?doc=/x/acme-20261117.htm">acme-20261117.htm</a> <span>iXBRL</span></td>
      <td scope="row">8-K</td> <td scope="row">26811</td> </tr>
    <tr class="evenRow"> <td scope="row">2</td> <td scope="row">COMMENTARY</td>
      <td scope="row"><a href="/x/q3cfo.htm">q3cfo.htm</a></td> <td scope="row">EX-99.2</td></tr>
    <tr> <td scope="row">3</td> <td scope="row">PRESS RELEASE</td>
      <td scope="row"><a href="/x/q3pr.htm">q3pr.htm</a></td> <td scope="row">EX-99.1</td></tr>
    <tr> <td scope="row">4</td> <td>LOGO</td> <td><a href="/x/l.jpg">l.jpg</a></td> <td>GRAPHIC</td></tr>
    </table>"""
    types = parse_exhibit_types(page)
    assert types == {"q3cfo.htm": "EX-99.2", "q3pr.htm": "EX-99.1"}
    assert _first_ex99(types) == "q3pr.htm"
    assert _first_ex99({"../evil.htm": "EX-99.1"}) is None
    assert _first_ex99({}) is None


def test_the_card_states_the_verdict_and_the_outlook() -> None:
    from test_web_frontend import _run_node

    results = _summary() | {
        "guidance": {
            "low": 10.3e9,
            "high": 10.8e9,
            "verdict": "above",
            "quote": 'Expect "<b>" revenue',
            "document_id": "doc-1",
        },
        "outlook": {
            "period": "2027-Q2",
            "low": 12e9,
            "high": 13e9,
            "quote": "q",
            "document_id": "doc-2",
        },
    }
    _run_node(
        f"""
        const html = app.renderLatestResultsHtml({json.dumps(results)});
        assert.ok(html.includes("own guidance of $10.3B to $10.8B"));
        assert.ok(html.includes('result-change pos">above'));
        assert.ok(html.includes("For 2027-Q2 the company expects revenue of $12.0B to $13.0B"));
        assert.ok(html.includes('data-jump-doc="doc-1"'));
        assert.ok(!html.includes("<b>"));
        """
    )


@pytest.mark.parametrize("adapter", ["sec_edgar", "earnings_watch"])
def test_the_newest_release_counts_whatever_way_it_arrived(tmp_path, adapter: str) -> None:
    from filings_library.cas import ContentAddressedStore
    from filings_library.models import CompanyTarget
    from filings_library.service import FilingsService, StaticScopeResolver
    from filings_library.store import FilingsStore

    store = FilingsStore(tmp_path / "f.sqlite3")
    store.upsert_company(CompanyTarget(source_key="synth", ticker="SYN", name="Synth"))
    quarters = {"2025-12-31": ("Q4", 2025), "2026-03-31": ("Q1", 2026), "2026-06-30": ("Q2", 2026)}
    for end, (quarter, year) in quarters.items():
        observation = {
            "source_key": "synth",
            "statement": "pnl",
            "metric_key": "revenue",
            "label": "Revenue",
            "fiscal_year": year,
            "fiscal_period": quarter,
            "period_end": end,
            "duration": "3M",
            "basis": "reported",
            "value": 11.0e9,
            "currency": "USD",
            "scale": 1,
            "decimals": 0,
            "document_id": "d",
            "locator": "",
            "tier": 1,
            "source_method": "sec_xbrl",
            "concept": "us-gaap:Revenues",
            "verification_status": "verified",
            "filed_date": end,
        }
        store.upsert_financial_observations([observation])
    releases = {
        "2026-04-28": "We expect second quarter 2026 revenue of $10 billion to $10.5 billion.",
        "2026-07-28": "We expect third quarter 2026 revenue of $12 billion to $13 billion.",
    }
    for filed, text in releases.items():
        store.conn.execute(
            "INSERT INTO documents (document_id, source_key, adapter, external_id, form_type, "
            "form_family, title, filing_date, source_url, source_sha256, source_mime, "
            "source_bytes, created_at) VALUES (?, 'synth', ?, ?, 'release', 'results_release', "
            "'Results', ?, 'https://example.com', 'x', 'text/html', 1, '')",
            (filed, adapter, filed, filed),
        )
        store.conn.execute(
            "INSERT INTO sections (document_id, ordinal, locator, title, markdown) "
            "VALUES (?, 0, 'section:document', '', ?)",
            (filed, text),
        )
    store.conn.commit()
    service = FilingsService(store, ContentAddressedStore(tmp_path), StaticScopeResolver({}))
    results = service.latest_results_sync({"synth"}, "synth")
    assert results is not None
    assert (results["guidance"]["verdict"], results["guidance"]["high"]) == (
        "above",
        10_500_000_000,
    )
    assert results["outlook"]["low"] == 12_000_000_000
    store.close()
