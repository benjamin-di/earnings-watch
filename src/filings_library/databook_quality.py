"""Decide which extracted figures may be shown, and which have earned `verified`.

Parsers propose numbers; this pure pass checks them. A figure is `verified` only when an
independent filing (XBRL) reports the same series, or when it reconciles arithmetically with
other figures of the same document at a scale supported by filed amounts.
Figures that cannot be true are withheld with a reason, so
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
_FILED_METHODS = frozenset({"sec_xbrl", "esef_json", "esef_xbrl", "esef_ixbrl"})
_SEPARATE_PROOF_METHODS = frozenset({"html_interim"})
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
_BALANCE_ANCHOR_METRICS = frozenset(
    {
        "total_assets",
        "total_liabilities",
        "stockholders_equity",
        "loans_and_advances",
        "customer_deposits",
        "rwa",
        "cet1_capital",
        "tier1_capital",
    }
)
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
_ANNUALIZE = {"3M": 4.0, "6M": 2.0, "9M": 4.0 / 3.0}

_Slot = tuple[str, int, str, str]
_FiledExactKey = tuple[_Slot, str, str, str]
_FiledSlotKey = tuple[_Slot, str, str]


def _method(obs: Mapping[str, Any]) -> str:
    return str(obs.get("source_method") or "").strip()


def _tier(obs: Mapping[str, Any]) -> int | None:
    raw = obs.get("tier")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _currency(obs: Mapping[str, Any]) -> str:
    raw = str(obs.get("currency") or "").strip().upper()
    return "CNY" if raw == "RMB" else raw


def _basis(obs: Mapping[str, Any]) -> str:
    return str(obs.get("basis") or "reported").strip().lower()


def _period_end(obs: Mapping[str, Any]) -> str:
    raw = str(obs.get("period_end") or "").strip()[:10]
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:
        return ""


def _is_filed(obs: Mapping[str, Any]) -> bool:
    tier = _tier(obs)
    return _method(obs) in _FILED_METHODS and (tier is None or tier == 1)


def _is_separate_proof(obs: Mapping[str, Any]) -> bool:
    return _method(obs) in _SEPARATE_PROOF_METHODS


def _needs_qualification(obs: Mapping[str, Any]) -> bool:
    """Only established filing and independently checked interim paths are exempt."""
    return not (_is_filed(obs) or _is_separate_proof(obs))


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


def _filed_exact_key(obs: Mapping[str, Any]) -> _FiledExactKey:
    return (_slot(obs), _period_end(obs), _currency(obs), _basis(obs))


def _filed_slot_key(obs: Mapping[str, Any]) -> _FiledSlotKey:
    return (_slot(obs), _currency(obs), _basis(obs))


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


def _within_scale(value: float, anchor: float, low: float, high: float) -> bool:
    if anchor <= 0 or value == 0:
        return False
    ratio = abs(value) / anchor
    return low <= ratio <= high


def _balance_scale_anchored(
    assets: float,
    liabilities: float,
    equity: float,
    ccy: str,
    filed_anchors: Mapping[tuple[str, str], float],
) -> bool:
    """Confirm monetary scale for a balance-sheet identity via currency-compatible filed anchors."""
    if not ccy:
        return False
    if (anchor := filed_anchors.get(("total_assets", ccy))) is not None:
        return _within_scale(assets, anchor, 1 / 50.0, 50.0)
    if (anchor := filed_anchors.get(("total_liabilities", ccy))) is not None:
        return _within_scale(liabilities, anchor, 1 / 50.0, 50.0)
    if (anchor := filed_anchors.get(("stockholders_equity", ccy))) is not None:
        return _within_scale(equity, anchor, 1 / 50.0, 50.0)
    for proxy in ("loans_and_advances", "customer_deposits"):
        if (anchor := filed_anchors.get((proxy, ccy))) is not None:
            return _within_scale(assets, anchor, 0.5, 50.0)
    return False


def _capital_scale_anchored(
    capital_key: str,
    capital: float,
    rwa: float,
    ccy: str,
    filed_anchors: Mapping[tuple[str, str], float],
) -> bool:
    """Confirm monetary scale for a capital/RWA identity via currency-compatible filed anchors."""
    if not ccy:
        return False
    if (anchor := filed_anchors.get(("rwa", ccy))) is not None:
        return _within_scale(rwa, anchor, 1 / 50.0, 50.0)
    if (anchor := filed_anchors.get((capital_key, ccy))) is not None:
        return _within_scale(capital, anchor, 1 / 50.0, 50.0)
    if (anchor := filed_anchors.get(("total_assets", ccy))) is not None:
        return _within_scale(rwa, anchor, 0.02, 3.0)
    if (anchor := filed_anchors.get(("stockholders_equity", ccy))) is not None:
        return _within_scale(capital, anchor, 0.1, 5.0)
    if (anchor := filed_anchors.get(("total_liabilities", ccy))) is not None:
        return _within_scale(rwa, anchor, 0.02, 5.0)
    return False


def _arithmetic_receipts(
    rows: Sequence[Mapping[str, Any]],
    filed_exact: Mapping[_FiledExactKey, Sequence[float]],
    filed_slot: Mapping[_FiledSlotKey, Sequence[float]],
    filed_anchors: Mapping[tuple[str, str], float],
    withheld_indexes: Mapping[int, str],
) -> set[int]:
    """Indexes of rows proven by an identity inside one document and period.

    An identity proves nothing when one of its figures contradicts the filing, when its
    monetary terms lack a currency-compatible filed scale anchor, or when any term is withheld.
    """
    by_doc: dict[tuple[str, str, int, str, str], dict[str, tuple[int, float, str]]] = {}
    for idx, obs in enumerate(rows):
        if idx in withheld_indexes:
            continue
        value = _number(obs)
        if value is None or str(obs.get("duration")) != "instant":
            continue
        method = _method(obs)
        if method not in _PARSED_METHODS or _basis(obs) != "reported":
            continue
        doc_id = str(obs.get("document_id") or "").strip()
        period_end = _period_end(obs)
        if not doc_id or not period_end:
            continue
        metric, fy, fp, _dur = _slot(obs)
        ccy = _currency(obs)
        refs = filed_exact.get(_filed_exact_key(obs))
        if refs and _off_by(metric, value, refs) > 1.0 + _AGREES:
            continue
        if not refs and filed_slot.get(_filed_slot_key(obs)):
            continue
        key = (doc_id, method, fy, fp, period_end)
        by_doc.setdefault(key, {})[metric] = (idx, value, ccy)

    proven: set[int] = set()
    for cells in by_doc.values():
        assets = cells.get("total_assets")
        liab = cells.get("total_liabilities")
        equity = cells.get("stockholders_equity")
        if assets and liab and equity and assets[1]:
            a_idx, a_val, a_ccy = assets
            l_idx, l_val, l_ccy = liab
            e_idx, e_val, e_ccy = equity
            if a_ccy and a_ccy == l_ccy == e_ccy:
                if abs(a_val - (l_val + e_val)) <= 0.005 * abs(a_val):
                    if _balance_scale_anchored(a_val, l_val, e_val, a_ccy, filed_anchors):
                        proven.update((a_idx, l_idx, e_idx))
        rwa = cells.get("rwa")
        if rwa and rwa[1] > 0 and rwa[2]:
            r_idx, r_val, r_ccy = rwa
            for capital_key, ratio_key in (
                ("cet1_capital", "cet1_ratio"),
                ("tier1_capital", "tier1_ratio"),
            ):
                capital = cells.get(capital_key)
                ratio = cells.get(ratio_key)
                if capital and ratio and capital[2] == r_ccy:
                    c_idx, c_val, _c_ccy = capital
                    rat_idx, rat_val, _rat_ccy = ratio
                    if abs(c_val / r_val - rat_val) <= 0.002:
                        if _capital_scale_anchored(capital_key, c_val, r_val, r_ccy, filed_anchors):
                            proven.update((c_idx, rat_idx, r_idx))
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
    filed_exact: dict[_FiledExactKey, list[float]] = {}
    filed_slot: dict[_FiledSlotKey, list[float]] = {}
    annual_size: dict[tuple[str, str], list[float]] = {}
    filed_anchor_values: dict[tuple[str, str], list[float]] = {}
    for obs in observations:
        value = _number(obs)
        if value is None or not _is_filed(obs):
            continue
        if _basis(obs) != "reported":
            continue
        slot = _slot(obs)
        ccy = _currency(obs)
        period_end = _period_end(obs)
        if ccy and period_end:
            filed_slot.setdefault((slot, ccy, "reported"), []).append(value)
            filed_exact.setdefault((slot, period_end, ccy, "reported"), []).append(value)
            if slot[2] == "FY" and value:
                annual_size.setdefault((slot[0], ccy), []).append(abs(value))
            if slot[0] in _BALANCE_ANCHOR_METRICS and value:
                filed_anchor_values.setdefault((slot[0], ccy), []).append(abs(value))

    filed_anchors = {k: median(v) for k, v in filed_anchor_values.items()}
    peer_size = _peer_sizes(observations)
    balances_by_ccy: dict[str, list[float]] = {}
    for obs in observations:
        if obs.get("metric_key") == "total_assets" and (v := _number(obs)):
            ccy = _currency(obs)
            if ccy:
                balances_by_ccy.setdefault(ccy, []).append(abs(v))
    typical_assets = {ccy: median(vals) for ccy, vals in balances_by_ccy.items()}

    withheld_reasons: dict[int, str] = {}
    for idx, obs in enumerate(observations):
        value = _number(obs)
        if value is None or not _needs_qualification(obs):
            continue
        reason = _impossible(obs, value, filed_exact, filed_slot, annual_size, cutoff) or (
            _size_outlier(obs, value, annual_size, peer_size, typical_assets)
        )
        if reason:
            withheld_reasons[idx] = reason

    # A series is one labelled row of one supported source type; it is judged as a whole, so a
    # quarter without a filed counterpart inherits the evidence of the years that have one.
    distances: dict[tuple[str, str, str, str, str], list[float]] = {}
    for idx, obs in enumerate(observations):
        if idx in withheld_reasons:
            continue
        value = _number(obs)
        if value is None or not _needs_qualification(obs):
            continue
        series_key = _series(obs)
        if series_key is None:
            continue
        refs = filed_exact.get(_filed_exact_key(obs))
        if refs:
            distances.setdefault(series_key, []).append(_off_by(_slot(obs)[0], value, refs))

    proven = _arithmetic_receipts(
        observations, filed_exact, filed_slot, filed_anchors, withheld_reasons
    )
    usable: list[dict[str, Any]] = []
    withheld: list[dict[str, Any]] = []
    for idx, obs in enumerate(observations):
        row = dict(obs)
        if not _needs_qualification(obs):
            usable.append(row)
            continue
        value = _number(obs)
        if value is None:
            withheld.append({**row, "withheld_reason": "not a finite number"})
            continue
        if idx in withheld_reasons:
            withheld.append({**row, "withheld_reason": withheld_reasons[idx]})
            continue
        direct = filed_exact.get(_filed_exact_key(obs))
        slot_has_filed = bool(filed_slot.get(_filed_slot_key(obs)))
        series_key = _series(obs)
        # A filed figure for this very period decides; the series' record only speaks for
        # periods nobody filed.
        if direct:
            seen: list[float] | None = [_off_by(_slot(obs)[0], value, direct)]
        elif slot_has_filed or series_key is None:
            seen = None
        else:
            seen = distances.get(series_key)

        if seen and median(seen) <= 1.0 + _AGREES:
            row["verification_status"] = "verified"
            row["verified_by"] = "filed_xbrl"
        elif idx in proven and not direct and not slot_has_filed:
            row["verification_status"] = "verified"
            row["verified_by"] = "arithmetic"
        else:
            row["verification_status"] = (
                "mismatch" if str(obs.get("verification_status")) == "mismatch" else "unverified"
            )
            row.pop("verified_by", None)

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


def _series(obs: Mapping[str, Any]) -> tuple[str, str, str, str, str] | None:
    method = _method(obs)
    concept = str(obs.get("concept") or "").strip()
    ccy = _currency(obs)
    basis = _basis(obs)
    if (
        method not in _PARSED_METHODS
        or not concept
        or not ccy
        or basis != "reported"
        or not _period_end(obs)
    ):
        return None
    return (method, str(obs.get("metric_key") or ""), concept, ccy, basis)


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
    if not _is_filed(obs):
        return ""
    prefix = str(obs.get("concept") or "").split(":", 1)[0]
    return prefix if prefix in ("us-gaap", "ifrs-full") else ""


def _annualized(obs: Mapping[str, Any], value: float) -> float:
    return abs(value) * _ANNUALIZE.get(str(obs.get("duration") or ""), 1.0)


def _peer_sizes(
    observations: Sequence[Mapping[str, Any]],
) -> dict[tuple[str, str], dict[str, float]]:
    """Typical annualized size per (metric, currency) and document, for issuers without XBRL."""
    sizes: dict[tuple[str, str], dict[str, list[float]]] = {}
    for obs in observations:
        value, metric = _number(obs), str(obs.get("metric_key") or "")
        ccy = _currency(obs)
        document = str(obs.get("document_id") or "")
        if value and ccy and document and metric in _SIZE_METRICS:
            sizes.setdefault((metric, ccy), {}).setdefault(document, []).append(
                _annualized(obs, value)
            )
    return {k: {d: median(v) for d, v in docs.items()} for k, docs in sizes.items()}


def _size_outlier(
    obs: Mapping[str, Any],
    value: float,
    annual_size: Mapping[tuple[str, str], Sequence[float]],
    peer_size: Mapping[tuple[str, str], Mapping[str, float]],
    typical_assets: Mapping[str, float],
) -> str:
    """Catch a document whose missing unit caption left it 1000x away from its siblings."""
    metric, document = str(obs.get("metric_key") or ""), str(obs.get("document_id") or "")
    ccy = _currency(obs)
    if not ccy:
        return ""
    assets_ref = typical_assets.get(ccy, 0.0)
    if metric in _INCOME_METRICS and value and assets_ref:
        if _annualized(obs, value) < assets_ref * 1e-5:
            return "size inconsistent with the issuer's total assets"
    if metric not in _SIZE_METRICS or (metric, ccy) in annual_size or not value:
        return ""
    others = [size for doc, size in peer_size.get((metric, ccy), {}).items() if doc != document]
    if len(others) < 2:
        return ""
    ratio = _annualized(obs, value) / median(others)
    return "" if 1 / 50.0 <= ratio <= 50.0 else "size inconsistent with the issuer's other filings"


def _impossible(
    obs: Mapping[str, Any],
    value: float,
    filed_exact: Mapping[_FiledExactKey, Sequence[float]],
    filed_slot: Mapping[_FiledSlotKey, Sequence[float]],
    annual_size: Mapping[tuple[str, str], Sequence[float]],
    cutoff: str,
) -> str:
    """Explain why a parsed figure cannot be true, or return an empty string."""
    metric = str(obs.get("metric_key") or "")
    if _period_end(obs) > cutoff:
        return "period has not ended"
    bounds = _RATIO_BOUNDS.get(metric)
    if bounds is not None:
        return "" if bounds[0] <= abs(value) <= bounds[1] else "ratio outside possible range"
    ccy = _currency(obs)
    refs = filed_exact.get(_filed_exact_key(obs)) or filed_slot.get(_filed_slot_key(obs))
    # Totals of the balance sheet have one definition; other lines may legitimately differ.
    limit = _BALANCE_FACTOR if metric in _BALANCE_TOTALS else _IMPOSSIBLE_FACTOR
    if refs and value and _off_by(metric, value, refs) >= limit:
        return "contradicts the filed figure"
    sizes = annual_size.get((metric, ccy)) if ccy else None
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
