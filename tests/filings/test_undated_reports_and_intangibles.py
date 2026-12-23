"""Reports without a publication date, and intangible assets under their own names."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from filings_library.cas import ContentAddressedStore
from filings_library.esef_facts import parse_esef_xbrl_json
from filings_library.financials import (
    compute_bank_valuation,
    extract_bank_equity_bridge_from_bs_tree,
)
from filings_library.models import (
    CompanyTarget,
    DocumentRecord,
    ExtractedSection,
    FormFamily,
    SourceAdapter,
)
from filings_library.pdf_statements import (
    extract_pdf_statement_tree,
    sync_pdf_statement_trees_for_company,
)
from filings_library.periods import iso_date_to_fiscal_period
from filings_library.store import FilingsStore

BALANCE_SHEET = """<!-- page: 10 -->
Example Bank and its Controlled Entities
Consolidated Statement of Financial Position
As at 31 December {year}
                                                        31 December   31 December
                                                               {year}          {before}
                                                              €'000         €'000
Current assets
Cash and cash equivalents                                    80,000        70,000
Trade receivables                                           120,000       110,000
Total current assets                                        200,000       180,000
Non-current assets
Property, plant and equipment                               600,000       570,000
Total non-current assets                                    600,000       570,000
Total assets                                                800,000       750,000
Current liabilities
Trade payables                                              100,000        90,000
Total current liabilities                                   100,000        90,000
Non-current liabilities
Borrowings                                                  300,000       295,000
Total non-current liabilities                               300,000       295,000
Total liabilities                                           400,000       385,000
Net assets                                                  400,000       365,000
Equity
Total equity                                                400,000       365,000
"""
COMPANY = CompanyTarget(source_key="bank", ticker="BNK", name="Example Bank")


def _report(store: FilingsStore, name: str, *, year: int, filed: str, period: str | None) -> None:
    store.upsert_document(
        DocumentRecord(
            document_id=name,
            source_key="bank",
            adapter=SourceAdapter.EARNINGS_WATCH,
            external_id=name,
            form_type="annual_report",
            form_family=FormFamily.ANNUAL_REPORT,
            title="Annual Report",
            filing_date=filed,
            period_end=period,
            language="en",
            source_url=f"https://example.com/{name}.pdf",
            source_sha256="c" * 64,
            source_mime="application/pdf",
            source_bytes=10,
            converter_id="pdf",
            converter_version="1",
            markdown_sha256="d" * 64,
        )
    )
    text = BALANCE_SHEET.format(year=year, before=year - 1)
    store.replace_sections(
        name, [ExtractedSection(locator="page:10", title="", ordinal=0, markdown=text)]
    )


def _tree(store: FilingsStore, cas: ContentAddressedStore, name: str) -> dict[str, Any] | None:
    row = store.get_filing_statement_tree(name)
    return None if row is None else json.loads(cas.get_bytes(row["tree_sha256"]))


@pytest.fixture
def library(tmp_path: Path) -> Any:
    store = FilingsStore(tmp_path / "f.sqlite3")
    store.upsert_company(COMPANY)
    yield store, ContentAddressedStore(tmp_path)
    store.close()


def test_a_report_without_a_date_is_read_by_its_period(library) -> None:
    store, cas = library
    _report(store, "a", year=2025, filed="undated", period="2025FY")
    assert sync_pdf_statement_trees_for_company(COMPANY, store, cas) == 1
    tree = _tree(store, cas, "a")
    assert tree is not None
    assert (tree["period_end"], tree["filing_date"]) == ("2025-12-31", "")
    assert sync_pdf_statement_trees_for_company(COMPANY, store, cas) == 0, "read once"


def test_columns_after_the_stated_period_are_not_believed(library) -> None:
    store, cas = library
    # The label says 2024; the table's 2025 column contradicts it and is left out.
    _report(store, "a", year=2025, filed="undated", period="2024FY")
    sync_pdf_statement_trees_for_company(COMPANY, store, cas)
    tree = _tree(store, cas, "a")
    ends = {
        value["end"]
        for row in (tree or {"statements": {"bs": {"rows": []}}})["statements"]["bs"]["rows"]
        for value in row.get("values") or ()
    }
    assert ends <= {"2024-12-31"}


@pytest.mark.parametrize("period", [None, "2099FY"])
def test_without_a_date_or_a_past_period_it_stays_unread(library, period) -> None:
    store, cas = library
    _report(store, "a", year=2025, filed="undated", period=period)
    assert sync_pdf_statement_trees_for_company(COMPANY, store, cas) == 0
    assert "pdf_statements:quarantined_invalid_period_date" in store.get_document_warnings("a")


def test_old_undated_reports_do_not_crowd_out_new_ones(library) -> None:
    store, cas = library
    for index, year in enumerate(range(2010, 2018)):
        _report(store, f"{index}old", year=year, filed="undated", period=f"{year}FY")
    _report(store, "new", year=2025, filed="2026-03-01", period="2025-12-31")
    sync_pdf_statement_trees_for_company(COMPANY, store, cas, max_filings=1)
    assert _tree(store, cas, "new") is not None


# ---- intangible assets -------------------------------------------------------------------------


def _bridge(*lines: tuple[str, str, float]) -> dict[str, Any]:
    rows = [
        ("ifrs-full:EquityAttributableToOwnersOfParent", "Equity of owners", 1000.0),
        ("ifrs-full:Equity", "Total equity", 1000.0),
        *lines,
    ]
    return extract_bank_equity_bridge_from_bs_tree(
        {
            "has_as_reported": True,
            "periods": ["FY2025"],
            "unit": "EUR",
            "rows": [
                {"concept": c, "label": label, "values": {"FY2025": {"val": value}}}
                for c, label, value in rows
            ],
        }
    )["FY2025"]


@pytest.mark.parametrize(
    ("lines", "intangibles"),
    [
        # One line for everything, with its part below it.
        (
            [
                ("ifrs-full:IntangibleAssetsAndGoodwill", "Intangible assets and goodwill", 90.0),
                ("ext:OfWhichGoodwill", "of which goodwill", 40.0),
            ],
            90.0,
        ),
        # Goodwill beside the other intangibles, which are labelled plainly.
        (
            [
                ("ifrs-full:IntangibleAssetsOtherThanGoodwill", "Intangible assets", 60.0),
                ("ifrs-full:Goodwill", "Goodwill", 41.0),
            ],
            101.0,
        ),
        # Software is the only intangible line.
        ([("ifrs-full:ComputerSoftware", "Computer software", 71.0)], 71.0),
        # Goodwill and an own-named line in another language.
        (
            [
                ("ifrs-full:Goodwill", "Goodwill", 12.0),
                ("ext:SoftwareUndAndereImmaterielleVermoegenswerte", "Software und andere", 19.0),
            ],
            31.0,
        ),
        # Software is a part of the intangibles line above it, and a line of its own before one.
        (
            [
                ("ifrs-full:Goodwill", "Goodwill", 10.0),
                ("ext:OtherIntangibles", "Other intangible assets", 90.0),
                ("ifrs-full:ComputerSoftware", "Computer software", 60.0),
            ],
            100.0,
        ),
        (
            [
                ("ifrs-full:ComputerSoftware", "Computer software", 60.0),
                ("ext:OtherIntangibles", "Other intangible assets", 30.0),
            ],
            90.0,
        ),
        # It cannot be a part of a line smaller than itself.
        (
            [
                ("ifrs-full:Goodwill", "Goodwill", 10.0),
                ("ext:OtherIntangibles", "Other intangible assets", 30.0),
                ("ifrs-full:ComputerSoftware", "Computer software", 60.0),
            ],
            100.0,
        ),
        # A total of the others leaves goodwill out; a total of all does not.
        (
            [
                ("ifrs-full:Goodwill", "Goodwill", 10.0),
                ("ext:TotalOther", "Total other intangible assets", 90.0),
            ],
            100.0,
        ),
        (
            [
                ("ifrs-full:Goodwill", "Goodwill", 10.0),
                ("ext:Total", "Total intangible assets", 100.0),
            ],
            100.0,
        ),
        (
            [
                ("ifrs-full:Goodwill", "Goodwill", 10.0),
                ("ext:OtherIntangibles", "Other intangible assets", 90.0),
                ("ext:Total", "Total goodwill and other intangible assets", 100.0),
            ],
            100.0,
        ),
        (
            [
                ("ifrs-full:Goodwill", "Goodwill", 5.0),
                ("ifrs-full:ComputerSoftware", "Software", 10.0),
                ("ext:OtherIntangibles", "Other intangible assets", 90.0),
                ("ext:TotalOther", "Total other intangible assets", 100.0),
            ],
            105.0,
        ),
        # Taxes on intangibles are no intangibles.
        (
            [
                ("ifrs-full:Goodwill", "Goodwill", 12.0),
                ("ext:Dtl", "Deferred tax on intangible assets", 5.0),
            ],
            12.0,
        ),
    ],
)
def test_intangibles_are_counted_once_and_in_full(lines, intangibles) -> None:
    bridge = _bridge(*lines)
    assert bridge["intangibles"] == intangibles
    assert bridge["tangible_book_value"] == 1000.0 - intangibles


def test_a_line_shared_with_buildings_says_nothing_about_intangibles() -> None:
    shared = "databook:bs:assets:property-equipment-and-intangible-assets"
    bridge = _bridge(
        (shared, "Property, equipment and intangible assets", 182.0),
        (f"{shared}__assets-owned", "Assets owned", 172.0),
        (f"{shared}__rights-of-use", "Rights of use acquired under leases", 10.0),
    )
    assert bridge["intangibles"] is None and bridge["tangible_book_value"] is None


def test_unknown_intangibles_leave_tangible_book_unknown() -> None:
    bridge = _bridge()
    assert bridge["book_value"] == 1000.0
    assert bridge["intangibles"] is None and bridge["tangible_book_value"] is None
    value = compute_bank_valuation(
        {"template": "bank", "currency": "EUR", **bridge}, market_cap=900.0, market_currency="EUR"
    )
    assert value is not None and value["p_to_bv"] == 0.9 and value["p_to_tbv"] is None


# ---- the page ----------------------------------------------------------------------------------


def test_the_page_lists_peers_apart_and_filters_the_comparison() -> None:
    app = Path(__file__).parents[2] / "src/filings_library/web_static/assets/app.js"
    script = """
