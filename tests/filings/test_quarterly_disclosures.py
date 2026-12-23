"""Exercise the quarterly reconciliation and the valuation boundary."""

from io import BytesIO

import openpyxl
import pytest

from filings_library.databook_extract import (
    extract_databook_observations,
    infer_default_databook_mapping,
)
from filings_library.financials import build_financial_statements, compute_bank_valuation

ANNUAL = dict(
    period_end="2024-12-31",
    currency="EUR",
    total_equity=520e6,
    nci=20e6,
    at1_equity=40e6,
    book_value=460e6,
    intangibles=10e6,
    tangible_book_value=450e6,
)
CURRENT = dict(
    period_end="2025-09-30",
    currency="EUR",
    total_equity=550e6,
    nci=20e6,
    at1_equity=None,
    book_value=530e6,
    intangibles=12e6,
    tangible_book_value=518e6,
)


def _evidence():
    meta = dict(kind="statutory", locator="page:3", scale=1000)
    return [
        dict(ANNUAL, **meta),
        dict(CURRENT, **meta, at1_equity=42e6, book_value=488e6, tangible_book_value=476e6),
    ]


def test_match_same_statement_and_prior_year():
    from filings_library.bank_disclosures import reconcile_equity

    result = reconcile_equity(_evidence(), ANNUAL, CURRENT)
    assert result["book_value"] == 488e6 and result["tangible_book_value"] == 476e6


@pytest.mark.parametrize(
    "idx,changes",
    [
        (1, dict(currency="USD")),
        (1, dict(period_end="2025-06-30")),
        (1, dict(intangibles=None)),
        (1, dict(total_equity=575e6)),
        (0, dict(tangible_book_value=449e6)),
        (0, dict(period_end="2023-12-31")),
    ],
)
def test_wrong_comparative_or_current_component_rejected(idx, changes):
    from filings_library.bank_disclosures import reconcile_equity

    rows = _evidence()
    rows[idx].update(changes)
    assert reconcile_equity(rows, ANNUAL, CURRENT) is None


def test_matching_panel_changes_only_principal():
    from filings_library.bank_disclosures import reconcile_equity

    rows = _evidence()
    for row in rows:
        row.update(kind="panel", scale=1e6, nci=None, total_equity=row["total_equity"] - row["nci"])
    result = reconcile_equity(
        rows, ANNUAL, dict(CURRENT, total_equity=550.2e6, book_value=530.2e6, intangibles=12.25e6)
    )
    assert result["tangible_book_value"] == 475.95e6
    assert result["total_equity"] == 550.2e6


def test_only_dated_ordinary_earnings_qualify_for_cost_of_equity():
    inputs = dict(
        CURRENT,
        template="bank",
        bs_period_end=CURRENT["period_end"],
        net_income_period_end="2024-12-31",
        net_income=30e6,
        avg_rotbv_pct=7,
    )

    def valuation():
        return compute_bank_valuation(inputs, market_cap=700e6, market_currency="EUR")

    assert valuation()["p_to_tbv"] > 0
    assert valuation()["implied_coe_pct"] is None
    inputs.update(ordinary_income_period_end="2026-09-30", ordinary_net_income=21e6)
    assert valuation()["implied_coe_pct"] == 3
    assert valuation()["rotbv_pct"] is None


def test_both_regulatory_bases_survive_the_workbook_and_storage(tmp_path):
    from filings_library.store import FilingsStore
    from filings_library.models import CompanyTarget

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Financial Highlights"
    ws.append(["million EUR", "3Q25", "2Q25", "1Q25"])
    ws.append(["Common equity tier I fully implemented ratio", 0.144, 0.141, 0.14])
    ws.append(["Common equity tier I phased-in ratio", 0.147, 0.142, 0.14])
    ws.append(["Common equity tier I pro forma ratio", 0.19, 0.19, 0.19])
    output = BytesIO()
    wb.save(output)
    buf = output.getvalue()
    _, mp = infer_default_databook_mapping(buf)
    obs = extract_databook_observations(
        buf, source_key="test", mapping=mp, document_period="2025-Q3", filed_date="2025-10-30"
    )
    store = FilingsStore(tmp_path / "test.db")
    try:
        store.upsert_company(CompanyTarget(source_key="test", name="Test", ticker="TEST"))
        for _ in range(2):
            store.upsert_financial_observations(obs)
        stored = store.list_financial_observations("test")
        assert sorted((o["basis"], o["value"]) for o in stored if o["fiscal_period"] == "Q3") == [
            ("fully_implemented", 0.144),
            ("phased_in", 0.147),
        ]
        v = build_financial_statements(stored, template="bank", bank_bs_bridge={"FY2024": ANNUAL})[
            "valuation_inputs"
        ]
        assert v["cet1_ratio_pct"] == 14.7
        assert v["cet1_ratios_by_basis"] == {"phased_in": 14.7, "fully_implemented": 14.4}
    finally:
        store.close()


