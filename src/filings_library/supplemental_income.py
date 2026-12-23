"""Dated group EPS, AT1 and tangible-book reconciliations in results supplements."""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from filings_library.comparative_equity import (
    accrued_at1_ordinary_income,
    with_ordinary_balances,
    reconcile_reclassified_bs_equity,
)
from filings_library.store import FilingsStore


def _row(text: str, label: str, count: int) -> list[int]:
    matches = [
        line[len(label) :].split() for line in text.splitlines() if line.startswith(label + " ")
    ]
    if len(matches) != 1 or len(matches[0]) != count:
        raise ValueError
    result = []
    for token in matches[0]:
        if not re.fullmatch(r"(?:\d[\d,]*|\(\d[\d,]*\))", token):
            raise ValueError
        result.append(
            int(token.strip("()").replace(",", "")) * (-1 if token.startswith("(") else 1)
        )
    return result


def eps_profit(text: str, year: int, quarter: int) -> int | None:
    """Use rounded post-interest EPS numerators. Require the overlapping ROE bridge to tie."""
    text = "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())
    y, prev = year % 100, (year - 1) % 100
    if (
        quarter != 3
        or "IAS 33" not in text
        or "Calculation of Earnings Per Share (EPS)" not in text
    ):
        return None
    if (
        f"End of period (in EURm) Q3 {y:02} Q3 {prev:02} 9M {y:02} 9M {prev:02}\n" not in text
        or f"Average number of shares (thousands) 9M {y:02} H1 {y:02} {year - 1}\n" not in text
    ):
        return None
    try:
        current = _row(text, "Group net Income", 4)
        coupons = _row(text, "Interest paid and payable to holders of deeply subordinated notes", 4)
        ordinary = _row(text, "Adjusted ROE Group net income", 4)
        parent = _row(text, "Group net income (in EURm)", 3)
        interest = _row(
            text,
            "Interest on deeply subordinated notes and undated subordinated notes (in EURm)",
            3,
        )
        eps = _row(text, "Adjusted Group net income (in EURm)", 3)
    except ValueError:
        return None
    if (current[2], coupons[2], ordinary[2]) != (parent[0], interest[0], eps[0]):
        return None
    if any(
        c > 0 or abs(p + c - e) > 1
        for p, c, e in zip(current + parent, coupons + interest, ordinary + eps, strict=True)
    ):
        return None
    return eps[2] + eps[0] - ordinary[3]


def comparative_book(
    text: str, end: str, closing: float, annual: float
) -> tuple[float, float] | None:
    """Prior interim in a three-column reconciliation to ordinary tangible equity."""
    text = "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())
    day = date.fromisoformat(end)
    prior = day.replace(year=day.year - 1)
    header = f"{day:%d.%m.%y} 31.12.{prior:%y} {prior:%d.%m.%y}\n£m £m £m\n"
    if text.count(header) != 1 or "Tangible net asset value per share" not in text:
        return None
    table = text.split(header)[1]
    try:
        parent = _row(table, "Total equity excluding non-controlling interests", 3)
        other = _row(table, "Other equity instruments", 3)
        intangible = _row(table, "Goodwill and intangibles", 3)
        tbv = _row(
            table,
            "Tangible shareholders' equity attributable to ordinary shareholders of the parent",
            3,
        )
    except ValueError:
        return None
    if any(
        a > 0 or i > 0 or p + a + i != t
        for p, a, i, t in zip(parent, other, intangible, tbv, strict=True)
    ):
        return None
    if [closing, annual] != [tbv[0] * 1e6, tbv[1] * 1e6]:
        return None
    return (parent[2] + other[2]) * 1e6, tbv[2] * 1e6


def _cells(text: str) -> list[list[str]]:
    return [
        [c.strip() for c in line.strip().strip("|").split("|")]
        for line in text.splitlines()
        if line.startswith("|")
    ]


def parent_and_coupons(
    balance: str, apm: str, year: int, quarter: int
) -> tuple[float, float, int, int, float] | None:
    """Match the printed coupon table to unrounded consolidated owners' income."""
    month = ("31 Mar.", "30 Jun.", "30 Sep.", "31 Dec.")[quarter - 1]
    dates = [f"{month} {y % 100:02}" for y in (year, year - 1)]
    periods = [str(y) if quarter == 4 else f"{quarter * 3}M{y % 100:02}" for y in (year, year - 1)]
    sheets = _cells(balance)
    headers = [r for r in sheets if "million EUR" in r and all(r.count(d) == 1 for d in dates)]
    amounts = [
        r for r in sheets if "Net income for the period attributable to Bank's Shareholders" in r
    ]
    rows = _cells(apm)
    positions = [i for i, r in enumerate(rows) if "3) Return on average equity (ROE)" in r]
    if (
        len(headers) != 1
        or len(amounts) != 1
        or len(positions) != 1
        or not any("ALTERNATIVE PERFORMANCE MEASURES" in r and "million EUR" in r for r in rows)
    ):
        return None
    i = positions[0]
    if (
        i + 3 >= len(rows)
        or rows[i + 1][-2:] != periods
        or "Net income (1)" not in rows[i + 2]
        or "Coupons on AT1 Instruments (2)" not in rows[i + 3]
    ):
        return None
    try:
        a, b = (float(amounts[0][headers[0].index(d)]) for d in dates)
        # The interim comparative FY must tie to the report used for its coupon.
        fiscal = f"31 Dec. {(year - 1) % 100:02}"
        if headers[0].count(fiscal) != 1:
            return None
        comparative = float(amounts[0][headers[0].index(fiscal)])
        p, q = map(int, rows[i + 2][-2:])
        c, e = map(int, rows[i + 3][-2:])
    except (ValueError, IndexError):
        return None
    if not (abs(a - p) <= 0.5 and abs(b - q) <= 0.5 and min(c, e) >= 0):
        return None
    return a, b, c, e, comparative


