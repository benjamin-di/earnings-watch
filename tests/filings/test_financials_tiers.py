"""Tests for Slice 2 (ESEF xBRL-JSON), Slice 3 (Tier 2 Databook), and Slice 4 (Tier 3 LLM)."""

from __future__ import annotations

import io
from unittest.mock import call, patch

import openpyxl

from filings_library import financials
from filings_library.databook_extract import (
    compute_databook_signature,
    extract_databook_observations,
    infer_default_databook_mapping,
)
from filings_library.esef_facts import (
    extract_compact_esef_numeric_facts,
    normalize_oim_instant,
    parse_esef_xbrl_json,
    strip_oim_unit,
)
from filings_library.llm_financials import (
    parse_llm_json_response,
    validate_llm_extracted_observations,
)


def test_esef_oim_exclusive_end_date_unit_stripping_and_bank_nii() -> None:
    """OIM 2026-01-01T00:00:00 maps to FY2025 (no +1-year shift), strips iso4217:, derives NII."""
    assert normalize_oim_instant("2026-01-01T00:00:00") == "2025-12-31"
    assert strip_oim_unit("iso4217:EUR") == "EUR"
    assert strip_oim_unit("iso4217:EUR/xbrli:shares") == "EUR/shares"

    oim_payload = {
        "facts": {
            "f1": {
                "value": "784004000000",
                "decimals": -6,
                "dimensions": {
                    "concept": "ifrs-full:Assets",
                    "entity": "scheme:LEI123",
                    "period": "2026-01-01T00:00:00",
                    "unit": "iso4217:EUR",
                },
            },
            "f2": {
                "value": "15000000000",
                "decimals": -6,
                "dimensions": {
                    "concept": "ifrs-full:InterestRevenueCalculatedUsingEffectiveInterestMethod",
                    "entity": "scheme:LEI123",
                    "period": "2025-01-01T00:00:00/2026-01-01T00:00:00",
                    "unit": "iso4217:EUR",
                },
            },
            "f3": {
                "value": "4000000000",
                "decimals": -6,
                "dimensions": {
                    "concept": "ifrs-full:InterestExpense",
                    "entity": "scheme:LEI123",
                    "period": "2025-01-01T00:00:00/2026-01-01T00:00:00",
                    "unit": "iso4217:EUR",
                },
            },
            "f4": {
                "value": "5.781",
                "decimals": 3,
                "dimensions": {
                    "concept": "ifrs-full:DilutedEarningsLossPerShare",
                    "entity": "scheme:LEI123",
                    "period": "2025-01-01T00:00:00/2026-01-01T00:00:00",
                    "unit": "iso4217:EUR/xbrli:shares",
                },
            },
            # Text block & dimensioned segment fact must be filtered out
            "f_text": {
                "value": "<div>Huge HTML narrative note...</div>",
                "dimensions": {
                    "concept": "ifrs-full:DisclosureOfRevenueExplanatory",
                    "entity": "scheme:LEI123",
                    "period": "2025-01-01T00:00:00/2026-01-01T00:00:00",
                },
            },
            "f_seg": {
                "value": "999999",
                "dimensions": {
                    "concept": "ifrs-full:Assets",
                    "entity": "scheme:LEI123",
                    "period": "2026-01-01T00:00:00",
                    "unit": "iso4217:EUR",
                    "ifrs-full:SegmentsAxis": "ext:RetailMember",
                },
            },
        }
    }

    compact = extract_compact_esef_numeric_facts(oim_payload)
    kept = [f for f in compact if f["concept"] != "kept-facts:rules"]
    assert len(kept) == 4  # f_text and f_seg dropped

    obs = parse_esef_xbrl_json(
        compact, source_key="synth-eu-bank", fxo_id="fxo-999", filed_date="2026-03-20"
    )
    by_key = {o["metric_key"]: o for o in obs}
    assert by_key["total_assets"]["fiscal_year"] == 2025
    assert by_key["total_assets"]["period_end"] == "2025-12-31"
    assert by_key["total_assets"]["currency"] == "EUR"
    assert by_key["eps_diluted"]["currency"] == "EUR/shares"
    assert by_key["net_interest_income"]["value"] == 11_000_000_000
    assert by_key["net_interest_income"]["fiscal_year"] == 2025


