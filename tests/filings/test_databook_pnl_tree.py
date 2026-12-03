"""Regression tests for deterministic Excel databook P&L statement tree extraction."""

from __future__ import annotations

import io
from typing import Any

import openpyxl

from filings_library.databook_statements import (
    DATABOOK_TREE_EXTRACTOR_VERSION,
    extract_databook_balance_sheet_tree,
)
from filings_library.statement_stitcher import stitch_as_reported_statement


def _wb_bytes(wb: openpyxl.Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_bawag_style_databook_pnl_tree_and_esef_annual_coherence() -> None:
    """BAWAG BG T03 (P&L) extracts quarterly 3M series without Q1-3 YTD duplicates and leaves annual ESEF untouched."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "BG T03 (P&L)"
    ws.append(["Synthetic Bank - Income Statement"])
    ws.append(["(in EUR million)"])
    ws.append([])
    ws.append(
        [
            None,
            None,
            "2025",
            None,
            None,
            None,
            None,
            "2026",
            None,
            None,
            None,
            "2025",
            "2026",
            None,
            "2025",
        ]
    )
    ws.merge_cells("C4:F4")
    ws.merge_cells("H4:J4")
    ws.append(
        [
            None,
            None,
            "Q1",
            "Q2",
            "Q3",
            "Q4",
            None,
            "Q1",
            "Q2",
            "Q3",
            None,
            "Q1-3",
            "Q1-3",
            None,
            "FY",
        ]
    )
    ws.append(
        [
            "Net interest income",
            None,
            445.0,
            455.0,
            460.0,
            470.0,
            None,
            480.0,
            488.0,
            497.0,
            None,
            1360.0,
            1465.0,
            None,
            1830.0,
        ]
    )
    ws.append(
        [
            "Net fee and commission income",
            None,
            89.0,
            90.0,
            94.0,
            97.0,
            None,
            99.0,
            101.0,
            102.0,
            None,
            273.0,
            302.0,
            None,
            370.0,
        ]
    )
    ws.append(
        [
            "Core revenues",
            None,
            534.0,
            545.0,
            554.0,
            567.0,
            None,
            579.0,
            589.0,
            599.0,
            None,
            1633.0,
            1767.0,
            None,
            2200.0,
        ]
    )
    ws.append(
        [
            "Other operating income",
            None,
            -1.0,
            4.0,
            1.0,
            5.0,
            None,
            0.0,
            8.0,
            6.0,
            None,
            4.0,
            14.0,
            None,
            9.0,
        ]
    )
    ws.append(
        [
            "Operating income",
            None,
            533.0,
            549.0,
            555.0,
            572.0,
            None,
            579.0,
            597.0,
            605.0,
            None,
            1637.0,
            1781.0,
            None,
            2209.0,
        ]
    )
    ws.append(
        [
            "Operating expenses",
            None,
            -198.0,
            -207.0,
            -200.0,
            -194.0,
            None,
            -188.0,
            -185.0,
            -180.0,
            None,
            -605.0,
            -553.0,
            None,
            -799.0,
        ]
    )
    ws.append(
        [
            "Pre-provision profit",
            None,
            335.0,
            342.0,
            355.0,
            378.0,
            None,
            391.0,
            412.0,
            425.0,
            None,
            1032.0,
            1228.0,
            None,
            1410.0,
        ]
    )
    ws.append(
        [
            "Total risk costs",
            None,
            -59.0,
            -52.0,
            -52.0,
            -64.0,
            None,
            -65.0,
            -75.0,
            -79.0,
            None,
            -163.0,
            -219.0,
            None,
            -227.0,
        ]
    )
    ws.append(
        [
            "Profit before tax",
            None,
            276.0,
            290.0,
            303.0,
            314.0,
            None,
            326.0,
            337.0,
            346.0,
            None,
            869.0,
            1009.0,
            None,
            1183.0,
        ]
    )
    ws.append(
        [
            "Income taxes",
            None,
            -69.0,
            -73.0,
            -76.0,
            -79.0,
            None,
            -82.0,
            -84.0,
            -87.0,
            None,
            -218.0,
            -253.0,
            None,
            -297.0,
        ]
    )
    ws.append(
        [
            "Net profit",
            None,
            207.0,
            217.0,
            227.0,
            235.0,
            None,
            244.0,
            253.0,
            259.0,
            None,
            651.0,
            756.0,
            None,
            886.0,
        ]
    )

    tree = extract_databook_balance_sheet_tree(
        _wb_bytes(wb),
        document_id="doc-bg-pnl",
        source_key="synth-bank",
        filing_date="2026-10-19",
    )
    assert tree is not None
    assert tree["extractor_version"] == DATABOOK_TREE_EXTRACTOR_VERSION
    assert "pnl" in tree["statements"]
    pnl = tree["statements"]["pnl"]
    assert pnl["unit"] == "EUR"
    assert len(pnl["calculations"]) >= 4

    # Stitch quarterly with an ESEF annual tree present: quarterly anchors on Databook, annual stays ESEF
    esef_annual: dict[str, Any] = {
        "schema_version": 1,
        "source_method": "esef_xbrl",
        "document_id": "doc-esef-2025",
        "source_key": "synth-bank",
        "accession": "esef:2025",
        "form_type": "ESEF-AR",
        "form_family": "annual_report",
        "filing_date": "2026-03-10",
        "period_end": "2025-12-31",
        "statements": {
            "pnl": {
                "title": "Consolidated Income Statement (ESEF)",
                "unit": "EUR",
                "rows": [
                    {
                        "concept": "ifrs-full:ProfitLoss",
                        "label": "Profit (loss)",
                        "depth": 1,
                        "is_abstract": False,
                        "is_total": True,
                        "parent_concept": "",
                        "values": [
                            {
                                "end": "2025-12-31",
                                "duration": "12M",
                                "val": 886_000_000.0,
                                "unit": "EUR",
                            }
                        ],
                    }
                ],
                "calculations": [],
            }
        },
    }

    q_stitched = stitch_as_reported_statement(
        [tree, esef_annual], statement="pnl", periodicity="quarterly", max_periods=16
    )
    assert q_stitched["periods"] == [
        "2026-Q3",
        "2026-Q2",
        "2026-Q1",
        "2025-Q4",
        "2025-Q3",
        "2025-Q2",
        "2025-Q1",
    ]
    # No duplicate 9M YTD columns when standalone 3M quarters are present
    assert all("YTD" not in p for p in q_stitched["periods"])
    by_lbl = {r["label"]: r for r in q_stitched["rows"]}
    assert by_lbl["Net profit"]["values"]["2026-Q3"]["val"] == 259_000_000.0
    assert by_lbl["Net profit"]["values"]["2025-Q4"]["val"] == 235_000_000.0

    # Annual remains anchored on ESEF XBRL
    ann_stitched = stitch_as_reported_statement(
        [tree, esef_annual], statement="pnl", periodicity="annual", max_periods=8
    )
    assert ann_stitched["title"] == "Consolidated Income Statement (ESEF)"
    assert ann_stitched["periods"] == ["FY2025"]


def test_col_b_and_horizontal_group_block_databook_pnl_trees() -> None:
    """Col-B layouts (SocGen GROUPE - EN) and horizontal Group|Domestic|International (NBG) extract cleanly."""
    # 1. SocGen Col-B layout
    wb_sg = openpyxl.Workbook()
    ws_sg = wb_sg.active
    assert ws_sg is not None
    ws_sg.title = "GROUPE - EN"
    ws_sg.append(["GROUP"])
    ws_sg.append(["(in millions of euros)", None, "2025", "Q1-26", "Q2-26", "Q3-26"])
    ws_sg.append([None, "Net banking income", 27254.0, 7106.0, 7096.0, 7173.0])
    ws_sg.append([None, "Operating expenses", -17338.0, -4330.0, -4155.0, -4093.0])
    ws_sg.append([None, "Gross operating income", 9916.0, 2776.0, 2941.0, 3080.0])
    ws_sg.append([None, "Net cost of risk", -1477.0, -355.0, -390.0, -408.0])
    ws_sg.append([None, "Operating income", 8439.0, 2421.0, 2551.0, 2672.0])
    ws_sg.append([None, "Average allocated capital", 58674.0, 58853.0, 58788.0, 59159.0])

    tree_sg = extract_databook_balance_sheet_tree(
        _wb_bytes(wb_sg),
        document_id="doc-sg",
        source_key="synth-sg",
        filing_date="2026-10-30",
    )
    assert tree_sg is not None
    assert "pnl" in tree_sg["statements"]
    labels_sg = [r["label"] for r in tree_sg["statements"]["pnl"]["rows"]]
    assert "Net banking income" in labels_sg
    assert "Average allocated capital" not in labels_sg

    # 2. NBG horizontal Group | Domestic | International layout
    wb_nbg = openpyxl.Workbook()
    ws_nbg = wb_nbg.active
    assert ws_nbg is not None
    ws_nbg.title = "PL Breakdown"
    ws_nbg.append(["(EUR million)"])
    ws_nbg.append([None, "Group", None, None, None, "International", None, None])
    ws_nbg.append(["P&L", "1Q26", "2Q26", "3Q26", None, "1Q26", "2Q26", "3Q26"])
    ws_nbg.append(["NII", 541.0, 555.0, 587.0, None, 24.0, 24.0, 25.0])
    ws_nbg.append(["Net fees", 114.0, 129.0, 128.0, None, 4.0, 3.0, 7.0])
    ws_nbg.append(["Core Income", 655.0, 684.0, 715.0, None, 28.0, 27.0, 32.0])
    ws_nbg.append(["Trading income", 69.0, 11.0, 15.0, None, 1.0, 1.0, 2.0])
    ws_nbg.append(["Operating income", 724.0, 695.0, 730.0, None, 29.0, 28.0, 34.0])

    tree_nbg = extract_databook_balance_sheet_tree(
        _wb_bytes(wb_nbg),
        document_id="doc-nbg",
        source_key="synth-nbg",
        filing_date="2026-11-05",
    )
    assert tree_nbg is not None
    assert "pnl" in tree_nbg["statements"]
    nii_row = next(r for r in tree_nbg["statements"]["pnl"]["rows"] if r["label"] == "NII")
    q3_val = next(v["val"] for v in nii_row["values"] if v["end"] == "2026-09-30")
    assert q3_val == 587_000_000.0
