"""Regression tests for bank Financials empty-cell root causes:

1. Duplicate same-date period columns (H1+Q2 and FY+Q4) in combined/quarterly & ratios_periods.
2. LTM propagation of point-in-time capital metrics (CET1, NPL, coverage) without corrupting flow CoR.
3. Punctuation-tolerant databook matching, asset-quality aliases, instant duration for point-in-time
   capital ratios, and CET1 = cet1_ratio * rwa fallback in the ratios table.
"""

from __future__ import annotations

import io
from typing import Any

import openpyxl

from filings_library.databook_extract import (
    extract_databook_observations,
    infer_default_databook_mapping,
)
from filings_library.financials import (
    build_financial_statements,
    compute_ltm_snapshot,
    select_winning_observations,
)


def _obs(
    metric_key: str,
    fy: int,
    fp: str,
    dur: str,
    value: float,
    period_end: str,
    *,
    statement: str = "pnl",
    currency: str = "EUR",
    source_key: str = "synth-bank",
    source_method: str = "databook_xlsx",
    tier: int = 2,
    filed_date: str = "2026-11-01",
) -> dict[str, Any]:
    return {
        "source_key": source_key,
        "statement": statement,
        "metric_key": metric_key,
        "label": metric_key.replace("_", " ").title(),
        "fiscal_year": fy,
        "fiscal_period": fp,
        "period_end": period_end,
        "duration": dur,
        "basis": "reported",
        "value": float(value),
        "currency": currency,
        "tier": tier,
        "source_method": source_method,
        "verification_status": "verified",
        "filed_date": filed_date,
    }


def _bridge_entry(period_end: str, equity: float = 35_000_000_000.0) -> dict[str, Any]:
    return {
        "period_end": period_end,
        "currency": "EUR",
        "total_equity": equity,
        "nci": 1_500_000_000.0,
        "at1_equity": 3_500_000_000.0,
        "book_value": equity - 5_000_000_000.0,
        "intangibles": 2_000_000_000.0,
        "tangible_book_value": equity - 7_000_000_000.0,
    }


def test_h1_suppressed_when_q2_exists_and_instant_merged() -> None:
    """When both 2026-Q2 and 2026-H1 exist, 2026-H1 is suppressed from display while preserving
    H1-only instant capital metrics onto 2026-Q2 and keeping H1 6M flows in winners for LTM."""
    obs = [
        _obs("net_interest_income", 2025, "FY", "12M", 8_000_000_000, "2025-12-31"),
        _obs("net_income", 2025, "FY", "12M", 2_600_000_000, "2025-12-31"),
        _obs("net_interest_income", 2025, "H1", "6M", 4_000_000_000, "2025-06-30"),
        _obs("net_income", 2025, "H1", "6M", 1_300_000_000, "2025-06-30"),
        _obs("net_interest_income", 2026, "Q1", "3M", 2_000_000_000, "2026-03-31"),
        _obs("net_interest_income", 2026, "Q2", "3M", 2_100_000_000, "2026-06-30"),
        _obs("net_interest_income", 2026, "H1", "6M", 4_100_000_000, "2026-06-30"),
        _obs("net_income", 2026, "Q1", "3M", 900_000_000, "2026-03-31"),
        _obs("net_income", 2026, "Q2", "3M", 920_000_000, "2026-06-30"),
        _obs("net_income", 2026, "H1", "6M", 1_820_000_000, "2026-06-30"),
        # CET1 reported only under H1 should be merged onto Q2 rather than lost
        _obs(
            "cet1_capital",
            2026,
            "H1",
            "instant",
            26_200_000_000,
            "2026-06-30",
            statement="capital",
        ),
        _obs(
            "npl_ratio",
            2026,
            "Q2",
            "instant",
            0.0115,
            "2026-06-30",
            statement="capital",
            currency="ratio",
        ),
    ]
    bridge = {
        "FY2025": _bridge_entry("2025-12-31"),
        "2026-Q1": _bridge_entry("2026-03-31"),
        "2026-Q2": _bridge_entry("2026-06-30"),
    }

    for mode in ("combined", "quarterly"):
        built = build_financial_statements(
            obs, periodicity=mode, template="bank", bank_bs_bridge=bridge
        )
        assert "2026-H1" not in built["periods"], f"{mode} should not emit duplicate 2026-H1"
        assert "2026-H1" not in built["ratios_periods"], (
            f"{mode} ratios_periods should not emit duplicate 2026-H1"
        )
        assert "2026-Q2" in built["periods"]
        ratios_by_key = {r["key"]: r["values"] for r in built["ratios"]}
        assert ratios_by_key["cet1_capital"]["2026-Q2"]["val"] == 26_200_000_000.0
        assert ratios_by_key["npl_ratio_pct"]["2026-Q2"]["val"] == 1.15


