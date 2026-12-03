"""Multi-period As-Reported financial statement stitcher and calculation tie-out engine.

Pure domain logic (zero network or DB I/O). Consumes cached `statement_tree.json` artifacts
from `sec_statements.py`, aligns rows across filings, evaluates `_cal.xml` parent-child rollup
tie-out equations, handles YTD vs. standalone quarterly Cash Flow, and computes `% of Revenue`
and `YoY %` display metadata.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from filings_library.financials import sanitize_filed_date
from filings_library.periods import iso_date_to_fiscal_period

StatementKind = Literal["pnl", "bs", "cf"]
Periodicity = Literal["annual", "quarterly", "interim"]
CashFlowMode = Literal["ytd", "standalone"]

_ANNUAL_FORMS = frozenset(
    {
        "10-K",
        "10-K/A",
        "20-F",
        "20-F/A",
        "40-F",
        "40-F/A",
        "ESEF",
        "ANNUAL REPORT",
        "APPENDIX 4E",
        "ANNUAL RESULTS",
    }
)
_QUARTERLY_FORMS = frozenset({"10-Q", "10-Q/A", "QUARTERLY REPORT"})
_INTERIM_FORMS = frozenset({"INTERIM REPORT", "HALF-YEAR REPORT", "APPENDIX 4D", "INTERIM RESULTS"})


def _classify_tree_family(tree: Mapping[str, Any]) -> str:
    """Resolve canonical form family (`annual_report`, `interim_report`, `quarterly_report`, `results_release`, `databook`, `offering`, `current_report`)."""
    ff = str(tree.get("form_family") or "").strip().lower()
    if ff in {
        "annual_report",
        "interim_report",
        "quarterly_report",
        "results_release",
        "databook",
        "offering",
        "current_report",
    }:
        return ff
    ft = str(tree.get("form_type") or "").strip().upper()
    if ft in _ANNUAL_FORMS or "ANNUAL" in ft or "4E" in ft:
        return "annual_report"
    if ft in _QUARTERLY_FORMS or "QUARTER" in ft or "10-Q" in ft:
        return "quarterly_report"
    if ft in _INTERIM_FORMS or "INTERIM" in ft or "HALF" in ft or "4D" in ft:
        return "interim_report"
    if "DATABOOK" in ft or "XLSX" in ft:
        return "databook"
    if "424B" in ft or ft in {"S-1", "F-1"}:
        return "offering"
    if "6-K" in ft or "8-K" in ft:
        return "current_report"
    if "RESULTS" in ft:
        return "results_release"
    return "other"


def _form_family_priority(family: str) -> int:
    """Higher wins when two filings cover the same (row, period) on the same or nearby date."""
    return {
        "annual_report": 4,
        "interim_report": 3,
        "quarterly_report": 3,
        "databook": 2,
        "results_release": 1,
        "offering": 0,
        "current_report": 0,
    }.get(family, 0)


_CURRENCY_SYMBOL = {
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "HKD": "HK$",
    "JPY": "¥",
    "AUD": "A$",
    "CHF": "CHF ",
    "KRW": "₩",
    "CNY": "¥",
    "RMB": "RMB ",
}

_PERIOD_ORDER_RE = re.compile(r"^(?:FY(\d{4})|(\d{4})-(Q[1-4]|H[12]))")


def _norm_label(label: str) -> str:
    return re.sub(r"\s+", " ", (label or "").strip().lower())


def _period_sort_key(pkey: str) -> tuple[int, int]:
    m = _PERIOD_ORDER_RE.match(pkey)
    if not m:
        return (0, 0)
    if m.group(1):
        return (int(m.group(1)), 5)
    yr = int(m.group(2))
    sub = m.group(3)
    ord_map = {"Q1": 1, "Q2": 2, "H1": 2, "Q3": 3, "Q4": 4, "H2": 4}
    return (yr, ord_map.get(sub, 0))


def _prior_year_period(pkey: str) -> str | None:
    if pkey.startswith("FY") and pkey[2:].isdigit():
        return f"FY{int(pkey[2:]) - 1}"
    m = re.match(r"^(\d{4})-(Q[1-4]|H[12])(.*)$", pkey)
    if m:
        return f"{int(m.group(1)) - 1}-{m.group(2)}{m.group(3)}"
    return None


def _parse_canonical_fy_fp(canonical: str) -> tuple[int, str] | None:
    m = re.match(r"^(\d{4})(FY|Q[1-4]|H[12])$", canonical)
    if not m:
        return None
    return int(m.group(1)), m.group(2)


def _format_scale_label(unit: str, max_abs_val: float) -> str:
    sym = _CURRENCY_SYMBOL.get(unit.upper(), f"{unit} " if unit else "")
    if max_abs_val >= 1_000_000:
        return f"{sym.strip()} in millions" if sym.strip() else "In millions"
    if max_abs_val >= 1_000:
        return f"{sym.strip()} in thousands" if sym.strip() else "In thousands"
    return f"In {unit}" if unit else ""


def _value_period_label(
    *,
    statement: StatementKind,
    periodicity: Periodicity,
    cf_mode: CashFlowMode,
    form_type: str,
    form_family: str = "",
    end: str,
    duration: str,
    fy_end_month: int,
    period_scheme: str,
) -> tuple[str, str] | None:
    """Return `(period_key, effective_duration)` if value belongs in this view, else `None`."""
    if not end or len(end) < 10:
        return None

    fam = form_family or _classify_tree_family({"form_type": form_type})
    is_annual_form = fam == "annual_report" or form_type in _ANNUAL_FORMS
    is_results_release = fam == "results_release"
    is_databook = fam == "databook"
    is_offering_or_current = fam in {"offering", "current_report"}
    is_sec_10q = form_type in {"10-Q", "10-Q/A"}

    if periodicity == "annual":
        if statement in ("pnl", "cf"):
            if duration != "12M" or not (
                is_annual_form or is_results_release or is_databook or is_offering_or_current
            ):
                return None
            canonical = iso_date_to_fiscal_period(
                end,
                form_family="annual_report",
                fy_end_month=fy_end_month,
                period_scheme=period_scheme,
            )
            parsed = _parse_canonical_fy_fp(canonical or "")
            if parsed is None:
                return None
            return f"FY{parsed[0]}", "12M"
        # Balance sheet annual: instant from annual report, results release, or databook at FY end
        if duration != "instant":
            return None
        if not (is_annual_form or is_results_release or is_databook):
            # Also allow comparative FY-end column printed inside an interim/quarterly report
            try:
                end_month = int(end[5:7])
            except ValueError:
                return None
            if end_month != fy_end_month:
                return None
        elif is_databook or is_results_release:
            try:
                end_month = int(end[5:7])
            except ValueError:
                return None
            if end_month != fy_end_month:
                return None
        canonical = iso_date_to_fiscal_period(
            end,
            form_family="annual_report",
            fy_end_month=fy_end_month,
            period_scheme=period_scheme,
        )
        parsed = _parse_canonical_fy_fp(canonical or "")
        if parsed is None:
            return None
        return f"FY{parsed[0]}", "instant"

    # Interim (half-year + annual) view
    if periodicity == "interim":
        if statement == "bs":
            if duration != "instant":
                return None
            try:
                end_month = int(end[5:7])
            except ValueError:
                return None
            is_fy = end_month == fy_end_month
            canonical = iso_date_to_fiscal_period(
                end,
                form_family="annual_report" if is_fy else "interim_report",
                fy_end_month=fy_end_month,
                period_scheme=period_scheme,
            )
            parsed = _parse_canonical_fy_fp(canonical or "")
            if parsed is None:
                return None
            fy, fp = parsed
            if is_fy or fp == "FY":
                return f"FY{fy}", "instant"
            if fp in ("H1", "Q2"):
                return f"{fy}-H1", "instant"
            return f"{fy}-{fp}", "instant"
        if duration == "12M":
            canonical = iso_date_to_fiscal_period(
                end,
                form_family="annual_report",
                fy_end_month=fy_end_month,
                period_scheme=period_scheme,
            )
            parsed = _parse_canonical_fy_fp(canonical or "")
            return (f"FY{parsed[0]}", "12M") if parsed else None
        if duration == "6M":
            canonical = iso_date_to_fiscal_period(
                end,
                form_family="interim_report",
                fy_end_month=fy_end_month,
                period_scheme=period_scheme,
            )
            parsed = _parse_canonical_fy_fp(canonical or "")
            return (f"{parsed[0]}-H1 (6M)", "6M") if parsed else None
        if duration == "9M":
            canonical = iso_date_to_fiscal_period(
                end,
                form_family="quarterly_report",
                fy_end_month=fy_end_month,
                period_scheme=period_scheme,
            )
            parsed = _parse_canonical_fy_fp(canonical or "")
            return (f"{parsed[0]}-Q3 (9M YTD)", "9M") if parsed else None
        return None

    # Quarterly view (also surfaces 6M H1 and 9M YTD for non-10-Q interim/quarterly filers)
    if statement == "bs":
        if duration != "instant":
            return None
        ff = (
            "annual_report"
            if is_annual_form
            else ("interim_report" if fam == "interim_report" else "quarterly_report")
        )
        canonical = iso_date_to_fiscal_period(
            end,
            form_family=ff,
            fy_end_month=fy_end_month,
            period_scheme=period_scheme,
        )
        parsed = _parse_canonical_fy_fp(canonical or "")
        if parsed is None:
            return None
        fy, fp = parsed
        if fp == "FY":
            fp = "Q4"
        return f"{fy}-{fp}", "instant"

    if statement == "pnl":
        if duration == "3M":
            canonical = iso_date_to_fiscal_period(
                end,
                form_family="quarterly_report",
                fy_end_month=fy_end_month,
                period_scheme=period_scheme,
            )
            parsed = _parse_canonical_fy_fp(canonical or "")
            if parsed is None:
                return None
            fy, fp = parsed
            if fp == "FY":
                return None
            return f"{fy}-{fp}", "3M"
        if not is_sec_10q and duration == "6M":
            canonical = iso_date_to_fiscal_period(
                end,
                form_family="interim_report",
                fy_end_month=fy_end_month,
                period_scheme=period_scheme,
            )
            parsed = _parse_canonical_fy_fp(canonical or "")
            if parsed is None:
                return None
            return f"{parsed[0]}-H1 (6M)", "6M"
        if not is_sec_10q and duration == "9M":
            canonical = iso_date_to_fiscal_period(
                end,
                form_family="quarterly_report",
                fy_end_month=fy_end_month,
                period_scheme=period_scheme,
            )
            parsed = _parse_canonical_fy_fp(canonical or "")
            if parsed is None:
                return None
            return f"{parsed[0]}-Q3 (9M YTD)", "9M"
        return None

    # Cash Flow quarterly / interim
    if is_annual_form:
        return None
    ff_cf = "interim_report" if (not is_sec_10q and duration == "6M") else "quarterly_report"
    canonical = iso_date_to_fiscal_period(
        end,
        form_family=ff_cf,
        fy_end_month=fy_end_month,
        period_scheme=period_scheme,
    )
    parsed = _parse_canonical_fy_fp(canonical or "")
    if parsed is None:
        return None
    fy, fp = parsed
    if fp == "FY":
        return None

    if cf_mode == "ytd" or not is_sec_10q:
        if fp == "Q1" and duration == "3M":
            return f"{fy}-Q1 (3M)", "3M"
        if fp == "H1" and duration == "6M":
            return f"{fy}-H1 (6M)", "6M"
        if fp == "Q2" and duration == "6M":
            return f"{fy}-Q2 (6M YTD)", "6M"
        if fp == "Q3" and duration == "9M":
            return f"{fy}-Q3 (9M YTD)", "9M"
        return None

    # Standalone CF mode: handled separately in stitcher using raw 3M/6M/9M slots
    if duration in ("3M", "6M", "9M"):
        return f"{fy}-{fp}", duration
    return None


def _is_revenue_row(row: Mapping[str, Any]) -> bool:
    if row.get("is_abstract") or row.get("is_per_share") or row.get("is_shares"):
        return False
    concept = str(row.get("concept") or "").lower()
    label = _norm_label(str(row.get("label") or ""))
    if "revenue" in concept or "salesrevenue" in concept:
        return True
    return label in (
        "net sales",
        "total net sales",
        "revenue",
        "revenues",
        "total revenue",
        "total revenues",
        "net revenue",
        "net revenues",
        "total operating income",
        "operating income",
        "net banking income",
        "total income",
        "net operating income",
    )


def stitch_as_reported_statement(
    trees: Sequence[Mapping[str, Any]],
    *,
    statement: StatementKind,
    periodicity: Periodicity = "annual",
    cf_mode: CashFlowMode = "ytd",
    fy_end_month: int = 12,
    period_scheme: str = "calendar-q",
    max_periods: int = 8,
) -> dict[str, Any]:
    """Stitch multiple filing `statement_tree.json` dicts into one multi-period statement table."""
    # Filter trees that contain the requested statement and sort newest first
    matching_trees = [
        t
        for t in trees
        if isinstance(t.get("statements"), Mapping) and statement in t["statements"]
    ]
    available_statements = sorted(
        {
            k
            for t in trees
            if isinstance(t.get("statements"), Mapping)
            for k in t["statements"]
            if k in ("pnl", "bs", "cf")
        }
    )
    if not matching_trees:
        return {
            "statement": statement,
            "title": "",
            "periodicity": periodicity,
            "cf_mode": cf_mode,
            "has_as_reported": bool(available_statements),
            "available_statements": available_statements,
            "unit": "",
            "scale_label": "",
            "periods": [],
            "period_meta": {},
            "rows": [],
            "checks": [],
        }

    def _tree_sort_key(t: Mapping[str, Any]) -> tuple[str, int, str]:
        pe = sanitize_filed_date(str(t.get("period_end") or ""))
        fd = sanitize_filed_date(str(t.get("filing_date") or ""))
        fam = _classify_tree_family(t)
        prio = _form_family_priority(fam)
        if periodicity == "annual" and fam == "annual_report":
            prio += 2
        return (pe, prio, fd)

    ordered_trees = sorted(matching_trees, key=_tree_sort_key, reverse=True)
    # Anchor row hierarchy on newest matching form family when available
    anchor_tree = ordered_trees[0]
    if periodicity == "annual":
        for t in ordered_trees:
            if _classify_tree_family(t) == "annual_report":
                anchor_tree = t
                break
    elif periodicity == "quarterly":
        matched_q_anchor = False
        for t in ordered_trees:
            if _classify_tree_family(t) in ("quarterly_report", "interim_report"):
                anchor_tree = t
                matched_q_anchor = True
                break
        if not matched_q_anchor:
            for t in ordered_trees:
                if _classify_tree_family(t) == "databook":
                    anchor_tree = t
                    break

    def _tree_taxonomy(t: Mapping[str, Any]) -> str:
        method = str(t.get("source_method") or "").strip().lower()
        if method == "databook_xlsx":
            return "databook"
        if method == "pdf_layout":
            return "pdf"
        if method == "sec_html_table":
            return "html"
        if method in ("sec_xbrl", "esef_xbrl"):
            return "xbrl"
        stmt_rows = (t.get("statements") or {}).get(statement, {}).get("rows") or ()
        for sr in stmt_rows:
            c = str(sr.get("concept") or "")
            if c.startswith("databook:"):
                return "databook"
            if c.startswith("pdf:"):
                return "pdf"
            if c.startswith("html:"):
                return "html"
            if c:
                return "xbrl"
        return "xbrl"

    anchor_taxonomy = _tree_taxonomy(anchor_tree)

    anchor_stmt = anchor_tree["statements"][statement]
    title = str(anchor_stmt.get("title") or "")
    dominant_unit = str(anchor_stmt.get("unit") or "")
    if not dominant_unit:
        # Fallback unit from sibling statements on the same or any matching tree
        for t in ordered_trees:
            stmts_map = t.get("statements") or {}
            for s_block in stmts_map.values():
                u = str(s_block.get("unit") or "").strip() if isinstance(s_block, Mapping) else ""
                if u:
                    dominant_unit = u
                    break
            if dominant_unit:
                break

    # Build canonical row slots anchored on `anchor_stmt["rows"]`
    rows_out: list[dict[str, Any]] = []
    idx_by_concept: dict[str, int] = {}
    idx_by_label_parent: dict[tuple[str, str], int] = {}
    # Unique normalized label -> row_idx (None if ambiguous/repeated under different parents)
    idx_by_unique_label: dict[str, int | None] = {}

    def _register_unique_label(norm_lbl: str, row_index: int) -> None:
        if not norm_lbl:
            return
        if norm_lbl not in idx_by_unique_label:
            idx_by_unique_label[norm_lbl] = row_index
        elif idx_by_unique_label[norm_lbl] != row_index:
            idx_by_unique_label[norm_lbl] = None

    for r in anchor_stmt.get("rows") or ():
        concept = str(r.get("concept") or "")
        label = str(r.get("label") or concept)
        parent = str(r.get("parent_concept") or "")
        row_obj = {
            "concept": concept,
            "label": label,
            "depth": int(r.get("depth") or 0),
            "is_abstract": bool(r.get("is_abstract")),
            "is_total": bool(r.get("is_total")),
            "is_per_share": False,
            "is_shares": False,
            "parent_concept": parent,
            "values": {},
        }
        row_idx = len(rows_out)
        rows_out.append(row_obj)
        if concept and concept not in idx_by_concept:
            idx_by_concept[concept] = row_idx
        nlbl = _norm_label(label)
        lp = (nlbl, parent)
        if lp not in idx_by_label_parent:
            idx_by_label_parent[lp] = row_idx
        if not row_obj["is_abstract"]:
            _register_unique_label(nlbl, row_idx)

    # Collect candidate cells per (period_key, doc_id) so each period column is owned by a
    # single coherent filing (highest-ranked filing achieving >= 80% of best cell coverage).
    # For quarterly CF standalone mode, also accumulate raw (fy, fp, dur) per row_idx.
    period_doc_candidates: dict[str, dict[str, dict[str, Any]]] = {}
    cf_ytd_slots: dict[tuple[int, int, str, str], tuple[tuple[int, str, str], dict[str, Any]]] = {}
    period_meta_map: dict[str, dict[str, Any]] = {}
    calcs_by_period: dict[str, list[dict[str, Any]]] = {}
    calcs_rank_by_period: dict[str, tuple[int, str]] = {}
    calcs_by_doc: dict[str, list[dict[str, Any]]] = {}
    precision_by_doc: dict[str, float | None] = {}
    precision_by_period: dict[str, float | None] = {}

    for tree in ordered_trees:
        stmt_block = tree["statements"][statement]
        tree_tax = _tree_taxonomy(tree)
        if periodicity == "quarterly" and tree_tax != anchor_taxonomy:
            continue
        form_type = str(tree.get("form_type") or "")
        form_family = _classify_tree_family(tree)
        fam_prio = _form_family_priority(form_family)
        filing_date = sanitize_filed_date(str(tree.get("filing_date") or ""))
        filing_period_end = str(tree.get("period_end") or "").strip()[:10] or None
        doc_id = str(tree.get("document_id") or "")
        tree_calcs = stmt_block.get("calculations") or []
        stmt_source_scale = stmt_block.get("source_scale")
        stmt_scale_int = (
            int(stmt_source_scale)
            if isinstance(stmt_source_scale, (int, float)) and stmt_source_scale > 0
            else None
        )
        stmt_source_decimals = int(stmt_block.get("source_decimals") or 0)
        stmt_precision: float | None = None
        if isinstance(stmt_source_scale, (int, float)) and stmt_source_scale > 0:
            stmt_precision = (
                float(stmt_source_scale) * (10.0 ** (-max(0, stmt_source_decimals))) / 2.0
            )
        if doc_id and tree_calcs and doc_id not in calcs_by_doc:
            calcs_by_doc[doc_id] = list(tree_calcs)
            precision_by_doc[doc_id] = stmt_precision

        tree_matched_indices: set[int] = set()
        for r in stmt_block.get("rows") or ():
            if r.get("is_abstract"):
                continue
            concept = str(r.get("concept") or "")
            label = str(r.get("label") or concept)
            parent = str(r.get("parent_concept") or "")
            vals = r.get("values") or ()
            if not vals:
                continue

            nlbl = _norm_label(label)
            matched_idx: int | None = idx_by_concept.get(concept)
            if matched_idx is None:
                matched_idx = idx_by_label_parent.get((nlbl, parent))
            if matched_idx is None:
                # Cross-year extension rename with identical unique English label
                # (e.g. ext:MargineDiInteresse -> isp:NetInterestMargin with differing parent_concept).
                # Only match when the label is unambiguous and unused in the current tree.
                cand_idx = idx_by_unique_label.get(nlbl)
                if cand_idx is not None and cand_idx not in tree_matched_indices:
                    matched_idx = cand_idx

            matched_entries: list[tuple[str, str, dict[str, Any]]] = []
            for v in vals:
                val_num = v.get("val")
                if not isinstance(val_num, (int, float)) or not math.isfinite(val_num):
                    continue
                end = str(v.get("end") or "").strip()[:10]
                dur = str(v.get("duration") or "")
                mapped = _value_period_label(
                    statement=statement,
                    periodicity=periodicity,
                    cf_mode=cf_mode,
                    form_type=form_type,
                    form_family=form_family,
                    end=end,
                    duration=dur,
                    fy_end_month=fy_end_month,
                    period_scheme=period_scheme,
                )
                if mapped is None:
                    continue
                pkey, eff_dur = mapped
                matched_entries.append((pkey, eff_dur, v))

            if not matched_entries:
                continue

            if matched_idx is None:
                # Append retired historical row cleanly
                row_obj = {
                    "concept": concept,
                    "label": label,
                    "depth": int(r.get("depth") or 1),
                    "is_abstract": False,
                    "is_total": bool(r.get("is_total")),
                    "is_per_share": False,
                    "is_shares": False,
                    "parent_concept": parent,
                    "values": {},
                }
                matched_idx = len(rows_out)
                rows_out.append(row_obj)
                if concept:
                    idx_by_concept[concept] = matched_idx
                idx_by_label_parent[(nlbl, parent)] = matched_idx
                _register_unique_label(nlbl, matched_idx)

            tree_matched_indices.add(matched_idx)

            for pkey, eff_dur, v in matched_entries:
                unit = str(v.get("unit") or dominant_unit)
                end = str(v.get("end") or "").strip()[:10]
                loc = str(v.get("locator") or "").strip() or None
                printed_val = str(v.get("printed_value") or "").strip() or None
                fact_id = str(v.get("fact_id") or "").strip() or None
                context_ref = str(v.get("context_ref") or "").strip() or None
                is_comp = bool(filing_period_end and end and filing_period_end > end)
                rank = (fam_prio, filing_date, end)

                if statement == "cf" and periodicity == "quarterly" and cf_mode == "standalone":
                    # Store raw (fy, fp, eff_dur) for standalone derivation
                    m_q = re.match(r"^(\d{4})-(Q[1-4])$", pkey)
                    if m_q:
                        fy_i = int(m_q.group(1))
                        fp_s = m_q.group(2)
                        slot_k = (matched_idx, fy_i, fp_s, eff_dur)
                        prev_slot = cf_ytd_slots.get(slot_k)
                        if prev_slot is None or rank > prev_slot[0]:
                            cf_ytd_slots[slot_k] = (
                                rank,
                                {
                                    "val": float(v["val"]),
                                    "unit": unit,
                                    "document_id": doc_id or None,
                                    "locator": loc,
                                    "printed_value": printed_val,
                                    "source_scale": stmt_scale_int,
                                    "end": end,
                                    "duration": eff_dur,
                                    "form_type": form_type or None,
                                    "filing_date": filing_date or None,
                                    "filing_period_end": filing_period_end,
                                },
                            )
                    continue

                cand_key = doc_id or f"__anon_{form_type}_{filing_date}"
                docs_for_p = period_doc_candidates.setdefault(pkey, {})
                cand = docs_for_p.get(cand_key)
                pm_rank = (fam_prio, filing_date)
                if cand is None:
                    cand = {
                        "rank": pm_rank,
                        "taxonomy": tree_tax,
                        "cells": {},
                        "cell_end": {},
                        "meta": {
                            "label": pkey,
                            "period_end": end,
                            "duration": eff_dur,
                            "form_type": form_type,
                            "document_id": doc_id or None,
                            "tie_out": None,
                            "_filed": filing_date,
                            "_prio": fam_prio,
                        },
                        "calcs": list(tree_calcs) if tree_calcs else [],
                        "precision": stmt_precision,
                    }
                    docs_for_p[cand_key] = cand
                prev_end = cand["cell_end"].get(matched_idx, "")
                if matched_idx not in cand["cells"] or end >= prev_end:
                    cand["cell_end"][matched_idx] = end
                    cand["cells"][matched_idx] = {
                        "val": float(v["val"]),
                        "unit": unit,
                        "document_id": doc_id or None,
                        "locator": loc,
                        "fact_id": fact_id,
                        "context_ref": context_ref,
                        "printed_value": printed_val,
                        "source_scale": stmt_scale_int,
                        "form_type": form_type or None,
                        "filing_date": filing_date or None,
                        "filing_period_end": filing_period_end,
                        "end": end,
                        "duration": eff_dur,
                        "derived": False,
                        "pct_of_rev": None,
                        "yoy_pct": None,
                        "tie_out": None,
                        "sources": (
                            [
                                {
                                    "document_id": doc_id,
                                    "locator": loc,
                                    "fact_id": fact_id,
                                    "printed_value": printed_val,
                                    "source_scale": stmt_scale_int,
                                    "form_type": form_type or None,
                                    "filing_date": filing_date or None,
                                    "end": end,
                                    "operator": "+",
                                    "is_comparative": is_comp,
                                }
                            ]
                            if doc_id
                            else []
                        ),
                    }
                    if end > str(cand["meta"].get("period_end") or ""):
                        cand["meta"]["period_end"] = end

    # Resolve single-filing coverage-based owner (V2) per period column:
    # highest-ranked filing with >= 80% of the widest cell coverage for that period.
    # In quarterly mode, prefer candidates sharing the anchor tree's taxonomy so an
    # annual ESEF/XBRL filing cannot steal Q4 from a databook/PDF quarterly series
    # and split every row into an incompatible checkerboard.
    for pkey, docs_for_p in period_doc_candidates.items():
        if not docs_for_p:
            continue
        pool = list(docs_for_p.values())
        if periodicity == "quarterly":
            coherent = [c for c in pool if c.get("taxonomy") == anchor_taxonomy]
            if coherent:
                pool = coherent
        # Prevent offering prospectuses (form_family priority 0) from using the 80%
        # row-count gate to disqualify post-IPO periodic reports (priority >= 3).
        if any(c["rank"][0] >= 3 and len(c["cells"]) >= 4 for c in pool):
            non_offering = [c for c in pool if c["rank"][0] > 0]
            if non_offering:
                pool = non_offering
        max_cells = max(len(c["cells"]) for c in pool)
        min_required = max(1, math.ceil(0.80 * max_cells))
        eligible = [c for c in pool if len(c["cells"]) >= min_required]
        winner = max(eligible, key=lambda c: (c["rank"], len(c["cells"])))
        for row_idx, cell_obj in winner["cells"].items():
            rows_out[row_idx]["values"][pkey] = cell_obj
        period_meta_map[pkey] = winner["meta"]
        if winner["calcs"]:
            calcs_rank_by_period[pkey] = winner["rank"]
            calcs_by_period[pkey] = winner["calcs"]
            precision_by_period[pkey] = winner["precision"]

    # Derive standalone Q1/Q2/Q3 Cash Flow when cf_mode == "standalone"
    if statement == "cf" and periodicity == "quarterly" and cf_mode == "standalone":
        row_years = {(r_i, fy_i) for (r_i, fy_i, _fp, _dur) in cf_ytd_slots}
        for r_i, fy_i in sorted(row_years):
            q1 = cf_ytd_slots.get((r_i, fy_i, "Q1", "3M"))
            q2_3m = cf_ytd_slots.get((r_i, fy_i, "Q2", "3M"))
            q2_6m = cf_ytd_slots.get((r_i, fy_i, "Q2", "6M"))
            q3_3m = cf_ytd_slots.get((r_i, fy_i, "Q3", "3M"))
            q3_9m = cf_ytd_slots.get((r_i, fy_i, "Q3", "9M"))

            def _emit_cf(
                pkey: str,
                cell: dict[str, Any],
                derived: bool,
                components: list[dict[str, Any]] | None = None,
            ) -> None:
                emitted: dict[str, Any] = {
                    "val": round(float(cell["val"]), 6),
                    "unit": cell["unit"],
                    "document_id": cell["document_id"],
                    "locator": cell.get("locator"),
                    "printed_value": None if derived else cell.get("printed_value"),
                    "source_scale": cell.get("source_scale"),
                    "form_type": cell.get("form_type"),
                    "filing_date": cell.get("filing_date"),
                    "filing_period_end": cell.get("filing_period_end"),
                    "end": cell["end"],
                    "duration": "3M",
                    "derived": derived,
                    "pct_of_rev": None,
                    "yoy_pct": None,
                    "tie_out": None,
                }
                if components:
                    emitted["components"] = components
                    emitted["sources"] = [
                        {
                            "document_id": c["document_id"],
                            "locator": c.get("locator"),
                            "fact_id": c.get("fact_id"),
                            "printed_value": c.get("printed_value"),
                            "source_scale": c.get("source_scale"),
                            "form_type": c.get("form_type"),
                            "filing_date": c.get("filing_date"),
                            "end": c.get("end"),
                            "operator": c.get("operator", "+"),
                            "is_comparative": bool(
                                c.get("filing_period_end")
                                and c.get("end")
                                and str(c["filing_period_end"]) > str(c["end"])
                            ),
                        }
                        for c in components
                        if c.get("document_id")
                    ]
                elif cell.get("document_id"):
                    emitted["sources"] = [
                        {
                            "document_id": cell["document_id"],
                            "locator": cell.get("locator"),
                            "fact_id": cell.get("fact_id"),
                            "printed_value": cell.get("printed_value"),
                            "source_scale": cell.get("source_scale"),
                            "form_type": cell.get("form_type"),
                            "filing_date": cell.get("filing_date"),
                            "end": cell.get("end"),
                            "operator": "+",
                            "is_comparative": bool(
                                cell.get("filing_period_end")
                                and cell.get("end")
                                and str(cell["filing_period_end"]) > str(cell["end"])
                            ),
                        }
                    ]
                else:
                    emitted["sources"] = []
                rows_out[r_i]["values"][pkey] = emitted
                prev_pm = period_meta_map.get(pkey)
                if prev_pm is None or str(cell.get("filing_date") or "") > str(
                    prev_pm.get("_filed") or ""
                ):
                    period_meta_map[pkey] = {
                        "label": pkey,
                        "period_end": cell["end"],
                        "duration": "3M",
                        "form_type": cell.get("form_type") or "",
                        "document_id": cell["document_id"],
                        "tie_out": None,
                        "_filed": cell.get("filing_date") or "",
                    }

            def _cf_comp(label_s: str, c: dict[str, Any], op: str) -> dict[str, Any]:
                return {
                    "label": label_s,
                    "val": round(float(c["val"]), 6),
                    "unit": c["unit"],
                    "document_id": c["document_id"],
                    "locator": c.get("locator"),
                    "printed_value": c.get("printed_value"),
                    "source_scale": c.get("source_scale"),
                    "form_type": c.get("form_type"),
                    "filing_date": c.get("filing_date"),
                    "filing_period_end": c.get("filing_period_end"),
                    "end": c["end"],
                    "operator": op,
                }

            if q1 is not None:
                _emit_cf(f"{fy_i}-Q1", q1[1], derived=False)
            if q2_3m is not None:
                _emit_cf(f"{fy_i}-Q2", q2_3m[1], derived=False)
            elif q2_6m is not None and q1 is not None and q2_6m[1]["unit"] == q1[1]["unit"]:
                _emit_cf(
                    f"{fy_i}-Q2",
                    {**q2_6m[1], "val": q2_6m[1]["val"] - q1[1]["val"]},
                    derived=True,
                    components=[
                        _cf_comp(f"{fy_i}-Q2 (6M)", q2_6m[1], "+"),
                        _cf_comp(f"{fy_i}-Q1 (3M)", q1[1], "-"),
                    ],
                )
            if q3_3m is not None:
                _emit_cf(f"{fy_i}-Q3", q3_3m[1], derived=False)
            elif q3_9m is not None and q2_6m is not None and q3_9m[1]["unit"] == q2_6m[1]["unit"]:
                _emit_cf(
                    f"{fy_i}-Q3",
                    {**q3_9m[1], "val": q3_9m[1]["val"] - q2_6m[1]["val"]},
                    derived=True,
                    components=[
                        _cf_comp(f"{fy_i}-Q3 (9M)", q3_9m[1], "+"),
                        _cf_comp(f"{fy_i}-Q2 (6M)", q2_6m[1], "-"),
                    ],
                )

    # Prune sparse "ghost" columns (< 25% of widest column's populated cells when widest >= 4)
    col_counts = {
        p: sum(1 for r in rows_out if not r["is_abstract"] and p in r["values"])
        for p in period_meta_map
    }
    widest_col = max(col_counts.values()) if col_counts else 0
    if widest_col >= 4:
        min_col_cells = max(2, int(widest_col * 0.25))
        kept_period_keys = [p for p, cnt in col_counts.items() if cnt >= min_col_cells]
    else:
        kept_period_keys = list(period_meta_map.keys())

    # Suppress annual-only Balance Sheets in quarterly mode: do not relabel FY-only
    # filings as Q4 when zero Q1/Q2/Q3/H1 interim periods exist.
    if statement == "bs" and periodicity == "quarterly":
        has_non_q4 = any(not re.search(r"-Q4\b", p) for p in kept_period_keys)
        if not has_non_q4:
            kept_period_keys = []

    # Select top max_periods newest first
    all_periods = sorted(kept_period_keys, key=_period_sort_key, reverse=True)
    selected_periods = all_periods[: max(1, int(max_periods))]

    # Filter row values to selected periods, infer per-share/shares flags, and drop empty non-abstract rows
    cleaned_rows: list[dict[str, Any]] = []
    max_abs_monetary = 0.0
    for row in rows_out:
        if row["is_abstract"]:
            cleaned_rows.append({k: v for k, v in row.items() if k != "parent_concept"})
            continue
        vals = {p: row["values"][p] for p in selected_periods if p in row["values"]}
        if not vals:
            continue
        units_seen = {str(c.get("unit") or "") for c in vals.values()}
        is_per_share = any("/shares" in u.lower() for u in units_seen)
        is_shares = (not is_per_share) and all(u.lower() == "shares" for u in units_seen if u)
        if not is_per_share and not is_shares:
            for c in vals.values():
                max_abs_monetary = max(max_abs_monetary, abs(float(c["val"])))
        cleaned_rows.append(
            {
                "concept": row["concept"],
                "label": row["label"],
                "depth": row["depth"],
                "is_abstract": False,
                "is_total": row["is_total"],
                "is_per_share": is_per_share,
                "is_shares": is_shares,
                "values": vals,
            }
        )

    # Prune trailing abstract headers that have no non-abstract rows beneath them
    pruned_rows: list[dict[str, Any]] = []
    for idx, row in enumerate(cleaned_rows):
        if not row["is_abstract"]:
            pruned_rows.append(row)
            continue
        has_data_below = False
        for nxt in cleaned_rows[idx + 1 :]:
            if nxt["is_abstract"] and nxt["depth"] <= row["depth"]:
                break
            if not nxt["is_abstract"]:
                has_data_below = True
                break
        if has_data_below:
            pruned_rows.append(row)

    # Compute YoY % and P&L % of Revenue
    rev_by_period: dict[str, float] = {}
    if statement == "pnl":
        for row in pruned_rows:
            if _is_revenue_row(row):
                for p, c in row["values"].items():
                    if abs(float(c["val"])) > 0:
                        rev_by_period[p] = float(c["val"])
                break

    for row in pruned_rows:
        if row["is_abstract"]:
            continue
        vals = row["values"]
        for p in selected_periods:
            cell = vals.get(p)
            if cell is None:
                continue
            if statement == "pnl" and not row["is_per_share"] and not row["is_shares"]:
                rev = rev_by_period.get(p)
                if rev and abs(rev) > 0:
                    cell["pct_of_rev"] = round((float(cell["val"]) / rev) * 100.0, 1)
            prior_p = _prior_year_period(p)
            if prior_p and prior_p in vals:
                prev_v = float(vals[prior_p]["val"])
                if abs(prev_v) > 0:
                    cell["yoy_pct"] = round(
                        ((float(cell["val"]) - prev_v) / abs(prev_v)) * 100.0, 1
                    )

    # Evaluate _cal.xml calculation tie-out checks per period
    row_by_concept = {
        str(r["concept"]): r for r in pruned_rows if not r["is_abstract"] and r.get("concept")
    }
    anchor_calcs = anchor_stmt.get("calculations") or []
    checks: list[dict[str, Any]] = []

    for p in selected_periods:
        period_doc = str(period_meta_map.get(p, {}).get("document_id") or "")
        period_calcs = calcs_by_doc.get(period_doc) or calcs_by_period.get(p) or anchor_calcs
        p_statuses: list[str] = []
        for calc in period_calcs:
            parent_c = str(calc.get("parent") or "")
            parent_row = row_by_concept.get(parent_c)
            if parent_row is None or p not in parent_row["values"]:
                continue
            parent_cell = parent_row["values"][p]
            # Prefer the exact filing's calc definition that owns this parent cell when available
            cell_doc = str(parent_cell.get("document_id") or "")
            active_calc = calc
            if cell_doc and cell_doc != period_doc and cell_doc in calcs_by_doc:
                for alt in calcs_by_doc[cell_doc]:
                    if str(alt.get("parent") or "") == parent_c:
                        active_calc = alt
                        break
            actual = float(parent_cell["val"])
            children = active_calc.get("children") or ()
            if not children:
                continue
            expected = 0.0
            matched_children = 0
            for ch in children:
                ch_c = str(ch.get("concept") or "")
                w = float(ch.get("weight") or 1.0)
                ch_row = row_by_concept.get(ch_c)
                if ch_row is not None and p in ch_row["values"]:
                    expected += w * float(ch_row["values"][p]["val"])
                    matched_children += 1
            # Require complete child coverage so retired/renamed historical lines never trigger false warns
            if matched_children < len(children):
                continue
            p_prec = (
                precision_by_doc.get(cell_doc)
                if cell_doc in precision_by_doc
                else precision_by_period.get(p)
            )
            if p_prec is not None and p_prec > 0:
                tol = max(p_prec * max(2, len(children)), abs(actual) * 0.001)
            else:
                tol = max(1_000_000.0, abs(actual) * 0.005)
            diff = round(actual - expected, 2)
            status = "pass" if abs(diff) <= tol else "warn"
            parent_cell["tie_out"] = status
            p_statuses.append(status)
            checks.append(
                {
                    "period": p,
                    "parent_concept": parent_c,
                    "parent_label": str(parent_row.get("label") or parent_c),
                    "status": status,
                    "expected": round(expected, 2),
                    "actual": round(actual, 2),
                    "diff": diff,
                }
            )
        if p in period_meta_map:
            if "warn" in p_statuses:
                period_meta_map[p]["tie_out"] = "warn"
            elif "pass" in p_statuses:
                period_meta_map[p]["tie_out"] = "pass"

    final_period_meta = {
        p: {k: v for k, v in period_meta_map[p].items() if not k.startswith("_")}
        for p in selected_periods
        if p in period_meta_map
    }

    return {
        "statement": statement,
        "title": title,
        "periodicity": periodicity,
        "cf_mode": cf_mode,
        "has_as_reported": bool(selected_periods and pruned_rows),
        "available_statements": available_statements,
        "unit": dominant_unit,
        "scale_label": _format_scale_label(dominant_unit, max_abs_monetary),
        "periods": selected_periods,
        "period_meta": final_period_meta,
        "rows": pruned_rows,
        "checks": checks,
    }


__all__ = [
    "CashFlowMode",
    "Periodicity",
    "StatementKind",
    "stitch_as_reported_statement",
]
