"""Tests for institutional bank KPIs, average-balance returns, P&L tree fallback,
sign normalization, valuation tiles (P/E, Implied CoE), bank-native UI, and Bank Peer Comps.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from filings_library.esef_facts import ESEF_IFRS_CONCEPT_MAP
from filings_library.financials import (
    build_financial_statements,
    compute_bank_valuation,
    extract_bank_equity_bridge_from_bs_tree,
    extract_bank_pnl_from_tree,
)

APP_JS = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "filings_library"
    / "web_static"
    / "assets"
    / "app.js"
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
    tier: int = 1,
) -> dict[str, Any]:
    return {
        "source_key": "synth-bank",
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
        "source_method": "databook_xlsx",
        "verification_status": "verified",
        "filed_date": "2026-11-01",
    }


def _run_node(script: str) -> str:
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc.stdout


def test_bank_avg_denominators_at1_deduction_jaws_and_sign_normalization() -> None:
    """Verify average-balance RoE/RoTBV/RoA/RoRWA, AT1 coupon deduction, mixed-sign OpEx,
    Operating Jaws, LDR, RWA density, MDA headroom (bps), CoR (bps), and APM separation."""
    obs = [
        # FY2024: positive OpEx convention (like Commerzbank)
        _obs("net_interest_income", 2024, "FY", "12M", 1_000e6, "2024-12-31"),
        _obs("net_fee_income", 2024, "FY", "12M", 400e6, "2024-12-31"),
        _obs("operating_income", 2024, "FY", "12M", 1_500e6, "2024-12-31"),
        _obs("operating_expenses", 2024, "FY", "12M", 750e6, "2024-12-31"),
        _obs("loan_loss_provisions", 2024, "FY", "12M", 100e6, "2024-12-31"),
        _obs("net_income", 2024, "FY", "12M", 500e6, "2024-12-31"),
        _obs("at1_coupon", 2024, "FY", "12M", 25e6, "2024-12-31"),
        _obs("total_assets", 2024, "FY", "instant", 50_000e6, "2024-12-31", statement="bs"),
        _obs("loans_and_advances", 2024, "FY", "instant", 36_000e6, "2024-12-31", statement="bs"),
        _obs("customer_deposits", 2024, "FY", "instant", 40_000e6, "2024-12-31", statement="bs"),
        _obs("rwa", 2024, "FY", "instant", 20_000e6, "2024-12-31", statement="capital"),
        # FY2025: negative OpEx & negative LLP convention (mixed-sign stress test)
        _obs("net_interest_income", 2025, "FY", "12M", 1_100e6, "2025-12-31"),
        _obs("net_fee_income", 2025, "FY", "12M", 550e6, "2025-12-31"),
        _obs("operating_income", 2025, "FY", "12M", 1_650e6, "2025-12-31"),  # +10.0% YoY
        _obs("operating_expenses", 2025, "FY", "12M", -787.5e6, "2025-12-31"),  # +5.0% YoY
        _obs("loan_loss_provisions", 2025, "FY", "12M", -156e6, "2025-12-31"),
        _obs("net_income", 2025, "FY", "12M", 650e6, "2025-12-31"),
        _obs("at1_coupon", 2025, "FY", "12M", -50e6, "2025-12-31"),  # ordinary NI = 600M
        _obs("diluted_shares", 2025, "FY", "12M", 100e6, "2025-12-31", currency="shares"),
        _obs("total_assets", 2025, "FY", "instant", 54_000e6, "2025-12-31", statement="bs"),
        _obs("loans_and_advances", 2025, "FY", "instant", 42_000e6, "2025-12-31", statement="bs"),
        _obs("customer_deposits", 2025, "FY", "instant", 42_000e6, "2025-12-31", statement="bs"),
        _obs("rwa", 2025, "FY", "instant", 24_000e6, "2025-12-31", statement="capital"),
        _obs(
            "cet1_ratio",
            2025,
            "FY",
            "instant",
            0.145,
            "2025-12-31",
            statement="capital",
            currency="ratio",
        ),
        _obs(
            "cet1_mda_requirement",
            2025,
            "FY",
            "instant",
            0.105,
            "2025-12-31",
            statement="capital",
            currency="ratio",
        ),
        _obs(
            "cost_to_income",
            2025,
            "FY",
            "12M",
            0.44,
            "2025-12-31",
            statement="capital",
            currency="ratio",
        ),
    ]
    bridge = {
        "FY2024": {
            "period_end": "2024-12-31",
            "currency": "EUR",
            "total_equity": 4_000e6,
            "nci": 0.0,
            "at1_equity": 400e6,
            "book_value": 3_600e6,
            "intangibles": 600e6,
            "tangible_book_value": 3_000e6,
        },
        "FY2025": {
            "period_end": "2025-12-31",
            "currency": "EUR",
            "total_equity": 5_000e6,
            "nci": 0.0,
            "at1_equity": 400e6,
            "book_value": 4_600e6,
            "intangibles": 600e6,
            "tangible_book_value": 4_000e6,
        },
    }

    built = build_financial_statements(
        obs, periodicity="annual", template="bank", bank_bs_bridge=bridge
    )
    ratios = {r["key"]: r for r in built["ratios"]}

    # Average TBV = (3000 + 4000) / 2 = 3500; Ordinary NI = 650 - 50 = 600 -> 17.14% (not 650/4000=16.25%)
    assert ratios["rotbv_pct"]["values"]["FY2025"]["val"] == round(600 / 3500 * 100, 2)
    assert ratios["rotbv_pct"]["values"]["FY2025"]["basis"] == "avg"
    # FY2024 has no opening balance -> falls back to EoP (475 / 3000 = 15.83%)
    assert ratios["rotbv_pct"]["values"]["FY2024"]["val"] == round(475 / 3000 * 100, 2)
    assert ratios["rotbv_pct"]["values"]["FY2024"]["basis"] == "eop"

    # Mixed-sign OpEx normalized: |−787.5| / 1650 = 47.7%
    assert ratios["cost_to_income_computed_pct"]["values"]["FY2025"]["val"] == 47.7
    # Operating Jaws: +10.0% OpInc YoY - +5.0% OpEx YoY = +5.0 pp
    assert ratios["operating_jaws_pp"]["format"] == "pp"
    assert ratios["operating_jaws_pp"]["values"]["FY2025"]["val"] == 5.0
    # Issuer APM kept strictly separate from computed C/I
    assert ratios["reported_cost_to_income_pct"]["section"] == "Issuer-Reported (APM)"
    assert ratios["reported_cost_to_income_pct"]["values"]["FY2025"]["val"] == 44.0

    # RoRWA = 650 / avg(20000, 24000) = 650 / 22000 = 2.95%
    assert ratios["rorwa_pct"]["values"]["FY2025"]["val"] == round(650 / 22000 * 100, 2)
    # RWA Density = 24000 / 54000 = 44.4%
    assert ratios["rwa_density_pct"]["values"]["FY2025"]["val"] == 44.4
    # LDR = 42000 / 42000 = 100.0%
    assert ratios["ldr_pct"]["values"]["FY2025"]["val"] == 100.0
    # MDA Headroom = (14.5% - 10.5%) * 100 = +400 bps
    assert ratios["cet1_mda_headroom_bps"]["format"] == "bps"
    assert ratios["cet1_mda_headroom_bps"]["values"]["FY2025"]["val"] == 400
    # Computed CoR fallback = 156 / avg(36000, 42000) = 156 / 39000 = 40 bps
    assert ratios["cost_of_risk_bps"]["format"] == "bps"
    assert ratios["cost_of_risk_bps"]["values"]["FY2025"]["val"] == 40

    # Valuation: P/TBV, P/E, Implied CoE (g=0%), TBV/sh
    val = compute_bank_valuation(
        built["valuation_inputs"],
        market_cap=5_200e6,
        market_currency="EUR",
    )
    assert val is not None
    assert val["p_to_tbv"] == 1.3
    assert val["pe_ltm"] == round(5_200 / 650, 1)
    assert val["pe_ltm_nm"] is False
    assert val["rotbv_pct"] == round(600 / 3500 * 100, 2)
    assert val["rotbv_basis"] == "avg"
    assert val["implied_coe_pct"] == round(val["rotbv_pct"] / 1.3, 2)
    assert val["tbv_per_share"] == 40.0

    # Negative earnings P/E guard -> n/m
    neg_inputs = {**built["valuation_inputs"], "net_income": -120e6}
    val_neg = compute_bank_valuation(neg_inputs, market_cap=5_200e6, market_currency="EUR")
    assert val_neg is not None
    assert val_neg["pe_ltm"] is None
    assert val_neg["pe_ltm_nm"] is True


def test_extract_bank_pnl_from_tree_fills_missing_bank_lines() -> None:
    """P&L tree fallback extracts operating_income, operating_expenses, NII, and net_income."""
    pnl_tree = {
        "has_as_reported": True,
        "unit": "EUR",
        "periods": ["FY2024", "FY2025"],
        "period_meta": {
            "FY2024": {"period_end": "2024-12-31"},
            "FY2025": {"period_end": "2025-12-31"},
        },
        "rows": [
            {
                "label": "Net interest income",
                "concept": "ifrs:NII",
                "is_abstract": False,
                "values": {
                    "FY2025": {
                        "val": 14_000e6,
                        "unit": "EUR",
                        "duration": "12M",
                        "end": "2025-12-31",
                    }
                },
            },
            {
                "label": "Total operating income",
                "concept": "bank:TotalOperatingIncome",
                "is_abstract": False,
                "values": {
                    "FY2025": {
                        "val": 24_500e6,
                        "unit": "EUR",
                        "duration": "12M",
                        "end": "2025-12-31",
                    }
                },
            },
            {
                "label": "Total operating expenses",
                "concept": "bank:TotalOperatingExpenses",
                "is_abstract": False,
                "values": {
                    "FY2025": {
                        "val": -11_200e6,
                        "unit": "EUR",
                        "duration": "12M",
                        "end": "2025-12-31",
                    }
                },
            },
            {
                "label": "Profit attributable to owners of the parent",
                "concept": "ifrs:ProfitLossAttributableToOwnersOfParent",
                "is_abstract": False,
                "values": {
                    "FY2025": {
                        "val": 9_300e6,
                        "unit": "EUR",
                        "duration": "12M",
                        "end": "2025-12-31",
                    }
                },
            },
        ],
    }
    extracted = extract_bank_pnl_from_tree(pnl_tree, source_key="synth-bank")
    by_key = {o["metric_key"]: o for o in extracted}
    assert set(by_key) == {
        "net_interest_income",
        "operating_income",
        "operating_expenses",
        "net_income",
    }
    assert by_key["operating_income"]["value"] == 24_500e6
    assert by_key["operating_expenses"]["value"] == -11_200e6
    assert by_key["net_income"]["source_method"] == "pnl_tree"


def test_frontend_bank_native_ui_bps_pp_and_bank_comps_scatter() -> None:
    """Verify bps/pp formatting, P/E + Implied CoE tiles, bank subtabs (% OpInc, CF demoted),
    and Bank Comps scatter + sortable table with median row."""
    script = f"""
