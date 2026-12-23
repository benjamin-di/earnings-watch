"""Unit tests for Corporate EV, Net Debt, EBITDA, LTM, Ratios, FX conversion, and Bank guards."""

from __future__ import annotations

from pathlib import Path

from earnings_watch.engine.market import build_market_summary
from earnings_watch.store.market import read_fx_rate, upsert_fx_rate
from filings_library.financials import (
    build_financial_statements,
    compute_bank_valuation,
    compute_corporate_valuation,
    extract_bank_equity_bridge_from_bs_tree,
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
    assert res["valuation_inputs"] is not None
    assert res["valuation_inputs"]["template"] == "bank"
    ratio_keys = {r["key"] for r in res["ratios"]}
    assert "ebitda" not in ratio_keys
    assert "net_debt" not in ratio_keys
    assert "total_debt" not in ratio_keys
    assert "roe_pct" not in ratio_keys  # No ordinary profit or opening book.
    assert res["valuation_inputs"]["ordinary_net_income"] is None
    assert (
        next(row for row in res["ratios"] if row["key"] == "ldr_pct")["values"]["FY2025"]["val"]
        == 80
    )
    assert (
        compute_corporate_valuation(res["valuation_inputs"], market_cap=50e9, market_currency="GBP")
        is None
    )


def test_bank_equity_bridge_at1_placement_tieout_and_socgen_guard() -> None:
    # 1. Barclays pattern: AT1 (£12.72B) INCLUDED inside EquityAttributableToOwnersOfParent (£77.78B)
    barc_bs = {
        "has_as_reported": True,
        "unit": "GBP",
        "periods": ["FY2025"],
        "period_meta": {"FY2025": {"period_end": "2025-12-31"}},
        "rows": [
            {
                "label": "Intangible assets and goodwill",
                "concept": "ifrs-full:IntangibleAssetsAndGoodwill",
                "values": {"FY2025": {"val": 8.28e9}},
            },
            {
                "label": "Other Equity Interest",
                "concept": "ifrs-full:OtherEquityInterest",
                "values": {"FY2025": {"val": 12.72e9}},
            },
            {
                "label": "Equity attributable to owners of parent",
                "concept": "ifrs-full:EquityAttributableToOwnersOfParent",
                "values": {"FY2025": {"val": 77.78e9}},
            },
            {
                "label": "Non-controlling interests",
                "concept": "ifrs-full:NoncontrollingInterests",
                "values": {"FY2025": {"val": 0.45e9}},
            },
            {
                "label": "Total equity",
                "concept": "ifrs-full:Equity",
                "values": {"FY2025": {"val": 78.24e9}},
            },
        ],
    }
    b_bridge = extract_bank_equity_bridge_from_bs_tree(barc_bs)["FY2025"]
    assert b_bridge["at1_in_parent_equity"] is True
    assert b_bridge["book_value"] == round(77.78e9 - 12.72e9, 2)
    assert b_bridge["tangible_book_value"] == round(77.78e9 - 12.72e9 - 8.28e9, 2)

    # 2. Deutsche Bank pattern: AT1 (€11.71B) EXCLUDED from EquityAttributableToOwnersOfParent (€69.02B)
    db_bs = {
        "has_as_reported": True,
        "unit": "EUR",
        "periods": ["FY2025"],
        "period_meta": {"FY2025": {"period_end": "2025-12-31"}},
        "rows": [
            {
                "label": "Goodwill and other intangible assets",
                "concept": "ifrs-full:IntangibleAssetsAndGoodwill",
                "values": {"FY2025": {"val": 7.56e9}},
            },
            {
                "label": "Total shareholders' equity",
                "concept": "ifrs-full:EquityAttributableToOwnersOfParent",
                "values": {"FY2025": {"val": 69.02e9}},
            },
            {
                "label": "Additional equity components",
                "concept": "db:AdditionalEquityComponent",
                "values": {"FY2025": {"val": 11.71e9}},
            },
            {
                "label": "Noncontrolling interests",
                "concept": "ifrs-full:NoncontrollingInterests",
                "values": {"FY2025": {"val": 1.56e9}},
            },
            {
                "label": "Total equity",
                "concept": "ifrs-full:Equity",
                "values": {"FY2025": {"val": 82.28e9}},
            },
        ],
    }
    db_bridge = extract_bank_equity_bridge_from_bs_tree(db_bs)["FY2025"]
    assert db_bridge["at1_in_parent_equity"] is False
    assert db_bridge["book_value"] == 69.02e9
    assert db_bridge["tangible_book_value"] == round(69.02e9 - 7.56e9, 2)

    # 3. Societe Generale guard: must NOT subtract TangibleAndIntangibleFixedAssets (€60.5B)
    sg_bs = {
        "has_as_reported": True,
        "unit": "EUR",
        "periods": ["FY2025"],
        "period_meta": {"FY2025": {"period_end": "2025-12-31"}},
        "rows": [
            {
                "label": "Tangible And Intangible Fixed Assets",
                "concept": "SocGen:TangibleAndIntangibleFixedAssets",
                "values": {"FY2025": {"val": 60.50e9}},
            },
            {
                "label": "Goodwill",
                "concept": "ifrs-full:Goodwill",
                "values": {"FY2025": {"val": 5.08e9}},
            },
            {
                "label": "Equity attributable to owners of parent",
                "concept": "ifrs-full:EquityAttributableToOwnersOfParent",
                "values": {"FY2025": {"val": 70.14e9}},
            },
            {
                "label": "Other Equity Instruments Issued",
                "concept": "SocGen:OtherEquityInstrumentsIssued",
                "values": {"FY2025": {"val": 9.76e9}},
            },
            {
                "label": "Non-controlling interests",
                "concept": "ifrs-full:NoncontrollingInterests",
                "values": {"FY2025": {"val": 9.38e9}},
            },
            {
                "label": "Total equity",
                "concept": "ifrs-full:Equity",
                "values": {"FY2025": {"val": 79.53e9}},
            },
        ],
    }
    sg_bridge = extract_bank_equity_bridge_from_bs_tree(sg_bs)["FY2025"]
    # Goodwill alone omits the intangible part of the mixed line.
    assert sg_bridge["goodwill"] == 5.08e9
    assert sg_bridge["book_value"] == 60.38e9
    assert sg_bridge["intangibles"] is None
    assert sg_bridge["tangible_book_value"] is None

    # 4. Bank valuation multiples + CET1 bridge + dividend & buyback yield
    val = compute_bank_valuation(
        {
            "template": "bank",
            "currency": "GBP",
            "bs_period": "FY2025",
            "bs_period_end": "2025-12-31",
            **b_bridge,
            "cet1_capital": 50e9,
            "rwa": 360e9,
            "cet1_ratio_pct": 13.89,
            "foreseeable_distributions": 1.5e9,
            "net_income": 6.5e9,
            "net_income_period": "FY2025",
        },
        market_cap=55.2e9,
        market_currency="GBP",
        dividend_yield_pct=2.85,
        dividend_yield_source="filings",
        buyback_amount=1.0e9,
        buyback_currency="GBP",
        buyback_label="Active auth.",
    )
    assert val is not None
    assert val["p_to_bv"] == round(55.2e9 / b_bridge["book_value"], 2)
    assert val["p_to_tbv"] == round(55.2e9 / b_bridge["tangible_book_value"], 2)
    assert val["dividend_yield_pct"] == 2.85
    assert val["buyback_yield_pct"] == round(1.0e9 / 55.2e9 * 100, 2)
    assert val["total_shareholder_yield_pct"] == round(2.85 + val["buyback_yield_pct"], 2)
    assert val["net_regulatory_adjustments"] == round(
        50e9 - b_bridge["tangible_book_value"] + 1.5e9, 2
    )


def test_ttm_dividend_calendar_shift_dedupes_364_day_duplicate() -> None:
    bars = [
        {
            "trade_date": "2025-11-20",
            "close_raw": 70.0,
            "currency": "EUR",
            "basis": "split_adjusted",
        },
        {
            "trade_date": "2026-11-30",
            "close_raw": 78.0,
            "currency": "EUR",
            "basis": "split_adjusted",
        },
    ]
    # UniCredit pattern: 2025-11-24 interim + 2026-04-20 final + 2026-11-23 interim (364d span)
    actions = [
        {"action_date": "2025-11-24", "kind": "dividend", "value": 1.4282, "currency": "EUR"},
        {"action_date": "2026-04-20", "kind": "dividend", "value": 1.7208, "currency": "EUR"},
        {"action_date": "2026-11-23", "kind": "dividend", "value": 3.0034, "currency": "EUR"},
    ]
    summary = build_market_summary({"currency": "EUR", "status": "ok"}, bars, actions)
    assert summary is not None
    # Should drop 2025-11-24 duplicate -> 1.7208 + 3.0034 = 4.7242 (6.06%), NOT 6.1524 (7.89%)
    assert summary["ttm_dividend"] == round(1.7208 + 3.0034, 4)
    assert summary["ttm_yield_pct"] == round((1.7208 + 3.0034) / 78.0 * 100, 2)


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


def test_pdf_tree_fail_closed_zero_debt_guard_and_hkd_to_cny_fx() -> None:
    def _pdf_obs(stmt: str, key: str, dur: str, val: float) -> dict[str, object]:
        return {
            **_obs(stmt, key, 2025, "FY", dur, val, ccy="CNY", end="2025-12-31"),
            "tier": 2,
            "source_method": "pdf_tree",
        }

    # 1. Leveraged PDF issuer whose BS has cash & total_liabilities but NO debt rows ->
    #    must fail closed: total_debt=None, net_debt=None, EV=None (no fake Net Cash!),
    #    while P/S, P/B, ROE, and Gross/Op/Net margins still compute.
    no_debt_obs = [
        _pdf_obs("pnl", "revenue", "12M", 100e9),
        _pdf_obs("pnl", "cost_of_revenue", "12M", 60e9),
        _pdf_obs("pnl", "gross_profit", "12M", 40e9),
        _pdf_obs("pnl", "operating_income", "12M", 20e9),
        _pdf_obs("pnl", "net_income", "12M", 15e9),
        _pdf_obs("bs", "cash", "instant", 30e9),
        _pdf_obs("bs", "total_assets", "instant", 200e9),
        _pdf_obs("bs", "total_liabilities", "instant", 120e9),
        _pdf_obs("bs", "stockholders_equity", "instant", 80e9),
    ]
    res_no_debt = build_financial_statements(no_debt_obs, periodicity="annual", template="auto")
    vi_no_debt = res_no_debt["valuation_inputs"]
    assert vi_no_debt is not None
    assert vi_no_debt["total_debt"] is None
    assert vi_no_debt["net_debt"] is None

    ratios_no_debt = {r["key"]: r for r in res_no_debt["ratios"]}
    assert "net_debt" not in ratios_no_debt
    assert ratios_no_debt["gross_margin_pct"]["values"]["FY2025"]["val"] == 40.0
    assert ratios_no_debt["operating_margin_pct"]["values"]["FY2025"]["val"] == 20.0
    assert ratios_no_debt["net_margin_pct"]["values"]["FY2025"]["val"] == 15.0
    assert ratios_no_debt["roe_pct"]["values"]["FY2025"]["val"] == round(15e9 / 80e9 * 100, 2)

    val_no_debt = compute_corporate_valuation(
        vi_no_debt,
        market_cap=200e9,
        market_currency="HKD",
        fx_rate=0.92,
        fx_date="2026-12-03",
    )
    assert val_no_debt is not None
    assert val_no_debt["enterprise_value"] is None
    assert val_no_debt["net_debt"] is None
    assert val_no_debt["ev_to_revenue"] is None
    # Market Cap in CNY = 200B * 0.92 = 184B -> P/S = 1.84x, P/B = 2.30x
    assert val_no_debt["market_cap"] == 184e9
    assert val_no_debt["price_to_sales"] == 1.84
    assert val_no_debt["price_to_book"] == 2.30

    # 2. Explicit debt rows present -> EV and Net Debt compute cleanly with HKD->CNY FX
    with_debt_obs = [
        *no_debt_obs,
        _pdf_obs("bs", "short_term_debt", "instant", 15e9),
        _pdf_obs("bs", "long_term_debt", "instant", 45e9),
    ]
    res_with_debt = build_financial_statements(with_debt_obs, periodicity="annual", template="auto")
    vi_with_debt = res_with_debt["valuation_inputs"]
    assert vi_with_debt is not None
    assert vi_with_debt["total_debt"] == 60e9
    assert vi_with_debt["net_debt"] == 30e9

    val_with_debt = compute_corporate_valuation(
        vi_with_debt,
        market_cap=200e9,
        market_currency="HKD",
        fx_rate=0.92,
        fx_date="2026-12-03",
    )
    assert val_with_debt is not None
    # EV = 184B CNY + 30B Net Debt = 214B CNY
    assert val_with_debt["net_debt"] == 30e9
    assert val_with_debt["enterprise_value"] == 214e9
    assert val_with_debt["ev_to_revenue"] == 2.14
