"""Tests for canonical fiscal-period normalization and expected-vs-actual reconciliation."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from filings_library.cas import ContentAddressedStore
from filings_library.models import CompanyTarget, DocumentRecord, FormFamily, SourceAdapter
from filings_library.periods import (
    expected_periods,
    normalize_fiscal_period,
    reconcile_issuer_periods,
)
from filings_library.service import FilingsService
from filings_library.store import FilingsStore


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        (
            {"period_end": "2025-12-31", "form_family": "annual_report", "fy_end_month": 12},
            "2025FY",
        ),
        (
            {"period_end": "2026-09-30", "form_family": "quarterly_report", "fy_end_month": 12},
            "2026Q3",
        ),
        (
            {
                "period_end": "2026-10-31",
                "form_family": "quarterly_report",
                "fy_end_month": 1,
                "period_scheme": "fiscal-q",
            },
            "2027Q3",
        ),
        # 52/53-week fiscal calendar ending Jan 3, 2026 snaps back to Dec 2025 -> 2025FY
        (
            {
                "period_end": "2026-01-03",
                "form_family": "annual_report",
                "fy_end_month": 12,
                "period_scheme": "calendar-q",
            },
            "2025FY",
        ),
        # 52/53-week Q1 ending Apr 2, 2026 snaps back to Mar 2026 -> 2026Q1
        (
            {
                "period_end": "2026-04-02",
                "form_family": "quarterly_report",
                "fy_end_month": 12,
                "period_scheme": "calendar-q",
            },
            "2026Q1",
        ),
        ({"period_end": "3Q26", "form_family": "presentation"}, "2026Q3"),
        ({"period_end": "H1 2026", "form_family": "results_release"}, "2026H1"),
        # FY-prefixed quarterly/half-year strings (including hyphenated) must not collapse to FY
        (
            {"period_end": None, "title": "FY2025 Q3 Results", "form_family": "results_release"},
            "2025Q3",
        ),
        (
            {"period_end": None, "title": "FY2025-Q3 Results", "form_family": "results_release"},
            "2025Q3",
        ),
        (
            {
                "period_end": None,
                "title": "FY26 Q1 Earnings Release",
                "form_family": "results_release",
            },
            "2026Q1",
        ),
        (
            {
                "period_end": None,
                "title": "FY26-Q1 Earnings Release",
                "form_family": "results_release",
            },
            "2026Q1",
        ),
        (
            {
                "period_end": None,
                "title": "FY2026 H1 Interim Report",
                "form_family": "interim_report",
            },
            "2026H1",
        ),
        # 10-Q / 10-K / 20-F / calendar day numbers must not be parsed as 2-digit fiscal years
        ({"period_end": None, "title": "Q1 10-Q Filing", "form_family": "quarterly_report"}, None),
        ({"period_end": None, "title": "FY 10-K Filing", "form_family": "annual_report"}, None),
        ({"period_end": None, "title": "Q1 20-F Filing", "form_family": "annual_report"}, None),
        (
            {
                "period_end": None,
                "title": "Q1 05 May 2026 Results",
                "form_family": "results_release",
            },
            None,
        ),
        # Annual report mentioning Q4 in title still resolves to FY
        (
            {
                "period_end": None,
                "title": "Q4 and Full Year 2025 Annual Report",
                "form_family": "annual_report",
            },
            "2025FY",
        ),
        (
            {
                "period_end": None,
                "title": "NVIDIA 2027FQ3 results (8-K exhibit)",
                "form_family": "results_release",
            },
            "2027Q3",
        ),
        (
            {
                "period_end": None,
                "title": "Half-year report for the six months ended 30 June 2026",
                "form_family": "interim_report",
            },
            "2026H1",
        ),
        (
            {
                "period_end": None,
                "title": "Commerzbank Interim Financial Information 9M 2026",
                "form_family": "results_release",
            },
            "2026Q3",
        ),
        (
            {
                "period_end": None,
                "title": "Annual Report 2025",
                "form_family": "annual_report",
            },
            "2025FY",
        ),
        (
            {
                "period_end": "Investor Day 2021",
                "title": "Investor Day Presentation",
                "form_family": "presentation",
            },
            None,
        ),
    ],
)
def test_normalize_fiscal_period_across_heterogeneous_formats(
    kwargs: dict[str, object], expected: str | None
) -> None:
    assert normalize_fiscal_period(**kwargs) == expected  # type: ignore[arg-type]


def test_expected_periods_and_reconciliation_calendar_q_and_half_year() -> None:
    today = date(2026, 11, 29)
    cal_q = expected_periods(
        fy_end_month=12,
        period_scheme="calendar-q",
        today=today,
        completed_fiscal_years=1,
    )
    keys = [p.fiscal_period for p in cal_q]
    assert "2025FY" in keys
    assert "2026Q1" in keys
    assert "2026Q2" in keys
    assert "2026Q3" in keys

    # Half-year issuer with June FY end (like ASX)
    hy = expected_periods(
        fy_end_month=6,
        period_scheme="half-year",
        today=today,
        completed_fiscal_years=1,
    )
    hy_keys = [p.fiscal_period for p in hy]
    assert "2026FY" in hy_keys
    assert "2026H1" in hy_keys
    assert not any("Q1" in k or "Q3" in k for k in hy_keys)

    # Reconcile issuer missing 2025FY annual_report but having 2026Q1-Q3
    docs = [
        {
            "form_family": "results_release",
            "filing_date": "2026-05-05",
            "period_end": "Q1 2026",
            "title": "Q1 2026",
        },
        {
            "form_family": "results_release",
            "filing_date": "2026-08-05",
            "period_end": "H1 2026",
            "title": "H1 2026",
        },
        {
            "form_family": "results_release",
            "filing_date": "2026-11-05",
            "period_end": "9M 2026",
            "title": "9M 2026",
        },
    ]
    rec = reconcile_issuer_periods(
        docs, fy_end_month=12, period_scheme="calendar-q", today=today, completed_fiscal_years=1
    )
    overdue_keys = {(g["fiscal_period"], g["slot"]) for g in rec["overdue_missing"]}
    assert ("2025FY", "annual_report") in overdue_keys
    assert ("2026Q1", "periodic_results") not in overdue_keys
    assert ("2026Q2", "periodic_results") not in overdue_keys

    # Active not_published verdict (future next_retry_at) clears overdue_missing
    rec_with_verdict = reconcile_issuer_periods(
        docs,
        fy_end_month=12,
        period_scheme="calendar-q",
        today=today,
        completed_fiscal_years=1,
        verdicts={
            ("2025FY", "annual_report"): {
                "status": "not_published",
                "next_retry_at": "2027-02-01T00:00:00+00:00",
            }
        },
    )
    assert ("2025FY", "annual_report") not in {
        (g["fiscal_period"], g["slot"]) for g in rec_with_verdict["overdue_missing"]
    }

    # Expired not_published verdict (past next_retry_at) resurfaces as overdue_missing
    rec_expired = reconcile_issuer_periods(
        docs,
        fy_end_month=12,
        period_scheme="calendar-q",
        today=today,
        completed_fiscal_years=1,
        verdicts={
            ("2025FY", "annual_report"): {
                "status": "not_published",
                "next_retry_at": "2026-10-01T00:00:00+00:00",
            }
        },
    )
    assert ("2025FY", "annual_report") in {
        (g["fiscal_period"], g["slot"]) for g in rec_expired["overdue_missing"]
    }


@pytest.mark.asyncio
async def test_service_status_exposes_period_coverage_and_persists_company_fy_metadata(
    tmp_path: Path,
) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    store.upsert_company(
        CompanyTarget(
            source_key="alpha",
            ticker="ALP",
            name="Alpha Corp",
            fy_end_month=6,
            period_scheme="half-year",
        )
    )
    loaded = store.get_company("alpha")
    assert loaded is not None
    assert loaded.fy_end_month == 6
    assert loaded.period_scheme == "half-year"

    store.upsert_document(
        DocumentRecord(
            document_id="doc-ar-2026",
            source_key="alpha",
            adapter=SourceAdapter.SEC_EDGAR,
            external_id="0001",
            form_type="10-K",
            form_family=FormFamily.ANNUAL_REPORT,
            title="Annual Report 2026",
            filing_date="2026-08-20",
            period_end="2026-06-30",
            source_url="https://example.invalid/ar2026.htm",
            source_sha256="a" * 64,
            source_mime="text/html",
            source_bytes=100,
        )
    )
    row = store.conn.execute(
        "SELECT fiscal_period FROM documents WHERE document_id = 'doc-ar-2026'"
    ).fetchone()
    assert row is not None and row["fiscal_period"] == "2026FY"

    # Re-upserting with undated filing_date must preserve repaired metadata
    store.update_document_metadata("doc-ar-2026", fiscal_period="2026FY", filing_date="2026-08-21")
    store.upsert_document(
        DocumentRecord(
            document_id="doc-ar-2026",
            source_key="alpha",
            adapter=SourceAdapter.SEC_EDGAR,
            external_id="0001",
            form_type="10-K",
            form_family=FormFamily.ANNUAL_REPORT,
            title="Annual Report 2026",
            filing_date="undated",
            period_end=None,
            source_url="https://example.invalid/ar2026.htm",
            source_sha256="a" * 64,
            source_mime="text/html",
            source_bytes=100,
        )
    )
    row2 = store.conn.execute(
        "SELECT fiscal_period, filing_date FROM documents WHERE document_id = 'doc-ar-2026'"
    ).fetchone()
    assert row2 is not None
    assert row2["fiscal_period"] == "2026FY"
    assert row2["filing_date"] == "2026-08-21"

    class _Scope:
        async def allowed_source_keys(self, person: str) -> set[str]:
            return {"alpha"}

    svc = FilingsService(store, ContentAddressedStore(tmp_path), _Scope())
    st = await svc.status("p1")
    assert "total_overdue_periods" in st["coverage_summary"]
    assert "companies_with_overdue_periods" in st["coverage_summary"]
    comp = st["companies"][0]
    assert "period_coverage" in comp
    period_keys = [p["fiscal_period"] for p in comp["period_coverage"]["periods"]]
    assert "2026FY" in period_keys
    assert "2026H1" in period_keys
    assert not any("Q1" in k or "Q3" in k for k in period_keys)
    assert comp["period_coverage"]["complete_count"] >= 1
    store.close()


def test_upsert_company_recomputes_fiscal_period_when_fiscal_calendar_changes(
    tmp_path: Path,
) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    # Simulate pre-upgrade company with default fy_end_month=12, calendar-q
    store.upsert_company(
        CompanyTarget(
            source_key="nvda",
            ticker="NVDA",
            name="Example Chip Corp",
            fy_end_month=12,
            period_scheme="calendar-q",
        )
    )
    store.upsert_document(
        DocumentRecord(
            document_id="doc-nvda-q3",
            source_key="nvda",
            adapter=SourceAdapter.SEC_EDGAR,
            external_id="0002",
            form_type="10-Q",
            form_family=FormFamily.QUARTERLY_REPORT,
            title="Form 10-Q",
            filing_date="2026-11-20",
            period_end="2026-10-25",
            source_url="https://example.invalid/nvda-q3.htm",
            source_sha256="b" * 64,
            source_mime="text/html",
            source_bytes=100,
        )
    )
    before = store.conn.execute(
        "SELECT fiscal_period FROM documents WHERE document_id = 'doc-nvda-q3'"
    ).fetchone()
    assert before is not None and before["fiscal_period"] == "2026Q4"

    # Syncing true Jan FY-end fiscal-q config must recompute stored fiscal_period -> 2027Q3
    store.upsert_company(
        CompanyTarget(
            source_key="nvda",
            ticker="NVDA",
            name="Example Chip Corp",
            fy_end_month=1,
            period_scheme="fiscal-q",
        )
    )
    after = store.conn.execute(
        "SELECT fiscal_period FROM documents WHERE document_id = 'doc-nvda-q3'"
    ).fetchone()
    assert after is not None and after["fiscal_period"] == "2027Q3"
    store.close()
