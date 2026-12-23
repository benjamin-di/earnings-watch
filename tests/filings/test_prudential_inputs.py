"""Synthetic tests for prudential capital scope, EU KM1 reconciliation, and MDA headroom."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from filings_library.models import (
    CompanyTarget,
    DocumentRecord,
    ExtractedSection,
    FormFamily,
    SourceAdapter,
)
from filings_library.store import FilingsStore


def _make_store(tmp_path: Path, source_key: str = "synthetic-issuer") -> FilingsStore:
    store = FilingsStore(tmp_path / "prudential.sqlite3")
    store.upsert_company(
        CompanyTarget(source_key=source_key, name="Synthetic Test Group", ticker="TEST")
    )
    return store


def _add_doc(
    store: FilingsStore,
    *,
    source_key: str = "synthetic-issuer",
    document_id: str,
    form_family: FormFamily = FormFamily.RESULTS_RELEASE,
    form_type: str = "results_release",
    fiscal_period: str = "2026Q3",
    filing_date: str = "2026-10-30",
    period_end: str = "2026-09-30",
    title: str = "Q3 2026 Results",
    source_mime: str = "application/pdf",
    source_bytes: int = 500_000,
    adapter: SourceAdapter = SourceAdapter.EARNINGS_WATCH,
    sections: list[tuple[str, str]],
) -> None:
    store.upsert_document(
        DocumentRecord(
            document_id=document_id,
            source_key=source_key,
            adapter=adapter,
            external_id=document_id,
            form_family=form_family,
            form_type=form_type,
            title=title,
            filing_date=filing_date,
            period_end=period_end,
            source_url=f"https://example.invalid/{document_id}",
            source_mime=source_mime,
            source_bytes=source_bytes,
            source_sha256="0" * 64,
        )
    )
    store.conn.execute(
        "UPDATE documents SET fiscal_period = ? WHERE document_id = ?",
        (fiscal_period, document_id),
    )
    store.replace_sections(
        document_id,
        [
            ExtractedSection(
                locator=loc,
                title=loc,
                ordinal=idx,
                markdown=md,
                ocr_used=False,
            )
            for idx, (loc, md) in enumerate(sections)
        ],
    )
    store.conn.commit()


def _add_capital_obs(
    store: FilingsStore,
    *,
    source_key: str = "synthetic-issuer",
    metric_key: str,
    value: float,
    period_end: str = "2026-09-30",
    fiscal_year: int = 2026,
    fiscal_period: str = "Q3",
    basis: str = "reported",
    currency: str = "ratio",
    verification_status: str = "unverified",
) -> None:
    store.upsert_financial_observations(
        [
            {
                "source_key": source_key,
                "statement": "capital",
                "metric_key": metric_key,
                "label": metric_key,
                "fiscal_year": fiscal_year,
                "fiscal_period": fiscal_period,
                "period_end": period_end,
                "duration": "instant",
                "basis": basis,
                "currency": currency,
                "value": value,
                "tier": 2,
                "source_method": "databook_xlsx",
                "verification_status": verification_status,
                "filed_date": "2026-10-30",
            }
        ]
    )


def _base_inputs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "template": "bank",
        "currency": "EUR",
        "bs_period": "2026-Q3",
        "bs_period_end": "2026-09-30",
        "cet1_capital": 8_250_000_000.0,
        "latest_cet1_capital": None,
        "latest_cet1_period": None,
        "rwa": 50_000_000_000.0,
        "cet1_ratio_pct": 16.51,
        "cet1_ratio_basis": "reported",
        "cet1_ratios_by_basis": {},
        "cet1_ratio_period": "2026-Q3",
        "cet1_ratio_period_end": "2026-09-30",
        "cet1_ratio_verification_status": "verified",
        "cet1_ratio_estimated": False,
        "cet1_estimate_evidence": None,
        "cet1_mda_evidence": None,
        "cet1_mda_requirement_pct": None,
        "cet1_mda_headroom_bps": None,
        "cet1_mda_headroom_verification_status": None,
    }
    base.update(overrides)
    return base


EU_KM1_PAGE = """<!-- page: 10 -->
Pillar III Disclosures on a consolidated basis                                   September 30, 2026
Table 1: EU KM1 – Key metrics template
                                                                                           € mio
