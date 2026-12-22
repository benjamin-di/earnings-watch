"""The latest interim result against the same period a year earlier (pure).

Everything here is a comparison of two stored values. A change is only given when the two
values can be compared, and the reason is given when they cannot.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from typing import Any

_CORPORATE_LINES = (
    "revenue",
    "gross_profit",
    "operating_income",
    "net_income",
    "eps_diluted",
    "operating_cash_flow",
    "free_cash_flow",
    "gross_margin_pct",
    "operating_margin_pct",
    "kpi:remaining_performance_obligations",
    "kpi:purchase_commitments",
)
_BANK_LINES = (
    "net_interest_income",
    "net_fee_income",
    "operating_income",
    "loan_loss_provisions",
    "pretax_income",
    "net_income",
    "eps_diluted",
    "cost_to_income",
    "cet1_ratio",
)
# A period counts as reported once one of these is known; a balance sheet alone is not a result.
_RESULT_LINES = frozenset(
    {
        "revenue",
        "net_interest_income",
        "operating_income",
        "pretax_income",
        "net_income",
        "eps_diluted",
    }
)
# Margins are calculated here from two lines and carry no status of their own.
_MARGIN_PARTS = {
    "gross_margin_pct": ("revenue", "gross_profit"),
    "operating_margin_pct": ("revenue", "operating_income"),
}
# Issuers show these with either sign, so growth compares amounts.
_COST_LINES = frozenset({"loan_loss_provisions"})
_PERIOD_RE = re.compile(r"(\d{4})-?(Q[1-4]|H[12])\Z")
MAX_DRIVERS = 4


def prior_year_period(period: str) -> str | None:
    match = _PERIOD_RE.fullmatch(period)
    if match is None:
        return None
    return period.replace(match.group(1), str(int(match.group(1)) - 1), 1)


def _number(cell: Mapping[str, Any] | None) -> float | None:
    value = (cell or {}).get("val")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _day(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _year_apart(end: date | None, prior_end: date | None) -> bool:
    """52- and 53-week years move the end date by days, a changed fiscal year by months."""
    return end is not None and prior_end is not None and 350 <= (end - prior_end).days <= 380


def _status(cells: list[Mapping[str, Any]]) -> str | None:
    """The weakest status of the values behind a line."""
    seen = {str(c["verification_status"]) for c in cells if c.get("verification_status")}
    return "unverified" if seen - {"verified"} else None


def compare(value: float, prior: float, unit: str, *, cost: bool = False) -> dict[str, Any]:
    """Return points for ratios, percent for amounts, or words when percent would mislead."""
    if unit == "ratio":
        return {"change_pp": round(100.0 * (value - prior), 2)}
    if unit == "%":
        return {"change_pp": round(value - prior, 2)}
    if cost and value * prior > 0:
        value, prior = abs(value), abs(prior)
    if prior > 0 and value >= 0:
        return {"change_pct": round(100.0 * (value / prior - 1.0), 1)}
    if cost or prior == 0:
        return {}
    if prior > 0:
        return {"note": "turned negative"}
    if value == 0:
        return {"note": "break-even"}
    if value > 0:
        return {"note": "turned positive"}
    return {"note": "less negative" if value > prior else "more negative" if value < prior else ""}


def _rows_by_key(statements: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    rows: dict[str, Mapping[str, Any]] = {}
    for row in [*(statements.get("rows") or []), *(statements.get("derived_rows") or [])]:
        rows.setdefault(str(row.get("key")), row)
    return rows


def _drivers(
    segments: Mapping[str, Any] | None, period: str, prior: str, revenue: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Which segments moved revenue, only where they explain the change in the headline."""
    now, then = period.replace("-", ""), prior.replace("-", "")
    headline = {now: revenue["value"], then: revenue["prior"]}
    for axis in ("segment", "product"):
        for block in (segments or {}).get("blocks") or []:
            checks, totals = block["checks"], block["totals"]
            if (
                block["axis"] != axis
                or block["metric"] != "revenue"
                or block["unit"] != revenue["unit"]
                or not all(p in checks and checks[p]["ties"] for p in (now, then))
                or any(checks[p].get("regrouped") for p in (now, then))
                or any(abs(totals[p] - headline[p]) > 0.0005 * abs(headline[p]) for p in headline)
            ):
                continue
            moved = []
            for row in block["rows"]:
                if row["role"] not in ("part", "reconciling"):
                    continue
                after, before = (_number(row["values"].get(p)) for p in (now, then))
                if after is None and before is None:
                    continue
                if after is None or before is None:
                    break  # A renamed line would show as one lost and one gained.
                moved.append((row["label"], after - before, after, before))
            else:
                total = totals[now] - totals[then]
                shown = headline[now] - headline[then]
                explained = sum(change for _label, change, _after, _before in moved)
                # Small gaps in two large totals can outweigh, or reverse, a small change.
                if len(moved) < 2 or max(abs(total - shown), abs(explained - shown)) > 0.02 * abs(
                    shown
                ):
                    continue
                moved.sort(key=lambda item: abs(item[1]), reverse=True)
                return {
                    "by": axis,
                    "unit": block["unit"],
                    "total_change": round(total, 2),
                    "lines": [
                        {
                            "label": label,
                            "change": round(change, 2),
                            "value": after,
                            "prior": before,
                        }
                        for label, change, after, before in moved[:MAX_DRIVERS]
                    ],
                    "more": max(0, len(moved) - MAX_DRIVERS),
                }
    return None


