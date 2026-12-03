"""Regression tests for quarterly time-series coherence, Q4 BS backfill, and max_periods."""

from __future__ import annotations

from filings_library.financials import build_financial_statements
from filings_library.statement_stitcher import stitch_as_reported_statement


def _esef_annual_bs_tree(
    *, period_end: str = "2025-12-31", filing_date: str = "2026-03-10"
) -> dict:
    return {
        "schema_version": 1,
        "source_method": "esef_xbrl",
        "document_id": "esef-annual-2025",
        "source_key": "synth-bank",
        "form_type": "ESEF",
        "form_family": "annual_report",
        "filing_date": filing_date,
        "period_end": period_end,
        "statements": {
            "bs": {
                "title": "Consolidated Balance Sheet",
                "unit": "EUR",
                "rows": [
                    {
                        "concept": "ifrs-full:CashAndBalancesWithCentralBanks",
                        "label": "Cash And Bank Balances At Central Banks",
                        "depth": 1,
                        "is_abstract": False,
                        "is_total": False,
                        "parent_concept": "ifrs-full:AssetsAbstract",
                        "values": [
                            {
                                "end": "2025-12-31",
                                "duration": "instant",
                                "val": 14_093e6,
                                "unit": "EUR",
                            },
                            {
                                "end": "2024-12-31",
                                "duration": "instant",
                                "val": 17_604e6,
                                "unit": "EUR",
                            },
                        ],
                    },
                    {
                        "concept": "ifrs-full:Assets",
                        "label": "Total Assets",
                        "depth": 1,
                        "is_abstract": False,
                        "is_total": True,
                        "parent_concept": "ifrs-full:AssetsAbstract",
                        "values": [
                            {
                                "end": "2025-12-31",
                                "duration": "instant",
                                "val": 72_297e6,
                                "unit": "EUR",
                            },
                            {
                                "end": "2024-12-31",
                                "duration": "instant",
                                "val": 71_341e6,
                                "unit": "EUR",
                            },
                        ],
                    },
                ],
                "calculations": [],
            }
        },
    }


def _databook_quarterly_bs_tree(
    *, period_end: str = "2026-09-30", filing_date: str = "2026-10-19"
) -> dict:
    periods = [
        ("2024-03-31", 11_312e6, 54_239e6),
        ("2024-06-30", 11_831e6, 53_633e6),
        ("2024-09-30", 15_161e6, 55_726e6),
        ("2024-12-31", 17_604e6, 71_341e6),
        ("2025-03-31", 15_330e6, 73_053e6),
        ("2025-06-30", 14_991e6, 72_760e6),
        ("2025-09-30", 13_503e6, 71_522e6),
        ("2025-12-31", 14_093e6, 72_297e6),
        ("2026-03-31", 13_569e6, 71_675e6),
        ("2026-06-30", 14_513e6, 72_218e6),
        ("2026-09-30", 13_178e6, 70_972e6),
    ]
    return {
        "schema_version": 1,
        "source_method": "databook_xlsx",
        "document_id": "databook-q3-2026",
        "source_key": "synth-bank",
        "form_type": "Databook",
        "form_family": "databook",
        "filing_date": filing_date,
        "period_end": period_end,
        "statements": {
            "bs": {
                "title": "Consolidated Balance Sheet (Databook)",
                "unit": "EUR",
                "rows": [
                    {
                        "concept": "databook:bs:assets:cash_reserves",
                        "label": "Cash reserves",
                        "depth": 1,
                        "is_abstract": False,
                        "is_total": False,
                        "parent_concept": "databook:bs:assets:header",
                        "values": [
                            {"end": pe, "duration": "instant", "val": cash, "unit": "EUR"}
                            for pe, cash, _ in periods
                        ],
                    },
                    {
                        "concept": "databook:bs:assets:total_assets",
                        "label": "Total assets",
                        "depth": 1,
                        "is_abstract": False,
                        "is_total": True,
                        "parent_concept": "databook:bs:assets:header",
                        "values": [
                            {"end": pe, "duration": "instant", "val": assets, "unit": "EUR"}
                            for pe, _, assets in periods
                        ],
                    },
                ],
                "calculations": [],
            }
        },
    }


