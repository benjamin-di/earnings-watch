"""Tier 2 declarative Excel databook extractor (openpyxl with merged-header forward-fill)."""

from __future__ import annotations

import hashlib
import io
import math
import re
from datetime import date, timedelta
from typing import Any

import openpyxl

from filings_library.financials import BANK_SPEC_BY_KEY, sanitize_filed_date
from filings_library.periods import iso_date_to_fiscal_period

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_YEAR_RE = re.compile(r"\b(20\d{2})\b")
_Q_TOKEN_RE = re.compile(r"\b(?:([1-4])Q|Q([1-4]))[\s/_-]*(20\d{2}|[12]\d)\b", re.IGNORECASE)
_FY_TOKEN_RE = re.compile(r"\b(?:FY|FULL\s*YEAR)[\s/_-]*(20\d{2}|[12]\d)\b", re.IGNORECASE)
_H_TOKEN_RE = re.compile(r"\b(?:([12])H|H([12]))[\s/_-]*(20\d{2}|[12]\d)\b", re.IGNORECASE)
_NM_TOKEN_RE = re.compile(r"\b(6|9)M[\s/_-]*(20\d{2}|[12]\d)\b", re.IGNORECASE)
_MON_YY_RE = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[\s/_-]+(20\d{2}|[12]\d)\b",
    re.IGNORECASE,
)
_DOT_DATE_RE = re.compile(r"\b(\d{2})\.(\d{2})\.(20\d{2})\b")
_ISO_DATE_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
_FOOTNOTE_SUFFIX_RE = re.compile(r"(?:\s+\d+(?:\s*,\s*\d+)*|\s*\*+)\s*$")
_PERIOD_SUFFIX_NOISE_RE = re.compile(r"\b(?:restated|pro[\s-]*forma)\b", re.IGNORECASE)

_MON_TO_QUARTER: dict[str, tuple[str, int, int]] = {
    "mar": ("Q1", 3, 31),
    "jun": ("Q2", 6, 30),
    "sep": ("Q3", 9, 30),
    "dec": ("FY", 12, 31),
}

# Maps normalized 2-row sub-headers to (fiscal_period, flow_duration, month, day).
_SUB_PERIOD_MAP: dict[str, tuple[str, str, int, int]] = {
    "first quarter": ("Q1", "3M", 3, 31),
    "1st quarter": ("Q1", "3M", 3, 31),
    "q1": ("Q1", "3M", 3, 31),
    "1q": ("Q1", "3M", 3, 31),
    "second quarter": ("Q2", "3M", 6, 30),
    "2nd quarter": ("Q2", "3M", 6, 30),
    "q2": ("Q2", "3M", 6, 30),
    "2q": ("Q2", "3M", 6, 30),
    "third quarter": ("Q3", "3M", 9, 30),
    "3rd quarter": ("Q3", "3M", 9, 30),
    "q3": ("Q3", "3M", 9, 30),
    "3q": ("Q3", "3M", 9, 30),
    "fourth quarter": ("Q4", "3M", 12, 31),
    "4th quarter": ("Q4", "3M", 12, 31),
    "q4": ("Q4", "3M", 12, 31),
    "4q": ("Q4", "3M", 12, 31),
    "first half": ("H1", "6M", 6, 30),
    "1h": ("H1", "6M", 6, 30),
    "h1": ("H1", "6M", 6, 30),
    "q1-2": ("H1", "6M", 6, 30),
    "q1-q2": ("H1", "6M", 6, 30),
    "6m": ("H1", "6M", 6, 30),
    "q1-3": ("Q3", "9M", 9, 30),
    "q1-q3": ("Q3", "9M", 9, 30),
    "9m": ("Q3", "9M", 9, 30),
    "full year": ("FY", "12M", 12, 31),
    "fy": ("FY", "12M", 12, 31),
    "mar": ("Q1", "3M", 3, 31),
    "march": ("Q1", "3M", 3, 31),
    "jun": ("Q2", "3M", 6, 30),
    "june": ("Q2", "3M", 6, 30),
    "sep": ("Q3", "3M", 9, 30),
    "sept": ("Q3", "3M", 9, 30),
    "september": ("Q3", "3M", 9, 30),
    "dec": ("FY", "12M", 12, 31),
    "december": ("FY", "12M", 12, 31),
}