import assert from "node:assert/strict";
globalThis.window = {{ location: {{ origin: "http://localhost", pathname: "/filings", search: "" }}, addEventListener: () => {{}} }};
globalThis.document = {{ querySelector: () => null, querySelectorAll: () => [], getElementById: () => null, addEventListener: () => {{}} }};
const app = await import({json.dumps(APP_JS.as_uri())});

// 1. Bank Valuation tiles (P/E, Implied CoE, TBV/sh) + bps/pp ratio cells
const facts = {{
  template: "bank",
  ratios_periods: ["FY2025"],
  ratios: [
    {{ key: "operating_jaws_pp", label: "Operating Jaws", section: "Profitability & Efficiency", format: "pp", values: {{ FY2025: {{ val: 4.5 }} }} }},
    {{ key: "cet1_mda_headroom_bps", label: "CET1 MDA Headroom", section: "Capital & Funding", format: "bps", values: {{ FY2025: {{ val: 280 }} }} }},
    {{ key: "cost_of_risk_bps", label: "Cost of Risk (CoR)", section: "Asset Quality", format: "bps", values: {{ FY2025: {{ val: 38 }} }} }},
  ],
}};
const val = {{
  template: "bank",
  currency: "EUR",
  bs_period: "FY2025",
  p_to_tbv: 1.25,
  tangible_book_value: 4e9,
  tbv_per_share: 40.0,
  rotbv_pct: 17.5,
  rotbv_basis: "avg",
  pe_ltm: 8.2,
  implied_coe_pct: 14.0,
  net_income_period: "LTM",
}};
const ratiosHtml = app.renderRatiosValuationPaneHtml(facts, val);
assert.ok(ratiosHtml.includes("8.2x"), "P/E tile should render");
assert.ok(ratiosHtml.includes("14.0%"), "Implied CoE tile should render");
assert.ok(ratiosHtml.includes("avg TBV"), "RoTBV tile should show avg TBV basis");
assert.ok(ratiosHtml.includes("+4.5 pp"), "Operating Jaws should render in pp");
assert.ok(ratiosHtml.includes("+280 bps"), "MDA headroom should render in signed bps");
assert.ok(ratiosHtml.includes("38 bps"), "Cost of Risk should render in bps");

