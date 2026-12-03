"""Canonical multi-tier financial observation model, templates, derivations, and tie-out checks.

Pure domain logic (zero network or DB I/O) shared by SEC XBRL, ESEF xBRL-JSON,
Tier 2 databook openpyxl extraction, Tier 3 LLM PDF extraction, Web UI, `.xlsx` export, and MCP.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

StatementKind = Literal["pnl", "bs", "cf", "capital", "kpi"]
TemplateKind = Literal["corporate", "bank"]
PeriodicityKind = Literal["combined", "annual", "quarterly"]
VerificationStatus = Literal["verified", "unverified", "mismatch"]

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ANY_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9.])\(?-?\d{1,3}(?:,\d{3})*(?:\.\d+)?\)?(?![A-Za-z0-9.])"
)

# Map legacy xbrl.py statement labels ('income', 'balance', 'cashflow') to canonical keys.
LEGACY_STATEMENT_MAP: dict[str, StatementKind] = {
    "income": "pnl",
    "balance": "bs",
    "cashflow": "cf",
    "pnl": "pnl",
    "bs": "bs",
    "cf": "cf",
    "capital": "capital",
    "kpi": "kpi",
}

CANONICAL_TO_LEGACY_STATEMENT: dict[str, str] = {
    "pnl": "income",
    "bs": "balance",
    "cf": "cashflow",
    "capital": "capital",
    "kpi": "kpi",
}


@dataclass(frozen=True)
class MetricSpec:
    key: str
    label: str
    statement: StatementKind
    is_flow: bool = True
    is_ratio: bool = False
    is_per_share: bool = False


# Ordered corporate statement template (~30 lines across P&L, Balance Sheet, Cash Flow).
CORPORATE_METRICS: tuple[MetricSpec, ...] = (
    # P&L
    MetricSpec("revenue", "Revenue", "pnl", is_flow=True),
    MetricSpec("cost_of_revenue", "Cost of Revenue", "pnl", is_flow=True),
    MetricSpec("gross_profit", "Gross Profit", "pnl", is_flow=True),
    MetricSpec("rd_expense", "R&D Expense", "pnl", is_flow=True),
    MetricSpec("sga_expense", "SG&A Expense", "pnl", is_flow=True),
    MetricSpec("operating_income", "Operating Income", "pnl", is_flow=True),
    MetricSpec("interest_expense", "Interest Expense", "pnl", is_flow=True),
    MetricSpec("pretax_income", "Pre-Tax Income", "pnl", is_flow=True),
    MetricSpec("income_tax", "Income Tax", "pnl", is_flow=True),
    MetricSpec("net_income", "Net Income", "pnl", is_flow=True),
    MetricSpec("eps_basic", "Basic EPS", "pnl", is_flow=True, is_per_share=True),
    MetricSpec("eps_diluted", "Diluted EPS", "pnl", is_flow=True, is_per_share=True),
    MetricSpec("diluted_shares", "Diluted Shares", "pnl", is_flow=True),
    # Balance Sheet
    MetricSpec("cash", "Cash & Equivalents", "bs", is_flow=False),
    MetricSpec("short_term_investments", "Short-Term Investments", "bs", is_flow=False),
    MetricSpec("accounts_receivable", "Accounts Receivable", "bs", is_flow=False),
    MetricSpec("inventory", "Inventory", "bs", is_flow=False),
    MetricSpec("current_assets", "Current Assets", "bs", is_flow=False),
    MetricSpec("total_assets", "Total Assets", "bs", is_flow=False),
    MetricSpec("current_liabilities", "Current Liabilities", "bs", is_flow=False),
    MetricSpec("short_term_debt", "Short-Term Debt", "bs", is_flow=False),
    MetricSpec("long_term_debt", "Long-Term Debt", "bs", is_flow=False),
    MetricSpec("total_liabilities", "Total Liabilities", "bs", is_flow=False),
    MetricSpec("stockholders_equity", "Stockholders' Equity", "bs", is_flow=False),
    # Cash Flow
    MetricSpec("operating_cash_flow", "Operating Cash Flow", "cf", is_flow=True),
    MetricSpec("capex", "Capital Expenditures", "cf", is_flow=True),
    MetricSpec("free_cash_flow", "Free Cash Flow", "cf", is_flow=True),
    MetricSpec("depreciation_amortization", "Depreciation & Amortization", "cf", is_flow=True),
    MetricSpec("stock_based_comp", "Stock-Based Compensation", "cf", is_flow=True),
    MetricSpec("dividends_paid", "Dividends Paid", "cf", is_flow=True),
    MetricSpec("share_repurchases", "Share Repurchases", "cf", is_flow=True),
)

# Ordered bank statement template (P&L, Balance Sheet, Capital & Asset Quality — no CF by default).
BANK_METRICS: tuple[MetricSpec, ...] = (
    # P&L
    MetricSpec("net_interest_income", "Net Interest Income", "pnl", is_flow=True),
    MetricSpec("net_fee_income", "Net Fee & Commission Income", "pnl", is_flow=True),
    MetricSpec("trading_and_other_income", "Trading & Other Income", "pnl", is_flow=True),
    MetricSpec("operating_income", "Total Operating Income", "pnl", is_flow=True),
    MetricSpec("operating_expenses", "Operating Expenses", "pnl", is_flow=True),
    MetricSpec("pre_provision_profit", "Pre-Provision Profit", "pnl", is_flow=True),
    MetricSpec("loan_loss_provisions", "Loan Loss Provisions", "pnl", is_flow=True),
    MetricSpec("pretax_income", "Pre-Tax Profit", "pnl", is_flow=True),
    MetricSpec("income_tax", "Income Tax", "pnl", is_flow=True),
    MetricSpec("net_income", "Net Profit", "pnl", is_flow=True),
    MetricSpec("eps_diluted", "Diluted EPS", "pnl", is_flow=True, is_per_share=True),
    # Balance Sheet
    MetricSpec("cash_and_central_bank", "Cash & Central Bank Balances", "bs", is_flow=False),
    MetricSpec("loans_and_advances", "Loans & Advances to Customers", "bs", is_flow=False),
    MetricSpec("securities_and_investments", "Financial Assets & Securities", "bs", is_flow=False),
    MetricSpec("total_assets", "Total Assets", "bs", is_flow=False),
    MetricSpec("customer_deposits", "Customer Deposits", "bs", is_flow=False),
    MetricSpec("debt_securities_issued", "Debt Securities Issued", "bs", is_flow=False),
    MetricSpec("total_liabilities", "Total Liabilities", "bs", is_flow=False),
    MetricSpec("stockholders_equity", "Total Equity", "bs", is_flow=False),
    MetricSpec("tangible_equity", "Tangible Equity", "bs", is_flow=False),
    # Capital & Asset Quality
    MetricSpec("rwa", "Risk-Weighted Assets (RWA)", "capital", is_flow=False),
    MetricSpec("cet1_capital", "CET1 Capital", "capital", is_flow=False),
    MetricSpec("cet1_ratio", "CET1 Ratio", "capital", is_flow=False, is_ratio=True),
    MetricSpec("tier1_ratio", "Tier 1 Ratio", "capital", is_flow=False, is_ratio=True),
    MetricSpec("cost_to_income", "Cost / Income Ratio", "capital", is_flow=True, is_ratio=True),
    MetricSpec("nim", "Net Interest Margin (NIM)", "capital", is_flow=True, is_ratio=True),
    MetricSpec("cost_of_risk", "Cost of Risk (CoR)", "capital", is_flow=True, is_ratio=True),
    MetricSpec("npl_ratio", "NPL Ratio", "capital", is_flow=False, is_ratio=True),
    MetricSpec("rote", "Return on Tangible Equity (RoTE)", "capital", is_flow=True, is_ratio=True),
)

BANK_SIGNAL_METRICS: frozenset[str] = frozenset(
    {
        "net_interest_income",
        "net_fee_income",
        "loan_loss_provisions",
        "loans_and_advances",
        "customer_deposits",
        "rwa",
        "cet1_capital",
        "cet1_ratio",
        "npl_ratio",
        "cost_of_risk",
        "nim",
        "rote",
    }
)

CORPORATE_SPEC_BY_KEY: dict[str, MetricSpec] = {m.key: m for m in CORPORATE_METRICS}
BANK_SPEC_BY_KEY: dict[str, MetricSpec] = {m.key: m for m in BANK_METRICS}

_VERIFICATION_RANK: dict[str, int] = {
    "verified": 0,
    "unverified": 1,
    "mismatch": 2,
}

_PERIOD_SORT_ORDINAL: dict[str, int] = {
    "Q1": 1,
    "Q2": 2,
    "H1": 2,
    "Q3": 3,
    "Q4": 4,
    "H2": 4,
    "FY": 5,
}


def sanitize_filed_date(raw: str | None) -> str:
    """Return a validated ISO date (`YYYY-MM-DD`) or `""`. Explicitly rejects `'undated'`."""
    cleaned = (raw or "").strip()[:10]
    if not cleaned or cleaned.lower() == "undated":
        return ""
    if _ISO_DATE_RE.match(cleaned):
        return cleaned
    return ""


def format_period_key(fiscal_year: int, fiscal_period: str) -> str:
    """Return canonical period label (`FY2025`, `2026-Q1`, `2026-H1`)."""
    fp = fiscal_period.strip().upper()
    if fp == "FY":
        return f"FY{fiscal_year}"
    return f"{fiscal_year}-{fp}"


def detect_template_kind(
    observations: Sequence[Mapping[str, Any]],
    *,
    override: str | None = None,
) -> TemplateKind:
    """Determine whether an issuer should render with the `'bank'` or `'corporate'` template."""
    if override in ("bank", "corporate"):
        return override  # type: ignore[return-value]
    for obs in observations:
        if str(obs.get("metric_key") or "") in BANK_SIGNAL_METRICS:
            return "bank"
        if str(obs.get("statement") or "") == "capital":
            return "bank"
    return "corporate"


def extract_all_numeric_tokens(text: str) -> set[str]:
    """Return normalized numeric strings found in `text`, including `< 1,000` decimals/integers.

    Handles comma-separated values (`39,361.7` -> `39361.7`, `39361`), parenthesized negatives
    (`(66.9)` -> `-66.9`, `66.9`), and plain numbers (`77.0` -> `77.0`, `77`).
    """
    tokens: set[str] = set()
    for match in _ANY_NUMBER_RE.finditer(text):
        raw = match.group(0).strip()
        is_paren = raw.startswith("(") and raw.endswith(")")
        cleaned = raw.strip("()").replace(",", "")
        if not cleaned:
            continue
        if is_paren and not cleaned.startswith("-"):
            tokens.add(f"-{cleaned}")
        tokens.add(cleaned)
        if cleaned.startswith("-"):
            tokens.add(cleaned[1:])
        try:
            num = float(cleaned)
        except ValueError:
            continue
        if math.isfinite(num):
            # Add canonical trimmed float / int representations (e.g. "77.0" -> "77")
            if num == int(num):
                int_s = str(int(abs(num)))
                tokens.add(int_s)
                if is_paren or cleaned.startswith("-"):
                    tokens.add(f"-{int_s}")
            else:
                trimmed = f"{abs(num):g}"
                tokens.add(trimmed)
                if is_paren or cleaned.startswith("-"):
                    tokens.add(f"-{trimmed}")
    return tokens


def number_occurs_in_text(value: float, text: str, *, scale: int = 1) -> bool:
    """Return True if `value` (or `value / scale` in reported display units) literally occurs in `text`."""
    if not math.isfinite(value) or not text:
        return False
    tokens = extract_all_numeric_tokens(text)
    if not tokens:
        return False
    scales = [scale] if scale > 0 else [1]
    if 1 not in scales:
        scales.append(1)
    # Also check common display scales (thousands, millions, billions) if value is base-unit normalized
    for common in (1_000, 1_000_000, 1_000_000_000):
        if common not in scales and abs(value) >= common / 10:
            scales.append(common)

    for sc in scales:
        display = value / sc
        for decimals in (0, 1, 2, 3):
            rounded = round(display, decimals)
            candidates = {
                f"{abs(rounded):.{decimals}f}",
                f"{rounded:.{decimals}f}",
            }
            if decimals == 0:
                candidates.add(str(int(abs(rounded))))
                candidates.add(str(int(rounded)))
            else:
                candidates.add(f"{abs(rounded):g}")
                candidates.add(f"{rounded:g}")
            if candidates & tokens:
                return True
    return False


def _observation_rank(obs: Mapping[str, Any]) -> tuple[int, int, int, str, str, int]:
    """Ranking key where LOWER tier/verification and HIGHER decimals/filed_date/doc-link win.

    Returns a tuple compared with `max()` (higher tuple wins).
    """
    tier = int(obs.get("tier") or 3)
    ver_status = str(obs.get("verification_status") or "unverified")
    ver_rank = _VERIFICATION_RANK.get(ver_status, 2)
    raw_dec = obs.get("decimals")
    dec_score = int(raw_dec) if isinstance(raw_dec, (int, float)) else -999
    filed = sanitize_filed_date(str(obs.get("filed_date") or ""))
    period_end = sanitize_filed_date(str(obs.get("period_end") or ""))
    has_doc = 1 if str(obs.get("document_id") or "").strip() else 0
    # Higher tuple wins in max(): negate tier and ver_rank so tier=1 > tier=2 > tier=3
    return (-tier, -ver_rank, dec_score, filed, period_end, has_doc)


def select_winning_observations(
    observations: Sequence[Mapping[str, Any]],
) -> dict[tuple[str, str, int, str, str, str], dict[str, Any]]:
    """Select one winning observation per `(statement, metric_key, fy, fp, duration, basis)`.

    Ranks by: `tier ASC -> verification_status -> decimals DESC -> real ISO filed_date DESC`.
    Never lets `'undated'` outrank a real ISO date.
    """
    winners: dict[tuple[str, str, int, str, str, str], dict[str, Any]] = {}
    for obs in observations:
        val = obs.get("value")
        if not isinstance(val, (int, float)) or not math.isfinite(val):
            continue
        stmt = LEGACY_STATEMENT_MAP.get(str(obs.get("statement") or ""), "kpi")
        key = (
            stmt,
            str(obs.get("metric_key") or ""),
            int(obs.get("fiscal_year") or 0),
            str(obs.get("fiscal_period") or "").upper(),
            str(obs.get("duration") or ""),
            str(obs.get("basis") or "reported"),
        )
        if not key[1] or key[2] <= 0 or not key[3]:
            continue
        prev = winners.get(key)
        if prev is None or _observation_rank(obs) > _observation_rank(prev):
            normalized = dict(obs)
            normalized["statement"] = stmt
            normalized["filed_date"] = sanitize_filed_date(str(obs.get("filed_date") or ""))
            winners[key] = normalized
    return winners


def derive_missing_observations(
    observations: Sequence[Mapping[str, Any]],
    *,
    template_kind: TemplateKind = "corporate",
) -> list[dict[str, Any]]:
    """Derive standalone Q2/Q3 flows from YTD, Q4 from `FY - 9M`, Gross Profit, FCF, and PPP.

    Only emits derived rows when a reported standalone observation does not already exist.
    """
    winners = select_winning_observations(observations)
    derived: list[dict[str, Any]] = []

    # Index by (statement, metric_key, fiscal_year, fiscal_period, duration) for reported/adjusted
    by_slot: dict[tuple[str, str, int, str, str], dict[str, Any]] = {}
    for (stmt, mkey, fy, fp, dur, basis), obs in winners.items():
        if basis == "reported":
            by_slot[(stmt, mkey, fy, fp, dur)] = obs

    def _make_derived(
        base: Mapping[str, Any],
        *,
        metric_key: str | None = None,
        label: str | None = None,
        statement: StatementKind | None = None,
        fiscal_period: str | None = None,
        duration: str | None = None,
        value: float,
    ) -> dict[str, Any]:
        return {
            "source_key": base.get("source_key", ""),
            "statement": statement or base["statement"],
            "metric_key": metric_key or base["metric_key"],
            "label": label or base.get("label", ""),
            "fiscal_year": int(base["fiscal_year"]),
            "fiscal_period": fiscal_period or base["fiscal_period"],
            "period_end": base.get("period_end", ""),
            "duration": duration or base["duration"],
            "basis": "derived",
            "value": round(value, 6),
            "currency": base.get("currency", ""),
            "scale": int(base.get("scale") or 1),
            "decimals": base.get("decimals"),
            "document_id": base.get("document_id", ""),
            "locator": base.get("locator", ""),
            "tier": int(base.get("tier") or 1),
            "source_method": "derived",
            "concept": f"derived:{metric_key or base['metric_key']}",
            "verification_status": base.get("verification_status", "verified"),
            "filed_date": base.get("filed_date", ""),
        }

    # 1. Standalone Q2 (6M - 3M), Q3 (9M - 6M), and Q4 (FY 12M - 9M) for flow metrics
    flow_keys: set[tuple[str, str, int]] = {
        (stmt, mkey, fy)
        for (stmt, mkey, fy, _fp, dur) in by_slot
        if stmt in ("pnl", "cf") and dur in ("3M", "6M", "9M", "12M")
    }
    for stmt, mkey, fy in sorted(flow_keys):
        spec = (
            BANK_SPEC_BY_KEY.get(mkey)
            if template_kind == "bank"
            else CORPORATE_SPEC_BY_KEY.get(mkey)
        )
        # Do not subtract per-share or ratio metrics across YTD windows
        if spec and (spec.is_per_share or spec.is_ratio):
            continue

        q1_3m = by_slot.get((stmt, mkey, fy, "Q1", "3M"))
        q2_6m = by_slot.get((stmt, mkey, fy, "Q2", "6M"))
        q3_9m = by_slot.get((stmt, mkey, fy, "Q3", "9M"))
        fy_12m = by_slot.get((stmt, mkey, fy, "FY", "12M"))

        # Derive Q2 3M = Q2 6M - Q1 3M
        if (
            (stmt, mkey, fy, "Q2", "3M") not in by_slot
            and q2_6m is not None
            and q1_3m is not None
            and q2_6m.get("currency") == q1_3m.get("currency")
        ):
            d_obs = _make_derived(
                q2_6m,
                fiscal_period="Q2",
                duration="3M",
                value=float(q2_6m["value"]) - float(q1_3m["value"]),
            )
            derived.append(d_obs)
            by_slot[(stmt, mkey, fy, "Q2", "3M")] = d_obs

        # Derive Q3 3M = Q3 9M - Q2 6M
        if (
            (stmt, mkey, fy, "Q3", "3M") not in by_slot
            and q3_9m is not None
            and q2_6m is not None
            and q3_9m.get("currency") == q2_6m.get("currency")
        ):
            d_obs = _make_derived(
                q3_9m,
                fiscal_period="Q3",
                duration="3M",
                value=float(q3_9m["value"]) - float(q2_6m["value"]),
            )
            derived.append(d_obs)
            by_slot[(stmt, mkey, fy, "Q3", "3M")] = d_obs

        # Derive Q4 3M = FY 12M - Q3 9M
        if (
            (stmt, mkey, fy, "Q4", "3M") not in by_slot
            and fy_12m is not None
            and q3_9m is not None
            and fy_12m.get("currency") == q3_9m.get("currency")
        ):
            d_obs = _make_derived(
                fy_12m,
                fiscal_period="Q4",
                duration="3M",
                value=float(fy_12m["value"]) - float(q3_9m["value"]),
            )
            derived.append(d_obs)
            by_slot[(stmt, mkey, fy, "Q4", "3M")] = d_obs

    # 2. Cross-line derivations (Gross Profit, Free Cash Flow, Split D&A, Bank Pre-Provision Profit)
    period_slots: set[tuple[int, str, str]] = {
        (fy, fp, dur) for (_stmt, _mkey, fy, fp, dur) in by_slot if dur in ("3M", "6M", "9M", "12M")
    }
    for fy, fp, dur in sorted(period_slots):
        # Split D&A: Depreciation + Amortization of Intangibles (or Depreciation alone when Amort absent)
        if ("cf", "depreciation_amortization", fy, fp, dur) not in by_slot:
            dep = by_slot.get(("cf", "depreciation", fy, fp, dur))
            amort = by_slot.get(("cf", "amortization_intangibles", fy, fp, dur))
            if dep is not None and (amort is None or dep.get("currency") == amort.get("currency")):
                da_val = abs(float(dep["value"])) + (
                    abs(float(amort["value"])) if amort is not None else 0.0
                )
                d_da = _make_derived(
                    dep,
                    metric_key="depreciation_amortization",
                    label="Depreciation & Amortization",
                    statement="cf",
                    value=da_val,
                )
                derived.append(d_da)
                by_slot[("cf", "depreciation_amortization", fy, fp, dur)] = d_da

        if dur not in ("3M", "6M", "12M"):
            continue
        # Gross Profit = Revenue - abs(Cost of Revenue)
        if ("pnl", "gross_profit", fy, fp, dur) not in by_slot:
            rev = by_slot.get(("pnl", "revenue", fy, fp, dur))
            cogs = by_slot.get(("pnl", "cost_of_revenue", fy, fp, dur))
            if rev is not None and cogs is not None and rev.get("currency") == cogs.get("currency"):
                derived.append(
                    _make_derived(
                        rev,
                        metric_key="gross_profit",
                        label="Gross Profit",
                        statement="pnl",
                        value=float(rev["value"]) - abs(float(cogs["value"])),
                    )
                )

        # Free Cash Flow = Operating Cash Flow - abs(CapEx)
        if ("cf", "free_cash_flow", fy, fp, dur) not in by_slot:
            ocf = by_slot.get(("cf", "operating_cash_flow", fy, fp, dur))
            capex = by_slot.get(("cf", "capex", fy, fp, dur))
            if (
                ocf is not None
                and capex is not None
                and ocf.get("currency") == capex.get("currency")
            ):
                derived.append(
                    _make_derived(
                        ocf,
                        metric_key="free_cash_flow",
                        label="Free Cash Flow",
                        statement="cf",
                        value=float(ocf["value"]) - abs(float(capex["value"])),
                    )
                )

        # Bank Pre-Provision Profit = Operating Income - abs(Operating Expenses)
        if template_kind == "bank" and ("pnl", "pre_provision_profit", fy, fp, dur) not in by_slot:
            opinc = by_slot.get(("pnl", "operating_income", fy, fp, dur))
            opex = by_slot.get(("pnl", "operating_expenses", fy, fp, dur))
            if (
                opinc is not None
                and opex is not None
                and opinc.get("currency") == opex.get("currency")
            ):
                derived.append(
                    _make_derived(
                        opinc,
                        metric_key="pre_provision_profit",
                        label="Pre-Provision Profit",
                        statement="pnl",
                        value=float(opinc["value"]) - abs(float(opex["value"])),
                    )
                )

    return derived


def evaluate_statement_checks(
    cell_index: Mapping[tuple[str, str], Mapping[str, Any]],
    periods: Sequence[str],
    *,
    tolerance_pct: float = 0.015,
) -> list[dict[str, Any]]:
    """Run pure arithmetic tie-out checks and return `'pass'` / `'warn'` receipts (fail-open)."""
    checks: list[dict[str, Any]] = []

    def _val(metric: str, period: str) -> float | None:
        cell = cell_index.get((metric, period))
        if cell is None:
            return None
        v = cell.get("val")
        return float(v) if isinstance(v, (int, float)) and math.isfinite(v) else None

    for p in periods:
        # 1. Balance sheet equation: Assets ≈ Liabilities + Equity
        assets = _val("total_assets", p)
        liab = _val("total_liabilities", p)
        eq = _val("stockholders_equity", p)
        if assets is not None and liab is not None and eq is not None and abs(assets) > 0:
            expected = liab + eq
            diff_pct = abs(assets - expected) / abs(assets)
            checks.append(
                {
                    "check_id": "balance_sheet_identity",
                    "period": p,
                    "status": "pass" if diff_pct <= tolerance_pct else "warn",
                    "expected": expected,
                    "actual": assets,
                    "diff_pct": round(diff_pct * 100, 3),
                    "message": (
                        f"{p}: Assets = Liabilities + Equity"
                        if diff_pct <= tolerance_pct
                        else f"{p}: Assets differs from Liabilities + Equity by {diff_pct * 100:.2f}%"
                    ),
                }
            )

        # 2. Gross profit identity: GP ≈ Revenue - abs(COGS)
        rev = _val("revenue", p)
        cogs = _val("cost_of_revenue", p)
        gp = _val("gross_profit", p)
        if rev is not None and cogs is not None and gp is not None and abs(rev) > 0:
            expected_gp = rev - abs(cogs)
            diff_pct = abs(gp - expected_gp) / abs(rev)
            checks.append(
                {
                    "check_id": "gross_profit_identity",
                    "period": p,
                    "status": "pass" if diff_pct <= tolerance_pct else "warn",
                    "expected": expected_gp,
                    "actual": gp,
                    "diff_pct": round(diff_pct * 100, 3),
                    "message": (
                        f"{p}: Gross Profit = Revenue - COGS"
                        if diff_pct <= tolerance_pct
                        else f"{p}: Gross Profit differs from Revenue - COGS by {diff_pct * 100:.2f}%"
                    ),
                }
            )

    return checks


def _period_sort_key(period_key: str) -> tuple[int, int]:
    """Sort key for canonical period keys (`FY2025`, `2026-Q1`, `2026-H1`)."""
    if period_key.startswith("FY") and period_key[2:].isdigit():
        return (int(period_key[2:]), _PERIOD_SORT_ORDINAL["FY"])
    m = re.match(r"^(\d{4})-?(Q[1-4]|H[12])$", period_key)
    if m:
        return (int(m.group(1)), _PERIOD_SORT_ORDINAL.get(m.group(2), 0))
    return (0, 0)


def build_financial_statements(
    observations: Sequence[Mapping[str, Any]],
    *,
    periodicity: PeriodicityKind = "combined",
    template: Literal["auto", "corporate", "bank"] = "auto",
    include_kpis: bool = True,
    include_bank_cf: bool = False,
    max_annual_periods: int = 3,
    max_interim_periods: int = 4,
    max_periods: int = 8,
) -> dict[str, Any]:
    """Build standardized statements, KPIs, period metadata, and tie-out checks from observations."""
    resolved_template: TemplateKind = (
        template if template in ("corporate", "bank") else detect_template_kind(observations)
    )
    derived = derive_missing_observations(observations, template_kind=resolved_template)
    combined_obs: list[Mapping[str, Any]] = [*observations, *derived]
    winners = select_winning_observations(combined_obs)

    # Collapse (reported vs derived) per (statement, metric_key, fy, fp): prefer reported standalone
    # over derived, and prefer standalone duration ('3M'/'12M'/'instant'/'6M' for H1) over YTD.
    collapsed: dict[tuple[str, str, int, str], dict[str, Any]] = {}
    for (stmt, mkey, fy, fp, dur, basis), obs in winners.items():
        # Filter out YTD flow entries for Q2 (6M) and Q3 (9M) — standalone Q2/Q3 (3M) is used instead
        if stmt in ("pnl", "cf") and fp == "Q2" and dur == "6M":
            continue
        if stmt in ("pnl", "cf") and fp == "Q3" and dur == "9M":
            continue
        if stmt in ("pnl", "cf") and fp == "FY" and dur != "12M":
            continue
        slot = (stmt, mkey, fy, fp)
        prev = collapsed.get(slot)
        # Reported/adjusted beats derived; otherwise standard rank
        basis_pref = 1 if basis != "derived" else 0
        prev_pref = 1 if (prev is not None and prev.get("basis") != "derived") else 0
        if (
            prev is None
            or basis_pref > prev_pref
            or (basis_pref == prev_pref and _observation_rank(obs) > _observation_rank(prev))
        ):
            collapsed[slot] = obs

    # Collect available periods + metadata
    period_meta: dict[str, dict[str, str]] = {}
    annual_keys: set[str] = set()
    interim_keys: set[str] = set()
    for (stmt, _mkey, fy, fp), obs in collapsed.items():
        if resolved_template == "bank" and stmt == "cf" and not include_bank_cf:
            continue
        pkey = format_period_key(fy, fp)
        is_annual = fp == "FY"
        if is_annual:
            annual_keys.add(pkey)
        else:
            interim_keys.add(pkey)
        pe = sanitize_filed_date(str(obs.get("period_end") or ""))
        prev_meta = period_meta.get(pkey)
        if prev_meta is None or (pe and pe > prev_meta.get("period_end", "")):
            period_meta[pkey] = {
                "label": pkey,
                "fiscal_year": str(fy),
                "fiscal_period": fp,
                "period_end": pe,
                "kind": "annual"
                if is_annual
                else ("half_year" if fp.startswith("H") else "quarterly"),
            }

    if periodicity == "annual":
        selected_periods = sorted(annual_keys, key=_period_sort_key, reverse=True)[:max_periods]
    elif periodicity == "quarterly":
        selected_periods = sorted(interim_keys, key=_period_sort_key, reverse=True)[:max_periods]
    else:
        # Combined: chronological FY2023, FY2024, FY2025 + 2026Q1, 2026Q2, 2026Q3 (or H1)
        latest_annual = sorted(annual_keys, key=_period_sort_key)[-max_annual_periods:]
        latest_fy_year = max((_period_sort_key(p)[0] for p in latest_annual), default=0)
        # Prefer interims newer than the latest annual FY; if none, show latest interims
        newer_interims = sorted(
            [p for p in interim_keys if _period_sort_key(p)[0] > latest_fy_year],
            key=_period_sort_key,
        )[:max_interim_periods]
        if not newer_interims:
            newer_interims = sorted(interim_keys, key=_period_sort_key)[-max_interim_periods:]
        selected_periods = [*latest_annual, *newer_interims]

    selected_set = set(selected_periods)
    template_specs = BANK_METRICS if resolved_template == "bank" else CORPORATE_METRICS

    # Group observations by (statement, metric_key)
    by_metric: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    kpi_labels: dict[str, str] = {}
    for (stmt, mkey, fy, fp), obs in collapsed.items():
        pkey = format_period_key(fy, fp)
        if pkey not in selected_set:
            continue
        if resolved_template == "bank" and stmt == "cf" and not include_bank_cf:
            continue
        if stmt == "kpi" and not include_kpis:
            continue
        if stmt == "kpi" and obs.get("label"):
            kpi_labels.setdefault(mkey, str(obs["label"]))
        by_metric.setdefault((stmt, mkey), {})[pkey] = {
            "val": float(obs["value"]),
            "unit": str(obs.get("currency") or ""),
            "end": str(obs.get("period_end") or ""),
            "filed": str(obs.get("filed_date") or ""),
            "document_id": str(obs.get("document_id") or "") or None,
            "locator": str(obs.get("locator") or ""),
            "concept": str(obs.get("concept") or ""),
            "tier": int(obs.get("tier") or 1),
            "source_method": str(obs.get("source_method") or ""),
            "basis": str(obs.get("basis") or "reported"),
            "verification_status": str(obs.get("verification_status") or "verified"),
        }

    statements_grouped: dict[str, list[dict[str, Any]]] = {}
    flat_rows: list[dict[str, Any]] = []
    cell_index: dict[tuple[str, str], dict[str, Any]] = {}

    # 1. Template-ordered rows
    emitted_keys: set[tuple[str, str]] = set()
    for spec in template_specs:
        vals = by_metric.get((spec.statement, spec.key))
        if not vals:
            continue
        emitted_keys.add((spec.statement, spec.key))
        latest_p = max(vals.keys(), key=_period_sort_key)
        latest_cell = vals[latest_p]
        row = {
            "key": spec.key,
            "label": spec.label,
            "statement": CANONICAL_TO_LEGACY_STATEMENT.get(spec.statement, spec.statement),
            "section": spec.statement,
            "concept": latest_cell["concept"],
            "unit": latest_cell["unit"],
            "values": {p: vals[p] for p in selected_periods if p in vals},
        }
        statements_grouped.setdefault(spec.statement, []).append(row)
        flat_rows.append(row)
        for p, c in vals.items():
            cell_index[(spec.key, p)] = c

    # 2. KPI rows (and any extra non-template metrics)
    if include_kpis:
        for (stmt, mkey), vals in sorted(by_metric.items()):
            if (stmt, mkey) in emitted_keys or stmt != "kpi":
                continue
            latest_p = max(vals.keys(), key=_period_sort_key)
            latest_cell = vals[latest_p]
            row = {
                "key": mkey,
                "label": kpi_labels.get(mkey)
                or mkey.removeprefix("kpi:").replace("_", " ").title(),
                "statement": "kpi",
                "section": "kpi",
                "concept": latest_cell["concept"],
                "unit": latest_cell["unit"],
                "values": {p: vals[p] for p in selected_periods if p in vals},
            }
            statements_grouped.setdefault("kpi", []).append(row)
            flat_rows.append(row)

    checks = evaluate_statement_checks(cell_index, selected_periods)
    from filings_library.xbrl import _build_derived_rows

    derived_periodicity: Literal["annual", "quarterly"] = (
        "quarterly" if periodicity == "quarterly" else "annual"
    )
    reported_rows_for_ratios = []
    for r in flat_rows:
        filtered_vals = {
            p: c
            for p, c in r["values"].items()
            if not (r["key"] == "gross_profit" and c.get("basis") == "derived")
        }
        if filtered_vals:
            reported_rows_for_ratios.append({**r, "values": filtered_vals})
    derived_rows = _build_derived_rows(
        reported_rows_for_ratios, selected_periods, periodicity=derived_periodicity
    )
    analytics = build_ratios_and_valuation_inputs(
        winners,
        collapsed,
        selected_periods=selected_periods,
        period_meta=period_meta,
        template=resolved_template,
    )
    return {
        "template": resolved_template,
        "periods": selected_periods,
        "period_meta": {p: period_meta[p] for p in selected_periods if p in period_meta},
        "statements": statements_grouped,
        "rows": flat_rows,
        "derived_rows": derived_rows,
        "checks": checks,
        "ratios_periods": analytics["ratios_periods"],
        "ratios": analytics["ratios"],
        "ltm_meta": analytics["ltm_meta"],
        "valuation_inputs": analytics["valuation_inputs"],
    }


def _select_best_by_slot(
    winners: Mapping[tuple[str, str, int, str, str, str], dict[str, Any]],
) -> dict[tuple[str, str, int, str, str], dict[str, Any]]:
    """Collapse reported vs derived per `(stmt, metric_key, fy, fp, dur)`, preferring reported."""
    out: dict[tuple[str, str, int, str, str], dict[str, Any]] = {}
    for (stmt, mkey, fy, fp, dur, basis), obs in winners.items():
        slot = (stmt, mkey, fy, fp, dur)
        prev = out.get(slot)
        pref = 1 if basis != "derived" else 0
        prev_pref = 1 if (prev is not None and prev.get("basis") != "derived") else 0
        if (
            prev is None
            or pref > prev_pref
            or (pref == prev_pref and _observation_rank(obs) > _observation_rank(prev))
        ):
            out[slot] = obs
    return out


def compute_ltm_snapshot(
    winners: Mapping[tuple[str, str, int, str, str, str], dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, str] | None]:
    """Compute LTM (`FY(Y) + YTD(Y+1) - YTD(Y)`) flow values and latest instant BS snapshot.

    Returns `(metrics_by_key, ltm_meta)` or `({}, None)` when no post-FY interim exists.
    """
    by_slot = _select_best_by_slot(winners)

    # Latest FY year with 12M revenue or operating_income or net_income
    fy_years = sorted(
        {
            fy
            for (stmt, mkey, fy, fp, dur) in by_slot
            if stmt == "pnl"
            and mkey in ("revenue", "operating_income", "net_income")
            and fp == "FY"
            and dur == "12M"
        }
    )
    if not fy_years:
        return {}, None
    base_fy = fy_years[-1]
    next_fy = base_fy + 1

    # Find the newest YTD interim in next_fy that also has a matching prior-year YTD in base_fy
    interim_candidates = (("Q3", "9M"), ("Q2", "6M"), ("H1", "6M"), ("Q1", "3M"))
    chosen_fp: str | None = None
    chosen_dur: str | None = None
    chosen_end = ""
    for fp, dur in interim_candidates:
        cur_rev = by_slot.get(("pnl", "revenue", next_fy, fp, dur))
        prev_rev = by_slot.get(("pnl", "revenue", base_fy, fp, dur))
        if cur_rev is not None and prev_rev is not None:
            chosen_fp = fp
            chosen_dur = dur
            chosen_end = sanitize_filed_date(str(cur_rev.get("period_end") or ""))
            break

    if chosen_fp is None or chosen_dur is None:
        return {}, None

    ltm_metrics: dict[str, dict[str, Any]] = {}
    flow_metric_keys = {
        (stmt, mkey) for (stmt, mkey, _fy, _fp, _dur) in by_slot if stmt in ("pnl", "cf")
    }
    for stmt, mkey in flow_metric_keys:
        spec = CORPORATE_SPEC_BY_KEY.get(mkey) or BANK_SPEC_BY_KEY.get(mkey)
        if spec and (spec.is_per_share or spec.is_ratio):
            continue
        fy_obs = by_slot.get((stmt, mkey, base_fy, "FY", "12M"))
        cur_obs = by_slot.get((stmt, mkey, next_fy, chosen_fp, chosen_dur))
        prev_obs = by_slot.get((stmt, mkey, base_fy, chosen_fp, chosen_dur))
        if fy_obs is None or cur_obs is None or prev_obs is None:
            continue
        ccy = str(cur_obs.get("currency") or "")
        if ccy != str(fy_obs.get("currency") or "") or ccy != str(prev_obs.get("currency") or ""):
            continue
        val = float(fy_obs["value"]) + float(cur_obs["value"]) - float(prev_obs["value"])
        ltm_metrics[mkey] = {
            "val": round(val, 6),
            "unit": ccy,
            "end": chosen_end or sanitize_filed_date(str(cur_obs.get("period_end") or "")),
            "basis": "derived",
            "formula": f"FY{base_fy} + {next_fy}-{chosen_fp} ({chosen_dur}) - {base_fy}-{chosen_fp} ({chosen_dur})",
        }

    # For Balance Sheet instant metrics, use the latest instant snapshot matching next_fy/chosen_fp (or newest overall)
    bs_keys = {mkey for (stmt, mkey, _fy, _fp, _dur) in by_slot if stmt == "bs"}
    for mkey in bs_keys:
        cand = by_slot.get(("bs", mkey, next_fy, chosen_fp, "instant"))
        if cand is None:
            # Fallback to newest instant for this metric
            instants = [
                obs
                for (stmt, mk, _fy, _fp, dur), obs in by_slot.items()
                if stmt == "bs" and mk == mkey and dur == "instant"
            ]
            if instants:
                cand = max(
                    instants,
                    key=lambda o: (
                        int(o.get("fiscal_year") or 0),
                        _PERIOD_SORT_ORDINAL.get(str(o.get("fiscal_period") or "").upper(), 0),
                    ),
                )
        if cand is not None:
            ltm_metrics[mkey] = {
                "val": float(cand["value"]),
                "unit": str(cand.get("currency") or ""),
                "end": sanitize_filed_date(str(cand.get("period_end") or "")),
                "basis": str(cand.get("basis") or "reported"),
                "formula": format_period_key(int(cand["fiscal_year"]), str(cand["fiscal_period"])),
            }

    if not ltm_metrics:
        return {}, None

    ltm_meta = {
        "label": "LTM",
        "as_of_period": format_period_key(next_fy, chosen_fp),
        "period_end": chosen_end,
        "base_fy": f"FY{base_fy}",
        "ytd_duration": chosen_dur,
    }
    return ltm_metrics, ltm_meta


def build_ratios_and_valuation_inputs(
    winners: Mapping[tuple[str, str, int, str, str, str], dict[str, Any]],
    collapsed: Mapping[tuple[str, str, int, str], dict[str, Any]],
    *,
    selected_periods: Sequence[str],
    period_meta: Mapping[str, Mapping[str, str]],
    template: TemplateKind,
) -> dict[str, Any]:
    """Build multi-period analytical ratios, LTM column, and corporate EV/Net Debt/EBITDA inputs.

    Strictly suppresses EBITDA, Total Debt, Net Debt, and EV inputs when `template == "bank"`.
    """
    ltm_metrics, ltm_meta = compute_ltm_snapshot(winners)

    # Index collapsed metrics by (metric_key, period_key)
    by_mp: dict[tuple[str, str], dict[str, Any]] = {}
    all_periods_set = set(selected_periods)
    for (_stmt, mkey, fy, fp), obs in collapsed.items():
        pkey = format_period_key(fy, fp)
        if pkey not in all_periods_set:
            continue
        by_mp[(mkey, pkey)] = {
            "val": float(obs["value"]),
            "unit": str(obs.get("currency") or ""),
            "end": sanitize_filed_date(str(obs.get("period_end") or "")),
            "basis": str(obs.get("basis") or "reported"),
        }

    if ltm_metrics:
        for mkey, cell in ltm_metrics.items():
            by_mp[(mkey, "LTM")] = cell

    # Order periods for ratios: place LTM at the newest end matching selected_periods direction
    ratios_periods = list(selected_periods)
    if ltm_metrics and ratios_periods:
        if len(ratios_periods) >= 2 and _period_sort_key(ratios_periods[0]) > _period_sort_key(
            ratios_periods[-1]
        ):
            ratios_periods = ["LTM", *ratios_periods]
        else:
            ratios_periods = [*ratios_periods, "LTM"]

    def _cell(mkey: str, p: str) -> dict[str, Any] | None:
        return by_mp.get((mkey, p))

    def _val(mkey: str, p: str) -> float | None:
        c = _cell(mkey, p)
        if c is None:
            return None
        v = c.get("val")
        return float(v) if isinstance(v, (int, float)) and math.isfinite(v) else None

    def _unit(mkey: str, p: str) -> str:
        c = _cell(mkey, p)
        return str(c.get("unit") or "") if c else ""

    def _end(p: str) -> str:
        if p == "LTM" and ltm_meta:
            return ltm_meta.get("period_end", "")
        return str((period_meta.get(p) or {}).get("period_end") or "")

    def _is_annual_or_ltm(p: str) -> bool:
        if p == "LTM":
            return True
        return p.startswith("FY")

    ratio_rows: list[dict[str, Any]] = []

    def _add_ratio_row(
        key: str,
        label: str,
        section: str,
        fmt: Literal["currency", "pct", "multiple"],
        formula: str,
        values: dict[str, dict[str, Any]],
    ) -> None:
        if not values:
            return
        unit = "%" if fmt == "pct" else ("x" if fmt == "multiple" else "")
        if fmt == "currency":
            for v in values.values():
                if v.get("unit"):
                    unit = str(v["unit"])
                    break
        ratio_rows.append(
            {
                "key": key,
                "label": label,
                "section": section,
                "format": fmt,
                "unit": unit,
                "formula": formula,
                "values": {p: values[p] for p in ratios_periods if p in values},
            }
        )

    if template == "bank":
        # Bank-only ratios (strictly no EBITDA, Total Debt, Net Debt, or EV)
        roe_vals: dict[str, dict[str, Any]] = {}
        for p in ratios_periods:
            if not _is_annual_or_ltm(p):
                continue
            ni = _val("net_income", p)
            eq = _val("stockholders_equity", p)
            if ni is not None and eq is not None and eq > 0:
                roe_vals[p] = {"val": round(ni / eq * 100, 2), "unit": "%", "end": _end(p)}
        _add_ratio_row(
            "roe_pct",
            "Return on Equity (ROE)",
            "Returns",
            "pct",
            "Net Profit / Total Equity",
            roe_vals,
        )
        return {
            "ratios_periods": ratios_periods,
            "ratios": ratio_rows,
            "ltm_meta": ltm_meta,
            "valuation_inputs": None,
        }

    # --- CORPORATE ANALYTICS (EBITDA, Margins, Cash Flow, Capital Structure, Net Debt, Returns) ---
    ebitda_vals: dict[str, dict[str, Any]] = {}
    gross_margin_vals: dict[str, dict[str, Any]] = {}
    op_margin_vals: dict[str, dict[str, Any]] = {}
    ebitda_margin_vals: dict[str, dict[str, Any]] = {}
    net_margin_vals: dict[str, dict[str, Any]] = {}
    fcf_margin_vals: dict[str, dict[str, Any]] = {}
    fcf_conv_vals: dict[str, dict[str, Any]] = {}
    capex_pct_vals: dict[str, dict[str, Any]] = {}
    sbc_pct_vals: dict[str, dict[str, Any]] = {}
    total_debt_vals: dict[str, dict[str, Any]] = {}
    cash_sti_vals: dict[str, dict[str, Any]] = {}
    net_debt_vals: dict[str, dict[str, Any]] = {}
    nd_ebitda_vals: dict[str, dict[str, Any]] = {}
    leases_vals: dict[str, dict[str, Any]] = {}
    roe_vals_c: dict[str, dict[str, Any]] = {}
    roic_vals: dict[str, dict[str, Any]] = {}
    shares_yoy_vals: dict[str, dict[str, Any]] = {}

    for p in ratios_periods:
        rev = _val("revenue", p)
        gp = _val("gross_profit", p)
        opinc = _val("operating_income", p)
        da = _val("depreciation_amortization", p)
        ni = _val("net_income", p)
        fcf = _val("free_cash_flow", p)
        capex = _val("capex", p)
        sbc = _val("stock_based_comp", p)
        pretax = _val("pretax_income", p)
        tax = _val("income_tax", p)
        eq = _val("stockholders_equity", p)
        cash = _val("cash", p)
        sti = _val("short_term_investments", p)
        std = _val("short_term_debt", p)
        ltd = _val("long_term_debt", p)
        lease_c = _val("operating_lease_liabilities_current", p)
        lease_nc = _val("operating_lease_liabilities_noncurrent", p)
        ccy = _unit("revenue", p) or _unit("cash", p) or _unit("total_assets", p)
        end = _end(p)

        ebitda: float | None = None
        if opinc is not None and da is not None:
            ebitda = opinc + abs(da)
            ebitda_vals[p] = {
                "val": round(ebitda, 2),
                "unit": _unit("operating_income", p) or ccy,
                "end": end,
                "formula": f"OpInc ({opinc:,.0f}) + D&A ({abs(da):,.0f})",
            }

        if rev is not None and rev > 0:
            if gp is not None:
                gross_margin_vals[p] = {"val": round(gp / rev * 100, 2), "unit": "%", "end": end}
            if opinc is not None:
                op_margin_vals[p] = {"val": round(opinc / rev * 100, 2), "unit": "%", "end": end}
            if ebitda is not None:
                ebitda_margin_vals[p] = {
                    "val": round(ebitda / rev * 100, 2),
                    "unit": "%",
                    "end": end,
                }
            if ni is not None:
                net_margin_vals[p] = {"val": round(ni / rev * 100, 2), "unit": "%", "end": end}
            if fcf is not None:
                fcf_margin_vals[p] = {"val": round(fcf / rev * 100, 2), "unit": "%", "end": end}
            if capex is not None:
                capex_pct_vals[p] = {
                    "val": round(abs(capex) / rev * 100, 2),
                    "unit": "%",
                    "end": end,
                }
            if sbc is not None:
                sbc_pct_vals[p] = {"val": round(abs(sbc) / rev * 100, 2), "unit": "%", "end": end}

        if fcf is not None and ni is not None and ni > 0:
            fcf_conv_vals[p] = {"val": round(fcf / ni * 100, 1), "unit": "%", "end": end}

        total_debt: float | None = None
        if std is not None or ltd is not None:
            total_debt = max(0.0, std or 0.0) + max(0.0, ltd or 0.0)
            total_debt_vals[p] = {
                "val": round(total_debt, 2),
                "unit": _unit("long_term_debt", p) or _unit("short_term_debt", p) or ccy,
                "end": end,
            }

        cash_sti: float | None = None
        if cash is not None or sti is not None:
            cash_sti = max(0.0, cash or 0.0) + max(0.0, sti or 0.0)
            cash_sti_vals[p] = {
                "val": round(cash_sti, 2),
                "unit": _unit("cash", p) or _unit("short_term_investments", p) or ccy,
                "end": end,
            }

        net_debt: float | None = None
        if total_debt is not None and cash_sti is not None:
            net_debt = total_debt - cash_sti
            net_debt_vals[p] = {
                "val": round(net_debt, 2),
                "unit": _unit("cash", p) or ccy,
                "end": end,
            }
        elif cash_sti is not None and _val("total_liabilities", p) is not None:
            # Zero-debt corporate with reported balance sheet
            net_debt = -cash_sti
            net_debt_vals[p] = {
                "val": round(net_debt, 2),
                "unit": _unit("cash", p) or ccy,
                "end": end,
            }

        if lease_c is not None or lease_nc is not None:
            leases_vals[p] = {
                "val": round(max(0.0, lease_c or 0.0) + max(0.0, lease_nc or 0.0), 2),
                "unit": _unit("operating_lease_liabilities_noncurrent", p)
                or _unit("operating_lease_liabilities_current", p)
                or ccy,
                "end": end,
            }

        if _is_annual_or_ltm(p):
            if net_debt is not None and ebitda is not None and ebitda > 0:
                nd_ebitda_vals[p] = {
                    "val": round(net_debt / ebitda, 2),
                    "unit": "x",
                    "end": end,
                }
            if ni is not None and eq is not None and eq > 0:
                roe_vals_c[p] = {"val": round(ni / eq * 100, 2), "unit": "%", "end": end}
            if opinc is not None and eq is not None:
                eff_tax = 0.21
                if pretax is not None and pretax > 0 and tax is not None:
                    eff_tax = max(0.0, min(0.35, tax / pretax))
                nopat = opinc * (1.0 - eff_tax)
                inv_cap = eq + (total_debt or 0.0) - (cash or 0.0)
                if inv_cap > 0:
                    roic_vals[p] = {"val": round(nopat / inv_cap * 100, 2), "unit": "%", "end": end}

    # Diluted share count YoY % (annual periods)
    annual_chron = sorted(
        [p for p in ratios_periods if p.startswith("FY") and _val("diluted_shares", p)],
        key=_period_sort_key,
    )
    for idx in range(1, len(annual_chron)):
        prev_p, cur_p = annual_chron[idx - 1], annual_chron[idx]
        prev_s, cur_s = _val("diluted_shares", prev_p), _val("diluted_shares", cur_p)
        if prev_s and cur_s and prev_s > 0:
            shares_yoy_vals[cur_p] = {
                "val": round((cur_s - prev_s) / prev_s * 100, 2),
                "unit": "%",
                "end": _end(cur_p),
            }

    _add_ratio_row(
        "ebitda", "EBITDA", "Profitability", "currency", "Operating Income + D&A", ebitda_vals
    )
    _add_ratio_row(
        "gross_margin_pct",
        "Gross Margin",
        "Profitability",
        "pct",
        "Gross Profit / Revenue",
        gross_margin_vals,
    )
    _add_ratio_row(
        "operating_margin_pct",
        "Operating Margin",
        "Profitability",
        "pct",
        "Operating Income / Revenue",
        op_margin_vals,
    )
    _add_ratio_row(
        "ebitda_margin_pct",
        "EBITDA Margin",
        "Profitability",
        "pct",
        "EBITDA / Revenue",
        ebitda_margin_vals,
    )
    _add_ratio_row(
        "net_margin_pct",
        "Net Margin",
        "Profitability",
        "pct",
        "Net Income / Revenue",
        net_margin_vals,
    )
    _add_ratio_row(
        "fcf_margin_pct",
        "FCF Margin",
        "Cash Flow",
        "pct",
        "Free Cash Flow / Revenue",
        fcf_margin_vals,
    )
    _add_ratio_row(
        "fcf_conversion_pct",
        "FCF Conversion",
        "Cash Flow",
        "pct",
        "Free Cash Flow / Net Income",
        fcf_conv_vals,
    )
    _add_ratio_row(
        "capex_pct_rev", "CapEx % of Revenue", "Cash Flow", "pct", "CapEx / Revenue", capex_pct_vals
    )
    _add_ratio_row(
        "sbc_pct_rev",
        "SBC % of Revenue",
        "Cash Flow",
        "pct",
        "Stock-Based Comp / Revenue",
        sbc_pct_vals,
    )
    _add_ratio_row(
        "total_debt",
        "Total Debt (Financial)",
        "Capital Structure",
        "currency",
        "Short-Term Debt + Long-Term Debt",
        total_debt_vals,
    )
    _add_ratio_row(
        "cash_and_st_investments",
        "Cash & ST Investments",
        "Capital Structure",
        "currency",
        "Cash & Equivalents + ST Investments",
        cash_sti_vals,
    )
    _add_ratio_row(
        "net_debt",
        "Net Debt / (Net Cash)",
        "Capital Structure",
        "currency",
        "Total Debt - Cash & ST Investments",
        net_debt_vals,
    )
    _add_ratio_row(
        "net_debt_to_ebitda",
        "Net Debt / EBITDA",
        "Capital Structure",
        "multiple",
        "Net Debt / EBITDA",
        nd_ebitda_vals,
    )
    _add_ratio_row(
        "operating_lease_liabilities",
        "Operating Lease Liabilities (Memo)",
        "Capital Structure",
        "currency",
        "Current + Non-Current Operating Leases",
        leases_vals,
    )
    _add_ratio_row(
        "roe_pct",
        "Return on Equity (ROE)",
        "Returns",
        "pct",
        "Net Income / Stockholders' Equity",
        roe_vals_c,
    )
    _add_ratio_row(
        "roic_pct",
        "Return on Invested Capital (ROIC)",
        "Returns",
        "pct",
        "NOPAT / (Equity + Debt - Cash)",
        roic_vals,
    )
    _add_ratio_row(
        "diluted_shares_yoy_pct",
        "Diluted Share Count YoY",
        "Capital Structure",
        "pct",
        "YoY % Change in Diluted Shares",
        shares_yoy_vals,
    )

    # Build latest corporate valuation_inputs (using LTM if available, else newest FY; newest BS instant)
    all_bs_slots = [
        (fy, fp, obs)
        for (stmt, mkey, fy, fp), obs in collapsed.items()
        if stmt == "bs"
        and mkey
        in ("cash", "short_term_investments", "short_term_debt", "long_term_debt", "total_assets")
    ]
    latest_bs_p: str | None = None
    if all_bs_slots:
        best_fy, best_fp, _ = max(
            all_bs_slots,
            key=lambda x: (x[0], _PERIOD_SORT_ORDINAL.get(x[1], 0)),
        )
        latest_bs_p = format_period_key(best_fy, best_fp)

    def _latest_bs_val(mkey: str) -> tuple[float | None, str]:
        if latest_bs_p is None:
            return None, ""
        # Check collapsed directly across all periods (even if selected_periods was annual-only)
        m_fy_fp = _parse_period_label(latest_bs_p)
        if m_fy_fp is not None:
            obs = collapsed.get(("bs", mkey, m_fy_fp[0], m_fy_fp[1]))
            if obs is not None:
                return float(obs["value"]), str(obs.get("currency") or "")
        return None, ""

    cash_v, c_ccy = _latest_bs_val("cash")
    sti_v, sti_ccy = _latest_bs_val("short_term_investments")
    std_v, std_ccy = _latest_bs_val("short_term_debt")
    ltd_v, ltd_ccy = _latest_bs_val("long_term_debt")
    nci_v, nci_ccy = _latest_bs_val("minority_interest")
    pref_v, pref_ccy = _latest_bs_val("preferred_stock")
    lc_v, _ = _latest_bs_val("operating_lease_liabilities_current")
    lnc_v, _ = _latest_bs_val("operating_lease_liabilities_noncurrent")

    rep_ccy = c_ccy or sti_ccy or ltd_ccy or std_ccy or nci_ccy or pref_ccy
    bs_end = str((period_meta.get(latest_bs_p or "") or {}).get("period_end") or "")
    if not bs_end and latest_bs_p:
        m_fy_fp = _parse_period_label(latest_bs_p)
        if m_fy_fp:
            for mk in ("cash", "total_assets", "long_term_debt"):
                o = collapsed.get(("bs", mk, m_fy_fp[0], m_fy_fp[1]))
                if o and o.get("period_end"):
                    bs_end = sanitize_filed_date(str(o["period_end"]))
                    break

    total_debt_latest = (
        max(0.0, std_v or 0.0) + max(0.0, ltd_v or 0.0)
        if (std_v is not None or ltd_v is not None)
        else 0.0
    )
    has_debt_or_bs = latest_bs_p is not None and (
        cash_v is not None or sti_v is not None or std_v is not None or ltd_v is not None
    )
    cash_sti_latest = max(0.0, cash_v or 0.0) + max(0.0, sti_v or 0.0)
    net_debt_latest = (total_debt_latest - cash_sti_latest) if has_debt_or_bs else None
    leases_latest = (
        max(0.0, lc_v or 0.0) + max(0.0, lnc_v or 0.0)
        if (lc_v is not None or lnc_v is not None)
        else None
    )

    # Latest LTM or newest FY flow metrics
    flow_period: str | None = None
    flow_is_ltm = False
    if ltm_metrics and ("revenue" in ltm_metrics or "operating_income" in ltm_metrics):
        flow_period = f"LTM ({ltm_meta['as_of_period']})" if ltm_meta else "LTM"
        flow_is_ltm = True
        ltm_rev = float(ltm_metrics["revenue"]["val"]) if "revenue" in ltm_metrics else None
        ltm_opinc = (
            float(ltm_metrics["operating_income"]["val"])
            if "operating_income" in ltm_metrics
            else None
        )
        ltm_da = (
            abs(float(ltm_metrics["depreciation_amortization"]["val"]))
            if "depreciation_amortization" in ltm_metrics
            else None
        )
        ltm_ebitda = (
            (ltm_opinc + ltm_da) if (ltm_opinc is not None and ltm_da is not None) else None
        )
        ltm_fcf = (
            float(ltm_metrics["free_cash_flow"]["val"]) if "free_cash_flow" in ltm_metrics else None
        )
        if not rep_ccy and "revenue" in ltm_metrics:
            rep_ccy = str(ltm_metrics["revenue"].get("unit") or "")
    else:
        fy_list = sorted(
            {
                fy
                for (stmt, mkey, fy, fp) in collapsed
                if stmt == "pnl" and fp == "FY" and mkey in ("revenue", "operating_income")
            }
        )
        if fy_list:
            y = fy_list[-1]
            flow_period = f"FY{y}"
            rev_o = collapsed.get(("pnl", "revenue", y, "FY"))
            op_o = collapsed.get(("pnl", "operating_income", y, "FY"))
            da_o = collapsed.get(("cf", "depreciation_amortization", y, "FY"))
            fcf_o = collapsed.get(("cf", "free_cash_flow", y, "FY"))
            ltm_rev = float(rev_o["value"]) if rev_o else None
            ltm_opinc = float(op_o["value"]) if op_o else None
            ltm_da = abs(float(da_o["value"])) if da_o else None
            ltm_ebitda = (
                (ltm_opinc + ltm_da) if (ltm_opinc is not None and ltm_da is not None) else None
            )
            ltm_fcf = float(fcf_o["value"]) if fcf_o else None
            if not rep_ccy and rev_o:
                rep_ccy = str(rev_o.get("currency") or "")
        else:
            ltm_rev = ltm_opinc = ltm_da = ltm_ebitda = ltm_fcf = None

    valuation_inputs: dict[str, Any] | None = None
    if has_debt_or_bs or ltm_ebitda is not None or ltm_rev is not None:
        valuation_inputs = {
            "template": "corporate",
            "currency": rep_ccy,
            "bs_period": latest_bs_p,
            "bs_period_end": bs_end,
            "short_term_debt": std_v,
            "long_term_debt": ltd_v,
            "total_debt": round(total_debt_latest, 2) if has_debt_or_bs else None,
            "cash": cash_v,
            "short_term_investments": sti_v,
            "cash_and_st_investments": round(cash_sti_latest, 2) if has_debt_or_bs else None,
            "net_debt": round(net_debt_latest, 2) if net_debt_latest is not None else None,
            "minority_interest": max(0.0, nci_v) if nci_v is not None else 0.0,
            "preferred_stock": max(0.0, pref_v) if pref_v is not None else 0.0,
            "operating_lease_liabilities": round(leases_latest, 2)
            if leases_latest is not None
            else None,
            "flow_period": flow_period,
            "flow_is_ltm": flow_is_ltm,
            "revenue": round(ltm_rev, 2) if ltm_rev is not None else None,
            "operating_income": round(ltm_opinc, 2) if ltm_opinc is not None else None,
            "depreciation_amortization": round(ltm_da, 2) if ltm_da is not None else None,
            "ebitda": round(ltm_ebitda, 2) if ltm_ebitda is not None else None,
            "free_cash_flow": round(ltm_fcf, 2) if ltm_fcf is not None else None,
        }

    return {
        "ratios_periods": ratios_periods,
        "ratios": ratio_rows,
        "ltm_meta": ltm_meta,
        "valuation_inputs": valuation_inputs,
    }


def _parse_period_label(pkey: str) -> tuple[int, str] | None:
    if pkey.startswith("FY") and pkey[2:].isdigit():
        return (int(pkey[2:]), "FY")
    m = re.match(r"^(\d{4})-(Q[1-4]|H[12])$", pkey)
    if m:
        return (int(m.group(1)), m.group(2))
    return None


def compute_corporate_valuation(
    valuation_inputs: Mapping[str, Any] | None,
    *,
    market_cap: float | None,
    market_currency: str | None,
    fx_rate: float | None = None,
    fx_date: str | None = None,
) -> dict[str, Any] | None:
    """Compute FX-safe Enterprise Value, Net Debt, EBITDA, and multiples for corporates only.

    Returns `None` for banks (`valuation_inputs is None` or `template != "corporate"`).
    Never mixes currencies: if `market_currency != reporting_currency` and `fx_rate` is None,
    omits Enterprise Value and EV multiples while still returning Net Debt and EBITDA in
    reporting currency.
    """
    if not valuation_inputs or valuation_inputs.get("template") != "corporate":
        return None

    rep_ccy = str(valuation_inputs.get("currency") or "").upper()
    mkt_ccy = str(market_currency or "").upper()
    if mkt_ccy == "GBP" and market_currency == "GBp":
        mkt_ccy = "GBP"

    converted_mcap: float | None = None
    applied_fx: float | None = None
    currency_mismatch = False
    if (
        isinstance(market_cap, (int, float))
        and math.isfinite(market_cap)
        and market_cap > 0
        and rep_ccy
    ):
        if not mkt_ccy or mkt_ccy == rep_ccy:
            converted_mcap = float(market_cap)
            applied_fx = 1.0
        elif isinstance(fx_rate, (int, float)) and math.isfinite(fx_rate) and fx_rate > 0:
            converted_mcap = float(market_cap) * float(fx_rate)
            applied_fx = float(fx_rate)
        else:
            currency_mismatch = True

    total_debt = valuation_inputs.get("total_debt")
    cash_sti = valuation_inputs.get("cash_and_st_investments")
    net_debt = valuation_inputs.get("net_debt")
    minority = float(valuation_inputs.get("minority_interest") or 0.0)
    preferred = float(valuation_inputs.get("preferred_stock") or 0.0)
    leases = valuation_inputs.get("operating_lease_liabilities")

    ev: float | None = None
    if converted_mcap is not None and net_debt is not None:
        ev = round(converted_mcap + float(net_debt) + minority + preferred, 2)

    rev = valuation_inputs.get("revenue")
    ebitda = valuation_inputs.get("ebitda")
    fcf = valuation_inputs.get("free_cash_flow")

    def _mult(num: float | None, den: Any) -> float | None:
        if num is None or not isinstance(den, (int, float)) or not math.isfinite(den) or den <= 0:
            return None
        return round(num / float(den), 2)

    return {
        "template": "corporate",
        "currency": rep_ccy,
        "market_currency": mkt_ccy or rep_ccy,
        "market_cap_original": round(float(market_cap), 2)
        if isinstance(market_cap, (int, float)) and math.isfinite(market_cap)
        else None,
        "market_cap": round(converted_mcap, 2) if converted_mcap is not None else None,
        "fx_rate": round(applied_fx, 6) if applied_fx is not None else None,
        "fx_date": fx_date if applied_fx not in (None, 1.0) else None,
        "currency_mismatch": currency_mismatch,
        "bs_period": valuation_inputs.get("bs_period"),
        "bs_period_end": valuation_inputs.get("bs_period_end"),
        "flow_period": valuation_inputs.get("flow_period"),
        "flow_is_ltm": bool(valuation_inputs.get("flow_is_ltm")),
        "enterprise_value": ev,
        "total_debt": total_debt,
        "cash_and_st_investments": cash_sti,
        "net_debt": net_debt,
        "minority_interest": minority,
        "preferred_stock": preferred,
        "operating_lease_liabilities": leases,
        "revenue": rev,
        "ebitda": ebitda,
        "free_cash_flow": fcf,
        "ev_to_revenue": _mult(ev, rev),
        "ev_to_ebitda": _mult(ev, ebitda),
        "ev_to_fcf": _mult(ev, fcf),
        "net_debt_to_ebitda": _mult(float(net_debt), ebitda) if net_debt is not None else None,
    }


def list_template_sections(
    template: TemplateKind, *, include_bank_cf: bool = False
) -> tuple[str, ...]:
    """Return ordered UI section keys for a template."""
    if template == "bank":
        return (
            ("pnl", "bs", "cf", "capital", "kpi")
            if include_bank_cf
            else ("pnl", "bs", "capital", "kpi")
        )
    return ("pnl", "bs", "cf", "kpi")


__all__ = [
    "BANK_METRICS",
    "BANK_SIGNAL_METRICS",
    "CORPORATE_METRICS",
    "MetricSpec",
    "PeriodicityKind",
    "StatementKind",
    "TemplateKind",
    "VerificationStatus",
    "build_financial_statements",
    "build_ratios_and_valuation_inputs",
    "compute_corporate_valuation",
    "compute_ltm_snapshot",
    "derive_missing_observations",
    "detect_template_kind",
    "evaluate_statement_checks",
    "extract_all_numeric_tokens",
    "format_period_key",
    "list_template_sections",
    "number_occurs_in_text",
    "sanitize_filed_date",
    "select_winning_observations",
]