def test_semiannual_only_bank_preserves_h1() -> None:
    """True semi-annual reporters (no Q2 in that year) must keep their 2026-H1 column."""
    obs = [
        _obs("net_interest_income", 2025, "FY", "12M", 8_000_000_000, "2025-12-31"),
        _obs("net_interest_income", 2026, "H1", "6M", 4_100_000_000, "2026-06-30"),
        _obs(
            "cet1_capital",
            2026,
            "H1",
            "instant",
            26_200_000_000,
            "2026-06-30",
            statement="capital",
        ),
    ]
    bridge = {
        "FY2025": _bridge_entry("2025-12-31"),
        "2026-H1": _bridge_entry("2026-06-30"),
    }
    built = build_financial_statements(
        obs, periodicity="combined", template="bank", bank_bs_bridge=bridge
    )
    assert "2026-H1" in built["periods"]
    assert "2026-H1" in built["ratios_periods"]


def test_q4_bridge_not_duplicated_next_to_fy_in_ratios_periods() -> None:
    """When FY2025 is already in ratios_periods, bank_bs_bridge's 2025-Q4 must not be injected."""
    obs = [
        _obs("net_interest_income", 2024, "FY", "12M", 7_800_000_000, "2024-12-31"),
        _obs("net_interest_income", 2025, "FY", "12M", 8_000_000_000, "2025-12-31"),
        _obs("net_interest_income", 2026, "Q1", "3M", 2_000_000_000, "2026-03-31"),
        _obs(
            "cet1_capital",
            2025,
            "FY",
            "instant",
            25_900_000_000,
            "2025-12-31",
            statement="capital",
        ),
    ]
    bridge = {
        "FY2024": _bridge_entry("2024-12-31"),
        "FY2025": _bridge_entry("2025-12-31"),
        "2025-Q4": _bridge_entry("2025-12-31"),
        "2026-Q1": _bridge_entry("2026-03-31"),
    }
    built = build_financial_statements(
        obs, periodicity="combined", template="bank", bank_bs_bridge=bridge
    )
    assert "FY2025" in built["ratios_periods"]
    assert "2025-Q4" not in built["ratios_periods"]


def test_ltm_carries_point_in_time_capital_but_not_flow_cost_of_risk() -> None:
    """LTM snapshot carries point-in-time capital metrics (cet1_capital, npl_ratio, npl_coverage_ratio)
    from as_of_period (2026-Q3) while leaving flow cost_of_risk blank in LTM."""
    obs = [
        _obs("net_interest_income", 2025, "FY", "12M", 8_200_000_000, "2025-12-31"),
        _obs("net_income", 2025, "FY", "12M", 2_600_000_000, "2025-12-31"),
        _obs("net_interest_income", 2025, "Q3", "9M", 6_100_000_000, "2025-09-30"),
        _obs("net_income", 2025, "Q3", "9M", 1_900_000_000, "2025-09-30"),
        _obs("net_interest_income", 2026, "Q3", "9M", 6_300_000_000, "2026-09-30"),
        _obs("net_income", 2026, "Q3", "9M", 2_700_000_000, "2026-09-30"),
        _obs(
            "cet1_capital",
            2026,
            "Q3",
            "instant",
            25_600_000_000,
            "2026-09-30",
            statement="capital",
        ),
        _obs(
            "npl_ratio",
            2026,
            "Q3",
            "3M",  # even legacy non-instant duration on point-in-time ratio must carry forward
            0.012,
            "2026-09-30",
            statement="capital",
            currency="ratio",
        ),
        _obs(
            "npl_coverage_ratio",
            2026,
            "Q3",
            "instant",
            0.52,
            "2026-09-30",
            statement="capital",
            currency="ratio",
        ),
        _obs(
            "cost_of_risk",
            2026,
            "Q3",
            "3M",
            0.0023,
            "2026-09-30",
            statement="capital",
            currency="ratio",
            source_method="llm_pdf",
        ),
    ]
    bridge = {
        "FY2025": _bridge_entry("2025-12-31"),
        "2026-Q3": _bridge_entry("2026-09-30"),
    }

    ltm_metrics, ltm_meta = compute_ltm_snapshot(select_winning_observations(obs))
    assert ltm_meta is not None
    assert ltm_meta["as_of_period"] == "2026-Q3"
    assert ltm_metrics["cet1_capital"]["val"] == 25_600_000_000.0
    assert ltm_metrics["npl_ratio"]["val"] == 0.012
    assert ltm_metrics["npl_coverage_ratio"]["val"] == 0.52
    assert "cost_of_risk" not in ltm_metrics

    built = build_financial_statements(
        obs, periodicity="combined", template="bank", bank_bs_bridge=bridge
    )
    ratios_by_key = {r["key"]: r["values"] for r in built["ratios"]}
    assert ratios_by_key["cet1_capital"]["LTM"]["val"] == 25_600_000_000.0
    assert ratios_by_key["npl_ratio_pct"]["LTM"]["val"] == 1.2
    assert ratios_by_key["npl_coverage_pct"]["LTM"]["val"] == 52.0
    assert "LTM" not in ratios_by_key.get("cost_of_risk_pct", {})