def test_tier2_databook_merged_year_headers_and_deterministic_extraction() -> None:
    """Synthetic European bank databook with merged year headers extracts exact quarterly cells."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Quarterly Reclas. Stat. Income"
    ws.append(["Synthetic Bank Group"])
    ws.append(["", "", "", "", "(millions of euro)"])
    ws.append(["", "2026", None, None, "2025", None])
    ws.merge_cells("B3:D3")
    ws.merge_cells("E3:F3")
    ws.append(
        ["", "Third quarter", "Second quarter", "First quarter", "Fourth quarter", "Third quarter"]
    )
    ws.append(["Net interest income", 3886, 3844, 3636, 3684, 3680])
    ws.append(["Net fee and commission income", 2587, 2616, 2515, 2655, 2448])
    ws.append(["Operating costs", -2654, -2653, -2569, -3549, -2723])

    buf = io.BytesIO()
    wb.save(buf)
    xlsx_bytes = buf.getvalue()

    sig = compute_databook_signature(xlsx_bytes)
    assert len(sig) == 24
    template_kind, mapping = infer_default_databook_mapping(xlsx_bytes)
    assert template_kind == "bank"

    obs = extract_databook_observations(
        xlsx_bytes,
        source_key="synth-eu-bank",
        mapping=mapping,
        document_id="doc-db-3q26",
        filed_date="2026-11-03",
    )
    nii_by_period = {
        f"{o['fiscal_year']}{o['fiscal_period']}": o["value"]
        for o in obs
        if o["metric_key"] == "net_interest_income"
    }
    assert nii_by_period["2026Q3"] == 3_886_000_000
    assert nii_by_period["2026Q2"] == 3_844_000_000
    assert nii_by_period["2026Q1"] == 3_636_000_000
    assert nii_by_period["2025Q4"] == 3_684_000_000
    assert all(o["tier"] == 2 and o["currency"] == "EUR" for o in obs)


def test_tier3_llm_literal_number_verification_flags_hallucinations() -> None:
    """Hallucinated number not present in cited section is flagged 'unverified'."""
    sections = {
        "page:2": "Revenue for 9M 2026 was 45,537.4 RMB million. Backlog reached 76.74 billion."
    }
    raw_llm = """```json
    {
      "observations": [
        {
          "statement": "pnl",
          "metric_key": "revenue",
          "label": "Revenue",
          "fiscal_year": 2026,
          "fiscal_period": "Q3",
          "period_end": "2026-09-30",
          "duration": "9M",
          "basis": "reported",
          "value": 45537400000,
          "currency": "RMB",
          "scale": 1000000,
          "locator": "page:2"
        },
        {
          "statement": "kpi",
          "metric_key": "kpi:backlog",
          "label": "Backlog",
          "fiscal_year": 2026,
          "fiscal_period": "Q3",
          "period_end": "2026-09-30",
          "duration": "instant",
          "basis": "reported",
          "value": 76740000000,
          "currency": "RMB",
          "scale": 1000000000,
          "locator": "page:2"
        },
        {
          "statement": "pnl",
          "metric_key": "net_income",
          "label": "Net Income",
          "fiscal_year": 2026,
          "fiscal_period": "Q3",
          "period_end": "2026-09-30",
          "duration": "9M",
          "basis": "reported",
          "value": 99999000000,
          "currency": "RMB",
          "scale": 1000000,
          "locator": "page:2"
        }
      ]
    }
    ```"""
    items = parse_llm_json_response(raw_llm)
    validated = validate_llm_extracted_observations(
        items,
        source_key="synth-hk",
        document_id="doc-hk-3q26",
        filed_date="2026-10-26",
        sections_by_locator=sections,
    )
    by_key = {o["metric_key"]: o for o in validated}
    assert by_key["revenue"]["verification_status"] == "verified"
    assert by_key["kpi:backlog"]["verification_status"] == "verified"
    assert by_key["net_income"]["verification_status"] == "unverified"


def test_tier3_reuses_only_recent_sections_within_each_validation() -> None:
    sections = {"a": "(66.9) and 1,234", "b": "77", "c": "none", "d": "88", "e": "99", "f": ""}
    item = dict(
        statement="capital",
        metric_key="rwa",
        fiscal_year=2025,
        fiscal_period="FY",
        duration="instant",
        period_end="2025-12-31",
    )
    items = [
        dict(item, locator="a", value=-66.9),
        dict(item, locator="b", value=-66.9),
        dict(item, locator="a", value=12_340, scale=10),
        dict(item, locator="c", value=77),
        dict(item, locator="c", value=88),
        dict(item, locator="d", value=88),
        dict(item, locator="e", value=99),
        dict(item, locator="b", value=77),
        dict(item, locator="f", value=77),
        dict(item, locator="missing", value=77),
        dict(item, locator="a", value=float("nan")),
    ]
    with patch.object(
        financials, "extract_all_numeric_tokens", wraps=financials.extract_all_numeric_tokens
    ) as extract:
        for _ in range(2):
            validated = validate_llm_extracted_observations(
                items,
                source_key="synthetic",
                document_id="test",
                filed_date="2026-01-02",
                sections_by_locator=sections,
            )
            assert [obs["verification_status"] for obs in validated] == [
                "verified",
                "unverified",
                "verified",
                "unverified",
                "unverified",
                "verified",
                "verified",
                "verified",
                "unverified",
                "unverified",
            ]
            # Touching a twice makes b the oldest entry when e arrives.
            assert extract.call_args_list == [call(sections[key]) for key in "abcdeb"]
            extract.reset_mock()


def test_tier3_tie_out_only_downgrades_verified_numbers() -> None:
    item = dict(
        statement="bs",
        fiscal_year=2025,
        fiscal_period="FY",
        locator="a",
        duration="instant",
        period_end="2025-12-31",
    )
    validated = validate_llm_extracted_observations(
        [
            dict(item, metric_key="total_assets", value=100),
            dict(item, metric_key="total_liabilities", value=50),
            dict(item, metric_key="stockholders_equity", value=25),
            dict(item, metric_key="inventory", value=12),
        ],
        source_key="synthetic",
        document_id="test",
        filed_date="2026-01-02",
        sections_by_locator={"a": "100 50 25"},
    )
    assert [obs["verification_status"] for obs in validated] == [
        "mismatch",
        "mismatch",
        "mismatch",
        "unverified",
    ]