# Built-in default row-label map for common corporate & European bank databooks.
DEFAULT_DATABOOK_ROW_ALIASES: dict[str, tuple[str, str, str, bool]] = {
    "net interest income": ("net_interest_income", "Net Interest Income", "pnl", False),
    "o/w net interest income": ("net_interest_income", "Net Interest Income", "pnl", False),
    "nii": ("net_interest_income", "Net Interest Income", "pnl", False),
    "net interest": ("net_interest_income", "Net Interest Income", "pnl", False),
    "net fee and commission income": (
        "net_fee_income",
        "Net Fee & Commission Income",
        "pnl",
        False,
    ),
    "net fees and commissions": ("net_fee_income", "Net Fee & Commission Income", "pnl", False),
    "o/w net commission income": ("net_fee_income", "Net Fee & Commission Income", "pnl", False),
    "net fees": ("net_fee_income", "Net Fee & Commission Income", "pnl", False),
    "fees": ("net_fee_income", "Net Fee & Commission Income", "pnl", False),
    "operating income": ("operating_income", "Total Operating Income", "pnl", False),
    "total operating income": ("operating_income", "Total Operating Income", "pnl", False),
    "total income": ("operating_income", "Total Operating Income", "pnl", False),
    "net banking income": ("operating_income", "Total Operating Income", "pnl", False),
    "net operating income": ("operating_income", "Total Operating Income", "pnl", False),
    "total revenues": ("revenue", "Revenue", "pnl", False),
    "revenue": ("revenue", "Revenue", "pnl", False),
    "operating costs": ("operating_expenses", "Operating Expenses", "pnl", False),
    "operating expenses": ("operating_expenses", "Operating Expenses", "pnl", False),
    "total operating expenses": ("operating_expenses", "Operating Expenses", "pnl", False),
    "total operating costs": ("operating_expenses", "Operating Expenses", "pnl", False),
    "total costs": ("operating_expenses", "Operating Expenses", "pnl", False),
    "regulatory charges": ("regulatory_charges", "Regulatory Charges / Bank Levies", "pnl", False),
    "bank levies": ("regulatory_charges", "Regulatory Charges / Bank Levies", "pnl", False),
    "at1 coupon": ("at1_coupon", "AT1 Coupon / Distribution", "pnl", False),
    "at1 coupons": ("at1_coupon", "AT1 Coupon / Distribution", "pnl", False),
    "operating margin": ("pre_provision_profit", "Pre-Provision Profit", "pnl", False),
    "pre-provision profit": ("pre_provision_profit", "Pre-Provision Profit", "pnl", False),
    "gross operating profit": ("pre_provision_profit", "Pre-Provision Profit", "pnl", False),
    "pre-provision operating profit": (
        "pre_provision_profit",
        "Pre-Provision Profit",
        "pnl",
        False,
    ),
    "operating result": ("operating_income", "Operating Result", "pnl", False),
    "net adjustments to loans": ("loan_loss_provisions", "Loan Loss Provisions", "pnl", False),
    "loan loss provisions": ("loan_loss_provisions", "Loan Loss Provisions", "pnl", False),
    "loan loss provisions (llps)": ("loan_loss_provisions", "Loan Loss Provisions", "pnl", False),
    "net cost of risk": ("loan_loss_provisions", "Loan Loss Provisions", "pnl", False),
    "total risk costs": ("loan_loss_provisions", "Loan Loss Provisions", "pnl", False),
    "risk result": ("loan_loss_provisions", "Risk Result / Provisions", "pnl", False),
    "net income": ("net_income", "Net Income", "pnl", False),
    "net profit": ("net_income", "Net Profit", "pnl", False),
    "group net income": ("net_income", "Net Income", "pnl", False),
    "stated net profit": ("net_income", "Net Profit", "pnl", False),
    "net profit (loss) for the period": ("net_income", "Net Profit", "pnl", False),
    "consolidated result attributable to commerzbank shareholders": (
        "net_income",
        "Net Income (Attributable)",
        "pnl",
        False,
    ),
    "gross income": ("pretax_income", "Pre-Tax Income", "pnl", False),
    "profit before tax": ("pretax_income", "Pre-Tax Profit", "pnl", False),
    "profit before taxes": ("pretax_income", "Pre-Tax Profit", "pnl", False),
    "profit (loss) before tax": ("pretax_income", "Pre-Tax Profit", "pnl", False),
    "profit (loss) for the period before tax": ("pretax_income", "Pre-Tax Profit", "pnl", False),
    "total assets": ("total_assets", "Total Assets", "bs", False),
    "total assets / liabilities": ("total_assets", "Total Assets", "bs", False),
    "total liabilities": ("total_liabilities", "Total Liabilities", "bs", False),
    "shareholders' equity": ("stockholders_equity", "Total Equity", "bs", False),
    "total equity": ("stockholders_equity", "Total Equity", "bs", False),
    "loans to customers": ("loans_and_advances", "Loans & Advances to Customers", "bs", False),
    "customer loans": ("loans_and_advances", "Loans & Advances to Customers", "bs", False),
    "loans (net)": ("loans_and_advances", "Loans & Advances to Customers", "bs", False),
    "loans and advances (amortised cost)": (
        "loans_and_advances",
        "Loans & Advances (Amortised Cost)",
        "bs",
        False,
    ),
    "customer deposits": ("customer_deposits", "Customer Deposits", "bs", False),
    "deposits (amortised cost)": ("customer_deposits", "Deposits (Amortised Cost)", "bs", False),
    "cet1 ratio": ("cet1_ratio", "CET1 Ratio", "capital", True),
    "cet1 ratio (%)": ("cet1_ratio", "CET1 Ratio", "capital", True),
    "common equity tier 1 ratio": ("cet1_ratio", "CET1 Ratio", "capital", True),
    "common equity tier 1 capital ratio": ("cet1_ratio", "CET1 Ratio", "capital", True),
    "common equity tier i capital ratio": ("cet1_ratio", "CET1 Ratio", "capital", True),
    "common equity tier 1 (cet1) ratio - phase in": ("cet1_ratio", "CET1 Ratio", "capital", True),
    "common equity tier 1 (cet1) ratio - fully loaded": (
        "cet1_ratio",
        "CET1 Ratio",
        "capital",
        True,
    ),
    "cet 1 (transitional) ratio (regulatory)": ("cet1_ratio", "CET1 Ratio", "capital", True),
    "cet1 ratio (fully loaded)": ("cet1_ratio", "CET1 Ratio", "capital", True),
    "cet1 ratio (transitional)": ("cet1_ratio", "CET1 Ratio", "capital", True),
    "cet1 capital": ("cet1_capital", "CET1 Capital", "capital", False),
    "common equity tier 1 capital": ("cet1_capital", "CET1 Capital", "capital", False),
    "common equity tier i capital": ("cet1_capital", "CET1 Capital", "capital", False),
    "common equity tier 1 (cet1) capital": ("cet1_capital", "CET1 Capital", "capital", False),
    "common equity tier 1 (cet1), eop": ("cet1_capital", "CET1 Capital", "capital", False),
    "transitional common equity tier 1 (cet1)": ("cet1_capital", "CET1 Capital", "capital", False),
    "tier 1 capital": ("tier1_capital", "Tier 1 Capital", "capital", False),
    "tier i capital": ("tier1_capital", "Tier 1 Capital", "capital", False),
    "tier 1 ratio": ("tier1_ratio", "Tier 1 Ratio", "capital", True),
    "tier 1 ratio (%)": ("tier1_ratio", "Tier 1 Ratio", "capital", True),
    "tier 1 capital ratio": ("tier1_ratio", "Tier 1 Ratio", "capital", True),
    "tier i capital ratio": ("tier1_ratio", "Tier 1 Ratio", "capital", True),
    "total capital ratio": ("total_capital_ratio", "Total Capital Ratio", "capital", True),
    "total capital ratio (%)": ("total_capital_ratio", "Total Capital Ratio", "capital", True),
    "total capital ratio - phase in": (
        "total_capital_ratio",
        "Total Capital Ratio",
        "capital",
        True,
    ),
    "total capital ratio - fully loaded": (
        "total_capital_ratio",
        "Total Capital Ratio",
        "capital",
        True,
    ),
    "total capital (transitional) ratio (regulatory)": (
        "total_capital_ratio",
        "Total Capital Ratio",
        "capital",
        True,
    ),
    "leverage ratio": ("leverage_ratio", "Leverage Ratio", "capital", True),
    "leverage ratio (%)": ("leverage_ratio", "Leverage Ratio", "capital", True),
    "leverage ratio - transitional definition": (
        "leverage_ratio",
        "Leverage Ratio",
        "capital",
        True,
    ),
    "leverage ratio - fully phased": ("leverage_ratio", "Leverage Ratio", "capital", True),
    "foreseeable distributions": (
        "foreseeable_distributions",
        "Foreseeable Distributions (CET1 Deduction)",
        "capital",
        False,
    ),
    "foreseeable dividend": (
        "foreseeable_distributions",
        "Foreseeable Distributions (CET1 Deduction)",
        "capital",
        False,
    ),
    "foreseeable dividends": (
        "foreseeable_distributions",
        "Foreseeable Distributions (CET1 Deduction)",
        "capital",
        False,
    ),
    "accrual for pay-out, potential at1 coupons and effects from at1 buybacks and redemptions": (
        "foreseeable_distributions",
        "Foreseeable Distributions (CET1 Deduction)",
        "capital",
        False,
    ),
    "cet1 mda requirement": (
        "cet1_mda_requirement",
        "CET1 MDA Requirement (SREP)",
        "capital",
        True,
    ),
    "mda requirement": (
        "cet1_mda_requirement",
        "CET1 MDA Requirement (SREP)",
        "capital",
        True,
    ),
    "cost/income ratio": ("cost_to_income", "Cost / Income Ratio", "capital", True),
    "cost / income": ("cost_to_income", "Cost / Income Ratio", "capital", True),
    "cost/income ratio (excl. compulsory contributions)": (
        "cost_to_income",
        "Cost / Income Ratio",
        "capital",
        True,
    ),
    "rote": ("rote", "Return on Tangible Equity (RoTE)", "capital", True),
    "net rote": ("rote", "Return on Tangible Equity (RoTE)", "capital", True),
    "risk-weighted assets": ("rwa", "Risk-Weighted Assets (RWA)", "capital", False),
    "risk weighted assets": ("rwa", "Risk-Weighted Assets (RWA)", "capital", False),
    "total risk-weighted assets": ("rwa", "Risk-Weighted Assets (RWA)", "capital", False),
    "total risk weighted assets": ("rwa", "Risk-Weighted Assets (RWA)", "capital", False),
    "total rwa": ("rwa", "Risk-Weighted Assets (RWA)", "capital", False),
    "total risk exposure amount": ("rwa", "Risk-Weighted Assets (RWA)", "capital", False),
    "rwa (end of period)": ("rwa", "Risk-Weighted Assets (RWA)", "capital", False),
    "rwa - eop": ("rwa", "Risk-Weighted Assets (RWA)", "capital", False),
    "npe ratio": ("npl_ratio", "NPL / NPE Ratio (Gross)", "capital", True),
    "npe ratio (%)": ("npl_ratio", "NPL / NPE Ratio (Gross)", "capital", True),
    "npl ratio": ("npl_ratio", "NPL / NPE Ratio (Gross)", "capital", True),
    "npl ratio (%)": ("npl_ratio", "NPL / NPE Ratio (Gross)", "capital", True),
    "gross npl ratio": ("npl_ratio", "NPL / NPE Ratio (Gross)", "capital", True),
    "gross npe ratio": ("npl_ratio", "NPL / NPE Ratio (Gross)", "capital", True),
    "npl coverage ratio": ("npl_coverage_ratio", "NPL / NPE Coverage Ratio", "capital", True),
    "npe coverage ratio": ("npl_coverage_ratio", "NPL / NPE Coverage Ratio", "capital", True),
    "cost of risk": ("cost_of_risk", "Cost of Risk (CoR)", "capital", True),
    "cost of risk (%)": ("cost_of_risk", "Cost of Risk (CoR)", "capital", True),
    "lcr": ("lcr", "Liquidity Coverage Ratio (LCR)", "capital", True),
    "lcr (%)": ("lcr", "Liquidity Coverage Ratio (LCR)", "capital", True),
    "liquidity coverage ratio": ("lcr", "Liquidity Coverage Ratio (LCR)", "capital", True),
    "nsfr": ("nsfr", "Net Stable Funding Ratio (NSFR)", "capital", True),
    "nsfr (%)": ("nsfr", "Net Stable Funding Ratio (NSFR)", "capital", True),
    "net stable funding ratio": ("nsfr", "Net Stable Funding Ratio (NSFR)", "capital", True),
}