def test_databook_extract_punctuation_tolerant_cet1_rwa_and_npe_instant() -> None:
    """Databook extractor matches hyphenated 'Common Equity Tier 1 (CET1) -  EoP',
    'RWA (end of period)', and 'NPE ratio', and emits duration='instant' for point-in-time
    capital ratios on non-BS sheets."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Group"
    ws.append(["Synthetic Bank Group - Q3 2026", None, None, None])
    ws.append(["€m", "FY 2023", "FY 2024", "Q3 2026"])
    ws.append(["Net interest income", 8367.7, 8331.2, 2115.2])
    ws.append(["Common Equity Tier 1 (CET1) -  EoP", 25719.5, 26211.9, 25569.1])
    ws.append(["RWA (end of period)", 175114.4, 173081.0, 180279.7])
    ws.append(["NPE ratio", 0.00845, 0.011, 0.012])
    ws.append(["CET1 ratio", 0.1469, 0.1512, 0.1418])

    buf = io.BytesIO()
    wb.save(buf)
    xlsx_bytes = buf.getvalue()

    tmpl, mapping = infer_default_databook_mapping(xlsx_bytes)
    assert tmpl == "bank"
    obs = extract_databook_observations(
        xlsx_bytes,
        source_key="synth-bank",
        mapping=mapping,
        document_id="doc-synth-db",
        filed_date="2026-11-05",
    )
    by_key_period = {(o["metric_key"], o["fiscal_year"], o["fiscal_period"]): o for o in obs}

    assert ("cet1_capital", 2023, "FY") in by_key_period
    assert round(by_key_period[("cet1_capital", 2023, "FY")]["value"] / 1e6, 1) == 25719.5
    assert ("rwa", 2023, "FY") in by_key_period
    assert ("npl_ratio", 2023, "FY") in by_key_period
    assert by_key_period[("npl_ratio", 2023, "FY")]["value"] == 0.00845
    assert by_key_period[("npl_ratio", 2026, "Q3")]["duration"] == "instant"
    assert by_key_period[("cet1_ratio", 2026, "Q3")]["duration"] == "instant"


def test_cet1_capital_table_falls_back_to_cet1_ratio_times_rwa() -> None:
    """When cet1_capital is absent for a period but cet1_ratio and rwa exist, the Capital table
    derives CET1 Capital = cet1_ratio * rwa (matching bank_val_inputs)."""
    obs = [
        _obs("net_interest_income", 2023, "FY", "12M", 8_000_000_000, "2023-12-31"),
        _obs(
            "cet1_ratio",
            2023,
            "FY",
            "instant",
            0.1469,
            "2023-12-31",
            statement="capital",
            currency="ratio",
        ),
        _obs("rwa", 2023, "FY", "instant", 175_000_000_000, "2023-12-31", statement="capital"),
    ]
    bridge = {"FY2023": _bridge_entry("2023-12-31")}
    built = build_financial_statements(
        obs, periodicity="combined", template="bank", bank_bs_bridge=bridge
    )
    ratios_by_key = {r["key"]: r["values"] for r in built["ratios"]}
    assert "cet1_capital" in ratios_by_key
    assert round(ratios_by_key["cet1_capital"]["FY2023"]["val"] / 1e9, 2) == 25.71
