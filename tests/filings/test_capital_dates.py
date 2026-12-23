"""Tests for bank CET1 capital, MDA requirement, and valuation date alignment."""

from __future__ import annotations

from typing import Any

import pytest

from filings_library.financials import build_financial_statements, compute_bank_valuation


def _obs(
    statement: str,
    metric_key: str,
    fiscal_year: int,
    fiscal_period: str,
    period_end: str,
    value: float,
    *,
    duration: str = "instant",
    basis: str = "reported",
    currency: str = "EUR",
    tier: int = 2,
    source_method: str = "databook_xlsx",
    verification_status: str = "verified",
    filed_date: str = "2026-11-05",
) -> dict[str, Any]:
    return {
        "source_key": "synth-bank",
        "statement": statement,
        "metric_key": metric_key,
        "label": metric_key.replace("_", " ").title(),
        "fiscal_year": fiscal_year,
        "fiscal_period": fiscal_period,
        "period_end": period_end,
        "duration": duration,
        "basis": basis,
        "value": value,
        "currency": currency,
        "tier": tier,
        "source_method": source_method,
        "verification_status": verification_status,
        "filed_date": filed_date,
    }


def _fy2025_bridge() -> dict[str, dict[str, Any]]:
    return {
        "FY2025": {
            "period_end": "2025-12-31",
            "currency": "EUR",
            "total_equity": 55.0e9,
            "nci": 1.0e9,
            "at1_equity": 4.0e9,
            "book_value": 50.0e9,
            "intangibles": 5.0e9,
            "tangible_book_value": 45.0e9,
        }
    }


def _fy2024_bridge() -> dict[str, dict[str, Any]]:
    return {
        "FY2024": {
            "period_end": "2024-12-31",
            "currency": "EUR",
            "total_equity": 48.0e9,
            "nci": 0.0,
            "at1_equity": 3.0e9,
            "book_value": 45.0e9,
            "intangibles": 4.0e9,
            "tangible_book_value": 41.0e9,
        }
    }


def test_bank_comparison_uses_newest_cet1_ratio_and_same_date_mda_while_keeping_fy_bridge() -> None:
    """FY2025 14%, Q3 2026 16%, Q3 MDA 10% => FY price/book + latest 16% ratio & 600 bps headroom."""
    obs = [
        _obs("pnl", "net_interest_income", 2025, "FY", "2025-12-31", 12.0e9, duration="12M"),
        _obs("pnl", "net_income", 2025, "FY", "2025-12-31", 5.0e9, duration="12M"),
        _obs("capital", "cet1_capital", 2025, "FY", "2025-12-31", 42.0e9),
        _obs("capital", "rwa", 2025, "FY", "2025-12-31", 300.0e9),
        _obs("capital", "cet1_ratio", 2025, "FY", "2025-12-31", 0.14, currency="ratio"),
        _obs("capital", "cet1_ratio", 2026, "Q3", "2026-09-30", 0.16, currency="ratio"),
        _obs("capital", "cet1_mda_requirement", 2026, "Q3", "2026-09-30", 0.10, currency="ratio"),
    ]

    built = build_financial_statements(
        obs, periodicity="annual", template="bank", bank_bs_bridge=_fy2025_bridge()
    )
    vi = built["valuation_inputs"]
    assert vi is not None

    # Valuation bridge stays date-matched to FY2025 balance sheet
    assert vi["bs_period"] == "FY2025"
    assert vi["bs_period_end"] == "2025-12-31"
    assert vi["cet1_capital"] == pytest.approx(42.0e9)
    assert vi["rwa"] == pytest.approx(300.0e9)

    # Bank comparison CET1 ratio & MDA headroom come from newest eligible date (2026-Q3)
    assert vi["cet1_ratio_pct"] == pytest.approx(16.0)
    assert vi["cet1_ratio_period"] == "2026-Q3"
    assert vi["cet1_ratio_period_end"] == "2026-09-30"
    assert vi["cet1_ratio_verification_status"] == "verified"
    assert vi["cet1_mda_requirement_pct"] == pytest.approx(10.0)
    assert vi["cet1_mda_headroom_bps"] == 600
    assert vi["cet1_mda_headroom_verification_status"] == "verified"

    val = compute_bank_valuation(vi, market_cap=60.0e9, market_currency="EUR")
    assert val is not None
    assert val["p_to_bv"] == pytest.approx(1.2)
    assert val["p_to_tbv"] == pytest.approx(1.33)
    assert val["net_regulatory_adjustments"] == pytest.approx(-3.0e9)
    assert val["cet1_ratio_pct"] == pytest.approx(16.0)
    assert val["cet1_ratio_period"] == "2026-Q3"
    assert val["cet1_ratio_period_end"] == "2026-09-30"
    assert val["cet1_ratio_verification_status"] == "verified"
    assert val["cet1_mda_requirement_pct"] == pytest.approx(10.0)
    assert val["cet1_mda_headroom_bps"] == 600
    assert val["cet1_mda_headroom_verification_status"] == "verified"


