"""Slice 1 tests: canonical financial observations, fiscal periods, derivations, and store CRUD."""

from __future__ import annotations

from pathlib import Path

from filings_library.financials import (
    build_financial_statements,
    derive_missing_observations,
    detect_template_kind,
    number_occurs_in_text,
    sanitize_filed_date,
    select_winning_observations,
)
from filings_library.models import CompanyTarget, DocumentRecord, FormFamily, SourceAdapter
from filings_library.store import SCHEMA_VERSION, FilingsStore
from filings_library.xbrl import extract_sec_observations


def test_fiscal_q_relabel_ytd_cashflow_and_q4_derivation() -> None:
    """Synthetic fiscal-q issuer (fy_end_month=1): proves Q2=2027Q2, YTD->Q2 OCF, Q4=FY-9M, CapEx."""
    facts_json = {
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "form": "10-K",
                                "start": "2025-01-27",
                                "end": "2026-01-25",
                                "val": 215_940_000_000,
                                "filed": "2026-02-26",
                                "accn": "0001-26-0001",
                            },
                            {
                                "form": "10-Q",
                                "start": "2025-01-27",
                                "end": "2025-10-26",
                                "val": 147_810_000_000,
                                "filed": "2025-11-20",
                                "accn": "0001-25-0003",
                            },
                            {
                                "form": "10-Q",
                                "start": "2026-01-26",
                                "end": "2026-04-26",
                                "val": 81_610_000_000,
                                "filed": "2026-05-28",
                                "accn": "0001-26-0002",
                            },
                            {
                                "form": "10-Q",
                                "start": "2026-04-27",
                                "end": "2026-07-26",
                                "val": 96_220_000_000,
                                "filed": "2026-08-27",
                                "accn": "0001-26-0003",
                            },
                        ]
                    }
                },
                "CostOfRevenue": {
                    "units": {
                        "USD": [
                            {
                                "form": "10-K",
                                "start": "2025-01-27",
                                "end": "2026-01-25",
                                "val": 55_940_000_000,
                                "filed": "2026-02-26",
                                "accn": "0001-26-0001",
                            }
                        ]
                    }
                },
                "NetCashProvidedByUsedInOperatingActivities": {
                    "units": {
                        "USD": [
                            {
                                "form": "10-Q",
                                "start": "2026-01-26",
                                "end": "2026-04-26",
                                "val": 50_340_000_000,
                                "filed": "2026-05-28",
                                "accn": "0001-26-0002",
                            },
                            {
                                "form": "10-Q",
                                "start": "2026-01-26",
                                "end": "2026-07-26",
                                "val": 74_420_000_000,
                                "filed": "2026-08-27",
                                "accn": "0001-26-0003",
                            },
                        ]
                    }
                },
                "PaymentsToAcquireProductiveAssets": {
                    "units": {
                        "USD": [
                            {
                                "form": "10-Q",
                                "start": "2026-01-26",
                                "end": "2026-04-26",
                                "val": 1_200_000_000,
                                "filed": "2026-05-28",
                                "accn": "0001-26-0002",
                            },
                            {
                                "form": "10-Q",
                                "start": "2026-01-26",
                                "end": "2026-07-26",
                                "val": 2_700_000_000,
                                "filed": "2026-08-27",
                                "accn": "0001-26-0003",
                            },
                        ]
                    }
                },
            }
        }
    }

    obs = extract_sec_observations(
        facts_json,
        source_key="synth-chip",
        fy_end_month=1,
        period_scheme="fiscal-q",
        doc_id_by_accn={"0001-26-0003": "doc-q2"},
    )
    stmts = build_financial_statements(obs, periodicity="combined", max_interim_periods=6)

    assert "FY2026" in stmts["periods"]
    assert "2027-Q1" in stmts["periods"]
    assert "2027-Q2" in stmts["periods"]
    assert "2026-Q3" not in stmts["periods"]  # 2026-07-26 must NOT be mislabeled 2026-Q3

    rows_by_key = {r["key"]: r for r in stmts["rows"]}
    assert rows_by_key["revenue"]["values"]["2027-Q2"]["val"] == 96_220_000_000
    assert rows_by_key["revenue"]["values"]["2027-Q2"]["document_id"] == "doc-q2"
    # Derived Q4 from FY - 9M
    q_stmts = build_financial_statements(obs, periodicity="quarterly", max_periods=8)
    q_by_key = {r["key"]: r for r in q_stmts["rows"]}
    assert q_by_key["revenue"]["values"]["2026-Q4"]["val"] == 68_130_000_000
    assert q_by_key["revenue"]["values"]["2026-Q4"]["basis"] == "derived"
    # Derived standalone Q2 OCF = 74.42B - 50.34B = 24.08B
    assert q_by_key["operating_cash_flow"]["values"]["2027-Q2"]["val"] == 24_080_000_000
    assert q_by_key["operating_cash_flow"]["values"]["2027-Q2"]["basis"] == "derived"
    # CapEx via PaymentsToAcquireProductiveAssets + derived FCF
    assert q_by_key["capex"]["values"]["2027-Q2"]["val"] == 1_500_000_000
    assert q_by_key["free_cash_flow"]["values"]["2027-Q2"]["val"] == 22_580_000_000
    # Derived Gross Profit = 215.94B - 55.94B = 160B
    assert rows_by_key["gross_profit"]["values"]["FY2026"]["val"] == 160_000_000_000
    assert rows_by_key["gross_profit"]["values"]["FY2026"]["basis"] == "derived"


