"""Ordinary equity and the fixed asset split in the same annual filing."""

import json

import pytest

from filings_library.bank_snapshot import bank_line, stale_bank_snapshots, write_bank_snapshot
from filings_library.cas import ContentAddressedStore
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
from filings_library.service import FilingsService, StaticScopeResolver
from filings_library.store import FilingsStore

NOTE = """| (En M EUR) | 31/12/2023 | Augmentations | Diminutions | 31/12/2024 |
| --- | --- | --- | --- | --- |
| Immobilisations incorporelles | 24 | 5 | (2) | 27 |
| Dont valeurs brutes | 42 | 7 | (1) | 48 |
| Dont amortissements et dépréciations | (18) | (2) | (1) | (21) |
| Immobilisations corporelles | 150 | 0 | (2) | 148 |
| Total | 174 | 5 | (4) | 175 |
"""


@pytest.fixture
def bank(tmp_path):
    store = FilingsStore(tmp_path / "db")
    cas = ContentAddressedStore(tmp_path / "cas")
    store.upsert_company(CompanyTarget(source_key="bank", name="Test Bank", ticker="TEST"))
    end = "2024-12-31"
    store.upsert_document(
        DocumentRecord(
            document_id="annual",
            source_key="bank",
            adapter=SourceAdapter.ESEF_XBRL,
            external_id="a",
            form_type="ESEF",
            form_family=FormFamily.ANNUAL_REPORT,
            title="Annual",
            period_end=end,
            filing_date="2025-02-10",
            source_url="https://example.org/report",
            source_sha256=cas.put_bytes(b"report"),
            source_mime="application/xhtml+xml",
            source_bytes=6,
        )
    )
    meta = dict(
        document_id="annual",
        source_key="bank",
        accession="a",
        form_type="ESEF",
        filing_date="2025-02-10",
        period_end=end,
    )
    rows = [
        dict(
            concept="test:" + name,
            label=name,
            values=[dict(end=end, duration="instant", val=val * 1e6, unit="EUR")],
        )
        for name, val in [
            ("TangibleAndIntangibleFixedAssets", 175),
            ("Goodwill", 18),
            ("Equity", 400),
            ("NoncontrollingInterests", 20),
            ("OtherEquityInstruments", 30),
        ]
    ]
    tree = dict(
        **meta,
        source_method="esef_xbrl",
        form_family="annual_report",
        statements={"bs": dict(unit="EUR", rows=rows)},
    )
    store.upsert_filing_statement_tree(
        **meta, tree_sha256=cas.put_bytes(json.dumps(tree).encode()), statement_kinds=["bs"]
    )
    store.upsert_financial_observations(
        [
            dict(
                source_key="bank",
                statement="is" if key == "net_income" else "bs",
                metric_key=key,
                label="Total Equity",
                fiscal_year=2024,
                fiscal_period="FY",
                duration="annual" if key == "net_income" else "instant",
                period_end=end,
                basis="reported",
                currency="EUR",
                tier=1,
                source_method="esef_json",
                verification_status="verified",
                value=40e6 if key == "net_income" else 400e6,
                filed_date="2025-02-10",
            )
            for key in ("stockholders_equity", "tangible_equity", "net_income")
        ]
    )
    try:
        yield FilingsService(store, cas, StaticScopeResolver({}))
    finally:
        store.close()


def _read(bank):
    return bank.statements_sync({"bank"}, "bank", template="bank", periodicity="combined")


def _note(bank, text):
    bank.store.replace_sections(
        "annual", [ExtractedSection(locator="section:notes", ordinal=1, markdown=text)]
    )


def test_fixed_asset_note_matches_only_its_own_balance_sheet(bank):
    write_bank_snapshot(bank.store, "bank", bank_line(_read(bank)))
    _note(bank, NOTE)
    v = _read(bank)["valuation_inputs"]
    assert (v["book_value"], v["intangibles"], v["tangible_book_value"]) == (350e6, 45e6, 305e6)
    assert stale_bank_snapshots(bank.store, {"bank"}) == ["bank"]


@pytest.mark.parametrize(
    "text",
    [
        "",
        NOTE.replace("175", "176"),
        NOTE.replace("31/12/2024", "30/09/2024"),
        NOTE.replace("M EUR", "M USD"),
        NOTE.replace("M EUR", "k EUR"),
        NOTE.replace("27 |", "26 |"),
        NOTE
        + "\n"
        + NOTE.replace("27 |", "28 |")
        .replace("| 48 |", "| 49 |")
        .replace("148 |", "147 |")
        .replace("5 | (2) | 28", "6 | (2) | 28"),
    ],
)
def test_incomplete_or_conflicting_split_withholds_tangible_value(bank, text):
    _note(bank, text)
    out = _read(bank)
    v = out["valuation_inputs"]
    assert v["book_value"] == 350e6 and v["tangible_book_value"] is None
    assert bank_line(out)["warnings"]
    assert compute_bank_valuation(v, market_cap=500e6, market_currency="EUR")["p_to_tbv"] is None


def test_missing_tree_cannot_turn_total_equity_into_ordinary_book(bank):
    bank.store.conn.execute("DELETE FROM filing_statement_trees")
    out = _read(bank)
    assert out["valuation_inputs"]["book_value"] is None
    assert out["valuation_inputs"]["avg_roe_pct"] == 10
    assert "Reported Equity" in next(r["formula"] for r in out["ratios"] if r["key"] == "roe_pct")
    assert not any(
        r["key"] in ("book_value", "tangible_book_value") and r["values"] for r in out["ratios"]
    )


def test_other_assets_including_intangibles_are_not_a_deduction():
    rows = [
        dict(label=k, concept="pdf:bs:" + k, values={"FY2024": dict(val=v)})
        for k, v in [
            ("Total equity", 400),
            ("Goodwill", 18),
            ("Other assets (including intangible assets)", 180),
        ]
    ]
    b = extract_bank_equity_bridge_from_bs_tree(
        dict(has_as_reported=True, periods=["FY2024"], unit="GBP", rows=rows)
    )
    assert b["FY2024"]["tangible_book_value"] is None