_CONSOLIDATED_SHEET_NAMES = frozenset(
    {
        "group",
        "consolidated",
        "group p&l",
        "income statement",
        "p&l",
        "total group",
        "groupe - en",
        "p&l trim",
        "bg t02 (key financials)",
        "bg t03 (p&l)",
        "pl breakdown",
        "reclassified stat. income",
        "quarterly reclas. stat. income",
    }
)
_CAPITAL_SHEET_KEYWORDS = (
    "capital",
    "regulatory",
    "equity and shares",
    "equity & te",
    "key financials",
)
_SKIP_SHEET_KEYWORDS = (
    "definition",
    "disclaimer",
    "notes",
    "divisional",
    "by division",
    "geo split",
    "product split",
)
_GROUP_BLOCK_LABELS = frozenset({"group", "total group", "consolidated", "group consolidated"})
_UNIT_NOISE_TOKENS = ("eur", "usd", "gbp", "million", "billion", "thousand", "€", "$", "£", "in m")


def _slugify(name: str) -> str:
    return _SLUG_RE.sub("-", name.lower()).strip("-")[:56] or "sheet"


def _norm_label(text: object) -> str:
    if text is None:
        return ""
    cleaned = str(text).replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", cleaned.strip().lower())


def _clean_row_label(text: object) -> str:
    """Normalize a row label and strip trailing footnote markers (e.g. 'Total RWA 2', 'Common equity1)', 'Net Profit***')."""
    base = _norm_label(text)
    if not base:
        return ""
    while True:
        prev = base
        # Strip trailing unpaired footnote markers like "1)", " 2)", " 1,2)"
        # while never corrupting balanced parentheticals like "(CET1)".
        m_num_paren = (
            re.search(r"\s*\d+(?:\s*,\s*\d+)*\)\s*$", base)
            if base.count(")") > base.count("(")
            else None
        )
        if m_num_paren:
            base = base[: m_num_paren.start()].strip()
        else:
            # Preserve closing paren when footnote is attached like "MDA buffer (CET1 ratio)3"
            m_paren = re.search(r"\)\s*\d+(?:\s*,\s*\d+)*\s*$", base)
            if m_paren:
                base = base[: m_paren.start() + 1].strip()
            else:
                base = _FOOTNOTE_SUFFIX_RE.sub("", base).strip()
        if base == prev:
            break
    return base


