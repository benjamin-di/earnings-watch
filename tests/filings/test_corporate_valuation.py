"""Unit tests for Corporate EV, Net Debt, EBITDA, LTM, Ratios, FX conversion, and Bank guards."""

from __future__ import annotations

from pathlib import Path

from earnings_watch.store.market import read_fx_rate, upsert_fx_rate
from filings_library.financials import (
    build_financial_statements,
    compute_corporate_valuation,
)


def _obs(
    stmt: str,
    key: str,
    fy: int,
    fp: str,
    dur: str,
    val: float,
    *,
    ccy: str = "USD",
    end: str = "",
) -> dict[str, object]:
    return {
        "source_key": "acme",
        "statement": stmt,
        "metric_key": key,
        "label": key,
        "fiscal_year": fy,
        "fiscal_period": fp,
        "period_end": end or f"{fy}-12-31",
        "duration": dur,
        "basis": "reported",
        "value": val,
        "currency": ccy,
        "scale": 1,
        "decimals": -6,
        "document_id": f"doc-{fy}-{fp}",
        "locator": "",
        "tier": 1,
        "source_method": "sec_xbrl",
        "concept": f"us-gaap:{key}",
        "verification_status": "verified",
        "filed_date": f"{fy + 1}-02-01",
    }


def test_split_da_ltm_ebitda_net_debt_and_corporate_ev() -> None:
    obs = [
        # FY2024 & FY2025 annuals with split Depreciation + Amortization
        _obs("pnl", "revenue", 2024, "FY", "12M", 350e9, end="2024-12-31"),
        _obs("pnl", "cost_of_revenue", 2024, "FY", "12M", 140e9, end="2024-12-31"),
        _obs("pnl", "operating_income", 2024, "FY", "12M", 110e9, end="2024-12-31"),
        _obs("pnl", "net_income", 2024, "FY", "12M", 95e9, end="2024-12-31"),
        _obs("cf", "depreciation", 2024, "FY", "12M", 15e9, end="2024-12-31"),
        _obs("cf", "amortization_intangibles", 2024, "FY", "12M", 2e9, end="2024-12-31"),
        _obs("pnl", "revenue", 2025, "FY", "12M", 400e9, end="2025-12-31"),
        _obs("pnl", "cost_of_revenue", 2025, "FY", "12M", 160e9, end="2025-12-31"),
        _obs("pnl", "operating_income", 2025, "FY", "12M", 130e9, end="2025-12-31"),
        _obs("pnl", "net_income", 2025, "FY", "12M", 110e9, end="2025-12-31"),
        _obs("cf", "depreciation", 2025, "FY", "12M", 18e9, end="2025-12-31"),
        _obs("cf", "amortization_intangibles", 2025, "FY", "12M", 2e9, end="2025-12-31"),
        _obs("cf", "operating_cash_flow", 2025, "FY", "12M", 160e9, end="2025-12-31"),
        _obs("cf", "capex", 2025, "FY", "12M", 60e9, end="2025-12-31"),
        # 9M YTD for 2025 and 2026 to enable LTM
        _obs("pnl", "revenue", 2025, "Q3", "9M", 290e9, end="2025-09-30"),
        _obs("pnl", "operating_income", 2025, "Q3", "9M", 95e9, end="2025-09-30"),
        _obs("cf", "depreciation", 2025, "Q3", "9M", 13e9, end="2025-09-30"),
        _obs("cf", "amortization_intangibles", 2025, "Q3", "9M", 1.5e9, end="2025-09-30"),
        _obs("pnl", "revenue", 2026, "Q3", "9M", 350e9, end="2026-09-30"),
        _obs("pnl", "operating_income", 2026, "Q3", "9M", 120e9, end="2026-09-30"),
        _obs("cf", "depreciation", 2026, "Q3", "9M", 17e9, end="2026-09-30"),
        _obs("cf", "amortization_intangibles", 2026, "Q3", "9M", 1.5e9, end="2026-09-30"),
        # Latest Balance Sheet (2026-Q3)
        _obs("bs", "cash", 2026, "Q3", "instant", 50e9, end="2026-09-30"),
        _obs("bs", "short_term_investments", 2026, "Q3", "instant", 100e9, end="2026-09-30"),
        _obs("bs", "short_term_debt", 2026, "Q3", "instant", 2e9, end="2026-09-30"),
        _obs("bs", "long_term_debt", 2026, "Q3", "instant", 48e9, end="2026-09-30"),
        _obs("bs", "minority_interest", 2026, "Q3", "instant", 1e9, end="2026-09-30"),
        _obs("bs", "preferred_stock", 2026, "Q3", "instant", 4e9, end="2026-09-30"),
        _obs(
            "bs",
            "operating_lease_liabilities_noncurrent",
            2026,
            "Q3",
            "instant",
            12e9,
            end="2026-09-30",
        ),
        _obs("bs", "stockholders_equity", 2025, "FY", "instant", 400e9, end="2025-12-31"),
    ]
    res = build_financial_statements(obs, periodicity="annual", template="auto")
    assert res["template"] == "corporate"
    assert "LTM" in res["ratios_periods"]
    assert res["ltm_meta"]["as_of_period"] == "2026-Q3"

    ratios_by_key = {r["key"]: r for r in res["ratios"]}
    # FY2025 EBITDA = 130B + (18B + 2B) = 150B
    assert ratios_by_key["ebitda"]["values"]["FY2025"]["val"] == 150e9
    # LTM Revenue = 400 + 350 - 290 = 460B; LTM OpInc = 130 + 120 - 95 = 155B
    # LTM D&A = 20 + 18.5 - 14.5 = 24B; LTM EBITDA = 155 + 24 = 179B
    assert ratios_by_key["ebitda"]["values"]["LTM"]["val"] == 179e9

    vi = res["valuation_inputs"]
    assert vi is not None
    assert vi["total_debt"] == 50e9
    assert vi["cash_and_st_investments"] == 150e9
    assert vi["net_debt"] == -100e9
    assert vi["ebitda"] == 179e9
    assert vi["operating_lease_liabilities"] == 12e9

    # EV = 3500B + (-100B) + 1B + 4B = 3405B
    val = compute_corporate_valuation(vi, market_cap=3500e9, market_currency="USD")
    assert val is not None
    assert val["enterprise_value"] == 3405e9
    assert val["ev_to_ebitda"] == round(3405e9 / 179e9, 2)
    assert val["ev_to_revenue"] == round(3405e9 / 460e9, 2)
    assert val["net_debt_to_ebitda"] == round(-100e9 / 179e9, 2)


