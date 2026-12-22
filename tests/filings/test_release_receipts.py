"""A workbook figure gets the line of its own quarter's release that shows it first."""

from __future__ import annotations

from typing import Any

import pytest

from filings_library.databook_quality import qualify_observations
from filings_library.periods import normalize_fiscal_period
from filings_library.release_receipts import (
    printed_next_to_label,
    read_receipts,
    sync_release_receipts_for_company,
    workbook_receipts,
)

QUARTERS = [f"{y}Q{q}" for y in (2025, 2026) for q in (1, 2, 3, 4)][:7]
METRICS = {"net_interest_income": 1001, "net_income": 503, "total_assets": 80017}
LABELS = {
    "net_interest_income": "Net interest income",
    "net_income": "Net profit",
    "total_assets": "Total assets",
}


def _value(metric: str, period: str) -> int:
    return METRICS[metric] + 37 * QUARTERS.index(period)


def _release(period: str) -> str:
    """The quarter, the one before and the one a year before, as releases print them."""
    index = QUARTERS.index(period)
    shown = [QUARTERS[i] for i in (index, index - 1, index - 4) if i >= 0]
    return "\n".join(
        f"| {label} | " + " | ".join(f"{_value(metric, p):,}" for p in shown) + " |"
        for metric, label in LABELS.items()
    )


RELEASES = {p: [{"document_id": f"release-{p}", "text": _release(p)}] for p in QUARTERS}


def _workbook(shift: int = 0) -> list[dict[str, Any]]:
    """A sheet whose columns are read `shift` quarters away from where they belong."""
    rows = []
    for metric in METRICS:
        for index, period in enumerate(QUARTERS):
            if not 0 <= index - shift < len(QUARTERS):
                continue
            rows.append(
                {
                    "source_key": "synth",
                    "statement": "bs" if metric == "total_assets" else "pnl",
                    "metric_key": metric,
                    "label": metric,
                    "fiscal_year": int(period[:4]),
                    "fiscal_period": period[4:],
                    "period_end": f"{period[:4]}-{int(period[5]) * 3:02d}-28",
                    "duration": "instant" if metric == "total_assets" else "3M",
                    "basis": "reported",
                    "value": _value(metric, QUARTERS[index - shift]) * 1e6,
                    "currency": "EUR",
                    "scale": 1,
                    "decimals": 0,
                    "document_id": "workbook",
                    "locator": "",
                    "tier": 2,
                    "source_method": "databook_xlsx",
                    "concept": f"databook:Group:{metric}",
                    "verification_status": "unverified",
                    "filed_date": "2026-11-05",
                }
            )
    return rows


def test_figures_new_in_their_own_quarter_get_their_line() -> None:
    receipts = workbook_receipts(_workbook(), RELEASES)
    assert len(receipts) == len(METRICS) * len(QUARTERS)
    receipt = receipts[("workbook", "databook:Group:net_income", "net_income", "2026Q3")]
    assert receipt["document_id"] == "release-2026Q3"
    assert receipt["quote"].startswith("| Net profit | 725")


@pytest.mark.parametrize("shift", [1, 2, 3, 4, -1, -2, -4])
def test_a_sheet_read_in_the_wrong_columns_gets_nothing(shift: int) -> None:
    assert not workbook_receipts(_workbook(shift), RELEASES)


@pytest.mark.parametrize(
    "missing", [["2026Q2", "2026Q1", "2025Q4"], ["2025Q1", "2025Q2", "2025Q3"]]
)
def test_without_the_older_releases_nothing_is_ruled_out(missing: list[str]) -> None:
    known = {p: d for p, d in RELEASES.items() if p not in missing and p >= "2025Q3"}
    assert not workbook_receipts(_workbook(), known)


@pytest.mark.parametrize(
    ("line", "metric", "value", "found"),
    [
        ("Net interest income 4,270 3,916", "net_interest_income", 4.27e9, True),
        ("Net interest income of €4.27 billion", "net_interest_income", 4.27e9, True),
        ("Net interest income 195,760", "net_interest_income", 195.76e6, True),
        ("Net interest income 4,280", "net_interest_income", 4.27e9, False),
        ("Net interest income 42", "net_interest_income", 42e6, False),  # Two digits are no proof.
        ("Cost income ratio 61.4%", "cost_to_income", 0.614, True),
        ("Interest expense 4,270", "net_interest_income", 4.27e9, False),
        ("4,270 Net interest income", "net_interest_income", 4.27e9, False),
        ("Provisions (209.8)", "loan_loss_provisions", -209.8e6, True),
        ("Net profit 247.5", "net_income", -247.5e6, False),
        ("Net profit (247.5)", "net_income", -247.5e6, True),
        ("Net loss of EUR -247.5; net profit -247.5", "net_income", 247.5e6, False),
        ("Net profit 247.5", "net_income", 247_500.0, False),
        ("Net profit 4,270", "net_income", 4.27e12, False),
        ("Net profit of €725 thousand", "net_income", 725e6, False),
        ("Net profit of €725 million in 2026", "net_income", 2026e6, False),
        ("Net profit up 125% to 725", "net_income", 125e6, False),
        ("Net profit and common equity of 4,461", "net_income", 4.461e9, False),
        ("Core revenues 599.1", "operating_income", 599.1e6, False),
        ("Adjusted net profit 599.1", "net_income", 599.1e6, False),
        ("Net interest income (NII) 599.1", "net_interest_income", 599.1e6, True),
    ],
)
def test_the_number_must_follow_its_label(
    line: str, metric: str, value: float, found: bool
) -> None:
    assert (printed_next_to_label(line, metric, value) is not None) is found


