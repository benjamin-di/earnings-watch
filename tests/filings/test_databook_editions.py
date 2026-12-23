"""Fail-first synthetic tests for period-based databook edition selection and BS tab coverage."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Font

from filings_library.cas import ContentAddressedStore
from filings_library.databook_statements import (
    DATABOOK_TREE_EXTRACTOR_VERSION,
    extract_databook_balance_sheet_tree,
    sync_databook_statement_trees_for_company,
)
from filings_library.models import CompanyTarget, DocumentRecord, FormFamily, SourceAdapter
from filings_library.store import FilingsStore


def _wb_bytes(wb: openpyxl.Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_bs_workbook(
    *,
    sheet_title: str = "Balance Sheet",
    periods: list[str] | None = None,
    col_b_labels: bool = False,
    top_title: str = "Synthetic Group - Balance Sheet",
    liabilities_equity_only: bool = False,
    include_pnl: bool = False,
    pnl_periods: list[str] | None = None,
    extra_leading_sheet: tuple[str, str] | None = None,
) -> bytes:
    """Build a minimal synthetic workbook with verified BS (and optional P&L) tie-outs."""
    wb = openpyxl.Workbook()
    first_ws = wb.active
    assert first_ws is not None

    if extra_leading_sheet is not None:
        lead_name, lead_title = extra_leading_sheet
        first_ws.title = lead_name
        first_ws.append([lead_title])
        first_ws.append(["(in EUR million)"])
        first_ws.append(["Line", "2026-09-30"])
        first_ws.append(["Assets"])
        first_ws.append(["Cash", 10.0])
        first_ws.append(["Loans", 20.0])
        first_ws.append(["Total assets", 30.0])
        first_ws.cell(row=7, column=1).font = Font(bold=True)
        ws = wb.create_sheet(sheet_title)
    else:
        ws = first_ws
        ws.title = sheet_title

    cols = periods or ["2025-12-31", "2026-09-30"]
    pad = [None] if col_b_labels else []
    lbl_col = 2 if col_b_labels else 1

    ws.append([*pad, top_title])
    ws.append([*pad, "(in EUR million)"])
    ws.append([*pad, "", *cols])

    def _add_row(
        label: str, vals: list[float] | None = None, *, bold: bool = False, indent: int = 0
    ) -> None:
        if vals is None:
            ws.append([*pad, label])
        else:
            ws.append([*pad, label, *vals])
        r = ws.max_row
        cell = ws.cell(row=r, column=lbl_col)
        if bold:
            cell.font = Font(bold=True)
        if indent:
            cell.alignment = Alignment(indent=indent)

    n = len(cols)
    if not liabilities_equity_only:
        _add_row("Assets")
        _add_row("Cash and central bank balances", [100.0 + i * 10.0 for i in range(n)])
        _add_row("Loans and advances", [400.0 + i * 20.0 for i in range(n)])
        _add_row("Retail loans", [250.0 + i * 10.0 for i in range(n)], indent=1)
        _add_row("Corporate loans", [150.0 + i * 10.0 for i in range(n)], indent=1)
        _add_row("Total assets", [500.0 + i * 30.0 for i in range(n)], bold=True)

    _add_row("Liabilities & Equity")
    _add_row("Customer deposits", [350.0 + i * 20.0 for i in range(n)])
    _add_row("Debt securities issued", [100.0 + i * 5.0 for i in range(n)])
    _add_row("Total liabilities", [450.0 + i * 25.0 for i in range(n)], bold=True)
    _add_row("Share capital", [20.0 for _ in range(n)])
    _add_row("Retained earnings", [30.0 + i * 5.0 for i in range(n)])
    _add_row("Total equity", [50.0 + i * 5.0 for i in range(n)], bold=True)
    _add_row("Total liabilities and equity", [500.0 + i * 30.0 for i in range(n)], bold=True)

    if include_pnl:
        _add_pnl_sheet(wb, pnl_periods or ["Q1 2026", "Q2 2026", "Q3 2026"])

    return _wb_bytes(wb)


def _add_pnl_sheet(wb: openpyxl.Workbook, periods: list[str]) -> None:
    ws = wb.create_sheet("Income Statement")
    ws.append(["Synthetic Group - Income Statement"])
    ws.append(["(in EUR million)"])
    ws.append(["", *periods])
    n = len(periods)
    ws.append(["Net interest income", *[100.0 + i * 5.0 for i in range(n)]])
    ws.append(["Net fee and commission income", *[40.0 + i * 2.0 for i in range(n)]])
    ws.append(["Operating income", *[140.0 + i * 7.0 for i in range(n)]])
    ws.cell(row=ws.max_row, column=1).font = Font(bold=True)
    ws.append(["Operating expenses", *[-60.0 for _ in range(n)]])
    ws.append(["Pre-provision profit", *[80.0 + i * 7.0 for i in range(n)]])
    ws.cell(row=ws.max_row, column=1).font = Font(bold=True)
    ws.append(["Loan loss provisions", *[-10.0 for _ in range(n)]])
    ws.append(["Profit before tax", *[70.0 + i * 7.0 for i in range(n)]])
    ws.cell(row=ws.max_row, column=1).font = Font(bold=True)
    ws.append(["Income taxes", *[-15.0 for _ in range(n)]])
    ws.append(["Net profit", *[55.0 + i * 7.0 for i in range(n)]])
    ws.cell(row=ws.max_row, column=1).font = Font(bold=True)


def _make_pnl_only_workbook(periods: list[str]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Cover"
    ws.append(["Synthetic Group"])
    _add_pnl_sheet(wb, periods)
    return _wb_bytes(wb)


def _make_unrelated_workbook() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "ESG Metrics"
    ws.append(["Sustainability Data Pack"])
    ws.append(["Metric", "2025", "2026"])
    ws.append(["Scope 1 emissions", 120.0, 110.0])
    return _wb_bytes(wb)


def _store_xlsx_doc(
    store: FilingsStore,
    cas: ContentAddressedStore | None,
    *,
    source_key: str,
    doc_id: str,
    title: str,
    filing_date: str,
    xlsx_bytes: bytes | None,
    period_end: str | None = None,
) -> str:
    sha = cas.put_bytes(xlsx_bytes) if (cas is not None and xlsx_bytes is not None) else ("f" * 64)
    doc = DocumentRecord(
        document_id=doc_id,
        source_key=source_key,
        adapter=SourceAdapter.EARNINGS_WATCH,
        external_id=doc_id,
        form_type="Databook",
        form_family=FormFamily.DATABOOK,
        title=title,
        filing_date=filing_date,
        period_end=period_end,
        language="en",
        source_url=f"https://example.com/{doc_id}.xlsx",
        source_sha256=sha,
        source_mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        source_bytes=len(xlsx_bytes) if xlsx_bytes is not None else 0,
    )
    with store.transaction():
        store.upsert_document(doc)
    return sha


def _load_stored_tree(
    store: FilingsStore, cas: ContentAddressedStore, doc_id: str
) -> dict[str, Any]:
    meta = store.get_filing_statement_tree(doc_id)
    assert meta is not None
    return json.loads(cas.get_bytes(str(meta["tree_sha256"])).decode("utf-8"))


def test_sqlite_cas_selects_dated_q3_over_undated_h1(tmp_path: Path) -> None:
    """Undated H1 must NOT outrank dated Q3 via lexicographic 'undated' > '2026-10-19'."""
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        comp = CompanyTarget(
            source_key="synth-ed1", name="Synth Bank", ticker="SYB", exchange="XETR"
        )
        store.upsert_company(comp)

        h1_bytes = _make_bs_workbook(
            periods=["2025-12-31", "2026-06-30"],
            include_pnl=True,
            pnl_periods=["Q1 2026", "Q2 2026"],
        )
        q3_bytes = _make_bs_workbook(
            periods=["2025-12-31", "2026-09-30"],
            include_pnl=True,
            pnl_periods=["Q1 2026", "Q2 2026", "Q3 2026"],
        )

        _store_xlsx_doc(
            store,
            cas,
            source_key=comp.source_key,
            doc_id="doc-undated-h1",
            title="H1 2026 Financial Databook",
            filing_date="undated",
            xlsx_bytes=h1_bytes,
        )
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp.source_key,
            doc_id="doc-dated-q3",
            title="Q3 2026 Financial Databook",
            filing_date="2026-10-19",
            xlsx_bytes=q3_bytes,
        )

        written = sync_databook_statement_trees_for_company(comp, store, cas)
        assert written == 1
        trees = store.list_filing_statement_trees(comp.source_key)
        assert [t["document_id"] for t in trees] == ["doc-dated-q3"]
        assert trees[0]["period_end"] == "2026-09-30"
        loaded = _load_stored_tree(store, cas, "doc-dated-q3")
        assert loaded["extractor_version"] == DATABOOK_TREE_EXTRACTOR_VERSION
        assert set(loaded["statements"].keys()) == {"bs", "pnl"}
    finally:
        store.close()


def test_real_filing_date_tiebreak_and_multiple_undated_and_conflicting_title(
    tmp_path: Path,
) -> None:
    """Real filing date breaks ties on equal covered period; content overrides conflicting titles."""
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        # 1. Equal period_end tie-break: 2026-10-25 beats 2026-10-19 and 'undated'
        comp_tie = CompanyTarget(
            source_key="synth-tie", name="Synth Tie", ticker="SYT", exchange="XETR"
        )
        store.upsert_company(comp_tie)
        q3_bytes = _make_bs_workbook(periods=["2025-12-31", "2026-09-30"])
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp_tie.source_key,
            doc_id="doc-u",
            title="Q3 2026",
            filing_date="undated",
            xlsx_bytes=q3_bytes,
        )
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp_tie.source_key,
            doc_id="doc-early",
            title="Q3 2026",
            filing_date="2026-10-19",
            xlsx_bytes=q3_bytes,
        )
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp_tie.source_key,
            doc_id="doc-revised",
            title="Q3 2026 Revised",
            filing_date="2026-10-25",
            xlsx_bytes=q3_bytes,
        )

        assert sync_databook_statement_trees_for_company(comp_tie, store, cas) == 1
        trees = store.list_filing_statement_trees(comp_tie.source_key)
        assert [t["document_id"] for t in trees] == ["doc-revised"]

        # 2. Multiple undated + conflicting title (titled Q3 2026 but only has H1 inside)
        comp_multi = CompanyTarget(
            source_key="synth-multi", name="Synth Multi", ticker="SYM", exchange="XETR"
        )
        store.upsert_company(comp_multi)
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp_multi.source_key,
            doc_id="doc-fake-q3-title",
            title="Q3 2026 Databook",
            filing_date="undated",
            xlsx_bytes=_make_bs_workbook(periods=["2025-12-31", "2026-06-30"]),
        )
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp_multi.source_key,
            doc_id="doc-unhinted-q1",
            title="Financial Data",
            filing_date="undated",
            xlsx_bytes=_make_bs_workbook(periods=["2025-12-31", "2026-03-31"]),
        )
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp_multi.source_key,
            doc_id="doc-unhinted-q3",
            title="Financial Data",
            filing_date="undated",
            xlsx_bytes=_make_bs_workbook(periods=["2025-12-31", "2026-09-30"]),
        )

        assert sync_databook_statement_trees_for_company(comp_multi, store, cas) == 1
        trees_multi = store.list_filing_statement_trees(comp_multi.source_key)
        assert [t["document_id"] for t in trees_multi] == ["doc-unhinted-q3"]
        assert trees_multi[0]["period_end"] == "2026-09-30"
    finally:
        store.close()


def test_missing_cas_newer_unrelated_and_future_period_guards(tmp_path: Path) -> None:
    """Missing CAS, newer unrelated workbooks, and future-dated columns never hijack selection."""
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        comp = CompanyTarget(
            source_key="synth-guard", name="Synth Guard", ticker="SYG", exchange="XETR"
        )
        store.upsert_company(comp)

        # Newer doc with missing CAS blob
        _store_xlsx_doc(
            store,
            None,
            source_key=comp.source_key,
            doc_id="doc-missing-cas",
            title="FY 2026 Databook",
            filing_date="2026-12-10",
            xlsx_bytes=None,
        )
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp.source_key,
            doc_id="doc-truncated",
            title="Databook",
            filing_date="2026-12-01",
            xlsx_bytes=b"PK-truncated",
        )
        # Newer unrelated ESG workbook
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp.source_key,
            doc_id="doc-esg",
            title="ESG Data Pack 2026",
            filing_date="2026-11-20",
            xlsx_bytes=_make_unrelated_workbook(),
        )
        # Workbook with filing_date in July 2026 but a bogus future 2026-12-31 column
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp.source_key,
            doc_id="doc-future-col",
            title="H1 2026 Databook",
            filing_date="2026-07-28",
            xlsx_bytes=_make_bs_workbook(periods=["2025-12-31", "2026-06-30", "2026-12-31"]),
        )
        # Valid Q3 2026 workbook
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp.source_key,
            doc_id="doc-valid-q3",
            title="Q3 2026 Databook",
            filing_date="2026-10-19",
            xlsx_bytes=_make_bs_workbook(periods=["2025-12-31", "2026-09-30"]),
        )

        assert sync_databook_statement_trees_for_company(comp, store, cas) == 1
        trees = store.list_filing_statement_trees(comp.source_key)
        assert [t["document_id"] for t in trees] == ["doc-valid-q3"]
        assert trees[0]["period_end"] == "2026-09-30"
    finally:
        store.close()


def test_positive_and_negative_bs_tabs_col_b_and_group_scope() -> None:
    """Support Group BS, Condensed consolidated BS, Key financials-BS, SoFP, L&E, Col B; reject Retail/segment."""
    for sheet_name in (
        "Group BS",
        "Condensed consolidated BS",
        "Key financials-BS",
        "Statement of financial position",
    ):
        raw = _make_bs_workbook(sheet_title=sheet_name, periods=["2025-12-31", "2026-09-30"])
        tree = extract_databook_balance_sheet_tree(
            raw,
            document_id=f"doc-{sheet_name}",
            source_key="synth-tabs",
            filing_date="2026-10-19",
        )
        assert tree is not None, f"Failed to extract BS from tab {sheet_name!r}"
        assert "bs" in tree["statements"]
        assert tree["period_end"] == "2026-09-30"
        assert len(tree["statements"]["bs"]["calculations"]) >= 2

    # Liabilities & Equity tab when evidenced
    le_raw = _make_bs_workbook(
        sheet_title="Liabilities & Equity",
        periods=["2025-12-31", "2026-09-30"],
        liabilities_equity_only=True,
    )
    le_tree = extract_databook_balance_sheet_tree(
        le_raw,
        document_id="doc-le",
        source_key="synth-tabs",
        filing_date="2026-10-19",
    )
    assert le_tree is not None
    assert "bs" in le_tree["statements"]
    assert le_tree["period_end"] == "2026-09-30"

    # Un-evidenced Equity / Share count tab must NOT be extracted as BS
    wb_bad_eq = openpyxl.Workbook()
    ws_eq = wb_bad_eq.active
    assert ws_eq is not None
    ws_eq.title = "Equity"
    ws_eq.append(["Share Count Summary"])
    ws_eq.append(["", "2025-12-31", "2026-09-30"])
    ws_eq.append(["Basic shares", 100.0, 102.0])
    ws_eq.append(["Diluted shares", 5.0, 6.0])
    ws_eq.append(["Total shares", 105.0, 108.0])
    ws_eq.cell(row=5, column=1).font = Font(bold=True)
    assert (
        extract_databook_balance_sheet_tree(
            _wb_bytes(wb_bad_eq),
            document_id="doc-bad-eq",
            source_key="synth-tabs",
            filing_date="2026-10-19",
        )
        is None
    )

    # Column B labels layout
    col_b_raw = _make_bs_workbook(
        sheet_title="Group BS",
        periods=["2025-12-31", "2026-09-30"],
        col_b_labels=True,
    )
    col_b_tree = extract_databook_balance_sheet_tree(
        col_b_raw,
        document_id="doc-col-b",
        source_key="synth-tabs",
        filing_date="2026-10-19",
    )
    assert col_b_tree is not None
    assert "bs" in col_b_tree["statements"]
    labels = {r["label"] for r in col_b_tree["statements"]["bs"]["rows"]}
    assert "Total assets" in labels
    assert "Retail loans" in labels

    # Multiple sheets: Retail Balance Sheet appears BEFORE Group BS -> must pick Group BS
    multi_raw = _make_bs_workbook(
        sheet_title="Group BS",
        periods=["2025-12-31", "2026-09-30"],
        extra_leading_sheet=("Retail Balance Sheet", "Retail Banking - Balance Sheet"),
    )
    multi_tree = extract_databook_balance_sheet_tree(
        multi_raw,
        document_id="doc-multi-sheet",
        source_key="synth-tabs",
        filing_date="2026-10-19",
    )
    assert multi_tree is not None
    assert "Group BS" in multi_tree["statements"]["bs"]["title"]

    # Negative: ONLY Retail Balance Sheet -> must return None
    retail_only = _make_bs_workbook(
        sheet_title="Retail Balance Sheet",
        top_title="Retail Banking - Balance Sheet",
        periods=["2025-12-31", "2026-09-30"],
    )
    assert (
        extract_databook_balance_sheet_tree(
            retail_only,
            document_id="doc-retail-only",
            source_key="synth-tabs",
            filing_date="2026-10-19",
        )
        is None
    )

    # Negative: Segmental title row inside a generic "Balance Sheet" tab -> must return None
    seg_title_raw = _make_bs_workbook(
        sheet_title="Balance Sheet",
        top_title="Segmental Report - Balance Sheet by Business",
        periods=["2025-12-31", "2026-09-30"],
    )
    assert (
        extract_databook_balance_sheet_tree(
            seg_title_raw,
            document_id="doc-seg-title",
            source_key="synth-tabs",
            filing_date="2026-10-19",
        )
        is None
    )

    # Side-by-side Group vs Retail column blocks above headers -> scopes to Group block
    wb_side = openpyxl.Workbook()
    ws_side = wb_side.active
    assert ws_side is not None
    ws_side.title = "Group BS"
    ws_side.append(["(in EUR million)"])
    ws_side.append(["", "Group", None, "Retail", None])
    ws_side.append(["", "2025-12-31", "2026-09-30", "2025-12-31", "2026-09-30"])
    ws_side.append(["Assets"])
    ws_side.append(["Cash", 100.0, 120.0, 10.0, 12.0])
    ws_side.append(["Loans", 400.0, 410.0, 40.0, 43.0])
    ws_side.append(["Total assets", 500.0, 530.0, 50.0, 55.0])
    ws_side.cell(row=ws_side.max_row, column=1).font = Font(bold=True)
    side_tree = extract_databook_balance_sheet_tree(
        _wb_bytes(wb_side),
        document_id="doc-side-group",
        source_key="synth-tabs",
        filing_date="2026-10-19",
    )
    assert side_tree is not None
    ta_row = next(r for r in side_tree["statements"]["bs"]["rows"] if r["label"] == "Total assets")
    vals_by_end = {v["end"]: v["val"] for v in ta_row["values"]}
    assert vals_by_end == {"2025-12-31": 500_000_000.0, "2026-09-30": 530_000_000.0}


def test_pnl_preservation_and_fallback(tmp_path: Path) -> None:
    """Preserve P&L when winning BS workbook lacks P&L, and fall back to P&L-only when no BS exists."""
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        # Case A: Q3 BS-only workbook + H1 BS+P&L workbook -> Q3 BS + H1 P&L (without stale H1 BS)
        comp = CompanyTarget(
            source_key="synth-pnl-keep", name="Synth PnL", ticker="SYP", exchange="XETR"
        )
        store.upsert_company(comp)
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp.source_key,
            doc_id="doc-h1-both",
            title="H1 2026 Databook",
            filing_date="2026-07-28",
            xlsx_bytes=_make_bs_workbook(
                periods=["2025-12-31", "2026-06-30"],
                include_pnl=True,
                pnl_periods=["Q1 2026", "Q2 2026"],
            ),
        )
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp.source_key,
            doc_id="doc-q3-bs-only",
            title="Q3 2026 Group BS",
            filing_date="2026-10-19",
            xlsx_bytes=_make_bs_workbook(periods=["2025-12-31", "2026-09-30"], include_pnl=False),
        )

        written = sync_databook_statement_trees_for_company(comp, store, cas)
        assert written == 2
        trees = {t["document_id"]: t for t in store.list_filing_statement_trees(comp.source_key)}
        assert set(trees.keys()) == {"doc-q3-bs-only", "doc-h1-both"}
        q3_loaded = _load_stored_tree(store, cas, "doc-q3-bs-only")
        h1_loaded = _load_stored_tree(store, cas, "doc-h1-both")
        assert set(q3_loaded["statements"].keys()) == {"bs"}
        assert q3_loaded["period_end"] == "2026-09-30"
        assert set(h1_loaded["statements"].keys()) == {"pnl"}
        assert h1_loaded["period_end"] == "2026-06-30"

        # Case B: No valid BS anywhere -> fall back to P&L-only workbook
        comp_fb = CompanyTarget(
            source_key="synth-fb", name="Synth FB", ticker="SYF", exchange="XETR"
        )
        store.upsert_company(comp_fb)
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp_fb.source_key,
            doc_id="doc-pnl-only",
            title="Q3 2026 P&L Pack",
            filing_date="2026-10-19",
            xlsx_bytes=_make_pnl_only_workbook(["Q1 2026", "Q2 2026", "Q3 2026"]),
        )
        assert sync_databook_statement_trees_for_company(comp_fb, store, cas) == 1
        fb_trees = store.list_filing_statement_trees(comp_fb.source_key)
        assert [t["document_id"] for t in fb_trees] == ["doc-pnl-only"]
        assert set(_load_stored_tree(store, cas, "doc-pnl-only")["statements"].keys()) == {"pnl"}
    finally:
        store.close()


def test_repair_older_invalid_trees_preserves_unrelated_and_rerun_is_idempotent(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Extractor upgrade deletes older invalid databook trees on retained files, keeps unrelated trees, and re-runs without re-parsing."""
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        comp = CompanyTarget(
            source_key="synth-rep", name="Synth Repair", ticker="SYR", exchange="XETR"
        )
        other = CompanyTarget(
            source_key="synth-other", name="Synth Other", ticker="SYO", exchange="XETR"
        )
        store.upsert_company(comp)
        store.upsert_company(other)

        # Retained invalid Retail-only workbook with an older databook-stmts-4 tree
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp.source_key,
            doc_id="doc-old-retail",
            title="Retail BS",
            filing_date="2026-07-20",
            xlsx_bytes=_make_bs_workbook(
                sheet_title="Retail Balance Sheet",
                top_title="Retail Banking - Balance Sheet",
                periods=["2025-12-31", "2026-06-30"],
            ),
        )
        # Valid Q3 workbook
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp.source_key,
            doc_id="doc-valid-q3",
            title="Q3 2026 Databook",
            filing_date="2026-10-19",
            xlsx_bytes=_make_bs_workbook(periods=["2025-12-31", "2026-09-30"]),
        )
        # Unrelated ESEF and PDF documents + unretained databook document + other company's doc
        for did, sk, mime in (
            ("doc-esef", comp.source_key, "application/zip"),
            ("doc-pdf", comp.source_key, "application/pdf"),
            (
                "doc-other-co",
                other.source_key,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ),
        ):
            with store.transaction():
                store.upsert_document(
                    DocumentRecord(
                        document_id=did,
                        source_key=sk,
                        adapter=SourceAdapter.EARNINGS_WATCH,
                        external_id=did,
                        form_type="Annual Report",
                        form_family=FormFamily.ANNUAL_REPORT,
                        title=did,
                        filing_date="2026-03-01",
                        period_end="2025-12-31",
                        source_url=f"https://example.com/{did}",
                        source_sha256="a" * 64,
                        source_mime=mime,
                        source_bytes=10,
                    )
                )

        # Unretained databook doc (missing CAS) with an older tree
        _store_xlsx_doc(
            store,
            None,
            source_key=comp.source_key,
            doc_id="doc-unretained-db",
            title="Old Unretained Databook",
            filing_date="2025-03-01",
            xlsx_bytes=None,
        )

        def _seed_tree(doc_id: str, sk: str, method: str, version: str, pe: str) -> None:
            payload = json.dumps(
                {
                    "schema_version": 1,
                    "source_method": method,
                    "extractor_version": version,
                    "document_id": doc_id,
                    "source_key": sk,
                    "period_end": pe,
                    "statements": {"bs": {"rows": [], "calculations": []}},
                }
            ).encode("utf-8")
            tsha = cas.put_bytes(payload)
            with store.transaction():
                store.upsert_filing_statement_tree(
                    document_id=doc_id,
                    source_key=sk,
                    accession=f"seed:{doc_id}",
                    form_type="Seed",
                    filing_date="2026-03-01",
                    period_end=pe,
                    tree_sha256=tsha,
                    statement_kinds=["bs"],
                )

        _seed_tree(
            "doc-old-retail", comp.source_key, "databook_xlsx", "databook-stmts-4", "2026-06-30"
        )
        _seed_tree("doc-esef", comp.source_key, "esef_xbrl", "esef-1", "2025-12-31")
        _seed_tree("doc-pdf", comp.source_key, "pdf_layout", "pdf-1", "2025-12-31")
        _seed_tree(
            "doc-unretained-db", comp.source_key, "databook_xlsx", "databook-stmts-4", "2024-12-31"
        )
        _seed_tree(
            "doc-other-co", other.source_key, "databook_xlsx", "databook-stmts-4", "2025-12-31"
        )

        # First run: writes doc-valid-q3 and deletes doc-old-retail; keeps unrelated trees
        written1 = sync_databook_statement_trees_for_company(comp, store, cas)
        assert written1 == 1
        comp_ids = {t["document_id"] for t in store.list_filing_statement_trees(comp.source_key)}
        assert "doc-old-retail" not in comp_ids
        assert comp_ids == {"doc-valid-q3", "doc-esef", "doc-pdf", "doc-unretained-db"}
        other_ids = {t["document_id"] for t in store.list_filing_statement_trees(other.source_key)}
        assert other_ids == {"doc-other-co"}

        # Second run: idempotent (0 writes, 0 openpyxl.load_workbook calls)
        load_calls = 0
        orig_load = openpyxl.load_workbook

        def _counting_load(*args: Any, **kwargs: Any) -> Any:
            nonlocal load_calls
            load_calls += 1
            return orig_load(*args, **kwargs)

        monkeypatch.setattr(openpyxl, "load_workbook", _counting_load)
        written2 = sync_databook_statement_trees_for_company(comp, store, cas)
        assert written2 == 0
        assert load_calls == 0

        # Retained invalid file with NO valid replacement workbook still deletes stale tree, keeps ESEF
        comp_only_bad = CompanyTarget(
            source_key="synth-only-bad", name="Synth Bad", ticker="SYB2", exchange="XETR"
        )
        store.upsert_company(comp_only_bad)
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp_only_bad.source_key,
            doc_id="doc-bad-only",
            title="Retail BS",
            filing_date="2026-07-20",
            xlsx_bytes=_make_bs_workbook(
                sheet_title="Retail Balance Sheet",
                top_title="Retail Banking - Balance Sheet",
                periods=["2025-12-31", "2026-06-30"],
            ),
        )
        with store.transaction():
            store.upsert_document(
                DocumentRecord(
                    document_id="doc-bad-esef",
                    source_key=comp_only_bad.source_key,
                    adapter=SourceAdapter.EARNINGS_WATCH,
                    external_id="doc-bad-esef",
                    form_type="Annual Report",
                    form_family=FormFamily.ANNUAL_REPORT,
                    title="Annual Report",
                    filing_date="2026-03-01",
                    period_end="2025-12-31",
                    source_url="https://example.com/bad-esef.zip",
                    source_sha256="b" * 64,
                    source_mime="application/zip",
                    source_bytes=10,
                )
            )
        _seed_tree(
            "doc-bad-only",
            comp_only_bad.source_key,
            "databook_xlsx",
            "databook-stmts-4",
            "2026-06-30",
        )
        _seed_tree("doc-bad-esef", comp_only_bad.source_key, "esef_xbrl", "esef-1", "2025-12-31")
        assert sync_databook_statement_trees_for_company(comp_only_bad, store, cas) == 0
        bad_ids = {
            t["document_id"] for t in store.list_filing_statement_trees(comp_only_bad.source_key)
        }
        assert bad_ids == {"doc-bad-esef"}

        # Initial-run efficiency: hint ordering + branch-and-bound pruning skips older dated workbooks
        comp_eff = CompanyTarget(
            source_key="synth-eff", name="Synth Eff", ticker="SYE", exchange="XETR"
        )
        store.upsert_company(comp_eff)
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp_eff.source_key,
            doc_id="doc-eff-q1",
            title="Q1 2026 Databook",
            filing_date="2026-04-28",
            xlsx_bytes=_make_bs_workbook(
                periods=["2025-12-31", "2026-03-31"], include_pnl=True, pnl_periods=["Q1 2026"]
            ),
        )
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp_eff.source_key,
            doc_id="doc-eff-h1",
            title="H1 2026 Databook",
            filing_date="2026-07-28",
            xlsx_bytes=_make_bs_workbook(
                periods=["2025-12-31", "2026-06-30"],
                include_pnl=True,
                pnl_periods=["Q1 2026", "Q2 2026"],
            ),
        )
        _store_xlsx_doc(
            store,
            cas,
            source_key=comp_eff.source_key,
            doc_id="doc-eff-q3",
            title="Q3 2026 Databook",
            filing_date="2026-10-19",
            xlsx_bytes=_make_bs_workbook(
                periods=["2025-12-31", "2026-09-30"],
                include_pnl=True,
                pnl_periods=["Q1 2026", "Q2 2026", "Q3 2026"],
            ),
        )
        load_calls = 0
        assert sync_databook_statement_trees_for_company(comp_eff, store, cas) == 1
        assert load_calls == 1
        assert sync_databook_statement_trees_for_company(comp_eff, store, cas) == 0
        assert load_calls == 1
    finally:
        store.close()


