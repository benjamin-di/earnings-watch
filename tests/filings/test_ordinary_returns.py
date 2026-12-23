"""One ordinary numerator, with separate eligibility for price and book ratios."""

import pytest

from filings_library.financials import build_financial_statements, compute_bank_valuation


def inputs(
    *, opening="2025-09-30", closing="2026-09-30", profit=100, carried=False, older_interim=False
):
    bridge = {
        k: {
            "period_end": end,
            "currency": "EUR",
            "book_value": amount + 50,
            "tangible_book_value": amount,
            "intangibles": 50,
            "intangibles_carried_from": "2025-12-31" if carried else None,
        }
        for k, end, amount in (("2025-Q3", opening, 400), ("2026-Q3", closing, 600))
    }
    obs = [
        dict(
            source_key="test",
            statement="pnl",
            metric_key=metric,
            fiscal_year=2025,
            fiscal_period="FY",
            duration="12M",
            value=value,
            currency="EUR",
            basis="reported",
            period_end="2025-12-31",
            source_method="databook_xlsx",
        )
        for metric, value in (("net_income", 180), ("at1_coupon", 25))
    ]
    if older_interim:
        obs.extend(
            dict(
                obs[0],
                fiscal_year=year,
                fiscal_period="Q1",
                duration="3M",
                period_end=f"{year}-03-31",
                value=year - 2000,
            )
            for year in (2025, 2026)
        )
    result = build_financial_statements(
        obs,
        template="bank",
        bank_bs_bridge=bridge,
        ordinary_income=dict(
            value=profit,
            currency="EUR",
            period_end="2026-09-30",
            document_id="sample",
            locator="table",
            detail="After AT1",
        ),
    )
    if older_interim:
        assert result["ltm_meta"]["period_end"] == "2026-09-30"
        ratios = {r["key"]: r["values"] for r in result["ratios"]}
        assert ratios["rotbv_pct"]["LTM"]["val"] == 20
    return result["valuation_inputs"]


def test_price_and_return_use_same_profit_once():
    v = inputs()
    assert v["net_income"] == 180 and v["ordinary_net_income"] == 100
    assert v["opening_tbv_date"] == "2025-09-30"
    price = compute_bank_valuation(v, market_cap=500, market_currency="USD", fx_rate=2)
    assert price["pe_ltm"] == 10 and price["implied_coe_pct"] == 10
    assert price["rotbv_pct"] == 20
    assert price["roe_pct"] == 18.18
    assert price["ordinary_income_evidence"]["locator"] == "table"


@pytest.mark.parametrize(
    "change", [{"opening": "2025-12-31"}, {"closing": "2025-12-31"}, {"carried": True}]
)
def test_ineligible_book_does_not_hide_earnings_yield(change):
    v = inputs(**change)
    price = compute_bank_valuation(v, market_cap=1000, market_currency="EUR")
    assert price["rotbv_pct"] is None and price["return_warning"]
    assert price["implied_coe_pct"] == 10


def test_loss_and_missing_fx():
    loss = compute_bank_valuation(inputs(profit=-50), market_cap=1000, market_currency="EUR")
    assert loss["rotbv_pct"] == -10
    assert loss["pe_ltm_nm"] and loss["pe_ltm"] is loss["implied_coe_pct"] is None
    for currency in (None, "USD"):
        val = compute_bank_valuation(inputs(), market_cap=1000, market_currency=currency)
        assert val["pe_ltm"] is val["implied_coe_pct"] is None
        assert val["rotbv_pct"] == 20


def test_unqualified_profit_is_never_ordinary():
    v = dict(
        template="bank", currency="EUR", net_income=150, tangible_book_value=500, avg_rotbv_pct=30
    )
    val = compute_bank_valuation(v, market_cap=1000, market_currency="EUR")
    assert val["pe_ltm"] is val["implied_coe_pct"] is val["rotbv_pct"] is None


def test_newer_ordinary_profit_cannot_relabel_old_aggregate_flows():
    v = inputs(older_interim=True)
    assert v["net_income_period"] == "FY2025"
    assert v["avg_rotbv_pct"] == 20


def test_february_year_end():
    from filings_library.ordinary_returns import previous_year

    assert previous_year("2024-02-29") == "2023-02-28"
    assert previous_year("2025-02-28") == "2024-02-29"