PANEL = "CET1 ratio. MDA buffer 3Q25 of 390bps (including a gap of 10bps vs. 2.1% AT1 bucket requirement) computed vs. MDA requirement at 10.00% as of 3Q25"
TABLE = """Test Group Q3 2025 results
Type CET1 Total Tier 1 Total capital
MDA threshold (1) 10.0% n/a n/a
Overall capital requirement 10.0% 12.0% 14.0%
Capital ratios at 30 September 2025 14.0% 17.0% 19.0%
Headroom (2) 4.0% 5.0% 5.0%"""
DISTANCE = "400bp distance to MDA based on a lower Q3 2025 CET1 ratio of 14.00% and a higher MDA. MDA requirement rose from 9.10% in Q2 to 10.00% in Q3,"


def _capital(text, basis="reported", end="2025-09-30"):
    from filings_library.bank_capital import attach_disclosures

    obs = [
        dict(
            source_key="test",
            statement="capital",
            metric_key=key,
            fiscal_year=2025,
            fiscal_period="Q3",
            period_end=end,
            duration="instant",
            basis=basis,
            currency="ratio",
            value=val,
            verification_status="verified",
            source_method="databook_xlsx",
        )
        for key, val in [("cet1_ratio", 0.14), ("cet1_mda_requirement", 0.1)]
    ]
    attach_disclosures(obs, [("doc", "page:1", text, "2025-09-30")])
    return build_financial_statements(obs, template="bank", bank_bs_bridge={"FY2024": ANNUAL})


@pytest.mark.parametrize("text,bps", [(PANEL, 390), (TABLE, 400), (DISTANCE, 400)])
def test_reported_mda_headroom_includes_capital_shortfall(text, bps):
    out = _capital(text)
    v = out["valuation_inputs"]
    assert v["cet1_mda_headroom_bps"] == bps
    assert v["cet1_mda_evidence"]["locator"] == "page:1"
    assert v["cet1_mda_headroom_verification_status"] == "unverified"
    assert (
        next(r for r in out["ratios"] if r["key"] == "cet1_mda_headroom_bps")["values"]["2025-Q3"][
            "val"
        ]
        == bps
    )


@pytest.mark.parametrize(
    "text",
    [
        TABLE.replace("CET1 Total", "Total CET1"),
        TABLE.replace("September", "June"),
        "Subsidiary bank only " + PANEL,
        PANEL.replace("3Q25", "3Q24"),
        "Target distance to MDA of 220bps",
        "Minimum CET1 floor of 200bps",
        "Prudential conglomerate CET1 ratio 12.1%",
        "Effective January 2026 requirement 9.57%",
    ],
)
def test_wrong_date_scope_or_header_is_not_issuer_headroom(text):
    assert not _capital(text)["valuation_inputs"].get("cet1_mda_evidence")


def test_no_basis_substitution():
    assert not _capital(PANEL, basis="fully_implemented")["valuation_inputs"].get(
        "cet1_mda_evidence"
    )


def test_latest_compatible_capital_pair_is_not_hidden_by_different_basis():
    rows = [
        dict(
            source_key="test",
            statement="capital",
            metric_key=key,
            fiscal_year=2025,
            fiscal_period="Q3",
            period_end="2025-09-30",
            duration="instant",
            basis=basis,
            currency=ccy,
            value=val,
            verification_status="unverified",
            source_method="databook_xlsx",
        )
        for key, basis, ccy, val in [
            ("cet1_ratio", "phased_in", "ratio", 0.141),
            ("cet1_ratio", "reported", "ratio", 0.14),
            ("rwa", "reported", "EUR", 200e6),
        ]
    ]
    v = build_financial_statements(rows, template="bank", bank_bs_bridge={"FY2024": ANNUAL})[
        "valuation_inputs"
    ]
    assert v["latest_cet1_capital"] == 28e6
    assert v["latest_cet1_period"] == "2025-Q3"


