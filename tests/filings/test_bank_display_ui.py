"""Tests for Bank Valuation & Bank Peer Comps UI rendering in app.js.

Covers zero-growth full-payout Implied CoE (no balance dependency), opening/closing avg RoTBV,
ordinary_income_period_end vs legacy net_income_period_end, provenance links,
accessible withheld/missing reasons without hover, scope-aware medians/counts and xlsx link,
capital verification ('Reconciled' for arithmetic, 'N/A' for not_applicable),
MDA evidence method ('calculated' vs 'reported'), scatter tooltips, and safe HTML escaping.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

APP_JS = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "filings_library"
    / "web_static"
    / "assets"
    / "app.js"
)


def _run_node(script: str) -> str:
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc.stdout


def test_company_bank_valuation_pane_displays_zero_growth_coe_dates_provenance_and_verification() -> (
    None
):
    script = f"""
import assert from "node:assert/strict";
globalThis.window = {{ location: {{ origin: "http://localhost", pathname: "/filings", search: "" }}, addEventListener: () => {{}} }};
globalThis.document = {{ querySelector: () => null, querySelectorAll: () => [], getElementById: () => null, addEventListener: () => {{}} }};
const app = await import({json.dumps(APP_JS.as_uri())});

// 1. Positive ordinary earnings with zero-growth full-payout CoE, arithmetic Reconciled CET1,
//    calculated MDA evidence, opening_tbv_date, ordinary_income_period_end != net_income_period_end
const val = {{
  template: "bank",
  currency: "EUR",
  bs_period: "2026-Q3",
  bs_period_end: "2026-09-30",
  opening_tbv_date: "2025-09-30",
  intangibles_carried_from: "2025-12-31",
  p_to_tbv: 1.25,
  tangible_book_value: 40e9,
  tbv_per_share: 25.0,
  rotbv_pct: 17.2,
  rotbv_basis: "avg",
  ordinary_net_income: 6.5e9,
  ordinary_income_period_end: "2026-09-30",
  net_income_period_end: "2025-12-31",
  ordinary_income_evidence: {{
    detail: "LTM ordinary profit net of AT1",
    document_id: "doc-ord-1",
    locator: "page:12",
  }},
  pe_ltm: 7.7,
  pe_ltm_nm: false,
  implied_coe_pct: 13.0,
  cet1_ratio_pct: 14.9,
  cet1_ratio_period_end: "2026-09-30",
  cet1_ratio_verification_status: "verified",
  cet1_verification_method: "arithmetic",
  cet1_scope: "pro_forma",
  cet1_scope_evidence: {{
    detail: "Pro forma for announced buyback",
    document_id: "doc-cet1-1",
    locator: "page:8",
  }},
  cet1_mda_headroom_bps: 360,
  cet1_mda_headroom_verification_status: "verified",
  cet1_mda_evidence: {{
    method: "calculated",
    at1_gap_bps: 40,
    detail: "CET1 less SREP MDA",
    document_id: "doc-mda-1",
    locator: "page:9",
  }},
}};
const html = app.renderRatiosValuationPaneHtml({{ template: "bank", ratios_periods: ["2026-Q3"], ratios: [] }}, val);
// Zero-growth & full payout assumption; NOT RoTBV / (P/TBV)
assert.ok(html.includes("13.0%"), "Implied CoE value should render");
assert.ok(/zero-growth|g\\s*=\\s*0%/i.test(html), "CoE should state zero-growth assumption");
assert.ok(/full payout/i.test(html), "CoE should state full payout assumption");
assert.ok(!html.includes("RoTBV / (P/TBV)"), "CoE must not claim RoTBV / (P/TBV)");
// Uses ordinary_income_period_end (2026-09-30) rather than legacy net_income_period_end (2025-12-31) for P/E & CoE
assert.ok(html.includes("2026-09-30"), "ordinary_income_period_end should be shown");
assert.ok(html.includes("2025-09-30"), "opening_tbv_date should be shown on RoTBV");
assert.ok(html.includes("data-jump-doc=\\"doc-ord-1\\""), "ordinary_income_evidence should render provenance link");
assert.ok(html.includes("data-jump-locator=\\"page:12\\""), "ordinary_income_evidence locator should be wired");
// Capital verification & scope
assert.ok(html.includes("Reconciled"), "arithmetic verification must display Reconciled");
assert.ok(html.includes("pro forma"), "cet1_scope pro_forma should be shown");
assert.ok(html.includes("Calculated"), "cet1_mda_evidence method=calculated must display Calculated");
assert.ok(!html.includes("40 bp AT1 gap"), "A binding total-capital tier need not imply an AT1 gap");
assert.ok(!html.includes("Issuer-reported"), "method=calculated must not display Issuer-reported");