def _normalize_alias_key(label: str) -> str:
    """Collapse separator punctuation (commas, hyphens, colons) for tolerant alias lookup."""
    s = re.sub(r"[,:;]+", " ", label)
    s = re.sub(r"(?<=\s)-(?=\s)|(?<=\s)-$|^-(?=\s)", " ", s)
    return re.sub(r"\s+", " ", s).strip()


_NORMALIZED_DEFAULT_ALIASES: dict[str, tuple[str, str, str, bool]] = {
    _normalize_alias_key(k): v for k, v in DEFAULT_DATABOOK_ROW_ALIASES.items()
}


def _lookup_default_alias(lbl: str) -> tuple[str, str, str, bool] | None:
    hit = DEFAULT_DATABOOK_ROW_ALIASES.get(lbl)
    if hit is not None:
        return hit
    return _NORMALIZED_DEFAULT_ALIASES.get(_normalize_alias_key(lbl))


def _extract_row_label(row: list[object] | tuple[object, ...]) -> str:
    """Return the first non-empty text label from columns 0..2 (supports col-B databook layouts)."""
    for idx in range(min(3, len(row))):
        val = row[idx]
        if val is None or isinstance(val, (bool, int, float)):
            continue
        s = _clean_row_label(val)
        if s:
            return s
    return ""


def _is_capital_sheet(norm_name: str) -> bool:
    return any(kw in norm_name for kw in _CAPITAL_SHEET_KEYWORDS)


def _should_skip_sheet(norm_name: str) -> bool:
    if "segment" in norm_name and "group" not in norm_name and "consolidated" not in norm_name:
        return True
    return any(kw in norm_name for kw in _SKIP_SHEET_KEYWORDS)


def _yr4(raw: str) -> int:
    return int(raw) if len(raw) == 4 else int(f"20{raw}")


