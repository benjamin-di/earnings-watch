"""Revenue and operating income by segment, product and region, straight from SEC XBRL.

Every breakdown is reconciled with the reported total. Issuers tag subtotals next to their
parts ("Google advertising" beside Search, YouTube and Network). Which line belongs to which
subtotal comes from the filing's own definition linkbase and table order, never from finding
numbers that happen to add up.
"""

from __future__ import annotations

import io
import math
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from typing import Any

SEGMENT_EXTRACTOR_VERSION = "segments-2"

_XBRLI = "{http://www.xbrl.org/2003/instance}"
_XBRLDI = "{http://xbrl.org/2006/xbrldi}"
_LINK = "{http://www.xbrl.org/2003/linkbase}"
_XLINK = "{http://www.w3.org/1999/xlink}"
_REVENUE = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "Revenues",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "Revenue",
    "SalesRevenueNet",
)
_OPERATING_INCOME = ("OperatingIncomeLoss", "ProfitLossFromOperatingActivities")
_METRIC = {
    **dict.fromkeys(_REVENUE, "revenue"),
    **dict.fromkeys(_OPERATING_INCOME, "operating_income"),
}
_AXIS = {
    "StatementBusinessSegmentsAxis": "segment",
    "SegmentsAxis": "segment",
    "ProductOrServiceAxis": "product",
    "ProductsAndServicesAxis": "product",
    "StatementGeographicalAxis": "region",
    "GeographicalAreasAxis": "region",
}
_NEUTRAL_MEMBERS = {
    "OperatingSegmentsMember",
    "ReportableSegmentsMember",
    "ReportableSegmentMember",
}
_RECONCILING = {
    "IntersegmentEliminationMember": "Intersegment eliminations",
    "CorporateNonSegmentMember": "Corporate and other",
    "CorporateAndOtherMember": "Corporate and other",
    "MaterialReconcilingItemsMember": "Reconciling items",
    "SegmentReconcilingItemsMember": "Reconciling items",
}
_COUNTRIES = {
    "US": "United States",
    "CN": "China",
    "TW": "Taiwan",
    "JP": "Japan",
    "KR": "South Korea",
    "SG": "Singapore",
    "NL": "Netherlands",
    "DE": "Germany",
    "GB": "United Kingdom",
    "IE": "Ireland",
    "HK": "Hong Kong",
}
TIE_TOLERANCE = 0.005


def parse_segment_facts(xml_bytes: bytes, *, cik: int | None = None) -> list[dict[str, Any]]:
    """Return revenue and operating income facts with at most one member per breakdown axis.

    `cik` drops the figures of co-registrants that share a combined filing.
    """
    contexts: dict[str, tuple[dict[str, str], str, str, str]] = {}
    units: dict[str, str] = {}
    raw: list[tuple[str, str, str, str, float]] = []
    root: ET.Element | None = None
    depth = 0
    for event, elem in ET.iterparse(io.BytesIO(xml_bytes), events=("start", "end")):
        if event == "start":
            root = elem if depth == 0 else root
            depth += 1
            continue
        depth -= 1
        if depth != 1:
            continue
        tag = str(elem.tag)
        local = tag.rsplit("}", 1)[-1]
        if tag == f"{_XBRLI}context":
            parsed = _context(elem, cik)
            if parsed is not None:
                contexts[str(elem.get("id"))] = parsed
        elif tag == f"{_XBRLI}unit":
            measure = elem.findtext(f"{_XBRLI}measure") or ""
            units[str(elem.get("id"))] = measure.rsplit(":", 1)[-1].strip()
        elif local in _METRIC and elem.text:
            try:
                value = float(elem.text)
            except ValueError:
                value = math.nan
            if math.isfinite(value):
                raw.append(
                    (
                        _METRIC[local],
                        local,
                        str(elem.get("contextRef")),
                        str(elem.get("unitRef")),
                        value,
                    )
                )
        elem.clear()
        if root is not None:
            root.remove(elem)

    facts: dict[tuple[Any, ...], dict[str, Any]] = {}
    for metric, concept, context_id, unit_id, value in raw:
        context = contexts.get(context_id)
        unit = units.get(unit_id, "")
        if context is None or not re.fullmatch(r"[A-Z]{3}", unit):
            continue
        members, view, start, end = context
        key = (concept, view, start, end, unit, tuple(sorted(members.items())))
        facts.setdefault(
            key,
            {
                "metric": metric,
                "concept": concept,
                "view": view,
                "start": start,
                "end": end,
                "unit": unit,
                "members": members,
                "value": value,
            },
        )
    return list(facts.values())


