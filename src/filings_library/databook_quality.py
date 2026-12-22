"""Decide which extracted figures may be shown, and which have earned `verified`.

Parsers propose numbers; this pure pass checks them. A figure is `verified` only when an
independent filing (XBRL) reports the same series, or when it reconciles arithmetically with
other figures of the same document. Figures that cannot be true are withheld with a reason, so
a gap is visible instead of a wrong number.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, timedelta
from statistics import median
from typing import Any

_PARSED_METHODS = frozenset(
    {"databook_xlsx", "pdf_tree", "html_tree", "pdf_layout", "pnl_tree", "llm_pdf"}
)
_FILED_METHODS = frozenset({"sec_xbrl", "esef_json"})
_AGREES = 0.03
# Beyond this factor a mismatch is a unit or row error; below it, issuers' own definitions differ.
_IMPOSSIBLE_FACTOR = 20.0
_SIGNED_METRICS = frozenset(
    {
        "net_income",
        "pretax_income",
        "operating_income",
        "pre_provision_profit",
        "stockholders_equity",
        "operating_cash_flow",
        "free_cash_flow",
        "eps_basic",
        "eps_diluted",
    }
)
_BALANCE_TOTALS = frozenset({"total_assets", "total_liabilities", "stockholders_equity"})
_BALANCE_FACTOR = 1.5
_RATIO_BOUNDS: dict[str, tuple[float, float]] = {
    "lcr": (0.5, 10.0),
    "nsfr": (0.5, 10.0),
    "cet1_ratio": (0.03, 0.8),
    "tier1_ratio": (0.03, 0.8),
    "total_capital_ratio": (0.03, 0.9),
    "leverage_ratio": (0.01, 0.4),
    "cost_to_income": (0.05, 3.0),
    "npl_ratio": (0.0, 0.7),
    "npl_coverage_ratio": (0.0, 5.0),
}
# Metrics whose size cannot swing by orders of magnitude between years (unlike profit).
_SIZE_METRICS = frozenset(
    {
        "total_assets",
        "total_liabilities",
        "loans_and_advances",
        "customer_deposits",
        "stockholders_equity",
        "revenue",
        "net_interest_income",
        "net_fee_income",
        "operating_expenses",
    }
)
_INCOME_METRICS = frozenset(
    {"revenue", "operating_income", "net_interest_income", "operating_expenses"}
)
_BALANCE_PARTS = ("total_liabilities", "stockholders_equity")
_ANNUALIZE = {"3M": 4.0, "6M": 2.0, "9M": 4.0 / 3.0}

_Slot = tuple[str, int, str, str]


def _slot(obs: Mapping[str, Any]) -> _Slot:
    """Comparison key; a year-end balance is the same figure whether labelled Q4, H2 or FY."""
    fiscal_period = str(obs.get("fiscal_period") or "").upper()
    duration = str(obs.get("duration") or "")
    if duration == "instant" and fiscal_period in ("Q4", "H2"):
        fiscal_period = "FY"
    elif duration == "instant" and fiscal_period == "H1":
        fiscal_period = "Q2"
    return (
        str(obs.get("metric_key") or ""),
        int(obs.get("fiscal_year") or 0),
        fiscal_period,
        duration,
    )


def _number(obs: Mapping[str, Any]) -> float | None:
    value = obs.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _off_by(metric: str, value: float, filed: Iterable[float]) -> float:
    """Smallest multiplicative distance between `value` and any filed figure (1.0 = equal).

    Costs are printed with either sign; a profit and a loss of the same size are opposites.
    """
    best = math.inf
    for ref in filed:
        if metric in _SIGNED_METRICS and value * ref < 0:
            continue
        a, b = abs(value), abs(ref)
        if a == b:
            return 1.0
        if a and b:
            best = min(best, max(a / b, b / a))
    return best


def _arithmetic_receipts(
    rows: Sequence[Mapping[str, Any]], filed: Mapping[_Slot, Sequence[float]]
) -> set[int]:
    """Indexes of rows proven by an identity inside one document and period.

    An identity proves nothing when one of its figures contradicts the filing.
    """
    by_doc: dict[tuple[str, str, int, str], dict[str, tuple[int, float]]] = {}
    for idx, obs in enumerate(rows):
        value = _number(obs)
        if value is None or str(obs.get("duration")) != "instant":
            continue
        metric, fy, fp, _dur = _slot(obs)
        refs = filed.get(_slot(obs))
        if refs and _off_by(metric, value, refs) > 1.0 + _AGREES:
            continue
        key = (str(obs.get("document_id") or ""), str(obs.get("source_method") or ""), fy, fp)
        by_doc.setdefault(key, {})[metric] = (idx, value)
    proven: set[int] = set()
    for cells in by_doc.values():
        assets, parts = cells.get("total_assets"), [cells.get(m) for m in _BALANCE_PARTS]
        if assets and all(parts) and assets[1]:
            total = sum(p[1] for p in parts if p)
            if abs(assets[1] - total) <= 0.005 * abs(assets[1]):
                proven.update([assets[0], *(p[0] for p in parts if p)])
        rwa = cells.get("rwa")
        for capital_key, ratio_key in (
            ("cet1_capital", "cet1_ratio"),
            ("tier1_capital", "tier1_ratio"),
        ):
            capital, ratio = cells.get(capital_key), cells.get(ratio_key)
            if capital and ratio and rwa and rwa[1] > 0:
                if abs(capital[1] / rwa[1] - ratio[1]) <= 0.002:
                    proven.update([capital[0], ratio[0], rwa[0]])
    return proven


def qualify_observations(
    observations: Sequence[Mapping[str, Any]],
    *,
    today: date | None = None,
    receipts: Mapping[tuple[str, str, str, str], Mapping[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return `(usable, withheld)` observations with an evidence-based verification status."""
    cutoff = ((today or date.today()) + timedelta(days=7)).isoformat()
    observations = _one_accounting_standard(observations)
    filed: dict[_Slot, list[float]] = {}
    annual_size: dict[str, list[float]] = {}
    for obs in observations:
        value = _number(obs)
        if value is None or str(obs.get("source_method") or "") not in _FILED_METHODS:
            continue
        if str(obs.get("basis") or "reported") != "reported":
            continue
        slot = _slot(obs)
        filed.setdefault(slot, []).append(value)
        if slot[2] == "FY" and value:
            annual_size.setdefault(slot[0], []).append(abs(value))

    peer_size = _peer_sizes(observations)
    balances = [
        abs(v) for o in observations if o.get("metric_key") == "total_assets" and (v := _number(o))
    ]
    typical_assets = median(balances) if balances else 0.0

    # A series is one labelled row of one source type; it is judged as a whole, so a quarter
    # without a filed counterpart inherits the evidence of the years that have one.
    distances: dict[tuple[str, str, str], list[float]] = {}
    for obs in observations:
        value = _number(obs)
        if value is None or str(obs.get("source_method") or "") not in _PARSED_METHODS:
            continue
        refs = filed.get(_slot(obs))
        if refs:
            distances.setdefault(_series(obs), []).append(_off_by(_slot(obs)[0], value, refs))

    proven = _arithmetic_receipts(observations, filed)
    usable: list[dict[str, Any]] = []
    withheld: list[dict[str, Any]] = []
    for idx, obs in enumerate(observations):
        row = dict(obs)
        value = _number(obs)
        if value is None or str(obs.get("source_method") or "") not in _PARSED_METHODS:
            usable.append(row)
            continue
        reason = _impossible(obs, value, filed, annual_size, cutoff) or _size_outlier(
            obs, value, annual_size, peer_size, typical_assets
        )
        if reason:
            withheld.append({**row, "withheld_reason": reason})
            continue
        direct = filed.get(_slot(obs))
        # A filed figure for this very period decides; the series' record only speaks for
        # periods nobody filed.
        seen = [_off_by(_slot(obs)[0], value, direct)] if direct else distances.get(_series(obs))
        if seen and median(seen) <= 1.0 + _AGREES:
            row["verification_status"] = "verified"
            row["verified_by"] = "filed_xbrl"
        elif idx in proven and not direct:
            row["verification_status"] = "verified"
            row["verified_by"] = "arithmetic"
        elif str(obs.get("source_method")) == "databook_xlsx" or seen:
            row["verification_status"] = (
                "mismatch" if str(obs.get("verification_status")) == "mismatch" else "unverified"
            )
        receipt = (receipts or {}).get(_receipt_key(obs))
        if receipt and receipt["value"] == value and row["verification_status"] != "verified":
            # Evidence for the reader, not a verification: see release_receipts.
            row["release_match"] = {k: receipt[k] for k in ("document_id", "quote")}
        usable.append(row)
    return usable, withheld


