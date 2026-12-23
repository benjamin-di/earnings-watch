"""Tests for Bank Peer Comps Excel export (`build_bank_comps_xlsx`).

Covers zero-growth Implied CoE (supplied numeric or blank, never recalculated from RoTBV / P/TBV),
medians and eligible counts per metric by scope (all/followed), non-positive earnings,
capital verification ('Reconciled' for arithmetic, 'N/A' for not_applicable),
and dates/reasons/sources/scope exposure in Bank Comps and Checks tabs.
"""

from __future__ import annotations

import io
from typing import Any

import openpyxl

from filings_library.xlsx_export import build_bank_comps_xlsx


def _load_wb(payload: dict[str, Any]) -> openpyxl.Workbook:
    raw = build_bank_comps_xlsx(payload)
    return openpyxl.load_workbook(io.BytesIO(raw), data_only=False)


def test_bank_comps_xlsx_uses_supplied_coe_never_recalculates_and_preserves_columns() -> None:
    """CoE uses supplied numeric value or blank even when P/TBV and RoTBV are positive."""
    payload: dict[str, Any] = {
        "scope": "all",
        "banks": [
            {
                "source_key": "synth-a",
                "ticker": "SYNA",
                "name": "Synth Bank Alpha",
                "followed": True,
                "bs_period": "2026-Q3",
                "bs_period_end": "2026-09-30",
                "opening_tbv_date": "2025-09-30",
                "ordinary_net_income": 1_200e6,
                "ordinary_income_period_end": "2026-09-30",
                "net_income_period_end": "2025-12-31",
                "ordinary_income_evidence": {
                    "detail": "LTM ordinary profit net of AT1 coupon",
                    "document_id": "doc-alpha-q3",
                    "locator": "page:14",
                },
                "p_to_tbv": 1.25,
                "rotbv_pct": 18.0,
                "pe_ltm": 7.4,
                "pe_ltm_nm": False,
                "implied_coe_pct": 13.5,  # intentionally != 18.0 / 1.25 (14.4)
                "total_shareholder_yield_pct": 9.1,
                "cet1_ratio_pct": 14.8,
                "cet1_ratio_period": "2026-Q3",
                "cet1_ratio_period_end": "2026-09-30",
                "cet1_ratio_verification_status": "verified",
                "cet1_verification_method": "arithmetic",
                "cet1_scope": "regulatory",
                "cet1_scope_evidence": {
                    "detail": "CRR regulatory consolidated",
                    "document_id": "doc-alpha-p3",
                    "locator": "page:5",
                },
                "cet1_mda_headroom_bps": 340,
                "cet1_mda_headroom_verification_status": "verified",
                "cet1_mda_evidence": {
                    "method": "reported",
                    "detail": "Pillar 3 MDA table",
                    "document_id": "doc-alpha-p3",
                    "locator": "page:9",
                },
                "cost_to_income_pct": 41.5,
                "operating_jaws_pp": 2.4,
                "cost_of_risk_bps": 26,
                "npl_ratio_pct": 1.35,
                "warn_count": 1,
                "warn_messages": ["2026-Q3: Cost / Income check warning"],
            },
            {
                "source_key": "synth-b",
                "ticker": "SYNB",
                "ordinary_income_period_end": None,
                "net_income_period_end": "2023-06-30",
                "name": "Synth Bank Beta",
                "followed": False,
                "bs_period": "FY2025",
                "bs_period_end": "2025-12-31",
                "opening_tbv_date": "2024-12-31",
                "p_to_tbv": 1.50,
                "rotbv_pct": 21.0,
                "pe_ltm": None,
                "pe_ltm_nm": False,
                "implied_coe_pct": None,  # withheld despite positive D and E
                "income_warning": "Ordinary earnings withheld (missing AT1 coupon)",
                "intangibles_carried_from": "2024-12-31",
                "cet1_ratio_pct": None,
                "cet1_scope": "not_applicable",
                "cet1_scope_evidence": {
                    "detail": "Non-bank holding structure; CET1 not applicable",
                    "document_id": "doc-beta-ar",
                    "locator": "page:22",
                },
                "cet1_mda_headroom_bps": None,
                "warn_count": 0,
                "warn_messages": [],
            },
        ],
        "medians": {
            "p_to_tbv": 1.38,
            "rotbv_pct": 19.5,
            "pe_ltm": 7.4,
            "implied_coe_pct": 13.5,
            "total_shareholder_yield_pct": 9.1,
            "cet1_ratio_pct": 14.8,
            "cet1_mda_headroom_bps": 340,
            "cost_to_income_pct": 41.5,
            "operating_jaws_pp": 2.4,
            "cost_of_risk_bps": 26,
            "npl_ratio_pct": 1.35,
        },
        "counts": {
            "p_to_tbv": 2,
            "rotbv_pct": 2,
            "pe_ltm": 1,
            "implied_coe_pct": 1,
            "total_shareholder_yield_pct": 1,
            "cet1_ratio_pct": 1,
            "cet1_mda_headroom_bps": 1,
            "cost_to_income_pct": 1,
            "operating_jaws_pp": 1,
            "cost_of_risk_bps": 1,
            "npl_ratio_pct": 1,
        },
    }

    wb = _load_wb(payload)
    try:
        assert wb.sheetnames == ["Bank Comps", "Checks"]
        ws = wb["Bank Comps"]

        # Existing column positions A..S preserved
        assert [ws.cell(row=2, column=c).value for c in range(1, 20)] == [
            "Ticker",
            "Bank",
            "BS Period",
            "P/TBV",
            "RoTBV (%)",
            "P/E (LTM)",
            "Implied CoE (%)",
            "Total Yield (%)",
            "CET1 (%)",
            "MDA Headroom (bps)",
            "C/I (%)",
            "Operating Jaws (pp)",
            "CoR (bps)",
            "NPL (%)",
            "Warnings",
            "CET1 period",
            "CET1 period end",
            "CET1 verification",
            "MDA headroom verification",
        ]

        # Row 3 (SYNA): supplied numeric CoE, NOT a formula; Reconciled for arithmetic
        assert ws["G3"].value == 13.5
        assert ws["R3"].value == "Reconciled"

        # Row 4 (SYNB): withheld CoE stays blank despite positive P/TBV (1.50) and RoTBV (21.0)
        assert ws["D4"].value == 1.50
        assert ws["E4"].value == 21.0
        assert ws["G4"].value is None
        assert ws["V4"].value is None
        # Non-applicable CET1 / MDA displays N/A
        assert ws["I4"].value == "N/A"
        assert ws["J4"].value == "N/A"
        assert ws["R4"].value == "N/A"

        # Median row (row 5) uses supplied medians from payload (not formulas) & preserves warning sum
        assert ws["D5"].value == 1.38
        assert ws["G5"].value == 13.5
        assert ws["O5"].value == "=SUM(O3:O4)"

        # Eligible count row (row 6) exposes exact eligible counts per metric
        assert "Eligible" in str(ws["A6"].value)
        assert ws["D6"].value == 2
        assert ws["F6"].value == 1
        assert ws["G6"].value == 1
        assert ws["I6"].value == 1

        # Extra metadata columns expose ordinary_income_period_end (not legacy net_income_period_end)
        row3_extra = [ws.cell(row=3, column=c).value for c in range(20, ws.max_column + 1)]
        assert "2026-09-30" in row3_extra
        assert "2025-09-30" in row3_extra

        # Checks tab preserves existing warning at row 2 and exposes reasons/dates/sources/scope
        ws_chk = wb["Checks"]
        assert ws_chk["A2"].value == "SYNA"
        assert "Cost / Income" in str(ws_chk["C2"].value)
        chk_text = "\n".join(
            " ".join(str(cell.value) for cell in row if cell.value is not None)
            for row in ws_chk.iter_rows(min_row=1)
        )
        assert "Ordinary earnings withheld" in chk_text
        assert "Non-bank holding structure" in chk_text
        assert "2024-12-31" in chk_text
        assert "zero-growth" in chk_text.lower()
    finally:
        wb.close()