def test_the_quoted_line_shows_label_and_number() -> None:
    line = (
        "Liquidity "
        + "and funding remained strong. " * 20
        + "Our liquidity coverage ratio (LCR) of 175%."
    )
    quote = printed_next_to_label(line, "lcr", 1.75)
    assert quote is not None
    assert "coverage ratio" in quote and "175%" in quote and len(quote) < 200


def test_a_line_from_the_release_is_evidence_and_changes_no_status() -> None:
    (row,) = [
        r
        for r in _workbook()
        if (r["metric_key"], r["fiscal_period"], r["fiscal_year"]) == ("net_income", "Q3", 2026)
    ]
    receipt = {"document_id": "r", "quote": "Net profit 725", "value": row["value"]}
    receipts = {("workbook", row["concept"], "net_income", "2026Q3"): receipt}

    def judged(*others: dict[str, Any], **change: Any) -> dict[str, Any]:
        usable, _withheld = qualify_observations([row | change, *others], receipts=receipts)
        return next(o for o in usable if o["source_method"] == "databook_xlsx")

    assert judged()["verification_status"] == "unverified"
    assert judged()["release_match"] == {"document_id": "r", "quote": "Net profit 725"}
    assert "release_match" not in judged(value=row["value"] * 1.1)  # The workbook was corrected.
    assert "release_match" not in judged(duration="9M")
    filed = row | {"source_method": "sec_xbrl", "tier": 1}
    assert judged(filed)["verification_status"] == "verified"
    assert "release_match" not in judged(filed)


def test_the_newest_workbook_still_decides_the_value() -> None:
    from filings_library.financials import build_financial_statements

    rows = [r for r in _workbook() if r["metric_key"] == "net_income"]
    corrected = rows[-1] | {"document_id": "newer", "filed_date": "2026-12-01", "value": 721e6}
    receipts = {
        ("workbook", r["concept"], "net_income", f"{r['fiscal_year']}{r['fiscal_period']}"): {
            "document_id": "r",
            "quote": "q",
            "value": r["value"],
        }
        for r in rows
    }
    usable, _ = qualify_observations([*rows, corrected], receipts=receipts)
    built = build_financial_statements(usable, periodicity="quarterly")
    cells = next(r for r in built["rows"] if r["key"] == "net_income")["values"]
    assert cells["2026-Q3"]["val"] == 721e6
    assert "release_match" not in cells["2026-Q3"]
    assert cells["2026-Q2"]["release_match"]["quote"] == "q"