import assert from "node:assert/strict";
globalThis.window = { location: { origin: "http://localhost", pathname: "/filings", search: "" }, addEventListener: () => {} };
globalThis.document = { querySelector: () => null, querySelectorAll: () => [], getElementById: () => null, addEventListener: () => {} };
const app = await import(APP);
const mine = [{ source_key: "a", is_holding: true }, { source_key: "b", is_watchlist: true }];
const peers = [{ source_key: "p", is_peer: true }];
const keys = (scope, typed = "") => app.railCompanies(mine, peers, scope, typed).map((c) => c.source_key).join();
assert.equal(keys("all"), "a,b");
assert.equal(keys("all", "typed"), "a,b,p");
assert.equal(keys("holdings", "typed"), "a");
assert.equal(keys("watchlist"), "b");
assert.equal(keys("peers"), "p");

const data = {
  banks: [
    { source_key: "a", ticker: "AAA", name: "Mine", followed: true, p_to_tbv: 1 },
    { source_key: "p", ticker: "PPP", name: "Peer", followed: false, outdated: true, p_to_tbv: null },
  ],
  medians: { p_to_tbv: 1 },
  medians_followed: { p_to_tbv: 1 },
};
const capital = { cet1_ratio_pct: 16, cet1_ratio_period_end: "2026-09-30",
  cet1_ratio_verification_status: "verified", cet1_mda_headroom_bps: 600,
  cet1_mda_headroom_verification_status: "unverified", bs_period: "FY2025" };