// 2. Bank-native subtabs: Capital/Ratios promoted, % OpInc label, Cash Flow hidden when absent
const paneHtml = app.renderCompanyFinancialsPaneHtml({{
  activeComp: {{ has_as_reported: true, has_company_facts: true }},
  selectedCompany: "bawag",
  subtab: "pnl",
  ar: {{ has_as_reported: true, available_statements: ["pnl", "bs"], periods: ["FY2025"], rows: [{{ label: "NII", values: {{ FY2025: {{ val: 1000 }} }} }}] }},
  facts: {{ template: "bank", periodicity: "annual", has_facts: true }},
  valuation: {{ template: "bank" }},
}});
assert.ok(paneHtml.includes("Capital, Ratios &amp; Valuation"), "Bank ratios subtab label should be promoted");
assert.ok(paneHtml.includes("% OpInc"), "Bank P&L should label % Rev toggle as % OpInc");
assert.ok(!paneHtml.includes('data-fin-subtab="cf"'), "Cash Flow tab should be hidden for banks without CF");

// 3. Bank Peer Comps scatter + sortable table + median footer
const compsHtml = app.renderBankCompsPaneHtml({{
  data: {{
    banks: [
      {{ source_key: "bawag", ticker: "BGAV", name: "BAWAG Group", p_to_tbv: 1.85, rotbv_pct: 21.2, pe_ltm: 8.7, implied_coe_pct: 11.5, cet1_ratio_pct: 17.1, cet1_mda_headroom_bps: 350, cost_to_income_pct: 36.2, operating_jaws_pp: 3.1, cost_of_risk_bps: 28, npl_ratio_pct: 1.13, bs_period: "2026-Q3" }},
      {{ source_key: "natwest", ticker: "NWG", name: "NatWest Group", p_to_tbv: 1.35, rotbv_pct: 20.4, pe_ltm: 7.4, implied_coe_pct: 15.1, cet1_ratio_pct: 14.0, cost_of_risk_bps: 13, bs_period: "FY2025" }},
    ],
    medians: {{ p_to_tbv: 1.6, rotbv_pct: 20.8, pe_ltm: 8.05, implied_coe_pct: 13.3, cet1_ratio_pct: 15.55, cost_of_risk_bps: 20.5 }},
  }},
}});
assert.ok(compsHtml.includes("P / TBV vs. RoTBV Regression (2 Banks)"), "Scatter plot should render for >=2 banks");
assert.ok(compsHtml.includes("bank-comps-scatter-svg"), "Scatter SVG should be present");
assert.ok(compsHtml.includes("Median (2)"), "Median footer row should render");

const dated = app.renderBankCompsPaneHtml({{ data: {{ banks: [
  {{ source_key: "demo", ticker: "TEST", name: "Test Group", bs_period_end: "2025-09-30",
     net_income_period_end: "2024-12-31", cet1_ratio_pct: 14.7, cet1_ratio_basis: "phased_in",
     cet1_ratios_by_basis: {{phased_in: 14.7, fully_implemented: 14.4}}, cet1_ratio_estimated: true,
     cet1_mda_headroom_bps: 390, cet1_mda_evidence: {{ at1_gap_bps: 10 }} }}
], medians: {{}} }} }});
assert.ok(dated.includes("Book 2025-09-30 · Income 2024-12-31 · CoE withheld"));
assert.ok(dated.includes("phased in · 14.40% fully implemented · estimated"));
assert.ok(dated.includes("Issuer-reported · unverified · 10 bp AT1 gap"));

