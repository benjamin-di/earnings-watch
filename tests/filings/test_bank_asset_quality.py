"""Tests for #29: Bank Asset Quality panel, >100% coverage normalization, tie-outs, and Tier 3 extractor."""

from __future__ import annotations

import asyncio
from pathlib import Path

from earnings_watch.llm.runner import AgentResult, AgentTask
from filings_library.financials import (
    build_financial_statements,
    compute_bank_valuation,
    evaluate_statement_checks,
)
from filings_library.llm_financials import (
    BankCapitalExtractionPayload,
    BankCapitalObservationItem,
    extract_bank_asset_quality_for_company,
    normalize_asset_quality_ratio,
    select_bank_asset_quality_sections,
)
from filings_library.models import (
    CompanyTarget,
    DocumentRecord,
    ExtractedSection,
    FormFamily,
    SourceAdapter,
)
from filings_library.store import FilingsStore


def test_asset_quality_coverage_over_100_pct_and_derived_ratios() -> None:
    """Preserve >100% decimal coverage (BoC 144.4%, NBG 107.0%), derive stage2_ratio & ECL/Loans, run tie-outs."""
    # >100% decimal coverage stays >1.0; percentage-point coverage (>5.0) divides by 100
    assert abs(normalize_asset_quality_ratio("npl_coverage_ratio", 1.444) - 1.444) < 1e-6
    assert abs(normalize_asset_quality_ratio("npl_coverage_ratio", 1.070) - 1.070) < 1e-6
    assert abs(normalize_asset_quality_ratio("npl_coverage_ratio", 144.4) - 1.444) < 1e-6
    assert abs(normalize_asset_quality_ratio("npl_coverage_ratio", 45.3) - 0.453) < 1e-6
    assert abs(normalize_asset_quality_ratio("cost_of_risk", 35.0) - 0.0035) < 1e-6
    assert abs(normalize_asset_quality_ratio("cost_of_risk", 0.0035) - 0.0035) < 1e-6
    assert abs(normalize_asset_quality_ratio("npl_ratio", 2.54) - 0.0254) < 1e-6

    obs = [
        {
            "source_key": "synth-eu-bank",
            "statement": "pnl",
            "metric_key": "net_interest_income",
            "label": "NII",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "12M",
            "basis": "reported",
            "value": 1_000_000_000.0,
            "currency": "EUR",
            "tier": 1,
            "source_method": "esef_xbrl",
            "verification_status": "verified",
            "filed_date": "2026-03-01",
        },
        {
            "source_key": "synth-eu-bank",
            "statement": "bs",
            "metric_key": "loans_and_advances",
            "label": "Loans to Customers",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": 10_000_000_000.0,
            "currency": "EUR",
            "tier": 1,
            "source_method": "esef_xbrl",
            "verification_status": "verified",
            "filed_date": "2026-03-01",
        },
        {
            "source_key": "synth-eu-bank",
            "statement": "capital",
            "metric_key": "npl_gross",
            "label": "Gross NPLs",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": 127_000_000.0,
            "currency": "EUR",
            "tier": 3,
            "source_method": "llm_pdf",
            "verification_status": "verified",
            "filed_date": "2026-03-01",
        },
        {
            "source_key": "synth-eu-bank",
            "statement": "capital",
            "metric_key": "npl_ratio",
            "label": "NPL Ratio",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": 0.0127,
            "currency": "ratio",
            "tier": 3,
            "source_method": "llm_pdf",
            "verification_status": "verified",
            "filed_date": "2026-03-01",
        },
        {
            "source_key": "synth-eu-bank",
            "statement": "capital",
            "metric_key": "npl_coverage_ratio",
            "label": "NPL Coverage Ratio",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": 1.444,
            "currency": "ratio",
            "tier": 3,
            "source_method": "llm_pdf",
            "verification_status": "verified",
            "filed_date": "2026-03-01",
        },
        {
            "source_key": "synth-eu-bank",
            "statement": "capital",
            "metric_key": "cost_of_risk",
            "label": "Cost of Risk",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "12M",
            "basis": "reported",
            "value": 0.0035,
            "currency": "ratio",
            "tier": 3,
            "source_method": "llm_pdf",
            "verification_status": "verified",
            "filed_date": "2026-03-01",
        },
        {
            "source_key": "synth-eu-bank",
            "statement": "capital",
            "metric_key": "stage2_loans",
            "label": "Stage 2 Loans",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": 800_000_000.0,
            "currency": "EUR",
            "tier": 3,
            "source_method": "llm_pdf",
            "verification_status": "verified",
            "filed_date": "2026-03-01",
        },
        {
            "source_key": "synth-eu-bank",
            "statement": "capital",
            "metric_key": "loan_loss_allowances",
            "label": "Loan Loss Allowances",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": 183_000_000.0,
            "currency": "EUR",
            "tier": 3,
            "source_method": "llm_pdf",
            "verification_status": "verified",
            "filed_date": "2026-03-01",
        },
    ]
    bridge = {
        "FY2025": {
            "period_end": "2025-12-31",
            "currency": "EUR",
            "total_equity": 2_900_000_000.0,
            "book_value": 2_700_000_000.0,
            "tangible_book_value": 2_600_000_000.0,
        }
    }
    built = build_financial_statements(obs, periodicity="annual", bank_bs_bridge=bridge)
    checks_by_id = {c["check_id"]: c for c in built["checks"]}
    assert checks_by_id["bank_npl_ratio_tieout"]["status"] == "pass"
    assert checks_by_id["bank_npl_coverage_sanity"]["status"] == "pass"

    ratios_by_key = {r["key"]: r for r in built["ratios"]}
    assert ratios_by_key["npl_ratio_pct"]["values"]["FY2025"]["val"] == 1.27
    assert ratios_by_key["npl_coverage_pct"]["values"]["FY2025"]["val"] == 144.4
    assert ratios_by_key["cost_of_risk_bps"]["format"] == "bps"
    assert ratios_by_key["cost_of_risk_bps"]["values"]["FY2025"]["val"] == 35
    assert ratios_by_key["stage2_ratio_pct"]["values"]["FY2025"]["val"] == 8.0
    assert ratios_by_key["allowance_to_loans_pct"]["values"]["FY2025"]["val"] == 1.83

    val = compute_bank_valuation(
        built["valuation_inputs"], market_cap=3_000_000_000.0, market_currency="EUR"
    )
    assert val is not None
    assert val["npl_ratio_pct"] == 1.27
    assert val["npl_coverage_pct"] == 144.4
    assert val["cost_of_risk_bps"] == 35

    # Sanity check flags 100x corrupted coverage (e.g. 0.0144 instead of 1.444)
    bad = evaluate_statement_checks({("npl_coverage_ratio", "FY2025"): {"val": 0.0144}}, ["FY2025"])
    assert bad[0]["check_id"] == "bank_npl_coverage_sanity"
    assert bad[0]["status"] == "warn"


