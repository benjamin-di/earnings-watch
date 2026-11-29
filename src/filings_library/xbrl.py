"""Standardized US-GAAP + IFRS XBRL financial statement mapper."""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

# Standardized US-GAAP + IFRS XBRL financial statement lines (ordered for analyst display).
STANDARD_XBRL_METRICS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    (
        "revenue",
        "Revenue",
        "income",
        (
            "Revenues",
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "RevenueFromContractWithCustomerIncludingAssessedTax",
            "SalesRevenueNet",
            "SalesRevenueGoodsNet",
            "Revenue",
        ),
    ),
    (
        "gross_profit",
        "Gross Profit",
        "income",
        ("GrossProfit",),
    ),
    (
        "operating_income",
        "Operating Income",
        "income",
        ("OperatingIncomeLoss", "ProfitLossFromOperatingActivities"),
    ),
    (
        "net_income",
        "Net Income",
        "income",
        ("NetIncomeLoss", "ProfitLoss", "ProfitLossAttributableToOwnersOfParent"),
    ),
    (
        "eps_diluted",
        "Diluted EPS",
        "income",
        ("EarningsPerShareDiluted", "DilutedEarningsLossPerShare"),
    ),
    (
        "operating_cash_flow",
        "Operating Cash Flow",
        "cashflow",
        (
            "NetCashProvidedByUsedInOperatingActivities",
            "CashFlowsFromUsedInOperatingActivities",
        ),
    ),
    (
        "capex",
        "Capital Expenditures",
        "cashflow",
        (
            "PaymentsToAcquirePropertyPlantAndEquipment",
            "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
        ),
    ),
    (
        "cash",
        "Cash & Equivalents",
        "balance",
        (
            "CashAndCashEquivalentsAtCarryingValue",
            "CashAndCashEquivalents",
        ),
    ),
    (
        "total_assets",
        "Total Assets",
        "balance",
        ("Assets",),
    ),
    (
        "total_liabilities",
        "Total Liabilities",
        "balance",
        ("Liabilities",),
    ),
    (
        "stockholders_equity",
        "Stockholders' Equity",
        "balance",
        (
            "StockholdersEquity",
            "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
            "Equity",
        ),
    ),
)

_ANNUAL_FORMS = frozenset({"10-K", "20-F", "40-F", "10-K/A", "20-F/A", "40-F/A"})
_QUARTERLY_FORMS = frozenset({"10-Q", "10-Q/A"})


def _is_annual_flow_entry(entry: dict[str, Any], end: str) -> bool:
    """Return True if an income/cashflow entry represents a full-year (~330-380 day) period."""
    start = str(entry.get("start") or "").strip()
    if start:
        try:
            days = (date.fromisoformat(end[:10]) - date.fromisoformat(start[:10])).days
        except ValueError:
            return False
        return 330 <= days <= 380
    frame = str(entry.get("frame") or "").upper()
    if "Q" in frame:
        return False
    fp = str(entry.get("fp") or "").upper()
    return fp in {"", "FY"}


def _is_quarterly_flow_entry(entry: dict[str, Any], end: str) -> bool:
    """Return True if an income/cashflow entry represents a standalone quarter (~70-105 days)."""
    start = str(entry.get("start") or "").strip()
    if start:
        try:
            days = (date.fromisoformat(end[:10]) - date.fromisoformat(start[:10])).days
        except ValueError:
            return False
        return 70 <= days <= 105
    frame = str(entry.get("frame") or "").upper()
    if "Q" in frame:
        return True
    fp = str(entry.get("fp") or "").upper()
    return fp in {"Q1", "Q2", "Q3", "Q4"}


def _quarterly_period_label(end: str) -> str | None:
    try:
        parsed = date.fromisoformat(end[:10])
    except ValueError:
        return None
    quarter = (parsed.month - 1) // 3 + 1
    return f"{parsed.year}-Q{quarter}"