// 4. Names in a crowded chart cover neither each other nor a point; followed banks come first
const crowd = Array.from({{ length: 40 }}, (_, i) => ({{
  cx: 200 + ((i * 37) % 160), cy: 100 + ((i * 53) % 90), label: `BANK${{i}}`, first: i >= 34,
}}));
const area = {{ left: 40, right: 600, top: 0, bottom: 300 }};
const spots = app.placeScatterLabels(crowd, area);
const boxes = spots.map((s, i) => {{
  if (!s) return null;
  const w = crowd[i].label.length * 7;
  const x1 = s.anchor === "start" ? s.x : s.anchor === "end" ? s.x - w : s.x - w / 2;
  return {{ i, x1, x2: x1 + w, y1: s.y - 9, y2: s.y + 2 }};
}}).filter(Boolean);
const meet = (a, b) => a.x1 < b.x2 && a.x2 > b.x1 && a.y1 < b.y2 && a.y2 > b.y1;
for (const a of boxes) {{
  assert.ok(a.x1 >= area.left && a.x2 <= area.right && a.y1 >= area.top && a.y2 <= area.bottom);
  for (const b of boxes) assert.ok(a === b || !meet(a, b), `names ${{a.i}} and ${{b.i}} overlap`);
  crowd.forEach((p, i) => assert.ok(i === a.i || !meet(a, {{ x1: p.cx - 5, x2: p.cx + 5, y1: p.cy - 5, y2: p.cy + 5 }})));
}}
assert.ok(boxes.length > 12 && boxes.length < 40, `${{boxes.length}} names`);
assert.ok([34, 35, 36, 37].every((i) => spots[i]), "followed banks keep their names");
assert.deepEqual(app.placeScatterLabels([{{ cx: 100, cy: 100, label: "A" }}], area), [{{ x: 108, y: 104, anchor: "start" }}]);
assert.ok(app.renderBankCompsScatterSvg([{{ source_key: "a", p_to_tbv: 1, rotbv_pct: 9 }}, {{ source_key: "b", p_to_tbv: 2, rotbv_pct: 15 }}], 1208).includes('viewBox="0 0 1208 '));
assert.ok(compsHtml.includes("+3.1 pp"), "Jaws column should render in pp");
"""
    _run_node(script)


def test_bank_ebit_guard_and_ltm_bridge_fallback() -> None:
    """Bug 1 & 2: Reject EBIT mislabelled as operating_income (>100% C/I) and fall back LTM BS bridge to base FY."""
    obs = [
        # FY2025 with bogus ProfitLossFromOperatingActivities as operating_income AND real revenue
        {
            **_obs("operating_income", 2025, "FY", "12M", 8_439e6, "2025-12-31"),
            "concept": "ifrs-full:ProfitLossFromOperatingActivities",
        },
        _obs("revenue", 2025, "FY", "12M", 27_254e6, "2025-12-31"),
        _obs("operating_expenses", 2025, "FY", "12M", -17_338e6, "2025-12-31"),
        _obs("pretax_income", 2025, "FY", "12M", 8_803e6, "2025-12-31"),
        _obs("net_income", 2025, "FY", "12M", 7_032e6, "2025-12-31"),
        # 2025 & 2026 9M YTD so LTM is computed (as of 2026-Q3), while BS bridge stops at FY2025
        _obs("net_income", 2025, "Q3", "9M", 5_100e6, "2025-09-30"),
        _obs("net_income", 2026, "Q3", "9M", 5_375e6, "2026-09-30"),
    ]
    bridge = {
        "FY2024": {
            "period_end": "2024-12-31",
            "currency": "EUR",
            "total_equity": 60_000e6,
            "nci": 0.0,
            "at1_equity": 0.0,
            "book_value": 60_000e6,
            "intangibles": 4_703e6,
            "tangible_book_value": 55_297e6,
        },
        "FY2025": {
            "period_end": "2025-12-31",
            "currency": "EUR",
            "total_equity": 60_000e6,
            "nci": 0.0,
            "at1_equity": 0.0,
            "book_value": 60_000e6,
            "intangibles": 4_701e6,
            "tangible_book_value": 55_299e6,
        },
    }
    built = build_financial_statements(
        obs, periodicity="combined", template="bank", bank_bs_bridge=bridge
    )
    ratios = {r["key"]: r for r in built["ratios"]}
    # Must use 27,254M revenue (C/I = 63.6%), NOT 8,439M EBIT (205.5%)
    assert ratios["cost_to_income_computed_pct"]["values"]["FY2025"]["val"] == 63.6
    # LTM RoTBV must fall back to FY2025 BS bridge instead of None
    assert "LTM" in ratios["rotbv_pct"]["values"]
    assert ratios["rotbv_pct"]["values"]["LTM"]["val"] > 10.0


def test_extract_bank_pnl_from_tree_covers_db_boc_nbg_and_italian_prefixes() -> None:
    """Bug 3 & 4: Concept matching, Italian row prefixes, NII+noninterest OpInc, and OpInc-PPP OpEx."""
    db_tree = {
        "has_as_reported": True,
        "unit": "EUR",
        "periods": ["FY2025"],
        "period_meta": {"FY2025": {"period_end": "2025-12-31"}},
        "rows": [
            {
                "label": "Net interest income",
                "concept": "ifrs-full:InterestRevenueExpense",
                "is_abstract": False,
                "values": {"FY2025": {"val": 15_673e6, "unit": "EUR", "duration": "12M"}},
            },
            {
                "label": "Total noninterest income",
                "concept": "db:TotalNoninterestIncome",
                "is_abstract": False,
                "values": {"FY2025": {"val": 15_761e6, "unit": "EUR", "duration": "12M"}},
            },
            {
                "label": "Total noninterest expenses",
                "concept": "db:NoninterestExpenses",
                "is_abstract": False,
                "values": {"FY2025": {"val": 20_658e6, "unit": "EUR", "duration": "12M"}},
            },
            {
                "label": "Profit (loss), attributable to owners of parent",
                "concept": "ifrs-full:ProfitLossAttributableToOwnersOfParent",
                "is_abstract": False,
                "values": {"FY2025": {"val": 6_606e6, "unit": "EUR", "duration": "12M"}},
            },
        ],
    }
    db_obs = {o["metric_key"]: o for o in extract_bank_pnl_from_tree(db_tree, source_key="db")}
    assert db_obs["operating_income"]["value"] == 31_434e6
    assert db_obs["operating_expenses"]["value"] == 20_658e6
    assert db_obs["net_income"]["value"] == 6_606e6

    boc_tree = {
        "has_as_reported": True,
        "unit": "EUR",
        "periods": ["FY2025"],
        "period_meta": {"FY2025": {"period_end": "2025-12-31"}},
        "rows": [
            {
                "label": "120.   Net interest and other banking income",
                "concept": "pdf:pnl:main:120_net_interest_and_other_banking_income",
                "is_abstract": False,
                "values": {"FY2025": {"val": 1_039e6, "unit": "EUR", "duration": "12M"}},
            },
            {
                "label": "Operating profit before credit losses and impairments",
                "concept": "ban:OperatingProfitBeforeCreditLossesAndImpairments",
                "is_abstract": False,
                "values": {"FY2025": {"val": 611e6, "unit": "EUR", "duration": "12M"}},
            },
        ],
    }
    boc_obs = {o["metric_key"]: o for o in extract_bank_pnl_from_tree(boc_tree, source_key="boc")}
    assert boc_obs["operating_income"]["value"] == 1_039e6
    assert boc_obs["operating_expenses"]["value"] == 428e6


def test_bank_italian_curly_apostrophe_pnl_credit_card_book_and_partial_opex() -> None:
    """Verify v0.47.2 fixes:
    1. Italian Bank-of-Italy P&L rows with curly apostrophe prefer parent net income over group.
    2. Digital banks splitting CreditCardReceivables + LoansAndAdvancesToCustomers sum both for CoR & LDR.
    3. Partial G&A concepts are not mapped to total operating_expenses in ESEF_IFRS_CONCEPT_MAP.
    """
    # 1. Bank-of-Italy PDF P&L labels (curly apostrophe \u2019)
    ita_tree = {
        "has_as_reported": True,
        "unit": "EUR",
        "periods": ["FY2025"],
        "period_meta": {"FY2025": {"period_end": "2025-12-31"}},
        "rows": [
            {
                "label": "290.   Income (Loss) before tax from continuing operations",
                "concept": "pdf:pnl:main:290_income_loss_before_tax_from_continuing_operations",
                "is_abstract": False,
                "values": {"FY2025": {"val": 12_645e6, "unit": "EUR", "duration": "12M"}},
            },
            {
                "label": "300.   Taxes on income from continuing operations",
                "concept": "pdf:pnl:main:300_taxes_on_income_from_continuing_operations",
                "is_abstract": False,
                "values": {"FY2025": {"val": -3_304e6, "unit": "EUR", "duration": "12M"}},
            },
            {
                "label": "330.   Net income (loss)",
                "concept": "pdf:pnl:main:330_net_income_loss",
                "is_abstract": False,
                "values": {"FY2025": {"val": 9_341e6, "unit": "EUR", "duration": "12M"}},
            },
            {
                "label": "350.   Parent Company\u2019s net income (loss)",
                "concept": "pdf:pnl:main:350_parent_company_s_net_income_loss",
                "is_abstract": False,
                "values": {"FY2025": {"val": 9_321e6, "unit": "EUR", "duration": "12M"}},
            },
        ],
    }
    ita_obs = {o["metric_key"]: o for o in extract_bank_pnl_from_tree(ita_tree, source_key="ita")}
    assert ita_obs["pretax_income"]["value"] == 12_645e6
    assert ita_obs["income_tax"]["value"] == -3_304e6
    # Parent-attributable (priority 10) must win over group-level Net income (loss) (priority 8)
    assert ita_obs["net_income"]["value"] == 9_321e6

    # 2. Credit card receivables + loans combined for CoR and LDR
    cc_bs_tree = {
        "has_as_reported": True,
        "unit": "USD",
        "periods": ["FY2024", "FY2025"],
        "period_meta": {
            "FY2024": {"period_end": "2024-12-31"},
            "FY2025": {"period_end": "2025-12-31"},
        },
        "rows": [
            {
                "label": "Credit card receivables",
                "concept": "nu:CreditCardReceivables1",
                "is_abstract": False,
                "values": {
                    "FY2024": {"val": 12_260e6, "unit": "USD"},
                    "FY2025": {"val": 18_270e6, "unit": "USD"},
                },
            },
            {
                "label": "Loans to customers",
                "concept": "ifrs-full:LoansAndAdvancesToCustomers",
                "is_abstract": False,
                "values": {
                    "FY2024": {"val": 5_320e6, "unit": "USD"},
                    "FY2025": {"val": 9_420e6, "unit": "USD"},
                },
            },
            {
                "label": "Total equity",
                "concept": "ifrs-full:Equity",
                "is_abstract": False,
                "values": {
                    "FY2024": {"val": 7_600e6, "unit": "USD"},
                    "FY2025": {"val": 11_100e6, "unit": "USD"},
                },
            },
        ],
    }
    bridge = extract_bank_equity_bridge_from_bs_tree(cc_bs_tree)
    assert bridge["FY2024"]["total_customer_credit"] == 17_580e6
    assert bridge["FY2025"]["total_customer_credit"] == 27_690e6

    obs = [
        _obs(
            "loans_and_advances",
            2024,
            "FY",
            "instant",
            5_320e6,
            "2024-12-31",
            statement="bs",
            currency="USD",
        ),
        _obs(
            "loans_and_advances",
            2025,
            "FY",
            "instant",
            9_420e6,
            "2025-12-31",
            statement="bs",
            currency="USD",
        ),
        _obs(
            "customer_deposits",
            2025,
            "FY",
            "instant",
            41_900e6,
            "2025-12-31",
            statement="bs",
            currency="USD",
        ),
        _obs("loan_loss_provisions", 2025, "FY", "12M", -4_200e6, "2025-12-31", currency="USD"),
        _obs("net_income", 2025, "FY", "12M", 2_870e6, "2025-12-31", currency="USD"),
    ]
    built = build_financial_statements(
        obs, periodicity="annual", template="bank", bank_bs_bridge=bridge
    )
    ratios = {r["key"]: r for r in built["ratios"]}
    # CoR = 4,200 / avg(17,580, 27,690) = 4,200 / 22,635 = 1855.5 bps (~1856 bps, not ~5700 bps)
    assert 1850 <= ratios["cost_of_risk_bps"]["values"]["FY2025"]["val"] <= 1860
    # LDR = 27,690 / 41,900 = 66.1% (not 22.5%)
    assert 65.5 <= ratios["ldr_pct"]["values"]["FY2025"]["val"] <= 66.5

    # 3. Partial G&A concepts must not map to total operating_expenses
    assert "GeneralAndAdministrativeExpense" not in ESEF_IFRS_CONCEPT_MAP
    assert "AdministrativeExpense" not in ESEF_IFRS_CONCEPT_MAP


def test_bank_capital_v2_liquidity_at1_pnl_checks_and_comps_xlsx() -> None:
    """Verify v0.48.0:
    1. BANK_CAPITAL_EXTRACTOR_VERSION bumped to v2 with lcr, nsfr, at1_coupon + keyword selection.
    2. Bank P&L sanity checks flag C/I outside [15%, 95%], PPP mismatch, and stale NI period.
    3. build_bank_comps_xlsx produces Bank Comps + Checks tabs with live MEDIAN & Implied CoE formulas.
    4. renderBankCompsPaneHtml renders Export .xlsx link and warning badge when warn_count > 0.
    """
    import io
    import openpyxl

    from filings_library.llm_financials import (
        BANK_CAPITAL_EXTRACTOR_VERSION,
        BANK_CAPITAL_METRICS,
        build_bank_capital_extraction_prompt,
        select_bank_capital_sections,
    )
    from filings_library.xlsx_export import build_bank_comps_xlsx

    # 1. Extractor v2 metrics, keywords, and prompt
    assert BANK_CAPITAL_EXTRACTOR_VERSION == "llm-bank-capital-2"
    for key in ("lcr", "nsfr", "at1_coupon", "cet1_mda_requirement"):
        assert key in BANK_CAPITAL_METRICS
    secs = select_bank_capital_sections(
        [
            {
                "locator": "page:12",
                "title": "Liquidity and Funding",
                "markdown": "Group LCR stood at 148% and NSFR at 129% at year-end. AT1 coupon was EUR 95m.",
            }
        ]
    )
    assert len(secs) == 1
    prompt = build_bank_capital_extraction_prompt(company_name="Synth Bank", sections=secs)
    assert "lcr:" in prompt and "nsfr:" in prompt and "at1_coupon:" in prompt

    # 2. Bank P&L sanity checks: C/I > 95% warn, PPP mismatch warn, stale NI period warn
    bad_obs = [
        _obs("operating_income", 2025, "FY", "12M", 1_000e6, "2025-12-31"),
        _obs("operating_expenses", 2025, "FY", "12M", -1_100e6, "2025-12-31"),  # 110% C/I
        _obs("pre_provision_profit", 2025, "FY", "12M", 500e6, "2025-12-31"),  # mismatches -100M
        _obs("net_income", 2024, "FY", "12M", 300e6, "2024-12-31"),  # lags FY2025 OpInc
    ]
    built_bad = build_financial_statements(bad_obs, periodicity="annual", template="bank")
    by_chk = {c["check_id"]: c for c in built_bad["checks"]}
    assert by_chk["bank_cost_to_income_sanity"]["status"] == "warn"
    assert by_chk["bank_ppp_tieout"]["status"] == "warn"
    assert by_chk["bank_ni_period_freshness"]["status"] == "warn"

    good_obs = [
        _obs("operating_income", 2025, "FY", "12M", 1_000e6, "2025-12-31"),
        _obs("operating_expenses", 2025, "FY", "12M", -450e6, "2025-12-31"),
        _obs("pre_provision_profit", 2025, "FY", "12M", 550e6, "2025-12-31"),
        _obs("net_income", 2025, "FY", "12M", 350e6, "2025-12-31"),
    ]
    built_good = build_financial_statements(good_obs, periodicity="annual", template="bank")
    by_chk_good = {c["check_id"]: c for c in built_good["checks"]}
    assert by_chk_good["bank_cost_to_income_sanity"]["status"] == "pass"
    assert by_chk_good["bank_ppp_tieout"]["status"] == "pass"
    assert by_chk_good["bank_ni_period_freshness"]["status"] == "pass"

    # 3. Bank Comps Excel workbook with live formulas + Checks tab
    comps_payload = {
        "banks": [
            {
                "source_key": "synth-a",
                "ticker": "SYNA",
                "name": "Synth Bank A",
                "bs_period": "FY2025",
                "p_to_tbv": 1.25,
                "rotbv_pct": 18.0,
                "pe_ltm": 7.5,
                "total_shareholder_yield_pct": 9.2,
                "cet1_ratio_pct": 14.5,
                "cet1_mda_headroom_bps": 320,
                "cost_to_income_pct": 42.0,
                "operating_jaws_pp": 2.5,
                "cost_of_risk_bps": 28,
                "npl_ratio_pct": 1.5,
                "warn_count": 1,
                "warn_messages": ["FY2025: Cost / Income outside plausible range"],
            },
            {
                "source_key": "synth-b",
                "ticker": "SYNB",
                "name": "Synth Bank B",
                "bs_period": "FY2025",
                "p_to_tbv": 1.50,
                "rotbv_pct": 21.0,
                "pe_ltm": 8.0,
                "total_shareholder_yield_pct": 8.0,
                "cet1_ratio_pct": 15.0,
                "cet1_mda_headroom_bps": 400,
                "cost_to_income_pct": 38.0,
                "operating_jaws_pp": 4.0,
                "cost_of_risk_bps": 22,
                "npl_ratio_pct": 1.1,
                "warn_count": 0,
                "warn_messages": [],
            },
        ]
    }
    raw_xlsx = build_bank_comps_xlsx(comps_payload)
    wb = openpyxl.load_workbook(io.BytesIO(raw_xlsx), data_only=False)
    assert wb.sheetnames == ["Bank Comps", "Checks"]
    ws = wb["Bank Comps"]
    assert ws["G3"].value == '=IF(AND(ISNUMBER(D3),ISNUMBER(E3),D3>0,E3>0),E3/D3,"")'
    assert ws["D5"].value == "=MEDIAN(D3:D4)"
    assert ws["O5"].value == "=SUM(O3:O4)"
    ws_chk = wb["Checks"]
    assert ws_chk["A2"].value == "SYNA"
    assert "Cost / Income" in str(ws_chk["C2"].value)
    wb.close()

    # 4. Frontend Bank Comps Export button + warning badge
    script = f"""