def summarize_results(statements: Mapping[str, Any]) -> dict[str, Any] | None:
    """Build the summary from a quarterly statement payload; None when no result is known."""
    rows = _rows_by_key(statements)
    meta = statements.get("period_meta") or {}

    def _cell(key: str, period: str | None) -> Mapping[str, Any]:
        cell = (rows.get(key) or {}).get("values", {}).get(period)
        if not isinstance(cell, Mapping):
            return {}
        # A value dated weeks away from its column belongs to another period.
        end, column = _day(cell.get("end")), _day((meta.get(period) or {}).get("period_end"))
        return {} if end and column and abs((end - column).days) > 7 else cell

    def _behind(key: str, p: str | None) -> list[Mapping[str, Any]]:
        """The line and the lines it is calculated from; empty when one of them is missing."""
        cells = [_cell(k, p) for k in (key, *_MARGIN_PARTS.get(key, ()))]
        return cells if all(_number(c) is not None for c in cells) else []

    reported = [
        p
        for p in statements.get("periods") or []
        if _PERIOD_RE.fullmatch(p)
        and any(_number(_cell(key, p)) is not None for key in _RESULT_LINES)
    ]
    if not reported:
        return None
    period = max(reported, key=lambda p: (str((meta.get(p) or {}).get("period_end") or ""), p))
    prior = prior_year_period(period)
    comparable = _year_apart(
        *(_day((meta.get(p) or {}).get("period_end")) for p in (period, prior))
    )
    lines = []
    for key in _BANK_LINES if statements.get("template") == "bank" else _CORPORATE_LINES:
        cell = _cell(key, period)
        value = _number(cell)
        cells = _behind(key, period)
        if value is None or not cells:
            continue
        unit = str(cell.get("unit") or rows[key].get("unit") or "")
        if unit == "%" and abs(value) > 100.0:  # A -995% margin on little revenue says nothing.
            continue
        line: dict[str, Any] = {
            "key": key,
            "label": rows[key].get("label") or key,
            "unit": unit,
            "value": value,
        }
        if cell.get("basis") == "derived":
            line["basis"] = "derived"
        cells_before = _behind(key, prior) if comparable else []
        before = cells_before[0] if cells_before else {}
        before_value = _number(before)
        before_unit = str(before.get("unit") or rows[key].get("unit") or "")
        # Issuers tag operating measures freely, so another tag may be another measure.
        same = not key.startswith("kpi:") or before.get("concept") == cell.get("concept")
        # Printed interim figures are only compared within one report, parts of margins included.
        behind = [*cells, *cells_before]
        if any(c.get("source_method") == "html_interim" for c in behind):
            same = same and len({c["document_id"] for c in behind if c.get("document_id")}) == 1
        if before_value is not None and before_unit == unit and same:
            line["prior"] = before_value
            line |= {
                k: v
                for k, v in compare(value, before_value, unit, cost=key in _COST_LINES).items()
                if v != ""
            }
            cells += cells_before
        if (status := _status(cells)) is not None:
            line["verification_status"] = status
            if cell.get("release_match"):
                line["release_match"] = cell["release_match"]
        if cell.get("document_id"):
            line["document_id"] = cell["document_id"]
        lines.append(line)
    summary: dict[str, Any] = {
        "period": period,
        "period_end": (meta.get(period) or {}).get("period_end"),
        "compared_with": prior if any("prior" in line for line in lines) else None,
        "lines": lines,
    }
    summary["revenue_history"] = {
        p: {"value": _number(cell), "end": (meta.get(p) or {}).get("period_end")}
        for p in reported
        if _number(cell := _cell("revenue", p)) is not None
    }
    revenue = next((ln for ln in lines if ln["key"] == "revenue" and "prior" in ln), None)
    if prior is not None and revenue is not None:
        drivers = _drivers(statements.get("segments"), period, prior, revenue)
        if drivers is not None:
            summary["revenue_drivers"] = drivers
    return summary