class _StubAQRunner:
    def __init__(self, payload: BankCapitalExtractionPayload) -> None:
        self.payload = payload
        self.calls = 0

    async def run(self, task: AgentTask, *, research_config: Path | None = None) -> AgentResult:
        self.calls += 1
        return AgentResult(parsed=self.payload, backend="stub", repaired=False)


def test_tier3_asset_quality_extractor_grounding_and_cache(tmp_path: Path) -> None:
    """Tier 3 AQ extractor selects AQ sections, preserves >100% coverage, and caches by doc_id."""
    sections = [
        {"locator": "section:sheet-cover", "title": "Cover", "markdown": "Overview"},
        {
            "locator": "section:sheet-asset-quality",
            "title": "Asset Quality Group",
            "markdown": (
                "Group Gross Non-Performing Exposures: €12,072 million (Gross NPE ratio 2.54%). "
                "NPE coverage ratio: 45.3%. Cost of risk: 18 bps. Stage 2 loans: €31,500 million. "
                "Total loan loss allowances: €8,622 million."
            ),
        },
    ]
    chosen = select_bank_asset_quality_sections(sections, max_sections=2)
    assert len(chosen) == 1 and chosen[0]["locator"] == "section:sheet-asset-quality"

    store = FilingsStore(tmp_path / "filings.sqlite")
    try:
        comp = CompanyTarget(
            source_key="synth-bank", ticker="SBNK", name="Synthetic Bank", fy_end_month=12
        )
        store.upsert_company(comp)
        store.upsert_document(
            DocumentRecord(
                document_id="doc-aq-1",
                source_key="synth-bank",
                adapter=SourceAdapter.EARNINGS_WATCH,
                external_id="aq-1",
                form_type="databook",
                form_family=FormFamily.DATABOOK,
                title="3Q26 Divisional Database",
                filing_date="2026-11-05",
                period_end="2026-09-30",
                source_url="https://example.com/db.xlsx",
                source_sha256="b" * 64,
                source_mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                source_bytes=2048,
            )
        )
        store.replace_sections(
            "doc-aq-1",
            [
                ExtractedSection(
                    locator="section:sheet-asset-quality",
                    title="Asset Quality Group",
                    ordinal=0,
                    markdown=sections[1]["markdown"],
                )
            ],
        )

        payload = BankCapitalExtractionPayload(
            observations=[
                BankCapitalObservationItem(
                    metric_key="npl_gross",
                    label="Gross NPEs",
                    fiscal_year=2026,
                    fiscal_period="Q3",
                    period_end="2026-09-30",
                    value=12_072_000_000.0,
                    currency="EUR",
                    scale=1_000_000,
                    locator="section:sheet-asset-quality",
                ),
                BankCapitalObservationItem(
                    metric_key="npl_ratio",
                    label="Gross NPE Ratio",
                    fiscal_year=2026,
                    fiscal_period="Q3",
                    period_end="2026-09-30",
                    value=2.54,
                    currency="ratio",
                    scale=1,
                    locator="section:sheet-asset-quality",
                ),
                BankCapitalObservationItem(
                    metric_key="npl_coverage_ratio",
                    label="NPE Coverage Ratio",
                    fiscal_year=2026,
                    fiscal_period="Q3",
                    period_end="2026-09-30",
                    value=45.3,
                    currency="ratio",
                    scale=1,
                    locator="section:sheet-asset-quality",
                ),
                BankCapitalObservationItem(
                    metric_key="cost_of_risk",
                    label="Cost of Risk",
                    fiscal_year=2026,
                    fiscal_period="Q3",
                    period_end="2026-09-30",
                    duration="3M",
                    value=18.0,
                    currency="ratio",
                    scale=1,
                    locator="section:sheet-asset-quality",
                ),
                BankCapitalObservationItem(
                    metric_key="stage2_loans",
                    label="Stage 2 Loans",
                    fiscal_year=2026,
                    fiscal_period="Q3",
                    period_end="2026-09-30",
                    value=31_500_000_000.0,
                    currency="EUR",
                    scale=1_000_000,
                    locator="section:sheet-asset-quality",
                ),
                BankCapitalObservationItem(
                    metric_key="loan_loss_allowances",
                    label="Total ECL",
                    fiscal_year=2026,
                    fiscal_period="Q3",
                    period_end="2026-09-30",
                    value=-8_622_000_000.0,  # negative sign normalized to positive magnitude
                    currency="EUR",
                    scale=1_000_000,
                    locator="section:sheet-asset-quality",
                ),
            ]
        )
        runner = _StubAQRunner(payload)

        res1 = asyncio.run(extract_bank_asset_quality_for_company(store, comp, runner=runner))
        assert res1["llm_calls"] == 1
        assert res1["observations_written"] == 6

        stored = {o["metric_key"]: o for o in store.list_financial_observations("synth-bank")}
        assert stored["npl_gross"]["verification_status"] == "verified"
        assert abs(stored["npl_ratio"]["value"] - 0.0254) < 1e-6
        assert abs(stored["npl_coverage_ratio"]["value"] - 0.453) < 1e-6
        assert abs(stored["cost_of_risk"]["value"] - 0.0018) < 1e-6
        assert stored["loan_loss_allowances"]["value"] == 8_622_000_000.0

        # Cached re-run makes 0 LLM calls
        res2 = asyncio.run(extract_bank_asset_quality_for_company(store, comp, runner=runner))
        assert res2["llm_calls"] == 0
        assert res2["docs_cached"] == 1
    finally:
        store.close()