import assert from "node:assert/strict";
globalThis.window = {{ location: {{ origin: "http://localhost", pathname: "/filings", search: "" }}, addEventListener: () => {{}} }};
globalThis.document = {{ querySelector: () => null, querySelectorAll: () => [], getElementById: () => null, addEventListener: () => {{}} }};
const app = await import({json.dumps(APP_JS.as_uri())});
const html = app.renderBankCompsPaneHtml({{
  data: {{
    banks: [
      {{ source_key: "syna", ticker: "SYNA", name: "Synth A", p_to_tbv: 1.25, rotbv_pct: 18.0, warn_count: 2, warn_messages: ["Warn 1", "Warn 2"] }},
    ],
    medians: {{ p_to_tbv: 1.25, rotbv_pct: 18.0 }},
  }},
}});
assert.ok(html.includes('/api/banks/comps/export/xlsx'), "Export .xlsx button should be present");
assert.ok(html.includes('bank-comps-warn-badge'), "Warning badge should render for warn_count > 0");
assert.ok(html.includes('Warn 1'), "Warning tooltip should include warn_messages");
"""
    _run_node(script)


def test_bank_root_causes_interim_intangibles_eba_npl_and_fy_jan1_date() -> None:
    """Verify systemic root-cause fixes:
    1. Interim BS bridge carries forward prior FY intangibles when omitted so TBV != BV.
    2. bank_npl_ratio_tieout accepts EBA total-EAD denominators (implied 1x-3x reported) while flagging scale errors.
    3. FY period_end=(FY+1)-01-01 normalizes to FY-12-31, while Q2 52-week Jan-1 dates are preserved.
    """
    # 1. Interim intangibles carry-forward + 2. EBA NPL tie-out + 3. FY Jan-1 normalization
    obs = [
        _obs("net_income", 2025, "FY", "12M", 9_321e6, "2026-01-01"),
        _obs("net_income", 2026, "Q2", "3M", 2_400e6, "2026-01-01"),  # 52-week Q2 must NOT shift
        _obs("loans_and_advances", 2025, "FY", "instant", 250_000e6, "2025-12-31", statement="bs"),
        _obs(
            "npl_gross", 2025, "FY", "instant", 5_750e6, "2025-12-31", statement="capital"
        ),  # 2.30% of loans
        _obs(
            "npl_ratio", 2025, "FY", "instant", 0.0110, "2025-12-31", statement="capital"
        ),  # 1.10% EBA EAD
    ]
    bridge = {
        "FY2025": {
            "currency": "EUR",
            "period_end": "2025-12-31",
            "total_equity": 52_000e6,
            "nci": 100e6,
            "at1_equity": 0.0,
            "book_value": 51_900e6,
            "intangibles": 9_000e6,
            "tangible_book_value": 42_900e6,
        },
        "2026-Q3": {
            "currency": "EUR",
            "period_end": "2026-09-30",
            "total_equity": 52_200e6,
            "nci": 130e6,
            "at1_equity": 0.0,
            "book_value": 52_070e6,
            "intangibles": None,  # omitted in interim databook
            "tangible_book_value": 52_070e6,
        },
    }
    built = build_financial_statements(
        obs, periodicity="combined", template="bank", bank_bs_bridge=bridge
    )
    # FY2025 date normalized from 2026-01-01 -> 2025-12-31; Q2 2026-01-01 preserved
    assert built["period_meta"]["FY2025"]["period_end"] == "2025-12-31"
    assert built["period_meta"]["2026-Q2"]["period_end"] == "2026-01-01"
    # EBA NPL tie-out passes (2.30% implied vs 1.10% reported is within 1x-3x)
    npl_chks = [c for c in built["checks"] if c["check_id"] == "bank_npl_ratio_tieout"]
    assert len(npl_chks) == 1 and npl_chks[0]["status"] == "pass"
    # Interim 2026-Q3 TBV carried forward FY2025 9,000M intangibles -> 43,070M (not 52,070M)
    vi = built["valuation_inputs"]
    assert vi["bs_period"] == "2026-Q3"
    assert vi["intangibles"] == 9_000e6
    assert vi["tangible_book_value"] == 43_070e6


def test_issue_34_derived_npl_ratio_aq_v2_and_first_paint_bank_subtabs() -> None:
    """Verify #34 fixes:
    1. Derive npl_ratio = npl_gross / loans_and_advances when reported npl_ratio is absent.
    2. BANK_AQ_EXTRACTOR_VERSION bumped to v2 with UK/French credit-impaired/doubtful-outstandings keywords.
    3. renderCompanyFinancialsPaneHtml uses activeComp.template='bank' on first paint (before facts load).
    """
    from filings_library.llm_financials import (
        BANK_AQ_EXTRACTOR_VERSION,
        select_bank_asset_quality_sections,
    )

    # 1. Derived NPL ratio when npl_ratio is missing
    obs = [
        _obs("loans_and_advances", 2025, "FY", "instant", 10_000e6, "2025-12-31", statement="bs"),
        _obs("npl_gross", 2025, "FY", "instant", 240e6, "2025-12-31", statement="capital"),
        _obs("net_income", 2025, "FY", "12M", 400e6, "2025-12-31"),
    ]
    built = build_financial_statements(obs, periodicity="annual", template="bank")
    ratios = {r["key"]: r for r in built["ratios"]}
    assert ratios["npl_ratio_pct"]["values"]["FY2025"]["val"] == 2.4

    # 2. AQ v2 version & UK/French keyword selection
    assert BANK_AQ_EXTRACTOR_VERSION == "llm-bank-aq-2"
    secs = select_bank_asset_quality_sections(
        [
            {
                "locator": "page:44",
                "title": "Credit Risk",
                "markdown": "Gross doubtful outstandings stood at EUR 14.2bn (2.9% of gross carrying amount); credit-impaired loans.",
            }
        ]
    )
    assert len(secs) == 1

    # 3. First-paint bank subtabs when facts=null and valuation=null, using activeComp.template='bank'
    script = f"""
