"""Ordinary shareholders' earnings and matched book returns, separate from statement profit."""

from __future__ import annotations

import calendar
import math
from collections.abc import Mapping
from datetime import date
from typing import Any

Row = Mapping[str, Any]


def annual_ordinary(profit: Row, coupon: Row | None) -> dict[str, Any] | None:
    """Require explicit attribution. A generic net-income slot can include minorities."""
    concept = str(profit.get("concept") or "").split(":")[-1]
    if not (
        profit.get("currency")
        and profit.get("period_end")
        and profit.get("document_id")
        and profit.get("duration") == "12M"
        and profit.get("basis") == "reported"
    ):
        return None
    amount = float(profit["value"])
    if concept == "NetIncomeLossAvailableToCommonStockholdersBasic":
        detail = "Reported profit available to ordinary shareholders."
    elif (
        concept == "ProfitLossAttributableToOwnersOfParent"
        and coupon
        and all(
            profit.get(k) == coupon.get(k)
            for k in ("document_id", "currency", "period_end", "duration", "basis")
        )
    ):
        amount -= abs(float(coupon["value"]))
        detail = "Parent profit less the same annual report’s AT1 distribution."
    else:
        return None
    return dict(
        value=amount,
        period_end=profit["period_end"],
        currency=profit["currency"],
        document_id=profit["document_id"],
        locator=concept,
        detail=detail,
    )


def previous_year(end: str) -> str | None:
    try:
        day = date.fromisoformat(end)
        if day.month == 2 and day.day == calendar.monthrange(day.year, 2)[1]:
            return date(day.year - 1, 2, calendar.monthrange(day.year - 1, 2)[1]).isoformat()
        return day.replace(year=day.year - 1).isoformat()
    except ValueError:
        return None


def equity_return(income: Row, bridges: Mapping[str, Row], field: str) -> dict[str, Any] | None:
    """Use actual dates. Never substitute a fiscal year-end for a missing interim."""
    end = income["period_end"]
    start = previous_year(end)
    if not start or not income.get("currency"):
        return None

    def balance(when: str) -> float | None:
        candidates = [b for p, b in bridges.items() if p != "LTM" and b.get("period_end") == when]
        if when == start and income.get("opening") and income["opening"].get("period_end") == when:
            candidates.append(income["opening"])
        closing = income.get("closing")
        if (
            field == "book_value"
            and when == end
            and isinstance(closing, Mapping)
            and closing.get("period_end") == end
        ):
            candidates.append(closing)
        amounts = {
            float(b[field])
            for b in candidates
            if b.get("currency") == income["currency"]
            and not b.get("missing_deductions")
            and isinstance(b.get(field), (float, int))
            and math.isfinite(b[field])
            and (
                field != "tangible_book_value"
                or not (
                    b.get("intangibles_carried_from")
                    or b.get("intangibles_carried_forward")
                    or "unresolved_fixed_assets" in b
                )
            )
        }
        return amounts.pop() if len(amounts) == 1 else None

    opening, closing = balance(start), balance(end)
    if opening is None or closing is None or min(opening, closing) <= 0:
        return None
    label = "TBV" if field == "tangible_book_value" else "Book Value"
    return {
        "val": round(income["value"] * 200 / (opening + closing), 2),
        "unit": "%",
        "end": end,
        "opening": start,
        "basis": "avg",
        "formula": f"Ordinary Net Profit / Avg {label}",
    }
