"""Smaller statement payloads for conversational clients; the web and exports keep every field."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_ROW_FIELDS = ("key", "label", "section", "unit")


def compact_cell(cell: Mapping[str, Any]) -> dict[str, Any]:
    """Value plus only what qualifies it: silence means reported and verified."""
    out: dict[str, Any] = {"val": cell.get("val")}
    if cell.get("basis") not in (None, "", "reported"):
        out["basis"] = cell["basis"]
    if cell.get("verification_status") not in (None, "", "verified"):
        out["verification_status"] = cell["verification_status"]
        if cell.get("release_match"):
            out["in_release"] = cell["release_match"]["document_id"]
    return out


def compact_statements(statements: Mapping[str, Any]) -> dict[str, Any]:
    """Drop the per-section duplicate of `rows`, per-cell provenance and passing checks."""
    rows = []
    for row in [*(statements.get("rows") or []), *(statements.get("derived_rows") or [])]:
        slim = {k: row[k] for k in _ROW_FIELDS if row.get(k)}
        slim["values"] = {p: compact_cell(c) for p, c in (row.get("values") or {}).items()}
        rows.append(slim)
    ratios = [
        {
            **{k: r[k] for k in ("key", "label", "unit") if r.get(k)},
            "values": {p: c.get("val") for p, c in (r.get("values") or {}).items()},
        }
        for r in statements.get("ratios") or []
    ]
    segments = [
        {
            "title": block["title"],
            "metric": block["metric"],
            "unit": block["unit"],
            "rows": [
                {"label": r["label"], "role": r["role"], "values": r["values"]}
                for r in block["rows"]
            ],
            "does_not_tie": [p for p, c in block["checks"].items() if not c["ties"]],
            "derived_periods": [p for p, c in block["checks"].items() if c["derived"]],
        }
        for block in (statements.get("segments") or {}).get("blocks") or []
    ]
    keep = ("periodicity", "has_facts", "template", "periods", "ltm_meta", "valuation_inputs")
    withheld = statements.get("withheld") or {}
    return {
        **{k: statements[k] for k in keep if k in statements},
        "period_ends": {
            p: m.get("period_end") for p, m in (statements.get("period_meta") or {}).items()
        },
        "rows": rows,
        "ratios": ratios,
        "warnings": [
            c.get("message") for c in statements.get("checks") or [] if c.get("status") != "pass"
        ],
        **({"withheld": withheld} if withheld.get("count") else {}),
        **({"segments": segments} if segments else {}),
        "note": "Values are reported and verified unless marked; derived_periods are full year minus nine months. filings_statements returns the source document of every value.",
    }


def without_duplicate_sections(statements: Mapping[str, Any]) -> dict[str, Any]:
    """`statements` repeats every entry of `rows` grouped by section; keep one copy."""
    if not statements.get("rows"):
        return dict(statements)
    return {k: v for k, v in statements.items() if k != "statements"}
