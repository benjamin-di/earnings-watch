"""Synthetic fail-first & adversarial tests for prudential MDA headroom recovery."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from filings_library.bank_capital import prudential_inputs
from filings_library.models import (
    CompanyTarget,
    DocumentRecord,
    ExtractedSection,
    FormFamily,
    SourceAdapter,
)
from filings_library.store import FilingsStore


def _make_store(
    tmp_path: Path,
    *,
    source_key: str = "sample-group",
    name: str = "Sample Group PLC",
    ticker: str = "SMPL",
) -> FilingsStore:
    store = FilingsStore(tmp_path / f"{source_key}.sqlite3")
    store.upsert_company(CompanyTarget(source_key=source_key, name=name, ticker=ticker))
    return store


def _add_doc(
    store: FilingsStore,
    *,
    source_key: str = "sample-group",
    document_id: str,
    form_family: FormFamily = FormFamily.CURRENT_REPORT,
    form_type: str = "current_report",
    fiscal_period: str | None = "2024Q3",
    filing_date: str = "2024-10-25",
    period_end: str = "2024-09-30",
    title: str = "Sample Group Q3 2024 Pillar 3 Report",
    source_mime: str = "application/pdf",
    sections: list[tuple[str, str]],
) -> None:
    store.upsert_document(
        DocumentRecord(
            document_id=document_id,
            source_key=source_key,
            adapter=SourceAdapter.EARNINGS_WATCH,
            external_id=document_id,
            form_family=form_family,
            form_type=form_type,
            title=title,
            filing_date=filing_date,
            period_end=period_end,
            source_url=f"https://example.invalid/{document_id}",
            source_mime=source_mime,
            source_bytes=500_000,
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


def _base_inputs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "template": "bank",
        "currency": "EUR",
        "bs_period": "2024-Q3",
        "bs_period_end": "2024-09-30",
        "cet1_capital": None,
        "latest_cet1_capital": None,
        "latest_cet1_period": None,
        "rwa": None,
        "cet1_ratio_pct": 15.0,
        "cet1_ratio_basis": "reported",
        "cet1_ratios_by_basis": {},
        "cet1_ratio_period": "2024-Q3",
        "cet1_ratio_period_end": "2024-09-30",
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


# --- Synthetic fixtures covering 6 structural layouts (100% invented numbers & text) ---

INTERIM_COVER_Q3 = """<!-- page: 2 -->
Veridian Bank S.p.A.
Consolidated interim report as at 30 September 2024
"""

INTERIM_REQ_P18 = """<!-- page: 18 -->
Capital adequacy

The Group must meet the following requirements on a consolidated basis as at 30 September 2024:
- 9.20% CET1 Ratio;
- 11.10% Tier1 Ratio;
- 13.60% Total Capital Ratio.

Under the next SREP decision, starting from 1 January 2025 the consolidated TSCR is 10.10% (P2R 2.10%).
"""

INTERIM_OWN_FUNDS_P19 = """<!-- page: 19 -->
Capital summary (EUR m)

                         Item                     30 09 2024  31 12 2023

 OWN FUNDS
 Common Equity Tier 1 (CET1)                        15,400.0    14,250.0
 Tier 1 (T1)                                        15,600.0    14,440.0
 Tier 2 (T2)                                         1,900.0     1,805.0
 Total capital (TC)                                 17,500.0    16,245.0

 RISK-WEIGHTED ASSETS
 Credit risk                                        80,000.0    76,000.0
 Total risk-weighted assets                        100,000.0    95,000.0

 CAPITAL RATIOS
 CET1 capital ratio                                   15.40%      15.00%
 Tier1 capital ratio                                  15.60%      15.20%
 Total capital ratio                                  17.50%      17.10%
"""

UK_KM1_GROUP_P7 = """<!-- page: 7 -->
Table 1: KM1 - Key metrics - Part 1
    KM1                                                            30.09.24   30.06.24   31.12.23
     ref                                                                 £m         £m         £m