def test_fy_ratio_with_q3_mda_requirement_produces_no_headroom() -> None:
    """Only FY2025 ratio and Q3 2026 MDA threshold => no MDA requirement or headroom."""
    obs = [
        _obs("pnl", "net_interest_income", 2025, "FY", "2025-12-31", 12.0e9, duration="12M"),
        _obs("capital", "cet1_ratio", 2025, "FY", "2025-12-31", 0.14, currency="ratio"),
        _obs("capital", "cet1_mda_requirement", 2026, "Q3", "2026-09-30", 0.10, currency="ratio"),
    ]

    built = build_financial_statements(
        obs, periodicity="annual", template="bank", bank_bs_bridge=_fy2025_bridge()
    )
    vi = built["valuation_inputs"]
    assert vi is not None
    assert vi["cet1_ratio_pct"] == pytest.approx(14.0)
    assert vi["cet1_ratio_period"] == "FY2025"
    assert vi["cet1_ratio_period_end"] == "2025-12-31"
    assert vi["cet1_mda_requirement_pct"] is None
    assert vi["cet1_mda_headroom_bps"] is None
    assert vi["cet1_mda_headroom_verification_status"] is None

    val = compute_bank_valuation(vi, market_cap=60.0e9, market_currency="EUR")
    assert val is not None
    assert val["cet1_mda_requirement_pct"] is None
    assert val["cet1_mda_headroom_bps"] is None
    assert val["cet1_mda_headroom_verification_status"] is None


def test_same_period_key_with_differing_actual_dates_blocks_headroom_and_capital_derivation() -> (
    None
):
    """Same period key (FY2025) with differing actual period_end dates must not combine."""
    obs = [
        _obs("pnl", "net_interest_income", 2025, "FY", "2025-12-31", 12.0e9, duration="12M"),
        _obs("capital", "cet1_ratio", 2025, "FY", "2025-12-31", 0.15, currency="ratio"),
        _obs("capital", "rwa", 2025, "FY", "2025-09-30", 200.0e9),
        _obs("capital", "cet1_mda_requirement", 2025, "FY", "2025-09-30", 0.10, currency="ratio"),
    ]

    built = build_financial_statements(
        obs, periodicity="annual", template="bank", bank_bs_bridge=_fy2025_bridge()
    )
    vi = built["valuation_inputs"]
    assert vi is not None
    assert vi["cet1_ratio_pct"] == pytest.approx(15.0)
    assert vi["cet1_ratio_period"] == "FY2025"
    assert vi["cet1_ratio_period_end"] == "2025-12-31"
    # RWA has different actual end date -> must not be matched to FY2025 BS or used to infer CET1 capital
    assert vi["rwa"] is None
    assert vi["cet1_capital"] is None
    assert vi["latest_cet1_capital"] is None
    assert vi["latest_cet1_period"] is None
    # MDA requirement has different actual end date -> no headroom
    assert vi["cet1_mda_requirement_pct"] is None
    assert vi["cet1_mda_headroom_bps"] is None
    assert vi["cet1_mda_headroom_verification_status"] is None

    ratios = {r["key"]: r for r in built["ratios"]}
    assert "cet1_capital" not in ratios or "FY2025" not in ratios["cet1_capital"]["values"]
    assert (
        "cet1_mda_headroom_bps" not in ratios
        or "FY2025" not in ratios["cet1_mda_headroom_bps"]["values"]
    )


