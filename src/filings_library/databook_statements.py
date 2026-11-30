"""Deterministic Excel databook Balance Sheet → Contract A `statement_tree.json` extractor.

Extracts statutory/IFRS `BalanceSheet` worksheets from `.xlsx` investor databooks into
Contract A `statement_tree.json` (preserving cell-indent hierarchy, disambiguating repeated
line-item labels such as `Debt securities` under their parent category, and inferring
verified calculation edges). Management P&L sheets (e.g. `Group`) remain on the standardized
observations path in `databook_extract.py` rather than being mislabelled as statutory P&L.
"""

from __future__ import annotations

import io
import json
import math
import re
from typing import TYPE_CHECKING, Any

import openpyxl

from filings_library.databook_extract import (
    _norm_label,
    _read_sheet_grid_with_merged_fill,
    _slugify,
    detect_sheet_scale_and_currency,
    parse_period_column_header,
)
from filings_library.financials import sanitize_filed_date
from filings_library.models import ArtifactKind, CompanyTarget

if TYPE_CHECKING:
    from filings_library.cas import ContentAddressedStore
    from filings_library.store import FilingsStore

DATABOOK_TREE_EXTRACTOR_VERSION = "databook-bs-1"

_HIGHER_PRIORITY_METHODS = frozenset({"sec_xbrl", "esef_xbrl"})
_BS_TOTAL_RE = re.compile(
    r"^(?:total\s+assets|total\s+liabilities|total\s+equity|total\s+liabilities\s*(?:and|&)\s*equity|equity)$",
    re.IGNORECASE,
)


def _find_balance_sheet_name(sheetnames: list[str]) -> str | None:
    for name in sheetnames:
        norm = _norm_label(name).replace(" ", "")
        if norm in {"balancesheet", "consolidatedbalancesheet", "bs"}:
            return name
    for name in sheetnames:
        if "balance" in _norm_label(name) and "sheet" in _norm_label(name):
            return name
    return None


def _row_indent_and_bold(ws: Any, row_idx_1based: int) -> tuple[int, bool]:
    cell = ws.cell(row=row_idx_1based, column=1)
    indent = 0
    if cell.alignment is not None and cell.alignment.indent:
        try:
            indent = max(0, int(cell.alignment.indent))
        except (TypeError, ValueError):
            indent = 0
    is_bold = bool(cell.font and cell.font.bold)
    return indent, is_bold