def test_undated_never_beats_real_iso_date_and_tier_precision_ranking() -> None:
    """'undated' must sanitize to '' and never outrank a real ISO filed_date."""
    assert sanitize_filed_date("undated") == ""
    assert sanitize_filed_date("2026-11-03") == "2026-11-03"

    obs = [
        {
            "source_key": "synth-bank",
            "statement": "pnl",
            "metric_key": "net_income",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "12M",
            "basis": "reported",
            "value": 9_000_000_000,
            "currency": "EUR",
            "tier": 2,
            "decimals": -6,
            "filed_date": "undated",
            "verification_status": "verified",
        },
        {
            "source_key": "synth-bank",
            "statement": "pnl",
            "metric_key": "net_income",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "12M",
            "basis": "reported",
            "value": 9_123_000_000,
            "currency": "EUR",
            "tier": 2,
            "decimals": -6,
            "filed_date": "2026-03-15",
            "verification_status": "verified",
        },
        {
            "source_key": "synth-bank",
            "statement": "pnl",
            "metric_key": "net_income",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "12M",
            "basis": "reported",
            "value": 9_123_456_000,
            "currency": "EUR",
            "tier": 1,
            "decimals": -3,
            "filed_date": "2026-03-10",
            "verification_status": "verified",
        },
    ]
    # Tier 1 beats Tier 2
    winners = select_winning_observations(obs)
    winner = winners[("pnl", "net_income", 2025, "FY", "12M", "reported")]
    assert winner["value"] == 9_123_456_000
    assert winner["tier"] == 1

    # Within same tier & decimals, real ISO date beats 'undated'
    tier2_only = select_winning_observations(obs[:2])
    t2_winner = tier2_only[("pnl", "net_income", 2025, "FY", "12M", "reported")]
    assert t2_winner["value"] == 9_123_000_000
    assert t2_winner["filed_date"] == "2026-03-15"