def test_stitcher_quarterly_taxonomy_coherence_prevents_checkerboard() -> None:
    """ESEF annual reports must not steal Q4 from a databook quarterly BS and split rows."""
    esef = _esef_annual_bs_tree(period_end="2025-12-31", filing_date="2026-03-10")
    db = _databook_quarterly_bs_tree(period_end="2026-09-30", filing_date="2026-10-19")

    q_res = stitch_as_reported_statement(
        [esef, db], statement="bs", periodicity="quarterly", max_periods=16
    )
    assert len(q_res["periods"]) == 11
    assert "2025-Q4" in q_res["periods"]
    assert "2026-Q3" in q_res["periods"]
    # Coherent single taxonomy: exactly the 2 databook rows, no duplicated IFRS Q4-only rows
    labels = [r["label"] for r in q_res["rows"]]
    assert labels == ["Cash reserves", "Total assets"]
    cash_row = q_res["rows"][0]
    assert set(cash_row["values"].keys()) == set(q_res["periods"])
    assert cash_row["values"]["2025-Q4"]["val"] == 14_093e6

    # Even in March when ESEF period_end >= databook period_end, quarterly still anchors on databook
    db_q4 = _databook_quarterly_bs_tree(period_end="2025-12-31", filing_date="2026-02-15")
    q_march = stitch_as_reported_statement(
        [esef, db_q4], statement="bs", periodicity="quarterly", max_periods=16
    )
    assert [r["label"] for r in q_march["rows"]] == ["Cash reserves", "Total assets"]

    # Historical ESEF annuals outside the databook window must NOT append trailing Q4-only
    # columns or orphaned IFRS rows in quarterly mode.
    esef_old = _esef_annual_bs_tree(period_end="2022-12-31", filing_date="2023-03-14")
    esef_old["document_id"] = "esef-annual-2022"
    for r in esef_old["statements"]["bs"]["rows"]:
        r["values"] = [
            {"end": "2022-12-31", "duration": "instant", "val": 520e6, "unit": "EUR"},
            {"end": "2021-12-31", "duration": "instant", "val": 1_894e6, "unit": "EUR"},
        ]
    q_with_old = stitch_as_reported_statement(
        [esef, esef_old, db], statement="bs", periodicity="quarterly", max_periods=20
    )
    assert "2022-Q4" not in q_with_old["periods"]
    assert "2021-Q4" not in q_with_old["periods"]
    assert len(q_with_old["periods"]) == 11
    assert [r["label"] for r in q_with_old["rows"]] == ["Cash reserves", "Total assets"]

    # Annual mode still anchors on statutory ESEF XBRL
    ann_res = stitch_as_reported_statement(
        [esef, db], statement="bs", periodicity="annual", max_periods=8
    )
    assert ann_res["periods"] == ["FY2025", "FY2024"]
    assert [r["label"] for r in ann_res["rows"]] == [
        "Cash And Bank Balances At Central Banks",
        "Total Assets",
    ]


def test_stitcher_quarterly_suppresses_annual_only_bs() -> None:
    """Annual-only issuers must not show fake Q4 columns in Quarterly Balance Sheet."""
    esef = _esef_annual_bs_tree()
    q_res = stitch_as_reported_statement(
        [esef], statement="bs", periodicity="quarterly", max_periods=16
    )
    assert q_res["periods"] == []
    assert q_res["rows"] == []


def test_financials_quarterly_backfills_bs_q4_from_fy() -> None:
    """Standardized quarterly BS backfills Q4 from FY instant when quarterly series exists."""
    obs = [
        # P&L quarterly for 2025 Q1..Q4
        {
            "statement": "pnl",
            "metric_key": "net_interest_income",
            "fiscal_year": 2025,
            "fiscal_period": fp,
            "duration": "3M",
            "period_end": pe,
            "value": val,
            "unit": "EUR",
            "tier": 2,
            "verification_status": "verified",
            "basis": "reported",
            "filed_date": "2026-02-15",
        }
        for fp, pe, val in [
            ("Q1", "2025-03-31", 445e6),
            ("Q2", "2025-06-30", 458e6),
            ("Q3", "2025-09-30", 460e6),
            ("Q4", "2025-12-31", 473e6),
        ]
    ] + [
        # BS instants: Q1..Q3 + Dec parsed as FY
        {
            "statement": "bs",
            "metric_key": "total_assets",
            "fiscal_year": 2025,
            "fiscal_period": fp,
            "duration": "instant",
            "period_end": pe,
            "value": val,
            "unit": "EUR",
            "tier": 2,
            "verification_status": "verified",
            "basis": "reported",
            "filed_date": "2026-02-15",
        }
        for fp, pe, val in [
            ("Q1", "2025-03-31", 73_053e6),
            ("Q2", "2025-06-30", 72_760e6),
            ("Q3", "2025-09-30", 71_522e6),
            ("FY", "2025-12-31", 72_297e6),
        ]
    ]

    res = build_financial_statements(obs, periodicity="quarterly", template="bank", max_periods=16)
    assert res["periods"] == ["2025-Q4", "2025-Q3", "2025-Q2", "2025-Q1"]
    bs_rows = {r["key"]: r for r in res["rows"] if r.get("section") == "bs"}
    assert "total_assets" in bs_rows
    assert bs_rows["total_assets"]["values"]["2025-Q4"]["val"] == 72_297e6

    # Annual-only issuer must NOT get synthetic Q4
    annual_only = [o for o in obs if o["fiscal_period"] == "FY"]
    res_empty = build_financial_statements(
        annual_only, periodicity="quarterly", template="bank", max_periods=16
    )
    assert res_empty["periods"] == []