def extract_databook_balance_sheet_tree(
    xlsx_bytes: bytes,
    *,
    document_id: str,
    source_key: str,
    filing_date: str,
    fy_end_month: int = 12,
    default_currency: str = "",
) -> dict[str, Any] | None:
    """Build a Contract A `statement_tree.json` dict for the Balance Sheet tab, or `None`."""
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True, read_only=False)
    try:
        bs_name = _find_balance_sheet_name(list(wb.sheetnames))
        if bs_name is None:
            return None
        ws = wb[bs_name]
        grid = _read_sheet_grid_with_merged_fill(ws, max_rows=250, max_cols=40)
        if not grid:
            return None

        scale, _dec, detected_ccy = detect_sheet_scale_and_currency(grid)
        currency = detected_ccy or default_currency or "EUR"
        locator = f"section:sheet-{_slugify(bs_name)}"

        # Locate the header row with the most parsed instant period dates
        col_periods: dict[int, tuple[int, str, str, str]] = {}
        header_end_row = 0
        max_cols = max(len(r) for r in grid)
        for r_idx in range(min(12, len(grid))):
            top_row = grid[r_idx]
            sub_row = grid[r_idx + 1] if r_idx + 1 < len(grid) else []
            found: dict[int, tuple[int, str, str, str]] = {}
            for c_idx in range(1, max_cols):
                top_val = str(top_row[c_idx] or "") if c_idx < len(top_row) else ""
                sub_val = str(sub_row[c_idx] or "") if c_idx < len(sub_row) else ""
                parsed = parse_period_column_header(
                    top_val,
                    sub_val,
                    is_balance_sheet=True,
                    fy_end_month=fy_end_month,
                )
                if parsed is not None:
                    found[c_idx] = parsed
            if len(found) > len(col_periods):
                col_periods = found
                header_end_row = r_idx + 1

        if not col_periods:
            return None

        sorted_cols = sorted(col_periods.keys())
        latest_pe = max(col_periods[c][3] for c in sorted_cols)

        # Pass 1: Read rows with indent/bold hierarchy and disambiguated concept keys
        raw_rows: list[dict[str, Any]] = []
        active_section = "bs"
        active_parent_label = ""
        seen_concepts: dict[str, int] = {}

        for r_idx in range(header_end_row, len(grid)):
            row = grid[r_idx]
            if not row:
                continue
            label_raw = row[0]
            if label_raw is None:
                continue
            label = re.sub(r"\s+", " ", str(label_raw).strip())
            if not label:
                continue
            norm_lbl = _norm_label(label)
            if norm_lbl in {"€m", "$m", "£m", "in €m", "in eur m"}:
                continue

            indent, is_bold = _row_indent_and_bold(ws, r_idx + 1)
            values_list: list[dict[str, Any]] = []
            val_by_col: dict[int, float] = {}
            for c_idx in sorted_cols:
                if c_idx >= len(row):
                    continue
                cell_v = row[c_idx]
                if isinstance(cell_v, bool) or not isinstance(cell_v, (int, float)):
                    continue
                fv = float(cell_v)
                if not math.isfinite(fv):
                    continue
                scaled = round(fv * scale, 2)
                pe = col_periods[c_idx][3]
                val_by_col[c_idx] = scaled
                values_list.append(
                    {
                        "end": pe,
                        "duration": "instant",
                        "val": scaled,
                        "unit": currency,
                        "locator": locator,
                        "printed_value": str(round(fv, 4)),
                    }
                )

            if not values_list:
                # Section header (e.g. "Assets", "Liabilities & Equity")
                if norm_lbl in {
                    "assets",
                    "liabilities & equity",
                    "liabilities and equity",
                    "liabilities",
                    "equity",
                }:
                    active_section = _slugify(norm_lbl)
                    active_parent_label = ""
                    raw_rows.append(
                        {
                            "concept": f"databook:bs:{active_section}:header",
                            "label": label,
                            "depth": 0,
                            "is_abstract": True,
                            "is_total": False,
                            "parent_concept": "",
                            "values": [],
                            "_indent": 0,
                            "_section": active_section,
                            "_vals": {},
                        }
                    )
                continue

            is_total = bool(_BS_TOTAL_RE.match(label)) or (is_bold and "total" in norm_lbl)
            depth = 1 if (indent == 0 or is_total) else min(3, 1 + indent)

            if depth == 1 and not is_total:
                active_parent_label = _slugify(label)
                base_concept = f"databook:bs:{active_section}:{active_parent_label}"
                parent_concept = f"databook:bs:{active_section}:header"
            elif depth > 1 and active_parent_label:
                base_concept = (
                    f"databook:bs:{active_section}:{active_parent_label}__{_slugify(label)}"
                )
                parent_concept = f"databook:bs:{active_section}:{active_parent_label}"
            else:
                base_concept = f"databook:bs:{active_section}:{_slugify(label)}"
                parent_concept = f"databook:bs:{active_section}:header"

            count = seen_concepts.get(base_concept, 0) + 1
            seen_concepts[base_concept] = count
            concept = base_concept if count == 1 else f"{base_concept}_{count}"

            raw_rows.append(
                {
                    "concept": concept,
                    "label": label,
                    "depth": depth,
                    "is_abstract": False,
                    "is_total": is_total,
                    "parent_concept": parent_concept,
                    "values": values_list,
                    "_indent": indent,
                    "_section": active_section,
                    "_vals": val_by_col,
                }
            )

        # Pass 2: Infer verified calculation edges (parent categories & Total Assets / Liabilities & Equity)
        calculations: list[dict[str, Any]] = []
        tol_base = max(scale * 0.5, 1.0)

        def _sum_ties(parent_vals: dict[int, float], child_rows: list[dict[str, Any]]) -> bool:
            if len(child_rows) < 2 or not parent_vals:
                return False
            checked = 0
            for c_idx, pval in parent_vals.items():
                if not all(c_idx in ch["_vals"] for ch in child_rows):
                    continue
                total = sum(ch["_vals"][c_idx] for ch in child_rows)
                tol = max(tol_base * len(child_rows), abs(pval) * 0.001)
                if abs(total - pval) > tol:
                    return False
                checked += 1
            return checked >= 1

        # 2a. Section totals (e.g. Total Assets = sum of depth-1 non-total rows in section)
        by_section_top: dict[str, list[dict[str, Any]]] = {}
        for item in raw_rows:
            if item["is_abstract"]:
                continue
            sec = item["_section"]
            if item["is_total"]:
                candidates = by_section_top.get(sec, [])
                if _sum_ties(item["_vals"], candidates):
                    calculations.append(
                        {
                            "parent": item["concept"],
                            "children": [
                                {"concept": ch["concept"], "weight": 1.0} for ch in candidates
                            ],
                        }
                    )
            elif item["depth"] == 1:
                by_section_top.setdefault(sec, []).append(item)

        # 2b. Category sub-items (depth == 1 parent = sum of its immediate depth > 1 children)
        for idx, item in enumerate(raw_rows):
            if item["is_abstract"] or item["is_total"] or item["depth"] != 1:
                continue
            children: list[dict[str, Any]] = []
            for nxt in raw_rows[idx + 1 :]:
                if nxt["is_abstract"] or nxt["depth"] <= 1:
                    break
                if nxt["depth"] == 2:
                    children.append(nxt)
            if _sum_ties(item["_vals"], children):
                calculations.append(
                    {
                        "parent": item["concept"],
                        "children": [{"concept": ch["concept"], "weight": 1.0} for ch in children],
                    }
                )

        if not calculations:
            return None

        clean_rows = [{k: v for k, v in r.items() if not k.startswith("_")} for r in raw_rows]
        clean_filed = sanitize_filed_date(filing_date) or latest_pe

        return {
            "schema_version": 1,
            "source_method": "databook_xlsx",
            "extractor_version": DATABOOK_TREE_EXTRACTOR_VERSION,
            "document_id": document_id,
            "source_key": source_key,
            "accession": f"databook:{document_id[:16]}",
            "form_type": "Databook",
            "form_family": "databook",
            "filing_date": clean_filed,
            "period_end": latest_pe,
            "statements": {
                "bs": {
                    "title": f"Consolidated Balance Sheet ({bs_name})",
                    "unit": currency,
                    "source_scale": float(scale),
                    "source_decimals": 1,
                    "rows": clean_rows,
                    "calculations": calculations,
                }
            },
        }
    finally:
        wb.close()


