"""Canonical multi-tier financial observation model, templates, derivations, and tie-out checks.

Pure domain logic (zero network or DB I/O) shared by SEC XBRL, ESEF xBRL-JSON,
Tier 2 databook openpyxl extraction, Tier 3 LLM PDF extraction, Web UI, `.xlsx` export, and MCP.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from filings_library.ordinary_returns import annual_ordinary, equity_return, previous_year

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
    MetricSpec("regulatory_charges", "Regulatory Charges / Bank Levies", "pnl", is_flow=True),
    MetricSpec("pre_provision_profit", "Pre-Provision Profit", "pnl", is_flow=True),
    MetricSpec("loan_loss_provisions", "Loan Loss Provisions", "pnl", is_flow=True),
    MetricSpec("pretax_income", "Pre-Tax Profit", "pnl", is_flow=True),
    MetricSpec("income_tax", "Income Tax", "pnl", is_flow=True),
    MetricSpec("net_income", "Net Profit", "pnl", is_flow=True),
    MetricSpec("at1_coupon", "AT1 Coupon / Distribution", "pnl", is_flow=True),
    MetricSpec("eps_diluted", "Diluted EPS", "pnl", is_flow=True, is_per_share=True),
    MetricSpec("diluted_shares", "Diluted Shares", "pnl", is_flow=True),
    # Balance Sheet
    MetricSpec("cash_and_central_bank", "Cash & Central Bank Balances", "bs", is_flow=False),
    MetricSpec("loans_and_advances", "Loans & Advances to Customers", "bs", is_flow=False),
    MetricSpec("securities_and_investments", "Financial Assets & Securities", "bs", is_flow=False),
    MetricSpec("total_assets", "Total Assets", "bs", is_flow=False),
    MetricSpec("customer_deposits", "Customer Deposits", "bs", is_flow=False),
    MetricSpec("debt_securities_issued", "Debt Securities Issued", "bs", is_flow=False),
    MetricSpec("total_liabilities", "Total Liabilities", "bs", is_flow=False),
    MetricSpec("stockholders_equity", "Total Equity", "bs", is_flow=False),
    MetricSpec("perpetual_capital", "Perpetual Capital (AT1) in Equity", "bs", is_flow=False),
    MetricSpec("tangible_equity", "Tangible Equity", "bs", is_flow=False),
    # Capital & Asset Quality
    MetricSpec("rwa", "Risk-Weighted Assets (RWA)", "capital", is_flow=False),
    MetricSpec("cet1_capital", "CET1 Capital", "capital", is_flow=False),
    MetricSpec("cet1_ratio", "CET1 Ratio", "capital", is_flow=False, is_ratio=True),
    MetricSpec(
        "foreseeable_distributions",
        "Foreseeable Distributions (CET1 Deduction)",
        "capital",
        is_flow=False,
    ),
    MetricSpec("tier1_capital", "Tier 1 Capital", "capital", is_flow=False),
    MetricSpec("tier1_ratio", "Tier 1 Ratio", "capital", is_flow=False, is_ratio=True),
    MetricSpec(
        "total_capital_ratio", "Total Capital Ratio", "capital", is_flow=False, is_ratio=True
    ),
    MetricSpec("leverage_ratio", "Leverage Ratio", "capital", is_flow=False, is_ratio=True),
    MetricSpec(
        "cet1_mda_requirement",
        "CET1 MDA Requirement (SREP)",
        "capital",
        is_flow=False,
        is_ratio=True,
    ),
    MetricSpec("cost_to_income", "Cost / Income Ratio", "capital", is_flow=True, is_ratio=True),
    MetricSpec("nim", "Net Interest Margin (NIM)", "capital", is_flow=True, is_ratio=True),
    MetricSpec("cost_of_risk", "Cost of Risk (CoR)", "capital", is_flow=True, is_ratio=True),
    MetricSpec("npl_ratio", "NPL / NPE Ratio (Gross)", "capital", is_flow=False, is_ratio=True),
    MetricSpec(
        "npl_coverage_ratio",
        "NPL / NPE Coverage Ratio",
        "capital",
        is_flow=False,
        is_ratio=True,
    ),
    MetricSpec("npl_gross", "Gross NPLs / NPEs (Stage 3)", "capital", is_flow=False),
    MetricSpec("npl_ratio_net", "Net NPL / NPE Ratio", "capital", is_flow=False, is_ratio=True),
    MetricSpec("stage2_loans", "Stage 2 Gross Loans (IFRS 9)", "capital", is_flow=False),
    MetricSpec("loan_loss_allowances", "Loan Loss Allowances (ECL)", "capital", is_flow=False),
    MetricSpec("lcr", "Liquidity Coverage Ratio (LCR)", "capital", is_flow=False, is_ratio=True),
    MetricSpec("nsfr", "Net Stable Funding Ratio (NSFR)", "capital", is_flow=False, is_ratio=True),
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
        "tier1_capital",
        "total_capital_ratio",
        "leverage_ratio",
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


def _normalize_period_end(
    raw: object,
    fiscal_year: int | None = None,
    fiscal_period: str | None = None,
) -> str:
    """Return normalized ISO `period_end` (`YYYY-MM-DD`) or `""`."""
    pe = sanitize_filed_date(str(raw or ""))
    try:
        date.fromisoformat(pe)
    except ValueError:
        return ""
    if fiscal_year and str(fiscal_period or "").strip().upper() == "FY":
        if pe == f"{fiscal_year + 1}-01-01":
            return f"{fiscal_year}-12-31"
    return pe


def _same_actual_end(end_a: str, end_b: str) -> bool:
    """Return True iff both dates are explicit ISO dates and match exactly."""
    return bool(end_a) and bool(end_b) and end_a == end_b


def _normalize_reporting_basis(raw: object) -> str:
    basis = str(raw or "reported").strip().lower()
    return basis or "reported"


def _compatible_reporting_basis(basis_a: object, basis_b: object) -> bool:
    a = _normalize_reporting_basis(basis_a)
    b = _normalize_reporting_basis(basis_b)
    return a == b or {a, b} <= {"reported", "derived"}


def _normalize_verification_status(raw: object) -> VerificationStatus:
    status = str(raw or "unverified").strip().lower()
    if status in _VERIFICATION_RANK:
        return status  # type: ignore[return-value]
    return "unverified"


def _worst_verification_status(*statuses: str | None) -> VerificationStatus | None:
    present: list[VerificationStatus] = [
        _normalize_verification_status(s) for s in statuses if s is not None
    ]
    if not present:
        return None
    return max(present, key=_VERIFICATION_RANK.__getitem__)


def _capital_same_date_rank(
    obs: Mapping[str, Any],
    period_key: str,
    *,
    preferred_period: str | None = None,
) -> tuple[int, int, tuple[int, int, int, int, str, str, int], int, tuple[int, int]]:
    """Rank same-date capital candidates: verified beats unverified, then basis/rank/period."""
    ver_rank = _VERIFICATION_RANK.get(
        _normalize_verification_status(obs.get("verification_status")), 2
    )
    basis_pref = {"phased_in": 3, "fully_implemented": 1, "derived": 0}.get(
        _normalize_reporting_basis(obs.get("basis")), 2
    )
    exact_period = 1 if (preferred_period and period_key == preferred_period) else 0
    return (
        -ver_rank,
        basis_pref,
        _observation_rank(obs),
        exact_period,
        _period_sort_key(period_key),
    )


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
    return number_occurs_in_tokens(value, extract_all_numeric_tokens(text), scale=scale)


def number_occurs_in_tokens(value: float, tokens: set[str], *, scale: int = 1) -> bool:
    """Check a value against a section's already normalized numeric tokens."""
    if not tokens or not math.isfinite(value):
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


_COST_METRICS = frozenset(
    {
        "cost_of_revenue",
        "operating_expenses",
        "sga_expense",
        "rd_expense",
        "interest_expense",
        "capex",
        "depreciation_amortization",
    }
)
_FORM_FAMILY_RANK: dict[str, int] = {
    "annual_report": 4,
    "financial_statements": 4,
    "interim_report": 3,
    "quarterly_report": 3,
    "databook": 2,
    "results_release": 1,
    "offering": 0,
    "current_report": 0,
}


def _observation_rank(obs: Mapping[str, Any]) -> tuple[int, int, int, int, str, str, int]:
    """Ranking key where LOWER tier/verification and HIGHER decimals/form_family/filed_date/doc-link win.

    Returns a tuple compared with `max()` (higher tuple wins).
    """
    tier = int(obs.get("tier") or 3)
    ver_status = str(obs.get("verification_status") or "unverified")
    ver_rank = _VERIFICATION_RANK.get(ver_status, 2)
    raw_dec = obs.get("decimals")
    dec_score = int(raw_dec) if isinstance(raw_dec, (int, float)) else -999
    form_fam = str(obs.get("form_family") or "").strip().lower()
    fam_rank = _FORM_FAMILY_RANK.get(form_fam, 0)
    filed = sanitize_filed_date(str(obs.get("filed_date") or ""))
    period_end = sanitize_filed_date(str(obs.get("period_end") or ""))
    has_doc = 1 if str(obs.get("document_id") or "").strip() else 0
    # Higher tuple wins in max(): negate tier and ver_rank so tier=1 > tier=2 > tier=3
    return (-tier, -ver_rank, dec_score, fam_rank, filed, period_end, has_doc)


# Figures from interim tables are shown as printed and never combined with other documents: the
# annual report may use another basis, for example before a business was reclassified.
_STANDALONE_METHOD = "html_interim"