def _clean_period_text(text: str) -> str:
    cleaned = _norm_label(text).replace("°", "").replace("º", "")
    cleaned = _PERIOD_SUFFIX_NOISE_RE.sub("", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _max_allowed_period_end(filed_date: str = "") -> date:
    cutoff = date.today()
    clean_fd = sanitize_filed_date(filed_date)
    if clean_fd:
        try:
            cutoff = min(cutoff, date.fromisoformat(clean_fd))
        except ValueError:
            pass
    return cutoff + timedelta(days=15)


def detect_sheet_scale_and_currency(grid: list[list[object]]) -> tuple[int, int | None, str]:
    """Detect `(scale_multiplier, decimals, currency)` from the top 12 rows of a sheet."""
    header_text = " ".join(
        _norm_label(cell) for row in grid[:12] for cell in row if cell is not None
    )
    currency = ""
    if "euro" in header_text or "eur" in header_text or "€" in header_text:
        currency = "EUR"
    elif "usd" in header_text or "us$" in header_text or "dollars" in header_text:
        currency = "USD"
    elif "gbp" in header_text or "£" in header_text or "sterling" in header_text:
        currency = "GBP"
    elif "rmb" in header_text or "cny" in header_text:
        currency = "RMB"

    if (
        "million" in header_text
        or "€m" in header_text
        or "m€" in header_text
        or "$m" in header_text
        or "£m" in header_text
        or "eur m" in header_text
        or "in m" in header_text
    ):
        return 1_000_000, -6, currency
    if (
        "billion" in header_text
        or "€bn" in header_text
        or "$bn" in header_text
        or "£bn" in header_text
        or ", bn" in header_text
    ):
        return 1_000_000_000, -9, currency
    if "thousand" in header_text or "€k" in header_text or "$k" in header_text:
        return 1_000, -3, currency
    return 1, None, currency


def parse_period_column_header(
    top_header: str,
    sub_header: str = "",
    *,
    is_balance_sheet: bool = False,
    fy_end_month: int = 12,
    filed_date: str = "",
) -> tuple[int, str, str, str] | None:
    """Parse `(fiscal_year, fiscal_period, duration, period_end)` from 1-2 header rows."""
    top = _clean_period_text(top_header)
    sub = _clean_period_text(sub_header)
    combined = f"{top} {sub}".strip()
    if not combined or any(
        tok in combined for tok in ("change", "chg.", "var.", "delta", "%", "yoy", "qoq", " vs ")
    ):
        return None

    max_pe = _max_allowed_period_end(filed_date)

    def _finish(fy: int, fp: str, dur: str, pe: str) -> tuple[int, str, str, str] | None:
        try:
            if date.fromisoformat(pe) > max_pe:
                return None
        except ValueError:
            return None
        return fy, fp, dur, pe

    # 1. Explicit Q token like "3Q26", "Q3 2026", "3°Q 2026", "2°Q 2025 restated"
    mq = _Q_TOKEN_RE.search(combined)
    if mq:
        q = mq.group(1) or mq.group(2)
        fy = _yr4(mq.group(3))
        month = int(q) * 3
        day = 31 if month in (3, 12) else 30
        dur = "instant" if is_balance_sheet else "3M"
        return _finish(fy, f"Q{q}", dur, f"{fy:04d}-{month:02d}-{day:02d}")

    # 2. Explicit FY token like "FY2025", "FY25"
    mfy = _FY_TOKEN_RE.search(combined)
    if mfy:
        fy = _yr4(mfy.group(1))
        dur = "instant" if is_balance_sheet else "12M"
        return _finish(fy, "FY", dur, f"{fy:04d}-{fy_end_month:02d}-31")

    # 3. Explicit H1/H2 token
    mh = _H_TOKEN_RE.search(combined)
    if mh:
        h = mh.group(1) or mh.group(2)
        fy = _yr4(mh.group(3))
        dur = "instant" if is_balance_sheet else "6M"
        return _finish(fy, f"H{h}", dur, f"{fy:04d}-{'06-30' if h == '1' else '12-31'}")

    # 3b. Explicit 9M / 6M token like "9M26", "9M 2026", "6M26", "6M 2026"
    mnm = _NM_TOKEN_RE.search(combined)
    if mnm:
        months = mnm.group(1)
        fy = _yr4(mnm.group(2))
        if months == "9":
            return _finish(fy, "Q3", "instant" if is_balance_sheet else "9M", f"{fy:04d}-09-30")
        return _finish(fy, "H1", "instant" if is_balance_sheet else "6M", f"{fy:04d}-06-30")

    # 4. Two-row merged header: top has year ("2026"), sub has quarter/month/YTD token
    my = _YEAR_RE.search(top) or _YEAR_RE.search(sub)
    sub_key = re.sub(r"\s*-\s*", "-", sub)
    if my and sub_key in _SUB_PERIOD_MAP:
        fy = int(my.group(1))
        fp, flow_dur, month, day = _SUB_PERIOD_MAP[sub_key]
        dur = "instant" if is_balance_sheet else flow_dur
        return _finish(fy, fp, dur, f"{fy:04d}-{month:02d}-{day:02d}")

    # 5. Date header like "30.09.2026" or "2026-09-30"
    mdot = _DOT_DATE_RE.search(combined)
    miso = _ISO_DATE_RE.search(combined)
    iso_d = ""
    if mdot:
        iso_d = f"{mdot.group(3)}-{mdot.group(2)}-{mdot.group(1)}"
    elif miso:
        iso_d = f"{miso.group(1)}-{miso.group(2)}-{miso.group(3)}"
    if iso_d:
        try:
            parsed = date.fromisoformat(iso_d)
        except ValueError:
            return None
        form_family = "annual_report" if parsed.month == fy_end_month else "quarterly_report"
        canonical = iso_date_to_fiscal_period(
            iso_d, form_family=form_family, fy_end_month=fy_end_month
        )
        if not canonical:
            return None
        fy = int(canonical[:4])
        fp = canonical[4:]
        if is_balance_sheet:
            dur = "instant"
        elif fp == "FY":
            dur = "12M"
        elif fp == "Q1":
            dur = "3M"
        elif fp == "Q2":
            dur = "6M"
        elif fp == "Q3":
            dur = "9M"
        else:
            dur = "3M"
        return _finish(fy, fp, dur, iso_d)

    # 5b. Month-Year token like "Sep-26", "Dec-25", "Jun-26"
    mmon = _MON_YY_RE.search(combined)
    if mmon:
        mon = mmon.group(1).lower()
        fy = _yr4(mmon.group(2))
        q_info = _MON_TO_QUARTER.get(mon)
        if q_info is not None:
            fp, month, day = q_info
            dur = "instant" if is_balance_sheet else ("12M" if fp == "FY" else "3M")
            return _finish(fy, fp, dur, f"{fy:04d}-{month:02d}-{day:02d}")

    # 6. Plain 4-digit year column ("2024", "2025") — ONLY when sub-header is empty
    if not sub and re.fullmatch(r"20\d{2}", top):
        fy = int(top)
        return _finish(fy, "FY", "instant" if is_balance_sheet else "12M", f"{fy:04d}-12-31")

    return None


def _is_year_int(val: object) -> bool:
    return (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(float(val))
        and 2000 <= val <= 2099
        and int(val) == val
    )


def _read_sheet_grid_with_merged_fill(
    ws: Any, *, max_rows: int = 250, max_cols: int = 40
) -> list[list[object]]:
    """Read an openpyxl worksheet into a 2D list, forward-filling merged header cells horizontally."""
    row_limit = min(ws.max_row or 0, max_rows)
    col_limit = min(ws.max_column or 0, max_cols)
    grid: list[list[object]] = []
    for r in range(1, row_limit + 1):
        grid.append([ws.cell(row=r, column=c).value for c in range(1, col_limit + 1)])

    # Forward-fill merged cells in top 10 rows (plus merged year headers anywhere in the sheet
    # for multi-section layouts like BAWAG BG T02).
    for rng in ws.merged_cells.ranges:
        if rng.min_row > row_limit:
            continue
        val = ws.cell(row=rng.min_row, column=rng.min_col).value
        if val is None:
            continue
        if rng.min_row > 10 and not re.fullmatch(r"20\d{2}", _norm_label(val)):
            continue
        for r in range(rng.min_row, min(rng.max_row, row_limit) + 1):
            for c in range(rng.min_col, min(rng.max_col, col_limit) + 1):
                grid[r - 1][c - 1] = val

    # Forward-fill lone 4-digit year headers when issuers omit formal merges,
    # ONLY when the cell directly below (r_idx + 1) is non-empty so blank spacer
    # columns between years are never filled with a phantom year.
    for r_idx in range(len(grid) - 1):
        row = grid[r_idx]
        next_row = grid[r_idx + 1]
        if not any(re.fullmatch(r"20\d{2}", _norm_label(c)) for c in row[1:]):
            continue
        # Never treat a numeric data row (containing non-year numbers) as a year header row.
        if any(
            isinstance(c, (int, float)) and not isinstance(c, bool) and not _is_year_int(c)
            for c in row[1:]
        ):
            continue
        active_year: object = None
        for c_idx in range(1, len(row)):
            cell = row[c_idx]
            norm_cell = _norm_label(cell)
            if cell is not None and norm_cell:
                active_year = cell if re.fullmatch(r"20\d{2}", norm_cell) else None
            elif active_year is not None:
                below = next_row[c_idx] if c_idx < len(next_row) else None
                if below is not None and _norm_label(below):
                    row[c_idx] = active_year
    return grid


def compute_databook_signature(xlsx_bytes: bytes) -> str:
    """Compute a stable SHA-256 layout signature of sheet names and row labels."""
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True, read_only=True)
    parts: list[str] = []
    try:
        for name in wb.sheetnames:
            ws = wb[name]
            labels: list[str] = []
            for idx, row in enumerate(ws.iter_rows(values_only=True)):
                if idx >= 80:
                    break
                if row and row[0] is not None:
                    lbl = _norm_label(row[0])
                    if lbl:
                        labels.append(lbl)
            parts.append(f"{name}:{'|'.join(labels)}")
    finally:
        wb.close()
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:24]