def test_metrics_after_the_balance_sheet_are_not_statement_rows():
    book = openpyxl.load_workbook(io.BytesIO(_make_bs_workbook()))
    sheet = book.worksheets[0]
    sheet.append(["Key ratios"])
    sheet.append(["Common equity tier 1 ratio", 0.15, 0.18])
    tree = extract_databook_balance_sheet_tree(
        _wb_bytes(book), document_id="doc", source_key="bank", filing_date="2026-11-01"
    )
    assert tree
    assert tree["statements"]["bs"]["rows"][-1]["label"] == "Total liabilities and equity"


def test_assets_on_a_companion_tab_must_balance_in_the_same_currency():
    book = openpyxl.load_workbook(
        io.BytesIO(
            _make_bs_workbook(
                liabilities_equity_only=True,
                sheet_title="Q3 Liabilities",
            )
        )
    )
    sheet = book.create_sheet("Q3 Assets")
    sheet.append(["Group assets (in EUR million)"])
    sheet.append(["", "2025-12-31", "2026-09-30"])
    sheet.append(["Cash", 480, 505])
    sheet.append(["Goodwill and other intangible assets", 20, 25])
    sheet.append(["Total assets", 500, 530])
    sheet["A5"].font = Font(bold=True)

    def labels():
        tree = extract_databook_balance_sheet_tree(
            _wb_bytes(book), document_id="doc", source_key="bank", filing_date="2026-11-01"
        )
        assert tree
        return [r["label"] for r in tree["statements"]["bs"]["rows"]]

    assert "Goodwill and other intangible assets" in labels()
    sheet["C3"] = 515
    sheet["C5"] = 540
    assert "Goodwill and other intangible assets" not in labels()
    sheet["C3"] = 505
    sheet["C5"] = 530
    sheet["A1"] = "Group assets (in USD million)"
    assert "Goodwill and other intangible assets" not in labels()


def test_restatement_at_the_same_url_and_period_invalidates_the_tree(tmp_path: Path):
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    try:
        company = CompanyTarget(source_key="bank", name="Example Bank", ticker="ABC")
        store.upsert_company(company)
        book = openpyxl.load_workbook(io.BytesIO(_make_bs_workbook()))
        sheet = book.worksheets[0]
        for expected in (55, 57):
            for row in sheet.iter_rows():
                if row[0].value == "Retained earnings":
                    row[2].value = expected - 20
                if row[0].value == "Total equity":
                    row[2].value = expected
            _store_xlsx_doc(
                store,
                cas,
                source_key="bank",
                doc_id="doc",
                title="Q3 2026",
                filing_date="2026-10-19",
                xlsx_bytes=_wb_bytes(book),
            )
            assert sync_databook_statement_trees_for_company(company, store, cas) == 1
            tree = _load_stored_tree(store, cas, "doc")
            equity = next(
                r for r in tree["statements"]["bs"]["rows"] if r["label"] == "Total equity"
            )
            assert equity["values"][-1]["val"] == expected * 1e6
            assert sync_databook_statement_trees_for_company(company, store, cas) == 0
    finally:
        store.close()