def test_s1_ipo_filing_and_bank_template_omits_cashflow() -> None:
    """S-1 filings are extracted; bank template auto-detects and omits Cash Flow by default."""
    s1_facts = {
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "form": "S-1",
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "val": 4_500_000_000,
                                "filed": "2026-04-01",
                                "accn": "0009-26-0001",
                            }
                        ]
                    }
                }
            }
        }
    }
    s1_obs = extract_sec_observations(s1_facts, source_key="synth-ipo")
    assert len(s1_obs) == 1
    assert s1_obs[0]["fiscal_year"] == 2025
    assert s1_obs[0]["fiscal_period"] == "FY"

    bank_obs = [
        {
            "source_key": "synth-bank",
            "statement": "pnl",
            "metric_key": "net_interest_income",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "12M",
            "value": 11_366_000_000,
            "currency": "EUR",
            "tier": 1,
            "filed_date": "2026-03-01",
        },
        {
            "source_key": "synth-bank",
            "statement": "cf",
            "metric_key": "operating_cash_flow",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "12M",
            "value": -41_000_000_000,
            "currency": "EUR",
            "tier": 1,
            "filed_date": "2026-03-01",
        },
        {
            "source_key": "synth-bank",
            "statement": "bs",
            "metric_key": "total_assets",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "value": 784_004_000_000,
            "currency": "EUR",
            "tier": 1,
            "filed_date": "2026-03-01",
        },
        {
            "source_key": "synth-bank",
            "statement": "bs",
            "metric_key": "total_liabilities",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "value": 720_000_000_000,
            "currency": "EUR",
            "tier": 1,
            "filed_date": "2026-03-01",
        },
        {
            "source_key": "synth-bank",
            "statement": "bs",
            "metric_key": "stockholders_equity",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "value": 64_004_000_000,
            "currency": "EUR",
            "tier": 1,
            "filed_date": "2026-03-01",
        },
    ]
    assert detect_template_kind(bank_obs) == "bank"
    stmts = build_financial_statements(bank_obs, periodicity="annual")
    assert stmts["template"] == "bank"
    assert "cf" not in stmts["statements"]
    assert any(
        c["check_id"] == "balance_sheet_identity" and c["status"] == "pass" for c in stmts["checks"]
    )


def test_number_occurs_in_text_handles_small_and_formatted_numbers() -> None:
    text = "Revenue was 39,361.7 million, Others 77.0, change (66.9)%, backlog 76.74 billion."
    assert number_occurs_in_text(39_361_700_000, text, scale=1_000_000)
    assert number_occurs_in_text(77.0, text, scale=1)
    assert number_occurs_in_text(-66.9, text, scale=1)
    assert number_occurs_in_text(76_740_000_000, text, scale=1_000_000_000)
    assert not number_occurs_in_text(123_456_000, text, scale=1_000_000)