1          Common Equity Tier 1 (CET1) capital                       14,600     14,500     14,400
2          Tier 1 capital                                            17,200     17,100     17,000
3          Total capital                                             20,400     20,300     20,200
4          Total risk-weighted exposure amount                      100,000    100,000    100,000
5          Common Equity Tier 1 ratio (%)                             14.6%      14.5%      14.4%
6          Tier 1 ratio (%)                                           17.2%      17.1%      17.0%
7          Total capital ratio (%)                                    20.4%      20.3%      20.2%
UK 7a  Additional CET1 SREP requirements (%)                           2.2%       2.2%       2.2%
UK 7b  Additional AT1 SREP requirements (%)                            0.8%       0.8%       0.8%
UK 7c  Additional T2 SREP requirements (%)                             1.0%       1.0%       1.0%
UK 7d  Total SREP own funds requirements (%)                          12.0%      12.0%      12.0%
8      Capital conservation buffer (%)                                 2.5%       2.5%       2.5%
9      Institution specific countercyclical capital buffer (%)         1.0%       1.0%       1.0%
10     Global Systemically Important Institution buffer (%)            1.0%       1.0%       1.0%
11     Combined buffer requirement (%)                                 4.5%       4.5%       4.5%
UK 11a Overall capital requirements (%)                               16.5%      16.5%      16.5%
12     CET1 available after meeting the total SREP own funds requirements (%) 7.9% 7.8% 7.7%
"""

UK_KM1_SUB_P7 = """<!-- page: 7 -->
Table 1: KM1 - Key metrics - Part 1
KM1                                                                30.09.24   30.06.24   31.12.23
ref                                                                      £m         £m         £m
1         Common Equity Tier 1 (CET1) capital                         6,500      6,450      6,400
2         Tier 1 (T1) capital                                         7,800      7,750      7,700
3         Total capital1                                              9,200      9,150      9,100
4         Total risk-weighted exposure amount                        50,000     50,000     50,000
5         Common Equity Tier 1 ratio (%)                              13.0%      12.9%      12.8%
6         Tier 1 ratio (%)                                            15.6%      15.5%      15.4%
7         Total capital ratio (%)                                     18.4%      18.3%      18.2%
UK 7a     Additional CET1 SREP requirements (%)                        2.0%       2.0%       2.0%
UK 7b     Additional AT1 SREP requirements (%)                         0.6%       0.6%       0.6%
UK 7c     Additional T2 SREP requirements (%)                          0.8%       0.8%       0.8%
UK 7d     Total SREP own funds requirements (%)                       11.4%      11.4%      11.4%
11        Combined buffer requirement (%)                              3.5%       3.5%       3.5%
UK 11a    Overall capital requirements (%)                            14.9%      14.9%      14.9%
12        CET1 available after meeting the total SREP own funds        6.5%       6.4%       6.3%
"""

FIN_STRUCTURE_P9 = """<!-- page: 9 -->
GROUP SOLVENCY

As of 30 September 2024, the Group CET1 ratio was 14.1%1, around 380 basis points2 above the regulatory requirement.

                                                    30/09/2024        31/12/2023    Requirements

    CET1(3)                                              14.1%             13.9%          10.35%
    Tier 1 ratio(3)                                      16.4%             16.2%          12.25%
    Total Capital(3)                                     19.0%             18.8%          14.80%
    Leverage ratio(3)                                     4.8%              4.7%           3.50%

    In EURbn                                        30/09/2024        31/12/2023
    Risk-weighted assets (RWA)                             250               240

1 Pro forma including Q3 24 results after ordinary dividend accrual.
2 Following regulatory requirements which will apply from 1 January 2025, the Group holds a pro forma buffer of approximately 350 basis points.
3 Transitional basis.
"""

TWOLINE_PLAIN_KM1_P8 = """<!-- page: 8 -->
Boreal Credit Corp
Pillar 3 Report as of September 30, 2024

EU KM1 – Key metrics template
                                                                    a         b         c
                                                               Sep 30,   Jun 30,   Dec 31,
          in € m. (unless stated otherwise)                      2024      2024      2023
1         Common Equity Tier 1 (CET 1) capital                  13,750    13,600    13,500
2         Tier 1 capital                                        16,500    16,350    16,250
3         Total capital                                         19,200    19,050    18,950
4         Total risk-weighted exposure amount                  100,000   100,000   100,000
5         Common Equity Tier 1 ratio (%)                         13.75     13.60     13.50
6         Tier 1 ratio (%)                                       16.50     16.35     16.25
7         Total capital ratio (%)                                19.20     19.05     18.95
          Additional own funds requirements to address
EU 7d     risks other than the risk of excessive leverage (%)     2.40      2.40      2.40
             of which:
EU 7e        to be made up of CET 1 capital (percentage points)   1.35      1.35      1.35
EU 7f        to be made up of Tier 1 capital (percentage points)  1.80      1.80      1.80
EU 7g     Total SREP own funds requirements (%)                  10.40     10.40     10.40
11        Combined buffer requirement (%)                         4.80      4.80      4.80
EU 11a    Overall capital requirements (%)                       15.20     15.20     15.20
12        CET 1 available after meeting the total SREP own funds requirements (%) 7.90 7.75 7.65
"""

REG_KM1_WITH_FORWARD_P14 = """<!-- page: 14 -->
Key metrics template (EU KM1 Reg. 2024/3172)
Key capital metrics for Meridian Bancorp Group.
                                                                                   (millions of euro)
                                                            30.09.2024  30.06.2024  31.12.2023
   1       Common Equity Tier 1 (CET1) capital                  13,240      13,100      13,000
   2       Tier 1 capital                                       16,000      15,850      15,750
   3       Total capital                                        19,000      18,850      18,750
   4       Total risk exposure amount                          100,000     100,000     100,000
   5       Common Equity Tier 1 ratio (%)                       13.24%      13.10%      13.00%
   6       Tier 1 ratio (%)                                     16.00%      15.85%      15.75%
   7       Total capital ratio (%)                              19.00%      18.85%      18.75%
 EU 7d     Additional own funds requirements to address risks other than the risk of excessive leverage (%) 2.00% 2.00% 2.00%
 EU 7e       of which: to be made up of CET1 capital (percentage points) 1.13% 1.13% 1.13%
 EU 7f       of which: to be made up of Tier 1 capital (percentage points) 1.50% 1.50% 1.50%
 EU 7g     Total SREP own funds requirements (%)                10.00%      10.00%      10.00%
  11       Combined buffer requirement (%)                       4.10%       4.10%       4.10%
 EU 11a    Overall capital requirements (%)                     14.10%      14.10%      14.10%
  12       CET1 available after meeting the total SREP own funds requirements (%) 7.61% 7.47% 7.37%
"""

FORWARD_SREP_PROSE_P24 = """<!-- page: 24 -->
Capital requirements
Current overall CET1 requirement is 9.90% as of 1 January 2024.
As of 1 January 2025, the overall CET1 requirement is 10.05%.
"""

XLSX_PIPE_KM1 = """## KM1 Summary