def test_incompatible_reporting_basis_blocks_mda_headroom() -> None:
    """MDA requirement with an incompatible reporting basis must not produce headroom."""
    obs = [
        _obs("pnl", "net_interest_income", 2025, "FY", "2025-12-31", 12.0e9, duration="12M"),
        _obs(
            "capital",
            "cet1_ratio",
            2026,
            "Q3",
            "2026-09-30",
            0.16,
            basis="reported",
            currency="ratio",
        ),
        _obs(
            "capital",
            "cet1_mda_requirement",
            2026,
            "Q3",
            "2026-09-30",
            0.10,
            basis="adjusted",
            currency="ratio",
        ),
    ]

    built = build_financial_statements(
        obs, periodicity="combined", template="bank", bank_bs_bridge=_fy2025_bridge()
    )
    vi = built["valuation_inputs"]
    assert vi is not None
    assert vi["cet1_ratio_pct"] == pytest.approx(16.0)
    assert vi["cet1_mda_requirement_pct"] is None
    assert vi["cet1_mda_headroom_bps"] is None
    assert vi["cet1_mda_headroom_verification_status"] is None

    ratios = {r["key"]: r for r in built["ratios"]}
    assert (
        "cet1_mda_headroom_bps" not in ratios
        or "2026-Q3" not in ratios["cet1_mda_headroom_bps"]["values"]
    )


def test_no_mda_requirement_leaves_mda_fields_none() -> None:
    """Absence of any MDA requirement keeps MDA fields and headroom status None."""
    obs = [
        _obs("pnl", "net_interest_income", 2025, "FY", "2025-12-31", 12.0e9, duration="12M"),
        _obs("capital", "cet1_ratio", 2026, "Q3", "2026-09-30", 0.155, currency="ratio"),
    ]

    built = build_financial_statements(
        obs, periodicity="annual", template="bank", bank_bs_bridge=_fy2025_bridge()
    )
    vi = built["valuation_inputs"]
    assert vi is not None
    assert vi["cet1_ratio_pct"] == pytest.approx(15.5)
    assert vi["cet1_ratio_period"] == "2026-Q3"
    assert vi["cet1_ratio_period_end"] == "2026-09-30"
    assert vi["cet1_ratio_verification_status"] == "verified"
    assert vi["cet1_mda_requirement_pct"] is None
    assert vi["cet1_mda_headroom_bps"] is None
    assert vi["cet1_mda_headroom_verification_status"] is None


def test_latest_capital_derivation_and_separate_latest_cet1_period() -> None:
    """Fallback latest_cet1_capital derives only on same date and keeps latest_cet1_period separate."""
    # Subcase A: Same-date 2026-Q3 ratio + RWA derives latest_cet1_capital when BS is FY2024
    obs_a = [
        _obs("pnl", "net_interest_income", 2024, "FY", "2024-12-31", 10.0e9, duration="12M"),
        _obs("capital", "cet1_ratio", 2026, "Q3", "2026-09-30", 0.16, currency="ratio"),
        _obs("capital", "rwa", 2026, "Q3", "2026-09-30", 250.0e9),
    ]
    built_a = build_financial_statements(
        obs_a, periodicity="annual", template="bank", bank_bs_bridge=_fy2024_bridge()
    )
    vi_a = built_a["valuation_inputs"]
    assert vi_a is not None
    assert vi_a["cet1_capital"] is None
    assert vi_a["latest_cet1_capital"] == pytest.approx(40.0e9)
    assert vi_a["latest_cet1_period"] == "2026-Q3"
    assert vi_a["cet1_ratio_period"] == "2026-Q3"
    assert vi_a["cet1_ratio_period_end"] == "2026-09-30"

    # Subcase B: Newest ratio is 2026-Q3, fallback capital is FY2025 => periods tracked separately
    obs_b = [
        _obs("pnl", "net_interest_income", 2024, "FY", "2024-12-31", 10.0e9, duration="12M"),
        _obs("capital", "cet1_capital", 2025, "FY", "2025-12-31", 35.0e9),
        _obs("capital", "cet1_ratio", 2026, "Q3", "2026-09-30", 0.16, currency="ratio"),
    ]
    built_b = build_financial_statements(
        obs_b, periodicity="annual", template="bank", bank_bs_bridge=_fy2024_bridge()
    )
    vi_b = built_b["valuation_inputs"]
    assert vi_b is not None
    assert vi_b["cet1_capital"] is None
    assert vi_b["latest_cet1_capital"] == pytest.approx(35.0e9)
    assert vi_b["latest_cet1_period"] == "FY2025"
    assert vi_b["cet1_ratio_pct"] == pytest.approx(16.0)
    assert vi_b["cet1_ratio_period"] == "2026-Q3"
    assert vi_b["cet1_ratio_period_end"] == "2026-09-30"

    # Subcase C: 2026-Q3 ratio + FY2025 RWA (mismatched dates) => never infer latest_cet1_capital
    obs_c = [
        _obs("pnl", "net_interest_income", 2024, "FY", "2024-12-31", 10.0e9, duration="12M"),
        _obs("capital", "rwa", 2025, "FY", "2025-12-31", 250.0e9),
        _obs("capital", "cet1_ratio", 2026, "Q3", "2026-09-30", 0.16, currency="ratio"),
    ]
    built_c = build_financial_statements(
        obs_c, periodicity="annual", template="bank", bank_bs_bridge=_fy2024_bridge()
    )
    vi_c = built_c["valuation_inputs"]
    assert vi_c is not None
    assert vi_c["cet1_capital"] is None
    assert vi_c["latest_cet1_capital"] is None
    assert vi_c["latest_cet1_period"] is None
    assert vi_c["cet1_ratio_pct"] == pytest.approx(16.0)
    assert vi_c["cet1_ratio_period"] == "2026-Q3"