def _receipt_key(obs: Mapping[str, Any]) -> tuple[str, str, str, str]:
    """Only standalone quarters and dates are compared with releases, never year-to-date sums."""
    if obs.get("source_method") != "databook_xlsx" or obs.get("duration") not in ("3M", "instant"):
        return ("", "", "", "")
    return (
        str(obs.get("document_id") or ""),
        str(obs.get("concept") or ""),
        str(obs.get("metric_key") or ""),
        f"{obs.get('fiscal_year')}{obs.get('fiscal_period')}",
    )


def _series(obs: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        str(obs.get("source_method") or ""),
        str(obs.get("metric_key") or ""),
        str(obs.get("concept") or ""),
    )


def _one_accounting_standard(
    observations: Sequence[Mapping[str, Any]],
) -> Sequence[Mapping[str, Any]]:
    """Keep one standard when an issuer files both US GAAP and IFRS.

    Assets under one standard and equity under the other do not belong in one column. The
    standard with more filed figures (it has the quarters) wins in every period it covers.
    """
    counts: dict[str, int] = {}
    periods: dict[str, set[tuple[int, str, str]]] = {}
    for obs in observations:
        standard = _standard(obs)
        if standard:
            counts[standard] = counts.get(standard, 0) + 1
            if str(obs.get("metric_key") or "") in ("total_assets", "net_income"):
                periods.setdefault(standard, set()).add(_slot(obs)[1:])
    if len(counts) < 2:
        return observations
    main = max(counts, key=lambda s: counts[s])
    covered = periods.get(main, set())
    reported = {_slot(obs) for obs in observations if _standard(obs) == main}

    def belongs(obs: Mapping[str, Any]) -> bool:
        if _standard(obs) in ("", main) or _slot(obs)[1:] not in covered:
            return True
        # Cash is cash under either standard, so a flow only one of them tags may fill a gap.
        return str(obs.get("statement") or "") == "cf" and _slot(obs) not in reported

    return [obs for obs in observations if belongs(obs)]