Object.assign(data.banks[0], capital);
const all = app.renderBankCompsPaneHtml({ data });
const card = app.renderRatiosValuationPaneHtml({ template: "bank" }, { template: "bank", ...capital });
for (const html of [all, card]) {
  assert.ok(html.includes("16.00%") && html.includes("2026-09-30 · verified"));
  assert.ok(html.includes("+600 bps") && html.includes("unverified"));
}
assert.ok(all.includes("PPP") && all.includes("Old figures") && all.includes("Followed (1)"));
const own = app.renderBankCompsPaneHtml({ data, scope: "followed" });
assert.ok(own.includes("AAA") && !own.includes("PPP") && own.includes("Median (1)"));
const noPeers = app.renderBankCompsPaneHtml({ data: { ...data, banks: [data.banks[0]] } });
assert.ok(!noPeers.includes("data-comps-scope"));
"""
    script = re.sub(r"\bAPP\b", lambda _: json.dumps(app.as_uri()), script, count=1)
    done = subprocess.run(
        ["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr


# ---- equity by its parts, as Italian banks print it --------------------------------------------


def _by_parts(*lines: tuple[str, str, float]) -> dict[str, Any]:
    return extract_bank_equity_bridge_from_bs_tree(
        {
            "has_as_reported": True,
            "periods": ["FY2025"],
            "unit": "EUR",
            "rows": [
                {"concept": c, "label": label, "values": {"FY2025": {"val": value}}}
                for c, label, value in lines
            ],
        }
    )["FY2025"]


PRINTED = [
    ("pdf:bs:main:20_equity", "20. Equity instruments held for trading", 999.0),
    ("pdf:bs:main:100_intangible_assets", "100. Intangible assets", 30.0),
    ("pdf:bs:main:of_which_goodwill", "of which: goodwill", 10.0),
    ("pdf:bs:main:120_valuation_reserves", "120. Valuation reserves", -40.0),
    ("pdf:bs:main:140_equity_instruments", "140. Equity instruments", 50.0),
    ("pdf:bs:main:150_reserves", "150. Reserves", 400.0),
    ("pdf:bs:main:155_interim_dividend", "155. Interim dividend (-)", -20.0),
    ("pdf:bs:main:160_share_premium", "160. Share premium", 5.0),
    ("pdf:bs:main:170_share_capital", "170. Share capital", 200.0),
    ("pdf:bs:main:180_treasury_shares", "180. Treasury shares (-)", -25.0),
    ("pdf:bs:main:190_minority", "190. Minority shareholders' equity (+/-)", 4.0),
    ("pdf:bs:main:200_profit", "200. Profit (Loss) of the year (+/-)", 100.0),
]
TAGGED = [
    ("ifrs-full:IntangibleAssetsAndGoodwill", "Intangible assets and goodwill", 30.0),
    ("ext:ValuationReserves", "Valuation reserves", -40.0),
    ("ext:EquityInstruments", "Equity instruments", 50.0),
    ("ext:OtherReservesOther", "Other reserves other", 400.0),
    ("ext:InterimDividends", "Interim dividends", 20.0),
    ("ifrs-full:SharePremium", "Share premium", 5.0),
    ("ifrs-full:IssuedCapital", "Share capital", 200.0),
    ("ifrs-full:TreasuryShares", "Treasury shares", 25.0),
    ("ifrs-full:NoncontrollingInterests", "Non-controlling interests", 4.0),
    (
        "ext:ProfitAndLossAttributableToOwnersOfParent",
        "Profit and loss attributable to owners of parent",
        100.0,
    ),
]


ITALIAN = [
    *TAGGED[:4],
    ("ext:AccontiSuiDividendi", "Acconti sui dividendi", -20.0),
    *TAGGED[5:-1],
    (
        "ext:UtilePerditaDiPertinenzaDellaCapogruppo",
        "Total Profit (loss), attributable to owners of parent",
        100.0,
    ),
]


@pytest.mark.parametrize("lines", [PRINTED, TAGGED, ITALIAN], ids=["printed", "tagged", "italian"])
def test_equity_by_parts_counts_profit_and_deducts_dividends(lines) -> None:
    bridge = _by_parts(*lines)
    assert bridge["book_value"] == 620.0
    assert bridge["at1_equity"] == 50.0
    assert bridge["nci"] == 4.0
    assert bridge["total_equity"] == 674.0
    assert bridge["tangible_book_value"] == 590.0


def test_the_years_profit_alone_is_no_equity() -> None:
    """A summary sheet can print a "Net equity" that leaves the profit out, on a line below."""
    with pytest.raises(KeyError):
        _by_parts(
            ("html:bs:main:net_equity", "Net equity", 900.0),
            ("html:bs:main:minority_interests", "Minority interests", 4.0),
            ("html:bs:main:profit_for_the_period", "Profit for the period", 100.0),
        )


@pytest.mark.parametrize(
    "label",
    [
        "200. Profit for the year (+/-)",
        "200. Profit (loss) of the period (+/-)",
        "200. Net income (loss) (+/-)",
        "Net income (loss)",
        "Net profit",
        "200. Profit (loss) for the year (+/\u2212)",
        "200. Profit (loss) for the year (+ / -)",
    ],
)
def test_the_years_result_counts_however_it_is_named(label) -> None:
    lines = [*PRINTED[:-1], ("databook:bs:liabilities:x", label, 100.0)]
    assert _by_parts(*lines)["book_value"] == 620.0


@pytest.mark.parametrize(
    ("beside", "book"),
    [
        # Losses recognised beside the funds, with or without a line that names them.
        ([("ext:AccumulatedOci", "Accumulated other comprehensive income", -50.0)], 990.0),
        ([], 990.0),
    ],
)
def test_shareholders_funds_beside_other_comprehensive_income(beside, book) -> None:
    bridge = _by_parts(
        ("ifrs-full:EquityAttributableToOwnersOfParent", "Shareholders' funds", 1040.0),
        *beside,
        ("ifrs-full:NoncontrollingInterests", "Non-controlling interests", 10.0),
        ("ifrs-full:Equity", "Total equity", 1000.0),
    )
    assert bridge["book_value"] == book


@pytest.mark.parametrize(
    ("concept", "label", "book"),
    [
        ("ext:AccumulatedOci", "Accumulated other comprehensive income", 990.0),
        ("ext:AdditionalEquityInstruments", "Additional equity instruments", 940.0),
        ("ext:Perpetuals", "Something nobody has a rule for", 940.0),
    ],
)
def test_an_addition_to_the_parent_line_counts_only_when_it_is_shareholders(
    concept, label, book
) -> None:
    bridge = _by_parts(
        ("ifrs-full:EquityAttributableToOwnersOfParent", "Equity of owners", 940.0),
        (concept, label, 50.0),
        ("ifrs-full:NoncontrollingInterests", "Non-controlling interests", 10.0),
        ("ifrs-full:Equity", "Total equity", 1000.0),
    )
    assert bridge["book_value"] == book


def test_other_comprehensive_income_counts_when_it_is_twice_the_minorities() -> None:
    bridge = _by_parts(
        ("ifrs-full:EquityAttributableToOwnersOfParent", "Shareholders' funds", 1040.0),
        ("ext:AccumulatedOci", "Accumulated other comprehensive income", -40.0),
        ("ifrs-full:NoncontrollingInterests", "Non-controlling interests", 20.0),
        ("ifrs-full:Equity", "Total equity", 1020.0),
    )
    assert bridge["book_value"] == 1000.0


def test_other_equity_instruments_inside_the_owners_equity_are_taken_out() -> None:
    bridge = _by_parts(
        ("ext:OtherEquityInstruments", "Other equity instruments", 70.0),
        ("ifrs-full:RetainedEarnings", "Retained earnings", 300.0),
        ("ifrs-full:EquityAttributableToOwnersOfParent", "Equity of owners", 880.0),
        ("ifrs-full:NoncontrollingInterests", "Non-controlling interests", 2.0),
        ("ifrs-full:Equity", "Total equity", 882.0),
    )
    assert (bridge["book_value"], bridge["at1_equity"]) == (810.0, 70.0)


@pytest.mark.parametrize("issued", [0.0, 55.0])
def test_spanish_banks_name_their_perpetual_bonds_on_a_line_of_their_own(issued) -> None:
    bridge = _by_parts(
        (
            "ext:InstrumentosDePatrimonioEmitidosDistintosDelCapital",
            "Instrumentos emitidos",
            issued,
        ),
        ("ifrs-full:OtherEquityInterest", "Other equity interest", 3.0),
        ("ifrs-full:NoncontrollingInterests", "Non-controlling interests", 2.0),
        ("ifrs-full:Equity", "Total equity", 700.0),
    )
    assert (bridge["book_value"], bridge["at1_equity"]) == (698.0 - issued, issued)


def test_minority_interests_in_deficit_leave_the_parent_line_alone() -> None:
    bridge = _by_parts(
        ("ifrs-full:EquityAttributableToOwnersOfParent", "Equity of owners", 1000.0),
        ("ifrs-full:NoncontrollingInterests", "Non-controlling interests", -20.0),
        ("ifrs-full:Equity", "Total equity", 980.0),
    )
    assert bridge["book_value"] == 1000.0


def test_parts_without_the_years_result_give_no_book_value() -> None:
    assert (
        extract_bank_equity_bridge_from_bs_tree(
            {
                "has_as_reported": True,
                "periods": ["FY2025"],
                "unit": "EUR",
                "rows": [
                    {"concept": c, "label": label, "values": {"FY2025": {"val": value}}}
                    for c, label, value in [*TAGGED[:-1], ("ext:Ergebnis", "Unrecognised", 100.0)]
                ],
            }
        )
        == {}
    )


def test_other_equity_instruments_are_not_ordinary_equity() -> None:
    bridge = _by_parts(
        ("pdf:bs:equity:other_equity_instruments", "Other equity instruments", 40.0),
        ("pdf:bs:equity:non_controlling_interests", "Non-controlling interests", 10.0),
        ("pdf:bs:total_equity", "TOTAL EQUITY", 1000.0),
    )
    assert (bridge["book_value"], bridge["at1_equity"]) == (950.0, 40.0)


# ---- tables whose headings mislead ------------------------------------------------------------

INCOME = """<!-- page: 40 -->
Example Bank and its Controlled Entities
Consolidated Statement of Profit or Loss
{heading}
                                                              €'000         €'000