def _context(elem: ET.Element, cik: int | None) -> tuple[dict[str, str], str, str, str] | None:
    """Return `(members, view, start, end)`; None for contexts that are no line of a breakdown.

    `view` tells figures tagged as operating segments (before eliminations) from plain ones.
    """
    period = elem.find(f"{_XBRLI}period")
    start = (period.findtext(f"{_XBRLI}startDate") or "")[:10] if period is not None else ""
    end = (period.findtext(f"{_XBRLI}endDate") or "")[:10] if period is not None else ""
    if not start or not end or elem.find(f".//{_XBRLDI}typedMember") is not None:
        return None
    entity = (elem.findtext(f"{_XBRLI}entity/{_XBRLI}identifier") or "").strip()
    if cik is not None and entity.isdigit() and int(entity) != cik:
        return None
    members: dict[str, str] = {}
    view = "plain"
    for item in elem.iter(f"{_XBRLDI}explicitMember"):
        axis = str(item.get("dimension")).rsplit(":", 1)[-1]
        member = (item.text or "").strip().rsplit(":", 1)[-1]
        if axis not in _AXIS and axis != "ConsolidationItemsAxis":
            return None
        if member in _NEUTRAL_MEMBERS:
            view = "operating"
        elif axis in _AXIS:
            members[_AXIS[axis]] = member
        elif member in _RECONCILING:
            members["reconciling"] = member
        else:
            return None
    if view == "operating" and not members:
        return None  # The sum of all segments is neither a line nor the consolidated total.
    return members, view, start, end


def member_label(member: str, labels: Mapping[str, str]) -> str:
    """Issuer's own label without the "[Member]" suffix, else a readable version of the name."""
    if member in _RECONCILING:
        return _RECONCILING[member]
    if member in _COUNTRIES:
        return _COUNTRIES[member]
    label = re.sub(r"\s*\[Member\]\s*$", "", labels.get(member, "")).strip()
    if label:
        return label
    words = re.sub(r"(Segment)?Member$", "", member)
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", words).strip() or member


def parse_member_tables(linkbase: bytes) -> list[list[list[str]]]:
    """Return the issuer's tables as ordered `[member, parent]` pairs ("" for top-level lines)."""
    try:
        root = ET.fromstring(linkbase)
    except ET.ParseError:
        return []
    tables: list[list[list[str]]] = []
    for link in root.iter(f"{_LINK}definitionLink"):
        names = {
            str(loc.get(f"{_XLINK}label")): str(loc.get(f"{_XLINK}href"))
            .rsplit("#", 1)[-1]
            .split("_", 1)[-1]
            for loc in link.findall(f"{_LINK}loc")
        }
        children: dict[str, list[tuple[float, str]]] = {}
        for arc in link.findall(f"{_LINK}definitionArc"):
            if str(arc.get(f"{_XLINK}arcrole")).endswith("/domain-member"):
                parent = names.get(str(arc.get(f"{_XLINK}from")), "")
                child = names.get(str(arc.get(f"{_XLINK}to")), "")
                children.setdefault(parent, []).append((float(arc.get("order") or 0), child))
        lines: list[list[str]] = []

        def walk(parent: str, shown_parent: str, seen: frozenset[str]) -> None:
            for _order, child in sorted(children.get(parent, [])):
                if (child.endswith("Member") or child in _COUNTRIES) and child not in seen:
                    lines.append([child, shown_parent])
                    walk(child, child, seen | {child})

        for domain in children:
            if domain.endswith("Domain"):
                walk(domain, "", frozenset())
        if len(lines) >= 2 and lines not in tables:
            tables.append(lines)
    return tables


def _same(a: float, b: float, terms: int) -> bool:
    """Equal up to rounding: each printed term may be off by half a unit of its last digit."""
    unit = 1e6 if abs(b) >= 1e8 else 1e3
    return abs(a - b) <= unit * (terms + 1) / 2


