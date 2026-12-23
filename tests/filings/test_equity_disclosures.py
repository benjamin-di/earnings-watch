"""An abbreviated balance sheet must still account for other equity holders."""

from typing import Any

import pytest

from filings_library.bank_snapshot import bank_line
from filings_library.financials import (
    build_financial_statements,
    extract_bank_equity_bridge_from_bs_tree,
)


def _sheet(period: str, end: str, **values: float) -> dict[str, dict[str, Any]]:
    return extract_bank_equity_bridge_from_bs_tree(
        {
            "has_as_reported": True,
            "periods": [period],
            "period_meta": {period: {"period_end": end}},
            "unit": "EUR",
            "rows": [
                {
                    "concept": f"databook:bs:equity:{key}",
                    "label": key,
                    "values": {period: {"val": val}},
                }
                for key, val in values.items()
            ],
        }
    )


def _statements(**new: float) -> dict[str, Any]:
    annual = _sheet(
        "FY2025",
        "2025-12-31",
        Equity=3000,
        NoncontrollingInterests=50,
        AdditionalEquityInstruments=220,
        Goodwill=30,
    )
    interim = _sheet("2026-Q3", "2026-09-30", Equity=3100, **new)
    raw = {
        "source_key": "bank",
        "statement": "bs",
        "fiscal_year": 2026,
        "fiscal_period": "Q3",
        "duration": "instant",
        "period_end": "2026-09-30",
        "basis": "reported",
        "currency": "EUR",
        "source_method": "databook_xlsx",
        "verification_status": "verified",
        "tier": 2,
    }
    return build_financial_statements(
        [
            dict(raw, metric_key=key, value=3100)
            for key in ("stockholders_equity", "tangible_equity")
        ],
        template="bank",
        bank_bs_bridge=annual | interim,
    )


@pytest.mark.parametrize(
    ("lines", "missing"),
    [
        ({"NoncontrollingInterests": 50}, "AT1"),
        ({"AdditionalEquityInstruments": 220}, "NCI"),
        ({"EquityAttributableToOwnersOfParent": 3050}, "AT1"),
    ],
)
def test_an_omitted_deduction_keeps_the_previous_book_value(lines, missing):
    statements = _statements(**lines)
    v = statements["valuation_inputs"]
    assert (v["bs_period"], v["book_value"], v["tangible_book_value"]) == ("FY2025", 2730, 2700)
    for row in statements["ratios"]:
        if row["key"] in {"book_value", "tangible_book_value"}:
            assert "2026-Q3" not in row["values"]
    line = bank_line(statements)
    assert line and any(
        "2026-Q3" in msg and missing in msg and "FY2025" in msg for msg in line["warnings"]
    )


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        ({"NoncontrollingInterests": 50, "AdditionalEquityInstruments": 0}, 3050),
        ({"NoncontrollingInterests": 0, "AdditionalEquityInstruments": 220}, 2880),
        ({"OrdinaryShareholders": 2800}, 2800),
        ({"NoncontrollingInterests": 50, "AdditionalEquityInstruments": 220}, 2830),
    ],
)
def test_explicit_zero_or_direct_ordinary_equity_allows_the_new_period(lines, expected):
    v = _statements(**lines)["valuation_inputs"]
    assert (v["bs_period"], v["book_value"]) == ("2026-Q3", expected)


def test_a_wider_workbook_cannot_displace_a_complete_annual_breakdown():
    from filings_library.financials import restore_annual_equity_breakdown

    filed = _sheet(
        "FY2025",
        "2025-12-31",
        Equity=3000,
        NoncontrollingInterests=50,
        AdditionalEquityInstruments=220,
        Goodwill=30,
    )
    workbook = _sheet("FY2025", "2025-12-31", Equity=3000, NoncontrollingInterests=50)
    assert restore_annual_equity_breakdown(workbook, filed) == filed
    # No splicing old deductions into a different balance sheet.
    assert (
        restore_annual_equity_breakdown(
            workbook, _sheet("FY2025", "2025-12-30", Equity=3000, AdditionalEquityInstruments=220)
        )
        == workbook
    )
    redeemed = _sheet(
        "FY2025",
        "2025-12-31",
        Equity=3000,
        NoncontrollingInterests=50,
        AdditionalEquityInstruments=0,
    )
    assert restore_annual_equity_breakdown(redeemed, filed) == redeemed


def test_parent_subtotal_is_not_itself_a_minority_interest():
    v = _statements(
        **{
            "Total equity excluding non-controlling interests": 3050,
            "Non-controlling interests": 50,
            "Other equity instruments": 220,
            "Goodwill and intangible assets": 42,
        }
    )["valuation_inputs"]
    assert (v["bs_period"], v["nci"], v["book_value"], v["tangible_book_value"]) == (
        "2026-Q3",
        50,
        2830,
        2788,
    )


def test_common_equity_already_excludes_minorities_and_at1():
    v = _statements(**{"Minorities": 50, "AT1": 220, "Equity (common)": 2830})["valuation_inputs"]
    assert (v["bs_period"], v["nci"], v["at1_equity"], v["book_value"]) == (
        "2026-Q3",
        50,
        220,
        2830,
    )


def test_group_equity_excludes_minorities_and_names_older_intangibles():
    annual = _sheet("FY2025", "2025-12-31", Equity=3000, NoncontrollingInterests=50, Goodwill=30)
    interim = _sheet("2026-Q3", "2026-09-30", **{"Group net equity": 3010, "Minorities": 55})
    result = build_financial_statements([], template="bank", bank_bs_bridge=annual | interim)
    inputs = result["valuation_inputs"]
    assert (inputs["bs_period"], inputs["book_value"], inputs["tangible_book_value"]) == (
        "2026-Q3",
        3010,
        2980,
    )
    assert inputs["intangibles_carried_from"] == "2025-12-31"
    assert inputs["at1_equity"] is None
    line = bank_line(result)
    assert line and any("2025-12-31" in warning for warning in line["warnings"])