// 2. Withheld RoTBV, non-positive earnings, N/A CET1 scope, and XSS escaping
const withheldVal = {{
  template: "bank",
  currency: "EUR",
  bs_period: "FY2025",
  bs_period_end: "2025-12-31",
  p_to_tbv: 0.8,
  tangible_book_value: 10e9,
  rotbv_pct: null,
  ordinary_income_period_end: null,
  net_income_period_end: "2023-06-30",
  return_warning: "Opening TBV missing <script>alert(1)</script>",
  pe_ltm: null,
  pe_ltm_nm: true,
  implied_coe_pct: null,
  income_warning: "Non-positive ordinary earnings",
  cet1_ratio_pct: null,
  cet1_scope: "not_applicable",
  cet1_scope_evidence: {{ detail: "Non-bank holding" }},
}};
const wHtml = app.renderRatiosValuationPaneHtml({{ template: "bank", ratios_periods: ["FY2025"], ratios: [] }}, withheldVal);
assert.ok(!wHtml.includes("2023-06-30"), "Unqualified profit date must not become an ordinary date");
assert.ok(wHtml.includes("Opening TBV missing &lt;script&gt;alert(1)&lt;/script&gt;"), "return_warning must be visible and escaped");
assert.ok(!wHtml.includes("<script>"), "raw script tag must never appear");
assert.ok(wHtml.includes("Non-positive ordinary earnings"), "income_warning must be visible without hover");
assert.ok(wHtml.includes("N/A"), "not_applicable CET1 scope must display N/A");
assert.ok(wHtml.includes("Non-bank holding"), "cet1_scope_evidence detail must be visible");
assert.ok(!wHtml.includes("Pending Pillar 3"), "not_applicable CET1 must not say Pending Pillar 3");
"""
    _run_node(script)


def test_bank_comps_table_chart_counts_scope_xlsx_link_and_accessible_reasons() -> None:
    script = f"""
import assert from "node:assert/strict";
globalThis.window = {{ location: {{ origin: "http://localhost", pathname: "/filings", search: "" }}, addEventListener: () => {{}} }};
globalThis.document = {{ querySelector: () => null, querySelectorAll: () => [], getElementById: () => null, addEventListener: () => {{}} }};
const app = await import({json.dumps(APP_JS.as_uri())});