Revenue                                                     420,800       380,200
Cost of sales                                              (310,500)     (285,100)
Gross profit                                                110,300        95,100
Operating expenses                                          (60,300)      (55,100)
Profit before tax                                            50,000        40,000
Income tax expense                                          (15,000)      (12,000)
Profit for the period                                        35,000        28,000
"""


def _extract(text: str, *, filed: str, period: str) -> dict[str, Any] | None:
    return extract_pdf_statement_tree(
        [("page:40", text)],
        document_id="d",
        source_key="bank",
        form_type="interim_report",
        form_family="interim_report",
        filing_date=filed,
        period_end=period,
    )


def test_a_table_with_an_impossible_or_repeated_column_is_dropped_whole() -> None:
    years = "                                                               {}          {}"
    good = _extract(
        INCOME.format(heading=years.format(2025, 2024)), filed="2026-02-20", period="2025-12-31"
    )
    assert good is not None and "pnl" in good["statements"]
    # Read as full years 2026 and 2025 in a report on September: the 2025 column is not a year.
    assert (
        _extract(
            INCOME.format(heading=years.format(2026, 2025)), filed="2026-11-04", period="2026-09-30"
        )
        is None
    )
    assert (
        _extract(
            INCOME.format(heading=years.format(2025, 2025)), filed="2026-02-20", period="2025-12-31"
        )
        is None
    )


@pytest.mark.parametrize("last", ["PAT                      ", "Bottom line              "])
def test_other_names_for_the_result_are_understood(last) -> None:
    text = INCOME.format(
        heading="                                                               2025          2024"
    )
    for old, new in (
        ("Gross profit ", "PPOP         "),
        ("Profit before tax ", "PBT               "),
        ("Income tax expense", "Tax expense       "),
        ("Profit for the period     ", last + " "),
    ):
        assert old in text
        text = text.replace(old, new)
    assert _extract(text, filed="2026-02-20", period="2025-12-31") is not None


def test_a_lease_note_does_not_replace_the_income_statement() -> None:
    heading = "                                                               2025          2024"
    note = f"""<!-- page: 60 -->