def _standard(obs: Mapping[str, Any]) -> str:
    if str(obs.get("source_method") or "") not in _FILED_METHODS:
        return ""
    prefix = str(obs.get("concept") or "").split(":", 1)[0]
    return prefix if prefix in ("us-gaap", "ifrs-full") else ""


def _annualized(obs: Mapping[str, Any], value: float) -> float:
    return abs(value) * _ANNUALIZE.get(str(obs.get("duration") or ""), 1.0)


def _peer_sizes(observations: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, float]]:
    """Typical annualized size per metric and document, for issuers without XBRL filings."""
    sizes: dict[str, dict[str, list[float]]] = {}
    for obs in observations:
        value, metric = _number(obs), str(obs.get("metric_key") or "")
        document = str(obs.get("document_id") or "")
        if value and document and metric in _SIZE_METRICS:
            sizes.setdefault(metric, {}).setdefault(document, []).append(_annualized(obs, value))
    return {m: {d: median(v) for d, v in docs.items()} for m, docs in sizes.items()}


def _size_outlier(
    obs: Mapping[str, Any],
    value: float,
    annual_size: Mapping[str, Sequence[float]],
    peer_size: Mapping[str, Mapping[str, float]],
    typical_assets: float,
) -> str:
    """Catch a document whose missing unit caption left it 1000x away from its siblings."""
    metric, document = str(obs.get("metric_key") or ""), str(obs.get("document_id") or "")
    if metric in _INCOME_METRICS and value and typical_assets:
        if _annualized(obs, value) < typical_assets * 1e-5:
            return "size inconsistent with the issuer's total assets"
    if metric not in _SIZE_METRICS or metric in annual_size or not value:
        return ""
    others = [size for doc, size in peer_size.get(metric, {}).items() if doc != document]
    if len(others) < 2:
        return ""
    ratio = _annualized(obs, value) / median(others)
    return "" if 1 / 50.0 <= ratio <= 50.0 else "size inconsistent with the issuer's other filings"


def _impossible(
    obs: Mapping[str, Any],
    value: float,
    filed: Mapping[_Slot, Sequence[float]],
    annual_size: Mapping[str, Sequence[float]],
    cutoff: str,
) -> str:
    """Explain why a parsed figure cannot be true, or return an empty string."""
    metric = str(obs.get("metric_key") or "")
    if str(obs.get("period_end") or "")[:10] > cutoff:
        return "period has not ended"
    bounds = _RATIO_BOUNDS.get(metric)
    if bounds is not None:
        return "" if bounds[0] <= abs(value) <= bounds[1] else "ratio outside possible range"
    refs = filed.get(_slot(obs))
    # Totals of the balance sheet have one definition; other lines may legitimately differ.
    limit = _BALANCE_FACTOR if metric in _BALANCE_TOTALS else _IMPOSSIBLE_FACTOR
    if refs and value and _off_by(metric, value, refs) >= limit:
        return "contradicts the filed figure"
    sizes = annual_size.get(metric)
    if metric in _SIZE_METRICS and sizes and value:
        annualized = _annualized(obs, value)
        if annualized < min(sizes) / 50.0 or annualized > max(sizes) * 50.0:
            return "size inconsistent with filed annual figures"
    return ""


def summarize_withheld(withheld: Sequence[Mapping[str, Any]], *, limit: int = 20) -> dict[str, Any]:
    """Compact receipt for API consumers: what is missing on purpose, and why."""
    reasons: dict[str, int] = {}
    for row in withheld:
        reason = str(row.get("withheld_reason") or "")
        reasons[reason] = reasons.get(reason, 0) + 1
    newest = sorted(withheld, key=lambda r: str(r.get("period_end") or ""), reverse=True)[:limit]
    return {
        "count": len(withheld),
        "reasons": reasons,
        "items": [
            {
                "metric": str(r.get("metric_key") or ""),
                "period": f"{r.get('fiscal_year')}{r.get('fiscal_period')}",
                "reason": str(r.get("withheld_reason") or ""),
                "document_id": str(r.get("document_id") or ""),
            }
            for r in newest
        ],
    }