const data = {{
  banks: [
    {{
      source_key: "alpha",
      ticker: "ALPH",
      name: "Alpha Bank",
      followed: true,
      bs_period: "2026-Q3",
      bs_period_end: "2026-09-30",
      opening_tbv_date: "2025-09-30",
      ordinary_income_period_end: "2026-06-30",
      net_income_period_end: "2025-12-31",
      ordinary_income_evidence: {{ detail: "H1+2H ordinary", document_id: "d1", locator: "p:4" }},
      p_to_tbv: 1.2,
      rotbv_pct: 16.0,
      pe_ltm: 8.0,
      implied_coe_pct: 12.5,
      cet1_ratio_pct: 15.1,
      cet1_ratio_period_end: "2026-09-30",
      cet1_ratio_verification_status: "verified",
      cet1_verification_method: "arithmetic",
      cet1_scope: "regulatory",
      cet1_mda_headroom_bps: 380,
      cet1_mda_headroom_verification_status: "verified",
      cet1_mda_evidence: {{ method: "calculated", detail: "SREP calc" }},
    }},
    {{
      source_key: "beta",
      ticker: "BETA",
      name: "Beta Financial",
      followed: false,
      bs_period: "FY2025",
      bs_period_end: "2025-12-31",
      p_to_tbv: 1.4,
      rotbv_pct: null,
      return_warning: "No opening TBV",
      pe_ltm: null,
      pe_ltm_nm: true,
      implied_coe_pct: null,
      income_warning: "Loss-making LTM <b>bad</b>",
      intangibles_carried_from: "2024-12-31",
      cet1_ratio_pct: null,
      cet1_scope: "not_applicable",
      cet1_scope_evidence: {{ detail: "Not a bank" }},
      cet1_mda_headroom_bps: null,
    }},
    {{
      source_key: "gamma",
      ticker: "GAMM",
      name: "Gamma Bank",
      followed: false,
      bs_period: "FY2025",
      bs_period_end: "2025-12-31",
      opening_tbv_date: "2024-12-31",
      ordinary_income_period_end: "2025-12-31",
      p_to_tbv: 1.6,
      rotbv_pct: 19.0,
      pe_ltm: 9.0,
      implied_coe_pct: 11.1,
      cet1_ratio_pct: 14.0,
      cet1_ratio_period_end: "2025-12-31",
      cet1_ratio_estimated: true,
      cet1_ratio_verification_status: "unverified",
    }},
  ],
  medians: {{ p_to_tbv: 1.4, rotbv_pct: 17.5, pe_ltm: 8.5, implied_coe_pct: 11.8, cet1_ratio_pct: 14.55, cet1_mda_headroom_bps: 380 }},
  counts: {{ p_to_tbv: 3, rotbv_pct: 2, pe_ltm: 2, implied_coe_pct: 2, cet1_ratio_pct: 2, cet1_mda_headroom_bps: 1, npl_ratio_pct: 0 }},
  medians_followed: {{ p_to_tbv: 1.2, rotbv_pct: 16.0, pe_ltm: 8.0, implied_coe_pct: 12.5, cet1_ratio_pct: 15.1, cet1_mda_headroom_bps: 380 }},
  counts_followed: {{ p_to_tbv: 1, rotbv_pct: 1, pe_ltm: 1, implied_coe_pct: 1, cet1_ratio_pct: 1, cet1_mda_headroom_bps: 1, npl_ratio_pct: 0 }},
}};

const allHtml = app.renderBankCompsPaneHtml({{ data, scope: "all" }});
// 1. No false "CoE withheld" when bs_period_end != ordinary_income_period_end (Alpha has CoE 12.5%)
assert.ok(!allHtml.includes("CoE withheld"), "Date difference must not claim CoE withheld");
assert.ok(allHtml.includes("12.5%"), "Alpha CoE should render");
// 2. Zero-growth & full-payout assumption explained
assert.ok(/zero-growth/i.test(allHtml) && /full[- ]payout/i.test(allHtml), "Comps view should state zero-growth & full-payout CoE");
// 3. Export link for scope=all
assert.ok(allHtml.includes('href="/api/banks/comps/export/xlsx"'), "scope=all export link has no scope query");
// 4. Eligible counts in median row (including n=0 for empty metric)
assert.ok(allHtml.includes("n=3") && allHtml.includes("n=2") && allHtml.includes("n=0"), "Median row should show per-metric eligible counts");
// 5. Accessible reasons without hover + safe escaping
assert.ok(allHtml.includes("No opening TBV"), "return_warning should be visible without hover");
assert.ok(allHtml.includes("Loss-making LTM &lt;b&gt;bad&lt;/b&gt;"), "income_warning should be visible and escaped");
assert.ok(!allHtml.includes("<b>bad</b>"), "raw HTML must be escaped");
// 6. Capital verification & scope
assert.ok(allHtml.includes("Reconciled"), "arithmetic CET1 verification must display Reconciled");
assert.ok(allHtml.includes("N/A"), "not_applicable CET1 scope must display N/A");
assert.ok(allHtml.includes("Calculated"), "MDA method=calculated must display Calculated");
// 7. Scatter SVG tooltip mentions zero-growth full payout & estimates
assert.ok(allHtml.includes("bank-comps-scatter-svg"), "Scatter SVG should render for 2+ plottable banks");
assert.ok(allHtml.includes("g=0%, full payout"), "Scatter tooltip should note zero-growth full-payout CoE");

// 8. scope=followed switches export link to ?scope=followed and uses counts_followed
const folHtml = app.renderBankCompsPaneHtml({{ data, scope: "followed" }});
assert.ok(folHtml.includes('href="/api/banks/comps/export/xlsx?scope=followed"'), "scope=followed export link must pass ?scope=followed");
assert.ok(folHtml.includes("Median (1)") && folHtml.includes("n=1"), "scope=followed uses counts_followed");
assert.ok(!folHtml.includes("BETA"), "unfollowed banks hidden in followed scope");
"""
    _run_node(script)