Example Bank and its Controlled Entities
IFRS 16 Leases
Amounts recognised in the consolidated statement of profit or loss
{heading}
                                                              €'000         €'000
Depreciation                                                  2,500         2,400
Interest expense                                                300           250
Short-term leases                                               200           150
Total                                                         3,000         2,800
"""
    tree = extract_pdf_statement_tree(
        [("page:40", INCOME.format(heading=heading)), ("page:60", note)],
        document_id="d",
        source_key="bank",
        form_type="annual_report",
        form_family="annual_report",
        filing_date="2026-02-20",
        period_end="2025-12-31",
    )
    assert tree is not None
    assert "Revenue" in [row["label"] for row in tree["statements"]["pnl"]["rows"]]


def test_what_an_earlier_version_misread_is_removed(library) -> None:
    store, cas = library
    _report(store, "a", year=2025, filed="undated", period="2025FY")
    earlier = {"source_method": "pdf_layout", "extractor_version": "pdf-layout-8", "statements": {}}
    store.replace_sections(
        "a", [ExtractedSection(locator="page:10", title="", ordinal=0, markdown="Nothing here")]
    )
    store.upsert_filing_statement_tree(
        document_id="a",
        source_key="bank",
        accession="pdf:a",
        form_type="annual_report",
        filing_date="",
        period_end="2025-12-31",
        tree_sha256=cas.put_bytes(json.dumps(earlier).encode()),
        statement_kinds=["pnl"],
    )
    sync_pdf_statement_trees_for_company(COMPANY, store, cas)
    assert store.get_filing_statement_tree("a") is None


def test_an_emissions_table_is_no_income_statement() -> None:
    table = """<!-- page: 40 -->
