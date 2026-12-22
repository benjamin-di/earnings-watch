"""Tests for #28: Bank CET1 capital, RWA, foreseeable distributions, MDA headroom, and extractors."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

import openpyxl

from earnings_watch.llm.runner import AgentResult, AgentTask
from filings_library.databook_extract import (
    extract_databook_observations,
    infer_default_databook_mapping,
    parse_period_column_header,
)
from filings_library.financials import (
    build_financial_statements,
    compute_bank_valuation,
    evaluate_statement_checks,
)
from filings_library.llm_financials import (
    BankCapitalExtractionPayload,
    BankCapitalObservationItem,
    extract_bank_capital_for_company,
    select_bank_capital_sections,
)
from filings_library.models import (
    CompanyTarget,
    DocumentRecord,
    ExtractedSection,
    FormFamily,
    SourceAdapter,
)
from filings_library.store import FilingsStore


def test_bank_cet1_bridge_foreseeable_distributions_mda_and_tieouts() -> None:
    """Slice 1: TBV -> TBV ex distributions -> Net Reg Adj -> CET1 + MDA headroom + tie-outs."""
    obs = [
        {
            "source_key": "synth-bank",
            "statement": "pnl",
            "metric_key": "net_interest_income",
            "label": "NII",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "12M",
            "basis": "reported",
            "value": 8_000_000_000.0,
            "currency": "EUR",
            "tier": 1,
            "source_method": "esef_xbrl",
            "verification_status": "verified",
            "filed_date": "2026-03-10",
        },
        {
            "source_key": "synth-bank",
            "statement": "pnl",
            "metric_key": "net_income",
            "label": "Net Profit",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "12M",
            "basis": "reported",
            "value": 3_000_000_000.0,
            "currency": "EUR",
            "tier": 1,
            "source_method": "esef_xbrl",
            "verification_status": "verified",
            "filed_date": "2026-03-10",
        },
        {
            "source_key": "synth-bank",
            "statement": "capital",
            "metric_key": "cet1_capital",
            "label": "CET1 Capital",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": 25_500_000_000.0,
            "currency": "EUR",
            "tier": 2,
            "source_method": "databook_xlsx",
            "verification_status": "verified",
            "filed_date": "2026-03-10",
        },
        {
            "source_key": "synth-bank",
            "statement": "capital",
            "metric_key": "rwa",
            "label": "RWA",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": 170_000_000_000.0,
            "currency": "EUR",
            "tier": 2,
            "source_method": "databook_xlsx",
            "verification_status": "verified",
            "filed_date": "2026-03-10",
        },
        {
            "source_key": "synth-bank",
            "statement": "capital",
            "metric_key": "cet1_ratio",
            "label": "CET1 Ratio",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": 0.15,
            "currency": "ratio",
            "tier": 2,
            "source_method": "databook_xlsx",
            "verification_status": "verified",
            "filed_date": "2026-03-10",
        },
        {
            "source_key": "synth-bank",
            "statement": "capital",
            "metric_key": "foreseeable_distributions",
            "label": "Foreseeable Distributions",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": 2_000_000_000.0,
            "currency": "EUR",
            "tier": 2,
            "source_method": "databook_xlsx",
            "verification_status": "verified",
            "filed_date": "2026-03-10",
        },
        {
            "source_key": "synth-bank",
            "statement": "capital",
            "metric_key": "cet1_mda_requirement",
            "label": "CET1 MDA Requirement",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": 0.1025,
            "currency": "ratio",
            "tier": 2,
            "source_method": "databook_xlsx",
            "verification_status": "verified",
            "filed_date": "2026-03-10",
        },
    ]
    bridge = {
        "FY2025": {
            "period_end": "2025-12-31",
            "currency": "EUR",
            "total_equity": 33_000_000_000.0,
            "nci": 500_000_000.0,
            "at1_equity": 2_500_000_000.0,
            "book_value": 30_000_000_000.0,
            "intangibles": 1_500_000_000.0,
            "tangible_book_value": 28_500_000_000.0,
        }
    }
    built = build_financial_statements(obs, periodicity="annual", bank_bs_bridge=bridge)
    checks_by_id = {c["check_id"]: c for c in built["checks"]}
    assert checks_by_id["bank_cet1_ratio_tieout"]["status"] == "pass"

    val = compute_bank_valuation(
        built["valuation_inputs"],
        market_cap=30_000_000_000.0,
        market_currency="EUR",
    )
    assert val is not None
    assert val["foreseeable_distributions"] == 2_000_000_000.0
    assert val["tangible_book_value_ex_distributions"] == 26_500_000_000.0
    # CET1 (25.5B) - TBV (28.5B) + Foreseeable (2.0B) = -1.0B net reg adj
    assert val["net_regulatory_adjustments"] == -1_000_000_000.0
    assert val["cet1_ratio_pct"] == 15.0
    assert val["cet1_mda_requirement_pct"] == 10.25
    assert val["cet1_mda_headroom_bps"] == 475

    # Tie-out fails on 10x scale mismatch
    bad_checks = evaluate_statement_checks(
        {
            ("cet1_capital", "FY2025"): {"val": 25_500_000_000.0},
            ("rwa", "FY2025"): {"val": 17_000_000_000.0},
            ("cet1_ratio", "FY2025"): {"val": 0.15},
        },
        ["FY2025"],
    )
    assert bad_checks[0]["check_id"] == "bank_cet1_ratio_tieout"
    assert bad_checks[0]["status"] == "warn"


def test_databook_capital_col_b_mixed_scales_mon_yy_footnotes_and_pct_ratios() -> None:
    """Slice 2: Handles UniCredit (col-B + mixed €m/€k under bn header), BoC (Mon-YY), MPS (% ratios)."""
    # Period header check for Mon-YY and rejection of comparison columns
    assert parse_period_column_header("Sep-26", is_balance_sheet=True) == (
        2026,
        "Q3",
        "instant",
        "2026-09-30",
    )
    assert parse_period_column_header("Dec-25", is_balance_sheet=True) == (
        2025,
        "FY",
        "instant",
        "2025-12-31",
    )
    assert parse_period_column_header("Sep 26 vs Jun 26 (qoq%)", is_balance_sheet=True) is None

    wb = openpyxl.Workbook()
    # Sheet 1: Group (ensures Capital/Regulatory tabs are NOT dropped when Group exists)
    ws_g = wb.active
    assert ws_g is not None
    ws_g.title = "Group"
    ws_g.append(["Synthetic EU Bank (in €m)", "Q3 2026"])
    ws_g.append(["Net interest income", 3500])

    # Sheet 2: Capital Position (UniCredit quirk: col A blank, "bn" header, CET1 in €m, RWA in €k, footnotes)
    ws_c = wb.create_sheet("Capital Position")
    ws_c.append(["", "GROUP CAPITAL STRUCTURE"])
    ws_c.append(["", "", "2026", ""])
    ws_c.append(["", "Capital Position, bn", "3Q", "Change %"])
    ws_c.append(["", "Common Equity Tier I Capital", 47169.62, 7.1])
    ws_c.append(["", "Tier I Capital 1", 52873.34, 7.9])
    ws_c.append(["", "Total RWA 2", 314669887, 1.88])
    ws_c.append(["", "Common Equity Tier I Capital Ratio 2", 0.1499, 0.73])
    ws_c.append(["", "Tier I Capital Ratio 1,2", 0.1680, 0.93])

    # Sheet 3: Regulatory measures (MPS quirk: col A blank, percentage-point ratios 16.34)
    ws_r = wb.create_sheet("Regulatory measures")
    ws_r.append(["", "REGULATORY MEASURES", "2026-06-30 00:00:00", "Chg."])
    ws_r.append(["", "Common Equity Tier 1 (CET1) ratio - phase in", 16.34, 0.1])
    ws_r.append(["", "Total Capital ratio - phase in", 18.29, -0.1])
    ws_r.append(["", "Leverage ratio - transitional definition", 6.50, 0.3])

    # Sheet 4: AS T09 (Capital) (BoC quirk: Mon-YY headers + footnote markers)
    ws_b = wb.create_sheet("AS T09 (Capital)")
    ws_b.append(["in EUR million", "Sep-26", "Dec-25", "Sep 26 vs Jun 26 (qoq%)"])
    ws_b.append(["Transitional Common Equity Tier 1 (CET1) 2", 2201.29, 2185.08, -0.005])
    ws_b.append(["Total RWA", 10852.75, 10424.04, 0.024])
    ws_b.append(["CET 1 (transitional) ratio (regulatory) 6", 0.2028, 0.2096, -0.006])

    # Sheet 5: Equity and Shares (Commerzbank foreseeable distributions)
    ws_e = wb.create_sheet("Equity and Shares ")
    ws_e.append(["in m€", "Q3 2026"])
    ws_e.append(
        [
            "Accrual for pay-out, potential AT1 coupons and effects from AT1 buybacks and redemptions",
            2387.06,
        ]
    )

    buf = io.BytesIO()
    wb.save(buf)
    xlsx_bytes = buf.getvalue()

    tmpl, mapping = infer_default_databook_mapping(xlsx_bytes)
    assert tmpl == "bank"
    assert "Capital Position" in mapping["sheets"]
    assert "Regulatory measures" in mapping["sheets"]
    assert "AS T09 (Capital)" in mapping["sheets"]
    assert "Equity and Shares " in mapping["sheets"]

    # Each sheet mimics a different bank's layout, so extract each as its own workbook would be.
    obs = [
        row
        for name, cfg in mapping["sheets"].items()
        for row in extract_databook_observations(
            xlsx_bytes,
            source_key="synth-eu-bank",
            mapping={"sheets": {name: cfg}},
            document_id="doc-cap-1",
            filed_date="2026-11-05",
        )
    ]

    def _find(concept_substr: str, mkey: str, fp: str) -> float:
        for o in obs:
            if (
                concept_substr in o["concept"]
                and o["metric_key"] == mkey
                and o["fiscal_period"] == fp
            ):
                return float(o["value"])
        raise AssertionError(f"Missing {concept_substr} {mkey} {fp}")

    # UniCredit mixed €m / €k self-calibrated against CET1 ratio 14.99%
    ucg_cet1 = _find("Capital Position", "cet1_capital", "Q3")
    ucg_rwa = _find("Capital Position", "rwa", "Q3")
    assert abs(ucg_cet1 - 47_169_620_000.0) < 1e6
    assert abs(ucg_rwa - 314_669_887_000.0) < 1e6
    assert abs((ucg_cet1 / ucg_rwa) - 0.1499) < 0.001

    # MPS percentage-point ratios normalized to decimal
    assert abs(_find("Regulatory measures", "cet1_ratio", "Q2") - 0.1634) < 1e-6
    assert abs(_find("Regulatory measures", "total_capital_ratio", "Q2") - 0.1829) < 1e-6
    assert abs(_find("Regulatory measures", "leverage_ratio", "Q2") - 0.0650) < 1e-6

    # BoC Mon-YY headers
    assert abs(_find("AS T09 (Capital)", "cet1_capital", "FY") - 2_185_080_000.0) < 1e5
    assert abs(_find("AS T09 (Capital)", "cet1_ratio", "Q3") - 0.2028) < 1e-6

    # Commerzbank foreseeable distributions
    assert (
        abs(_find("Equity and Shares", "foreseeable_distributions", "Q3") - 2_387_060_000.0) < 1e5
    )


class _StubRunner:
    def __init__(self, payload: BankCapitalExtractionPayload) -> None:
        self.payload = payload
        self.calls = 0

    async def run(self, task: AgentTask, *, research_config: Path | None = None) -> AgentResult:
        self.calls += 1
        return AgentResult(parsed=self.payload, backend="stub", repaired=False)


def test_tier3_bank_capital_extractor_grounding_and_cache_idempotence(tmp_path: Path) -> None:
    """Slice 3: Verbatim grounding, tie-out check, and 0 LLM calls on cached re-run."""
    sections = [
        {"locator": "page:1", "title": "Cover", "markdown": "Welcome to Q3 2026 results."},
        {
            "locator": "page:12",
            "title": "Capital and RWA",
            "markdown": (
                "CET1 capital stood at €48,500 million on RWA of €340,000 million, "
                "giving a CET1 ratio of 14.26%. Foreseeable dividend and buyback deductions "
                "were €1,400 million. SREP CET1 MDA requirement is 10.40%."
            ),
        },
    ]
    chosen = select_bank_capital_sections(sections, max_sections=2)
    assert len(chosen) == 1 and chosen[0]["locator"] == "page:12"

    store = FilingsStore(tmp_path / "filings.sqlite")
    try:
        comp = CompanyTarget(
            source_key="synth-bank",
            ticker="SBNK",
            name="Synthetic Bank",
            fy_end_month=12,
        )
        store.upsert_company(comp)
        store.upsert_document(
            DocumentRecord(
                document_id="doc-res-q3",
                source_key="synth-bank",
                adapter=SourceAdapter.EARNINGS_WATCH,
                external_id="res-q3",
                form_type="results_release",
                form_family=FormFamily.RESULTS_RELEASE,
                title="Q3 2026 Results Release",
                filing_date="2026-10-28",
                period_end="2026-09-30",
                source_url="https://example.com/q3.pdf",
                source_sha256="a" * 64,
                source_mime="application/pdf",
                source_bytes=1024,
            )
        )
        store.replace_sections(
            "doc-res-q3",
            [
                ExtractedSection(
                    locator="page:12",
                    title="Capital and RWA",
                    ordinal=0,
                    markdown=sections[1]["markdown"],
                )
            ],
        )

        payload = BankCapitalExtractionPayload(
            observations=[
                BankCapitalObservationItem(
                    metric_key="cet1_capital",
                    label="CET1 Capital",
                    fiscal_year=2026,
                    fiscal_period="Q3",
                    period_end="2026-09-30",
                    value=48_500_000_000.0,
                    currency="EUR",
                    scale=1_000_000,
                    locator="page:12",
                ),
                BankCapitalObservationItem(
                    metric_key="rwa",
                    label="RWA",
                    fiscal_year=2026,
                    fiscal_period="Q3",
                    period_end="2026-09-30",
                    value=340_000_000_000.0,
                    currency="EUR",
                    scale=1_000_000,
                    locator="page:12",
                ),
                BankCapitalObservationItem(
                    metric_key="cet1_ratio",
                    label="CET1 Ratio",
                    fiscal_year=2026,
                    fiscal_period="Q3",
                    period_end="2026-09-30",
                    value=14.26,  # percentage points -> auto-normalized to 0.1426
                    currency="ratio",
                    scale=1,
                    locator="page:12",
                ),
                BankCapitalObservationItem(
                    metric_key="foreseeable_distributions",
                    label="Foreseeable Distributions",
                    fiscal_year=2026,
                    fiscal_period="Q3",
                    period_end="2026-09-30",
                    value=1_400_000_000.0,
                    currency="EUR",
                    scale=1_000_000,
                    locator="page:12",
                ),
                BankCapitalObservationItem(
                    metric_key="leverage_ratio",
                    label="Leverage Ratio (hallucinated)",
                    fiscal_year=2026,
                    fiscal_period="Q3",
                    period_end="2026-09-30",
                    value=0.0599,  # not in text -> must be flagged 'unverified'
                    currency="ratio",
                    scale=1,
                    locator="page:12",
                ),
            ]
        )
        runner = _StubRunner(payload)

        res1 = asyncio.run(extract_bank_capital_for_company(store, comp, runner=runner))
        assert res1["llm_calls"] == 1
        assert res1["observations_written"] == 5

        stored = {o["metric_key"]: o for o in store.list_financial_observations("synth-bank")}
        assert stored["cet1_capital"]["verification_status"] == "verified"
        assert stored["rwa"]["verification_status"] == "verified"
        assert abs(stored["cet1_ratio"]["value"] - 0.1426) < 1e-6
        assert stored["foreseeable_distributions"]["verification_status"] == "verified"
        assert stored["leverage_ratio"]["verification_status"] == "unverified"

        # Second run is cached -> 0 LLM calls
        res2 = asyncio.run(extract_bank_capital_for_company(store, comp, runner=runner))
        assert res2["llm_calls"] == 0
        assert res2["docs_cached"] == 1
        assert runner.calls == 1
    finally:
        store.close()