def test_explicit_group_basis_joins_only_the_dated_disclosure():
    from filings_library.bank_capital import attach_disclosures

    text = """The regulatory Common Equity Tier 1 capital (CET1) ratio on a transitional basis stood at 16.1% as at 30 September 2025.
As at 30 September 2025, the Group's minimum phased in CET1 capital ratio requirement is set at 10.25%."""
    rows = [
        dict(
            source_key="test",
            document_id=doc,
            statement="capital",
            metric_key=key,
            period_end="2025-09-30",
            basis="reported",
            currency="ratio",
            value=v,
        )
        for doc, key, v in [
            ("a", "cet1_ratio", 0.161),
            ("a", "cet1_mda_requirement", 0.1025),
            ("b", "cet1_ratio", 0.161),
            ("a", "cet1_ratio", 0.163),
        ]
    ]
    attach_disclosures(rows, [("a", "page:1", text, "2025-09-30")])
    assert [o["basis"] for o in rows] == ["phased_in", "phased_in", "reported", "reported"]


def test_inconsistent_at1_adjustment_prevents_naive_mda_subtraction():
    assert (
        _capital(PANEL.replace("390bps", "340bps"))["valuation_inputs"]["cet1_mda_headroom_bps"]
        is None
    )
    assert _capital(PANEL + " " + TABLE)["valuation_inputs"]["cet1_mda_headroom_bps"] is None


def test_verified_ratio_wins_for_each_basis_across_fy_and_q4():
    from filings_library.financials import select_winning_observations, _select_best_by_slot

    rows = [
        dict(
            source_key="test",
            statement="capital",
            metric_key="cet1_ratio",
            fiscal_year=2025,
            fiscal_period=period,
            period_end="2025-12-31",
            duration="instant",
            basis=basis,
            currency="ratio",
            value=value - offset,
            verification_status=status,
            tier=tier,
            source_method="databook_xlsx",
        )
        for period, status, tier, offset in [
            ("FY", "verified", 1, 0),
            ("Q4", "unverified", 2, 0.005),
        ]
        for basis, value in [("fully_implemented", 0.144), ("phased_in", 0.147)]
    ]
    for observations in (rows, rows[::-1]):
        v = build_financial_statements(
            observations, template="bank", bank_bs_bridge={"FY2024": ANNUAL}
        )["valuation_inputs"]
        assert v["cet1_ratio_pct"] == 14.7
        assert v["cet1_ratios_by_basis"] == {"phased_in": 14.7, "fully_implemented": 14.4}
        chosen = _select_best_by_slot(select_winning_observations(observations))
        assert chosen[("capital", "cet1_ratio", 2025, "FY", "instant")]["basis"] == "phased_in"


def test_explicit_zero_on_reconciled_quarter_stays_zero():
    new = dict(
        CURRENT,
        at1_equity=42e6,
        book_value=488e6,
        intangibles=0,
        tangible_book_value=488e6,
        equity_evidence={"kind": "interim"},
    )
    v = build_financial_statements(
        [], template="bank", bank_bs_bridge={"FY2024": ANNUAL, "2025-Q3": new}
    )["valuation_inputs"]
    assert v["intangibles"] == 0 and v["tangible_book_value"] == 488e6
    assert v["intangibles_carried_from"] is None


def test_two_agreeing_patterns_can_confirm_one_balance():
    from filings_library.bank_disclosures import reconcile_equity

    rows = _evidence() + [dict(row, kind="owners") for row in _evidence()]
    assert reconcile_equity(rows, ANNUAL, CURRENT)["tangible_book_value"] == 476e6
    rows[-1].update(intangibles=11e6, tangible_book_value=477e6)
    assert reconcile_equity(rows, ANNUAL, CURRENT) is None