def _one_interim_report_per_period(
    observations: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Take a period's interim lines from the newest report only; an older one may be restated."""
    newest: dict[tuple[str, int, str, str], tuple[str, str]] = {}

    def slot(obs: Mapping[str, Any]) -> tuple[str, int, str, str]:
        return (
            str(obs.get("statement")),
            int(obs.get("fiscal_year") or 0),
            str(obs.get("fiscal_period")),
            str(obs.get("duration")),
        )

    def report(obs: Mapping[str, Any]) -> tuple[str, str]:
        return str(obs.get("filed_date") or ""), str(obs.get("document_id") or "")

    for obs in observations:
        if obs.get("source_method") == _STANDALONE_METHOD:
            newest[slot(obs)] = max(newest.get(slot(obs), ("", "")), report(obs))
    return [
        obs
        for obs in observations
        if obs.get("source_method") != _STANDALONE_METHOD or newest[slot(obs)] == report(obs)
    ]


def select_winning_observations(
    observations: Sequence[Mapping[str, Any]],
) -> dict[tuple[str, str, int, str, str, str], dict[str, Any]]:
    """Select one winning observation per `(statement, metric_key, fy, fp, duration, basis)`.

    Ranks by: `tier ASC -> verification_status -> decimals DESC -> real ISO filed_date DESC`.
    Never lets `'undated'` outrank a real ISO date.
    """
    winners: dict[tuple[str, str, int, str, str, str], dict[str, Any]] = {}
    from datetime import date as _date
    from datetime import timedelta as _timedelta

    today_cutoff = (_date.today() + _timedelta(days=15)).isoformat()
    for obs in _one_interim_report_per_period(observations):
        val = obs.get("value")
        if not isinstance(val, (int, float)) or not math.isfinite(val):
            continue
        pe_iso = sanitize_filed_date(str(obs.get("period_end") or ""))
        if pe_iso and pe_iso > today_cutoff:
            continue
        filed_iso = sanitize_filed_date(str(obs.get("filed_date") or ""))
        if (
            pe_iso
            and filed_iso
            and str(obs.get("source_method") or "") in ("databook_xlsx", "pdf_layout")
        ):
            try:
                if _date.fromisoformat(pe_iso) > _date.fromisoformat(filed_iso) + _timedelta(
                    days=15
                ):
                    continue
            except ValueError:
                pass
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
    from filings_library.xbrl import same_period_end

    winners = select_winning_observations(observations)
    derived: list[dict[str, Any]] = []

    # Index by (statement, metric_key, fiscal_year, fiscal_period, duration) for reported/adjusted
    by_slot: dict[tuple[str, str, int, str, str], dict[str, Any]] = {}
    for (stmt, mkey, fy, fp, dur, basis), obs in winners.items():
        if basis == "reported" and obs.get("source_method") != _STANDALONE_METHOD:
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
        other: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        # A result is only as well checked as its weakest input.
        statuses = [str(o.get("verification_status") or "verified") for o in (base, other) if o]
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
            "verification_status": next((s for s in statuses if s != "verified"), "verified"),
            "filed_date": base.get("filed_date", ""),
        }

    def _difference(
        metric_key: str, longer: Mapping[str, Any], shorter: Mapping[str, Any]
    ) -> float:
        """Subtract year-to-date windows; costs may be printed negative in only one source."""
        a, b = float(longer["value"]), float(shorter["value"])
        if metric_key in _COST_METRICS and a * b < 0:
            return abs(a) - abs(b)
        return a - b

    def _ytd_dates_compatible(longer: Mapping[str, Any], shorter: Mapping[str, Any]) -> bool:
        """Reject inverted or oversized period_end spans when subtracting YTD windows."""
        raw_l = str(longer.get("period_end") or "").strip()[:10]
        raw_s = str(shorter.get("period_end") or "").strip()[:10]
        if not (_ISO_DATE_RE.match(raw_l) and _ISO_DATE_RE.match(raw_s)):
            return True
        try:
            delta = (date.fromisoformat(raw_l) - date.fromisoformat(raw_s)).days
        except ValueError:
            return True
        return 0 <= delta <= 130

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
            and _ytd_dates_compatible(q2_6m, q1_3m)
        ):
            d_obs = _make_derived(
                q2_6m,
                fiscal_period="Q2",
                duration="3M",
                value=_difference(mkey, q2_6m, q1_3m),
                other=q1_3m,
            )
            derived.append(d_obs)
            by_slot[(stmt, mkey, fy, "Q2", "3M")] = d_obs

        # Derive Q3 3M = Q3 9M - Q2 6M
        if (
            (stmt, mkey, fy, "Q3", "3M") not in by_slot
            and q3_9m is not None
            and q2_6m is not None
            and q3_9m.get("currency") == q2_6m.get("currency")
            and _ytd_dates_compatible(q3_9m, q2_6m)
        ):
            d_obs = _make_derived(
                q3_9m,
                fiscal_period="Q3",
                duration="3M",
                value=_difference(mkey, q3_9m, q2_6m),
                other=q2_6m,
            )
            derived.append(d_obs)
            by_slot[(stmt, mkey, fy, "Q3", "3M")] = d_obs

        # Derive Q4 3M = FY 12M - Q3 9M
        if (
            (stmt, mkey, fy, "Q4", "3M") not in by_slot
            and fy_12m is not None
            and q3_9m is not None
            and fy_12m.get("currency") == q3_9m.get("currency")
            and _ytd_dates_compatible(fy_12m, q3_9m)
        ):
            d_obs = _make_derived(
                fy_12m,
                fiscal_period="Q4",
                duration="3M",
                value=_difference(mkey, fy_12m, q3_9m),
                other=q3_9m,
            )
            derived.append(d_obs)
            by_slot[(stmt, mkey, fy, "Q4", "3M")] = d_obs

    def _same_day(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
        return same_period_end(a.get("period_end"), b.get("period_end"))

    # 2. Cross-line derivations (Gross Profit, Free Cash Flow, Split D&A, Bank Pre-Provision Profit)
    period_slots: set[tuple[int, str, str]] = {
        (fy, fp, dur) for (_stmt, _mkey, fy, fp, dur) in by_slot if dur in ("3M", "6M", "9M", "12M")
    }
    for fy, fp, dur in sorted(period_slots):
        # Split D&A: Depreciation + Amortization of Intangibles (or Depreciation alone when Amort absent)
        if ("cf", "depreciation_amortization", fy, fp, dur) not in by_slot:
            dep = by_slot.get(("cf", "depreciation", fy, fp, dur))
            amort = by_slot.get(("cf", "amortization_intangibles", fy, fp, dur))
            if dep is not None and (
                amort is None
                or (dep.get("currency") == amort.get("currency") and _same_day(dep, amort))
            ):
                da_val = abs(float(dep["value"])) + (
                    abs(float(amort["value"])) if amort is not None else 0.0
                )
                d_da = _make_derived(
                    dep,
                    metric_key="depreciation_amortization",
                    label="Depreciation & Amortization",
                    statement="cf",
                    value=da_val,
                    other=amort,
                )
                derived.append(d_da)
                by_slot[("cf", "depreciation_amortization", fy, fp, dur)] = d_da

        if dur not in ("3M", "6M", "12M"):
            continue
        # Gross Profit = Revenue - abs(Cost of Revenue)
        if ("pnl", "gross_profit", fy, fp, dur) not in by_slot:
            rev = by_slot.get(("pnl", "revenue", fy, fp, dur))
            cogs = by_slot.get(("pnl", "cost_of_revenue", fy, fp, dur))
            if (
                rev is not None
                and cogs is not None
                and rev.get("currency") == cogs.get("currency")
                and _same_day(rev, cogs)
            ):
                derived.append(
                    _make_derived(
                        rev,
                        metric_key="gross_profit",
                        label="Gross Profit",
                        statement="pnl",
                        value=float(rev["value"]) - abs(float(cogs["value"])),
                        other=cogs,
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
                and _same_day(ocf, capex)
            ):
                derived.append(
                    _make_derived(
                        ocf,
                        metric_key="free_cash_flow",
                        label="Free Cash Flow",
                        statement="cf",
                        value=float(ocf["value"]) - abs(float(capex["value"])),
                        other=capex,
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
                and _same_day(opinc, opex)
            ):
                derived.append(
                    _make_derived(
                        opinc,
                        metric_key="pre_provision_profit",
                        label="Pre-Provision Profit",
                        statement="pnl",
                        value=float(opinc["value"]) - abs(float(opex["value"])),
                        other=opex,
                    )
                )

    return derived


def evaluate_statement_checks(
    cell_index: Mapping[tuple[str, str], Mapping[str, Any]],
    periods: Sequence[str],
    *,
    tolerance_pct: float = 0.015,
    template: TemplateKind = "corporate",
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

        # 3. Bank CET1 capital tie-out: CET1 Capital / RWA ≈ CET1 Ratio (within 30 bps)
        cet1_cap = _val("cet1_capital", p)
        rwa = _val("rwa", p)
        cet1_rat = _val("cet1_ratio", p)
        if (
            cet1_cap is not None
            and rwa is not None
            and cet1_rat is not None
            and rwa > 0
            and cet1_cap > 0
        ):
            rat_dec = cet1_rat / 100.0 if cet1_rat > 1.0 else cet1_rat
            implied = cet1_cap / rwa
            diff_bps = abs(implied - rat_dec) * 10_000.0
            checks.append(
                {
                    "check_id": "bank_cet1_ratio_tieout",
                    "period": p,
                    "status": "pass" if diff_bps <= 30.0 else "warn",
                    "expected": round(rat_dec * 100.0, 2),
                    "actual": round(implied * 100.0, 2),
                    "diff_pct": round(diff_bps / 100.0, 3),
                    "message": (
                        f"{p}: CET1 Capital / RWA ({implied * 100:.2f}%) matches CET1 Ratio ({rat_dec * 100:.2f}%)"
                        if diff_bps <= 30.0
                        else f"{p}: CET1 Capital / RWA ({implied * 100:.2f}%) differs from CET1 Ratio ({rat_dec * 100:.2f}%) by {diff_bps:.0f} bps"
                    ),
                }
            )

        # 4. Bank Tier 1 capital tie-out: Tier 1 Capital / RWA ≈ Tier 1 Ratio (within 30 bps)
        t1_cap = _val("tier1_capital", p)
        t1_rat = _val("tier1_ratio", p)
        if t1_cap is not None and rwa is not None and t1_rat is not None and rwa > 0 and t1_cap > 0:
            t1_dec = t1_rat / 100.0 if t1_rat > 1.0 else t1_rat
            t1_implied = t1_cap / rwa
            t1_diff_bps = abs(t1_implied - t1_dec) * 10_000.0
            checks.append(
                {
                    "check_id": "bank_tier1_ratio_tieout",
                    "period": p,
                    "status": "pass" if t1_diff_bps <= 30.0 else "warn",
                    "expected": round(t1_dec * 100.0, 2),
                    "actual": round(t1_implied * 100.0, 2),
                    "diff_pct": round(t1_diff_bps / 100.0, 3),
                    "message": (
                        f"{p}: Tier 1 Capital / RWA ({t1_implied * 100:.2f}%) matches Tier 1 Ratio ({t1_dec * 100:.2f}%)"
                        if t1_diff_bps <= 30.0
                        else f"{p}: Tier 1 Capital / RWA ({t1_implied * 100:.2f}%) differs from Tier 1 Ratio ({t1_dec * 100:.2f}%) by {t1_diff_bps:.0f} bps"
                    ),
                }
            )

        # 5. Bank NPL ratio tie-out: Gross NPLs / Customer Loans vs reported NPL / EBA NPE Ratio.
        # EBA NPE ratios divide by total gross exposure (loans + securities + central bank cash, ~1.5-2.5x loans),
        # so implied Gross NPL / Customer Loans is legitimately >= reported NPL ratio (up to ~3x).
        # Warn when implied is >100 bps BELOW reported (impossible; scale/unit error) or >3x reported.
        npl_gross = _val("npl_gross", p)
        loans = _val("loans_and_advances", p)
        npl_rat = _val("npl_ratio", p)
        if (
            npl_gross is not None
            and loans is not None
            and npl_rat is not None
            and loans > 0
            and npl_gross > 0
        ):
            npl_dec = npl_rat / 100.0 if npl_rat > 1.0 else npl_rat
            npl_implied = npl_gross / loans
            npl_diff_bps = abs(npl_implied - npl_dec) * 10_000.0
            npl_ok = (npl_dec - 0.01) <= npl_implied <= max(npl_dec + 0.01, npl_dec * 3.0)
            checks.append(
                {
                    "check_id": "bank_npl_ratio_tieout",
                    "period": p,
                    "status": "pass" if npl_ok else "warn",
                    "expected": round(npl_dec * 100.0, 2),
                    "actual": round(npl_implied * 100.0, 2),
                    "diff_pct": round(npl_diff_bps / 100.0, 3),
                    "message": (
                        f"{p}: Gross NPLs / Loans ({npl_implied * 100:.2f}%) consistent with NPL Ratio ({npl_dec * 100:.2f}%)"
                        if npl_ok
                        else f"{p}: Gross NPLs / Loans ({npl_implied * 100:.2f}%) inconsistent with NPL Ratio ({npl_dec * 100:.2f}%) by {npl_diff_bps:.0f} bps"
                    ),
                }
            )

        # 6. Bank NPL coverage sanity: decimal ratio should be in [5%, 350%] (catches 100x scale errors)
        npl_cov = _val("npl_coverage_ratio", p)
        if npl_cov is not None:
            cov_ok = 0.05 <= npl_cov <= 3.50
            checks.append(
                {
                    "check_id": "bank_npl_coverage_sanity",
                    "period": p,
                    "status": "pass" if cov_ok else "warn",
                    "expected": 100.0,
                    "actual": round(npl_cov * 100.0, 2),
                    "diff_pct": 0.0 if cov_ok else round(abs(npl_cov - 1.0) * 100.0, 2),
                    "message": (
                        f"{p}: NPL Coverage ({npl_cov * 100:.1f}%) within plausible range"
                        if cov_ok
                        else f"{p}: NPL Coverage ({npl_cov * 100:.2f}%) outside plausible 5%–350% range"
                    ),
                }
            )

        # 7. Bank P&L sanity checks (C/I plausible bounds & OpInc - |OpEx| ≈ PPP)
        if template == "bank":
            opinc = _val("operating_income", p)
            if opinc is None:
                opinc = _val("revenue", p)
            opex = _val("operating_expenses", p)
            if opinc is not None and opex is not None and opinc > 0:
                ci_pct = abs(opex) / opinc * 100.0
                ci_ok = 15.0 <= ci_pct <= 95.0
                checks.append(
                    {
                        "check_id": "bank_cost_to_income_sanity",
                        "period": p,
                        "status": "pass" if ci_ok else "warn",
                        "expected": 50.0,
                        "actual": round(ci_pct, 1),
                        "diff_pct": 0.0 if ci_ok else round(abs(ci_pct - 50.0), 1),
                        "message": (
                            f"{p}: Cost / Income ({ci_pct:.1f}%) within plausible 15%–95% range"
                            if ci_ok
                            else f"{p}: Cost / Income ({ci_pct:.1f}%) outside plausible 15%–95% range (check OpEx/OpInc mapping)"
                        ),
                    }
                )
                ppp = _val("pre_provision_profit", p)
                if ppp is not None:
                    expected_ppp = opinc - abs(opex)
                    diff_pct = abs(ppp - expected_ppp) / abs(opinc)
                    ppp_ok = diff_pct <= 0.02
                    checks.append(
                        {
                            "check_id": "bank_ppp_tieout",
                            "period": p,
                            "status": "pass" if ppp_ok else "warn",
                            "expected": round(expected_ppp, 2),
                            "actual": round(ppp, 2),
                            "diff_pct": round(diff_pct * 100.0, 3),
                            "message": (
                                f"{p}: Pre-Provision Profit ties to OpInc - |OpEx|"
                                if ppp_ok
                                else f"{p}: Pre-Provision Profit differs from OpInc - |OpEx| by {diff_pct * 100:.2f}%"
                            ),
                        }
                    )

    # 8. Bank Net Income period freshness (NI should not lag OpInc)
    if template == "bank":
        opinc_periods = [
            p
            for p in periods
            if p != "LTM"
            and (_val("operating_income", p) is not None or _val("revenue", p) is not None)
        ]
        ni_periods = [p for p in periods if p != "LTM" and _val("net_income", p) is not None]
        if opinc_periods and ni_periods:
            latest_opinc = max(opinc_periods, key=_period_sort_key)
            latest_ni = max(ni_periods, key=_period_sort_key)
            fresh_ok = _period_sort_key(latest_ni) >= _period_sort_key(latest_opinc)
            checks.append(
                {
                    "check_id": "bank_ni_period_freshness",
                    "period": latest_opinc,
                    "status": "pass" if fresh_ok else "warn",
                    "expected": latest_opinc,
                    "actual": latest_ni,
                    "diff_pct": 0.0 if fresh_ok else 100.0,
                    "message": (
                        f"Net Income ({latest_ni}) is aligned with Operating Income ({latest_opinc})"
                        if fresh_ok
                        else f"Net Income latest period ({latest_ni}) lags Operating Income ({latest_opinc})"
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


def _prefer_observation(obs: dict[str, Any], prev: dict[str, Any] | None, period: str) -> bool:
    if prev is None:
        return True
    if obs.get("metric_key") == "cet1_ratio":
        return _capital_same_date_rank(obs, period) > _capital_same_date_rank(prev, period)
    return (obs.get("basis") != "derived", _observation_rank(obs)) > (
        prev.get("basis") != "derived",
        _observation_rank(prev),
    )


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
    bank_bs_bridge: Mapping[str, Mapping[str, Any]] | None = None,
    ordinary_income: Mapping[str, Any] | None = None,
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
        # Enforce exact standalone flow durations so cumulative YTD rows (6M/9M/12M) never leak into
        # quarterly or half-year display columns (even when a misconfigured fy_end_month shifts labels).
        if stmt in ("pnl", "cf"):
            if fp in ("Q1", "Q2", "Q3", "Q4") and dur != "3M":
                continue
            if fp in ("H1", "H2") and dur != "6M":
                continue
            if fp == "FY" and dur != "12M":
                continue
        slot = (stmt, mkey, fy, fp)
        prev = collapsed.get(slot)
        if _prefer_observation(obs, prev, fp):
            collapsed[slot] = obs

    # Canonicalize H1 vs Q2 when both exist in the same fiscal year: Q2 represents the same
    # June 30 balance-sheet date as H1, so suppress redundant H1 display columns while merging
    # any H1-only point-in-time (bs / non-flow capital) observations onto Q2. True semi-annual
    # reporters (no Q2 in that year) keep H1 untouched, and `winners` still retains H1 6M flows
    # for LTM computation.
    # Operating measures at a date are extras: they follow the periods of the statements. Those
    # covering a span, such as bookings, keep their own period.
    def _follows(slot: tuple[str, str, int, str]) -> bool:
        return slot[0] == "kpi" and str(collapsed[slot].get("duration") or "") == "instant"

    # Only statement lines decide whether a year is reported in quarters or in halves.
    q2_years = {fy for (stmt, _mkey, fy, fp) in collapsed if fp == "Q2" and stmt != "kpi"}
    h1_years = {fy for (stmt, _mkey, fy, fp) in collapsed if fp == "H1" and stmt != "kpi"}
    for slot in [s for s in collapsed if s[3] == "Q2" and _follows(s)]:
        if slot[2] in h1_years - q2_years:
            collapsed.setdefault((*slot[:3], "H1"), collapsed[slot])
            del collapsed[slot]
    if q2_years:
        h1_slots = [slot for slot in collapsed if slot[3] == "H1" and slot[2] in q2_years]
        for slot in h1_slots:
            stmt, mkey, fy, _fp = slot
            follows = _follows(slot)
            h1_obs = collapsed.pop(slot)
            spec = BANK_SPEC_BY_KEY.get(mkey) or CORPORATE_SPEC_BY_KEY.get(mkey)
            is_point_in_time = (stmt == "bs" or follows) or (
                stmt == "capital" and (spec is None or not spec.is_flow)
            )
            if is_point_in_time:
                existing_q2 = collapsed.get((stmt, mkey, fy, "Q2"))
                if existing_q2 is None:
                    collapsed[(stmt, mkey, fy, "Q2")] = h1_obs
                elif (
                    stmt == "capital"
                    and _same_actual_end(
                        _normalize_period_end(existing_q2.get("period_end"), fy, "Q2"),
                        _normalize_period_end(h1_obs.get("period_end"), fy, "H1"),
                    )
                    and _VERIFICATION_RANK.get(
                        _normalize_verification_status(h1_obs.get("verification_status")), 2
                    )
                    < _VERIFICATION_RANK.get(
                        _normalize_verification_status(existing_q2.get("verification_status")), 2
                    )
                ):
                    collapsed[(stmt, mkey, fy, "Q2")] = h1_obs

    # Collect available periods + metadata
    period_meta: dict[str, dict[str, str]] = {}
    annual_keys: set[str] = set()
    interim_keys: set[str] = set()
    has_statements = any(not _follows(slot) for slot in collapsed)
    for (stmt, _mkey, fy, fp), obs in collapsed.items():
        if has_statements and _follows((stmt, _mkey, fy, fp)):
            continue
        if resolved_template == "bank" and stmt == "cf" and not include_bank_cf:
            continue
        pkey = format_period_key(fy, fp)
        is_annual = fp == "FY"
        if is_annual:
            annual_keys.add(pkey)
        else:
            interim_keys.add(pkey)
        pe = sanitize_filed_date(str(obs.get("period_end") or ""))
        if is_annual and pe == f"{fy + 1}-01-01":
            pe = f"{fy}-12-31"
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

    # When rendering a quarterly series that already has interim periods for a fiscal year,
    # backfill Q4 point-in-time balance sheet / capital instants from FY-end observations
    # if no explicit Q4 instant exists (e.g. EU bank databooks whose Dec column parses as FY).
    if periodicity == "quarterly" and interim_keys:
        interim_years = {_period_sort_key(p)[0] for p in interim_keys}
        q4_backfills: list[tuple[tuple[str, str, int, str], dict[str, Any]]] = []
        for (stmt, mkey, fy, fp), obs in collapsed.items():
            if (
                fp == "FY"
                and fy in interim_years
                and stmt in ("bs", "capital", "kpi")
                and str(obs.get("duration") or "") == "instant"
                and (stmt, mkey, fy, "Q4") not in collapsed
            ):
                q4_backfills.append(((stmt, mkey, fy, "Q4"), obs))
        for slot, obs in q4_backfills:
            collapsed[slot] = obs
            _stmt, _mkey, fy, _fp = slot
            q4_key = format_period_key(fy, "Q4")
            interim_keys.add(q4_key)
            pe = sanitize_filed_date(str(obs.get("period_end") or ""))
            prev_meta = period_meta.get(q4_key)
            if prev_meta is None or (pe and pe > prev_meta.get("period_end", "")):
                period_meta[q4_key] = {
                    "label": q4_key,
                    "fiscal_year": str(fy),
                    "fiscal_period": "Q4",
                    "period_end": pe,
                    "kind": "quarterly",
                }

    if periodicity == "annual":
        selected_periods = sorted(annual_keys, key=_period_sort_key, reverse=True)[:max_periods]
    elif periodicity == "quarterly":
        selected_periods = sorted(interim_keys, key=_period_sort_key, reverse=True)[:max_periods]
    else:
        # Combined: chronological FY2023, FY2024, FY2025 + 2026Q1, 2026Q2, 2026Q3 (or H1)
        latest_annual = sorted(annual_keys, key=_period_sort_key)[-max_annual_periods:]
        latest_fy_year = max((_period_sort_key(p)[0] for p in latest_annual), default=0)
        # Prefer interims newer than the latest annual FY; only fall back to historical interims
        # when no annual FY exists yet (e.g. newly listed issuers).
        newer_interims = sorted(
            [p for p in interim_keys if _period_sort_key(p)[0] > latest_fy_year],
            key=_period_sort_key,
        )[:max_interim_periods]
        if not newer_interims and not latest_annual:
            newer_interims = sorted(interim_keys, key=_period_sort_key)[-max_interim_periods:]
        selected_periods = [*latest_annual, *newer_interims]

    selected_set = set(selected_periods)
    template_specs = BANK_METRICS if resolved_template == "bank" else CORPORATE_METRICS

    # Detect issuer's dominant reporting currency so blank-currency monetary cells
    # (e.g. capital sheets that omit 'EUR' in their header) still render with a symbol.
    ccy_counts: dict[str, int] = {}
    for _slot, obs in collapsed.items():
        obs_ccy = str(obs.get("currency") or "").strip()
        if obs_ccy and obs_ccy not in ("ratio", "shares", "%"):
            ccy_counts[obs_ccy] = ccy_counts.get(obs_ccy, 0) + 1
    dominant_ccy = max(ccy_counts.items(), key=lambda kv: kv[1])[0] if ccy_counts else ""
    spec_by_key = BANK_SPEC_BY_KEY if resolved_template == "bank" else CORPORATE_SPEC_BY_KEY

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
        raw_unit = str(obs.get("currency") or "").strip()
        if not raw_unit and dominant_ccy:
            mspec = spec_by_key.get(mkey)
            if mspec is None or (
                not mspec.is_ratio and mkey not in ("shares_basic", "shares_diluted")
            ):
                raw_unit = dominant_ccy
        by_metric.setdefault((stmt, mkey), {})[pkey] = {
            "val": float(obs["value"]),
            "unit": raw_unit,
            "end": str(obs.get("period_end") or ""),
            "filed": str(obs.get("filed_date") or ""),
            "document_id": str(obs.get("document_id") or "") or None,
            "locator": str(obs.get("locator") or ""),
            "concept": str(obs.get("concept") or ""),
            "tier": int(obs.get("tier") or 1),
            "source_method": str(obs.get("source_method") or ""),
            "basis": str(obs.get("basis") or "reported"),
            "verification_status": str(obs.get("verification_status") or "verified"),
            **({"release_match": obs["release_match"]} if obs.get("release_match") else {}),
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

    checks = evaluate_statement_checks(cell_index, selected_periods, template=resolved_template)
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
    # A handful of printed lines is no full balance sheet: what they leave out, such as leases or
    # minority interests, would count as zero in debt and valuation.
    # So the ratios are those of an issuer without them, from the choice of sources onwards.
    complete = [o for o in observations if o.get("source_method") != _STANDALONE_METHOD]
    analytics = (
        build_ratios_and_valuation_inputs(
            winners,
            collapsed,
            selected_periods=selected_periods,
            period_meta=period_meta,
            template=resolved_template,
            periodicity=periodicity,
            bank_bs_bridge=bank_bs_bridge,
            ordinary_income=ordinary_income,
        )
        if len(complete) == len(observations)
        else build_financial_statements(
            complete,
            periodicity=periodicity,
            template=resolved_template,
            include_kpis=include_kpis,
            include_bank_cf=include_bank_cf,
            max_annual_periods=max_annual_periods,
            max_interim_periods=max_interim_periods,
            max_periods=max_periods,
            bank_bs_bridge=bank_bs_bridge,
            ordinary_income=ordinary_income,
        )
    )
    inputs = analytics["valuation_inputs"] or {}
    if inputs.get("equity_warning"):
        checks.append(
            {
                "check_id": "bank_equity_deductions",
                "period": inputs["bs_period"],
                "status": "warn",
                "message": inputs["equity_warning"],
            }
        )
    if inputs.get("intangibles_carried_from"):
        checks.append(
            {
                "check_id": "bank_intangibles_carried_forward",
                "period": inputs["bs_period"],
                "status": "warn",
                "message": f"Tangible book value uses intangibles from {inputs['intangibles_carried_from']}.",
            }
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
        if _prefer_observation(obs, prev, fp):
            out[slot] = obs
    return out


def compute_ltm_snapshot(
    winners: Mapping[tuple[str, str, int, str, str, str], dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, str] | None]:
    """Compute LTM (`FY(Y) + YTD(Y+1) - YTD(Y)`) flow values and latest instant BS snapshot.

    Returns `(metrics_by_key, ltm_meta)` or `({}, None)` when no post-FY interim exists.
    """
    by_slot = _select_best_by_slot(
        {k: o for k, o in winners.items() if o.get("source_method") != _STANDALONE_METHOD}
    )

    # Latest FY year with 12M anchor metric (corporate or bank)
    anchor_keys = ("revenue", "operating_income", "net_interest_income", "net_income")
    fy_years = sorted(
        {
            fy
            for (stmt, mkey, fy, fp, dur) in by_slot
            if stmt == "pnl" and mkey in anchor_keys and fp == "FY" and dur == "12M"
        }
    )
    if not fy_years:
        return {}, None
    base_fy = fy_years[-1]
    next_fy = base_fy + 1

    # Synthesize missing YTD (6M for Q2, 9M for Q3) from standalone 3M quarters in same currency
    # for both base_fy and next_fy. Never overwrite a reported YTD observation.
    flow_metric_keys = {
        (stmt, mkey) for (stmt, mkey, _fy, _fp, _dur) in by_slot if stmt in ("pnl", "cf")
    }
    for stmt, mkey in flow_metric_keys:
        spec = CORPORATE_SPEC_BY_KEY.get(mkey) or BANK_SPEC_BY_KEY.get(mkey)
        if spec and (spec.is_per_share or spec.is_ratio):
            continue
        for target_fy in (base_fy, next_fy):
            q1 = by_slot.get((stmt, mkey, target_fy, "Q1", "3M"))
            q2 = by_slot.get((stmt, mkey, target_fy, "Q2", "3M"))
            q3 = by_slot.get((stmt, mkey, target_fy, "Q3", "3M"))
            if (
                (stmt, mkey, target_fy, "Q2", "6M") not in by_slot
                and q1 is not None
                and q2 is not None
            ):
                c1 = str(q1.get("currency") or "")
                if c1 == str(q2.get("currency") or ""):
                    by_slot[(stmt, mkey, target_fy, "Q2", "6M")] = {
                        **q2,
                        "value": round(float(q1["value"]) + float(q2["value"]), 6),
                        "duration": "6M",
                        "basis": "derived",
                    }
            if (
                (stmt, mkey, target_fy, "Q3", "9M") not in by_slot
                and q1 is not None
                and q2 is not None
                and q3 is not None
            ):
                c1 = str(q1.get("currency") or "")
                if c1 == str(q2.get("currency") or "") and c1 == str(q3.get("currency") or ""):
                    by_slot[(stmt, mkey, target_fy, "Q3", "9M")] = {
                        **q3,
                        "value": round(
                            float(q1["value"]) + float(q2["value"]) + float(q3["value"]), 6
                        ),
                        "duration": "9M",
                        "basis": "derived",
                    }

    # Find the newest YTD interim in next_fy that also has a matching prior-year YTD in base_fy
    interim_candidates = (("Q3", "9M"), ("Q2", "6M"), ("H1", "6M"), ("Q1", "3M"))
    chosen_fp: str | None = None
    chosen_dur: str | None = None
    chosen_end = ""
    for fp, dur in interim_candidates:
        for anchor_key in anchor_keys:
            fy_anchor = by_slot.get(("pnl", anchor_key, base_fy, "FY", "12M"))
            cur_anchor = by_slot.get(("pnl", anchor_key, next_fy, fp, dur))
            prev_anchor = by_slot.get(("pnl", anchor_key, base_fy, fp, dur))
            if fy_anchor is not None and cur_anchor is not None and prev_anchor is not None:
                ccy = str(cur_anchor.get("currency") or "")
                if ccy == str(fy_anchor.get("currency") or "") and ccy == str(
                    prev_anchor.get("currency") or ""
                ):
                    chosen_fp = fp
                    chosen_dur = dur
                    chosen_end = sanitize_filed_date(str(cur_anchor.get("period_end") or ""))
                    break
        if chosen_fp is not None:
            break

    if chosen_fp is None or chosen_dur is None:
        return {}, None

    ltm_metrics: dict[str, dict[str, Any]] = {}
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

    # For point-in-time Capital & Asset Quality metrics (is_flow=False, e.g. CET1 Capital,
    # NPL/NPE ratio, NPL coverage, Stage 2 loans, ECL allowances), carry the exact as_of_period
    # snapshot into LTM (with Q2<->H1 equivalence). Never copy flow ratios like cost_of_risk
    # or RoTE from an interim period into LTM.
    cap_keys = {mkey for (stmt, mkey, _fy, _fp, _dur) in by_slot if stmt == "capital"}
    as_of_fps = (
        (chosen_fp, "H1")
        if chosen_fp == "Q2"
        else ((chosen_fp, "Q2") if chosen_fp == "H1" else (chosen_fp,))
    )
    for mkey in cap_keys:
        spec = BANK_SPEC_BY_KEY.get(mkey) or CORPORATE_SPEC_BY_KEY.get(mkey)
        if spec is not None and spec.is_flow:
            continue
        cap_cands: list[tuple[str, dict[str, Any]]] = []
        for cand_fp in as_of_fps:
            for cand_dur in ("instant", chosen_dur, "3M", "6M", "9M", "12M"):
                found = by_slot.get(("capital", mkey, next_fy, cand_fp, cand_dur))
                if found is not None:
                    cap_cands.append((cand_fp, found))
        cand = None
        if cap_cands:
            preferred_ltm_p = format_period_key(next_fy, chosen_fp)
            cand = max(
                cap_cands,
                key=lambda item: (
                    1
                    if (
                        chosen_end
                        and _same_actual_end(
                            _normalize_period_end(item[1].get("period_end"), next_fy, item[0]),
                            chosen_end,
                        )
                    )
                    else 0,
                    _capital_same_date_rank(
                        item[1],
                        format_period_key(next_fy, item[0]),
                        preferred_period=preferred_ltm_p,
                    ),
                ),
            )[1]
        if cand is not None:
            ltm_metrics[mkey] = {
                "val": float(cand["value"]),
                "unit": str(cand.get("currency") or ""),
                "end": _normalize_period_end(
                    cand.get("period_end"),
                    int(cand.get("fiscal_year") or next_fy),
                    str(cand.get("fiscal_period") or chosen_fp),
                ),
                "basis": _normalize_reporting_basis(cand.get("basis")),
                "verification_status": _normalize_verification_status(
                    cand.get("verification_status")
                ),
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


def restore_annual_equity_breakdown(
    annual: dict[str, dict[str, Any]], filed: Mapping[str, dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Prefer a full annual bridge when a wider workbook omits a known deduction."""
    result = dict(annual)
    for period, row in annual.items():
        report = filed.get(period)
        if not report or row.get("ordinary_equity_independent"):
            continue
        if not row.get("period_end") or row["period_end"] != report.get("period_end"):
            continue
        if row.get("currency") != report.get("currency"):
            continue
        deductions = ("nci", "at1_equity")
        if any(row.get(k) is None and report.get(k) for k in deductions) and all(
            row.get(k) is None or report.get(k) is not None for k in deductions
        ):
            result[period] = report
    return result


def _qualify_equity_bridges(
    bridges: Mapping[str, Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    """Track disclosed deductions across both annual and interim balance sheets."""
    qualified = dict(bridges)
    outstanding: set[str] = set()
    for period in sorted(bridges, key=_period_sort_key):
        if period == "LTM":
            continue
        row = bridges[period]
        missing = []
        for field, label in (("at1_equity", "AT1"), ("nci", "NCI")):
            amount = row.get(field)
            if amount is not None:
                if amount:
                    outstanding.add(field)
                else:
                    outstanding.discard(field)
            elif field in outstanding and not row.get("ordinary_equity_independent"):
                missing.append(label)
        if missing:
            # Keep the period for other metrics and for aliases (H1/Q2, FY/Q4 and LTM).
            qualified[period] = {
                **row,
                "book_value": None,
                "tangible_book_value": None,
                "missing_deductions": missing,
            }
    return qualified


def build_ratios_and_valuation_inputs(
    winners: Mapping[tuple[str, str, int, str, str, str], dict[str, Any]],
    collapsed: Mapping[tuple[str, str, int, str], dict[str, Any]],
    *,
    selected_periods: Sequence[str],
    period_meta: Mapping[str, Mapping[str, str]],
    template: TemplateKind,
    periodicity: PeriodicityKind = "combined",
    bank_bs_bridge: Mapping[str, Mapping[str, Any]] | None = None,
    ordinary_income: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build multi-period analytical ratios, LTM column, and corporate EV/Net Debt/EBITDA inputs.

    Strictly suppresses EBITDA, Total Debt, Net Debt, and EV inputs when `template == "bank"`.
    """
    ltm_metrics, ltm_meta = compute_ltm_snapshot(winners)

    if (
        template == "bank"
        and ordinary_income
        and (not ltm_meta or ordinary_income["period_end"] > ltm_meta["period_end"])
    ):
        # Only the newer income bridge belongs to this LTM date. Do not move
        # older aggregate flows into its column.
        ltm_metrics = {}
        end = ordinary_income["period_end"]
        quarter = int(end[5:7]) // 3
        ltm_meta = {
            "label": "LTM",
            "as_of_period": f"{end[:4]}-Q{quarter}",
            "period_end": end,
            "base_fy": f"FY{int(end[:4]) - 1}",
            "ytd_duration": f"{quarter * 3}M",
        }

    # Order periods for ratios: place LTM at the newest end matching selected_periods direction
    ratios_periods = list(selected_periods)
    if ltm_meta and ratios_periods:
        if len(ratios_periods) >= 2 and _period_sort_key(ratios_periods[0]) > _period_sort_key(
            ratios_periods[-1]
        ):
            ratios_periods = ["LTM", *ratios_periods]
        else:
            ratios_periods = [*ratios_periods, "LTM"]

    bridge_map = dict(bank_bs_bridge or {}) if template == "bank" else {}
    if template == "bank" and bridge_map:
        if not ratios_periods:
            cand_bps = [
                bp
                for bp in sorted(bridge_map.keys(), key=_period_sort_key, reverse=True)
                if (periodicity != "annual" or bp.startswith("FY"))
                and (periodicity != "quarterly" or not bp.startswith("FY"))
            ]
            ratios_periods = cand_bps or sorted(
                bridge_map.keys(), key=_period_sort_key, reverse=True
            )
        else:
            existing_fy_years = {p[2:] for p in ratios_periods if p.startswith("FY")}
            existing_q2_years = {p[:-3] for p in ratios_periods if p.endswith("-Q2")}
            for bp in sorted(bridge_map.keys(), key=_period_sort_key, reverse=True):
                if periodicity in ("annual", "combined") and not bp.startswith("FY"):
                    continue
                if periodicity == "quarterly" and bp.startswith("FY"):
                    continue
                if bp.endswith("-Q4") and bp[:-3] in existing_fy_years:
                    continue
                if bp.endswith("-H1") and bp[:-3] in existing_q2_years:
                    continue
                if bp not in ratios_periods and len(ratios_periods) < 8:
                    ratios_periods.append(bp)
            ratios_periods = sorted(
                set(ratios_periods),
                key=lambda p: (9999, 9) if p == "LTM" else _period_sort_key(p),
                reverse=True,
            )

    # Index collapsed metrics by (metric_key, period_key) across all ratios_periods + selected_periods
    by_mp: dict[tuple[str, str], dict[str, Any]] = {}
    bs_methods_by_period: dict[str, set[str]] = {}
    all_periods_set = set(selected_periods) | set(ratios_periods)
    for (stmt, mkey, fy, fp), obs in collapsed.items():
        pkey = format_period_key(fy, fp)
        if stmt == "bs":
            sm = str(obs.get("source_method") or "")
            if sm:
                bs_methods_by_period.setdefault(pkey, set()).add(sm)
        if pkey not in all_periods_set:
            continue
        by_mp[(mkey, pkey)] = {
            "val": float(obs["value"]),
            "unit": str(obs.get("currency") or ""),
            "end": _normalize_period_end(obs.get("period_end"), fy, fp),
            "basis": _normalize_reporting_basis(obs.get("basis")),
            "source_method": str(obs.get("source_method") or ""),
            "verification_status": _normalize_verification_status(obs.get("verification_status")),
        }

    _tree_source_methods = frozenset({"pdf_tree", "html_tree"})

    def _bs_is_tree_only(p: str) -> bool:
        methods = bs_methods_by_period.get(p)
        if not methods and p == "LTM":
            cash_c = by_mp.get(("cash", "LTM"))
            if cash_c and cash_c.get("formula"):
                methods = bs_methods_by_period.get(str(cash_c["formula"]))
        return bool(methods) and methods is not None and methods.issubset(_tree_source_methods)

    if ltm_metrics:
        for mkey, cell in ltm_metrics.items():
            by_mp[(mkey, "LTM")] = cell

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
        fmt: Literal["currency", "pct", "multiple", "bps", "pp"],
        formula: str,
        values: dict[str, dict[str, Any]],
    ) -> None:
        if not values:
            return
        unit = (
            "%"
            if fmt == "pct"
            else (
                "x"
                if fmt == "multiple"
                else ("bps" if fmt == "bps" else ("pp" if fmt == "pp" else ""))
            )
        )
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
        # Bank-only analytics: Equity -> BV -> TBV [-> CET1] bridge, average-balance returns,
        # operating leverage (Jaws, C/I, PPP margin), capital/funding, asset quality (bps), and APMs.
        # Strictly no EBITDA, Total Debt, Net Debt, or EV.

        # Carry forward prior FY intangibles onto interim periods whose
        # abbreviated databook BS omits those lines (e.g. Intesa 3Q26), avoiding inflated TBV.
        norm_bridge = _qualify_equity_bridges(bridge_map)
        fy_bridges = sorted(
            (
                (k, v)
                for k, v in norm_bridge.items()
                if k.startswith("FY") and not v.get("missing_deductions")
            ),
            key=lambda kv: _period_sort_key(kv[0]),
        )
        for pk, raw_b in list(norm_bridge.items()):
            if pk == "LTM" or pk.startswith("FY"):
                continue
            pk_sort = _period_sort_key(pk)
            prior_fys = [v for k, v in fy_bridges if _period_sort_key(k) < pk_sort]
            if not prior_fys:
                continue
            pfy = prior_fys[-1]
            bv = raw_b.get("book_value")
            if not isinstance(bv, (int, float)) or bv <= 0:
                continue
            cur_intang = raw_b.get("intangibles")
            pfy_intang = pfy.get("intangibles")
            if (
                (cur_intang is None or cur_intang == 0)
                and isinstance(pfy_intang, (int, float))
                and not raw_b.get("equity_evidence")
                and "unresolved_fixed_assets" not in raw_b
                and pfy_intang > 0
                and pfy_intang < bv
            ):
                upd_b = dict(raw_b)
                upd_b["intangibles"] = round(float(pfy_intang), 2)
                upd_b["intangibles_carried_forward"] = True
                upd_b["intangibles_carried_from"] = pfy.get("period_end")
                upd_b["tangible_book_value"] = round(float(bv) - float(pfy_intang), 2)
                norm_bridge[pk] = upd_b
        bridge_map = norm_bridge

        def _bridge_for(p: str) -> Mapping[str, Any]:
            if p == "LTM":
                b = bridge_map.get("LTM") or {}
                if not b and ltm_meta:
                    as_of = str(ltm_meta.get("as_of_period") or "")
                    base_fy_k = str(ltm_meta.get("base_fy") or "")
                    b = (
                        bridge_map.get(as_of)
                        or (bridge_map.get(f"{as_of[:-3]}-Q2") if as_of.endswith("-H1") else None)
                        or (bridge_map.get(f"{as_of[:-3]}-H1") if as_of.endswith("-Q2") else None)
                        or (bridge_map.get(base_fy_k) if base_fy_k else None)
                        or {}
                    )
                if not b and bridge_map:
                    non_ltm = [k for k in bridge_map if k != "LTM"]
                    if non_ltm:
                        b = bridge_map[max(non_ltm, key=_period_sort_key)]
                return b
            b = bridge_map.get(p) or {}
            if not b:
                if p.endswith("-Q2"):
                    b = bridge_map.get(f"{p[:-3]}-H1") or {}
                elif p.endswith("-H1"):
                    b = bridge_map.get(f"{p[:-3]}-Q2") or {}
                elif p.startswith("FY"):
                    b = bridge_map.get(f"{p[2:]}-Q4") or {}
            return b

        def _prior_yoy(p: str) -> str | None:
            if p.startswith("FY") and p[2:].isdigit():
                return f"FY{int(p[2:]) - 1}"
            parsed = _parse_period_label(p)
            if parsed is not None and parsed[1] != "FY":
                return format_period_key(parsed[0] - 1, parsed[1])
            return None

        # Full stock maps across all available periods (including prior opening years) for average balances
        all_stock_periods: set[str] = set(ratios_periods) | set(bridge_map.keys())
        all_collapsed_by_mp: dict[tuple[str, str], float] = {}
        for (_stmt, mk, fy, fp), obs in collapsed.items():
            pk = format_period_key(fy, fp)
            all_stock_periods.add(pk)
            v = obs.get("value")
            if isinstance(v, (int, float)) and math.isfinite(v):
                all_collapsed_by_mp[(mk, pk)] = float(v)
        if ltm_metrics:
            for mk, cell in ltm_metrics.items():
                v = cell.get("val")
                if isinstance(v, (int, float)) and math.isfinite(v):
                    all_collapsed_by_mp[(mk, "LTM")] = float(v)

        def _any_val(mk: str, pk: str) -> float | None:
            v = _val(mk, pk)
            if v is not None:
                return v
            return all_collapsed_by_mp.get((mk, pk))

        ordinary: dict[str, Mapping[str, Any]] = {}
        for (stmt, mk, fy, fp), obs in collapsed.items():
            if stmt == "pnl" and mk == "net_income" and fp == "FY":
                annual_profit = annual_ordinary(obs, collapsed.get(("pnl", "at1_coupon", fy, fp)))
                if annual_profit:
                    ordinary[format_period_key(fy, fp)] = annual_profit
        if ordinary_income and ordinary_income["period_end"] == _end("LTM"):
            ordinary["LTM"] = ordinary_income
            if "LTM" not in ratios_periods:
                ratios_periods.insert(0, "LTM")
        assets_stock: dict[str, float] = {}
        rwa_stock: dict[str, float] = {}
        loans_stock: dict[str, float] = {}
        for pk in all_stock_periods:
            b = _bridge_for(pk)
            ta_v = _any_val("total_assets", pk)
            if ta_v is not None and ta_v > 0:
                assets_stock[pk] = ta_v
            rwa_v_p = _any_val("rwa", pk)
            if rwa_v_p is not None and rwa_v_p > 0:
                rwa_stock[pk] = rwa_v_p
            ln_v = b.get("total_customer_credit")
            if ln_v is None:
                ln_v = _any_val("loans_and_advances", pk)
            if isinstance(ln_v, (int, float)) and math.isfinite(ln_v) and ln_v > 0:
                loans_stock[pk] = float(ln_v)

        def _avg_stock(stock: Mapping[str, float], p: str) -> tuple[float | None, str]:
            closing = stock.get(p)
            if closing is None or closing <= 0:
                return None, "eop"
            opening: float | None = None
            if p == "LTM":
                as_of = str(ltm_meta.get("as_of_period") or "") if ltm_meta else ""
                prior_as_of = _prior_yoy(as_of) if as_of else None
                if prior_as_of and prior_as_of in stock:
                    opening = stock[prior_as_of]
                elif ltm_meta and str(ltm_meta.get("base_fy") or "") in stock:
                    base_fy_k = str(ltm_meta["base_fy"])
                    if base_fy_k != as_of:
                        opening = stock[base_fy_k]
            else:
                prior_p = _prior_yoy(p)
                if prior_p and prior_p in stock:
                    opening = stock[prior_p]
            if opening is not None and opening > 0:
                return (opening + closing) / 2.0, "avg"
            return closing, "eop"

        def _norm_pct(raw: float) -> float:
            return raw * 100.0 if 0 < abs(raw) <= 1.0 else raw

        capital_by_metric: dict[str, list[dict[str, Any]]] = {}
        for (stmt, mk, fy, fp, _dur, _basis), obs in winners.items():
            if stmt != "capital":
                continue
            if obs.get("source_method") == _STANDALONE_METHOD:
                continue
            val = obs.get("value")
            if not isinstance(val, (int, float)) or not math.isfinite(val):
                continue
            end_iso = _normalize_period_end(obs.get("period_end"), fy, fp)
            if not end_iso:
                continue
            capital_by_metric.setdefault(mk, []).append(
                {
                    "val": float(val),
                    "unit": str(obs.get("currency") or ""),
                    "period": format_period_key(fy, fp),
                    "end": end_iso,
                    "basis": _normalize_reporting_basis(obs.get("basis")),
                    "verification_status": _normalize_verification_status(
                        obs.get("verification_status")
                    ),
                    "obs": obs,
                }
            )

        def _best_capital_on_date(
            mkey: str,
            target_end: str,
            *,
            preferred_period: str | None = None,
            compatible_basis: str | None = None,
        ) -> dict[str, Any] | None:
            if not target_end:
                return None
            matches = [
                c
                for c in capital_by_metric.get(mkey, [])
                if _same_actual_end(c["end"], target_end)
                and (
                    compatible_basis is None
                    or _compatible_reporting_basis(c["basis"], compatible_basis)
                )
            ]
            if not matches:
                return None
            return max(
                matches,
                key=lambda c: _capital_same_date_rank(
                    c["obs"], c["period"], preferred_period=preferred_period
                ),
            )

        def _period_aliases(p: str) -> tuple[str, ...]:
            if p == "LTM":
                as_of = str((ltm_meta or {}).get("as_of_period") or "")
                return _period_aliases(as_of) if as_of else ()
            parsed = _parse_period_label(p)
            if parsed is None:
                return (p,)
            fy, fp = parsed
            if fp == "FY":
                return (p, format_period_key(fy, "Q4"))
            if fp == "Q4":
                return (p, format_period_key(fy, "FY"))
            if fp == "Q2":
                return (p, format_period_key(fy, "H1"))
            if fp == "H1":
                return (p, format_period_key(fy, "Q2"))
            return (p,)

        def _period_capital_best(
            mkey: str,
            p: str,
            *,
            anchor_end: str = "",
            require_end: str | None = None,
            compatible_basis: str | None = None,
        ) -> dict[str, Any] | None:
            aliases = _period_aliases(p)
            if not aliases:
                return None
            primary = aliases[0]
            matches: list[dict[str, Any]] = []
            for c in capital_by_metric.get(mkey, []):
                if c["period"] not in aliases:
                    continue
                if require_end is not None:
                    if not _same_actual_end(c["end"], require_end):
                        continue
                elif c["period"] != primary and anchor_end:
                    if not _same_actual_end(c["end"], anchor_end):
                        continue
                if compatible_basis is not None and not _compatible_reporting_basis(
                    c["basis"], compatible_basis
                ):
                    continue
                matches.append(c)
            if not matches:
                return None
            return max(
                matches,
                key=lambda c: (
                    1 if (anchor_end and _same_actual_end(c["end"], anchor_end)) else 0,
                    _capital_same_date_rank(c["obs"], c["period"], preferred_period=primary),
                ),
            )

        tot_eq_vals: dict[str, dict[str, Any]] = {}
        nci_vals: dict[str, dict[str, Any]] = {}
        at1_vals: dict[str, dict[str, Any]] = {}
        bv_vals: dict[str, dict[str, Any]] = {}
        intang_vals: dict[str, dict[str, Any]] = {}
        tbv_vals: dict[str, dict[str, Any]] = {}
        cet1_vals: dict[str, dict[str, Any]] = {}
        cet1_rat_vals: dict[str, dict[str, Any]] = {}
        mda_headroom_vals: dict[str, dict[str, Any]] = {}
        rwa_dens_vals: dict[str, dict[str, Any]] = {}
        lev_rat_vals: dict[str, dict[str, Any]] = {}
        ldr_vals: dict[str, dict[str, Any]] = {}
        lcr_vals: dict[str, dict[str, Any]] = {}
        nsfr_vals: dict[str, dict[str, Any]] = {}
        cir_comp_vals: dict[str, dict[str, Any]] = {}
        jaws_vals: dict[str, dict[str, Any]] = {}
        ppp_margin_vals: dict[str, dict[str, Any]] = {}
        nii_share_vals: dict[str, dict[str, Any]] = {}
        fee_share_vals: dict[str, dict[str, Any]] = {}
        roe_vals: dict[str, dict[str, Any]] = {}
        rotbv_vals: dict[str, dict[str, Any]] = {}
        roa_vals: dict[str, dict[str, Any]] = {}
        rorwa_vals: dict[str, dict[str, Any]] = {}
        npl_rat_vals: dict[str, dict[str, Any]] = {}
        npl_cov_vals: dict[str, dict[str, Any]] = {}
        cor_bps_vals: dict[str, dict[str, Any]] = {}
        prov_ppp_vals: dict[str, dict[str, Any]] = {}
        stage2_rat_vals: dict[str, dict[str, Any]] = {}
        ecl_loans_vals: dict[str, dict[str, Any]] = {}
        apm_cir_vals: dict[str, dict[str, Any]] = {}
        apm_rote_vals: dict[str, dict[str, Any]] = {}
        apm_nim_vals: dict[str, dict[str, Any]] = {}

        for p in ratios_periods:
            b = _bridge_for(p)
            b_ccy = str(
                b.get("currency") or _unit("stockholders_equity", p) or _unit("net_income", p) or ""
            )
            b_end = str(b.get("period_end") or _end(p))
            total = b.get("total_equity") if bridge_map else _val("stockholders_equity", p)
            if total is not None:
                tot_eq_vals[p] = {"val": float(total), "unit": b_ccy, "end": b_end}
            if b.get("nci") is not None:
                nci_vals[p] = {"val": float(b["nci"]), "unit": b_ccy, "end": b_end}
            if b.get("at1_equity") is not None:
                at1_vals[p] = {"val": float(b["at1_equity"]), "unit": b_ccy, "end": b_end}
            bv = b.get("book_value")
            if bv is not None:
                bv_vals[p] = {"val": float(bv), "unit": b_ccy, "end": b_end}
            if b.get("intangibles") is not None:
                intang_vals[p] = {"val": float(b["intangibles"]), "unit": b_ccy, "end": b_end}
            tbv = b.get("tangible_book_value")
            if (
                tbv is None
                and b.get("book_value") is not None
                and "unresolved_fixed_assets" not in b
                and not b.get("missing_deductions")
            ):
                tbv = _val("tangible_equity", p)
            if tbv is not None:
                tbv_vals[p] = {"val": float(tbv), "unit": b_ccy, "end": b_end}

            # Capital & Funding (strict actual-date matching across period aliases & LTM)
            p_parsed = _parse_period_label(p)
            p_anchor_end = _normalize_period_end(
                b_end,
                p_parsed[0] if p_parsed else None,
                p_parsed[1] if p_parsed else None,
            )
            cet1_cap_cand = _period_capital_best("cet1_capital", p, anchor_end=p_anchor_end)
            cet1_rat_cand = _period_capital_best("cet1_ratio", p, anchor_end=p_anchor_end)
            rwa_p = _val("rwa", p)

            if cet1_cap_cand is not None:
                cet1_vals[p] = {
                    "val": float(cet1_cap_cand["val"]),
                    "unit": cet1_cap_cand["unit"] or b_ccy,
                    "end": cet1_cap_cand["end"],
                    "verification_status": cet1_cap_cand["verification_status"],
                }
            elif cet1_rat_cand is not None:
                rwa_match = _period_capital_best(
                    "rwa",
                    p,
                    anchor_end=cet1_rat_cand["end"],
                    require_end=cet1_rat_cand["end"],
                    compatible_basis=cet1_rat_cand["basis"],
                )
                if rwa_match is not None and rwa_match["val"] > 0:
                    rat_v = cet1_rat_cand["val"]
                    derived_cet1 = round(
                        (rat_v / 100.0 if rat_v > 1.0 else rat_v) * rwa_match["val"], 2
                    )
                    cet1_vals[p] = {
                        "val": float(derived_cet1),
                        "unit": rwa_match["unit"] or b_ccy,
                        "end": cet1_rat_cand["end"],
                        "basis": "derived",
                        "verification_status": _worst_verification_status(
                            cet1_rat_cand["verification_status"],
                            rwa_match["verification_status"],
                        ),
                    }
            if cet1_rat_cand is not None:
                cet1_pct_p = round(_norm_pct(cet1_rat_cand["val"]), 2)
                cet1_rat_vals[p] = {
                    "val": cet1_pct_p,
                    "unit": "%",
                    "end": cet1_rat_cand["end"],
                    "verification_status": cet1_rat_cand["verification_status"],
                }
                mda_match = _period_capital_best(
                    "cet1_mda_requirement",
                    p,
                    anchor_end=cet1_rat_cand["end"],
                    require_end=cet1_rat_cand["end"],
                    compatible_basis=cet1_rat_cand["basis"],
                )
                headroom = cet1_rat_cand["obs"].get("mda_evidence")
                if headroom:
                    mda_headroom_vals[p] = {
                        "val": headroom["headroom_bps"],
                        "unit": "bps",
                        "end": cet1_rat_cand["end"],
                        "formula": "Issuer-reported CET1 headroom",
                        "verification_status": "unverified",
                    }
                elif mda_match is not None and not cet1_rat_cand["obs"].get("mda_conflict"):
                    mda_pct_p = round(_norm_pct(mda_match["val"]), 2)
                    mda_headroom_vals[p] = {
                        "val": round((cet1_pct_p - mda_pct_p) * 100.0),
                        "unit": "bps",
                        "end": cet1_rat_cand["end"],
                        "formula": f"CET1 ({cet1_pct_p:.2f}%) - MDA ({mda_pct_p:.2f}%)",
                        "verification_status": _worst_verification_status(
                            cet1_rat_cand["verification_status"],
                            mda_match["verification_status"],
                        ),
                    }
            ta_p = _val("total_assets", p)
            if rwa_p is not None and ta_p is not None and ta_p > 0:
                rwa_dens_vals[p] = {
                    "val": round(rwa_p / ta_p * 100.0, 1),
                    "unit": "%",
                    "end": b_end,
                }
            lev_p = _val("leverage_ratio", p)
            if lev_p is not None:
                lev_rat_vals[p] = {"val": round(_norm_pct(lev_p), 2), "unit": "%", "end": b_end}
            loans_p = loans_stock.get(p) or _val("loans_and_advances", p)
            deps_p = _val("customer_deposits", p)
            if loans_p is not None and deps_p is not None and deps_p > 0:
                ldr_vals[p] = {
                    "val": round(loans_p / deps_p * 100.0, 1),
                    "unit": "%",
                    "end": b_end,
                }
            lcr_p = _val("lcr", p)
            if lcr_p is not None:
                lcr_vals[p] = {
                    "val": round(lcr_p if abs(lcr_p) > 5.0 else lcr_p * 100.0, 1),
                    "unit": "%",
                    "end": b_end,
                }
            nsfr_p = _val("nsfr", p)
            if nsfr_p is not None:
                nsfr_vals[p] = {
                    "val": round(nsfr_p if abs(nsfr_p) > 5.0 else nsfr_p * 100.0, 1),
                    "unit": "%",
                    "end": b_end,
                }

            # Profitability & Operating Efficiency (flow-over-flow: never annualized)
            opinc_cell = _cell("operating_income", p)
            opinc_p = _val("operating_income", p)
            opex_p = _val("operating_expenses", p)
            pretax_p = _val("pretax_income", p)
            # Guard against EBIT / Operating Profit mislabelled as bank Operating Income (Revenue)
            opinc_concept = str((opinc_cell or {}).get("concept") or "").lower()
            is_bogus_ebit = any(
                tok in opinc_concept
                for tok in (
                    "profitlossfromoperatingactivities",
                    "operating_profit_loss",
                    ":operating result",
                    "groupe - en:operating income",
                )
            )
            if (
                not is_bogus_ebit
                and opinc_p is not None
                and opex_p is not None
                and pretax_p is not None
                and pretax_p > 0
                and 0 < opinc_p < abs(opex_p)
                and abs(opinc_p - pretax_p) <= 0.35 * abs(opex_p)
            ):
                is_bogus_ebit = True
            if is_bogus_ebit or opinc_p is None:
                rev_fallback = _val("revenue", p)
                opinc_p = rev_fallback if (rev_fallback is not None and rev_fallback > 0) else None
            ppp_p = _val("pre_provision_profit", p)
            if ppp_p is None and opinc_p is not None and opex_p is not None:
                ppp_p = opinc_p - abs(opex_p)
            elif (
                opinc_p is not None
                and opex_p is not None
                and ppp_p is not None
                and ppp_p < 0
                and (opinc_p - abs(opex_p)) > 0
            ):
                ppp_p = opinc_p - abs(opex_p)
            nii_p = _val("net_interest_income", p)
            fee_p = _val("net_fee_income", p)
            llp_p = _val("loan_loss_provisions", p)

            if opinc_p is not None and opinc_p > 0:
                if opex_p is not None:
                    cir_comp_vals[p] = {
                        "val": round(abs(opex_p) / opinc_p * 100.0, 1),
                        "unit": "%",
                        "end": b_end,
                        "formula": "|Operating Expenses| / Operating Income",
                    }
                    # Operating Jaws (YoY OpInc % - YoY |OpEx| %)
                    prior_p = _prior_yoy(p)
                    if prior_p is not None:
                        prev_opinc = _any_val("operating_income", prior_p)
                        prev_opex = _any_val("operating_expenses", prior_p)
                        prev_pretax = _any_val("pretax_income", prior_p)
                        if (
                            prev_opinc is not None
                            and prev_opex is not None
                            and prev_pretax is not None
                            and prev_pretax > 0
                            and 0 < prev_opinc < abs(prev_opex)
                            and abs(prev_opinc - prev_pretax) <= 0.35 * abs(prev_opex)
                        ):
                            prev_opinc = _any_val("revenue", prior_p)
                        if (
                            prev_opinc is not None
                            and prev_opinc > 0
                            and prev_opex is not None
                            and abs(prev_opex) > 0
                        ):
                            opinc_yoy = (opinc_p - prev_opinc) / prev_opinc * 100.0
                            opex_yoy = (abs(opex_p) - abs(prev_opex)) / abs(prev_opex) * 100.0
                            jaws_vals[p] = {
                                "val": round(opinc_yoy - opex_yoy, 1),
                                "unit": "pp",
                                "end": b_end,
                                "formula": f"OpInc YoY ({opinc_yoy:+.1f}%) - OpEx YoY ({opex_yoy:+.1f}%)",
                            }
                if ppp_p is not None:
                    ppp_margin_vals[p] = {
                        "val": round(ppp_p / opinc_p * 100.0, 1),
                        "unit": "%",
                        "end": b_end,
                    }
                if nii_p is not None:
                    nii_share_vals[p] = {
                        "val": round(nii_p / opinc_p * 100.0, 1),
                        "unit": "%",
                        "end": b_end,
                    }
                if fee_p is not None:
                    fee_share_vals[p] = {
                        "val": round(fee_p / opinc_p * 100.0, 1),
                        "unit": "%",
                        "end": b_end,
                    }

            if llp_p is not None and ppp_p is not None and ppp_p > 0:
                prov_ppp_vals[p] = {
                    "val": round(abs(llp_p) / ppp_p * 100.0, 1),
                    "unit": "%",
                    "end": b_end,
                    "formula": "|Loan Loss Provisions| / Pre-Provision Profit",
                }

            # Asset Quality ratios per period
            npl_r = _val("npl_ratio", p)
            if npl_r is not None:
                npl_rat_vals[p] = {
                    "val": round(_norm_pct(npl_r), 2),
                    "unit": "%",
                    "end": b_end,
                }
            else:
                npl_g = _val("npl_gross", p)
                if npl_g is not None and npl_g > 0 and loans_p is not None and loans_p > 0:
                    derived_npl_pct = npl_g / loans_p * 100.0
                    if 0.05 <= derived_npl_pct <= 40.0:
                        npl_rat_vals[p] = {
                            "val": round(derived_npl_pct, 2),
                            "unit": "%",
                            "end": b_end,
                            "formula": "Gross NPLs / Customer Loans",
                        }
            npl_c = _val("npl_coverage_ratio", p)
            if npl_c is not None:
                # Preserve >100% decimal coverage (e.g. 1.444 -> 144.4%); only treat >5.0 as already %
                npl_cov_vals[p] = {
                    "val": round(npl_c if abs(npl_c) > 5.0 else npl_c * 100.0, 1),
                    "unit": "%",
                    "end": b_end,
                }
            cor_v = _val("cost_of_risk", p)
            if cor_v is not None:
                cor_pct = cor_v * 100.0 if abs(cor_v) <= 1.0 else cor_v
                cor_bps_vals[p] = {
                    "val": round(cor_pct * 100.0),
                    "unit": "bps",
                    "end": b_end,
                    "formula": "Reported Cost of Risk (annualised)",
                }
            elif _is_annual_or_ltm(p) and llp_p is not None:
                avg_ln, ln_basis = _avg_stock(loans_stock, p)
                if avg_ln is not None and avg_ln > 0:
                    cor_bps_vals[p] = {
                        "val": round(abs(llp_p) / avg_ln * 10_000.0),
                        "unit": "bps",
                        "end": b_end,
                        "formula": f"|Loan Loss Provisions| / {'Avg' if ln_basis == 'avg' else 'EoP'} Loans",
                    }
            s2_p = _val("stage2_loans", p)
            if s2_p is not None and loans_p is not None and loans_p > 0:
                stage2_rat_vals[p] = {
                    "val": round(s2_p / loans_p * 100.0, 2),
                    "unit": "%",
                    "end": b_end,
                }
            ecl_p = _val("loan_loss_allowances", p)
            if ecl_p is not None and loans_p is not None and loans_p > 0:
                ecl_loans_vals[p] = {
                    "val": round(abs(ecl_p) / loans_p * 100.0, 2),
                    "unit": "%",
                    "end": b_end,
                }

            # Issuer-Reported APMs (kept separate from computed standardized ratios)
            rep_cir = _val("cost_to_income", p)
            if rep_cir is not None:
                apm_cir_vals[p] = {
                    "val": round(_norm_pct(rep_cir), 1),
                    "unit": "%",
                    "end": b_end,
                    "formula": "Issuer-reported APM",
                }
            rep_rote = _val("rote", p)
            if rep_rote is not None:
                apm_rote_vals[p] = {
                    "val": round(_norm_pct(rep_rote), 1),
                    "unit": "%",
                    "end": b_end,
                    "formula": "Issuer-reported APM",
                }
            rep_nim = _val("nim", p)
            if rep_nim is not None:
                apm_nim_vals[p] = {
                    "val": round(_norm_pct(rep_nim), 2),
                    "unit": "%",
                    "end": b_end,
                    "formula": "Issuer-reported APM",
                }

            if p in ordinary:
                for field, cells in (("book_value", roe_vals), ("tangible_book_value", rotbv_vals)):
                    matched = equity_return(ordinary[p], bridge_map, field)
                    if matched:
                        cells[p] = matched
            if _is_annual_or_ltm(p):
                ni = _val("net_income", p)
                if ni is not None:
                    avg_ta, ta_basis = _avg_stock(assets_stock, p)
                    if avg_ta is not None and avg_ta > 0:
                        roa_vals[p] = {
                            "val": round(ni / avg_ta * 100.0, 2),
                            "unit": "%",
                            "end": b_end,
                            "basis": ta_basis,
                            "formula": f"Net Profit / {'Avg' if ta_basis == 'avg' else 'EoP'} Total Assets",
                        }
                    avg_rwa, rwa_basis = _avg_stock(rwa_stock, p)
                    if avg_rwa is not None and avg_rwa > 0:
                        rorwa_vals[p] = {
                            "val": round(ni / avg_rwa * 100.0, 2),
                            "unit": "%",
                            "end": b_end,
                            "basis": rwa_basis,
                            "formula": f"Net Profit / {'Avg' if rwa_basis == 'avg' else 'EoP'} RWA",
                        }

        _add_ratio_row(
            "total_equity",
            "Total Equity (IFRS)",
            "Equity & TBV Bridge",
            "currency",
            "Reported Total Equity",
            tot_eq_vals,
        )
        _add_ratio_row(
            "nci",
            "Non-Controlling Interests",
            "Equity & TBV Bridge",
            "currency",
            "Minority interests excluded from Book Value",
            nci_vals,
        )
        _add_ratio_row(
            "at1_equity",
            "AT1 / Other Equity Instruments",
            "Equity & TBV Bridge",
            "currency",
            "Equity-classified AT1 excluded from Book Value",
            at1_vals,
        )
        _add_ratio_row(
            "book_value",
            "Book Value (Ordinary Equity)",
            "Equity & TBV Bridge",
            "currency",
            "Total Equity - NCI - AT1",
            bv_vals,
        )
        _add_ratio_row(
            "intangibles",
            "Goodwill & Other Intangibles",
            "Equity & TBV Bridge",
            "currency",
            "Pure goodwill & intangibles deducted for TBV",
            intang_vals,
        )
        _add_ratio_row(
            "tangible_book_value",
            "Tangible Book Value (TBV)",
            "Equity & TBV Bridge",
            "currency",
            "Book Value - Goodwill & Intangibles",
            tbv_vals,
        )
        _add_ratio_row(
            "cost_to_income_computed_pct",
            "Cost / Income Ratio (Computed)",
            "Profitability & Efficiency",
            "pct",
            "|Operating Expenses| / Total Operating Income (incl. levies)",
            cir_comp_vals,
        )
        _add_ratio_row(
            "operating_jaws_pp",
            "Operating Jaws (Rev − Cost YoY)",
            "Profitability & Efficiency",
            "pp",
            "Operating Income YoY % − Operating Expenses YoY %",
            jaws_vals,
        )
        _add_ratio_row(
            "ppp_margin_pct",
            "Pre-Provision Profit Margin",
            "Profitability & Efficiency",
            "pct",
            "Pre-Provision Profit / Total Operating Income",
            ppp_margin_vals,
        )
        _add_ratio_row(
            "nii_share_pct",
            "NII % of Operating Income",
            "Profitability & Efficiency",
            "pct",
            "Net Interest Income / Total Operating Income",
            nii_share_vals,
        )
        _add_ratio_row(
            "fee_share_pct",
            "Net Fee % of Operating Income",
            "Profitability & Efficiency",
            "pct",
            "Net Fee & Commission Income / Total Operating Income",
            fee_share_vals,
        )
        _add_ratio_row(
            "roe_pct",
            "Return on Equity (RoE)",
            "Profitability & Efficiency",
            "pct",
            "Ordinary Net Profit / Average Book Value",
            roe_vals,
        )
        _add_ratio_row(
            "rotbv_pct",
            "Return on Tangible Book Value (RoTBV)",
            "Profitability & Efficiency",
            "pct",
            "Ordinary Net Profit / Average Tangible Book Value",
            rotbv_vals,
        )
        _add_ratio_row(
            "roa_pct",
            "Return on Assets (RoA)",
            "Profitability & Efficiency",
            "pct",
            "Net Profit / Average Total Assets",
            roa_vals,
        )
        _add_ratio_row(
            "rorwa_pct",
            "Return on RWA (RoRWA)",
            "Profitability & Efficiency",
            "pct",
            "Net Profit / Average Risk-Weighted Assets",
            rorwa_vals,
        )
        _add_ratio_row(
            "cet1_capital",
            "CET1 Capital",
            "Capital & Funding",
            "currency",
            "Regulatory Common Equity Tier 1 Capital",
            cet1_vals,
        )
        _add_ratio_row(
            "cet1_ratio_pct",
            "CET1 Ratio",
            "Capital & Funding",
            "pct",
            "CET1 Capital / Risk-Weighted Assets",
            cet1_rat_vals,
        )
        _add_ratio_row(
            "cet1_mda_headroom_bps",
            "CET1 MDA Headroom",
            "Capital & Funding",
            "bps",
            "Issuer headroom or same-basis CET1 less MDA requirement (bps)",
            mda_headroom_vals,
        )
        _add_ratio_row(
            "rwa_density_pct",
            "RWA Density (RWA / Assets)",
            "Capital & Funding",
            "pct",
            "Risk-Weighted Assets / Total Assets",
            rwa_dens_vals,
        )
        _add_ratio_row(
            "leverage_ratio_pct",
            "Leverage Ratio",
            "Capital & Funding",
            "pct",
            "Tier 1 Capital / Total Leverage Exposure",
            lev_rat_vals,
        )
        _add_ratio_row(
            "ldr_pct",
            "Loan-to-Deposit Ratio (LDR)",
            "Capital & Funding",
            "pct",
            "Customer Loans / Customer Deposits",
            ldr_vals,
        )
        _add_ratio_row(
            "lcr_pct",
            "Liquidity Coverage Ratio (LCR)",
            "Capital & Funding",
            "pct",
            "HQLA / 30-Day Net Cash Outflows",
            lcr_vals,
        )
        _add_ratio_row(
            "nsfr_pct",
            "Net Stable Funding Ratio (NSFR)",
            "Capital & Funding",
            "pct",
            "Available Stable Funding / Required Stable Funding",
            nsfr_vals,
        )
        _add_ratio_row(
            "npl_ratio_pct",
            "NPL / NPE Ratio (Gross)",
            "Asset Quality",
            "pct",
            "Gross NPLs or NPEs / Gross Customer Loans",
            npl_rat_vals,
        )
        _add_ratio_row(
            "npl_coverage_pct",
            "NPL / NPE Coverage Ratio",
            "Asset Quality",
            "pct",
            "Cash Loan Loss Allowances / Gross NPLs or NPEs",
            npl_cov_vals,
        )
        _add_ratio_row(
            "cost_of_risk_bps",
            "Cost of Risk (CoR)",
            "Asset Quality",
            "bps",
            "Annualised Loan Loss Provisions / Average Loans (bps)",
            cor_bps_vals,
        )
        _add_ratio_row(
            "provisions_to_ppp_pct",
            "Provisions / Pre-Provision Profit",
            "Asset Quality",
            "pct",
            "|Loan Loss Provisions| / Pre-Provision Profit",
            prov_ppp_vals,
        )
        _add_ratio_row(
            "stage2_ratio_pct",
            "Stage 2 Loans Ratio (IFRS 9)",
            "Asset Quality",
            "pct",
            "Stage 2 Gross Loans / Customer Loans",
            stage2_rat_vals,
        )
        _add_ratio_row(
            "allowance_to_loans_pct",
            "Total Allowance / Loans",
            "Asset Quality",
            "pct",
            "Total ECL Allowances / Customer Loans",
            ecl_loans_vals,
        )
        _add_ratio_row(
            "reported_cost_to_income_pct",
            "Cost / Income (Issuer APM)",
            "Issuer-Reported (APM)",
            "pct",
            "Cost / Income ratio as reported by issuer",
            apm_cir_vals,
        )
        _add_ratio_row(
            "reported_rote_pct",
            "RoTE (Issuer APM)",
            "Issuer-Reported (APM)",
            "pct",
            "Return on Tangible Equity as reported by issuer",
            apm_rote_vals,
        )
        _add_ratio_row(
            "reported_nim_pct",
            "Net Interest Margin (Issuer APM)",
            "Issuer-Reported (APM)",
            "pct",
            "Net Interest Margin as reported by issuer",
            apm_nim_vals,
        )

        latest_bridge: dict[str, Any] | None = None
        equity_warning = None
        if bridge_map:
            keys = [k for k in bridge_map if k != "LTM"] or list(bridge_map)
            newest = max(keys, key=_period_sort_key)
            latest_p = max(
                (k for k in keys if not bridge_map[k].get("missing_deductions")),
                key=_period_sort_key,
            )
            latest_bridge = dict(bridge_map[latest_p])
            latest_bridge["bs_period"] = latest_p
            if newest != latest_p:
                missing = " and ".join(bridge_map[newest]["missing_deductions"])
                equity_warning = f"Using {latest_p} book value because {newest} omits {missing}."
            if "unresolved_fixed_assets" in latest_bridge:
                warning = "Tangible book value is unavailable because the statement groups intangible assets with other assets."
                equity_warning = f"{equity_warning} {warning}" if equity_warning else warning

        elif tot_eq_vals:
            # Keep the dated statement and earnings, never assume AT1 and minorities are zero.
            latest_p = max(tot_eq_vals, key=_period_sort_key)
            reported = tot_eq_vals[latest_p]
            latest_bridge = {
                "bs_period": latest_p,
                "period_end": reported["end"],
                "currency": reported["unit"],
                "total_equity": reported["val"],
            }
            equity_warning = "Ordinary book value is unavailable without an equity breakdown."

        bank_val_inputs: dict[str, Any] | None = None
        if latest_bridge is not None:
            # Without a balance sheet tree the display order is oldest first.
            newest_first = sorted(
                ratios_periods, key=lambda p: (p == "LTM", _period_sort_key(p)), reverse=True
            )
            bp = str(latest_bridge.get("bs_period") or "")
            latest_ni: float | None = None
            latest_ni_period: str | None = None
            for p_cand in newest_first:
                if _is_annual_or_ltm(p_cand) and _val("net_income", p_cand) is not None:
                    latest_ni = _val("net_income", p_cand)
                    latest_ni_period = p_cand
                    break

            bp_parsed = _parse_period_label(bp)
            bs_end = _normalize_period_end(
                latest_bridge.get("period_end") or _end(bp),
                bp_parsed[0] if bp_parsed else None,
                bp_parsed[1] if bp_parsed else None,
            )

            # Balance-sheet-matched capital for the Equity -> TBV -> CET1 bridge.
            bs_cet1_cap_cand = _best_capital_on_date("cet1_capital", bs_end, preferred_period=bp)
            bs_rwa_cand = _best_capital_on_date("rwa", bs_end, preferred_period=bp)
            bs_cet1_rat_cand = _best_capital_on_date("cet1_ratio", bs_end, preferred_period=bp)
            bs_foreseeable_cand = _best_capital_on_date(
                "foreseeable_distributions", bs_end, preferred_period=bp
            )

            cet1_cap: float | None = (
                bs_cet1_cap_cand["val"] if bs_cet1_cap_cand is not None else None
            )
            rwa_v: float | None = bs_rwa_cand["val"] if bs_rwa_cand is not None else None
            if (
                cet1_cap is None
                and bs_cet1_rat_cand is not None
                and bs_rwa_cand is not None
                and bs_rwa_cand["val"] > 0
                and _compatible_reporting_basis(bs_cet1_rat_cand["basis"], bs_rwa_cand["basis"])
            ):
                bs_rat_v = bs_cet1_rat_cand["val"]
                cet1_cap = round(
                    (bs_rat_v / 100.0 if bs_rat_v > 1.0 else bs_rat_v) * bs_rwa_cand["val"], 2
                )
            foreseeable_v: float | None = (
                abs(bs_foreseeable_cand["val"]) if bs_foreseeable_cand is not None else None
            )

            # Bank comparison CET1 ratio: newest eligible observation with explicit ISO end date.
            ratio_cands = capital_by_metric.get("cet1_ratio", [])
            selected_ratio = (
                max(
                    ratio_cands,
                    key=lambda c: (c["end"], _capital_same_date_rank(c["obs"], c["period"])),
                )
                if ratio_cands
                else None
            )
            cet1_pct: float | None = None
            cet1_ratio_period: str | None = None
            cet1_ratio_period_end: str | None = None
            cet1_ratio_verification_status: VerificationStatus | None = None
            if selected_ratio is not None:
                rat_val = selected_ratio["val"]
                cet1_pct = round(_norm_pct(rat_val), 2)
                cet1_ratio_period = str(selected_ratio["period"])
                cet1_ratio_period_end = str(selected_ratio["end"])
                cet1_ratio_verification_status = selected_ratio["verification_status"]

            # MDA requirement & headroom only on same actual end and compatible basis as selected ratio.
            selected_mda = (
                _best_capital_on_date(
                    "cet1_mda_requirement",
                    selected_ratio["end"],
                    preferred_period=selected_ratio["period"],
                    compatible_basis=selected_ratio["basis"],
                )
                if selected_ratio is not None
                else None
            )
            mda_pct: float | None = None
            mda_headroom_bps: int | None = None
            mda_headroom_verification_status: VerificationStatus | None = None
            ratio_obs = selected_ratio["obs"] if selected_ratio else {}
            headroom_evidence = ratio_obs.get("mda_evidence")
            if headroom_evidence:
                mda_pct = headroom_evidence["requirement_pct"]
                mda_headroom_bps = headroom_evidence["headroom_bps"]
                mda_headroom_verification_status = "unverified"
            elif (
                selected_ratio is not None
                and selected_mda is not None
                and cet1_pct is not None
                and not ratio_obs.get("mda_conflict")
            ):
                mda_raw = selected_mda["val"]
                mda_pct = round(_norm_pct(mda_raw), 2)
                mda_headroom_bps = round((cet1_pct - mda_pct) * 100.0)
                mda_headroom_verification_status = _worst_verification_status(
                    selected_ratio["verification_status"],
                    selected_mda["verification_status"],
                )

            # Fallback latest CET1 capital & latest_cet1_period (separate from cet1_ratio_period).
            latest_cet1_cap: float | None = None
            latest_cet1_period: str | None = None
            if cet1_cap is None:
                cap_cands = capital_by_metric.get("cet1_capital", [])
                if cap_cands:
                    best_cap = max(
                        cap_cands,
                        key=lambda c: (c["end"], _capital_same_date_rank(c["obs"], c["period"])),
                    )
                    latest_cet1_cap = best_cap["val"]
                    latest_cet1_period = str(best_cap["period"])
                elif ratio_cands:
                    # A different basis on the same date can still have a matching RWA.
                    for r_cand in sorted(
                        ratio_cands,
                        key=lambda c: (c["end"], _capital_same_date_rank(c["obs"], c["period"])),
                        reverse=True,
                    ):
                        end_d = r_cand["end"]
                        w_cand = _best_capital_on_date(
                            "rwa",
                            end_d,
                            preferred_period=r_cand["period"],
                            compatible_basis=r_cand["basis"],
                        )
                        if w_cand is not None and w_cand["val"] > 0:
                            r_val = r_cand["val"]
                            latest_cet1_cap = round(
                                (r_val / 100.0 if r_val > 1.0 else r_val) * w_cand["val"], 2
                            )
                            latest_cet1_period = str(r_cand["period"])
                            break

            def _latest_aq(m_dict: dict[str, dict[str, Any]]) -> float | None:
                if bp in m_dict:
                    return float(m_dict[bp]["val"])
                for p_cand in newest_first:
                    if p_cand in m_dict:
                        return float(m_dict[p_cand]["val"])
                return None

            npl_ratio_latest = _latest_aq(npl_rat_vals)
            npl_cov_latest = _latest_aq(npl_cov_vals)
            cor_bps_raw = _latest_aq(cor_bps_vals)
            cor_bps_latest = round(cor_bps_raw) if cor_bps_raw is not None else None
            cir_latest = _latest_aq(cir_comp_vals) or _latest_aq(apm_cir_vals)
            jaws_latest = _latest_aq(jaws_vals)
            # A newer aggregate statement makes last year's ordinary profit ineligible.
            target_end = max(
                str(bs_end or ""),
                _end(latest_ni_period) if latest_ni_period else "",
                _end("LTM") if ltm_meta else "",
            )
            selected_income = ordinary_income or ordinary.get(latest_ni_period or "")
            if selected_income and (
                selected_income["period_end"] < target_end
                or not selected_income.get("currency")
                or selected_income["currency"] != latest_bridge.get("currency")
                or not math.isfinite(selected_income["value"])
            ):
                selected_income = None
            latest_rotbv_cell = latest_roe_cell = None
            if selected_income:
                if selected_income["period_end"] == bs_end:
                    latest_rotbv_cell = equity_return(
                        selected_income, bridge_map, "tangible_book_value"
                    )
                if selected_income["period_end"] == bs_end or selected_income.get("closing"):
                    latest_roe_cell = equity_return(selected_income, bridge_map, "book_value")
            diluted_sh = _val("diluted_shares", latest_ni_period) if latest_ni_period else None
            if diluted_sh is None:
                for p_cand in newest_first:
                    if _val("diluted_shares", p_cand) is not None:
                        diluted_sh = _val("diluted_shares", p_cand)
                        break
            bank_val_inputs = {
                "template": "bank",
                "currency": str(latest_bridge.get("currency") or ""),
                "bs_period": bp,
                "equity_evidence": latest_bridge.get("equity_evidence"),
                "equity_warning": equity_warning,
                "intangibles_carried_from": latest_bridge.get("intangibles_carried_from"),
                "bs_period_end": str(latest_bridge.get("period_end") or ""),
                "total_equity": latest_bridge.get("total_equity"),
                "nci": latest_bridge.get("nci"),
                "at1_equity": latest_bridge.get("at1_equity"),
                "at1_in_parent_equity": latest_bridge.get("at1_in_parent_equity"),
                "book_value": latest_bridge.get("book_value"),
                "intangibles": latest_bridge.get("intangibles"),
                "tangible_book_value": latest_bridge.get("tangible_book_value")
                or (tbv_vals[bp]["val"] if bp in tbv_vals else None),
                "cet1_capital": cet1_cap,
                "latest_cet1_capital": latest_cet1_cap,
                "latest_cet1_period": latest_cet1_period,
                "rwa": rwa_v,
                "cet1_ratio_pct": cet1_pct,
                "cet1_ratio_basis": selected_ratio["basis"] if selected_ratio else None,
                "cet1_ratios_by_basis": {
                    basis: round(_norm_pct(candidate["val"]), 2)
                    for basis in ("phased_in", "fully_implemented")
                    if cet1_ratio_period_end
                    and (
                        candidate := _best_capital_on_date(
                            "cet1_ratio", cet1_ratio_period_end, compatible_basis=basis
                        )
                    )
                    is not None
                },
                "cet1_ratio_period": cet1_ratio_period,
                "cet1_ratio_period_end": cet1_ratio_period_end,
                "cet1_ratio_verification_status": cet1_ratio_verification_status,
                "cet1_verification_method": ratio_obs.get("verified_by"),
                "cet1_ratio_estimated": bool(ratio_obs.get("estimate_evidence")),
                "cet1_estimate_evidence": ratio_obs.get("estimate_evidence"),
                "cet1_mda_evidence": headroom_evidence,
                "cet1_mda_requirement_pct": mda_pct,
                "cet1_mda_headroom_bps": mda_headroom_bps,
                "cet1_mda_headroom_verification_status": mda_headroom_verification_status,
                "foreseeable_distributions": foreseeable_v,
                "npl_ratio_pct": npl_ratio_latest,
                "npl_coverage_pct": npl_cov_latest,
                "cost_of_risk_bps": cor_bps_latest,
                "cost_to_income_pct": cir_latest,
                "operating_jaws_pp": jaws_latest,
                "avg_roe_pct": float(latest_roe_cell["val"]) if latest_roe_cell else None,
                "avg_rotbv_pct": float(latest_rotbv_cell["val"]) if latest_rotbv_cell else None,
                "rotbv_basis": "avg" if latest_rotbv_cell else None,
                "ordinary_net_income": selected_income["value"] if selected_income else None,
                "ordinary_income_period_end": selected_income["period_end"]
                if selected_income
                else None,
                "ordinary_income_evidence": selected_income,
                "opening_tbv_date": latest_rotbv_cell["opening"] if latest_rotbv_cell else None,
                "closing_book_date": latest_roe_cell["end"] if latest_roe_cell else None,
                "opening_book_date": latest_roe_cell["opening"] if latest_roe_cell else None,
                "income_warning": None
                if selected_income
                else "Comparable trailing profit after minority interests and AT1 distributions is unavailable.",
                "return_warning": None
                if latest_rotbv_cell or not selected_income
                else "Tangible book requires comparable opening and closing balances one year apart.",
                "diluted_shares": diluted_sh,
                "net_income": latest_ni,
                "net_income_period": latest_ni_period,
                "net_income_period_end": _end(latest_ni_period) if latest_ni_period else None,
            }

        return {
            "ratios_periods": ratios_periods,
            "ratios": ratio_rows,
            "ltm_meta": ltm_meta,
            "valuation_inputs": bank_val_inputs,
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
        elif (
            cash_sti is not None
            and _val("total_liabilities", p) is not None
            and not _bs_is_tree_only(p)
        ):
            # Zero-debt corporate with reported XBRL/databook balance sheet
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
        "diluted_shares_yoy_pct",
        "Diluted Share Count YoY",
        "Capital Structure",
        "pct",
        "YoY % Change in Diluted Shares",
        shares_yoy_vals,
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
    eq_v, eq_ccy = _latest_bs_val("stockholders_equity")
    nci_v, nci_ccy = _latest_bs_val("minority_interest")
    pref_v, pref_ccy = _latest_bs_val("preferred_stock")
    lc_v, _ = _latest_bs_val("operating_lease_liabilities_current")
    lnc_v, _ = _latest_bs_val("operating_lease_liabilities_noncurrent")

    rep_ccy = c_ccy or sti_ccy or ltd_ccy or std_ccy or eq_ccy or nci_ccy or pref_ccy
    bs_end = str((period_meta.get(latest_bs_p or "") or {}).get("period_end") or "")
    if not bs_end and latest_bs_p:
        m_fy_fp = _parse_period_label(latest_bs_p)
        if m_fy_fp:
            for mk in ("cash", "total_assets", "long_term_debt"):
                o = collapsed.get(("bs", mk, m_fy_fp[0], m_fy_fp[1]))
                if o and o.get("period_end"):
                    bs_end = sanitize_filed_date(str(o["period_end"]))
                    break

    latest_bs_is_tree = latest_bs_p is not None and _bs_is_tree_only(latest_bs_p)
    has_debt_or_bs = latest_bs_p is not None and (
        cash_v is not None or sti_v is not None or std_v is not None or ltd_v is not None
    )
    total_debt_latest: float | None
    if std_v is not None or ltd_v is not None:
        total_debt_latest = max(0.0, std_v or 0.0) + max(0.0, ltd_v or 0.0)
    elif latest_bs_is_tree:
        # Fail closed on PDF/HTML tree BS when both debt lines are absent: never assume 0 debt
        total_debt_latest = None
    else:
        total_debt_latest = 0.0
    cash_sti_latest = max(0.0, cash_v or 0.0) + max(0.0, sti_v or 0.0)
    net_debt_latest = (
        (total_debt_latest - cash_sti_latest)
        if (has_debt_or_bs and total_debt_latest is not None)
        else None
    )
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
            "total_debt": (
                round(total_debt_latest, 2)
                if (has_debt_or_bs and total_debt_latest is not None)
                else None
            ),
            "cash": cash_v,
            "short_term_investments": sti_v,
            "cash_and_st_investments": round(cash_sti_latest, 2) if has_debt_or_bs else None,
            "net_debt": round(net_debt_latest, 2) if net_debt_latest is not None else None,
            "stockholders_equity": round(eq_v, 2) if eq_v is not None else None,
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
    equity = valuation_inputs.get("stockholders_equity")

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
        "price_to_sales": _mult(converted_mcap, rev),
        "price_to_book": _mult(converted_mcap, equity),
        "net_debt_to_ebitda": _mult(float(net_debt), ebitda) if net_debt is not None else None,
    }


_NAMED_INTANGIBLE = re.compile(
    r"computer\s?software|^software|\bsoftware\b|softwareund|intangible|immater", re.IGNORECASE
)


_ORDINARY_EQUITY_PARTS = frozenset(
    {
        "issuedcapital",
        "sharecapital",
        "sharepremium",
        "sharepremiumreserve",
        "reserves",
        "retainedearnings",
        "otherreserves",
        "otherreservesother",
        "altreriserve",
        "riservedavalutazione",
    }
)
# Reduce equity whichever way they are printed: XBRL states them as positive amounts.
_EQUITY_DEDUCTIONS = frozenset(
    {
        "treasuryshares",
        "interimdividend",
        "interimdividends",
        "advancedividends",
        "advanceddividends",
        "accontisuidividendi",
    }
)


_YEARS_RESULT_RE = re.compile(
    r"(?:net\s+)?(?:profit|income|loss|result)(?:\s*/?\s*\(?(?:loss|profit)\)?)?"
    r"(?:\s+(?:for|of)\s+the\s+(?:financial\s+)?(?:year|period))?"
)


def _equity_part(
    concept: str, local: str, label: str, value: float
) -> tuple[Literal["ordinary", "result", "at1"], float] | None:
    """What a balance sheet line adds to shareholders' equity in the layout of Italian banks.

    Workbooks and PDFs name the line in its label ("155. Interim dividend (-)"), XBRL in its
    concept. The year's profit and the interim dividend are parts of equity like the reserves.
    """
    plain = re.sub(r"^\d{2,3}\.\s*|\s*\([-+/\u2212\u2013\s]+\)$", "", label).strip()
    names = {local, re.sub(r"[^a-z]", "", plain)}
    if names & _EQUITY_DEDUCTIONS:
        return "ordinary", -abs(value)
    if names & {"equityinstruments", "equityinstrument"} and ":assets:" not in concept:
        return "at1", abs(value)
    if (
        "200_net_income" in concept
        or "200_profit" in concept
        or _YEARS_RESULT_RE.fullmatch(plain)
        or any(
            re.fullmatch(r"(?:total)?profit(?:and|or)?lossattributabletoownersofparent", name)
            for name in names
        )
    ):
        return "result", value
    if names & _ORDINARY_EQUITY_PARTS or any(name.startswith("valuationreserve") for name in names):
        return "ordinary", value
    return None


def _is_beside_parent_equity(
    gaps: Sequence[float], other_income: Sequence[float], total: float
) -> bool:
    """Whether what is missing between the parent line and total equity is ordinary equity too.

    It is when it reduces equity, or equals a printed line of accumulated other comprehensive
    income. An unexplained addition is another holder's capital and stays out.
    """
    slack = 0.005 * total
    if min(map(abs, gaps)) <= slack:
        return False
    return max(gaps) < -slack or any(
        abs(gap - line) <= slack for gap in gaps for line in other_income if line
    )


def extract_bank_equity_bridge_from_bs_tree(
    bs_payload: Mapping[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    """Extract canonical canonical IFRS Equity -> Book Value -> TBV bridge per period from a stitched BS tree.

    Canonical rules:
    - `Book Value = Total Equity - NCI - AT1 (in equity)`.
      Uses an arithmetic tie-out (`parent + at1 + nci` vs `parent + nci` against `total_equity`)
      to handle IFRS banks whose `EquityAttributableToOwnersOfParent` includes AT1 (Barclays, NatWest)
      vs excludes AT1 (Deutsche Bank, Bank of Cyprus, BAWAG, Commerzbank).
    - `Total Intangibles = Goodwill + Other Intangibles` (pure intangibles only; explicitly rejects
      combined tangible+intangible fixed asset lines like `SocGen:TangibleAndIntangibleFixedAssets`).
    - `Tangible Book Value (TBV) = Book Value - Total Intangibles` (accounting basis, gross of
      foreseeable distributions).
    """
    if not bs_payload or not bs_payload.get("has_as_reported"):
        return {}
    periods = [str(p) for p in (bs_payload.get("periods") or ())]
    rows = bs_payload.get("rows") or ()
    period_meta = bs_payload.get("period_meta") or {}
    default_ccy = str(bs_payload.get("unit") or "").upper()
    if not periods or not rows:
        return {}

    out: dict[str, dict[str, Any]] = {}
    for p in periods:
        total_eq: float | None = None
        parent_eq: float | None = None
        ordinary_explicit: float | None = None
        nci: float | None = None
        nci_signed = 0.0
        at1: float | None = None
        spanish_at1: float | None = None
        intang_combined: float | None = None
        mixed_assets: float | None = None
        other_assets_include_intangibles = False
        goodwill_only: float | None = None
        other_intang: float | None = None
        named_intang: dict[str, float] = {}
        intang_subtotal = 0.0
        bs_loans: float | None = None
        bs_cc_recv: float | None = None
        # Component sum fallback for Italian ESEF/PDF balance sheets without a top-level Total Equity line
        ord_components: list[float] = []
        part_at1: float | None = None
        has_result = False
        other_income: list[float] = []
        ccy = default_ccy

        for r in rows:
            if r.get("is_abstract"):
                continue
            cell = (r.get("values") or {}).get(p)
            if not isinstance(cell, Mapping):
                continue
            raw_v = cell.get("val")
            if not isinstance(raw_v, (int, float)) or not math.isfinite(raw_v):
                continue
            val = float(raw_v)
            if not ccy and cell.get("unit"):
                ccy = str(cell["unit"]).upper()

            concept = str(r.get("concept") or "")
            local = concept.split(":")[-1].lower()
            lbl = str(r.get("label") or "").strip().lower()

            # Skip total liabilities & equity or equity-method / trading equity assets
            if any(
                skip in lbl
                for skip in (
                    "liabilities and",
                    "equity and liabilities",
                    "equity method",
                    "accounted for using",
                    "financial assets",
                    "held for trading",
                    "mandatory fair value",
                    "available for sale",
                    "equity securities",
                )
            ) or local in ("equityandliabilities", "investmentaccountedforusingequitymethod"):
                continue

            # 0. Customer loans + credit card receivables (for card-heavy issuers like Nu)
            if local == "loansandadvancestocustomers" or lbl in (
                "loans to customers",
                "loans and advances to customers",
            ):
                if bs_loans is None and val > 0:
                    bs_loans = val
            if "creditcardreceivables" in local or lbl == "credit card receivables":
                if bs_cc_recv is None and val > 0:
                    bs_cc_recv = val

            # 1. Total Equity
            if (
                local == "equity"
                or concept == "databook:bs:liabilities-equity:equity"
                or lbl == "total equity"
            ):
                if total_eq is None:
                    total_eq = val
                continue

            # 2. Explicit Ordinary Equity (excluding AT1 & NCI)
            if (
                local
                in (
                    "ordinaryshareholders",
                    "equityattributabletoownersoftheparentwithoutat1",
                )
                or lbl in ("equity (common)", "common shareholders' equity")
                or "equity-attributable-to-commerzbank-shareholders" in concept
            ):
                if ordinary_explicit is None:
                    ordinary_explicit = val
                continue

            # 3. Parent Equity (may include or exclude AT1 depending on bank)
            if local == "equityattributabletoownersofparent" or lbl in (
                "total equity excluding non-controlling interests",
                "group shareholders' equity:",
                "group net equity",
            ):
                if parent_eq is None:
                    parent_eq = val
                continue

            # 4. Non-controlling interests (NCI)
            if (
                local == "noncontrollinginterests"
                or lbl == "minorities"
                or "190_minority_interests" in concept
                or "non-controlling interest" in lbl
                or "noncontrolling interest" in lbl
                or "minority interest" in lbl
                or "minority shareholders" in lbl
            ):
                if nci is None:
                    nci = abs(val)
                    nci_signed = val
                continue

            # 5. AT1 / Other equity instruments in equity
            if "instrumentosdepatrimonioemitidosdistintosdelcapital" in local:
                # Spanish banks have a line for exactly that. What they tag as other equity
                # interest is share-based pay, and stays.
                spanish_at1 = abs(val) if spanish_at1 is None else spanish_at1
                continue
            if (
                local
                in (
                    "otherequityinterest",
                    "otherequityowners",
                    "additionalequitycomponent",
                    "additionalequityinstruments",
                    "otherequityinstruments",
                    "otherequityinstrumentsissued",
                    "strumentidicapitale",
                )
                or "additional-equity-components" in concept
                or "140_equity_instruments" in concept
                or "additional equity component" in lbl
                or "additional equity instrument" in lbl
                or "other equity interest" in lbl
                or "other equity owners" in lbl
                or "other equity instruments issued" in lbl
                or (lbl == "other equity instruments" and ":equity:" in concept)
                or "additional tier 1" in lbl
                or (
                    re.search(r"\bat1\b", lbl)
                    and not any(x in lbl for x in ("coupon", "dividend", "ratio", "interest"))
                )
            ):
                if at1 is None:
                    at1 = abs(val)
                continue

            # 6. Pure Intangibles & Goodwill (STRICTLY reject combined tangible+intangible lines!)
            if (
                "tangibleandintangible" in local
                or "tangibleintangiblefixedassets" in local
                or (re.search(r"\btangible\b", lbl) and "intangible" in lbl)
            ):
                mixed_assets = abs(val)
                continue
            if "other assets" in lbl and "intangible" in lbl:
                other_assets_include_intangibles = True
                continue
            if local == "intangibleassetsotherthangoodwill":
                # Labelled "Intangible assets" by issuers who show goodwill on its own line.
                if other_intang is None:
                    other_intang = abs(val)
                continue
            if (
                local == "intangibleassetsandgoodwill"
                or "100_intangible_assets" in concept
                or concept.endswith(":intangible-assets")
                or lbl
                in (
                    "intangible assets",
                    "intangible non-current assets",
                    "intangible assets and goodwill",
                    "goodwill and other intangible assets",
                    "goodwill and intangible assets",
                    "goodwill and intangibles",
                    "goodwill & intangibles",
                    "goodwill and other intangibles",
                )
            ):
                if intang_combined is None:
                    intang_combined = abs(val)
                continue
            if (local == "goodwill" or lbl == "goodwill") and "of which" not in lbl:
                if goodwill_only is None:
                    goodwill_only = abs(val)
                continue
            # Software, licences and the like under their own name, as Greek and Austrian banks do.
            # A workbook's sub-lines carry their parent's name: "Assets owned" below "Property,
            # equipment and intangible assets" is no intangible either.
            if _NAMED_INTANGIBLE.search(f"{local} {lbl}") and not re.search(
                r"of which|tax|amorti[sz]ation|impairment|property|equipment|premises",
                f"{local} {lbl}",
            ):
                generic = re.search(r"intangible|immater", f"{local} {lbl}") is not None
                if generic and lbl.startswith("total") and "other intangible" in lbl:
                    if "goodwill" in lbl:
                        intang_combined = abs(val) if intang_combined is None else intang_combined
                    else:
                        # The total of the lines above it, goodwill apart.
                        named_intang = {concept or lbl: abs(val)}
                elif generic and lbl.startswith("total"):
                    intang_combined = abs(val) if intang_combined is None else intang_combined
                elif generic:
                    named_intang[concept or lbl] = intang_subtotal = abs(val)
                elif abs(val) > intang_subtotal:
                    named_intang[concept or lbl] = abs(val)
                else:
                    # Software below an intangibles line that can hold it is a part of that line.
                    intang_subtotal -= abs(val)
                continue

            if "comprehensiveincome" in re.sub(r"[^a-z]", "", f"{local} {lbl}"):
                other_income.append(val)

            # 7. Ordinary equity by its parts, for the Italian layout, which prints no total
            part = _equity_part(concept, local, lbl, val)
            if part is not None:
                kind, amount = part
                if kind == "at1":
                    part_at1 = amount if part_at1 is None else part_at1
                else:
                    ord_components.append(amount)
                    has_result = has_result or kind == "result"

        nci_val = nci if nci is not None else 0.0
        at1 = at1 if spanish_at1 is None else spanish_at1
        at1_val = at1 if at1 is not None else 0.0
        at1_in_parent: bool | None = None
        book_val: float | None = None

        has_total = total_eq is not None
        if ordinary_explicit is not None:
            book_val = ordinary_explicit
            at1_in_parent = False
            if total_eq is None:
                total_eq = round(book_val + at1_val + nci_val, 2)
        elif (
            parent_eq is not None
            and total_eq is not None
            and _is_beside_parent_equity(
                # Losses can turn the minorities negative.
                [total_eq - parent_eq - nci_signed - part for part in (0.0, at1_val)],
                other_income,
                abs(total_eq),
            )
        ):
            # The "parent" line is not all of it: Spanish banks tag shareholders' funds that way
            # and show accumulated other comprehensive income beside them.
            at1_in_parent = False
            book_val = total_eq - nci_signed - at1_val
        elif parent_eq is not None and total_eq is not None:
            if at1_val > 0:
                err_excl = abs((parent_eq + at1_val + nci_val) - total_eq)
                err_incl = abs((parent_eq + nci_val) - total_eq)
                if err_excl < err_incl:
                    at1_in_parent = False
                    book_val = parent_eq
                else:
                    at1_in_parent = True
                    book_val = parent_eq - at1_val
            else:
                at1_in_parent = False
                book_val = parent_eq
        elif total_eq is not None:
            book_val = total_eq - nci_val - at1_val
            at1_in_parent = False
        elif parent_eq is not None:
            book_val = parent_eq
            total_eq = round(parent_eq + nci_val, 2)
        elif has_result and len(ord_components) > 1:
            # Without the year's result, or with nothing else, a name was not recognised and the
            # sum would be too low.
            at1_val = at1_val or part_at1 or 0.0
            book_val = round(sum(ord_components), 2)
            total_eq = round(book_val + at1_val + nci_val, 2)
            at1_in_parent = False

        if book_val is None or book_val <= 0:
            continue

        intang_val: float | None = None
        if intang_combined is not None:
            intang_val = intang_combined
        elif goodwill_only is not None or other_intang is not None or named_intang:
            named = sum(named_intang.values()) if other_intang is None else 0.0
            intang_val = (goodwill_only or 0.0) + (other_intang or 0.0) + named

        # Goodwill sits outside a mixed fixed-asset line. It cannot stand in for both.
        incomplete = (
            (mixed_assets is not None or other_assets_include_intangibles)
            and intang_combined is None
            and other_intang is None
            and not named_intang
        )
        if incomplete:
            intang_val = None

        # Without its intangibles a book value is not a tangible one: say nothing.
        tbv_val = round(book_val - intang_val, 2) if intang_val is not None else None
        total_cust_credit: float | None = None
        if bs_cc_recv is not None and bs_loans is not None:
            total_cust_credit = round(bs_loans + bs_cc_recv, 2)
        out[p] = {
            "currency": ccy,
            "period_end": str((period_meta.get(p) or {}).get("period_end") or ""),
            "total_equity": round(total_eq, 2) if total_eq is not None else None,
            "nci": round(nci_val, 2) if nci is not None else None,
            "at1_equity": round(at1_val, 2) if at1 is not None or part_at1 is not None else None,
            **(
                {
                    "unresolved_fixed_assets": None
                    if other_assets_include_intangibles
                    else mixed_assets,
                    "goodwill": goodwill_only,
                }
                if incomplete
                else {}
            ),
            "ordinary_equity_independent": ordinary_explicit is not None
            or (parent_eq is None and not has_total),
            "at1_in_parent_equity": at1_in_parent,
            "book_value": round(book_val, 2),
            "intangibles": round(intang_val, 2) if intang_val is not None else None,
            "tangible_book_value": tbv_val,
            **(
                {"total_customer_credit": total_cust_credit}
                if total_cust_credit is not None
                else {}
            ),
        }
    return out


def take_out_perpetual_capital(
    bridge: dict[str, dict[str, Any]], perpetual: Mapping[str, float]
) -> None:
    """Take AT1 out of book values whose balance sheet has no line for it.

    `perpetual` holds the amounts by period end from the statement of changes in equity; zero
    says that nothing is outstanding. They count only where nothing but minority interests was
    taken out of total equity before, and never on a line for ordinary shareholders alone.
    """
    for period, row in bridge.items():
        amount = perpetual.get(str(row.get("period_end") or ""))
        total, book = row.get("total_equity"), float(row["book_value"])
        if amount is None or row.get("at1_equity") or total is None or not 0 <= amount < book:
            continue
        if row.get("ordinary_equity_independent"):
            continue
        if abs(float(total) - float(row.get("nci") or 0.0) - book) > 0.005 * float(total):
            continue
        tangible = row.get("tangible_book_value")
        bridge[period] = {
            **row,
            "at1_equity": round(amount, 2),
            "at1_in_parent_equity": True,
            "book_value": round(book - amount, 2),
            "tangible_book_value": round(float(tangible) - amount, 2)
            if tangible is not None
            else None,
        }


def extract_bank_pnl_from_tree(
    pnl_payload: Mapping[str, Any] | None,
    *,
    source_key: str = "",
) -> list[dict[str, Any]]:
    """Extract canonical bank P&L fallback observations from a stitched As-Reported P&L tree.

    Emits Tier-2 `source_method='pnl_tree'` observations for missing bank P&L lines
    (`net_interest_income`, `net_fee_income`, `operating_income`, `operating_expenses`,
    `pre_provision_profit`, `loan_loss_provisions`, `pretax_income`, `income_tax`,
    `net_income`, `at1_coupon`, `regulatory_charges`, `diluted_shares`) without overwriting
    valid Tier-1 facts. Also derives `operating_income = NII + Total noninterest income`
    and `operating_expenses = OpInc - PPP` (or Staff + G&A + D&A) when not subtotaled.
    """
    if not pnl_payload or not pnl_payload.get("has_as_reported"):
        return []
    periods = [str(p) for p in (pnl_payload.get("periods") or ())]
    rows = pnl_payload.get("rows") or ()
    period_meta = pnl_payload.get("period_meta") or {}
    default_ccy = str(pnl_payload.get("unit") or "").upper()
    if not periods or not rows:
        return []

    # Concept localname rules (checked before label fallback; higher-priority concepts win)
    concept_rules: dict[str, tuple[str, str, int]] = {
        "interestrevenueexpense": ("net_interest_income", "Net Interest Income", 10),
        "netinterestincome": ("net_interest_income", "Net Interest Income", 10),
        "netinterestmargin": ("net_interest_income", "Net Interest Income", 8),
        "feeandcommissionincomeexpense": ("net_fee_income", "Net Fee & Commission Income", 10),
        "netfeeandcommissionincome": ("net_fee_income", "Net Fee & Commission Income", 10),
        "netbankingincome": ("operating_income", "Total Operating Income", 12),
        "totaloperatingincome": ("operating_income", "Total Operating Income", 11),
        "totalnetinterestincomeandnetnoninterestincome": (
            "operating_income",
            "Total Operating Income",
            11,
        ),
        "operatingincome": ("operating_income", "Total Operating Income", 9),
        "grossincome": ("operating_income", "Total Operating Income", 9),
        "revenue": ("operating_income", "Total Operating Income", 7),
        "operatingexpense": ("operating_expenses", "Operating Expenses", 11),
        "noninterestexpenses": ("operating_expenses", "Operating Expenses", 11),
        "totaloperatingexpenses": ("operating_expenses", "Operating Expenses", 11),
        "ukregulatorylevies": ("regulatory_charges", "Regulatory Charges / Bank Levies", 10),
        "banklevies": ("regulatory_charges", "Regulatory Charges / Bank Levies", 10),
        "profitbeforeimpairments": ("pre_provision_profit", "Pre-Provision Profit", 10),
        "operatingprofitbeforecreditlossesandimpairments": (
            "pre_provision_profit",
            "Pre-Provision Profit",
            10,
        ),
        "grossoperatingincome": ("pre_provision_profit", "Pre-Provision Profit", 10),
        "profitlossfromoperatingactivitiesbeforeimpairmentlossreversalofimpairmentlossrecognisedinprofitorloss": (
            "pre_provision_profit",
            "Pre-Provision Profit",
            10,
        ),
        "impairmentlossimpairmentgainandreversalofimpairmentlossdeterminedinaccordancewithifrs9": (
            "loan_loss_provisions",
            "Loan Loss Provisions",
            10,
        ),
        "expectedcreditloss": ("loan_loss_provisions", "Loan Loss Provisions", 9),
        "profitlossbeforetax": ("pretax_income", "Pre-Tax Profit", 10),
        "incometaxexpensecontinuingoperations": ("income_tax", "Income Tax", 10),
        "profitlossattributabletoownersofparent": ("net_income", "Net Profit", 12),
        "profitlossattributabletoordinaryequityholdersofparententity": (
            "net_income",
            "Net Profit",
            11,
        ),
        "profitloss": ("net_income", "Net Profit", 9),
        "netincomeforyear": ("net_income", "Net Profit", 9),
        "profitlossattributabletopaidinequityholdersofparententity": (
            "at1_coupon",
            "AT1 Coupon / Distribution",
            10,
        ),
        "adjustedweightedaverageshares": ("diluted_shares", "Diluted Shares", 10),
        "weightedaveragenumberofdilutedsharesoutstanding": ("diluted_shares", "Diluted Shares", 10),
    }

    label_rules: tuple[tuple[str, str, int, tuple[str, ...]], ...] = (
        (
            "net_interest_income",
            "Net Interest Income",
            9,
            (
                "net interest income",
                "net interest revenue",
                "interest margin",
                "o/w net interest income",
            ),
        ),
        (
            "net_fee_income",
            "Net Fee & Commission Income",
            9,
            (
                "net fee and commission income",
                "net fee & commission income",
                "net fees and commissions",
                "net commission income",
                "net commission and fee income",
                "o/w net commission income",
            ),
        ),
        (
            "operating_income",
            "Total Operating Income",
            10,
            (
                "net banking income",
                "total operating income",
                "net interest and other banking income",
                "total net interest income and net non interest income",
                "total revenues",
                "total revenue",
                "operating income",
                "total income",
                "total net revenues",
                "gross income",
                "revenue",
            ),
        ),
        (
            "operating_expenses",
            "Operating Expenses",
            10,
            (
                "total operating expenses",
                "total noninterest expenses",
                "total operating (expenses) income",
                "operating expenses",
                "operating expense",
                "operating costs",
                "total operating costs",
                "non-interest expense",
            ),
        ),
        (
            "regulatory_charges",
            "Regulatory Charges / Bank Levies",
            9,
            (
                "regulatory charges",
                "bank levies",
                "bank levy",
                "compulsory contributions",
                "compulsory contribution",
                "uk regulatory levies",
            ),
        ),
        (
            "pre_provision_profit",
            "Pre-Provision Profit",
            9,
            (
                "pre-provision profit",
                "pre-provision operating profit",
                "gross operating profit",
                "gross operating income",
                "profit before impairments",
                "operating profit before credit losses and impairments",
                "operating profit before credit impairment",
                "profit before credit impairment",
            ),
        ),
        (
            "loan_loss_provisions",
            "Loan Loss Provisions",
            9,
            (
                "loan loss provisions",
                "credit impairment charges",
                "credit impairment losses",
                "impairment losses on financial assets",
                "net cost of risk",
                "risk result",
                "provision for credit losses",
                "net adjustments to loans",
                "expected credit loss",
            ),
        ),
        (
            "pretax_income",
            "Pre-Tax Profit",
            9,
            (
                "profit before tax",
                "profit before taxes",
                "profit (loss) before tax",
                "profit (loss) before income taxes",
                "income before income taxes",
                "profit before income tax",
                "income (loss) before tax from continuing operations",
            ),
        ),
        (
            "income_tax",
            "Income Tax",
            9,
            (
                "income tax",
                "income taxes",
                "income tax expense",
                "income tax expense (benefit)",
                "tax expense (income)",
                "taxes on income from continuing operations",
                "taxation",
                "taxes",
                "tax",
            ),
        ),
        (
            "net_income",
            "Net Profit",
            10,
            (
                "profit attributable to owners of the parent",
                "profit (loss), attributable to owners of parent",
                "net profit attributable to owners of parent",
                "net income attributable to shareholders of the parent company",
                "profit attributable to shareholders",
                "net profit attributable to shareholders",
                "net income attributable to shareholders",
                "consolidated result attributable to commerzbank shareholders",
                "parent company's net income (loss)",
                "group net income",
            ),
        ),
        (
            "net_income",
            "Net Profit",
            8,
            (
                "net profit",
                "net income",
                "net income (loss)",
                "net income for the year",
                "profit for the period",
                "profit for the year",
                "profit (loss)",
            ),
        ),
        (
            "at1_coupon",
            "AT1 Coupon / Distribution",
            9,
            ("at1 coupon", "at1 coupons", "distributions on additional tier 1", "at1 distribution"),
        ),
    )

    out: list[dict[str, Any]] = []
    for p in periods:
        parsed = _parse_period_label(p)
        if parsed is None:
            continue
        fy, fp = parsed
        p_meta = period_meta.get(p) or {}
        p_end = sanitize_filed_date(str(p_meta.get("period_end") or ""))
        best_for_period: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {}
        noninterest_inc: float | None = None
        staff_cost: float | None = None
        ga_cost: float | None = None
        da_cost: float | None = None
        sample_meta: dict[str, Any] | None = None

        for r in rows:
            if r.get("is_abstract"):
                continue
            cell = (r.get("values") or {}).get(p)
            if not isinstance(cell, Mapping):
                continue
            raw_v = cell.get("val")
            if not isinstance(raw_v, (int, float)) or not math.isfinite(raw_v):
                continue
            concept_raw = str(r.get("concept") or "")
            local = concept_raw.split(":")[-1].lower()
            # Never map EBIT / Operating Profit to bank operating_income
            if local in ("profitlossfromoperatingactivities", "operating_profit_loss"):
                continue
            lbl_raw = re.sub(r"\s+", " ", str(r.get("label") or "").strip().lower()).replace(
                "\u2019", "'"
            )
            lbl = re.sub(r"^\d+\.\s+", "", lbl_raw)
            dur = str(cell.get("duration") or ("12M" if fp == "FY" else "3M"))
            ccy = str(cell.get("unit") or default_ccy).upper()
            if sample_meta is None:
                sample_meta = {
                    "duration": dur,
                    "currency": ccy,
                    "end": sanitize_filed_date(str(cell.get("end") or p_end)),
                    "document_id": cell.get("document_id"),
                    "locator": str(cell.get("locator") or ""),
                    "filed_date": sanitize_filed_date(str(cell.get("filing_date") or "")),
                }

            # Track helper lines for DB (NII + noninterest income) and NBG (Staff + G&A + D&A)
            if local == "totalnoninterestincome" or lbl == "total noninterest income":
                noninterest_inc = float(raw_v)
            if local == "employeebenefitsexpense" or lbl in ("staff costs", "personnel expenses"):
                staff_cost = abs(float(raw_v))
            if local == "generalandadministrativeexpense" or lbl in (
                "general and administrative expense",
                "general and administrative expenses",
            ):
                ga_cost = abs(float(raw_v))
            if local == "depreciationandamortisationexpense" or lbl in (
                "depreciation and amortisation",
                "depreciation and amortization",
            ):
                da_cost = abs(float(raw_v))

            matched_key: str | None = None
            matched_label = ""
            priority = 0

            if local in concept_rules:
                matched_key, matched_label, priority = concept_rules[local]
                if matched_key == "diluted_shares" and r.get("is_per_share"):
                    matched_key = None
            if matched_key is None and not r.get("is_per_share") and not r.get("is_shares"):
                for mkey, mlabel, mprio, exacts in label_rules:
                    if lbl in exacts:
                        matched_key = mkey
                        matched_label = mlabel
                        priority = mprio
                        break
            if matched_key is None:
                continue

            obs_item = {
                "source_key": source_key,
                "statement": "pnl",
                "metric_key": matched_key,
                "label": matched_label,
                "fiscal_year": fy,
                "fiscal_period": fp,
                "period_end": sanitize_filed_date(str(cell.get("end") or p_end)),
                "duration": dur,
                "basis": "reported",
                "value": float(raw_v),
                "currency": "shares" if matched_key == "diluted_shares" else ccy,
                "tier": 2,
                "source_method": "pnl_tree",
                "verification_status": "unverified",
                "document_id": cell.get("document_id"),
                "locator": str(cell.get("locator") or ""),
                "concept": concept_raw,
                "filed_date": sanitize_filed_date(str(cell.get("filing_date") or "")),
            }
            slot = (matched_key, dur)
            prev = best_for_period.get(slot)
            if prev is None or priority > prev[0]:
                best_for_period[slot] = (priority, obs_item)

        # Derived fallbacks when face omits a subtotal:
        if sample_meta is not None:
            dur0 = str(sample_meta["duration"])
            # 1. Total Operating Income = NII + Total Noninterest Income (e.g. Deutsche Bank)
            if ("operating_income", dur0) not in best_for_period and noninterest_inc is not None:
                nii_entry = best_for_period.get(("net_interest_income", dur0))
                if nii_entry is not None:
                    best_for_period[("operating_income", dur0)] = (
                        6,
                        {
                            "source_key": source_key,
                            "statement": "pnl",
                            "metric_key": "operating_income",
                            "label": "Total Operating Income",
                            "fiscal_year": fy,
                            "fiscal_period": fp,
                            "period_end": sample_meta["end"],
                            "duration": dur0,
                            "basis": "derived",
                            "value": round(float(nii_entry[1]["value"]) + noninterest_inc, 2),
                            "currency": sample_meta["currency"],
                            "tier": 2,
                            "source_method": "pnl_tree",
                            "verification_status": "unverified",
                            "document_id": sample_meta["document_id"],
                            "locator": sample_meta["locator"],
                            "concept": "derived:nii_plus_noninterest_income",
                            "filed_date": sample_meta["filed_date"],
                        },
                    )
            # 2. Operating Expenses = OpInc - PPP (e.g. Bank of Cyprus) or Staff + G&A + D&A (e.g. NBG)
            if ("operating_expenses", dur0) not in best_for_period:
                opinc_entry = best_for_period.get(("operating_income", dur0))
                ppp_entry = best_for_period.get(("pre_provision_profit", dur0))
                derived_opex: float | None = None
                derived_concept = ""
                if opinc_entry is not None and ppp_entry is not None:
                    diff = float(opinc_entry[1]["value"]) - float(ppp_entry[1]["value"])
                    if diff > 0:
                        derived_opex = round(diff, 2)
                        derived_concept = "derived:opinc_minus_ppp"
                elif staff_cost is not None and ga_cost is not None:
                    derived_opex = round(staff_cost + ga_cost + (da_cost or 0.0), 2)
                    derived_concept = "derived:staff_plus_ga_plus_da"
                if derived_opex is not None and derived_opex > 0:
                    best_for_period[("operating_expenses", dur0)] = (
                        6,
                        {
                            "source_key": source_key,
                            "statement": "pnl",
                            "metric_key": "operating_expenses",
                            "label": "Operating Expenses",
                            "fiscal_year": fy,
                            "fiscal_period": fp,
                            "period_end": sample_meta["end"],
                            "duration": dur0,
                            "basis": "derived",
                            "value": derived_opex,
                            "currency": sample_meta["currency"],
                            "tier": 2,
                            "source_method": "pnl_tree",
                            "verification_status": "unverified",
                            "document_id": sample_meta["document_id"],
                            "locator": sample_meta["locator"],
                            "concept": derived_concept,
                            "filed_date": sample_meta["filed_date"],
                        },
                    )

        for _prio, item in best_for_period.values():
            out.append(item)
    return out


def compute_bank_valuation(
    valuation_inputs: Mapping[str, Any] | None,
    *,
    market_cap: float | None,
    market_currency: str | None,
    fx_rate: float | None = None,
    fx_date: str | None = None,
    dividend_yield_pct: float | None = None,
    dividend_yield_source: str | None = None,
    buyback_amount: float | None = None,
    buyback_currency: str | None = None,
    buyback_fx_rate: float | None = None,
    buyback_label: str | None = None,
) -> dict[str, Any] | None:
    """Compute Bank Valuation (`P/BV`, `P/TBV`, `RoTBV`, Dividend & Shareholder Yield) + Equity->TBV->CET1 bridge.

    Strictly returns `None` for non-bank issuers (`template != "bank"`).
    """
    if not valuation_inputs or valuation_inputs.get("template") != "bank":
        return None

    rep_ccy = str(valuation_inputs.get("currency") or "").upper()
    mkt_ccy = str(market_currency or "").upper()

    converted_mcap: float | None = None
    applied_fx: float | None = None
    currency_mismatch = False
    if (
        isinstance(market_cap, (int, float))
        and math.isfinite(market_cap)
        and market_cap > 0
        and rep_ccy
    ):
        if mkt_ccy == rep_ccy:
            converted_mcap = float(market_cap)
            applied_fx = 1.0
        elif (
            mkt_ccy and isinstance(fx_rate, (int, float)) and math.isfinite(fx_rate) and fx_rate > 0
        ):
            converted_mcap = float(market_cap) * float(fx_rate)
            applied_fx = float(fx_rate)
        else:
            currency_mismatch = True

    bv = valuation_inputs.get("book_value")
    tbv = valuation_inputs.get("tangible_book_value")
    income_end = str(valuation_inputs.get("ordinary_income_period_end") or "")
    opening = previous_year(income_end)
    ni = valuation_inputs.get("ordinary_net_income") if opening else None
    cet1_cap = valuation_inputs.get("cet1_capital")
    foreseeable = valuation_inputs.get("foreseeable_distributions")

    def _ratio(num: Any, den: Any) -> float | None:
        if (
            not isinstance(num, (int, float))
            or not isinstance(den, (int, float))
            or not (math.isfinite(num) and math.isfinite(den))
            or den <= 0
        ):
            return None
        return round(float(num) / float(den), 2)

    p_to_bv = _ratio(converted_mcap, bv)
    p_to_tbv = _ratio(converted_mcap, tbv)

    def matched_return(metric: str, opening_field: str) -> float | None:
        value = valuation_inputs.get(metric)
        closing = valuation_inputs.get("bs_period_end")
        if metric == "avg_roe_pct" and valuation_inputs.get("closing_book_date"):
            closing = valuation_inputs["closing_book_date"]
            if closing != valuation_inputs.get("bs_period_end"):
                evidence = valuation_inputs.get("ordinary_income_evidence") or {}
                balance = evidence.get("closing") or {}
                if balance.get("period_end") != closing or balance.get("currency") != rep_ccy:
                    return None
        if (
            ni is not None
            and income_end == closing
            and opening == valuation_inputs.get(opening_field)
            and isinstance(value, (float, int))
            and math.isfinite(value)
        ):
            return round(value, 2)
        return None

    roe_pct = matched_return("avg_roe_pct", "opening_book_date")
    rotbv_pct = matched_return("avg_rotbv_pct", "opening_tbv_date")
    implied_coe_pct: float | None = None
    pe_ltm: float | None = None
    pe_ltm_nm = False
    if (
        converted_mcap is not None
        and converted_mcap > 0
        and isinstance(ni, (int, float))
        and math.isfinite(ni)
    ):
        if ni > 0:
            pe_ltm = round(converted_mcap / float(ni), 1)
            # At zero growth the book denominator cancels. Round only the final yield.
            implied_coe_pct = round(100 * float(ni) / converted_mcap, 2)
        else:
            pe_ltm_nm = True

    diluted_sh = valuation_inputs.get("diluted_shares")
    tbv_per_share: float | None = (
        round(float(tbv) / float(diluted_sh), 2)
        if isinstance(tbv, (int, float))
        and isinstance(diluted_sh, (int, float))
        and math.isfinite(diluted_sh)
        and diluted_sh > 0
        else None
    )

    tbv_ex_dist: float | None = None
    if isinstance(tbv, (int, float)) and isinstance(foreseeable, (int, float)):
        tbv_ex_dist = round(float(tbv) - abs(float(foreseeable)), 2)

    net_reg_adj: float | None = None
    if isinstance(cet1_cap, (int, float)) and isinstance(tbv, (int, float)):
        net_reg_adj = round(float(cet1_cap) - float(tbv) + abs(float(foreseeable or 0.0)), 2)

    # Buyback yield (active 12M authorization converted to reporting currency if needed)
    bb_yield_pct: float | None = None
    if (
        converted_mcap is not None
        and converted_mcap > 0
        and isinstance(buyback_amount, (int, float))
        and math.isfinite(buyback_amount)
        and buyback_amount > 0
    ):
        bb_ccy = str(buyback_currency or rep_ccy).upper()
        bb_rep: float | None = None
        if bb_ccy == rep_ccy:
            bb_rep = float(buyback_amount)
        elif isinstance(buyback_fx_rate, (int, float)) and buyback_fx_rate > 0:
            bb_rep = float(buyback_amount) * float(buyback_fx_rate)
        if bb_rep is not None:
            bb_yield_pct = round(bb_rep / converted_mcap * 100.0, 2)

    div_y = (
        round(float(dividend_yield_pct), 2)
        if isinstance(dividend_yield_pct, (int, float))
        and math.isfinite(dividend_yield_pct)
        and dividend_yield_pct > 0
        else None
    )
    total_sh_yield: float | None = None
    if div_y is not None or bb_yield_pct is not None:
        total_sh_yield = round((div_y or 0.0) + (bb_yield_pct or 0.0), 2)

    return {
        "template": "bank",
        "currency": rep_ccy,
        "market_currency": mkt_ccy or rep_ccy,
        "market_cap": round(converted_mcap, 2) if converted_mcap is not None else None,
        "fx_rate": round(applied_fx, 6) if applied_fx is not None else None,
        "fx_date": fx_date if applied_fx not in (None, 1.0) else None,
        "currency_mismatch": currency_mismatch,
        "bs_period": valuation_inputs.get("bs_period"),
        "bs_period_end": valuation_inputs.get("bs_period_end"),
        "equity_warning": valuation_inputs.get("equity_warning"),
        "intangibles_carried_from": valuation_inputs.get("intangibles_carried_from"),
        "total_equity": valuation_inputs.get("total_equity"),
        "nci": valuation_inputs.get("nci"),
        "at1_equity": valuation_inputs.get("at1_equity"),
        "at1_in_parent_equity": valuation_inputs.get("at1_in_parent_equity"),
        "book_value": bv,
        "intangibles": valuation_inputs.get("intangibles"),
        "tangible_book_value": tbv,
        "tangible_book_value_ex_distributions": tbv_ex_dist,
        "cet1_capital": cet1_cap,
        "latest_cet1_capital": valuation_inputs.get("latest_cet1_capital"),
        "latest_cet1_period": valuation_inputs.get("latest_cet1_period"),
        "rwa": valuation_inputs.get("rwa"),
        "cet1_ratio_pct": valuation_inputs.get("cet1_ratio_pct"),
        "cet1_ratio_period": valuation_inputs.get("cet1_ratio_period"),
        "cet1_ratio_period_end": valuation_inputs.get("cet1_ratio_period_end"),
        "cet1_ratio_verification_status": valuation_inputs.get("cet1_ratio_verification_status"),
        "cet1_mda_requirement_pct": valuation_inputs.get("cet1_mda_requirement_pct"),
        "cet1_mda_headroom_bps": valuation_inputs.get("cet1_mda_headroom_bps"),
        "cet1_mda_headroom_verification_status": valuation_inputs.get(
            "cet1_mda_headroom_verification_status"
        ),
        "foreseeable_distributions": foreseeable,
        "net_regulatory_adjustments": net_reg_adj,
        "npl_ratio_pct": valuation_inputs.get("npl_ratio_pct"),
        "npl_coverage_pct": valuation_inputs.get("npl_coverage_pct"),
        "cost_of_risk_bps": valuation_inputs.get("cost_of_risk_bps"),
        "cost_to_income_pct": valuation_inputs.get("cost_to_income_pct"),
        "operating_jaws_pp": valuation_inputs.get("operating_jaws_pp"),
        "p_to_bv": p_to_bv,
        "p_to_tbv": p_to_tbv,
        "pe_ltm": pe_ltm,
        "pe_ltm_nm": pe_ltm_nm,
        "implied_coe_pct": implied_coe_pct,
        "tbv_per_share": tbv_per_share,
        "roe_pct": roe_pct,
        "rotbv_pct": rotbv_pct,
        "rotbv_basis": valuation_inputs.get("rotbv_basis"),
        "net_income_period": valuation_inputs.get("net_income_period"),
        **{
            key: valuation_inputs.get(key)
            for key in (
                "net_income_period_end",
                "ordinary_net_income",
                "ordinary_income_period_end",
                "ordinary_income_evidence",
                "opening_tbv_date",
                "opening_book_date",
                "closing_book_date",
                "income_warning",
                "return_warning",
                "cet1_scope",
                "cet1_scope_evidence",
                "cet1_verification_method",
                "equity_evidence",
                "cet1_ratio_basis",
                "cet1_ratios_by_basis",
                "cet1_mda_evidence",
                "cet1_ratio_estimated",
                "cet1_estimate_evidence",
            )
        },
        "dividend_yield_pct": div_y,
        "dividend_yield_source": dividend_yield_source if div_y is not None else None,
        "buyback_yield_pct": bb_yield_pct,
        "buyback_label": buyback_label if bb_yield_pct is not None else None,
        "total_shareholder_yield_pct": total_sh_yield,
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
    "compute_bank_valuation",
    "compute_corporate_valuation",
    "compute_ltm_snapshot",
    "derive_missing_observations",
    "detect_template_kind",
    "evaluate_statement_checks",
    "extract_all_numeric_tokens",
    "extract_bank_equity_bridge_from_bs_tree",
    "extract_bank_pnl_from_tree",
    "format_period_key",
    "list_template_sections",
    "number_occurs_in_text",
    "number_occurs_in_tokens",
    "sanitize_filed_date",
    "select_winning_observations",
    "take_out_perpetual_capital",
]
