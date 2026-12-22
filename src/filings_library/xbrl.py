"""Standardized US-GAAP + IFRS XBRL financial statement mapper and SEC XML gap-fill parser."""

from __future__ import annotations

import copy
import io
import math
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any, Literal

MAX_XBRL_XML_BYTES = 50 * 1024 * 1024  # 50 MiB cap for streaming XBRL instance XML parsing
SEC_FINANCIAL_FACT_TAXONOMIES = frozenset({"us-gaap", "ifrs-full"})
SEC_PERIODIC_XBRL_FORMS = frozenset(
    {"10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A", "10-Q", "10-Q/A"}
)

_XBRLI_NS = "http://www.xbrl.org/2003/instance"
_XSI_NIL_ATTR = "{http://www.w3.org/2001/XMLSchema-instance}nil"
_RULE_EXCLUSION_RE = re.compile(r"\brule\s+3-(?:05|09|14)\b", re.IGNORECASE)
_R_SUMMARY_XML_RE = re.compile(r"^r\d+\.xml$", re.IGNORECASE)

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
            "RevenueFromContractsWithCustomers",
            "SalesRevenueNet",
            "SalesRevenueGoodsNet",
            "Revenue",
        ),
    ),
    (
        "cost_of_revenue",
        "Cost of Revenue",
        "income",
        (
            "CostOfRevenue",
            "CostOfGoodsAndServicesSold",
            "CostOfSales",
        ),
    ),
    (
        "gross_profit",
        "Gross Profit",
        "income",
        ("GrossProfit",),
    ),
    (
        "research_and_development",
        "R&D Expense",
        "income",
        (
            "ResearchAndDevelopmentExpense",
            "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost",
        ),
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
        "diluted_shares",
        "Diluted Shares",
        "income",
        (
            "WeightedAverageNumberOfDilutedSharesOutstanding",
            "AdjustedWeightedAverageShares",
        ),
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
            "PaymentsToAcquireProductiveAssets",
            "PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets",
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

_ANNUAL_FORMS = frozenset(
    {"10-K", "20-F", "40-F", "10-K/A", "20-F/A", "40-F/A", "S-1", "S-1/A", "F-1", "F-1/A"}
)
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
        candidates_by_unit: dict[str, dict[str, dict[str, Any]]] = {}
        entry_count_by_unit: dict[str, int] = {}
        is_flow = statement in ("income", "cashflow")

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
                        unit_periods = candidates_by_unit.setdefault(unit_name, {})
                        entry_count_by_unit[unit_name] = entry_count_by_unit.get(unit_name, 0) + 1
                        prev = unit_periods.get(period_label)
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
                            unit_periods[period_label] = {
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

        if candidates_by_unit:
            # Select dominant reporting unit rather than first-seen alphabetical dict key
            # (which breaks when sort_keys=True places e.g. 'HKD' before 'USD').
            def _unit_score(u_name: str) -> tuple[int, str, str, int, str]:
                p_map = candidates_by_unit[u_name]
                max_base_filed = max(
                    (
                        str(cell.get("filed") or "")
                        for cell in p_map.values()
                        if not str(cell.get("form") or "").endswith("/A")
                    ),
                    default="",
                )
                max_any_filed = max(
                    (str(cell.get("filed") or "") for cell in p_map.values()), default=""
                )
                return (
                    len(p_map),
                    max_base_filed,
                    max_any_filed,
                    entry_count_by_unit.get(u_name, 0),
                    u_name,
                )

            chosen_unit = max(candidates_by_unit.keys(), key=_unit_score)
            best_by_period = candidates_by_unit[chosen_unit]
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
    derived_rows = _build_derived_rows(rows, sorted_periods, periodicity=periodicity)
    return {"periods": sorted_periods, "rows": rows, "derived_rows": derived_rows}


STANDARD_METRIC_ALIASES: dict[str, tuple[str, ...]] = {
    key: concepts for key, _label, _stmt, concepts in STANDARD_XBRL_METRICS
}


def _prior_yoy_period(period: str, *, periodicity: Literal["annual", "quarterly"]) -> str | None:
    if periodicity == "annual" and period.startswith("FY") and period[2:].isdigit():
        return f"FY{int(period[2:]) - 1}"
    if (
        periodicity == "quarterly"
        and len(period) == 6
        and period[:4].isdigit()
        and period[4] == "Q"
    ):
        return f"{int(period[:4]) - 1}{period[4:]}"
    return None


def same_period_end(first: object, second: object) -> bool:
    """Two amounts combine only when they cover the same period, give or take a week."""
    try:
        ends = [date.fromisoformat(str(end)[:10]) for end in (first, second)]
    except ValueError:
        return True  # Nothing is known against it.
    return abs((ends[0] - ends[1]).days) <= 7


def _combinable(a: Mapping[str, Any] | None, b: Mapping[str, Any] | None) -> bool:
    if not a or not b or a.get("unit") != b.get("unit"):
        return False
    standalone = "html_interim" in (a.get("source_method"), b.get("source_method"))
    if standalone and a.get("document_id") != b.get("document_id"):
        return False  # Printed interim figures only combine within their own report.
    return same_period_end(a.get("end"), b.get("end"))


def _doubt(*cells: Mapping[str, Any]) -> dict[str, str]:
    """A calculated value is only as well checked as its weakest input."""
    statuses = (str(c.get("verification_status") or "verified") for c in cells)
    weakest = next((s for s in statuses if s != "verified"), None)
    return {"verification_status": weakest} if weakest else {}


def _build_derived_rows(
    rows: list[dict[str, Any]],
    sorted_periods: list[str],
    *,
    periodicity: Literal["annual", "quarterly"],
) -> list[dict[str, Any]]:
    """Compute exact, sign-safe derived analyst ratios from standardized statement rows."""
    by_key = {str(r["key"]): r for r in rows}
    derived: list[dict[str, Any]] = []

    rev_row = by_key.get("revenue")
    cor_row = by_key.get("cost_of_revenue")
    gp_row = by_key.get("gross_profit")
    op_row = by_key.get("operating_income")
    ni_row = by_key.get("net_income")
    ocf_row = by_key.get("operating_cash_flow")
    capex_row = by_key.get("capex")

    # Fallback Gross Profit = Revenue - Cost of Revenue when GrossProfit tag is absent.
    effective_gp_vals: dict[str, dict[str, Any]] = {}
    if gp_row is not None:
        effective_gp_vals = gp_row["values"]
    elif rev_row is not None and cor_row is not None:
        gp_vals: dict[str, dict[str, Any]] = {}
        for p in sorted_periods:
            rv = rev_row["values"].get(p)
            cv = cor_row["values"].get(p)
            if rv and cv and _combinable(rv, cv):
                gp_vals[p] = {
                    "val": round(float(rv["val"]) - abs(float(cv["val"])), 2),
                    "unit": rv["unit"],
                    **_doubt(rv, cv),
                }
        if gp_vals:
            effective_gp_vals = gp_vals
            derived.append(
                {
                    "key": "gross_profit_derived",
                    "label": "Gross Profit (Derived)",
                    "statement": "derived",
                    "unit": rev_row["unit"],
                    "formula": "revenue - cost_of_revenue",
                    "values": gp_vals,
                }
            )

    def _add_margin(
        key: str, label: str, num_vals: dict[str, dict[str, Any]] | None, formula: str
    ) -> None:
        if rev_row is None or not num_vals:
            return
        vals: dict[str, dict[str, Any]] = {}
        for p in sorted_periods:
            rv = rev_row["values"].get(p)
            nv = num_vals.get(p)
            if rv and nv and _combinable(rv, nv) and float(rv["val"]) > 0:
                vals[p] = {
                    "val": round((float(nv["val"]) / float(rv["val"])) * 100.0, 2),
                    "unit": "%",
                    **_doubt(rv, nv),
                }
        if vals:
            derived.append(
                {
                    "key": key,
                    "label": label,
                    "statement": "derived",
                    "unit": "%",
                    "formula": formula,
                    "values": vals,
                }
            )

    _add_margin("gross_margin_pct", "Gross Margin %", effective_gp_vals, "gross_profit / revenue")
    _add_margin(
        "operating_margin_pct",
        "Operating Margin %",
        op_row["values"] if op_row else None,
        "operating_income / revenue",
    )
    _add_margin(
        "net_margin_pct",
        "Net Margin %",
        ni_row["values"] if ni_row else None,
        "net_income / revenue",
    )

    if ocf_row is not None and capex_row is not None:
        fcf_vals: dict[str, dict[str, Any]] = {}
        for p in sorted_periods:
            ov = ocf_row["values"].get(p)
            cv = capex_row["values"].get(p)
            if ov and cv and _combinable(ov, cv):
                fcf_vals[p] = {
                    "val": round(float(ov["val"]) - abs(float(cv["val"])), 2),
                    "unit": ov["unit"],
                    **_doubt(ov, cv),
                }
        if fcf_vals:
            derived.append(
                {
                    "key": "free_cash_flow",
                    "label": "Free Cash Flow",
                    "statement": "derived",
                    "unit": ocf_row["unit"],
                    "formula": "operating_cash_flow - abs(capex)",
                    "values": fcf_vals,
                }
            )

    def _add_yoy(key: str, label: str, src_row: dict[str, Any] | None, formula: str) -> None:
        if src_row is None:
            return
        vals: dict[str, dict[str, Any]] = {}
        all_vals = src_row["values"]
        for p in sorted_periods:
            prev_p = _prior_yoy_period(p, periodicity=periodicity)
            if not prev_p:
                continue
            cur = all_vals.get(p)
            prv = all_vals.get(prev_p)
            if cur and prv and cur.get("unit") == prv.get("unit") and float(prv["val"]) != 0:
                pct = ((float(cur["val"]) - float(prv["val"])) / abs(float(prv["val"]))) * 100.0
                vals[p] = {"val": round(pct, 2), "unit": "%", **_doubt(cur, prv)}
        if vals:
            derived.append(
                {
                    "key": key,
                    "label": label,
                    "statement": "derived",
                    "unit": "%",
                    "formula": formula,
                    "values": vals,
                }
            )

    _add_yoy(
        "revenue_yoy_pct", "Revenue YoY %", rev_row, "(revenue_t - revenue_t-1) / abs(revenue_t-1)"
    )
    _add_yoy(
        "net_income_yoy_pct",
        "Net Income YoY %",
        ni_row,
        "(net_income_t - net_income_t-1) / abs(net_income_t-1)",
    )

    return derived


def companyfacts_financial_accessions(facts_json: dict[str, Any]) -> set[str]:
    """Return accession numbers present under `us-gaap` or `ifrs-full` (ignoring `dei`/`ffd`)."""
    facts_root = facts_json.get("facts")
    if not isinstance(facts_root, dict):
        return set()
    accns: set[str] = set()
    for tax in SEC_FINANCIAL_FACT_TAXONOMIES:
        tax_block = facts_root.get(tax)
        if not isinstance(tax_block, dict):
            continue
        for cblock in tax_block.values():
            if not isinstance(cblock, dict):
                continue
            units = cblock.get("units")
            if not isinstance(units, dict):
                continue
            for entries in units.values():
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    accn = str(entry.get("accn") or "").strip()
                    if accn:
                        accns.add(accn)
    return accns


def _classify_fact_namespace(ns: str) -> str | None:
    lower = ns.lower().rstrip("/")
    if "fasb.org/us-gaap" in lower or lower.endswith("/us-gaap"):
        return "us-gaap"
    if "xbrl.ifrs.org/taxonomy/" in lower and lower.endswith("/ifrs-full"):
        return "ifrs-full"
    return None


def _is_dei_namespace(ns: str) -> bool:
    return "xbrl.sec.gov/dei" in ns.lower()


def _strip_measure_prefix(raw: str) -> str:
    cleaned = raw.strip()
    if ":" in cleaned:
        return cleaned.rsplit(":", 1)[-1].strip()
    return cleaned


def _decimals_rank(raw: str | None) -> int:
    if not raw:
        return -(10**9)
    s = raw.strip().upper()
    if s == "INF":
        return 10**9
    try:
        return int(s)
    except ValueError:
        return -(10**9)


def _normalize_cik_int(raw: str | None) -> int | None:
    if not raw:
        return None
    digits = raw.strip().lstrip("0")
    if not digits:
        return 0 if raw.strip().isdigit() else None
    try:
        return int(digits)
    except ValueError:
        return None


def parse_sec_xbrl_instance_xml(
    xml_bytes: bytes,
    *,
    accn: str,
    form: str,
    filed: str,
    expected_cik: int | None = None,
    period_end: str | None = None,
) -> dict[str, Any]:
    """Stream-parse non-dimensional `us-gaap`/`ifrs-full` numeric facts from SEC `*_htm.xml`."""
    base_result: dict[str, Any] = {
        "accn": accn,
        "form": form,
        "filed": filed,
        "skipped_reason": None,
        "facts": {},
    }
    if len(xml_bytes) > MAX_XBRL_XML_BYTES:
        base_result["skipped_reason"] = "too_large"
        return base_result

    contexts: dict[str, dict[str, Any]] = {}
    units: dict[str, str] = {}
    dei_values: dict[str, str] = {}
    raw_facts: list[tuple[str, str, str, str, int | float, int]] = []

    root_elem: ET.Element | None = None
    depth = 0
    try:
        for event, elem in ET.iterparse(io.BytesIO(xml_bytes), events=("start", "end")):
            if event == "start":
                if depth == 0:
                    root_elem = elem
                depth += 1
                continue

            depth -= 1
            if depth != 1:
                continue

            tag = elem.tag
            if isinstance(tag, str) and tag.startswith("{"):
                ns, local = tag[1:].split("}", 1)
                if ns == _XBRLI_NS and local == "context":
                    cid = (elem.get("id") or "").strip()
                    if cid:
                        has_dim = False
                        entity_el = elem.find(f"{{{_XBRLI_NS}}}entity")
                        ident_text = ""
                        if entity_el is not None:
                            ident_el = entity_el.find(f"{{{_XBRLI_NS}}}identifier")
                            if ident_el is not None and ident_el.text:
                                ident_text = ident_el.text.strip()
                            seg = entity_el.find(f"{{{_XBRLI_NS}}}segment")
                            if seg is not None and len(seg) > 0:
                                has_dim = True
                        scen = elem.find(f"{{{_XBRLI_NS}}}scenario")
                        if scen is not None and len(scen) > 0:
                            has_dim = True
                        if not has_dim:
                            period_el = elem.find(f"{{{_XBRLI_NS}}}period")
                            if period_el is not None:
                                start_t = (
                                    period_el.findtext(f"{{{_XBRLI_NS}}}startDate") or ""
                                ).strip()
                                end_t = (
                                    period_el.findtext(f"{{{_XBRLI_NS}}}endDate") or ""
                                ).strip()
                                inst_t = (
                                    period_el.findtext(f"{{{_XBRLI_NS}}}instant") or ""
                                ).strip()
                                final_end = (end_t or inst_t)[:10]
                                final_start = start_t[:10] if start_t else None
                                if final_end:
                                    contexts[cid] = {
                                        "start": final_start,
                                        "end": final_end,
                                        "cik": _normalize_cik_int(ident_text),
                                    }
                elif ns == _XBRLI_NS and local == "unit":
                    uid = (elem.get("id") or "").strip()
                    if uid:
                        measures = [
                            _strip_measure_prefix(m.text)
                            for m in elem.findall(f"{{{_XBRLI_NS}}}measure")
                            if m.text and m.text.strip()
                        ]
                        if measures:
                            units[uid] = measures[0]
                        else:
                            num = [
                                _strip_measure_prefix(m.text)
                                for m in elem.findall(
                                    f"{{{_XBRLI_NS}}}divide/{{{_XBRLI_NS}}}unitNumerator/{{{_XBRLI_NS}}}measure"
                                )
                                if m.text and m.text.strip()
                            ]
                            den = [
                                _strip_measure_prefix(m.text)
                                for m in elem.findall(
                                    f"{{{_XBRLI_NS}}}divide/{{{_XBRLI_NS}}}unitDenominator/{{{_XBRLI_NS}}}measure"
                                )
                                if m.text and m.text.strip()
                            ]
                            if num and den:
                                units[uid] = f"{num[0]}/{den[0]}"
                elif _is_dei_namespace(ns):
                    if local in {
                        "DocumentFiscalYearFocus",
                        "DocumentFiscalPeriodFocus",
                        "AmendmentDescription",
                        "EntityCentralIndexKey",
                    }:
                        text_val = (elem.text or "").strip()
                        if text_val and local not in dei_values:
                            dei_values[local] = text_val
                else:
                    tax = _classify_fact_namespace(ns)
                    if tax is not None and elem.get(_XSI_NIL_ATTR) != "true":
                        cref = (elem.get("contextRef") or "").strip()
                        uref = (elem.get("unitRef") or "").strip()
                        raw_txt = (elem.text or "").strip()
                        if cref and uref and raw_txt:
                            try:
                                num_val = float(raw_txt)
                            except ValueError:
                                num_val = math.nan
                            if math.isfinite(num_val):
                                val_out: int | float = (
                                    int(num_val) if num_val.is_integer() else num_val
                                )
                                raw_facts.append(
                                    (
                                        tax,
                                        local,
                                        cref,
                                        uref,
                                        val_out,
                                        _decimals_rank(elem.get("decimals")),
                                    )
                                )

            elem.clear()
            if root_elem is not None:
                root_elem.remove(elem)
    except ET.ParseError:
        base_result["skipped_reason"] = "parse_error"
        return base_result

    # Guard against Regulation S-X Rule 3-09 / 3-05 / 3-14 separate investee/acquired-business /A filings.
    if form.endswith("/A"):
        amend_desc = dei_values.get("AmendmentDescription", "")
        if amend_desc and _RULE_EXCLUSION_RE.search(amend_desc):
            base_result["skipped_reason"] = "rule_3_09"
            return base_result

    dei_cik = _normalize_cik_int(dei_values.get("EntityCentralIndexKey"))
    if expected_cik is not None and dei_cik is not None and dei_cik != int(expected_cik):
        base_result["skipped_reason"] = "cik_mismatch"
        return base_result

    # Resolve fy and fp from DEI metadata, falling back to period_end / filed.
    fy: int | None = None
    raw_fy = dei_values.get("DocumentFiscalYearFocus", "")
    if raw_fy.isdigit():
        fy = int(raw_fy)
    elif period_end and len(period_end) >= 4 and period_end[:4].isdigit():
        fy = int(period_end[:4])
    elif filed and len(filed) >= 4 and filed[:4].isdigit():
        fy = int(filed[:4])

    raw_fp = dei_values.get("DocumentFiscalPeriodFocus", "").upper()
    if raw_fp in {"FY", "Q1", "Q2", "Q3", "Q4"}:
        fp = raw_fp
    elif form in _ANNUAL_FORMS:
        fp = "FY"
    else:
        fp = ""

    # Deduplicate by (tax, concept, unit, start_or_none, end) keeping highest precision (decimals).
    deduped: dict[tuple[str, str, str, str | None, str], tuple[int, dict[str, Any]]] = {}
    for tax, local, cref, uref, val_out, dec_rank in raw_facts:
        ctx = contexts.get(cref)
        unit_name = units.get(uref)
        if ctx is None or not unit_name:
            continue
        if expected_cik is not None and ctx["cik"] is not None and ctx["cik"] != int(expected_cik):
            continue
        end_d = str(ctx["end"])
        start_d: str | None = ctx["start"]
        if start_d == end_d:
            start_d = None
        key = (tax, local, unit_name, start_d, end_d)
        prev = deduped.get(key)
        if prev is not None and prev[0] >= dec_rank:
            continue
        entry: dict[str, Any] = {
            "val": val_out,
            "end": end_d,
            "fy": fy,
            "fp": fp,
            "form": form,
            "filed": filed,
            "accn": accn,
        }
        if start_d is not None:
            entry["start"] = start_d
        deduped[key] = (dec_rank, entry)

    if not deduped:
        base_result["skipped_reason"] = "empty"
        return base_result

    out_facts: dict[str, dict[str, dict[str, list[dict[str, Any]]]]] = {}
    for (tax, local, unit_name, _start_d, _end_d), (_rank, entry) in sorted(
        deduped.items(),
        key=lambda kv: (kv[0][0], kv[0][1], kv[0][2], kv[0][4], kv[0][3] or ""),
    ):
        out_facts.setdefault(tax, {}).setdefault(local, {}).setdefault(unit_name, []).append(entry)

    base_result["facts"] = out_facts
    return base_result


def merge_company_facts_supplements(
    base_facts: dict[str, Any],
    supplements: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Deterministically merge parsed SEC XBRL XML supplements into a `companyfacts` JSON dict."""
    if not supplements:
        return base_facts

    merged = copy.deepcopy(base_facts)
    facts_root = merged.setdefault("facts", {})
    if not isinstance(facts_root, dict):
        facts_root = {}
        merged["facts"] = facts_root

    changed = False
    for supp in supplements:
        supp_facts = supp.get("facts")
        if not isinstance(supp_facts, dict) or not supp_facts:
            continue
        for tax, concepts in supp_facts.items():
            if not isinstance(concepts, dict):
                continue
            tax_block = facts_root.setdefault(tax, {})
            if not isinstance(tax_block, dict):
                continue
            for concept, unit_map in concepts.items():
                if not isinstance(unit_map, dict):
                    continue
                cblock = tax_block.setdefault(concept, {"units": {}})
                if not isinstance(cblock, dict):
                    continue
                units_dict = cblock.setdefault("units", {})
                if not isinstance(units_dict, dict):
                    continue
                for unit_name, new_entries in unit_map.items():
                    if not isinstance(new_entries, list) or not new_entries:
                        continue
                    existing = units_dict.setdefault(unit_name, [])
                    if not isinstance(existing, list):
                        continue
                    seen_keys = {
                        (
                            str(e.get("accn") or ""),
                            str(e.get("start") or ""),
                            str(e.get("end") or ""),
                            str(e.get("form") or ""),
                        )
                        for e in existing
                        if isinstance(e, dict)
                    }
                    added = False
                    for entry in new_entries:
                        if not isinstance(entry, dict):
                            continue
                        ek = (
                            str(entry.get("accn") or ""),
                            str(entry.get("start") or ""),
                            str(entry.get("end") or ""),
                            str(entry.get("form") or ""),
                        )
                        if ek in seen_keys:
                            continue
                        seen_keys.add(ek)
                        existing.append(dict(entry))
                        added = True
                        changed = True
                    if added:
                        existing.sort(
                            key=lambda e: (
                                str(e.get("end") or ""),
                                str(e.get("start") or ""),
                                str(e.get("filed") or ""),
                                str(e.get("accn") or ""),
                                str(e.get("form") or ""),
                            )
                        )

    return merged if changed else base_facts


# Expanded US-GAAP + IFRS concept map for the canonical multi-tier observation ledger.
# Tuple format: (metric_key, label, canonical_statement, concepts)
EXPANDED_XBRL_METRICS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    # Corporate P&L
    (
        "revenue",
        "Revenue",
        "pnl",
        (
            "Revenues",
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "RevenueFromContractWithCustomerIncludingAssessedTax",
            "RevenueFromContractsWithCustomers",
            "SalesRevenueNet",
            "SalesRevenueGoodsNet",
            "Revenue",
        ),
    ),
    (
        "cost_of_revenue",
        "Cost of Revenue",
        "pnl",
        ("CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfSales"),
    ),
    ("gross_profit", "Gross Profit", "pnl", ("GrossProfit",)),
    ("rd_expense", "R&D Expense", "pnl", ("ResearchAndDevelopmentExpense",)),
    (
        "sga_expense",
        "SG&A Expense",
        "pnl",
        (
            "SellingGeneralAndAdministrativeExpense",
            "GeneralAndAdministrativeExpense",
        ),
    ),
    (
        "operating_income",
        "Operating Income",
        "pnl",
        ("OperatingIncomeLoss", "ProfitLossFromOperatingActivities"),
    ),
    ("interest_expense", "Interest Expense", "pnl", ("InterestExpense", "FinanceCosts")),
    (
        "pretax_income",
        "Pre-Tax Income",
        "pnl",
        (
            "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
            "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
            "ProfitLossBeforeTax",
        ),
    ),
    (
        "income_tax",
        "Income Tax",
        "pnl",
        ("IncomeTaxExpenseBenefit", "IncomeTaxExpenseContinuingOperations"),
    ),
    (
        "net_income",
        "Net Income",
        "pnl",
        ("NetIncomeLoss", "ProfitLoss", "ProfitLossAttributableToOwnersOfParent"),
    ),
    (
        "eps_basic",
        "Basic EPS",
        "pnl",
        ("EarningsPerShareBasic", "BasicEarningsLossPerShare"),
    ),
    (
        "eps_diluted",
        "Diluted EPS",
        "pnl",
        ("EarningsPerShareDiluted", "DilutedEarningsLossPerShare"),
    ),
    (
        "diluted_shares",
        "Diluted Shares",
        "pnl",
        (
            "WeightedAverageNumberOfDilutedSharesOutstanding",
            "AdjustedWeightedAverageShares",
        ),
    ),
    # Bank P&L concepts (US-GAAP + IFRS)
    (
        "net_interest_income",
        "Net Interest Income",
        "pnl",
        (
            "InterestIncomeExpenseNet",
            "NetInterestIncome",
            "InterestRevenueCalculatedUsingEffectiveInterestMethod",
        ),
    ),
    (
        "net_fee_income",
        "Net Fee & Commission Income",
        "pnl",
        (
            "FeeAndCommissionIncome",
            "NetFeeAndCommissionIncome",
            "NoninterestIncome",
        ),
    ),
    (
        "loan_loss_provisions",
        "Loan Loss Provisions",
        "pnl",
        (
            "ProvisionForLoanLeaseAndOtherLosses",
            "ProvisionForLoanAndLeaseLosses",
            "ImpairmentLossImpairmentGainAndReversalOfImpairmentLossDeterminedInAccordanceWithIFRS9",
        ),
    ),
    # Corporate & Bank Balance Sheet
    (
        "cash",
        "Cash & Equivalents",
        "bs",
        ("CashAndCashEquivalentsAtCarryingValue", "CashAndCashEquivalents"),
    ),
    (
        "short_term_investments",
        "Short-Term Investments",
        "bs",
        (
            "MarketableSecuritiesCurrent",
            "ShortTermInvestments",
            "AvailableForSaleSecuritiesDebtSecuritiesCurrent",
        ),
    ),
    (
        "accounts_receivable",
        "Accounts Receivable",
        "bs",
        ("AccountsReceivableNetCurrent", "TradeAndOtherCurrentReceivables"),
    ),
    ("inventory", "Inventory", "bs", ("InventoryNet", "Inventories")),
    ("current_assets", "Current Assets", "bs", ("AssetsCurrent", "CurrentAssets")),
    ("total_assets", "Total Assets", "bs", ("Assets",)),
    (
        "current_liabilities",
        "Current Liabilities",
        "bs",
        ("LiabilitiesCurrent", "CurrentLiabilities"),
    ),
    (
        "short_term_debt",
        "Short-Term Debt",
        "bs",
        (
            "ShortTermBorrowings",
            "LongTermDebtCurrent",
            "DebtCurrent",
            "NotesPayableCurrent",
            "CommercialPaper",
        ),
    ),
    (
        "long_term_debt",
        "Long-Term Debt",
        "bs",
        (
            "LongTermDebtNoncurrent",
            "LongTermNotesAndLoans",
            "LongTermDebtAndCapitalLeaseObligations",
            "LongTermDebt",
            "NoncurrentBorrowings",
        ),
    ),
    (
        "minority_interest",
        "Minority Interest",
        "bs",
        (
            "MinorityInterest",
            "RedeemableNoncontrollingInterestEquityCarryingAmount",
            "NoncontrollingInterests",
        ),
    ),
    (
        "preferred_stock",
        "Preferred Stock",
        "bs",
        (
            "PreferredStockValue",
            "TemporaryEquityCarryingAmountAttributableToParent",
            "PreferredStockValueOutstanding",
        ),
    ),
    (
        "operating_lease_liabilities_current",
        "Operating Lease Liabilities (Current)",
        "bs",
        ("OperatingLeaseLiabilityCurrent",),
    ),
    (
        "operating_lease_liabilities_noncurrent",
        "Operating Lease Liabilities (Non-Current)",
        "bs",
        ("OperatingLeaseLiabilityNoncurrent",),
    ),
    ("total_liabilities", "Total Liabilities", "bs", ("Liabilities",)),
    (
        "stockholders_equity",
        "Stockholders' Equity",
        "bs",
        (
            "StockholdersEquity",
            "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
            "Equity",
        ),
    ),
    (
        "loans_and_advances",
        "Loans & Advances to Customers",
        "bs",
        ("LoansAndLeasesReceivableNetReportedAmount", "LoansAndAdvancesToCustomers"),
    ),
    ("customer_deposits", "Customer Deposits", "bs", ("Deposits", "DepositsFromCustomers")),
    # Cash Flow
    (
        "operating_cash_flow",
        "Operating Cash Flow",
        "cf",
        (
            "NetCashProvidedByUsedInOperatingActivities",
            "CashFlowsFromUsedInOperatingActivities",
        ),
    ),
    (
        "capex",
        "Capital Expenditures",
        "cf",
        (
            "PaymentsToAcquirePropertyPlantAndEquipment",
            "PaymentsToAcquireProductiveAssets",
            "PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets",
            "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
        ),
    ),
    (
        "depreciation_amortization",
        "Depreciation & Amortization",
        "cf",
        (
            "DepreciationDepletionAndAmortization",
            "DepreciationAndAmortization",
            "AdjustmentsForDepreciationAndAmortisationExpense",
        ),
    ),
    (
        "depreciation",
        "Depreciation",
        "cf",
        ("Depreciation",),
    ),
    (
        "amortization_intangibles",
        "Amortization of Intangibles",
        "cf",
        ("AmortizationOfIntangibleAssets",),
    ),
    (
        "stock_based_comp",
        "Stock-Based Compensation",
        "cf",
        ("ShareBasedCompensation", "AllocatedShareBasedCompensationExpense"),
    ),
    (
        "dividends_paid",
        "Dividends Paid",
        "cf",
        ("PaymentsOfDividends", "PaymentsOfDividendsCommonStock", "DividendsPaid"),
    ),
    (
        "share_repurchases",
        "Share Repurchases",
        "cf",
        ("PaymentsForRepurchaseOfCommonStock", "PurchaseOfTreasuryShares"),
    ),
    # Operating measures: what is contracted, committed and in stock at the period end.
    (
        "kpi:remaining_performance_obligations",
        "Remaining Performance Obligations",
        "kpi",
        ("RevenueRemainingPerformanceObligation",),
    ),
    (
        "kpi:deferred_revenue",
        "Deferred Revenue",
        "kpi",
        ("ContractWithCustomerLiability",),
    ),
    (
        "kpi:inventory_finished_goods",
        "Inventory: Finished Goods",
        "kpi",
        ("InventoryFinishedGoodsNetOfReserves", "InventoryFinishedGoods"),
    ),
    (
        "kpi:inventory_raw_materials",
        "Inventory: Raw Materials",
        "kpi",
        (
            "InventoryRawMaterialsNetOfReserves",
            "InventoryRawMaterialsAndSuppliesNetOfReserves",
            "InventoryRawMaterials",
        ),
    ),
    (
        "kpi:inventory_work_in_process",
        "Inventory: Work in Process",
        "kpi",
        ("InventoryWorkInProcessNetOfReserves", "InventoryWorkInProcess"),
    ),
    (
        "kpi:purchase_commitments",
        "Purchase Commitments",
        "kpi",
        (
            "UnrecordedUnconditionalPurchaseObligationBalanceSheetAmount",
            "PurchaseObligation",
            "PurchaseCommitmentRemainingMinimumAmountCommitted",
        ),
    ),
)

_ALL_SEC_FORMS = _ANNUAL_FORMS | _QUARTERLY_FORMS


def _classify_flow_duration(start: str, end: str) -> str | None:
    """Classify a flow entry duration into `'3M'`, `'6M'`, `'9M'`, or `'12M'`."""
    if not start or not end:
        return None
    try:
        days = (date.fromisoformat(end[:10]) - date.fromisoformat(start[:10])).days
    except ValueError:
        return None
    if 70 <= days <= 105:
        return "3M"
    if 160 <= days <= 200:
        return "6M"
    if 250 <= days <= 295:
        return "9M"
    if 330 <= days <= 385:
        return "12M"
    return None


def _parse_canonical_fy_fp(canonical: str) -> tuple[int, str] | None:
    m = re.match(r"^(\d{4})(FY|Q[1-4]|H[12])$", canonical)
    if not m:
        return None
    return int(m.group(1)), m.group(2)


def extract_sec_observations(
    facts_json: dict[str, Any],
    *,
    source_key: str,
    fy_end_month: int = 12,
    period_scheme: str = "calendar-q",
    doc_id_by_accn: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Extract normalized Tier-1 `financial_observations` from SEC `companyfacts` JSON.

    Uses `iso_date_to_fiscal_period` so `fiscal-q` issuers map to true fiscal years/quarters,
    preserves 3M/6M/9M/12M durations so YTD cash flows and Q4 (`FY - 9M`) can be derived,
    and includes `S-1`/`F-1` filings for newly listed issuers.
    """
    from filings_library.financials import sanitize_filed_date
    from filings_library.periods import iso_date_to_fiscal_period

    facts_root = facts_json.get("facts")
    if not isinstance(facts_root, dict):
        return []
    accn_map = doc_id_by_accn or {}
    observations: list[dict[str, Any]] = []

    for metric_key, label, statement, concepts in EXPANDED_XBRL_METRICS:
        is_flow = statement in ("pnl", "cf")
        # Notes tag operating measures at other dates too; a period's own value carries the
        # date of its statements.
        closing: dict[tuple[int, str], str] = {}
        if statement == "kpi":
            for o in observations:
                if o["statement"] in ("pnl", "bs"):
                    slot = (o["fiscal_year"], o["fiscal_period"])
                    closing[slot] = max(closing.get(slot, ""), o["period_end"])
        # Collect per unit so we pick the dominant reporting unit per metric (avoiding HKD/USD hijacks)
        by_unit: dict[str, list[dict[str, Any]]] = {}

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
                    for entry in entries:
                        if not isinstance(entry, dict):
                            continue
                        form = str(entry.get("form") or "")
                        if form not in _ALL_SEC_FORMS:
                            continue
                        end = str(entry.get("end") or "").strip()[:10]
                        val = entry.get("val")
                        if not end or not isinstance(val, (int, float)) or not math.isfinite(val):
                            continue
                        start = str(entry.get("start") or "").strip()[:10]
                        if statement == "kpi" and start:
                            continue
                        if is_flow:
                            duration = _classify_flow_duration(start, end)
                            if duration is None and not start:
                                if form in _ANNUAL_FORMS and _is_annual_flow_entry(entry, end):
                                    duration = "12M"
                                elif form in _QUARTERLY_FORMS and _is_quarterly_flow_entry(
                                    entry, end
                                ):
                                    duration = "3M"
                            if duration is None:
                                continue
                            # Guard: trailing-12-month (12M) disclosures on 10-Q/10-Q/A are TTM,
                            # never annual FY results, and must not fabricate FY or Q4 periods.
                            if duration == "12M" and form not in _ANNUAL_FORMS:
                                continue
                            form_family = (
                                "annual_report" if duration == "12M" else "quarterly_report"
                            )
                        else:
                            duration = "instant"
                            form_family = (
                                "annual_report" if form in _ANNUAL_FORMS else "quarterly_report"
                            )
                        canonical = iso_date_to_fiscal_period(
                            end,
                            form_family=form_family,
                            fy_end_month=fy_end_month,
                            period_scheme=period_scheme,
                        )
                        if not canonical:
                            continue
                        parsed = _parse_canonical_fy_fp(canonical)
                        if parsed is None:
                            continue
                        fy, fp = parsed
                        if statement == "kpi" and closing.get((fy, fp)) != end:
                            continue
                        # Guard: 12M flows belong to FY; 3M/6M/9M flows belong to Q1..Q4/H1
                        if duration == "12M" and fp != "FY":
                            fp = "FY"
                        if duration in ("3M", "6M", "9M") and fp == "FY":
                            continue
                        accn = str(entry.get("accn") or "")
                        filed = sanitize_filed_date(str(entry.get("filed") or ""))
                        raw_dec = entry.get("decimals")
                        decimals = int(raw_dec) if isinstance(raw_dec, (int, float)) else None
                        by_unit.setdefault(unit_name, []).append(
                            {
                                "source_key": source_key,
                                "statement": statement,
                                "metric_key": metric_key,
                                "label": label,
                                "fiscal_year": fy,
                                "fiscal_period": fp,
                                "period_end": end,
                                "duration": duration,
                                "basis": "reported",
                                "value": float(val),
                                "currency": unit_name,
                                "scale": 1,
                                "decimals": decimals,
                                "document_id": accn_map.get(accn, ""),
                                "locator": "",
                                "tier": 1,
                                "source_method": "sec_xbrl",
                                "concept": f"{taxonomy}:{concept}",
                                "verification_status": "verified",
                                "filed_date": filed,
                                "_rank": concept_rank,
                                "_form": form,
                            }
                        )

        if not by_unit:
            continue

        # Select dominant reporting unit for this metric
        def _unit_score(u_name: str) -> tuple[int, str, int, str]:
            items = by_unit[u_name]
            periods = {(i["fiscal_year"], i["fiscal_period"]) for i in items}
            max_filed = max((str(i["filed_date"]) for i in items), default="")
            return (len(periods), max_filed, len(items), u_name)

        chosen_unit = max(by_unit.keys(), key=_unit_score)
        # Deduplicate per (fy, fp, duration, document_id) preferring highest precision, latest filed, lowest concept_rank
        dedup: dict[tuple[int, str, str, str], dict[str, Any]] = {}
        for item in by_unit[chosen_unit]:
            dk = (
                int(item["fiscal_year"]),
                str(item["fiscal_period"]),
                str(item["duration"]),
                str(item["document_id"]),
            )
            prev = dedup.get(dk)
            item_score = (
                str(item["filed_date"]),
                int(item["decimals"]) if item["decimals"] is not None else -999,
                -int(item["_rank"]),
            )
            prev_score = (
                (
                    str(prev["filed_date"]),
                    int(prev["decimals"]) if prev["decimals"] is not None else -999,
                    -int(prev["_rank"]),
                )
                if prev is not None
                else None
            )
            if prev is None or (prev_score is not None and item_score > prev_score):
                dedup[dk] = item

        for item in dedup.values():
            observations.append({k: v for k, v in item.items() if not k.startswith("_")})

    return observations