Key Metrics                                                               Q3 26 1    Q3 26 2    Q2 26 1
  1 Common Equity Tier 1 (CET1) capital                                    8,000      8,250      7,950
  2 Tier 1 capital                                                         8,600      8,850      8,550
  3 Total capital                                                          9,800      10,050      9,750
  4 Total risk-weighted exposure amount                                   50,000     50,000     50,000
  5 Common Equity Tier 1 ratio (%)                                        16.00%     16.50%     15.90%
  6 Tier 1 ratio (%)                                                      17.20%     17.70%     17.10%
  7 Total capital ratio (%)                                               19.60%     20.10%     19.50%
EU 7d Additional own funds requirements to address risks other than the risk of excessive leverage (%) 2.50% 2.50% 2.50%
EU 7e of which: to be made up of CET1 capital (percentage points)          1.41%      1.41%      1.41%
EU 7f of which: to be made up of Tier 1 capital (percentage points)        1.88%      1.88%      1.88%
EU 7g Total SREP own funds requirements (%)                               10.50%     10.50%     10.50%
  8 Capital conservation buffer (%)                                        2.50%      2.50%      2.50%
  9 Institution specific countercyclical capital buffer (%)                0.32%      0.32%      0.29%
EU 9a Systemic risk buffer (%)                                             0.00%      0.00%      0.00%
EU 10a Other Systemically Important Institution buffer                     1.00%      1.00%      1.00%
 11 Combined buffer requirement (%)                                        3.82%      3.82%      3.79%
EU 11a Overall capital requirements (%)                                   14.32%     14.32%     14.29%
 12 CET1 available after meeting the total SREP own funds requirements (%) 9.10%    9.60%     9.00%
1. Regulatory figure with ECB approval for the first half only.
2. Including profit earned through September before regulatory approval.
"""

TRIGGER_PRESENTATION_PAGE = """<!-- page: 4 -->
CAPITAL DEVELOPMENT
EXCESS CAPITAL & FUNDING
– CET1 ratio 17.1% with excess capital of €1.0+ billion above 12.5%
– Excess capital distribution > 13% CET1 ratio for '26 & '27

2026 CAPITAL REQUIREMENTS
– Target CET1 ratio of 12.5% is 210 basis points above 2026
  MDA trigger of 10.40% … P2R at 2.35% and P2G at 0.50%
"""

HOLDCO_NOT_APPLICABLE_NOTE = """
Note 33. Capital management
Regulatory Capital Composition
The Company is not subject to specific regulatory capital requirements; however, the regulated subsidiaries in each country must comply with local rules. The capital adequacy of the regulated subsidiaries is detailed below.
a) Synthetic Prudential Conglomerate
| Prudential conglomerate | 09/30/2026 | 12/31/2025 |
| Common equity capital | 3,100,000 | 3,000,000 |
| Risk weighted assets (RWA) | 20,000,000 | 19,000,000 |
"""

SREP_MINIMA_P21 = """<!-- page: 21 -->
CAPITAL
The estimated CET1 ratio as at 30 September 2026 stood at 15.3% phased-in and 15.2% fully implemented,
comfortably above the minimum regulatory ratios defined within the scope of SREP (Supervisory Review and Evaluation Process) for September 2026 (CET1 10.50%, T1 12.50% and Total 15.00%).
"""

SOLVENCY_RATIOS_P22 = """<!-- page: 22 -->
SOLVENCY RATIOS
                                                        million EUR
                                            30 Sep. 26             30 Sep. 25
                                         FULLY     PHASED       FULLY     PHASED
Own funds
 Common Equity Tier 1 (CET1)             7,660      7,660       6,440      6,440
 Tier 1                                  8,400      8,400       6,920      6,920
 Total Capital                           10,150      10,150       8,080      8,080
Risk weighted assets                    50,400     50,000      40,500     40,000
Solvency ratios
 CET1                                   15.2 %     15.3 %      15.9 %     16.1 %
 Tier 1                                 16.5 %     16.8 %      17.0 %     17.3 %
 Total capital                          20.0 %     20.3 %      19.9 %     20.2 %
Note: The capital ratios of September 2026 are estimated, including 10% of the accumulated positive net income.

Pursuant to the prevailing transitional arrangements, the estimated capital ratios, not incorporating the third quarter earnings, are presented below:

SOLVENCY RATIOS
                                                        million EUR
                                           30 Sep. 26   30 Sep. 25
                                             PHASED       PHASED
Own funds
 Common Equity Tier 1 (CET1)                 7,650        6,360
 Tier 1                                      8,350        6,840
 Total Capital                               10,100        8,000
