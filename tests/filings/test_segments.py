"""Segment tables come from the issuer's own structure and must reconcile with revenue."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from filings_library.cas import ContentAddressedStore
from filings_library.compact import compact_statements
from filings_library.models import CompanyTarget
from filings_library.segment_sync import read_segments, sync_segments_for_company
from filings_library.segments import parse_member_tables, parse_segment_facts, present_segments
from filings_library.store import FilingsStore

REVENUE = "RevenueFromContractWithCustomerExcludingAssessedTax"
PRODUCT, SEGMENT = "srt:ProductOrServiceAxis", "us-gaap:StatementBusinessSegmentsAxis"
CONSOLIDATION = "srt:ConsolidationItemsAxis"
Q3, FY, NINE = (
    ("2026-07-01", "2026-09-30"),
    ("2025-01-01", "2025-12-31"),
    ("2025-01-01", "2025-09-30"),
)


def _instance(
    facts: list[tuple[str, dict[str, str], tuple[str, str], float]],
    *,
    cik: str = "0000001234",
    unit: str = "USD",
) -> bytes:
    contexts, values = [], []
    for idx, (concept, members, (start, end), value) in enumerate(facts):
        dims = "".join(
            f'<xbrldi:explicitMember dimension="{axis}">{member}</xbrldi:explicitMember>'
            for axis, member in members.items()
        )
        segment = f"<segment>{dims}</segment>" if dims else ""
        contexts.append(
            f'<context id="c{idx}"><entity><identifier scheme="x">{cik}</identifier>{segment}</entity>'
            f"<period><startDate>{start}</startDate><endDate>{end}</endDate></period></context>"
        )
        values.append(f'<g:{concept} contextRef="c{idx}" unitRef="usd">{value:.0f}</g:{concept}>')
    return (
        '<xbrl xmlns="http://www.xbrl.org/2003/instance" xmlns:g="http://example.com/us-gaap" '
        'xmlns:xbrldi="http://xbrl.org/2006/xbrldi">'
        + "".join(contexts)
        + '<unit id="usd"><measure>iso4217:'
        + unit
        + "</measure></unit>"
        + "".join(values)
        + "</xbrl>"
    ).encode()


def _linkbase(*tables: list[tuple[str, str]]) -> bytes:
    links = []
    for number, arcs in enumerate(tables):
        names = list(dict.fromkeys(n for arc in arcs for n in arc))
        locs = "".join(f'<loc x:label="{n}" x:href="e.xsd#ex_{n}"/>' for n in names)
        lines = "".join(
            f'<definitionArc x:arcrole="http://xbrl.org/int/dim/arcrole/domain-member" '
            f'x:from="{parent}" x:to="{child}" order="{order}"/>'
            for order, (parent, child) in enumerate(arcs)
        )
        links.append(f'<definitionLink x:role="r{number}">{locs}{lines}</definitionLink>')
    return (
        '<linkbase xmlns="http://www.xbrl.org/2003/linkbase" xmlns:x="http://www.w3.org/1999/xlink">'
        + "".join(links)
        + "</linkbase>"
    ).encode()


def _present(facts, *tables, periodicity="quarterly", filed="2026-10-29", more=()):
    filing = {
        "filed": filed,
        "document_id": "doc-1",
        "labels": {"PillsMember": "Pills [Member]"},
        "facts": parse_segment_facts(_instance(facts)),
        "tables": parse_member_tables(_linkbase(*tables)) if tables else [],
    }
    return present_segments([filing, *more], periodicity=periodicity)


def _roles(block) -> dict[str, str]:
    return {r["key"]: r["role"] for r in block["rows"]}


def _product(member: str, value: float, period=Q3):
    return (REVENUE, {PRODUCT: f"ex:{member}"}, period, value * 1e6)


DOMAIN = "ProductsAndServicesDomain"
OK = {"ties": True, "gap": 0.0, "derived": False, "regrouped": False}


def test_nested_products_follow_the_issuers_hierarchy() -> None:
    # Pills (300) + Other (100) also equals the total: arithmetic alone would pick wrong parts.
    facts = [
        (REVENUE, {}, Q3, 400e6),
        _product("MedicineMember", 300),
        _product("PillsMember", 200),
    ]
    facts += [_product("CreamsMember", 100), _product("OtherMember", 100)]
    tree = [(DOMAIN, "MedicineMember"), ("MedicineMember", "PillsMember")]
    tree += [("MedicineMember", "CreamsMember"), (DOMAIN, "OtherMember")]
    (block,) = _present(facts, tree)["blocks"]
    assert _roles(block) == {
        "MedicineMember": "subtotal",
        "PillsMember": "part",
        "CreamsMember": "part",
        "OtherMember": "part",
    }
    assert [(r["label"], r["level"]) for r in block["rows"]] == [
        ("Medicine", 0),
        ("Pills", 1),
        ("Creams", 1),
        ("Other", 0),
    ]
    assert block["checks"]["2026Q3"] == {**OK, "ties": True}


def test_flat_table_subtotal_after_its_parts_is_not_counted_twice() -> None:
    names = {"SearchMember": 60, "VideoMember": 30, "AdvertisingMember": 90, "DevicesMember": 10}
    facts = [(REVENUE, {}, Q3, 100e6), *(_product(n, v) for n, v in names.items())]
    (block,) = _present(facts, [(DOMAIN, n) for n in names])["blocks"]
    assert _roles(block)["AdvertisingMember"] == "subtotal"
    assert block["checks"]["2026Q3"]["ties"]


def test_partial_children_are_shown_as_detail_and_not_added() -> None:
    facts = [(REVENUE, {}, Q3, 100e6), _product("CloudMember", 70), _product("AppsMember", 20)]
    facts.append(_product("HardwareMember", 30))
    tree = [(DOMAIN, "CloudMember"), ("CloudMember", "AppsMember"), (DOMAIN, "HardwareMember")]
    (block,) = _present(facts, tree)["blocks"]
    assert _roles(block)["AppsMember"] == "detail"
    assert block["checks"]["2026Q3"]["ties"]


def test_unexplained_revenue_is_reported_as_a_gap() -> None:
    facts = [(REVENUE, {}, Q3, 100e6), _product("CloudMember", 60), _product("AppsMember", 25)]
    (block,) = _present(facts)["blocks"]
    assert block["checks"]["2026Q3"] == {**OK, "ties": False, "gap": 15e6}


def test_segment_profit_reconciles_with_corporate_costs_and_has_margins() -> None:
    def segment(concept: str, member: str, value: float):
        dims = {CONSOLIDATION: "us-gaap:OperatingSegmentsMember", SEGMENT: f"ex:{member}"}
        return (concept, dims, Q3, value * 1e6)

    facts = [(REVENUE, {}, Q3, 100e6), ("OperatingIncomeLoss", {}, Q3, 25e6)]
    facts += [segment(REVENUE, "NorthMember", 80), segment(REVENUE, "SouthMember", 20)]
    facts += [segment("OperatingIncomeLoss", "NorthMember", 32)]
    facts += [segment("OperatingIncomeLoss", "SouthMember", -2)]
    corporate = {CONSOLIDATION: "us-gaap:CorporateNonSegmentMember"}
    facts.append(("OperatingIncomeLoss", corporate, Q3, -5e6))
    revenue, profit = _present(facts)["blocks"]
    assert (revenue["metric"], profit["metric"]) == ("revenue", "operating_income")
    assert profit["checks"]["2026Q3"]["ties"]
    north = profit["rows"][0]["values"]["2026Q3"]
    assert (north["val"], north["margin_pct"]) == (32e6, 40.0)
    assert _roles(profit)["CorporateNonSegmentMember"] == "reconciling"


def test_fourth_quarter_and_growth_across_filings() -> None:
    def year(period, a: float, b: float):
        return [
            (REVENUE, {}, period, (a + b) * 1e6),
            _product("AMember", a, period),
            _product("BMember", b, period),
        ]

    nine_months = {"filed": "2025-10-30", "document_id": "q3", "labels": {}, "tables": []}
    nine_months["facts"] = parse_segment_facts(_instance(year(NINE, 60, 30)))
    prior = {"filed": "2025-02-01", "document_id": "fy24", "labels": {}, "tables": []}
    prior["facts"] = parse_segment_facts(_instance(year(("2024-01-01", "2024-12-31"), 50, 50)))
    quarterly = _present(year(FY, 100, 40), filed="2026-02-01", more=[nine_months])
    (block,) = quarterly["blocks"]
    assert block["checks"]["2025Q4"]["derived"]
    assert {r["key"]: r["values"]["2025Q4"]["val"] for r in block["rows"]} == {
        "AMember": 40e6,
        "BMember": 10e6,
    }
    (annual,) = _present(year(FY, 100, 40), periodicity="annual", more=[prior])["blocks"]
    assert [r["values"]["2025FY"]["yoy_pct"] for r in annual["rows"]] == [100.0, -20.0]


@pytest.mark.asyncio
async def test_sync_reads_each_report_once_and_serves_it(tmp_path: Path) -> None:
    facts = [(REVENUE, {}, Q3, 100e6), _product("PillsMember", 60), _product("OtherMember", 40)]
    files = {
        "index.json": json.dumps(
            {"directory": {"item": [{"name": n} for n in ("e_htm.xml", "e.xsd", "e_def.xml")]}}
        ).encode(),
        "e_htm.xml": _instance(facts),
        "e_def.xml": _linkbase([(DOMAIN, "PillsMember"), (DOMAIN, "OtherMember")]),
        "e.xsd": b"<linkbase xmlns='http://www.xbrl.org/2003/linkbase'/>",
    }
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        requested.append(name)
        return httpx.Response(200, content=files[name])

    company = CompanyTarget(source_key="synth", ticker="SYN", name="Synthetic", sec_cik=1234)
    cas = ContentAddressedStore(tmp_path / "cas")
    with FilingsStore(tmp_path / "f.sqlite3") as store:
        store.upsert_company(company)
        with store.transaction():
            store.conn.execute(
                """INSERT INTO documents(document_id, source_key, adapter, external_id, form_type,
                   form_family, title, filing_date, language, source_url, source_sha256,
                   source_mime, source_bytes, refetchable, is_amendment, converter_id,
                   converter_version, markdown_sha256, created_at)
                   VALUES('d1','synth','sec_edgar','0000001234-26-000001:e.htm','10-Q',
                   'quarterly_report','10-Q','2026-10-29','en','https://www.sec.gov/x','s',
                   'text/html',1,1,0,'h','1','m','2026-10-29')"""
            )

        async def sync() -> int:
            return await sync_segments_for_company(
                company,
                store,
                cas,
                user_agent="Test test@example.com",
                transport=httpx.MockTransport(handler),
                resolver=lambda _host, _port: ["93.184.216.34"],
                min_interval_seconds=0,
            )

        assert await sync() == 1
        assert await sync() == 0
        assert requested.count("e_htm.xml") == 1
        payload = read_segments(store, cas, "synth", periodicity="quarterly")
    (block,) = payload["blocks"]
    assert block["document_ids"] == {"2026Q3": "d1"}
    assert [r["values"]["2026Q3"]["share_pct"] for r in block["rows"]] == [60.0, 40.0]
    slim = compact_statements({"rows": [], "segments": payload})
    assert slim["segments"][0]["does_not_tie"] == []


def test_segments_tab_renders_growth_nesting_and_gaps() -> None:
    from test_web_frontend import _run_node

    facts = [(REVENUE, {}, Q3, 100e6), _product("CloudMember", 60), _product("AppsMember", 25)]
    payload = json.dumps(_present(facts, [(DOMAIN, "CloudMember"), ("CloudMember", "AppsMember")]))
    _run_node(
        f"""
        const html = app.renderSegmentsPaneHtml({payload});
        assert.ok(html.includes("By product · Revenue"));
        assert.ok(html.includes("seg-nested"));
        assert.ok(html.includes("do not add up to the reported total in 2026Q3"));
        assert.ok(html.includes('data-jump-doc="doc-1"'));
        assert.ok(app.renderSegmentsPaneHtml(null).includes("no segment breakdown"));
        """
    )


def test_one_of_which_line_is_set_aside_only_on_an_exact_match() -> None:
    names = {"AmericasMember": 50, "EuropeMember": 30, "AsiaMember": 20, "HomeMember": 45}
    facts = [(REVENUE, {}, Q3, 100e6), *(_product(n, v) for n, v in names.items())]
    (block,) = _present(facts, [(DOMAIN, n) for n in names])["blocks"]
    assert _roles(block)["HomeMember"] == "detail"
    assert block["checks"]["2026Q3"]["ties"]
    facts[-1] = _product("HomeMember", 40)
    facts[1] = _product("AmericasMember", 52)
    (block,) = _present(facts, [(DOMAIN, n) for n in names])["blocks"]
    assert not block["checks"]["2026Q3"]["ties"]


def test_a_gap_never_hides_a_line_to_look_smaller() -> None:
    names = {"SoftwareMember": 60, "HardwareMember": 20, "ServicesMember": 10}
    facts = [(REVENUE, {}, Q3, 40e6), *(_product(n, v) for n, v in names.items())]
    short = [(DOMAIN, "HardwareMember"), (DOMAIN, "ServicesMember")]
    (block,) = _present(facts, [(DOMAIN, n) for n in names], short)["blocks"]
    assert len(block["rows"]) == 3


# Regressions from the second independent review.


def _filing(facts, filed: str, *tables, **instance: str) -> dict:
    return {
        "filed": filed,
        "document_id": filed,
        "labels": {},
        "facts": parse_segment_facts(_instance(facts, **instance)),
        "tables": parse_member_tables(_linkbase(*tables)) if tables else [],
    }


def test_co_registrants_in_one_filing_are_kept_apart() -> None:
    combined = _instance([(REVENUE, {}, Q3, 40e6)], cik="0000009999")
    assert parse_segment_facts(combined, cik=1234) == []
    assert len(parse_segment_facts(combined, cik=9999)) == 1


def test_contract_revenue_does_not_pass_for_total_revenue() -> None:
    facts = [("Revenues", {}, Q3, 100e6), (REVENUE, {}, Q3, 80e6)]
    facts += [_product("AMember", 50), _product("BMember", 30)]
    (block,) = _present(facts)["blocks"]
    assert block["totals"] == {"2026Q3": 100e6}
    assert block["checks"]["2026Q3"] == {**OK, "ties": False, "gap": 20e6}


def test_sum_of_segments_before_eliminations_is_not_the_total() -> None:
    def fact(value: float, **dims: str):
        axes = {"view": CONSOLIDATION, "segment": SEGMENT}
        return (REVENUE, {axes[k]: f"us-gaap:{v}" for k, v in dims.items()}, Q3, value * 1e6)

    facts = [fact(110, view="OperatingSegmentsMember"), (REVENUE, {}, Q3, 100e6)]
    facts += [fact(70, view="OperatingSegmentsMember", segment="NorthMember")]
    facts += [fact(40, view="OperatingSegmentsMember", segment="SouthMember")]
    facts += [fact(-10, view="IntersegmentEliminationMember")]
    (block,) = _present(facts)["blocks"]
    assert block["totals"] == {"2026Q3": 100e6}
    assert block["checks"]["2026Q3"]["ties"]
    assert _roles(block)["IntersegmentEliminationMember"] == "reconciling"


def test_known_children_are_never_added_to_their_parent() -> None:
    facts = [(REVENUE, {}, Q3, 100e6), _product("AMember", 65), _product("BMember", 25)]
    facts.append(_product("CMember", 10))
    tree = [(DOMAIN, "AMember"), ("AMember", "BMember"), ("AMember", "CMember")]
    (block,) = _present(facts, tree)["blocks"]
    assert _roles(block) == {"AMember": "part", "BMember": "detail", "CMember": "detail"}
    assert not block["checks"]["2026Q3"]["ties"]


def test_a_sibling_that_equals_its_neighbours_is_not_their_subtotal() -> None:
    names = {"AMember": 40, "BMember": 60, "CMember": 100}
    facts = [(REVENUE, {}, Q3, 200e6), *(_product(n, v) for n, v in names.items())]
    (block,) = _present(facts, [(DOMAIN, n) for n in names])["blocks"]
    assert set(_roles(block).values()) == {"part"}
    assert block["checks"]["2026Q3"]["ties"]


def test_trailing_year_is_not_a_fiscal_year() -> None:
    trailing = ("2025-10-01", "2026-09-30")
    facts = [(REVENUE, {}, trailing, 100e6)]
    facts += [_product("AMember", 60, trailing), _product("BMember", 40, trailing)]
    assert not _present(facts, periodicity="annual")["available"]


def _two(period, total: float, a: float, b: float):
    parts = [_product("AMember", a, period), _product("BMember", b, period)]
    return [(REVENUE, {}, period, total * 1e6), *parts]


def test_fourth_quarter_is_reconciled_on_its_own() -> None:
    nine = _filing(_two(NINE, 800, 500, 297), "2025-10-30")
    (block,) = _present(_two(FY, 1000, 600, 400), filed="2026-02-01", more=[nine])["blocks"]
    assert block["checks"]["2025Q4"] == {
        "ties": False,
        "gap": -3e6,
        "derived": True,
        "regrouped": False,
    }


def test_currencies_are_never_subtracted_or_compared() -> None:
    nine = _filing(_two(NINE, 800, 500, 300), "2025-10-30", unit="EUR")
    assert not _present(_two(FY, 1000, 600, 400), filed="2026-02-01", more=[nine])["available"]
    prior = _filing(_two(("2024-01-01", "2024-12-31"), 500, 300, 200), "2025-02-01", unit="EUR")
    (block,) = _present(_two(FY, 1000, 600, 400), periodicity="annual", more=[prior])["blocks"]
    assert block["periods"] == ["2025FY"]
    assert "yoy_pct" not in block["rows"][0]["values"]["2025FY"]


def test_an_older_grouping_is_marked() -> None:
    tree = [
        (DOMAIN, "AMember"),
        ("AMember", "XMember"),
        ("AMember", "YMember"),
        (DOMAIN, "BMember"),
    ]
    last_year = ("2025-07-01", "2025-09-30")

    def facts(period, x: float, y: float):
        return [
            *_two(period, 100, 70, 30),
            _product("XMember", x, period),
            _product("YMember", y, period),
        ]

    older = _filing(facts(last_year, 26, 20), "2025-10-30", tree)
    (block,) = _present(facts(Q3, 50, 20), tree, more=[older])["blocks"]
    assert block["checks"]["2026Q3"]["regrouped"] is False
    assert block["checks"]["2025Q3"]["regrouped"] is True


@pytest.mark.asyncio
async def test_one_unreadable_report_does_not_starve_the_others(tmp_path: Path) -> None:
    good = _instance([(REVENUE, {}, Q3, 100e6), _product("AMember", 60), _product("BMember", 40)])
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        accession, name = request.url.path.split("/")[-2:]
        requested.append(accession)
        if accession.endswith("06"):
            return httpx.Response(404)
        if name == "index.json":
            return httpx.Response(200, json={"directory": {"item": [{"name": "e_htm.xml"}]}})
        return httpx.Response(200, content=b"<broken" if accession.endswith("05") else good)

    company = CompanyTarget(source_key="synth", ticker="SYN", name="Synthetic", sec_cik=1234)
    cas = ContentAddressedStore(tmp_path / "cas")
    with FilingsStore(tmp_path / "f.sqlite3") as store:
        store.upsert_company(company)
        for number in range(1, 7):
            with store.transaction():
                store.conn.execute(
                    """INSERT INTO documents(document_id, source_key, adapter, external_id,
                       form_type, form_family, title, filing_date, language, source_url,
                       source_sha256, source_mime, source_bytes, refetchable, is_amendment,
                       converter_id, converter_version, markdown_sha256, created_at)
                       VALUES(?,'synth','sec_edgar',?,'10-Q','quarterly_report','10-Q',?,'en',
                       'https://www.sec.gov/x','s','text/html',1,1,0,'h','1','m','x')""",
                    (f"d{number}", f"0000001234-26-00000{number}:e.htm", f"2026-0{number}-01"),
                )

        async def sync() -> int:
            requested.clear()
            return await sync_segments_for_company(
                company,
                store,
                cas,
                user_agent="Test test@example.com",
                transport=httpx.MockTransport(handler),
                resolver=lambda _host, _port: ["93.184.216.34"],
                max_filings=3,
                min_interval_seconds=0,
            )

        assert await sync() == 1
        assert await sync() == 3
        assert not any(a.endswith(("05", "06")) for a in requested)
        assert await sync() == 0
        assert requested == []