def test_verification_status_propagation_and_same_date_verified_preference() -> None:
    """Prefer verified same-date observation, keep unverified latest cells unverified, pass worst status."""
    # Subcase A: Same actual date (2025-12-31): FY2025 unverified vs 2025-Q4 verified -> pick verified
    obs_a = [
        _obs("pnl", "net_interest_income", 2025, "FY", "2025-12-31", 12.0e9, duration="12M"),
        _obs(
            "capital",
            "cet1_ratio",
            2025,
            "FY",
            "2025-12-31",
            0.140,
            currency="ratio",
            tier=1,
            verification_status="unverified",
        ),
        _obs(
            "capital",
            "cet1_ratio",
            2025,
            "Q4",
            "2025-12-31",
            0.142,
            currency="ratio",
            tier=2,
            verification_status="verified",
        ),
        _obs(
            "capital",
            "cet1_mda_requirement",
            2025,
            "FY",
            "2025-12-31",
            0.100,
            currency="ratio",
            verification_status="verified",
        ),
    ]
    built_a = build_financial_statements(
        obs_a, periodicity="annual", template="bank", bank_bs_bridge=_fy2025_bridge()
    )
    vi_a = built_a["valuation_inputs"]
    assert vi_a is not None
    assert vi_a["cet1_ratio_pct"] == pytest.approx(14.2)
    assert vi_a["cet1_ratio_verification_status"] == "verified"
    assert vi_a["cet1_mda_headroom_bps"] == 420
    assert vi_a["cet1_mda_headroom_verification_status"] == "verified"

    # Subcase B: Legitimate unverified newest ratio + verified MDA => headroom is unverified
    obs_b = [
        _obs("pnl", "net_interest_income", 2025, "FY", "2025-12-31", 12.0e9, duration="12M"),
        _obs(
            "capital",
            "cet1_ratio",
            2025,
            "FY",
            "2025-12-31",
            0.14,
            currency="ratio",
            verification_status="verified",
        ),
        _obs(
            "capital",
            "cet1_ratio",
            2026,
            "Q3",
            "2026-09-30",
            0.16,
            currency="ratio",
            verification_status="unverified",
        ),
        _obs(
            "capital",
            "cet1_mda_requirement",
            2026,
            "Q3",
            "2026-09-30",
            0.10,
            currency="ratio",
            verification_status="verified",
        ),
    ]
    built_b = build_financial_statements(
        obs_b, periodicity="annual", template="bank", bank_bs_bridge=_fy2025_bridge()
    )
    vi_b = built_b["valuation_inputs"]
    assert vi_b is not None
    assert vi_b["cet1_ratio_pct"] == pytest.approx(16.0)
    assert vi_b["cet1_ratio_period"] == "2026-Q3"
    assert vi_b["cet1_ratio_verification_status"] == "unverified"
    assert vi_b["cet1_mda_headroom_bps"] == 600
    assert vi_b["cet1_mda_headroom_verification_status"] == "unverified"

    # Subcase C: Verified ratio + mismatch MDA => headroom status is mismatch (worst of inputs)
    obs_c = [
        _obs("pnl", "net_interest_income", 2025, "FY", "2025-12-31", 12.0e9, duration="12M"),
        _obs(
            "capital",
            "cet1_ratio",
            2026,
            "Q3",
            "2026-09-30",
            0.16,
            currency="ratio",
            verification_status="verified",
        ),
        _obs(
            "capital",
            "cet1_mda_requirement",
            2026,
            "Q3",
            "2026-09-30",
            0.10,
            currency="ratio",
            verification_status="mismatch",
        ),
    ]
    built_c = build_financial_statements(
        obs_c, periodicity="annual", template="bank", bank_bs_bridge=_fy2025_bridge()
    )
    vi_c = built_c["valuation_inputs"]
    assert vi_c is not None
    assert vi_c["cet1_ratio_verification_status"] == "verified"
    assert vi_c["cet1_mda_headroom_verification_status"] == "mismatch"
    val_c = compute_bank_valuation(vi_c, market_cap=60.0e9, market_currency="EUR")
    assert val_c is not None
    assert val_c["cet1_ratio_verification_status"] == "verified"
    assert val_c["cet1_mda_headroom_verification_status"] == "mismatch"