| Key Metrics |  |  |  |  | Harborlight Holdings Group |
| --- | --- | --- | --- | --- | --- |
| EU KM1 - Key metrics template |  |  |  |  |  |
|  |  | a | b | c | d |
|  |  | 30/09/20241,2 | 30/06/20241 | 31/12/20233 | 30/09/20233 |
|  |  | € million | € million | € million | € million |
| 1 | Common Equity Tier 1 (CET1) capital | 1477 | 1464 | 1440 | 1424 |
| 2 | Tier 1 capital | 1648 | 1632 | 1608 | 1592 |
| 3 | Total capital | 1856 | 1840 | 1816 | 1800 |
| 4 | Total risk exposure amount | 8000 | 8000 | 8000 | 8000 |
| 5 | Common Equity Tier 1 ratio (%) | 0.184625 | 0.183 | 0.18 | 0.178 |
| 6 | Tier 1 ratio (%) | 0.206 | 0.204 | 0.201 | 0.199 |
| 7 | Total capital ratio (%) | 0.232 | 0.23 | 0.227 | 0.225 |
| EU 7d | Additional own funds requirements to address risks other than the risk of excessive leverage (%) | 0.024 | 0.024 | 0.024 | 0.024 |
| EU 7e | of which: to be made up of CET1 capital (percentage points) | 0.0135 | 0.0135 | 0.0135 | 0.0135 |
| EU 7f | of which: to be made up of Tier 1 capital (percentage points) | 0.018 | 0.018 | 0.018 | 0.018 |
| EU 7g | Total SREP own funds requirements (%) | 0.104 | 0.104 | 0.104 | 0.104 |
| 11 | Combined buffer requirement (%) | 0.056025 | 0.056025 | 0.056 | 0.056 |
| EU 11a | Overall capital requirements (%) | 0.160025 | 0.160025 | 0.16 | 0.16 |
| 12 | CET1 available after meeting the total SREP own funds requirements (%) | 0.126125 | 0.1245 | 0.1215 | 0.1195 |
| Notes: |  |  |  |  |  |
| 1. Includes reviewed interim profits in accordance with Article 26(2) of the CRR. |  |  |  |  |  |
| 2. Excludes Q3 2024 profits. Including quarterly profits, the CET1 ratio and Total Capital ratio stood at 18.8% and 23.6% respectively. |  |  |  |  |  |
"""


def test_interim_report_null_fp_opaque_title_recovers_binding_total_capital_390bps(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path, source_key="veridian-bank", name="Veridian Bank S.p.A.")
    try:
        _add_doc(
            store,
            source_key="veridian-bank",
            document_id="doc-interim-opaque",
            form_family=FormFamily.INTERIM_REPORT,
            form_type="interim_report",
            fiscal_period=None,
            filing_date="undated",
            period_end="",
            title="interim-pack",
            sections=[
                ("page:2", INTERIM_COVER_Q3),
                ("page:18", INTERIM_REQ_P18),
                ("page:19", INTERIM_OWN_FUNDS_P19),
            ],
        )
        inputs = _base_inputs(cet1_ratio_pct=15.40)
        prudential_inputs(store, "veridian-bank", inputs)

        assert inputs["cet1_mda_requirement_pct"] == pytest.approx(9.20)
        assert inputs["cet1_mda_headroom_bps"] == 390
        assert inputs["cet1_mda_headroom_verification_status"] == "verified"
        ev = inputs["cet1_mda_evidence"]
        assert ev["document_id"] == "doc-interim-opaque"
        assert ev["locator"] == "page:18"
        assert ev["method"] == "calculated"
        assert ev["at1_gap_bps"] == 230
        assert "2025" not in ev["detail"]

        different_ratio = _base_inputs(cet1_ratio_pct=15.345)
        prudential_inputs(store, "veridian-bank", different_ratio)
        assert different_ratio["cet1_mda_headroom_bps"] is None
    finally:
        store.close()


def test_uk_km1_group_rejects_bank_plc_and_country_subsidiaries_using_issuer_identity(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path, source_key="kestrel", name="Kestrel", ticker="KSTL")
    try:
        _add_doc(
            store,
            source_key="kestrel",
            document_id="doc-kestrel-group",
            title="Kestrel PLC Q3 2024 Pillar 3 Report",
            filing_date="undated",
            sections=[
                (
                    "page:2",
                    "<!-- page: 2 -->\nKestrel PLC\nQ3 2024 Pillar 3 Report\n30 September 2024",
                ),
                ("page:7", UK_KM1_GROUP_P7),
            ],
        )
        _add_doc(
            store,
            source_key="kestrel",
            document_id="doc-bank-sub",
            title="Kestrel Bank PLC Q3 2024 Pillar 3 Report",
            filing_date="undated",
            sections=[
                ("page:2", "<!-- page: 2 -->\nKestrel Bank PLC\nQ3 2024 Pillar 3 Report"),
                ("page:7", UK_KM1_SUB_P7),
            ],
        )
        _add_doc(
            store,
            source_key="kestrel",
            document_id="doc-uk-sub",
            title="Kestrel Bank UK PLC Q3 2024 Pillar 3 Report",
            filing_date="undated",
            sections=[("page:7", UK_KM1_SUB_P7)],
        )
        _add_doc(
            store,
            source_key="kestrel",
            document_id="doc-ie-sub",
            title="Kestrel Bank Ireland PLC Q3 2024 Pillar 3 Report",
            filing_date="undated",
            sections=[("page:7", UK_KM1_SUB_P7)],
        )
        inputs = _base_inputs(currency="GBP", cet1_ratio_pct=14.6)
        prudential_inputs(store, "kestrel", inputs)

        assert inputs["cet1_scope"] == "regulatory"
        assert inputs["cet1_mda_requirement_pct"] == pytest.approx(11.20)
        assert inputs["cet1_mda_headroom_bps"] == 340
        assert inputs["cet1_mda_headroom_verification_status"] == "verified"
        ev = inputs["cet1_mda_evidence"]
        assert ev["document_id"] == "doc-kestrel-group"
        assert ev["locator"] == "page:7"
        assert ev["at1_gap_bps"] == 0
    finally:
        store.close()


def test_financial_structure_table_recovers_375bps_pro_forma_with_approx_and_excludes_2025(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path, source_key="solstice-fin", name="Solstice Financial Group")
    try:
        _add_doc(
            store,
            source_key="solstice-fin",
            document_id="doc-q3-release",
            form_family=FormFamily.RESULTS_RELEASE,
            form_type="results_release",
            filing_date="undated",
            title="Q3 2024 Results Release",
            sections=[("page:9", FIN_STRUCTURE_P9)],
        )
        inputs = _base_inputs(cet1_ratio_pct=14.1)
        prudential_inputs(store, "solstice-fin", inputs)

        assert inputs["cet1_scope"] == "pro_forma"
        assert inputs["cet1_mda_requirement_pct"] == pytest.approx(10.35)
        assert inputs["cet1_mda_headroom_bps"] == 375
        ev = inputs["cet1_mda_evidence"]
        assert ev["document_id"] == "doc-q3-release"
        assert ev["basis"] == "phased_in"
        assert ev["locator"] == "page:9"
        assert ev["method"] == "calculated"
        assert ev["at1_gap_bps"] == 0
        assert "380" in ev["detail"]
        assert "pro forma" in ev["detail"].lower()
        assert "350" not in ev["detail"]
        assert "2025" not in ev["detail"]
        scope_ev = inputs["cet1_scope_evidence"]
        assert scope_ev["scope"] == "pro_forma"
        assert "pro forma" in scope_ev["detail"].lower()
    finally:
        store.close()


def test_eu_km1_twoline_date_plain_decimals_spaced_cet1_recovers_310bps(tmp_path: Path) -> None:
    store = _make_store(tmp_path, source_key="boreal-credit", name="Boreal Credit Corp")
    try:
        _add_doc(
            store,
            source_key="boreal-credit",
            document_id="doc-bc-p3",
            title="Boreal Credit Corp Pillar 3 Report Q3 2024",
            sections=[("page:8", TWOLINE_PLAIN_KM1_P8)],
        )
        inputs = _base_inputs(cet1_ratio_pct=13.75)
        prudential_inputs(store, "boreal-credit", inputs)

        assert inputs["cet1_scope"] == "regulatory"
        assert inputs["cet1_mda_requirement_pct"] == pytest.approx(10.65)
        assert inputs["cet1_mda_headroom_bps"] == 310
        assert inputs["cet1_mda_headroom_verification_status"] == "verified"
        ev = inputs["cet1_mda_evidence"]
        assert ev["document_id"] == "doc-bc-p3"
        assert ev["locator"] == "page:8"
        assert ev["at1_gap_bps"] == 0
    finally:
        store.close()


def test_eu_km1_reg_header_recovers_351bps_and_excludes_forward_requirements(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path, source_key="meridian-bank", name="Meridian Bancorp")
    try:
        _add_doc(
            store,
            source_key="meridian-bank",
            document_id="doc-mb-p3",
            title="Meridian Bancorp Pillar 3 Report Q3 2024",
            sections=[
                ("page:14", REG_KM1_WITH_FORWARD_P14),
                ("page:24", FORWARD_SREP_PROSE_P24),
            ],
        )
        inputs = _base_inputs(
            cet1_ratio_pct=13.2,
            cet1_ratio_verification_status="unverified",
            cet1_mda_requirement_pct=9.90,
            cet1_mda_headroom_bps=330,
            cet1_mda_headroom_verification_status="unverified",
            cet1_mda_evidence=None,
        )
        prudential_inputs(store, "meridian-bank", inputs)

        assert inputs["cet1_scope"] == "regulatory"
        assert inputs["cet1_ratio_pct"] == pytest.approx(13.24)
        assert inputs["cet1_mda_requirement_pct"] == pytest.approx(9.73)
        assert inputs["cet1_mda_headroom_bps"] == 351
        assert inputs["cet1_mda_headroom_verification_status"] == "verified"
        ev = inputs["cet1_mda_evidence"]
        assert ev["document_id"] == "doc-mb-p3"
        assert ev["locator"] == "page:14"
        assert ev["ratio_pct"] == pytest.approx(13.24)
        assert ev["requirement_pct"] == pytest.approx(9.73)
    finally:
        store.close()


def test_eu_km1_advances_verified_single_decimal_ratio_when_amounts_match(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path, source_key="meridian-bank", name="Meridian Bancorp")
    try:
        _add_doc(
            store,
            source_key="meridian-bank",
            document_id="doc-mb-p3",
            title="Meridian Bancorp Pillar 3 Report Q3 2024",
            sections=[("page:14", REG_KM1_WITH_FORWARD_P14)],
        )
        inputs = _base_inputs(
            cet1_capital=13_240_000_000.0,
            rwa=100_000_000_000.0,
            cet1_ratio_pct=13.2,
            cet1_ratios_by_basis={"reported": 13.2},
            cet1_ratio_verification_status="verified",
            cet1_verification_method="arithmetic",
        )
        prudential_inputs(store, "meridian-bank", inputs)

        assert inputs["cet1_scope"] == "regulatory"
        assert inputs["cet1_ratio_pct"] == pytest.approx(13.24)
        assert inputs["cet1_ratios_by_basis"]["reported"] == pytest.approx(13.24)
        assert inputs["cet1_ratio_verification_status"] == "verified"
        assert inputs["cet1_mda_requirement_pct"] == pytest.approx(9.73)
        assert inputs["cet1_mda_headroom_bps"] == 351
        assert inputs["cet1_mda_headroom_verification_status"] == "verified"
        ev = inputs["cet1_mda_evidence"]
        assert ev["document_id"] == "doc-mb-p3"
        assert ev["locator"] == "page:14"
        assert ev["ratio_pct"] == pytest.approx(13.24)
    finally:
        store.close()


@pytest.mark.parametrize("starting_ratio", [18.5, 18.8])
def test_xlsx_pipe_km1_unrounded_recovers_701bps(tmp_path: Path, starting_ratio: float) -> None:
    store = _make_store(tmp_path, source_key="harborlight", name="Harborlight Holdings")
    try:
        _add_doc(
            store,
            source_key="harborlight",
            document_id="doc-hl-p3-xlsx",
            title="Harborlight Holdings Pillar 3 Report Q3 2024",
            source_mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            sections=[("section:sheet-km1-summary", XLSX_PIPE_KM1)],
        )
        inputs = _base_inputs(
            cet1_ratio_pct=starting_ratio,
            cet1_ratio_basis="phased_in",
            cet1_ratio_verification_status="unverified",
        )
        prudential_inputs(store, "harborlight", inputs)

        assert inputs["cet1_scope"] == "regulatory"
        assert inputs["cet1_mda_requirement_pct"] == pytest.approx(11.45)
        assert inputs["cet1_mda_headroom_bps"] == 701
        assert inputs["cet1_ratio_pct"] == pytest.approx(18.46)
        assert inputs["cet1_mda_headroom_verification_status"] == "verified"
        ev = inputs["cet1_mda_evidence"]
        assert ev["document_id"] == "doc-hl-p3-xlsx"
        assert ev["locator"] == "section:sheet-km1-summary"
        assert ev["at1_gap_bps"] == 0
    finally:
        store.close()


def test_adversarial_guards_fail_closed(tmp_path: Path) -> None:
    # 1. Interim report with null fiscal_period whose cover page is a DIFFERENT period (Q2) -> reject
    s1 = _make_store(tmp_path / "a1", source_key="adv-wrong-q", name="Cobalt Bank")
    try:
        _add_doc(
            s1,
            source_key="adv-wrong-q",
            document_id="doc-q2",
            form_family=FormFamily.INTERIM_REPORT,
            form_type="interim_report",
            fiscal_period=None,
            filing_date="undated",
            period_end="",
            title="interim-pack",
            sections=[
                ("page:2", "Consolidated interim report as at 30 June 2024"),
                ("page:18", INTERIM_REQ_P18.replace("30 September 2024", "30 June 2024")),
                ("page:19", INTERIM_OWN_FUNDS_P19.replace("30 09 2024", "30 06 2024")),
            ],
        )
        inp1 = _base_inputs(cet1_ratio_pct=15.40)
        prudential_inputs(s1, "adv-wrong-q", inp1)
        assert inp1["cet1_mda_headroom_bps"] is None
    finally:
        s1.close()

    # 2. Broken own-funds arithmetic (CET1 / RWA != printed ratio) -> reject
    s2 = _make_store(tmp_path / "a2", source_key="adv-bad-of", name="Cobalt Bank")
    try:
        _add_doc(
            s2,
            source_key="adv-bad-of",
            document_id="doc-bad-of",
            form_family=FormFamily.INTERIM_REPORT,
            form_type="interim_report",
            fiscal_period="2024Q3",
            filing_date="undated",
            title="Consolidated Interim Report",
            sections=[
                ("page:18", INTERIM_REQ_P18),
                ("page:19", INTERIM_OWN_FUNDS_P19.replace("15,400.0", "14,000.0")),
            ],
        )
        inp2 = _base_inputs(cet1_ratio_pct=15.40)
        prudential_inputs(s2, "adv-bad-of", inp2)
        assert inp2["cet1_mda_headroom_bps"] is None
    finally:
        s2.close()

    # 3. Conflicting group KM1 documents -> fail closed
    s3 = _make_store(tmp_path / "a3", source_key="adv-conflict", name="Boreal Credit Corp")
    try:
        _add_doc(
            s3,
            source_key="adv-conflict",
            document_id="doc-g1",
            title="Boreal Credit Corp Pillar 3 Report Q3 2024",
            sections=[("page:8", TWOLINE_PLAIN_KM1_P8)],
        )
        _add_doc(
            s3,
            source_key="adv-conflict",
            document_id="doc-g2",
            title="Boreal Credit Corp Consolidated Pillar 3 Q3 2024",
            sections=[
                (
                    "page:8",
                    TWOLINE_PLAIN_KM1_P8.replace("13,750", "14,250")
                    .replace("13.75", "14.25")
                    .replace("7.90", "8.40"),
                )
            ],
        )
        inp3 = _base_inputs(cet1_ratio_pct=13.75)
        prudential_inputs(s3, "adv-conflict", inp3)
        assert inp3["cet1_mda_headroom_bps"] is None
    finally:
        s3.close()

    # 4. Broken UK KM1 SREP sum (UK 7a + UK 7b + UK 7c + 8.0 != UK 7d) -> fail closed
    s4 = _make_store(tmp_path / "a4", source_key="adv-uk-sum", name="Kestrel PLC")
    try:
        _add_doc(
            s4,
            source_key="adv-uk-sum",
            document_id="doc-bad-uk",
            title="Kestrel PLC Q3 2024 Pillar 3 Report",
            sections=[
                ("page:2", "<!-- page: 2 -->\nKestrel PLC\nQ3 2024 Pillar 3 Report"),
                ("page:7", UK_KM1_GROUP_P7.replace("0.8%", "1.8%")),
            ],
        )
        inp4 = _base_inputs(currency="GBP", cet1_ratio_pct=14.6)
        prudential_inputs(s4, "adv-uk-sum", inp4)
        assert inp4["cet1_mda_headroom_bps"] is None
    finally:
        s4.close()

    # 5. Sub-consolidated KM1 marker in body -> fail closed
    s5 = _make_store(tmp_path / "a5", source_key="adv-subcon", name="Kestrel PLC")
    try:
        _add_doc(
            s5,
            source_key="adv-subcon",
            document_id="doc-subcon",
            title="Kestrel PLC Q3 2024 Pillar 3 Report",
            sections=[
                (
                    "page:7",
                    UK_KM1_GROUP_P7.replace(
                        "Table 1: KM1 - Key metrics - Part 1",
                        "Table 1: KM1 - Key metrics - Part 1 (sub-consolidated basis)",
                    ),
                )
            ],
        )
        inp5 = _base_inputs(currency="GBP", cet1_ratio_pct=14.6)
        prudential_inputs(s5, "adv-subcon", inp5)
        assert inp5["cet1_mda_headroom_bps"] is None
    finally:
        s5.close()


@pytest.mark.parametrize("ratio,capital", [(13.2, 13_200e6), (13.23, 13_240e6)])
def test_km1_does_not_overwrite_conflicting_verified_inputs(
    tmp_path: Path, ratio: float, capital: float
) -> None:
    store = _make_store(tmp_path, source_key="meridian-bank", name="Meridian Bancorp")
    try:
        _add_doc(
            store,
            source_key="meridian-bank",
            document_id="doc-mb-p3",
            title="Meridian Bancorp Pillar 3 Report Q3 2024",
            sections=[("page:14", REG_KM1_WITH_FORWARD_P14)],
        )
        inputs = _base_inputs(
            cet1_capital=capital,
            rwa=100_000e6,
            cet1_ratio_pct=ratio,
            cet1_verification_method="arithmetic",
        )
        prudential_inputs(store, "meridian-bank", inputs)
        assert inputs["cet1_ratio_pct"] == ratio
        assert inputs["cet1_capital"] == capital
        assert inputs["cet1_mda_headroom_bps"] is None
    finally:
        store.close()


def test_parent_title_does_not_override_subsidiary_table_header(tmp_path: Path) -> None:
    store = _make_store(tmp_path, source_key="kestrel", name="Kestrel")
    try:
        _add_doc(
            store,
            source_key="kestrel",
            document_id="generic",
            title="Kestrel Pillar 3 Report Q3 2024",
            sections=[
                ("page:1", "Pillar 3 Report Q3 2024"),
                ("page:7", "Kestrel Bank UK PLC\n" + UK_KM1_SUB_P7),
            ],
        )
        inputs = _base_inputs(currency="GBP", cet1_ratio_pct=13.0)
        prudential_inputs(store, "kestrel", inputs)
        assert inputs["cet1_mda_headroom_bps"] is None
    finally:
        store.close()


@pytest.mark.parametrize("scope", ["sub-consolidated", "solo consolidated"])
def test_non_group_tables_are_excluded(scope: str) -> None:
    from filings_library.bank_prudential_tables import (
        parse_capital_requirements_table,
        parse_dated_three_tier_requirements,
        parse_own_funds_table,
    )

    end = "2024-09-30"
    assert (
        parse_dated_three_tier_requirements("page:1", scope + "\n" + INTERIM_REQ_P18, end) is None
    )
    assert (
        parse_own_funds_table("test", "page:2", scope + "\n" + INTERIM_OWN_FUNDS_P19, end, "EUR")
        is None
    )
    assert (
        parse_capital_requirements_table(
            "test", "page:3", scope + "\n" + FIN_STRUCTURE_P9, end, "EUR"
        )
        is None
    )


@pytest.mark.parametrize(
    "header,basis",
    [
        ("2025 Requirements", "reported"),
        ("Requirements 01/01/2025", "reported"),
        ("Requirements (2)", "reported"),
        ("Requirements", "fully_implemented"),
        ("Requirements 01/12/2024", "reported"),
    ],
)
def test_solvency_table_requires_compatible_basis_and_current_requirements(
    tmp_path: Path, header: str, basis: str
) -> None:
    store = _make_store(tmp_path, source_key="solstice-fin", name="Solstice Financial Group")
    try:
        _add_doc(
            store,
            source_key="solstice-fin",
            document_id="date",
            sections=[("page:9", FIN_STRUCTURE_P9.replace("Requirements", header))],
        )
        inputs = _base_inputs(cet1_ratio_pct=14.1, cet1_ratio_basis=basis)
        prudential_inputs(store, "solstice-fin", inputs)
        assert inputs["cet1_mda_headroom_bps"] is None
        assert inputs["cet1_scope"] == "reported"
    finally:
        store.close()


def test_conflicting_solvency_tables_do_not_set_scope(tmp_path: Path) -> None:
    store = _make_store(tmp_path, source_key="solstice-fin", name="Solstice Financial Group")
    try:
        _add_doc(
            store,
            source_key="solstice-fin",
            document_id="mixed",
            sections=[
                ("page:9", FIN_STRUCTURE_P9),
                ("page:10", FIN_STRUCTURE_P9.replace("10.35%", "10.45%")),
            ],
        )
        inputs = _base_inputs(cet1_ratio_pct=14.1)
        prudential_inputs(store, "solstice-fin", inputs)
        assert inputs["cet1_mda_headroom_bps"] is None
        assert inputs["cet1_scope"] == "reported"
    finally:
        store.close()


@pytest.mark.parametrize("status,raw_ratio", [("verified", "0.184625"), ("unverified", "0.18442")])
def test_km1_rejects_unproved_or_inconsistent_rounding(
    tmp_path: Path, status: str, raw_ratio: str
) -> None:
    store = _make_store(tmp_path, source_key="harborlight", name="Harborlight Holdings")
    try:
        _add_doc(
            store,
            source_key="harborlight",
            document_id="rounded",
            title="Harborlight Holdings Pillar 3 Report Q3 2024",
            source_mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            sections=[("section:sheet-km1-summary", XLSX_PIPE_KM1.replace("0.184625", raw_ratio))],
        )
        inputs = _base_inputs(cet1_ratio_pct=18.5, cet1_ratio_verification_status=status)
        prudential_inputs(store, "harborlight", inputs)
        assert inputs["cet1_ratio_pct"] == 18.5
        assert inputs["cet1_scope"] == "reported"
        assert inputs["cet1_mda_headroom_bps"] is None
    finally:
        store.close()


@pytest.mark.parametrize("label", ["Fully phased-in", "Fully phased in", "Fully loaded"])
def test_fully_implemented_solvency_basis(label: str) -> None:
    from filings_library.bank_prudential_tables import parse_capital_requirements_table

    page = FIN_STRUCTURE_P9.replace("Transitional", label)
    table = parse_capital_requirements_table("test", "page:9", page, "2024-09-30", "EUR")
    assert table and table.basis == "fully_implemented"
    mixed = page + "\n4 Transitional basis."
    assert parse_capital_requirements_table("test", "page:9", mixed, "2024-09-30", "EUR") is None