def test_fx_conversion_and_mismatch_guard() -> None:
    vi = {
        "template": "corporate",
        "currency": "EUR",
        "bs_period": "FY2025",
        "bs_period_end": "2025-12-31",
        "total_debt": 5e9,
        "cash_and_st_investments": 10e9,
        "net_debt": -5e9,
        "minority_interest": 0.0,
        "preferred_stock": 0.0,
        "operating_lease_liabilities": None,
        "flow_period": "FY2025",
        "flow_is_ltm": False,
        "revenue": 30e9,
        "ebitda": 10e9,
        "free_cash_flow": 8e9,
    }
    # Without FX rate, must refuse to mix USD + EUR
    val_no_fx = compute_corporate_valuation(vi, market_cap=500e9, market_currency="USD")
    assert val_no_fx is not None
    assert val_no_fx["currency_mismatch"] is True
    assert val_no_fx["enterprise_value"] is None
    assert val_no_fx["net_debt"] == -5e9
    assert val_no_fx["ebitda"] == 10e9

    # With FX rate (1 USD = 0.90 EUR -> 450B EUR + (-5B EUR) = 445B EUR)
    val_fx = compute_corporate_valuation(
        vi, market_cap=500e9, market_currency="USD", fx_rate=0.90, fx_date="2026-12-03"
    )
    assert val_fx is not None
    assert val_fx["currency_mismatch"] is False
    assert val_fx["market_cap"] == 450e9
    assert val_fx["enterprise_value"] == 445e9
    assert val_fx["ev_to_ebitda"] == 44.5


def test_bank_template_suppresses_ev_net_debt_and_ebitda() -> None:
    obs = [
        _obs("pnl", "net_interest_income", 2025, "FY", "12M", 12e9, ccy="GBP"),
        _obs("pnl", "operating_income", 2025, "FY", "12M", 25e9, ccy="GBP"),
        _obs("pnl", "net_income", 2025, "FY", "12M", 6e9, ccy="GBP"),
        _obs("bs", "stockholders_equity", 2025, "FY", "instant", 60e9, ccy="GBP"),
        _obs("bs", "loans_and_advances", 2025, "FY", "instant", 400e9, ccy="GBP"),
        _obs("bs", "customer_deposits", 2025, "FY", "instant", 500e9, ccy="GBP"),
    ]
    res = build_financial_statements(obs, periodicity="annual", template="auto")
    assert res["template"] == "bank"
    assert res["valuation_inputs"] is None
    ratio_keys = {r["key"] for r in res["ratios"]}
    assert "ebitda" not in ratio_keys
    assert "net_debt" not in ratio_keys
    assert "total_debt" not in ratio_keys
    assert "roe_pct" in ratio_keys
    assert (
        compute_corporate_valuation(res["valuation_inputs"], market_cap=50e9, market_currency="GBP")
        is None
    )


def test_fx_rate_store_direct_inverse_and_cross(tmp_path: Path) -> None:
    db = tmp_path / "market.sqlite3"
    upsert_fx_rate(db, base_ccy="USD", quote_ccy="EUR", rate=0.92, trade_date="2026-12-03")
    upsert_fx_rate(db, base_ccy="USD", quote_ccy="HKD", rate=7.80, trade_date="2026-12-03")

    direct = read_fx_rate(db, "USD", "EUR")
    assert direct == (0.92, "2026-12-03")
    inv = read_fx_rate(db, "EUR", "USD")
    assert inv is not None and abs(inv[0] - (1.0 / 0.92)) < 1e-6
    cross = read_fx_rate(db, "HKD", "EUR")
    assert cross is not None and abs(cross[0] - (0.92 / 7.80)) < 1e-6