def test_per_period_ratios_enforce_same_dates_for_fy_q4_alias_and_ltm() -> None:
    """Per-period ratios derive capital/headroom across same-date FY/Q4 aliases and block LTM mismatches."""
    obs = [
        # P&L flows to construct LTM as of 2026-Q3
        _obs("pnl", "net_interest_income", 2025, "FY", "2025-12-31", 12.0e9, duration="12M"),
        _obs("pnl", "net_interest_income", 2025, "Q3", "2025-09-30", 9.0e9, duration="9M"),
        _obs("pnl", "net_interest_income", 2026, "Q3", "2026-09-30", 9.6e9, duration="9M"),
        # FY2025 / 2025-Q4 same-date alias (both 2025-12-31)
        _obs("capital", "cet1_ratio", 2025, "Q4", "2025-12-31", 0.15, currency="ratio"),
        _obs("capital", "rwa", 2025, "FY", "2025-12-31", 200.0e9),
        _obs("capital", "cet1_mda_requirement", 2025, "Q4", "2025-12-31", 0.10, currency="ratio"),
        # 2026-Q3 (carries into LTM) with mismatched actual dates on RWA and MDA
        _obs("capital", "cet1_ratio", 2026, "Q3", "2026-09-30", 0.16, currency="ratio"),
        _obs("capital", "rwa", 2026, "Q3", "2026-06-30", 250.0e9),
        _obs("capital", "cet1_mda_requirement", 2026, "Q3", "2026-06-30", 0.10, currency="ratio"),
    ]

    built = build_financial_statements(
        obs, periodicity="combined", template="bank", bank_bs_bridge=_fy2025_bridge()
    )
    ratios = {r["key"]: r for r in built["ratios"]}

    # FY2025 combines same-date FY2025 RWA + 2025-Q4 ratio/MDA
    assert ratios["cet1_capital"]["values"]["FY2025"]["val"] == pytest.approx(30.0e9)
    assert ratios["cet1_mda_headroom_bps"]["values"]["FY2025"]["val"] == 500

    # 2026-Q3 and LTM have mismatched actual dates -> no derived CET1 capital or headroom
    assert "2026-Q3" not in ratios["cet1_capital"]["values"]
    assert "LTM" not in ratios["cet1_capital"]["values"]
    assert "2026-Q3" not in ratios["cet1_mda_headroom_bps"]["values"]
    assert "LTM" not in ratios["cet1_mda_headroom_bps"]["values"]


def test_undated_cet1_observation_is_not_eligible() -> None:
    """CET1 ratio without an explicit ISO period_end is ineligible for bank comparisons."""
    obs = [
        _obs("pnl", "net_interest_income", 2025, "FY", "2025-12-31", 12.0e9, duration="12M"),
        _obs("capital", "cet1_ratio", 2025, "FY", "2025-12-31", 0.14, currency="ratio"),
        _obs("capital", "cet1_ratio", 2026, "Q3", "", 0.17, currency="ratio"),
        _obs("capital", "cet1_ratio", 2026, "Q2", "undated", 0.165, currency="ratio"),
    ]

    built = build_financial_statements(
        obs, periodicity="annual", template="bank", bank_bs_bridge=_fy2025_bridge()
    )
    vi = built["valuation_inputs"]
    assert vi is not None
    assert vi["cet1_ratio_pct"] == pytest.approx(14.0)
    assert vi["cet1_ratio_period"] == "FY2025"
    assert vi["cet1_ratio_period_end"] == "2025-12-31"


def test_missing_assessment_and_impossible_calendar_date_do_not_certify_a_ratio():
    ratio = _obs("capital", "cet1_ratio", 2025, "FY", "2025-12-31", 0.15, currency="ratio")
    del ratio["verification_status"]
    invalid = _obs("capital", "cet1_ratio", 2026, "Q1", "2026-02-30", 0.17, currency="ratio")
    inputs = build_financial_statements(
        [ratio, invalid], template="bank", bank_bs_bridge=_fy2025_bridge()
    )["valuation_inputs"]
    assert inputs["cet1_ratio_period_end"] == "2025-12-31"
    assert inputs["cet1_ratio_verification_status"] == "unverified"