def sync_databook_statement_trees_for_company(
    company: CompanyTarget,
    store: FilingsStore,
    cas: ContentAddressedStore,
) -> int:
    """Extract Contract A Balance Sheet from the newest `.xlsx` databook for `company`."""
    rows = store.conn.execute(
        """
        SELECT document_id, title, filing_date, source_sha256, source_mime
        FROM documents
        WHERE source_key = ?
          AND (
              form_family = 'databook'
              OR LOWER(source_mime) LIKE '%spreadsheetml%'
              OR LOWER(title) LIKE '%xlsx%'
          )
        ORDER BY filing_date DESC, created_at DESC, document_id DESC
        """,
        (company.source_key,),
    ).fetchall()
    if not rows:
        return 0

    # Pick newest edition only (older editions drop/restate periods)
    doc = rows[0]
    doc_id = str(doc["document_id"])
    sha = str(doc["source_sha256"] or "")
    if not sha or not cas.has(sha):
        return 0

    existing = store.get_filing_statement_tree(doc_id)
    if existing is not None:
        ex_sha = str(existing.get("tree_sha256") or "")
        if ex_sha and cas.has(ex_sha):
            try:
                ex_tree = json.loads(cas.get_bytes(ex_sha).decode("utf-8"))
                if ex_tree.get("source_method") in _HIGHER_PRIORITY_METHODS:
                    return 0
                if ex_tree.get("extractor_version") == DATABOOK_TREE_EXTRACTOR_VERSION:
                    return 0
            except Exception:
                pass

    xlsx_bytes = cas.get_bytes(sha)
    tree = extract_databook_balance_sheet_tree(
        xlsx_bytes,
        document_id=doc_id,
        source_key=company.source_key,
        filing_date=str(doc["filing_date"] or ""),
        fy_end_month=company.fy_end_month,
    )
    if tree is None:
        return 0

    tree_bytes = json.dumps(tree, ensure_ascii=False, sort_keys=True).encode("utf-8")
    tree_sha = cas.put_bytes(tree_bytes)
    with store.transaction():
        store.put_artifact(
            source_sha256=sha,
            kind=ArtifactKind.STATEMENT_TREE,
            converter_id="databook-statement-tree",
            converter_version=DATABOOK_TREE_EXTRACTOR_VERSION,
            artifact_sha256=tree_sha,
            byte_size=len(tree_bytes),
        )
        store.upsert_filing_statement_tree(
            document_id=doc_id,
            source_key=company.source_key,
            accession=str(tree["accession"]),
            form_type=str(tree["form_type"]),
            filing_date=str(tree["filing_date"]),
            period_end=str(tree["period_end"]),
            tree_sha256=tree_sha,
            statement_kinds=sorted(tree["statements"].keys()),
        )
    return 1


__all__ = [
    "DATABOOK_TREE_EXTRACTOR_VERSION",
    "extract_databook_balance_sheet_tree",
    "sync_databook_statement_trees_for_company",
]