def _roles(
    lines: Sequence[tuple[str, str]], values: Mapping[str, float], *, infer_subtotals: bool
) -> dict[str, str]:
    """Classify the lines of one table as `part`, `subtotal` or `detail` (an "of which" line)."""
    parent_of = {m: parent if parent in values else "" for m, parent in lines}
    order = [m for m, _parent in lines]
    # Flat tables print a subtotal right after its parts.
    for idx, member in enumerate(order if infer_subtotals else []):
        if any(p == member for p in parent_of.values()):
            continue
        run: list[str] = []
        for earlier in reversed(order[:idx]):
            if parent_of[earlier] != parent_of[member]:
                break
            run.append(earlier)
            if len(run) >= 2 and _same(sum(values[m] for m in run), values[member], len(run)):
                parent_of.update(dict.fromkeys(run, member))
                break
    roles: dict[str, str] = {}

    def assign(member: str, inherited: str) -> None:
        kids = [m for m in order if parent_of[m] == member]
        complete = bool(kids) and _same(sum(values[k] for k in kids), values[member], len(kids))
        roles[member] = inherited if inherited == "detail" else "subtotal" if complete else "part"
        for kid in kids:
            assign(kid, "detail" if inherited == "detail" or not complete else "part")

    for member in order:
        if not parent_of[member]:
            assign(member, "part")
    return roles


def _set_aside_one_detail(roles: dict[str, str], values: Mapping[str, float], total: float) -> None:
    """Issuers add one "of which" line to a table, e.g. United States under US & Canada.

    It is recognised only when leaving out exactly that line makes the rest equal the total.
    """
    parts = [m for m, role in roles.items() if role == "part"]
    excess = sum(values[m] for m in parts) - total
    if len(parts) < 4 or _same(excess, 0.0, len(parts)):
        return
    matching = [m for m in parts if _same(values[m], excess, len(parts))]
    if len(matching) == 1:
        roles[matching[0]] = "detail"


_Score = tuple[bool, int, bool, int, float]
_Lines = list[tuple[str, str, int]]


def _layout(
    values: Mapping[str, float], tables: Sequence[Sequence[Sequence[str]]], total: float
) -> tuple[_Score, _Lines, float] | None:
    """Choose the issuer table that explains the total best: `(score, [(member, role, level)], gap)`."""
    reconciling = [m for m in values if m in _RECONCILING]
    lines_of_business = [m for m in values if m not in _RECONCILING]
    # A parent stated in any table holds in every reading; ignoring it would count lines twice.
    parents: dict[str, str] = {}
    for table in tables:
        for member, parent in table:
            if member in values and parent in values and parents.get(parent) != member:
                parents.setdefault(member, parent)
    candidates = [[m for m, _p in table if m in lines_of_business] for table in tables]
    # Products listed for one segment are completed by the other segments.
    candidates += [[*c, *(m for m in lines_of_business if m not in c)] for c in candidates if c]
    # Without a table that lists these lines, all that is left is to show them side by side.
    candidates.append(lines_of_business)
    best: tuple[_Score, _Lines, float] | None = None
    for number, members in enumerate(candidates):
        if len(members) < 2 or len(set(members)) != len(members):
            continue
        structured = number < len(candidates) - 1
        lines = [(m, parents.get(m, "") if parents.get(m) in members else "") for m in members]
        for infer in (True, False):
            roles = _roles(lines, values, infer_subtotals=infer)
            if structured:
                _set_aside_one_detail(roles, values, total)
            parts = sum(values[m] for m, role in roles.items() if role == "part")
            for extra in ([], reconciling) if reconciling else ([],):
                gap = total - parts - sum(values[m] for m in extra)
                ties = _ties(gap, total)
                count = sum(role == "part" for role in roles.values())
                # Without a tie, a complete table with a gap beats a shorter one that happens
                # to be closer.
                score = (ties, count if ties else 0, structured, len(lines), -abs(gap))
                if best is None or score > best[0]:
                    layout = [(m, roles[m], int(bool(parent))) for m, parent in lines]
                    layout += [(m, "reconciling", 0) for m in extra]
                    best = (score, layout, gap)
    return best


def _ties(gap: float, total: float) -> bool:
    return abs(gap) <= abs(total) * TIE_TOLERANCE


def _breakdown(facts: Sequence[Mapping[str, Any]], axis: str) -> dict[str, float]:
    """Values per member of one axis in one period, including reconciling lines for segments."""
    out: dict[str, float] = {}
    nested: dict[str, float] = {}
    split: set[str] = set()
    for fact in facts:
        members = fact["members"]
        if set(members) == {axis}:
            out[members[axis]] = float(fact["value"])
        elif axis == "segment" and set(members) == {"reconciling"}:
            out[members["reconciling"]] = float(fact["value"])
        elif axis == "product" and set(members) == {"product", "segment"}:
            nested[members["product"]] = nested.get(members["product"], 0.0) + float(fact["value"])
            split.add(members["segment"])
    if axis == "product" and len(nested) >= 2 and not out:
        # Alphabet and Meta split products inside one segment; the other segments complete them.
        others = _breakdown(facts, "segment")
        return {**nested, **{m: v for m, v in others.items() if m not in split}}
    return out


