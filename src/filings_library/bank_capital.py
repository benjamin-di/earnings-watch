"""Bind explicit group capital disclosures to the corresponding dated CET1 observations."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date
from typing import Any

from filings_library.bank_prudential import PRUDENTIAL_REPORTS, prudential_inputs

__all__ = [
    "PRUDENTIAL_REPORTS",
    "attach_disclosures",
    "prudential_inputs",
    "reconcile_capital_rows",
]

# Require the issuer's dated statement, including the bucket adjustment if one is shown.
_BUFFER = re.compile(
    r"\bmda buffer (\d)q(\d{2}) of (\d{1,4})\s*bps "
    r"\(including a gap of (\d{1,4})\s*bps vs\. [\d.]+% at1 bucket requirement\) "
    r"computed vs\. mda requirement at (\d{1,2}\.\d{1,3})% as of \1q\2\b"
)
_DISTANCE = re.compile(
    r"\b(\d{1,4})\s*bps? distance to mda based on a (?:lower|higher) q(\d) (\d{4}) cet1 ratio "
    r"of (\d{1,2}\.\d{1,3})% .{0,90}?mda requirement (?:rose|fell) from [\d.]+% in q\d to (\d{1,2}\.\d{1,3})% in q\2\b"
)
_TABLE = re.compile(
    r"type cet1 total tier 1 total capital .{0,550}?mda threshold(?: \([\d, ]+\))? "
    r"(\d{1,2}\.\d{1,3})% n/a n/a overall capital requirement [\d.]+% [\d.]+% [\d.]+% "
    r"capital ratios at (\d+ [a-z]+ \d{4}) (\d{1,2}\.\d{1,3})% [\d.]+% [\d.]+% "
    r"headroom(?: \([\d, ]+\))? (\d{1,2}\.\d{1,3})% [\d.]+% [\d.]+%"
)
_ESTIMATES = re.compile(
    r"estimated cet1 ratio as at (\d+ [a-z]+ \d{4}) stood at (\d{1,2}\.\d{1,3})% phased-in and (\d{1,2}\.\d{1,3})% fully implemented"
)
_TRANSITIONAL = re.compile(
    r"regulatory common equity tier 1 capital \(cet1\) ratio on a transitional basis stood at "
    r"(\d{1,2}\.\d{1,3})% as at (\d+ [a-z]+ \d{4})"
)
_REQUIREMENT = re.compile(
    r"as at (\d+ [a-z]+ \d{4}), the group['’]s minimum phased in cet1 capital ratio requirement is set at (\d{1,2}\.\d{1,3})%"
)
_OTHER_SCOPE = re.compile(
    r"\b(?:bank[- ]only|subsidiary|prudential conglomerate|standalone|pro[- ]forma|fully loaded|fully implemented)\b"
)


def attach_disclosures(
    observations: list[dict[str, Any]], pages: Iterable[tuple[str, str, str, str]]
) -> None:
    """Use source pages as evidence only. Repeated issuer statements do not verify each other."""
    ratios = [
        o
        for o in observations
        if o.get("metric_key") == "cet1_ratio" and o.get("statement") == "capital"
    ]
    candidates: dict[str, list[dict[str, Any]]] = {}
    for doc, locator, text, end in pages:
        if "cet1" not in text.lower():
            continue
        line = " ".join(text.lower().split())
        when = date.fromisoformat(end)
        quarter = str(when.month // 3)
        label = when.strftime("%d %B %Y").lower()
        for match in _ESTIMATES.finditer(line):
            if match[1] == label and not _OTHER_SCOPE.search(
                line[max(0, match.start() - 80) : match.start()]
            ):
                for o in ratios:
                    basis = o.get("basis")
                    if o.get("period_end") == end and basis in ("phased_in", "fully_implemented"):
                        if (
                            abs(
                                float(o["value"]) * 100
                                - float(match[2 if basis == "phased_in" else 3])
                            )
                            < 0.005
                        ):
                            o["estimate_evidence"] = {"document_id": doc, "locator": locator}
        if _OTHER_SCOPE.search(line):
            continue
        ratio_match = _TRANSITIONAL.search(line)
        minimum = _REQUIREMENT.search(line)
        if ratio_match and minimum and minimum[1] == ratio_match[2] == label:
            # A separate table can contain both parent and bank-only columns. Assign
            # the basis only to the same report's group values confirmed in prose.
            named = {"cet1_ratio": float(ratio_match[1]), "cet1_mda_requirement": float(minimum[2])}
            for obs in observations:
                metric = obs.get("metric_key", "")
                if (
                    metric in named
                    and obs.get("document_id") == doc
                    and obs.get("period_end") == end
                    and obs.get("basis") == "reported"
                    and abs(float(obs["value"]) * 100 - named[metric]) < 0.005
                ):
                    obs["basis"] = "phased_in"
        found: list[tuple[float, float, int, int]] = []
        for m in _BUFFER.finditer(line):
            if m[1] == quarter and m[2] == end[2:4]:
                found.append(
                    (float(m[5]) + (int(m[3]) + int(m[4])) / 100, float(m[5]), int(m[3]), int(m[4]))
                )
        for m in _DISTANCE.finditer(line):
            if m[2] == quarter and m[3] == end[:4]:
                found.append((float(m[4]), float(m[5]), int(m[1]), 0))
        for m in _TABLE.finditer(line):
            if m[2] == label and "group" in line:
                found.append((float(m[3]), float(m[1]), round(float(m[4]) * 100), 0))
        for ratio, requirement, bps, gap in found:
            if not 0 < requirement < ratio < 100 or round((ratio - requirement) * 100) != bps + gap:
                continue
            candidates.setdefault(end, []).append(
                dict(
                    document_id=doc,
                    locator=locator,
                    period_end=end,
                    ratio_pct=ratio,
                    requirement_pct=requirement,
                    headroom_bps=bps,
                    at1_gap_bps=gap,
                    scope="group",
                    basis="reported",
                )
            )
    for obs in ratios:
        matches = candidates.get(str(obs.get("period_end")))
        if not matches or obs.get("basis", "reported") != "reported":
            continue
        value = float(obs["value"])
        if len({(x["headroom_bps"], x["requirement_pct"], x["at1_gap_bps"]) for x in matches}) > 1:
            obs["mda_conflict"] = True
        elif abs((value * 100 if value <= 1 else value) - matches[0]["ratio_pct"]) <= 0.005:
            obs["mda_evidence"] = matches[0]
        else:
            obs["mda_conflict"] = True


def reconcile_capital_rows(statements: dict[str, Any]) -> None:
    """Reflect a disclosure correction in the dated ratio table, including LTM aliases."""
    inputs = statements["valuation_inputs"]
    end = inputs.get("cet1_ratio_period_end")
    if not end:
        return
    rows = statements["ratios"]
    indexed = {r["key"]: r for r in rows}
    periods = [
        p
        for p, cell in indexed.get("cet1_ratio_pct", {}).get("values", {}).items()
        if cell.get("end") == end
    ]
    if not periods:
        return
    evidence = inputs.get("cet1_mda_evidence") or {}
    if "cet1_mda_headroom_bps" not in indexed and inputs.get("cet1_mda_headroom_bps") is not None:
        row = dict(
            key="cet1_mda_headroom_bps",
            label="CET1 MDA Headroom",
            section="Capital & Funding",
            format="bps",
            unit="bps",
            formula="Distance to distribution restrictions",
            values={},
        )
        rows.append(row)
        indexed[row["key"]] = row
    for metric in ("cet1_ratio_pct", "cet1_capital", "cet1_mda_headroom_bps"):
        if metric not in indexed:
            continue
        if metric == "cet1_capital" and (
            end != inputs.get("bs_period_end") or inputs.get(metric) is None
        ):
            continue
        cells = indexed[metric]["values"]
        headroom = metric == "cet1_mda_headroom_bps"
        for period in periods:
            if cells.get(period, {}).get("end", end) != end:
                continue
            if inputs.get(metric) is None:
                cells.pop(period, None)
                continue
            status = inputs.get(
                "cet1_mda_headroom_verification_status"
                if headroom
                else "cet1_ratio_verification_status"
            )
            detail = evidence if headroom else inputs.get("cet1_scope_evidence") or {}
            if not detail and metric == "cet1_capital":
                continue
            cell = cells.setdefault(period, dict(end=end, unit=indexed[metric].get("unit")))
            cell.update(val=inputs[metric], verification_status=status)
            if detail.get("detail"):
                cell["formula"] = detail["detail"]