Risk weighted assets                        50,000       40,000
Solvency ratios
 CET1                                       15.3 %       15.9 %
 Tier 1                                     16.7 %       17.1 %
 Total capital                              20.2 %       20.0 %
"""


def test_eu_km1_prefers_regulatory_over_pro_forma_and_computes_exact_mda(tmp_path: Path) -> None:
    from filings_library.bank_capital import prudential_inputs

    store = _make_store(tmp_path)
    try:
        _add_doc(
            store,
            document_id="doc-p3-q326",
            form_family=FormFamily.CURRENT_REPORT,
            form_type="current_report",
            fiscal_period="2026Q3",
            filing_date="undated",
            period_end="Q3 2026",
            title="Pillar III Disclosures on a Consolidated Basis 30.09.2026",
            sections=[("page:10", EU_KM1_PAGE)],
        )
        inputs = _base_inputs()
        prudential_inputs(store, "synthetic-issuer", inputs)

        assert inputs["cet1_scope"] == "regulatory"
        assert inputs["cet1_ratio_pct"] == pytest.approx(16.00)
        assert inputs["cet1_capital"] == pytest.approx(8_000_000_000.0)
        assert inputs["rwa"] == pytest.approx(50_000_000_000.0)
        assert inputs["cet1_ratio_verification_status"] == "verified"
        assert inputs["cet1_verification_method"] == "arithmetic"

        scope_ev = inputs["cet1_scope_evidence"]
        assert scope_ev["document_id"] == "doc-p3-q326"
        assert scope_ev["locator"] == "page:10"
        assert scope_ev["regulatory_ratio_pct"] == pytest.approx(16.00)
        assert scope_ev["pro_forma_ratio_pct"] == pytest.approx(16.50)
        assert "16.00" in scope_ev["detail"] and "16.50" in scope_ev["detail"]

        # Exact MDA: 9.10 - 3.82 = 528 bps (matches 19.60 - 14.32 = 528 bps), NOT naive 627 or 678
        assert inputs["cet1_mda_requirement_pct"] == pytest.approx(9.73)
        assert inputs["cet1_mda_headroom_bps"] == 528
        assert inputs["cet1_mda_headroom_verification_status"] == "verified"
        mda_ev = inputs["cet1_mda_evidence"]
        assert mda_ev["document_id"] == "doc-p3-q326"
        assert mda_ev["locator"] == "page:10"
        assert mda_ev["method"] == "calculated"
        assert mda_ev["at1_gap_bps"] == 99
        assert mda_ev["headroom_bps"] == 528
        assert mda_ev["requirement_pct"] == pytest.approx(9.73)
        assert mda_ev["detail"]
    finally:
        store.close()


def test_mda_trigger_with_validated_tiers_gives_gross_headroom_not_target_gap(
    tmp_path: Path,
) -> None:
    from filings_library.bank_capital import prudential_inputs

    store = _make_store(tmp_path)
    try:
        _add_doc(
            store,
            document_id="doc-pres-q326",
            form_family=FormFamily.PRESENTATION,
            form_type="presentation",
            fiscal_period="2026Q3",
            filing_date="2026-10-19",
            period_end="2026-09-30",
            title="Synthetic Test Group Q3 2026 Results Presentation",
            sections=[("page:4", TRIGGER_PRESENTATION_PAGE)],
        )
        _add_capital_obs(store, metric_key="tier1_ratio", value=0.194)
        _add_capital_obs(store, metric_key="total_capital_ratio", value=0.225)
        inputs = _base_inputs(
            cet1_capital=3_420_000_000.0,
            rwa=20_000_000_000.0,
            cet1_ratio_pct=17.1,
        )
        prudential_inputs(store, "synthetic-issuer", inputs)

        assert inputs["cet1_mda_requirement_pct"] == pytest.approx(10.40)
        assert inputs["cet1_mda_headroom_bps"] == 670
        assert inputs["cet1_mda_headroom_verification_status"] == "unverified"
        mda_ev = inputs["cet1_mda_evidence"]
        assert mda_ev["document_id"] == "doc-pres-q326"
        assert mda_ev["locator"] == "page:4"
        assert mda_ev["method"] == "calculated"
        assert mda_ev["at1_gap_bps"] == 0
        assert mda_ev["detail"]
    finally:
        store.close()


@pytest.mark.parametrize(
    "t1_val,tc_val",
    [
        (None, 0.225),  # missing Tier 1 -> cannot prove no AT1 shortfall
        (0.194, None),  # missing Total Capital -> cannot prove no T2 shortfall
        (0.185, 0.225),  # AT1 = 1.4% < 1.94% bucket -> shortfall -> fail closed
        (0.194, 0.210),  # T2 = 1.6% < 2.59% bucket -> shortfall -> fail closed
    ],
)
def test_mda_trigger_fails_closed_when_tiers_missing_or_shortfall(
    tmp_path: Path, t1_val: float | None, tc_val: float | None
) -> None:
    from filings_library.bank_capital import prudential_inputs

    store = _make_store(tmp_path)
    try:
        _add_doc(
            store,
            document_id="doc-pres-q326",
            form_family=FormFamily.PRESENTATION,
            form_type="presentation",
            fiscal_period="2026Q3",
            filing_date="2026-10-19",
            period_end="2026-09-30",
            title="Synthetic Test Group Q3 2026 Results Presentation",
            sections=[("page:4", TRIGGER_PRESENTATION_PAGE)],
        )
        if t1_val is not None:
            _add_capital_obs(store, metric_key="tier1_ratio", value=t1_val)
        if tc_val is not None:
            _add_capital_obs(store, metric_key="total_capital_ratio", value=tc_val)
        inputs = _base_inputs(
            cet1_capital=3_420_000_000.0, rwa=20_000_000_000.0, cet1_ratio_pct=17.1
        )
        prudential_inputs(store, "synthetic-issuer", inputs)

        assert inputs["cet1_mda_headroom_bps"] is None
        assert inputs["cet1_mda_requirement_pct"] is None
        assert inputs["cet1_mda_evidence"] is None
    finally:
        store.close()


def test_holding_company_not_subject_marks_not_applicable_without_subgroup(tmp_path: Path) -> None:
    from filings_library.bank_capital import prudential_inputs

    store = _make_store(tmp_path, source_key="holdco-fin")
    try:
        _add_doc(
            store,
            source_key="holdco-fin",
            document_id="doc-6k-q326",
            form_family=FormFamily.RESULTS_RELEASE,
            form_type="6-K",
            fiscal_period="2026Q3",
            filing_date="2026-11-12",
            period_end="2026-09-30",
            title="6-K",
            source_mime="text/html",
            source_bytes=1_500_000,
            adapter=SourceAdapter.SEC_EDGAR,
            sections=[("section:document", HOLDCO_NOT_APPLICABLE_NOTE)],
        )
        inputs = _base_inputs(
            currency="USD",
            cet1_capital=None,
            rwa=None,
            cet1_ratio_pct=None,
            cet1_ratio_basis=None,
            cet1_ratio_period=None,
            cet1_ratio_period_end=None,
            cet1_ratio_verification_status=None,
        )
        prudential_inputs(store, "holdco-fin", inputs)

        assert inputs["cet1_scope"] == "not_applicable"
        assert inputs["cet1_scope_evidence"]["document_id"] == "doc-6k-q326"
        assert inputs["cet1_scope_evidence"]["locator"] == "section:document"
        assert "not subject" in inputs["cet1_scope_evidence"]["detail"].lower()
        assert inputs["cet1_ratio_pct"] is None
        assert inputs["cet1_capital"] is None
        assert inputs["rwa"] is None
        assert inputs["cet1_mda_headroom_bps"] is None
    finally:
        store.close()


def test_srep_three_tier_minima_and_estimated_solvency_tables_use_binding_tier(
    tmp_path: Path,
) -> None:
    from filings_library.bank_capital import prudential_inputs

    store = _make_store(tmp_path, source_key="beta-bank")
    try:
        _add_doc(
            store,
            source_key="beta-bank",
            document_id="doc-9m-2026",
            form_family=FormFamily.RESULTS_RELEASE,
            form_type="results_release",
            fiscal_period="2026Q3",
            filing_date="2026-10-28",
            period_end="9M 2026",
            title="9M 2026 Press Release",
            sections=[("page:21", SREP_MINIMA_P21), ("page:22", SOLVENCY_RATIOS_P22)],
        )
        inputs = _base_inputs(
            cet1_capital=None,
            latest_cet1_capital=6_100_000_000.0,
            latest_cet1_period="FY2025",
            rwa=None,
            cet1_ratio_pct=15.3,
            cet1_ratio_basis="phased_in",
            cet1_ratios_by_basis={"phased_in": 15.3, "fully_implemented": 15.2},
            cet1_ratio_verification_status="unverified",
            cet1_ratio_estimated=True,
            cet1_estimate_evidence={"document_id": "doc-9m-2026", "locator": "page:21"},
        )
        prudential_inputs(store, "beta-bank", inputs)

        # Prefers ex-Q3-earnings regulatory table (7,650 / 50,000 = 15.3%, T1 16.7%, TC 20.2%)
        assert inputs["cet1_scope"] == "regulatory"
        assert inputs["cet1_capital"] == pytest.approx(7_650_000_000.0)
        assert inputs["rwa"] == pytest.approx(50_000_000_000.0)
        assert inputs["latest_cet1_capital"] is None
        assert inputs["latest_cet1_period"] is None
        assert inputs["cet1_ratio_pct"] == pytest.approx(15.3)
        assert inputs["cet1_ratio_verification_status"] == "unverified"

        # Binding tier is Tier 1: 16.7% - 12.50% = 420 bps (vs CET1 15.3 - 10.50 = 480 bps -> 60 bps AT1 gap)
        assert inputs["cet1_mda_requirement_pct"] == pytest.approx(10.50)
        assert inputs["cet1_mda_headroom_bps"] == 420
        assert inputs["cet1_mda_headroom_verification_status"] == "unverified"
        mda_ev = inputs["cet1_mda_evidence"]
        assert mda_ev["document_id"] == "doc-9m-2026"
        assert mda_ev["locator"] == "page:21"
        assert mda_ev["method"] == "calculated"
        assert mda_ev["at1_gap_bps"] == 60
    finally:
        store.close()


def test_negative_controls_dates_perimeter_arithmetic_currency_and_conflicts(
    tmp_path: Path,
) -> None:
    from filings_library.bank_capital import prudential_inputs

    # 1. Wrong year (2027 SREP / 2027 MDA trigger) must never attach to 2026-09-30
    store = _make_store(tmp_path, source_key="neg-year")
    try:
        _add_doc(
            store,
            source_key="neg-year",
            document_id="doc-2027-srep",
            form_family=FormFamily.RESULTS_RELEASE,
            fiscal_period="2026Q3",
            filing_date="2026-10-28",
            title="9M 2026 Press Release",
            sections=[
                ("page:21", SREP_MINIMA_P21.replace("for September 2026", "for September 2027")),
                ("page:22", SOLVENCY_RATIOS_P22),
            ],
        )
        _add_doc(
            store,
            source_key="neg-year",
            document_id="doc-2027-trig",
            form_family=FormFamily.PRESENTATION,
            form_type="presentation",
            fiscal_period="2026Q3",
            filing_date="2026-10-19",
            title="Q3 2026 Presentation",
            sections=[("page:4", TRIGGER_PRESENTATION_PAGE.replace("2026\n  MDA", "2027\n  MDA"))],
        )
        _add_capital_obs(store, source_key="neg-year", metric_key="tier1_ratio", value=0.194)
        _add_capital_obs(
            store, source_key="neg-year", metric_key="total_capital_ratio", value=0.225
        )
        inputs = _base_inputs(cet1_ratio_pct=15.3, cet1_ratio_basis="phased_in")
        prudential_inputs(store, "neg-year", inputs)
        assert inputs["cet1_mda_headroom_bps"] is None
        assert inputs["cet1_mda_requirement_pct"] is None
    finally:
        store.close()

    # 2. Subsidiary / bank-only perimeter in Pillar III title must be rejected
    store2 = _make_store(tmp_path / "s2", source_key="neg-perim")
    try:
        _add_doc(
            store2,
            source_key="neg-perim",
            document_id="doc-sub-p3",
            form_family=FormFamily.CURRENT_REPORT,
            form_type="current_report",
            fiscal_period="2026Q3",
            filing_date="undated",
            title="Synthetic Test Bank Ireland PLC Q3 2026 Pillar III Disclosures",
            sections=[("page:10", EU_KM1_PAGE)],
        )
        inputs2 = _base_inputs()
        prudential_inputs(store2, "neg-perim", inputs2)
        assert inputs2["cet1_ratio_pct"] == pytest.approx(16.51)
        assert inputs2["cet1_mda_headroom_bps"] is None
    finally:
        store2.close()

    # 3. Broken EU KM1 arithmetic (Row 12 - Row 11 != Total Capital - OCR) fails closed on MDA
    store3 = _make_store(tmp_path / "s3", source_key="neg-arith")
    try:
        broken_km1 = EU_KM1_PAGE.replace("9.10%", "11.00%")
        _add_doc(
            store3,
            source_key="neg-arith",
            document_id="doc-bad-km1",
            form_family=FormFamily.CURRENT_REPORT,
            form_type="current_report",
            fiscal_period="2026Q3",
            filing_date="undated",
            title="Pillar III Disclosures on a Consolidated Basis 30.09.2026",
            sections=[("page:10", broken_km1)],
        )
        inputs3 = _base_inputs(
            cet1_mda_headroom_bps=651,
            cet1_mda_requirement_pct=10,
            cet1_mda_evidence={"headroom_bps": 651, "requirement_pct": 10},
        )

        prudential_inputs(store3, "neg-arith", inputs3)
        assert inputs3["cet1_ratio_pct"] == 16.0
        assert inputs3["cet1_mda_requirement_pct"] is None
        assert inputs3["cet1_mda_headroom_bps"] is None
        assert inputs3["cet1_mda_evidence"] is None
    finally:
        store3.close()

    # 4. Currency mismatch in Pillar III (€ mio vs USD inputs) fails closed
    store4 = _make_store(tmp_path / "s4", source_key="neg-ccy")
    try:
        _add_doc(
            store4,
            source_key="neg-ccy",
            document_id="doc-ccy-km1",
            form_family=FormFamily.CURRENT_REPORT,
            form_type="current_report",
            fiscal_period="2026Q3",
            filing_date="undated",
            title="Pillar III Disclosures on a Consolidated Basis 30.09.2026",
            sections=[("page:10", EU_KM1_PAGE)],
        )
        inputs4 = _base_inputs(currency="USD")
        prudential_inputs(store4, "neg-ccy", inputs4)
        assert inputs4["cet1_ratio_pct"] == pytest.approx(16.51)
        assert inputs4["cet1_mda_headroom_bps"] is None
    finally:
        store4.close()

    # 5. Contradiction: not_applicable disclosure when group CET1 ratio is already present
    store5 = _make_store(tmp_path / "s5", source_key="neg-contra")
    try:
        _add_doc(
            store5,
            source_key="neg-contra",
            document_id="doc-6k-contra",
            form_family=FormFamily.RESULTS_RELEASE,
            form_type="6-K",
            fiscal_period="2026Q3",
            filing_date="2026-11-12",
            period_end="2026-09-30",
            title="6-K",
            source_mime="text/html",
            source_bytes=1_500_000,
            adapter=SourceAdapter.SEC_EDGAR,
            sections=[("section:document", HOLDCO_NOT_APPLICABLE_NOTE)],
        )
        inputs5 = _base_inputs(cet1_ratio_pct=14.0)
        prudential_inputs(store5, "neg-contra", inputs5)
        assert inputs5.get("cet1_scope") != "not_applicable"
        assert inputs5["cet1_ratio_pct"] == pytest.approx(14.0)
    finally:
        store5.close()

    # 6. Non-bank template is a no-op
    store6 = _make_store(tmp_path / "s6", source_key="corp")
    try:
        corp_inputs: dict[str, Any] = {"template": "corporate", "currency": "EUR"}
        prudential_inputs(store6, "corp", corp_inputs)
        assert corp_inputs == {"template": "corporate", "currency": "EUR"}
    finally:
        store6.close()


def test_reconcile_ratio_rows_without_changing_prior_periods():
    from filings_library.bank_capital import reconcile_capital_rows

    end = "2025-09-30"
    periods = ["2025-Q3", "LTM", "FY2024"]
    rows = [
        dict(
            key="cet1_ratio_pct",
            values={
                "2025-Q3": dict(end=end, val=14.6),
                "LTM": dict(end=end, val=14.6),
                "FY2024": dict(end="2024-12-31", val=13.9),
            },
        )
    ]
    stmt = dict(
        ratios=rows,
        ratios_periods=periods,
        valuation_inputs=dict(
            cet1_ratio_period_end=end,
            cet1_ratio_pct=14.1,
            cet1_mda_headroom_bps=350,
            cet1_mda_evidence=dict(detail="Binding total capital"),
        ),
    )
    reconcile_capital_rows(stmt)
    assert rows[0]["values"]["FY2024"]["val"] == 13.9
    for p in periods[:2]:
        assert rows[0]["values"][p]["val"] == 14.1
        assert rows[1]["values"][p]["val"] == 350
        assert rows[1]["values"][p]["formula"] == "Binding total capital"
    stmt["valuation_inputs"]["cet1_mda_headroom_bps"] = None
    reconcile_capital_rows(stmt)
    assert all(not r["values"].get("LTM") for r in rows if r["key"] == "cet1_mda_headroom_bps")