def build_xbrl_statements(
    facts_json: dict[str, Any],
    *,
    doc_id_by_accn: dict[str, str],
    max_periods: int = 6,
    periodicity: Literal["annual", "quarterly"] = "annual",
) -> dict[str, Any]:
    """Map raw SEC `companyfacts` JSON into standardized annual or quarterly statement rows."""
    facts_root = facts_json.get("facts")
    if not isinstance(facts_root, dict):
        return {"periods": [], "rows": []}

    is_quarterly = periodicity == "quarterly"
    allowed_forms = _QUARTERLY_FORMS if is_quarterly else _ANNUAL_FORMS
    rows: list[dict[str, Any]] = []
    all_periods: set[str] = set()

    for key, label, statement, concepts in STANDARD_XBRL_METRICS:
        best_by_period: dict[str, dict[str, Any]] = {}
        is_flow = statement in ("income", "cashflow")
        preferred_unit: str | None = None

        for taxonomy in ("us-gaap", "ifrs-full"):
            tax_block = facts_root.get(taxonomy)
            if not isinstance(tax_block, dict):
                continue
            for concept_rank, concept in enumerate(concepts):
                cblock = tax_block.get(concept)
                if not isinstance(cblock, dict):
                    continue
                units = cblock.get("units")
                if not isinstance(units, dict):
                    continue
                for unit_name, entries in units.items():
                    if not isinstance(entries, list):
                        continue
                    if preferred_unit is not None and unit_name != preferred_unit:
                        continue
                    for entry in entries:
                        if not isinstance(entry, dict):
                            continue
                        form = str(entry.get("form") or "")
                        if form not in allowed_forms:
                            continue
                        end = str(entry.get("end") or "").strip()
                        filed = str(entry.get("filed") or "").strip()
                        val = entry.get("val")
                        if (
                            len(end) < 4
                            or not end[:4].isdigit()
                            or not isinstance(val, (int, float))
                        ):
                            continue
                        if is_flow:
                            if is_quarterly:
                                if not _is_quarterly_flow_entry(entry, end):
                                    continue
                            elif not _is_annual_flow_entry(entry, end):
                                continue
                        if is_quarterly:
                            q_label = _quarterly_period_label(end)
                            if not q_label:
                                continue
                            period_label = q_label
                        else:
                            period_label = f"FY{end[:4]}"
                        if preferred_unit is None:
                            preferred_unit = unit_name
                        prev = best_by_period.get(period_label)
                        prev_filed = str(prev.get("filed") or "") if prev else ""
                        prev_end = str(prev.get("end") or "") if prev else ""
                        prev_rank = int(prev.get("_rank", 999)) if prev else 999
                        # Prefer latest filing date; break ties by latest end date, then concept priority.
                        if (
                            prev is None
                            or filed > prev_filed
                            or (filed == prev_filed and end > prev_end)
                            or (
                                filed == prev_filed and end == prev_end and concept_rank < prev_rank
                            )
                        ):
                            accn = str(entry.get("accn") or "")
                            best_by_period[period_label] = {
                                "val": val,
                                "unit": unit_name,
                                "form": form,
                                "end": end,
                                "filed": filed,
                                "accn": accn,
                                "document_id": doc_id_by_accn.get(accn),
                                "concept": f"{taxonomy}:{concept}",
                                "_rank": concept_rank,
                            }

        if best_by_period:
            all_periods.update(best_by_period.keys())
            latest_period = max(best_by_period.keys())
            latest_cell = best_by_period[latest_period]
            cleaned_values = {
                p: {k: v for k, v in cell.items() if k != "_rank"}
                for p, cell in best_by_period.items()
            }
            rows.append(
                {
                    "key": key,
                    "label": label,
                    "statement": statement,
                    "concept": latest_cell["concept"],
                    "unit": latest_cell["unit"],
                    "values": cleaned_values,
                }
            )

    sorted_periods = sorted(all_periods, reverse=True)[:max_periods]
    for row in rows:
        row["values"] = {p: row["values"][p] for p in sorted_periods if p in row["values"]}
    return {"periods": sorted_periods, "rows": rows}