def test_bank_comps_xlsx_handles_nonpositive_earnings_empty_medians_and_followed_scope() -> None:
    """Non-positive earnings, no usable median, and scope='followed' medians/counts."""
    payload: dict[str, Any] = {
        "scope": "followed",
        "banks": [
            {
                "source_key": "synth-loss",
                "ticker": "LOSS",
                "name": "Synth Loss Bank",
                "followed": True,
                "bs_period": "FY2025",
                "bs_period_end": "2025-12-31",
                "p_to_tbv": 0.65,
                "rotbv_pct": None,
                "return_warning": "Opening TBV date unavailable for average denominator",
                "ordinary_net_income": -250e6,
                "ordinary_income_period_end": "2025-12-31",
                "pe_ltm": None,
                "pe_ltm_nm": True,
                "implied_coe_pct": None,
                "income_warning": "Non-positive ordinary trailing earnings",
                "cet1_ratio_pct": 13.2,
                "cet1_ratio_period": "FY2025",
                "cet1_ratio_period_end": "2025-12-31",
                "cet1_ratio_verification_status": "verified",
                "cet1_verification_method": "filed_xbrl",
                "cet1_scope": "pro_forma",
                "cet1_ratio_estimated": True,
                "cet1_mda_headroom_bps": 210,
                "cet1_mda_headroom_verification_status": "unverified",
                "cet1_mda_evidence": {
                    "method": "calculated",
                    "cet1_only": True,
                    "detail": "CET1 less SREP MDA",
                },
                "warn_count": 0,
                "warn_messages": [],
            },
            {
                "source_key": "synth-peer",
                "ticker": "PEER",
                "name": "Unfollowed Peer Bank",
                "followed": False,
                "bs_period": "FY2025",
                "p_to_tbv": 1.9,
                "rotbv_pct": 22.0,
                "pe_ltm": 8.5,
                "implied_coe_pct": 11.8,
                "warn_count": 0,
                "warn_messages": [],
            },
        ],
        "medians": {
            "p_to_tbv": 1.28,
            "rotbv_pct": 22.0,
            "pe_ltm": 8.5,
            "implied_coe_pct": 11.8,
        },
        "counts": {
            "p_to_tbv": 2,
            "rotbv_pct": 1,
            "pe_ltm": 1,
            "implied_coe_pct": 1,
        },
        "medians_followed": {
            "p_to_tbv": 0.65,
            "rotbv_pct": None,
            "pe_ltm": None,
            "implied_coe_pct": None,
            "cet1_ratio_pct": 13.2,
            "cet1_mda_headroom_bps": 210,
        },
        "counts_followed": {
            "p_to_tbv": 1,
            "rotbv_pct": 0,
            "pe_ltm": 0,
            "implied_coe_pct": 0,
            "cet1_ratio_pct": 1,
            "cet1_mda_headroom_bps": 1,
        },
    }

    wb = _load_wb(payload)
    try:
        ws = wb["Bank Comps"]
        # Scope 'followed' excludes unfollowed peer row and uses medians_followed / counts_followed
        assert "Followed" in str(ws["A1"].value)
        assert ws["X3"].value == "CET1 only"
        assert ws["A3"].value == "LOSS"
        # Row 4 is Median (only 1 followed bank)
        assert ws["A4"].value == "Median (1)"
        # Non-positive earnings: P/E shows n/m, CoE is blank
        assert ws["F3"].value == "n/m"
        assert ws["G3"].value is None
        # No usable median -> blank (not #NUM!, not peer's 11.8/22.0)
        assert ws["D4"].value == 0.65
        assert ws["E4"].value is None
        assert ws["F4"].value is None
        assert ws["G4"].value is None
        # Eligible count row (row 5) shows 0 for empty metrics and 1 for eligible
        assert ws["D5"].value == 1
        assert ws["E5"].value == 0
        assert ws["F5"].value == 0
        assert ws["G5"].value == 0
        assert ws["I5"].value == 1

        ws_chk = wb["Checks"]
        chk_text = "\n".join(
            " ".join(str(cell.value) for cell in row if cell.value is not None)
            for row in ws_chk.iter_rows(min_row=1)
        )
        assert "Opening TBV date unavailable" in chk_text
        assert "Non-positive ordinary trailing earnings" in chk_text
        assert "followed" in chk_text.lower()
    finally:
        wb.close()