Example Bank and its Controlled Entities
Consolidated Statement of Profit or Loss
                                                               2025          2024
                                                              €'000         €'000
Italy                                                        16,634        17,200
Germany                                                       6,536         6,900
Scope 1 GHG emissions                                        23,170        24,100
Scope 2 GHG emissions                                       103,998       110,000
Total GHG emissions                                         127,168       134,100
"""
    assert _extract(table, filed="2026-02-20", period="2025-12-31") is None


def test_the_date_in_the_title_is_not_a_column() -> None:
    text = BALANCE_SHEET.format(year=2025, before=2025).replace(
        "31 December   31 December", "31 December       30 June"
    )
    tree = extract_pdf_statement_tree(
        [("page:10", text)],
        document_id="d",
        source_key="bank",
        form_type="interim_report",
        form_family="interim_report",
        filing_date="2026-02-19",
        period_end="2025-12-31",
        fy_end_month=6,
    )
    assert tree is not None
    cash = tree["statements"]["bs"]["rows"][1]
    assert [(v["end"], v["val"]) for v in cash["values"]] == [
        ("2025-12-31", 80_000_000.0),
        ("2025-06-30", 70_000_000.0),
    ]


@pytest.mark.parametrize(
    ("end", "scheme", "period"),
    [
        ("2026-09-30", "calendar-q", "2026Q3"),
        ("2026-03-31", "calendar-q", "2026Q1"),
        ("2026-06-30", "calendar-q", "2026H1"),
        ("2026-09-30", "half-year", "2026FY"),
    ],
)
def test_an_interim_report_on_nine_months_is_not_a_full_year(end, scheme, period) -> None:
    assert (
        iso_date_to_fiscal_period(end, form_family="interim_report", period_scheme=scheme) == period
    )


# ---- whose profit ------------------------------------------------------------------------------


def _tagged(*facts: tuple[str, str, float]) -> dict[int, float]:
    rows = [
        {
            "concept": f"ifrs-full:{concept}",
            "period": f"{year}-01-01T00:00:00/{int(year) + 1}-01-01T00:00:00",
            "unit": "EUR",
            "value": value,
            "decimals": -6,
        }
        for concept, year, value in facts
    ]
    found = parse_esef_xbrl_json(rows, source_key="bank")
    return {o["fiscal_year"]: o["value"] for o in found if o["metric_key"] == "net_income"}


def test_net_income_is_the_shareholders_part_where_it_is_tagged() -> None:
    owners, total = "ProfitLossAttributableToOwnersOfParent", "ProfitLoss"
    facts = [(owners, "2025", 60.0), (total, "2025", 70.0), (total, "2024", 50.0)]
    assert _tagged(*facts) == _tagged(*reversed(facts)) == {2025: 60.0, 2024: 50.0}