import assert from "node:assert/strict";
globalThis.window = {{ location: {{ origin: "http://localhost", pathname: "/filings", search: "" }}, addEventListener: () => {{}} }};
globalThis.document = {{ querySelector: () => null, querySelectorAll: () => [], getElementById: () => null, addEventListener: () => {{}} }};
const app = await import({json.dumps(APP_JS.as_uri())});
const html = app.renderCompanyFinancialsPaneHtml({{
  activeComp: {{ has_as_reported: true, has_company_facts: true, template: "bank" }},
  selectedCompany: "unicredit",
  subtab: "pnl",
  ar: {{ has_as_reported: true, available_statements: ["pnl", "bs", "cf"], periods: ["FY2025"], rows: [] }},
  facts: null,
  valuation: null,
}});
const ratiosIdx = html.indexOf('data-fin-subtab="ratios"');
const cfIdx = html.indexOf('data-fin-subtab="cf"');
assert.ok(html.includes("Capital, Ratios &amp; Valuation"), "Bank ratios label should render on first paint");
assert.ok(ratiosIdx > 0 && cfIdx > ratiosIdx, "Bank subtab order should place Ratios before Cash Flow on first paint");
"""
    _run_node(script)


def test_valuation_takes_the_newest_year_without_a_balance_sheet_tree() -> None:
    obs = [
        o
        for year, profit in ((2023, 300e6), (2024, 200e6), (2025, 100e6))
        for o in (
            _obs("net_income", year, "FY", "12M", profit, f"{year}-12-31"),
            _obs(
                "stockholders_equity", year, "FY", "instant", 2e9, f"{year}-12-31", statement="bs"
            ),
            _obs(
                "cost_to_income",
                year,
                "FY",
                "12M",
                profit / 1e7,
                f"{year}-12-31",
                statement="capital",
            ),
        )
    ]
    inputs = build_financial_statements(obs, periodicity="combined", template="bank")[
        "valuation_inputs"
    ]
    assert (inputs["net_income_period"], inputs["net_income"]) == ("FY2025", 100e6)
    assert inputs["bs_period"] == "FY2025"