def infer_default_databook_mapping(xlsx_bytes: bytes) -> tuple[str, dict[str, Any]]:
    """Build a declarative mapping dict for sheets matching known corporate/bank row aliases.

    When a workbook contains a dedicated consolidated sheet (e.g. `Group`), divisional/segment
    sheets (`CC`, `PSBC`, `mBank`, etc.) are excluded so segment revenues never collide with
    group-level standardized metrics.
    """
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True, read_only=True)
    sheets_map: dict[str, dict[str, Any]] = {}
    bank_hits = 0
    try:
        has_consolidated = any(
            not _should_skip_sheet(_norm_label(name))
            and _norm_label(name) in _CONSOLIDATED_SHEET_NAMES
            for name in wb.sheetnames
        )
        for name in wb.sheetnames:
            norm_name = _norm_label(name)
            if _should_skip_sheet(norm_name):
                continue
            is_bs_sheet = "balance" in norm_name or _is_capital_sheet(norm_name)
            if has_consolidated and not is_bs_sheet and norm_name not in _CONSOLIDATED_SHEET_NAMES:
                continue
            ws = wb[name]
            row_map: dict[str, dict[str, Any]] = {}
            for idx, row in enumerate(ws.iter_rows(values_only=True)):
                if idx >= 150:
                    break
                if not row:
                    continue
                lbl = _extract_row_label(row)
                alias_hit = _lookup_default_alias(lbl)
                if alias_hit is not None:
                    mkey, mlabel, stmt, is_ratio = alias_hit
                    row_map[lbl] = {
                        "metric_key": mkey,
                        "label": mlabel,
                        "statement": stmt,
                        "is_ratio": is_ratio,
                        "sign_multiplier": 1,
                    }
                    if mkey in (
                        "net_interest_income",
                        "cet1_ratio",
                        "cet1_capital",
                        "rwa",
                        "loans_and_advances",
                    ):
                        bank_hits += 1
            # Equity disambiguation: never let "shareholders' equity" overwrite "total equity"
            if "total equity" in row_map and "shareholders' equity" in row_map:
                del row_map["shareholders' equity"]
            if row_map:
                sheets_map[name] = {
                    "is_balance_sheet": is_bs_sheet,
                    "rows": row_map,
                }
    finally:
        wb.close()
    template_kind = "bank" if bank_hits > 0 else "corporate"
    return template_kind, {"sheets": sheets_map}


def _parse_header_pair(
    top_row: list[object],
    sub_row: list[object],
    *,
    max_cols: int,
    fy_end_month: int,
    filed_date: str,
) -> dict[int, tuple[int, str, str, str]]:
    """Parse column->period tuples from a `(top_row, sub_row)` pair with flow durations."""
    # Reject numeric data rows that contain non-year numbers in data columns.
    if any(
        isinstance(c, (int, float)) and not isinstance(c, bool) and not _is_year_int(c)
        for c in top_row[1:]
    ):
        return {}
    sub_has_label = bool(_extract_row_label(sub_row)) if sub_row else False
    sub_has_non_year_nums = any(
        isinstance(c, (int, float)) and not isinstance(c, bool) and not _is_year_int(c)
        for c in sub_row[1:]
    )
    found: dict[int, tuple[int, str, str, str]] = {}
    for c_idx in range(1, max_cols):
        top_cell = top_row[c_idx] if c_idx < len(top_row) else None
        sub_cell = sub_row[c_idx] if c_idx < len(sub_row) else None
        top_val = "" if top_cell is None else str(top_cell)
        if sub_cell is None or sub_has_non_year_nums:
            sub_val = ""
        elif isinstance(sub_cell, (int, float)) and not isinstance(sub_cell, bool):
            sub_val = str(sub_cell) if (_is_year_int(sub_cell) and not sub_has_label) else ""
        else:
            sub_val = str(sub_cell)
        parsed = parse_period_column_header(
            top_val,
            sub_val,
            is_balance_sheet=False,
            fy_end_month=fy_end_month,
            filed_date=filed_date,
        )
        if parsed is not None:
            found[c_idx] = parsed
    return found


def _is_unit_or_period_label(norm_text: str) -> bool:
    if not norm_text:
        return True
    if any(tok in norm_text for tok in _UNIT_NOISE_TOKENS):
        return True
    if re.fullmatch(r"20\d{2}", norm_text):
        return True
    return False


_NON_REPORTED_SUBHEADER_TOKENS = (
    "change",
    "chng",
    "chg.",
    "var.",
    "delta",
    "%",
    "yoy",
    "qoq",
    " vs ",
    "adjust",
    "non-gaap",
    "non gaap",
    "pro forma",
    "pro-forma",
    "basis points",
    "bps",
)
_HIGH_NOMINAL_CURRENCIES = frozenset({"KRW", "JPY", "IDR", "VND", "CLP", "HUF", "COP"})


def _filter_non_reported_subcolumns(
    grid: list[list[object]],
    header_r_idx: int,
    col_periods: dict[int, tuple[int, str, str, str]],
) -> dict[int, tuple[int, str, str, str]]:
    """Drop '% Chng', 'Adjustments', and 'Non-GAAP Adjusted' sub-columns under merged date headers."""
    if not col_periods:
        return col_periods
    # Inspect up to 2 non-numeric rows directly below header_r_idx for GAAP vs Non-GAAP / % Chng labels
    sub_rows: list[list[object]] = []
    for offset in (1, 2):
        idx = header_r_idx + offset
        if idx >= len(grid):
            break
        row = grid[idx]
        if any(
            isinstance(c, (int, float)) and not isinstance(c, bool) and not _is_year_int(c)
            for c in row[1:]
        ):
            break
        sub_rows.append(row)
    if not sub_rows:
        return col_periods

    filtered: dict[int, tuple[int, str, str, str]] = {}
    for c_idx, pinfo in col_periods.items():
        sub_txt = " ".join(
            _norm_label(r[c_idx]) for r in sub_rows if c_idx < len(r) and r[c_idx] is not None
        ).strip()
        if sub_txt and any(tok in sub_txt for tok in _NON_REPORTED_SUBHEADER_TOKENS):
            continue
        filtered[c_idx] = pinfo
    return filtered or col_periods