def test_receipts_are_rebuilt_only_when_something_changed(tmp_path) -> None:
    from filings_library.models import CompanyTarget
    from filings_library.store import FilingsStore

    store = FilingsStore(tmp_path / "f.sqlite3")
    store.upsert_company(CompanyTarget(source_key="synth", ticker="SYN", name="Synth"))
    store.upsert_financial_observations(_workbook())

    store.conn.execute(
        "INSERT INTO documents (document_id, source_key, adapter, external_id, form_type, "
        "form_family, title, filing_date, source_url, source_sha256, source_mime, source_bytes, "
        "created_at) VALUES ('workbook', 'synth', 'issuer_ir', 'w', 'databook', 'databook', "
        "'Data', 'undated', 'https://example.com', 'w', 'application/xlsx', 1, '')"
    )

    def add(period: str) -> None:
        store.conn.execute(
            "INSERT INTO documents (document_id, source_key, adapter, external_id, form_type, "
            "form_family, title, filing_date, period_end, fiscal_period, source_url, "
            "source_sha256, source_mime, source_bytes, created_at) VALUES (?, 'synth', "
            "'issuer_ir', ?, 'release', 'results_release', 'Results', 'undated', ?, ?, "
            "'https://example.com', ?, 'text/html', 1, '')",
            (period, period, period, period, period),
        )
        store.conn.execute(
            "INSERT INTO sections (document_id, ordinal, locator, title, markdown) "
            "VALUES (?, 0, 'section:document', '', ?)",
            (period, _release(period)),
        )
        store.conn.commit()

    for quarter in QUARTERS[:-1]:
        add(quarter)
    assert sync_release_receipts_for_company("synth", store) == 18
    assert sync_release_receipts_for_company("synth", store) == 0
    add(QUARTERS[-1])
    assert sync_release_receipts_for_company("synth", store) == 21
    assert len(read_receipts(store, "synth")) == 21
    # A release converted again is read again; a deleted one leaves no evidence behind.
    store.conn.execute(
        "UPDATE sections SET markdown = replace(markdown, '725', '721') WHERE document_id = '2026Q3'"
    )
    store.conn.commit()
    sync_release_receipts_for_company("synth", store)
    assert "725" not in " ".join(r["quote"] for r in read_receipts(store, "synth").values())
    assert len(read_receipts(store, "synth")) == 20
    store.conn.execute("UPDATE sections SET markdown = '' WHERE document_id = '2026Q3'")
    store.conn.commit()
    sync_release_receipts_for_company("synth", store)
    assert len(read_receipts(store, "synth")) == 18
    store.conn.execute("DELETE FROM documents WHERE document_id = '2026Q2'")
    store.conn.commit()
    assert len(read_receipts(store, "synth")) == 15
    store.conn.execute("DELETE FROM documents WHERE document_id = 'workbook'")
    store.conn.commit()
    assert not read_receipts(store, "synth")
    store.close()


@pytest.mark.parametrize(
    ("title", "filed", "year_end", "expected"),
    [
        ("3RD QUARTER RESULTS", "2026-10-22", 12, "2026Q3"),
        ("ANNUAL RESULTS 2025", "2026-02-13", 12, "2025FY"),
        ("8-K (Exhibit 99.1)", "2026-11-17", 1, "2027Q3"),
        ("8-K (Exhibit 99.1)", "2026-12-14", 5, "2027Q2"),
        ("8-K (Exhibit 99.1)", "2026-12-17", 8, "2027Q1"),
        ("STRESS TEST RESULTS", "2025-12-02", 12, None),
        ("Q3 2026 PRELIMINARY RESULTS", "2026-10-06", 12, "2026Q3"),
        ("8-K (Exhibit 99.1)", "2026-10-06", 12, "2026Q3"),
        ("Q3 FY2027 RESULTS", "2026-11-05", 1, "2027Q3"),
        ("Third Quarter FY2027 Results", "2026-11-05", 1, "2027Q3"),
        ("Third Quarter FY2026 Results", "2026-10-06", 12, "2026Q3"),
        ("Acme reports third quarter of fiscal 2027 results", "2026-11-05", 1, "2027Q3"),
        ("GROUP INTERIM RESULTS 2026 - PART 1", "2026-07-31", 12, "2026Q2"),
        ("SEPTEMBER MONTHLY RESULTS", "2026-10-20", 12, None),
    ],
)
def test_a_release_reports_on_the_quarter_closed_before_it(
    title: str, filed: str, year_end: int, expected: str | None
) -> None:
    found = normalize_fiscal_period(
        period_end=filed,
        title=title,
        filing_date=filed,
        form_family="results_release",
        fy_end_month=year_end,
    )
    assert found == expected
    # A stated period end keeps deciding.
    stated = normalize_fiscal_period(
        period_end="2026-09-30", title=title, filing_date=filed, form_family="results_release"
    )
    assert stated == "2026Q3"


def test_stored_releases_are_labelled_again_once(tmp_path) -> None:
    from filings_library.models import CompanyTarget
    from filings_library.store import FilingsStore

    path = tmp_path / "f.sqlite3"
    store = FilingsStore(path)
    store.upsert_company(CompanyTarget(source_key="synth", ticker="SYN", name="Synth"))
    store.conn.execute(
        "INSERT INTO documents (document_id, source_key, adapter, external_id, form_type, "
        "form_family, title, filing_date, period_end, fiscal_period, source_url, source_sha256, "
        "source_mime, source_bytes, created_at) VALUES ('d', 'synth', 'sec_edgar', 'd', '6-K', "
        "'results_release', '3RD QUARTER RESULTS', '2026-10-22', '2026-10-22', '2026Q4', "
        "'https://example.com', 'x', 'text/html', 1, '')"
    )
    store.set_meta("fiscal_period_rules", "1")
    store.close()
    for _ in range(2):
        store = FilingsStore(path)
        (row,) = store.conn.execute("SELECT fiscal_period FROM documents").fetchall()
        assert row["fiscal_period"] == "2026Q3"
        store.close()
