"""Shared deterministic calculation tie-out & canonical subtotal-family engine.

Used by both `pdf_statements.py` and `html_statements.py` so stack-reduction rollups,
expense-magnitude (`-1.0`) weights, signed Balance Sheet identities, and cross-filing
subtotal-family concept normalization stay in one tested place.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from filings_library.printed_numbers import source_precision

_SLUG_RE = re.compile(r"[^a-z0-9]+")

_CASBE_PREFIX_RE = re.compile(
    r"^(?:(?:(?:i|ii|iii|iv|v|vi|vii|viii|ix|x)\.\s*)|(?:\(\d+\)\s*)|(?:\d+\.\s*)|(?:(?:including|add|less)\s*:\s*))+",
    re.IGNORECASE,
)

EXPENSE_MAGNITUDE_RE = re.compile(
    r"^(?:cost\s+of\s+(?:sales|revenues?)|total\s+operating\s+expenses"
    r"|selling(?:,\s*general)?\s+and\s+(?:administrative|marketing)\s+expenses"
    r"|research\s+and\s+development\s+expenses|general\s+and\s+administrative\s+expenses"
    r"|operating\s+expenses|interest\s+expenses?|commission\s+expenses?"
    r"|finance\s+(?:expenses|costs)|other\s+expenses|compulsory\s+contributions"
    r"|restructuring\s+expenses|income\s+tax\s+expense|provision\s+for\s+income\s+taxes)$",
    re.IGNORECASE,
)

CANONICAL_ROW_FAMILIES: dict[str, tuple[tuple[re.Pattern[str], str], ...]] = {
    "pnl": (
        (
            re.compile(r"^(?:(?:total\s+)?(?:operating\s+)?revenues?)$", re.I),
            "pdf:pnl:revenue",
        ),
        (
            re.compile(
                r"^(?:cost\s+of\s+(?:sales|revenues?)|operating\s+costs?|total\s+cost)$", re.I
            ),
            "pdf:pnl:cost_of_revenue",
        ),
        (
            re.compile(
                r"^gross\s+\(?(?:profit|loss)\)?(?:\s*/?\s*\(?(?:loss|profit)\)?)?$",
                re.I,
            ),
            "pdf:pnl:gross_profit",
        ),
        (
            re.compile(
                r"^(?:operating\s+\(?(?:profit|loss|income)\)?(?:\s*/?\s*\(?(?:loss|profit)\)?)?|"
                r"\(?(?:profit|loss)\)?\s+from\s+operations)$",
                re.I,
            ),
            "pdf:pnl:operating_profit_loss",
        ),
        (
            re.compile(
                r"^(?:\(?(?:profit|loss)\)?(?:\s*/?\s*\(?(?:loss|profit)\)?)?\s+before\s+"
                r"(?:provision\s+for\s+)?(?:income\s+)?tax(?:ation|es)?|pre-?tax\s+(?:profit|loss).*|"
                r"total\s+profit)$",
                re.I,
            ),
            "pdf:pnl:profit_loss_before_tax",
        ),
        (
            re.compile(
                r"^(?:income\s+tax(?:\s+(?:expense|credit|benefit)(?:\s*/\s*\(?(?:credit|expense)\)?)?)?"
                r"|provision\s+for\s+income\s+taxes)$",
                re.I,
            ),
            "pdf:pnl:income_tax",
        ),
        (
            re.compile(
                r"^(?:net\s+)?(?:\(?(?:profit|loss)\)?(?:\s*/?\s*\(?(?:loss|profit)\)?)?\s+for\s+the\s+"
                r"(?:year(?:\s*/\s*period)?|period)"
                r"|net\s+(?:income|loss|profit))$",
                re.I,
            ),
            "pdf:pnl:net_profit_loss",
        ),
    ),
    "bs": (
        (re.compile(r"^total\s+non-?current\s+assets$", re.I), "pdf:bs:total_non_current_assets"),
        (re.compile(r"^total\s+current\s+assets$", re.I), "pdf:bs:total_current_assets"),
        (re.compile(r"^total\s+assets$", re.I), "pdf:bs:total_assets"),
        (
            re.compile(r"^total\s+current\s+liabilities$", re.I),
            "pdf:bs:total_current_liabilities",
        ),
        (
            re.compile(r"^total\s+non-?current\s+liabilities$", re.I),
            "pdf:bs:total_non_current_liabilities",
        ),
        (re.compile(r"^total\s+liabilities$", re.I), "pdf:bs:total_liabilities"),
        (
            re.compile(
                r"^net\s+current\s+(?:assets|liabilities)(?:\s*/\s*\(?(?:liabilities|assets)\)?)?$",
                re.I,
            ),
            "pdf:bs:net_current_assets",
        ),
        (
            re.compile(r"^total\s+assets\s+less\s+current\s+liabilities$", re.I),
            "pdf:bs:total_assets_less_current_liabilities",
        ),
        (
            re.compile(
                r"^net\s+(?:assets|liabilities)(?:\s*/\s*\(?(?:liabilities|assets)\)?)?$",
                re.I,
            ),
            "pdf:bs:net_assets",
        ),
        (
            re.compile(
                r"^total\s+(?:equity|deficits?|stockholders['’]?\s+(?:equity|deficit))"
                r"(?:\s*(?:/|[–—-])\s*\(?(?:total\s+equity\s*[–—-]\s*)?deficit\)?)?$",
                re.I,
            ),
            "pdf:bs:total_equity",
        ),
    ),
    "cf": (
        (
            re.compile(
                r"^net\s+cash(?:\s+flows?)?\s+(?:\(used\s+in\)|generated\s+from|provided\s+by|from|used\s+in).*operating\s+activities$",
                re.I,
            ),
            "pdf:cf:operating_cash_flow",
        ),
        (
            re.compile(
                r"^net\s+cash(?:\s+flows?)?\s+(?:\(used\s+in\)|generated\s+from|provided\s+by|from|used\s+in).*investing\s+activities$",
                re.I,
            ),
            "pdf:cf:investing_cash_flow",
        ),
        (
            re.compile(
                r"^net\s+cash(?:\s+flows?)?\s+(?:\(used\s+in\)|generated\s+from|provided\s+by|from|used\s+in).*financing\s+activities$",
                re.I,
            ),
            "pdf:cf:financing_cash_flow",
        ),
        (
            re.compile(
                r"^net\s+(?:increase|decrease)(?:\s*/\s*\(?(?:decrease|increase)\)?)?\s+in\s+cash",
                re.I,
            ),
            "pdf:cf:net_change_in_cash",
        ),
        (
            re.compile(
                r"^cash(?:,\s*cash\s+equivalents)?(?:\s+and\s+(?:cash\s+equivalents|restricted\s+cash))?\s+at\s+(?:the\s+)?end",
                re.I,
            ),
            "pdf:cf:ending_cash",
        ),
    ),
}


def slugify_label(text: str) -> str:
    return _SLUG_RE.sub("_", (text or "").strip().lower()).strip("_")[:64] or "row"


def canonical_statement_concept(
    stmt_kind: str,
    section: str,
    label: str,
    *,
    prefix: str = "pdf",
) -> str:
    """Map direction-flipping subtotal families to canonical keys; others to `prefix:stmt:sec:slug`."""
    cleaned = re.sub(r"\s+", " ", label.strip().rstrip(":"))
    stripped = _CASBE_PREFIX_RE.sub("", cleaned).strip()
    match_text = stripped or cleaned
    for pat, canon in CANONICAL_ROW_FAMILIES.get(stmt_kind, ()):
        if pat.match(match_text):
            return canon
    sec_part = section or "main"
    return f"{prefix}:{stmt_kind}:{sec_part}:{slugify_label(cleaned)}"


def infer_verified_calculations(
    data_rows: Sequence[dict[str, Any]],
    *,
    stmt_kind: str,
    ncols: int,
    scale: float,
    decimals: int = 0,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Infer verified calculation edges across ALL `ncols` columns within `source_precision`.

    Mutates `row["is_total"] = True` for rows whose subtotal equation ties cleanly.
    Returns `(calculations, subtotals_by_concept)`.
    """
    if len(data_rows) < 3 or ncols <= 0:
        return [], {}

    prec = source_precision(scale, decimals)
    calculations: list[dict[str, Any]] = []
    subtotals_by_concept: dict[str, int] = {}

    def _matches_all_cols(target_nums: list[float], terms: list[tuple[int, float]]) -> bool:
        if not terms:
            return False
        for c in range(ncols):
            expected = sum(w * data_rows[idx]["_nums"][c] for idx, w in terms)
            actual = target_nums[c]
            tol = max(prec * max(2, len(terms)), abs(actual) * 0.001)
            if abs(expected - actual) > tol:
                return False
        return True

    def _pnl_weight(row_idx: int) -> float:
        lbl = str(data_rows[row_idx]["label"])
        if stmt_kind == "pnl" and EXPENSE_MAGNITUDE_RE.match(lbl):
            if all(v >= 0 for v in data_rows[row_idx]["_nums"]):
                return -1.0
        return 1.0

    stack: list[int] = []
    for i, row in enumerate(data_rows):
        if row.get("_memo"):
            continue
        target = row["_nums"]
        matched_terms: list[tuple[int, float]] | None = None

        if len(stack) >= 2 and any(abs(v) > 0 for v in target):
            # 1. Contiguous +1 sum on stack suffix
            for start_pos in range(len(stack) - 2, -1, -1):
                cand = [(idx, 1.0) for idx in stack[start_pos:]]
                if _matches_all_cols(target, cand):
                    matched_terms = cand
                    stack = stack[:start_pos] + [i]
                    break
            # 2. On P&L, expense-magnitude weighted sum (e.g. Revenue - Cost of sales = Gross profit)
            if matched_terms is None and stmt_kind == "pnl":
                for start_pos in range(len(stack) - 2, -1, -1):
                    cand = [(idx, _pnl_weight(idx)) for idx in stack[start_pos:]]
                    if any(w < 0 for _, w in cand) and _matches_all_cols(target, cand):
                        matched_terms = cand
                        stack = stack[:start_pos] + [i]
                        break

        # 3. On BS, signed 2-term subtotal identities (e.g. Net current assets = CA - CL; Total assets = NCA + CA)
        if matched_terms is None and stmt_kind == "bs" and len(subtotals_by_concept) >= 2:
            sub_indices = list(subtotals_by_concept.values())
            for a_pos in range(len(sub_indices)):
                for b_pos in range(a_pos + 1, len(sub_indices)):
                    ia, ib = sub_indices[a_pos], sub_indices[b_pos]
                    for wa, wb in ((1.0, -1.0), (1.0, 1.0), (-1.0, 1.0)):
                        cand = [(ia, wa), (ib, wb)]
                        if _matches_all_cols(target, cand):
                            matched_terms = cand
                            break
                    if matched_terms is not None:
                        break
                if matched_terms is not None:
                    break
            if matched_terms is not None:
                stack.append(i)

        if matched_terms is not None:
            row["is_total"] = True
            subtotals_by_concept[row["concept"]] = i
            calculations.append(
                {
                    "parent": row["concept"],
                    "children": [
                        {"concept": data_rows[idx]["concept"], "weight": w}
                        for idx, w in matched_terms
                    ],
                }
            )
        else:
            if row.get("_unlabeled"):
                continue
            stack.append(i)

    return calculations, subtotals_by_concept


__all__ = [
    "CANONICAL_ROW_FAMILIES",
    "EXPENSE_MAGNITUDE_RE",
    "canonical_statement_concept",
    "infer_verified_calculations",
    "slugify_label",
]