def _scope_col_periods_to_group_block(
    grid: list[list[object]],
    header_r_idx: int,
    col_periods: dict[int, tuple[int, str, str, str]],
) -> dict[int, tuple[int, str, str, str]]:
    """Restrict `col_periods` to the `Group` column span when side-by-side blocks exist above it."""
    if not col_periods or header_r_idx <= 0:
        return col_periods
    for r_idx in range(header_r_idx - 1, -1, -1):
        row = grid[r_idx]
        group_start: int | None = None
        for c_idx in range(1, len(row)):
            if _norm_label(row[c_idx]) in _GROUP_BLOCK_LABELS:
                group_start = c_idx
                break
        if group_start is None:
            continue
        group_end = len(row)
        has_other_block = any(
            (lbl := _norm_label(row[c]))
            and lbl not in _GROUP_BLOCK_LABELS
            and not _is_unit_or_period_label(lbl)
            for c in range(1, group_start)
        )
        for c_idx in range(group_start + 1, len(row)):
            lbl = _norm_label(row[c_idx])
            if not lbl or lbl in _GROUP_BLOCK_LABELS:
                continue
            if not _is_unit_or_period_label(lbl):
                group_end = c_idx
                has_other_block = True
                break
        if not has_other_block:
            continue
        in_span = {c: p for c, p in col_periods.items() if group_start <= c < group_end}
        if in_span and len(in_span) < len(col_periods):
            return in_span
    return col_periods


def extract_databook_observations(
    xlsx_bytes: bytes,
    *,
    source_key: str,
    mapping: dict[str, Any],
    document_id: str = "",
    filed_date: str = "",
    fy_end_month: int = 12,
) -> list[dict[str, Any]]:
    """Deterministically read numeric cells from an `.xlsx` databook using a declarative mapping."""
    sheets_cfg = mapping.get("sheets")
    if not isinstance(sheets_cfg, dict) or not sheets_cfg:
        return []

    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True, read_only=False)
    clean_filed = sanitize_filed_date(filed_date)
    observations: list[dict[str, Any]] = []

    try:
        # Detect a workbook-level fallback currency so sheets that omit 'EUR'/'€'
        # in their top rows (e.g. a dedicated Capital/RWA tab) inherit it.
        workbook_ccy = ""
        for cand_name, cand_cfg in sheets_cfg.items():
            if isinstance(cand_cfg, dict) and cand_cfg.get("currency"):
                workbook_ccy = str(cand_cfg["currency"])
                break
            if cand_name in wb.sheetnames:
                _, _, cand_ccy = detect_sheet_scale_and_currency(
                    _read_sheet_grid_with_merged_fill(wb[cand_name])
                )
                if cand_ccy:
                    workbook_ccy = cand_ccy
                    break

        for sheet_name, cfg in sheets_cfg.items():
            if sheet_name not in wb.sheetnames or not isinstance(cfg, dict):
                continue
            rows_cfg = cfg.get("rows")
            if not isinstance(rows_cfg, dict) or not rows_cfg:
                continue
            ws = wb[sheet_name]
            grid = _read_sheet_grid_with_merged_fill(ws)
            if not grid:
                continue

            is_bs = bool(cfg.get("is_balance_sheet"))
            auto_scale, auto_dec, auto_ccy = detect_sheet_scale_and_currency(grid)
            scale = int(cfg.get("scale") or auto_scale)
            decimals = cfg.get("decimals", auto_dec)
            currency = str(cfg.get("currency") or auto_ccy or workbook_ccy)
            locator = f"section:sheet-{_slugify(sheet_name)}"

            # Locate column -> period mapping across header rows (top 12 rows)
            col_periods: dict[int, tuple[int, str, str, str]] = {}
            best_r_idx = 0
            best_score = (0, 0, 0)
            max_cols = max(len(r) for r in grid)
            for r_idx in range(min(12, len(grid))):
                top_row = grid[r_idx]
                sub_row = grid[r_idx + 1] if r_idx + 1 < len(grid) else []
                found_in_pair = _parse_header_pair(
                    top_row,
                    sub_row,
                    max_cols=max_cols,
                    fy_end_month=fy_end_month,
                    filed_date=clean_filed,
                )
                # Count distinct periods so a forward-filled year header ("2026", "2026")
                # never outscores the actual (year, quarter) header pair below it.
                distinct_periods = set(found_in_pair.values())
                specific_count = sum(1 for _fy, fp, _d, _pe in distinct_periods if fp != "FY")
                cand_score = (1 if specific_count > 0 else 0, len(distinct_periods), specific_count)
                if cand_score > best_score:
                    col_periods = found_in_pair
                    best_r_idx = r_idx
                    best_score = cand_score

            if not col_periods:
                continue

            col_periods = _scope_col_periods_to_group_block(grid, best_r_idx, col_periods)
            col_periods = _filter_non_reported_subcolumns(grid, best_r_idx, col_periods)

            # Extract mapped rows deterministically from raw numeric cells
            norm_rows_cfg = {
                _clean_row_label(k): v for k, v in rows_cfg.items() if isinstance(v, dict)
            }
            tolerant_rows_cfg = {_normalize_alias_key(k): v for k, v in norm_rows_cfg.items()}
            has_total_equity = "total equity" in norm_rows_cfg and any(
                _extract_row_label(r) == "total equity" for r in grid
            )
            active_col_periods = col_periods
            sheet_obs: list[dict[str, Any]] = []
            for r_idx, row in enumerate(grid):
                if not row:
                    continue
                row_lbl = _extract_row_label(row)
                spec = norm_rows_cfg.get(row_lbl) or tolerant_rows_cfg.get(
                    _normalize_alias_key(row_lbl)
                )
                if spec is None:
                    # Vertical section re-headers (e.g. BAWAG BG T02 lower table with different columns)
                    if r_idx > best_r_idx:
                        next_row = grid[r_idx + 1] if r_idx + 1 < len(grid) else []
                        cand_periods = _parse_header_pair(
                            row,
                            next_row,
                            max_cols=max_cols,
                            fy_end_month=fy_end_month,
                            filed_date=clean_filed,
                        )
                        if len(set(cand_periods.values())) >= 2:
                            active_col_periods = _filter_non_reported_subcolumns(
                                grid,
                                r_idx,
                                _scope_col_periods_to_group_block(grid, r_idx, cand_periods),
                            )
                    continue
                if has_total_equity and row_lbl == "shareholders' equity":
                    continue
                mkey = str(spec.get("metric_key") or "")
                stmt = str(spec.get("statement") or "pnl")
                mlabel = str(spec.get("label") or row_lbl or mkey)
                is_ratio = bool(spec.get("is_ratio"))
                sign_mult = float(spec.get("sign_multiplier") or 1.0)
                if not mkey:
                    continue
                is_flow = stmt in ("pnl", "cf")

                for c_idx, (fy, fp, dur, pe) in active_col_periods.items():
                    if c_idx >= len(row):
                        continue
                    cell_val = row[c_idx]
                    if isinstance(cell_val, bool) or not isinstance(cell_val, (int, float)):
                        continue
                    num = float(cell_val) * sign_mult
                    if not math.isfinite(num):
                        continue
                    if is_ratio:
                        # Normalize percentage-point ratios (e.g. 16.34 -> 0.1634) to decimal
                        final_val = num / 100.0 if 1.0 < abs(num) <= 100.0 else num
                    else:
                        final_val = num * scale
                    mspec = BANK_SPEC_BY_KEY.get(mkey)
                    if is_flow:
                        obs_dur = dur
                    elif stmt == "bs" or (
                        stmt == "capital"
                        and (not is_ratio or (mspec is not None and not mspec.is_flow))
                    ):
                        obs_dur = "instant"
                    else:
                        obs_dur = "instant" if is_bs else dur
                    sheet_obs.append(
                        {
                            "source_key": source_key,
                            "statement": stmt,
                            "metric_key": mkey,
                            "label": mlabel,
                            "fiscal_year": fy,
                            "fiscal_period": fp,
                            "period_end": pe,
                            "duration": obs_dur,
                            "basis": "reported",
                            "value": final_val,
                            "currency": "ratio" if is_ratio else currency,
                            "scale": 1,
                            "decimals": None if is_ratio else decimals,
                            "document_id": document_id,
                            "locator": locator,
                            "tier": 2,
                            "source_method": "databook_xlsx",
                            "concept": f"databook:{sheet_name}:{row_lbl}",
                            "verification_status": "verified",
                            "filed_date": clean_filed,
                        }
                    )
            _calibrate_capital_sheet_scales(sheet_obs, base_scale=scale)
            observations.extend(sheet_obs)
    finally:
        wb.close()

    return observations