def _reported_total(facts: Sequence[Mapping[str, Any]]) -> float | None:
    """Consolidated figure; contract revenue is only a part when total revenue is also tagged."""
    totals = {str(f["concept"]): float(f["value"]) for f in facts if not f["members"]}
    for concept in ("Revenues", "Revenue"):
        if concept in totals:
            return totals[concept]
    return max(totals.values()) if totals else None


def _readings(facts: Sequence[Mapping[str, Any]], axis: str) -> Iterable[dict[str, float]]:
    """Candidate breakdowns, each from one concept and one view so that no figures are blended."""
    concepts = list(dict.fromkeys(str(f["concept"]) for f in facts if f["members"]))
    for concept in concepts:
        own = [f for f in facts if f["concept"] == concept]
        for view in ("plain", "operating"):
            yield _breakdown(
                [f for f in own if f["view"] == view or "reconciling" in f["members"]], axis
            )
        # Some tables tag only part of their lines as operating segments; use both views when
        # they never disagree about a line.
        plain, operating = (
            {tuple(sorted(f["members"].items())): f["value"] for f in own if f["view"] == v}
            for v in ("plain", "operating")
        )
        if all(operating.get(k, v) == v for k, v in plain.items()):
            yield _breakdown(own, axis)


def _covers(end: str, months: int, fy_end_month: int) -> bool:
    """True for a fiscal quarter, half, nine months or year; false for trailing windows."""
    day = date.fromisoformat(end)
    month = day.month if day.day > 7 else (day.month - 2) % 12 + 1
    elapsed = (month - fy_end_month - 1) % 12 + 1
    return elapsed % 3 == 0 and (months == 3 or elapsed == months)


def segment_tables(
    filings: Iterable[Mapping[str, Any]], *, fy_end_month: int = 12
) -> dict[str, dict[tuple[str, str], dict[str, Any]]]:
    """Merge filings into `{axis: {(metric, period): table}}`; a later filing restates an earlier.

    Each filing is `{filed, document_id, labels, tables, facts}`. Tables carry `lines` (member →
    label, value, role), `total`, `gap` and `ties`. Periods are named by the year in which the
    fiscal year ends, as in every other view of the library.
    """
    from filings_library.periods import iso_date_to_fiscal_period

    tables: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
    for filing in sorted(filings, key=lambda f: str(f.get("filed") or "")):
        grouped: dict[tuple[str, str, str, str], list[Mapping[str, Any]]] = {}
        for fact in filing.get("facts") or []:
            key = (fact["metric"], fact["start"], fact["end"], fact["unit"])
            grouped.setdefault(key, []).append(fact)
        labels = filing.get("labels") or {}
        for (metric, start, end, unit), facts in grouped.items():
            months = round((date.fromisoformat(end) - date.fromisoformat(start)).days / 30.4)
            total = _reported_total(facts)
            if total is None or not _covers(end, months, fy_end_month):
                continue
            period = iso_date_to_fiscal_period(
                end,
                form_family="annual_report" if months == 12 else "quarterly_report",
                fy_end_month=fy_end_month,
            )
            label = str(period) if months in (3, 12) else f"{period}-{months}M"
            for axis in ("segment", "product", "region"):
                found = [
                    (layout, values)
                    for values in _readings(facts, axis)
                    if len(values) >= 2
                    and (layout := _layout(values, filing.get("tables") or [], total)) is not None
                ]
                if not found:
                    continue
                (_score, lines, gap), values = max(found, key=lambda f: f[0][0])
                tables.setdefault(axis, {})[(metric, label)] = {
                    "lines": {
                        member: {
                            "label": member_label(member, labels),
                            "value": values[member],
                            "role": role,
                            "level": level,
                        }
                        for member, role, level in lines
                    },
                    "total": total,
                    "gap": round(gap, 2),
                    "ties": _ties(gap, total),
                    "unit": unit,
                    "end": end,
                    "document_id": str(filing.get("document_id") or ""),
                }
    for table in tables.values():
        _derive_fourth_quarters(table)
    return tables


def _added(lines: Mapping[str, Mapping[str, Any]]) -> float:
    return sum(ln["value"] for ln in lines.values() if ln["role"] in ("part", "reconciling"))