def test_store_financial_tables_and_warnings_preserve_schema_v1(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite")
    assert SCHEMA_VERSION == 1

    store.upsert_company(
        CompanyTarget(source_key="synth-co", ticker="SYN", name="Synthetic Corp", fy_end_month=12)
    )
    doc = DocumentRecord(
        document_id="doc-1",
        source_key="synth-co",
        adapter=SourceAdapter.SEC_EDGAR,
        external_id="0001-26-0001",
        form_type="10-K",
        form_family=FormFamily.ANNUAL_REPORT,
        title="Annual Report 2025",
        filing_date="2026-02-20",
        period_end="2025-12-31",
        source_url="https://example.com/10k.htm",
        source_sha256="a" * 64,
        source_mime="text/html",
        source_bytes=1024,
    )
    store.upsert_document(doc)
    store.set_document_warnings("doc-1", ["Sheet 'Summary' truncated at 500 rows"])
    assert store.get_document_warnings("doc-1") == ["Sheet 'Summary' truncated at 500 rows"]

    written = store.upsert_financial_observations(
        [
            {
                "source_key": "synth-co",
                "statement": "pnl",
                "metric_key": "revenue",
                "label": "Revenue",
                "fiscal_year": 2025,
                "fiscal_period": "FY",
                "period_end": "2025-12-31",
                "duration": "12M",
                "basis": "reported",
                "value": 100_000_000,
                "currency": "USD",
                "scale": 1,
                "decimals": -6,
                "document_id": "doc-1",
                "locator": "item:8",
                "tier": 1,
                "source_method": "sec_xbrl",
                "concept": "us-gaap:Revenues",
                "verification_status": "verified",
                "filed_date": "2026-02-20",
            }
        ]
    )
    assert written == 1
    assert store.has_financial_observations("synth-co")
    rows = store.list_financial_observations("synth-co")
    assert len(rows) == 1
    assert rows[0]["value"] == 100_000_000

    store.upsert_financial_mapping(
        "synth-co",
        "databook_xlsx",
        signature="sig-v1",
        template_kind="corporate",
        mapping={"sheets": {"Income": {"Revenue": "revenue"}}},
    )
    loaded_map = store.get_financial_mapping("synth-co", "databook_xlsx", signature="sig-v1")
    assert loaded_map is not None
    assert loaded_map["mapping"]["sheets"]["Income"]["Revenue"] == "revenue"

    store.upsert_esef_json_cache(
        "fxo-123",
        "synth-co",
        period_end="2025-12-31",
        facts_sha256="b" * 64,
        fact_count=402,
    )
    cached = store.get_esef_json_cache("fxo-123")
    assert cached is not None
    assert cached["fact_count"] == 402


def test_standalone_duration_filter_blocks_ytd_in_all_quarters() -> None:
    """Quarterly flow tables must accept only 3M (and H1/H2 only 6M), never leaking YTD rows."""
    base = {
        "source_key": "synth-chip",
        "fiscal_year": 2026,
        "basis": "reported",
        "currency": "USD",
        "tier": 1,
        "source_method": "sec_xbrl",
        "verification_status": "verified",
        "filed_date": "2026-11-20",
    }
    obs = [
        # Earlier 9M and 6M entries in Q4/Q3 must never beat 3M or display on their own.
        {
            **base,
            "statement": "pnl",
            "metric_key": "revenue",
            "fiscal_period": "Q4",
            "period_end": "2026-10-25",
            "duration": "9M",
            "value": 293_680_000_000,
        },
        {
            **base,
            "statement": "pnl",
            "metric_key": "revenue",
            "fiscal_period": "Q4",
            "period_end": "2026-10-25",
            "duration": "3M",
            "value": 115_840_000_000,
        },
        {
            **base,
            "statement": "pnl",
            "metric_key": "revenue",
            "fiscal_period": "Q3",
            "period_end": "2026-07-26",
            "duration": "6M",
            "value": 177_840_000_000,
        },
        {
            **base,
            "statement": "pnl",
            "metric_key": "revenue",
            "fiscal_period": "Q3",
            "period_end": "2026-07-26",
            "duration": "3M",
            "value": 96_220_000_000,
        },
        # YTD-only observations in Q1/Q2/Q3/Q4 must stay absent rather than render cumulative totals.
        {
            **base,
            "statement": "pnl",
            "metric_key": "revenue",
            "fiscal_period": "Q1",
            "period_end": "2026-03-31",
            "duration": "9M",
            "value": 200_000_000_000,
        },
        {
            **base,
            "statement": "cf",
            "metric_key": "operating_cash_flow",
            "fiscal_period": "Q2",
            "period_end": "2026-04-26",
            "duration": "3M",
            "value": 50_340_000_000,
        },
        {
            **base,
            "statement": "cf",
            "metric_key": "operating_cash_flow",
            "fiscal_period": "Q3",
            "period_end": "2026-07-26",
            "duration": "6M",
            "value": 74_420_000_000,
        },
        {
            **base,
            "statement": "cf",
            "metric_key": "operating_cash_flow",
            "fiscal_period": "Q4",
            "period_end": "2026-10-25",
            "duration": "9M",
            "value": 122_670_000_000,
        },
    ]

    stmts = build_financial_statements(obs, periodicity="quarterly", max_periods=8)
    rows = {r["key"]: r["values"] for r in stmts["rows"]}

    assert rows["revenue"]["2026-Q4"]["val"] == 115_840_000_000
    assert rows["revenue"]["2026-Q3"]["val"] == 96_220_000_000
    assert rows["revenue"].get("2026-Q1") is None
    assert rows["operating_cash_flow"]["2026-Q2"]["val"] == 50_340_000_000
    assert rows["operating_cash_flow"].get("2026-Q3") is None
    assert rows["operating_cash_flow"].get("2026-Q4") is None

    # Semi-annual H1/H2 flows must accept only 6M (never 9M).
    semi_obs = [
        {
            **base,
            "statement": "pnl",
            "metric_key": "revenue",
            "fiscal_period": "H1",
            "period_end": "2026-06-30",
            "duration": "9M",
            "value": 90_000_000,
        },
        {
            **base,
            "statement": "pnl",
            "metric_key": "revenue",
            "fiscal_period": "H1",
            "period_end": "2026-06-30",
            "duration": "6M",
            "value": 60_000_000,
        },
    ]
    semi = build_financial_statements(semi_obs, periodicity="quarterly", max_periods=8)
    semi_rows = {r["key"]: r["values"] for r in semi["rows"]}
    assert semi_rows["revenue"]["2026-H1"]["val"] == 60_000_000


def test_ytd_derivation_rejects_inverted_and_oversized_date_spans() -> None:
    """YTD subtraction blocks inverted/oversized date spans while keeping 53-week and stub dates."""
    base = {
        "source_key": "synth-co",
        "statement": "pnl",
        "metric_key": "revenue",
        "fiscal_year": 2025,
        "basis": "reported",
        "currency": "USD",
        "tier": 1,
        "source_method": "sec_xbrl",
        "verification_status": "verified",
        "filed_date": "2026-02-20",
    }

    # Inverted period_end (FY ends before Q3 9M, e.g. fiscal-year-end change) must not derive Q4.
    inverted = [
        {
            **base,
            "fiscal_period": "Q3",
            "duration": "9M",
            "period_end": "2025-11-30",
            "value": 90.0,
        },
        {
            **base,
            "fiscal_period": "FY",
            "duration": "12M",
            "period_end": "2025-03-31",
            "value": 100.0,
        },
    ]
    assert derive_missing_observations(inverted) == []

    # Oversized span (>130 days between Q3 9M and FY 12M) must not derive Q4.
    oversized = [
        {
            **base,
            "fiscal_period": "Q3",
            "duration": "9M",
            "period_end": "2025-05-31",
            "value": 90.0,
        },
        {
            **base,
            "fiscal_period": "FY",
            "duration": "12M",
            "period_end": "2025-12-31",
            "value": 100.0,
        },
    ]
    assert derive_missing_observations(oversized) == []

    # Valid 53-week quarter span (98 days) derives Q4 normally.
    valid_53w = [
        {
            **base,
            "fiscal_period": "Q3",
            "duration": "9M",
            "period_end": "2025-10-25",
            "value": 90.0,
        },
        {
            **base,
            "fiscal_period": "FY",
            "duration": "12M",
            "period_end": "2026-01-31",
            "value": 125.0,
        },
    ]
    derived_53w = derive_missing_observations(valid_53w)
    assert len(derived_53w) == 1
    assert derived_53w[0]["fiscal_period"] == "Q4"
    assert derived_53w[0]["value"] == 35.0

    # Shared stubbed period_end (delta == 0) still derives Q2 for synthetic fixtures.
    stub_same_day = [
        {
            **base,
            "fiscal_period": "Q1",
            "duration": "3M",
            "period_end": "2025-12-31",
            "value": 40.0,
        },
        {
            **base,
            "fiscal_period": "Q2",
            "duration": "6M",
            "period_end": "2025-12-31",
            "value": 95.0,
        },
    ]
    derived_stub = derive_missing_observations(stub_same_day)
    assert len(derived_stub) == 1
    assert derived_stub[0]["fiscal_period"] == "Q2"
    assert derived_stub[0]["value"] == 55.0
