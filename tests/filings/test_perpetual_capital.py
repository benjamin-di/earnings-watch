"""Perpetual capital that only the statement of changes in equity shows is no book value."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from filings_library.cas import ContentAddressedStore
from filings_library.esef_facts import (
    extract_compact_esef_numeric_facts,
    sync_esef_json_for_company,
)
from filings_library.financials import take_out_perpetual_capital
from filings_library.models import CompanyTarget
from filings_library.store import FilingsStore

LEI = "JU1U6S0PRUNE00000000"
FXO = f"{LEI}-2025-12-31-ESEF-FR-0"
BANK = CompanyTarget(source_key="bank", ticker="B", name="B", lei=LEI)
AXIS = "ifrs-full:ComponentsOfEquityAxis"
ENDS = {"2025-12-31": "2026-01-01T00:00:00", "2024-12-31": "2025-01-01T00:00:00"}


def _fact(concept: str, value: float, end: str = "2025-12-31", **more: str) -> dict[str, Any]:
    dimensions = {"concept": concept, "period": ENDS[end], "unit": "iso4217:EUR", "entity": LEI}
    return {"value": str(value), "decimals": -6, "dimensions": {**dimensions, **more}}


def _report(member: str = "ext:UndatedSuperSubordinatedNotesMember") -> dict[str, Any]:
    facts = [
        _fact("ifrs-full:Equity", 132e9),
        _fact("ifrs-full:DepositsFromCustomers", 900e9),
        _fact("ifrs-full:Equity", 10e9, **{AXIS: member}),
        _fact("ifrs-full:Equity", 12e9, "2024-12-31", **{AXIS: member}),
        _fact("ifrs-full:IssueOfEquity", 1e9, **{AXIS: member}),
        _fact("ifrs-full:Equity", 9e9, **{AXIS: member, "ext:OtherAxis": "ext:M"}),
        _fact("ifrs-full:Equity", 100e9, **{AXIS: "ifrs-full:RetainedEarningsMember"}),
    ]
    return {"facts": {f"f{n}": fact for n, fact in enumerate(facts)}}


@pytest.mark.parametrize(
    ("member", "counts"),
    [
        ("ext:UndatedSuperSubordinatedNotesMember", True),
        ("ifrs-full:OtherEquitySecuritiesMember", True),
        ("ext:AdditionalTier1InstrumentsIncludedInEquityMember", True),
        ("ext:OtherEquityInstrumentsMember", True),
        ("ext:BeforeOtherEquityInstruments", False),
        ("ifrs-full:OtherEquityInterestMember", False),
    ],
)
def test_the_part_is_known_by_its_name(member, counts) -> None:
    kept = [
        (fact["period"][:4], fact["value"])
        for fact in extract_compact_esef_numeric_facts(_report(member))
        if fact["concept"] == "equity-part:perpetual_capital"
    ]
    assert kept == ([("2026", 10e9), ("2025", 12e9)] if counts else [])


@pytest.mark.parametrize(
    ("columns", "amount"),
    [
        ({"PerpetualNotesA": 3e9, "PerpetualNotesB": 5e9}, 8e9),
        ({"PerpetualNotesB": 5e9, "PerpetualNotesA": 3e9}, 8e9),
        ({"PerpetualA": 3e9, "OtherEquityInstruments": 8e9, "PerpetualB": 5e9}, 8e9),
        ({"AdditionalTier1": 4e9, "OtherEquityInstruments": 4e9}, 4e9),
        ({"PerpetualA": 1500e6, "PerpetualB": 1501e6}, 3001e6),
        ({"PerpetualA": 1500e6, "PerpetualB": 1501e6, "OtherEquityInstruments": 3002e6}, 3002e6),
        ({"PerpetualA": 0.0}, 0.0),
    ],
)
def test_several_series_add_up_and_their_total_counts_once(columns, amount) -> None:
    facts = [_fact("ifrs-full:Equity", v, **{AXIS: f"ext:{m}Member"}) for m, v in columns.items()]
    kept = extract_compact_esef_numeric_facts({"facts": dict(enumerate(facts))})
    assert [f["value"] for f in kept if f["concept"] == "equity-part:perpetual_capital"] == [amount]


def test_a_banks_newest_report_is_read_once_more_for_it(tmp_path: Path, monkeypatch) -> None:
    import asyncio

    monkeypatch.setattr("filings_library.esef_http.WAITS_BEFORE_REPEATING", ())
    store, cas = FilingsStore(tmp_path / "f.sqlite3"), ContentAddressedStore(tmp_path / "cas")
    store.upsert_company(BANK)
    before = [
        {"concept": f"ifrs-full:{name}", "period": ENDS["2025-12-31"], "unit": "EUR", "value": v}
        for name, v in (("Equity", 132e9), ("DepositsFromCustomers", 900e9))
    ]
    store.upsert_esef_json_cache(
        FXO,
        "bank",
        period_end="2025-12-31",
        facts_sha256=cas.put_bytes(json.dumps(before).encode()),
        fact_count=2,
    )
    asked: list[str] = []
    answers = [httpx.Response(503), httpx.Response(429), httpx.Response(200, json={"error": "x"})]

    def index(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/"):
            item = {"fxo_id": FXO, "period_end": "2025-12-31", "json_url": "/r.json"}
            return httpx.Response(200, json={"data": [{"id": "1", "attributes": item}]})
        asked.append(request.url.path)
        return answers.pop(0) if answers else httpx.Response(200, json=_report())

    def sync() -> dict[str, float]:
        asyncio.run(
            sync_esef_json_for_company(
                BANK,
                store,
                cas,
                transport=httpx.MockTransport(index),
                resolver=lambda host, port: ["93.184.216.34"],
                min_interval_seconds=0.0,
            )
        )
        return store.tagged_perpetual_capital("bank")

    assert sync() == {}, "the first pass only shows that it is a bank"
    for _refusal in range(3):
        assert sync() == {}, "an index that does not deliver costs no figure"
        figures = {o["metric_key"] for o in store.list_financial_observations("bank")}
        assert figures == {"stockholders_equity", "customer_deposits"}
    assert not answers
    assert sync() == {"2025-12-31": 10e9, "2024-12-31": 12e9}
    count = len(asked)
    assert sync() == {"2025-12-31": 10e9, "2024-12-31": 12e9}
    assert len(asked) == count
    store.close()


def test_an_answer_without_the_report_does_not_hide_the_older_ones(tmp_path: Path) -> None:
    import asyncio

    store, cas = FilingsStore(tmp_path / "f.sqlite3"), ContentAddressedStore(tmp_path / "cas")
    store.upsert_company(BANK)
    older = FXO.replace("2025", "2024")

    def index(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/"):
            items = [
                {"fxo_id": fxo, "period_end": end, "json_url": f"/{end}.json"}
                for fxo, end in ((FXO, "2025-12-31"), (older, "2024-12-31"))
            ]
            return httpx.Response(200, json={"data": [{"id": "1", "attributes": i} for i in items]})
        if "2025" in request.url.path:
            return httpx.Response(200, json={"error": "report unavailable"})
        fact = _fact("ifrs-full:Equity", 120e9, "2024-12-31")
        return httpx.Response(200, json={"facts": {"f": fact}})

    asyncio.run(
        sync_esef_json_for_company(
            BANK,
            store,
            cas,
            transport=httpx.MockTransport(index),
            resolver=lambda host, port: ["93.184.216.34"],
            min_interval_seconds=0.0,
        )
    )
    assert [o["value"] for o in store.list_financial_observations("bank")] == [120e9]
    assert store.get_esef_json_cache(FXO) is None, "asked for again next time"
    store.close()


def _row(**more: Any) -> dict[str, Any]:
    row = {
        "period_end": "2025-12-31",
        "total_equity": 132.0,
        "nci": 7.0,
        "at1_equity": 0.0,
        "book_value": 125.0,
        "tangible_book_value": 113.0,
    }
    return {**row, **more}


@pytest.mark.parametrize(
    ("row", "book", "tangible"),
    [
        (_row(), 115.0, 103.0),
        (_row(tangible_book_value=None), 115.0, None),
        (_row(at1_equity=10.0, book_value=115.0, tangible_book_value=103.0), 115.0, 103.0),
        # Taken out already, by a line that names only ordinary shareholders.
        (_row(book_value=115.0, tangible_book_value=103.0), 115.0, 103.0),
        (_row(period_end="2026-09-30"), 125.0, 113.0),
        (_row(ordinary_equity_independent=True), 125.0, 113.0),
    ],
)
def test_it_is_taken_out_of_book_value_once(row, book, tangible) -> None:
    bridge = {"FY2025": row}
    take_out_perpetual_capital(bridge, {"2025-12-31": 10.0})
    assert (bridge["FY2025"]["book_value"], bridge["FY2025"]["tangible_book_value"]) == (
        book,
        tangible,
    )


def test_a_repaid_bond_leaves_a_known_zero() -> None:
    bridge = {"FY2025": _row(at1_equity=None)}
    take_out_perpetual_capital(bridge, {"2025-12-31": 0.0})
    assert (bridge["FY2025"]["book_value"], bridge["FY2025"]["at1_equity"]) == (125.0, 0.0)
