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

    # 2. Cross-line derivations (Gross Profit, Free Cash Flow, Bank Pre-Provision Profit)
    period_slots: set[tuple[int, str, str]] = {
        (fy, fp, dur) for (_stmt, _mkey, fy, fp, dur) in by_slot if dur in ("3M", "6M", "12M")
    }
    for fy, fp, dur in sorted(period_slots):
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
    return {
        "template": resolved_template,
        "periods": selected_periods,
        "period_meta": {p: period_meta[p] for p in selected_periods if p in period_meta},
        "statements": statements_grouped,
        "rows": flat_rows,
        "derived_rows": derived_rows,
        "checks": checks,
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