def supplementary_income(
    store: FilingsStore,
    key: str,
    end: str,
    currency: str,
    bridges: dict[str, dict[str, Any]],
    income: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if currency == "EUR":
        reconcile_reclassified_bs_equity(store, key, end, currency, bridges)
    year, quarter = int(end[:4]), int(end[5:7]) // 3
    fp, fy = f"{year}Q{quarter}", f"{year - 1}FY"
    if currency not in ("EUR", "GBP"):
        return income
    if income:
        if income.get("opening"):
            return income
        if currency == "EUR":
            return with_ordinary_balances(store, key, end, currency, bridges, income)
    tables: dict[str, list[tuple[str, tuple[float, float, int, int, float]]]] = {fp: [], fy: []}
    candidates = []
    openings = []
    for row in store.conn.execute(
        """
        SELECT document_id, fiscal_period, form_family FROM documents WHERE source_key=?
        AND ((fiscal_period IN (?,?) AND form_family='databook') OR
             (fiscal_period=? AND form_family='results_release' AND source_mime='application/pdf'))
        AND (filing_date='undated' OR filing_date BETWEEN (CASE WHEN fiscal_period=? THEN ? ELSE ? END) AND ?)""",
        (key, fp, fy, fp, fp, end, f"{year - 1}-12-31", date.today().isoformat()),
    ):
        doc, period, family = row
        if family == "databook" and currency == "EUR":
            sheets = {
                r[0]: r[1]
                for r in store.conn.execute(
                    "SELECT locator,markdown FROM sections WHERE document_id=? AND ocr_used=0 AND locator IN ('section:sheet-bs-cons','section:sheet-other')",
                    (doc,),
                )
            }
            result = parent_and_coupons(
                sheets.get("section:sheet-bs-cons", ""),
                sheets.get("section:sheet-other", ""),
                year if period == fp else year - 1,
                quarter if period == fp else 4,
            )
            if result:
                tables[period].append((doc, result))
        elif family == "results_release":
            pages = [(s.locator, s.markdown) for s in store.get_sections(doc) if not s.ocr_used]
            if currency == "EUR":
                for (loc, a), (second, b) in zip(pages, pages[1:], strict=False):
                    amount = eps_profit(a + "\n" + b, year, quarter)
                    if amount is not None:
                        candidates.append(
                            dict(
                                value=amount * 1e6,
                                currency=currency,
                                period_end=end,
                                document_id=doc,
                                locator=second,
                                detail=f"IAS 33 group profit after subordinated interest. FY + YTD − prior YTD, rounded millions ({loc}, {second}).",
                            )
                        )
            elif income:
                close = bridges.get(f"{year}-Q{quarter}", {}).get("tangible_book_value")
                annual = bridges.get(f"FY{year - 1}", {}).get("tangible_book_value")
                if close and annual:
                    for loc, text in pages:
                        pair = comparative_book(text, end, close, annual)
                        if pair:
                            openings.append(
                                dict(
                                    book_value=pair[0],
                                    tangible_book_value=pair[1],
                                    period_end=str(year - 1) + end[4:],
                                    currency=currency,
                                    document_id=doc,
                                    locator=loc,
                                )
                            )
    if income:
        return dict(income, opening=openings[0]) if len(openings) == 1 else income
    if len(tables[fp]) == len(tables[fy]) == 1:
        doc, (current, prior, coupon, prior_coupon, comparative) = tables[fp][0]
        annual_doc, (base, _, base_coupon, _, _) = tables[fy][0]
        if base == comparative and (base_coupon + coupon - prior_coupon) >= 0:
            candidates.append(
                dict(
                    value=round(
                        (base + current - prior - base_coupon - coupon + prior_coupon) * 1e6, 2
                    ),
                    period_end=end,
                    currency=currency,
                    document_id=doc,
                    locator="section:sheet-other",
                    annual_document_id=annual_doc,
                    detail="Consolidated parent profit less disclosed AT1 coupons (rounded millions). FY + YTD − prior YTD.",
                )
            )
    if not candidates and currency == "EUR":
        accrued = accrued_at1_ordinary_income(store, key, end, currency, bridges)
        if accrued is not None:
            candidates.append(accrued)
    if len(candidates) != 1:
        return None
    return with_ordinary_balances(store, key, end, currency, bridges, candidates[0])