def _derive_fourth_quarters(table: dict[tuple[str, str], dict[str, Any]]) -> None:
    """Q4 = full year minus nine months, only when both tie and list the same parts."""
    for (metric, period), year in list(table.items()):
        if not period.endswith("FY"):
            continue
        fourth, nine = f"{period[:4]}Q4", table.get((metric, f"{period[:4]}Q3-9M"))
        if (metric, fourth) in table or nine is None or not (year["ties"] and nine["ties"]):
            continue
        if year["unit"] != nine["unit"]:
            continue

        def parts(source: Mapping[str, Any]) -> set[str]:
            return {m for m, ln in source["lines"].items() if ln["role"] in ("part", "reconciling")}

        if parts(year) != parts(nine):
            continue
        lines = {
            m: {**line, "value": line["value"] - nine["lines"][m]["value"]}
            for m, line in year["lines"].items()
            if m in nine["lines"]
        }
        total = year["total"] - nine["total"]
        # Small differences that pass for a year can matter in a single quarter.
        gap = total - _added(lines)
        table[(metric, fourth)] = {
            **year,
            "lines": lines,
            "total": total,
            "gap": round(gap, 2),
            "ties": _ties(gap, total),
            "derived": True,
        }


def _line_value(table: Mapping[str, Any] | None, member: str, unit: str) -> float | None:
    if table is None or table["unit"] != unit or member not in table["lines"]:
        return None
    return float(table["lines"][member]["value"])


def present_segments(
    filings: Iterable[Mapping[str, Any]],
    *,
    periodicity: str,
    max_periods: int = 8,
    fy_end_month: int = 12,
) -> dict[str, Any]:
    """Client payload: one block per axis with growth, share and margin where they are defined."""
    tables = segment_tables(filings, fy_end_month=fy_end_month)
    annual = periodicity == "annual"
    blocks: list[dict[str, Any]] = []
    for axis, title in (
        ("segment", "By segment"),
        ("product", "By product"),
        ("region", "By region"),
    ):
        table = tables.get(axis, {})
        periods = sorted(
            {
                p
                for _m, p in table
                if (p.endswith("FY") if annual else re.fullmatch(r"\d{4}Q[1-4]", p))
            },
            reverse=True,
        )
        shown = periods[:max_periods]
        if not shown:
            continue
        for metric in ("revenue", "operating_income"):
            cells = {p: table[(metric, p)] for p in shown if (metric, p) in table}
            if not cells:
                continue
            newest = cells[max(cells)]
            # Amounts in another currency cannot share a column header, growth rate or margin.
            unit = newest["unit"]
            cells = {p: c for p, c in cells.items() if c["unit"] == unit}
            # The issuer's own order, then lines only older filings have.
            order = list(newest["lines"])
            for period in sorted(cells, reverse=True):
                order += [m for m in cells[period]["lines"] if m not in order]
            rows = []
            for member in order:
                present = {p: c["lines"][member] for p, c in cells.items() if member in c["lines"]}
                latest = present[max(present)]
                values: dict[str, Any] = {}
                for period, line in present.items():
                    cell: dict[str, Any] = {"val": line["value"]}
                    total = cells[period]["total"]
                    if metric == "revenue" and total:
                        cell["share_pct"] = round(100.0 * line["value"] / total, 1)
                    prior = table.get((metric, f"{int(period[:4]) - 1}{period[4:]}"))
                    before = _line_value(prior, member, unit)
                    if before and before > 0 and metric == "revenue":
                        cell["yoy_pct"] = round(100.0 * (line["value"] / before - 1.0), 1)
                    if line["role"] != latest["role"]:
                        cell["role"] = line["role"]
                    revenue = _line_value(table.get(("revenue", period)), member, unit)
                    if metric == "operating_income" and revenue and revenue > 0:
                        margin = 100.0 * line["value"] / revenue
                        if abs(margin) <= 100.0:  # -977% of a tiny line says nothing.
                            cell["margin_pct"] = round(margin, 1)
                    values[period] = cell
                rows.append(
                    {
                        "key": member,
                        "label": latest["label"],
                        "role": latest["role"],
                        "level": latest["level"],
                        "values": values,
                    }
                )
            blocks.append(
                {
                    "axis": axis,
                    "title": title,
                    "metric": metric,
                    "unit": unit,
                    "periods": [p for p in shown if p in cells],
                    "rows": rows,
                    "totals": {p: c["total"] for p, c in cells.items()},
                    "checks": {
                        p: {
                            "ties": c["ties"],
                            "gap": c["gap"],
                            "derived": bool(c.get("derived")),
                            "regrouped": any(
                                p in r["values"] and "role" in r["values"][p] for r in rows
                            ),
                        }
                        for p, c in cells.items()
                    },
                    "document_ids": {p: c["document_id"] for p, c in cells.items()},
                }
            )
    return {"available": bool(blocks), "blocks": blocks}