def _calibrate_capital_sheet_scales(sheet_obs: list[dict[str, Any]], *, base_scale: int) -> None:
    """Self-calibrate monetary scales on Balance Sheet, P&L, and Capital sheets.

    Handles European bank databooks that label a sheet 'Balance Sheet, bn' or 'Capital, bn'
    while storing raw cell floats in millions or thousands (formatted visually in Excel),
    plus mixed-row Capital sheets using `cet1_capital / rwa ≈ cet1_ratio`.
    """
    if not sheet_obs:
        return

    # 0. Sheet-wide magnitude guard for BS/P&L sheets over-scaled by a 'bn' header over raw €m/€k:
    # No single non-KRW/JPY issuer has BS/P&L monetary lines > 5 trillion base currency units.
    if base_scale >= 1_000:
        bs_pnl_monetary = [
            obs
            for obs in sheet_obs
            if obs.get("statement") in ("bs", "pnl")
            and str(obs.get("currency") or "").upper() not in ("RATIO", "SHARES", "%")
            and str(obs.get("currency") or "").upper() not in _HIGH_NOMINAL_CURRENCIES
        ]
        if bs_pnl_monetary:
            max_abs = max(abs(float(o["value"])) for o in bs_pnl_monetary)
            step_down = 1.0
            while max_abs / step_down > 5_000_000_000_000.0 and base_scale / step_down >= 1_000:
                step_down *= 1_000.0
            if step_down > 1.0:
                for o in bs_pnl_monetary:
                    o["value"] = float(o["value"]) / step_down

    # Group by (fiscal_year, fiscal_period)
    by_period: dict[tuple[int, str], dict[str, dict[str, Any]]] = {}
    for obs in sheet_obs:
        mk = str(obs.get("metric_key") or "")
        if mk in ("cet1_capital", "rwa", "cet1_ratio", "tier1_capital", "tier1_ratio"):
            by_period.setdefault((int(obs["fiscal_year"]), str(obs["fiscal_period"])), {})[mk] = obs

    # 1. Magnitude guard: if a 'bn' sheet header multiplied raw €m/€k cells into > 5T, step down by 1e3
    for obs in sheet_obs:
        mk = str(obs.get("metric_key") or "")
        if mk not in ("cet1_capital", "rwa", "tier1_capital", "foreseeable_distributions"):
            continue
        val = float(obs["value"])
        while abs(val) > 5_000_000_000_000.0 and base_scale >= 1_000:
            val /= 1_000.0
        obs["value"] = val

    # 2. Cross-check cet1_capital / rwa against cet1_ratio and fix 10^3 / 10^6 mixed-row scale mismatch
    for p_map in by_period.values():
        c_obs = p_map.get("cet1_capital")
        r_obs = p_map.get("rwa")
        rat_obs = p_map.get("cet1_ratio")
        if c_obs is None or r_obs is None or rat_obs is None:
            continue
        c_val = float(c_obs["value"])
        r_val = float(r_obs["value"])
        rat_val = float(rat_obs["value"])
        if c_val <= 0 or r_val <= 0 or not (0.01 <= rat_val <= 1.0):
            continue
        if abs((c_val / r_val) - rat_val) <= 0.005:
            continue
        # Try adjusting rwa by 10^k (most common: RWA in €k while CET1 in €m -> r_val / 1000)
        for factor in (1e-3, 1e3, 1e-6, 1e6):
            cand_r = r_val * factor
            if 1e7 <= cand_r <= 5e12 and abs((c_val / cand_r) - rat_val) <= 0.003:
                r_obs["value"] = cand_r
                break
        else:
            for factor in (1e-3, 1e3, 1e-6, 1e6):
                cand_c = c_val * factor
                if 1e6 <= cand_c <= 1e12 and abs((cand_c / r_val) - rat_val) <= 0.003:
                    c_obs["value"] = cand_c
                    break
