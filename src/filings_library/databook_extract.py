"""Tier 2 declarative Excel databook extractor (openpyxl with merged-header forward-fill)."""

from __future__ import annotations

import hashlib
import io
import math
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import openpyxl

from filings_library.databook_layout import (
    SheetScope,
    classify_sheet_scope,
    duration_from_context,
    format_display_divisor,
    format_is_percent,
    is_change_header,
    unit_in_text,
)
from filings_library.financials import BANK_SPEC_BY_KEY, sanitize_filed_date
from filings_library.periods import iso_date_to_fiscal_period, normalize_fiscal_period

# Bump whenever extraction output can change; stored rows from older versions are rebuilt on sync.
DATABOOK_EXTRACTOR_VERSION = "databook-obs-6"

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
_MON_NAME_RE = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b", re.IGNORECASE
)
_MON_DAY_RE = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})\b(?!\s*\d)",
    re.IGNORECASE,
)
_DAY_MON_RE = re.compile(
    r"\b(\d{1,2})\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b", re.IGNORECASE
)
_MONTH_NUMBER = {
    name: idx
    for idx, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1
    )
}
_DOT_DATE_RE = re.compile(r"\b(\d{2})\.(\d{2})\.(20\d{2})\b")
_ISO_DATE_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
_BARE_PERIOD_RE = re.compile(r"\b(Q[1-4]|[1-4]Q|H1|1H|6M|9M)\b", re.IGNORECASE)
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
    "common equity tier i phased-in ratio": (
        "cet1_ratio",
        "CET1 Ratio (phased in)",
        "capital",
        True,
    ),
    "common equity tier i fully implemented ratio": (
        "cet1_ratio",
        "CET1 Ratio (fully implemented)",
        "capital",
        True,
    ),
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


# Only units and acronyms of the same name may be dropped: "(adjusted)" or "(average)" is a
# different figure.
_NEUTRAL_PARENS_RE = re.compile(
    r"\s*\((?:[€£$]\s*(?:bn|mn|m|k)|(?:eur|gbp|usd)\s*(?:bn|mn|m|k)|rwas?|cet\s?1|nii|npls?|npes?"
    r"|lcr|nsfr|llps?)\)"
)


def _lookup_default_alias(lbl: str) -> tuple[str, str, str, bool] | None:
    for candidate in (lbl, _NEUTRAL_PARENS_RE.sub("", lbl).strip()):
        hit = DEFAULT_DATABOOK_ROW_ALIASES.get(candidate) or _NORMALIZED_DEFAULT_ALIASES.get(
            _normalize_alias_key(candidate)
        )
        if hit is not None:
            return hit
    return None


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


_CANONICAL_PERIOD_RE = re.compile(r"^(20\d{2})(FY|Q[1-4]|H[12])$")
_PERIOD_ELAPSED_MONTHS = {"Q1": 3, "Q2": 6, "H1": 6, "Q3": 9, "Q4": 12, "H2": 12, "FY": 12}


def _canonical_period_end(period: str, fy_end_month: int) -> date | None:
    """Nominal end date of a canonical fiscal period such as `2026Q3`."""
    match = _CANONICAL_PERIOD_RE.match(period.strip().upper())
    if match is None:
        return None
    months_before_year_end = 12 - _PERIOD_ELAPSED_MONTHS[match.group(2)]
    year, month = int(match.group(1)), fy_end_month - months_before_year_end
    if month <= 0:
        year, month = year - 1, month + 12
    following = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return following - timedelta(days=1)


def _max_allowed_period_end(
    filed_date: str = "", *, document_period: str = "", fy_end_month: int = 12
) -> date:
    """Latest period a document can report: never after today, its filing, or its own period."""
    cutoff = date.today()
    clean_fd = sanitize_filed_date(filed_date)
    if clean_fd:
        try:
            # Allow nominal quarter ends for 52/53-week filers that report a few days early.
            cutoff = min(cutoff, date.fromisoformat(clean_fd) + timedelta(days=5))
        except ValueError:
            pass
    own_period = _canonical_period_end(document_period, fy_end_month)
    if own_period is not None:
        cutoff = min(cutoff, own_period + timedelta(days=7))
    return cutoff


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

    scale = next(
        (
            found
            for row in grid[:12]
            for cell in row
            if cell is not None and (found := unit_in_text(_norm_label(cell))) is not None
        ),
        None,
    )
    if scale is not None:
        return scale, {1_000_000_000: -9, 1_000_000: -6, 1_000: -3}[scale], currency
    return 1, None, currency


def _month_and_day(text: str) -> tuple[int, int] | None:
    """Read "Jun 30," or "30 June"; never the year of "June 2026" as a day."""
    match = _MON_DAY_RE.search(text)
    if match is not None:
        return _MONTH_NUMBER[match.group(1).lower()[:3]], int(match.group(2))
    match = _DAY_MON_RE.search(text)
    if match is not None:
        return _MONTH_NUMBER[match.group(2).lower()[:3]], int(match.group(1))
    return None


def parse_period_column_header(
    top_header: str,
    sub_header: str = "",
    *,
    is_balance_sheet: bool = False,
    fy_end_month: int = 12,
    filed_date: str = "",
    context: str = "",
    max_period_end: date | None = None,
) -> tuple[int, str, str, str] | None:
    """Parse `(fiscal_year, fiscal_period, duration, period_end)` from 1-2 header rows.

    `context` is the caption printed above the column ("Three months ended June 30,").
    """
    top = _clean_period_text(top_header)
    sub = _clean_period_text(sub_header)
    combined = f"{top} {sub}".strip()
    if not combined or is_change_header(combined):
        return None

    max_pe = max_period_end or _max_allowed_period_end(filed_date)
    months = duration_from_context(f"{context} {combined}")

    def _fiscal(fy: int, fp: str, dur: str) -> tuple[int, str, str, str] | None:
        """An issuer's own "Q1 2026" ends relative to its fiscal year, not the calendar."""
        end = _canonical_period_end(f"{fy}{fp}", fy_end_month)
        if end is None:
            return None
        return _finish(fy, fp, "instant" if is_balance_sheet else dur, end.isoformat())

    def _month_end(year: int, month: int, day: int) -> tuple[int, str, str, str] | None:
        """ "Sep-25" is a calendar month; which fiscal quarter it closes depends on the issuer."""
        iso_d = f"{year:04d}-{month:02d}-{day:02d}"
        is_year_end = month == fy_end_month
        canonical = iso_date_to_fiscal_period(
            iso_d,
            form_family="annual_report" if is_year_end else "quarterly_report",
            fy_end_month=fy_end_month,
        )
        if not canonical:
            return None
        dur = "instant" if is_balance_sheet else "12M" if is_year_end else "3M"
        return _finish(int(canonical[:4]), canonical[4:], dur, iso_d)

    def _dated(iso_d: str, *, require_duration: bool) -> tuple[int, str, str, str] | None:
        """Classify an explicit period-end date using the caption's duration when present."""
        try:
            parsed = date.fromisoformat(iso_d)
        except ValueError:
            return None
        month = parsed.month if parsed.day > 7 else (parsed.month - 2) % 12 + 1
        is_year_end = month == fy_end_month and months in (None, 12)
        canonical = iso_date_to_fiscal_period(
            iso_d,
            form_family="annual_report" if is_year_end else "quarterly_report",
            fy_end_month=fy_end_month,
        )
        if not canonical:
            return None
        fy, fp = int(canonical[:4]), canonical[4:]
        if months not in (None, 3, _PERIOD_ELAPSED_MONTHS.get(fp)):
            return None  # e.g. twelve months ending at a mid-year date is not a fiscal period
        if is_balance_sheet:
            dur = "instant"
        elif months is not None:
            dur = f"{months}M"
        elif require_duration:
            dur = "unknown"
        else:
            dur = {"FY": "12M", "Q1": "3M", "Q2": "6M", "Q3": "9M"}.get(fp, "3M")
        return _finish(fy, fp, dur, iso_d)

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
        return _fiscal(fy, f"Q{q}", "3M")

    # 2a. "FY2026" above "Q1", or "Q1 FY2026" in one cell: the narrower label names the column.
    sub_key = re.sub(r"\s*-\s*", "-", sub)
    narrow = _SUB_PERIOD_MAP.get(sub_key)
    mfy = _FY_TOKEN_RE.search(top)
    inside = _BARE_PERIOD_RE.search(_FY_TOKEN_RE.sub(" ", combined)) if mfy else None
    if mfy and inside is not None:
        narrow = _SUB_PERIOD_MAP.get(inside.group(1).lower())
        sub_key = ""
    if mfy and narrow is not None and narrow[0] != "FY" and not _MON_NAME_RE.fullmatch(sub_key):
        return _fiscal(_yr4(mfy.group(1)), narrow[0], narrow[1])

    # 2. Explicit FY token like "FY2025", "FY25"
    mfy = _FY_TOKEN_RE.search(combined)
    if mfy:
        fy = _yr4(mfy.group(1))
        return _fiscal(fy, "FY", "12M")

    # 3. Explicit H1/H2 token
    mh = _H_TOKEN_RE.search(combined)
    if mh:
        h = mh.group(1) or mh.group(2)
        fy = _yr4(mh.group(3))
        return _fiscal(fy, f"H{h}", "6M")

    # 3b. Explicit 9M / 6M token like "9M26", "9M 2026", "6M26", "6M 2026"
    mnm = _NM_TOKEN_RE.search(combined)
    if mnm:
        fy = _yr4(mnm.group(2))
        if mnm.group(1) == "9":
            return _fiscal(fy, "Q3", "9M")
        return _fiscal(fy, "H1", "6M")

    # 4. Two-row merged header: top has year ("2026"), sub has quarter/month/YTD token
    my = _YEAR_RE.search(top) or _YEAR_RE.search(sub)
    if my and sub_key in _SUB_PERIOD_MAP:
        fy = int(my.group(1))
        fp, flow_dur, month, day = _SUB_PERIOD_MAP[sub_key]
        if _MON_NAME_RE.fullmatch(sub_key) is None:
            return _fiscal(fy, fp, flow_dur)
        return _month_end(fy, month, day)

    # 5. Date header like "30.09.2026" or "2026-09-30"
    mdot = _DOT_DATE_RE.search(combined)
    miso = _ISO_DATE_RE.search(combined)
    iso_d = ""
    if mdot:
        iso_d = f"{mdot.group(3)}-{mdot.group(2)}-{mdot.group(1)}"
    elif miso:
        iso_d = f"{miso.group(1)}-{miso.group(2)}-{miso.group(3)}"
    if iso_d:
        return _dated(iso_d, require_duration=False)

    # 5a. "Jun 30," over "2025", or "Three months ended May 31," over "2026"
    month_day = _month_and_day(combined) or _month_and_day(_clean_period_text(context))
    myear = _YEAR_RE.search(combined)
    if month_day and myear:
        return _dated(
            f"{int(myear.group(1)):04d}-{month_day[0]:02d}-{month_day[1]:02d}",
            require_duration=True,
        )

    # 5b. Month-Year token like "Sep-26", "Dec-25", "Jun-26"
    mmon = _MON_YY_RE.search(combined)
    if mmon:
        mon = mmon.group(1).lower()
        fy = _yr4(mmon.group(2))
        q_info = _MON_TO_QUARTER.get(mon)
        if q_info is not None:
            _fp, month, day = q_info
            return _month_end(fy, month, day)

    # 6. Plain 4-digit year column ("2024", "2025") — ONLY when sub-header is empty
    if not sub and re.fullmatch(r"20\d{2}", top):
        fy = int(top)
        if months in (3, 6, 9) and "ytd" not in context:
            return None  # "Three months ended" over a bare year does not say which quarter.
        if months in (3, 6, 9):
            # "Annually (ytd - 3M)" over "2026" is the year to date, not the year.
            fp = {3: "Q1", 6: "H1", 9: "Q3"}[months]
            end = _canonical_period_end(f"{fy}{fp}", fy_end_month)
            dur = "instant" if is_balance_sheet else f"{months}M"
            return _finish(fy, fp, dur, end.isoformat()) if end is not None else None
        if _MON_NAME_RE.search(_clean_period_text(context)):
            return None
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


def load_databook(xlsx_bytes: bytes) -> openpyxl.Workbook:
    """Parse a workbook once; every function below also accepts the parsed workbook."""
    return openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True, read_only=False)


@contextmanager
def _opened(source: bytes | openpyxl.Workbook) -> Iterator[openpyxl.Workbook]:
    """Yield a workbook, closing it only when it was opened here."""
    if isinstance(source, openpyxl.Workbook):
        yield source
        return
    wb = load_databook(source)
    try:
        yield wb
    finally:
        wb.close()


def compute_databook_signature(xlsx: bytes | openpyxl.Workbook) -> str:
    """Compute a stable SHA-256 layout signature of sheet names and row labels."""
    # A new extractor may map rows differently, so cached mappings never outlive their version.
    parts: list[str] = [DATABOOK_EXTRACTOR_VERSION]
    with _opened(xlsx) as wb:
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
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:24]


def infer_default_databook_mapping(
    xlsx: bytes | openpyxl.Workbook,
) -> tuple[str, dict[str, Any]]:
    """Build a declarative mapping dict for sheets matching known corporate/bank row aliases.

    When a workbook contains a dedicated consolidated sheet (e.g. `Group`), divisional/segment
    sheets (`CC`, `PSBC`, `mBank`, etc.) are excluded so segment revenues never collide with
    group-level standardized metrics.
    """
    sheets_map: dict[str, dict[str, Any]] = {}
    bank_hits = 0
    with _opened(xlsx) as wb:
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
    template_kind = "bank" if bank_hits > 0 else "corporate"
    return template_kind, {"sheets": sheets_map}


def _parse_header_pair(
    top_row: list[object],
    sub_row: list[object],
    *,
    max_cols: int,
    fy_end_month: int,
    filed_date: str,
    captions: dict[int, str] | None = None,
    max_period_end: date | None = None,
) -> dict[int, tuple[int, str, str, str]]:
    """Parse column->period tuples from a `(top_row, sub_row)` pair with flow durations."""
    # Under a "Jun 30," row the years sit beside the unit caption, so an all-year row is a header.
    sub_years = [c for c in sub_row[1:] if _is_year_int(c)] if sub_row else []
    sub_is_year_row = len(sub_years) >= 2 and any(
        _MON_DAY_RE.search(_clean_period_text(str(c))) for c in top_row[1:] if isinstance(c, str)
    )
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
            sub_val = (
                str(sub_cell)
                if (_is_year_int(sub_cell) and (sub_is_year_row or not sub_has_label))
                else ""
            )
        else:
            sub_val = str(sub_cell)
        parsed = parse_period_column_header(
            top_val,
            sub_val,
            is_balance_sheet=False,
            fy_end_month=fy_end_month,
            filed_date=filed_date,
            context=(captions or {}).get(c_idx, ""),
            max_period_end=max_period_end,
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
        if sub_txt and (
            is_change_header(sub_txt)
            or any(tok in sub_txt for tok in _NON_REPORTED_SUBHEADER_TOKENS)
        ):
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


@dataclass
class _Series:
    """One metric row (within one header block) of one sheet."""

    sheet: str
    scope: SheetScope
    order: tuple[int, int]
    metric_key: str
    label: str
    row_label: str
    statement: str
    is_ratio: bool
    unit_known: bool
    unit: int = 1
    values: dict[tuple[int, str, str], tuple[float, str]] = field(default_factory=dict)

    @property
    def magnitude(self) -> float:
        return max((abs(v) for v, _pe in self.values.values()), default=0.0)


def _column_captions(grid: list[list[object]], header_r_idx: int, max_cols: int) -> dict[int, str]:
    """Join the captions printed above each header column (up to four rows up).

    Issuers often type "Three months ended" once over several unmerged columns, so a duration
    caption also applies to the blank cells to its right.
    """
    captions: dict[int, list[str]] = {}
    for r_idx in range(max(0, header_r_idx - 4), header_r_idx):
        row = grid[r_idx]
        carried = ""
        for c_idx in range(1, max_cols):
            text = _norm_label(row[c_idx]) if c_idx < len(row) else ""
            if text:
                carried = text if duration_from_context(text) is not None else ""
            if text or carried:
                captions.setdefault(c_idx, []).append(text or carried)
    return {c_idx: " ".join(parts) for c_idx, parts in captions.items()}


def _first_unit(row: Sequence[object]) -> int | None:
    units = (unit_in_text(_norm_label(c)) for c in row if isinstance(c, str))
    return next((u for u in units if u is not None), None)


def _workbook_unit(wb: openpyxl.Workbook, largest_value: float) -> int | None:
    """Unit most sheets of the workbook state, when it makes `largest_value` a plausible size."""
    votes: dict[int, int] = {}
    for ws in wb.worksheets:
        for row in ws.iter_rows(max_row=30, values_only=True):
            unit = _first_unit(row)
            if unit is not None:
                votes[unit] = votes.get(unit, 0) + 1
                break
    if not votes:
        return None
    unit = max(votes, key=lambda u: votes[u])
    return unit if 1e8 <= largest_value * unit <= 1e13 else None


def _largest_number(grid: list[list[object]]) -> float:
    numbers = (abs(float(c)) for row in grid for c in row if isinstance(c, float | int))
    return max((n for n in numbers if math.isfinite(n)), default=0.0)


def sheet_scale(ws: Any, grid: list[list[object]]) -> int:
    """Unit of the stored values of a one-table sheet: its caption, corrected for display scaling."""
    caption, _decimals, _currency = detect_sheet_scale_and_currency(grid)
    if caption == 1:
        caption = _workbook_unit(ws.parent, _largest_number(grid)) or 1
    divisors: dict[int, int] = {}
    for r_idx, row in enumerate(grid):
        for c_idx, value in enumerate(row):
            if isinstance(value, float | int) and abs(value) >= 1_000 and not _is_year_int(value):
                found = format_display_divisor(ws.cell(r_idx + 1, c_idx + 1).number_format)
                divisors[found] = divisors.get(found, 0) + 1
    usual = max(divisors, key=lambda d: divisors[d]) if divisors else 1
    return max(1, caption // usual)


def _row_scales(grid: list[list[object]]) -> list[int | None]:
    """Resolve the monetary unit of every row from the nearest applicable unit caption.

    A caption on a row without numbers ("Balance sheet, in € bn", or a row of "£bn" cells)
    applies until the next one; a caption inside a data row's own label applies to that row.
    """
    active: int | None = None
    for row in grid[:12]:
        active = active or _first_unit(row)
    scales: list[int | None] = []
    for row in grid:
        has_numbers = any(
            isinstance(c, (int, float)) and not isinstance(c, bool) and not _is_year_int(c)
            for c in row[1:]
        )
        own = _first_unit(row)
        if own is not None and not has_numbers:
            active = own
        scales.append(own if own is not None and has_numbers else active)
    return scales


# Within one table, the line that states the metric best, whatever order the issuer prints it in.
_PREFERRED_ROW_RE: dict[str, re.Pattern[str]] = {
    "net_income": re.compile(r"attributable|^group net income"),
}
_TOTAL_ROW_RE = re.compile(r"^total\b")


def _is_preferred_row(metric_key: str, row_label: str) -> bool:
    return bool(_PREFERRED_ROW_RE.get(metric_key, _TOTAL_ROW_RE).search(row_label))


_PERCENT_POINT_THRESHOLD: dict[str, float] = {
    # Ratios that legitimately exceed 100%; stored either as 1.43 or as 143.
    "lcr": 10.0,
    "nsfr": 10.0,
    "npl_coverage_ratio": 5.0,
    "cost_to_income": 2.5,
    # 0.85 can only be 0.85%: a bank with 85% bad loans does not publish a databook.
    "npl_ratio": 0.35,
    "cost_of_risk": 0.05,
}
# Below these values a ratio cannot be meant literally as percentage points.
_SMALLEST_RATIO: dict[str, float] = {
    "npl_ratio": 0.0002,
    "cost_of_risk": 0.0001,
    "cost_to_income": 0.05,
    "cet1_ratio": 0.03,
    "tier1_ratio": 0.03,
    "total_capital_ratio": 0.03,
    "lcr": 0.5,
    "nsfr": 0.5,
    "npl_coverage_ratio": 0.05,
}


def _ratio_gap(a: float, b: float) -> float:
    return abs(math.log(a / b)) if a > 0 and b > 0 else math.inf


def _normalize_ratio_row(
    metric_key: str, row_label: str, cells: list[tuple[tuple[int, str, str, str], float, object]]
) -> list[float]:
    """Convert one ratio row to decimals, deciding the convention once for the whole row."""
    values = [value for _period, value, _fmt in cells]
    if not values:
        return []
    if "bps" in row_label or "basis point" in row_label:
        return [v / 10_000.0 for v in values]
    # Cells Excel displays as a percentage are decimals already; decide the rest together, so
    # that 0.9 next to 1.3 in a percentage-point row is read as 0.9%, not 90%.
    plain = [abs(v) for _period, v, fmt in cells if not format_is_percent(fmt)]
    threshold = _PERCENT_POINT_THRESHOLD.get(metric_key, 1.0)
    in_points = bool(plain) and (
        max(plain) > threshold
        or any('%"' in str(fmt) or "\\%" in str(fmt) for _period, _v, fmt in cells)
    )
    shown = [abs(v) for _period, v, fmt in cells if format_is_percent(fmt) and v]
    if shown and any(plain):
        # Neighbours that Excel shows as percentages settle what the plain cells mean.
        usual = sorted(shown)[len(shown) // 2]
        in_points = _ratio_gap(max(plain) / 100.0, usual) < _ratio_gap(max(plain), usual)
    elif plain and not in_points and "%" in row_label:
        # "(%)" on a plain number means points, unless that would be impossibly small.
        in_points = max(plain) / 100.0 >= _SMALLEST_RATIO.get(metric_key, 0.01)
    return [
        v / 100.0 if in_points and not format_is_percent(fmt) else v for _period, v, fmt in cells
    ]


def _is_period_row(row: Sequence[object], periods: Mapping[int, Any]) -> bool:
    """A single-period header: every filled cell beside the caption names a period."""
    filled = [i for i, c in enumerate(row) if i > 0 and c is not None and _norm_label(c)]
    return bool(filled) and all(i in periods for i in filled)


# A separate column may qualify the line ("Net income" | "adjusted").
_QUALIFIER_RE = re.compile(
    r"\b(?:adjusted|underlying|average|pro[\s-]?forma|non-?gaap|normali[sz]ed|excluding|excl)\b"
)


def _is_qualified(row: Sequence[object], first_figure_col: int) -> bool:
    texts = [_norm_label(c) for c in row[:first_figure_col] if isinstance(c, str)]
    return any(_QUALIFIER_RE.search(t) for t in texts[1:])


_AGREEMENT_TOLERANCE = 0.03


def _agreement(
    series: _Series, reference: Mapping[tuple[int, str, str], Sequence[float]]
) -> tuple[int, int]:
    """Return `(agreeing, compared)` slots between a series and reference values."""
    agreeing = compared = 0
    for slot, (value, _pe) in series.values.items():
        refs = reference.get(slot)
        if refs is None and slot[1] == "Q4" and slot[2] == "instant":
            refs = reference.get((slot[0], "FY", "instant"))
        if not refs:
            continue
        compared += 1
        if any(
            abs(abs(value) - abs(ref)) <= _AGREEMENT_TOLERANCE * max(abs(ref), 1e-9) for ref in refs
        ):
            agreeing += 1
    return agreeing, compared


def _typical_distance(
    series: _Series, reference: Mapping[tuple[int, str, str], Sequence[float]]
) -> float:
    """Median multiplicative distance between a series and its reference values."""
    distances = sorted(
        min(max(abs(value / ref), abs(ref / value)) if value and ref else math.inf for ref in refs)
        for slot, (value, _pe) in series.values.items()
        if (refs := reference.get(slot))
    )
    return distances[len(distances) // 2] if distances else 1.0


def _apply_anchor_unit(
    series: list[_Series],
    anchors: Mapping[str, Mapping[tuple[int, str, str], Sequence[float]]],
) -> None:
    """Resolve sheets without a unit caption from the size of the issuer's filed figures.

    Candidate units are 1000x apart, so comparing annualized rows with filed annual figures
    identifies at most one. At least two metrics must agree and none may contradict.
    """
    annual: dict[str, list[float]] = {}
    for metric_key, slots in anchors.items():
        sizes = [abs(v) for (_fy, fp, _d), vals in slots.items() if fp == "FY" for v in vals if v]
        if sizes:
            annual[metric_key] = sizes
    by_sheet: dict[str, list[_Series]] = {}
    for item in series:
        if not item.unit_known and item.metric_key in annual:
            by_sheet.setdefault(item.sheet, []).append(item)
    for sheet, items in by_sheet.items():
        votes: dict[int, set[str]] = {}
        for item in items:
            reference = sorted(annual[item.metric_key])[len(annual[item.metric_key]) // 2]
            annualized = sorted(
                abs(value) * {"3M": 4.0, "6M": 2.0, "9M": 4 / 3}.get(dur, 1.0)
                for (_fy, _fp, dur), (value, _pe) in item.values.items()
            )
            typical = annualized[len(annualized) // 2]
            for factor in (1, 1_000, 1_000_000, 1_000_000_000):
                if typical and 0.05 <= typical * factor / reference <= 20.0:
                    votes.setdefault(factor, set()).add(item.metric_key)
        if len(votes) != 1:
            continue
        factor, metrics = next(iter(votes.items()))
        if len(metrics) < 2:
            continue
        for item in series:
            if item.sheet == sheet and not item.unit_known:
                item.values = {k: (v * factor, pe) for k, (v, pe) in item.values.items()}
                item.unit_known, item.unit = True, factor


def _select_group_series(
    candidates: list[_Series],
    reference: Mapping[tuple[int, str, str], Sequence[float]],
) -> list[_Series]:
    """Order the series that describe the group for one metric; divisions are never returned.

    A series that matches filed figures wins, then an explicitly group-level sheet, then the
    largest one (a division cannot exceed its group). Further sheets may only add periods when
    they agree with the chosen series, or are group-level and have nothing to compare.
    """
    eligible: list[tuple[tuple[int, int, float, int, int, int], _Series]] = []
    for item in candidates:
        if item.scope == "segment" or not item.values:
            continue
        agreeing, compared = _agreement(item, reference)
        # An explicit group sheet may use its own definition; only a figure of another order of
        # magnitude disqualifies it. A sheet that does not say what it covers gets no such credit.
        if compared and not agreeing:
            tolerated = item.scope == "group" and _typical_distance(item, reference) < 5.0
            anchor_rank = 1 if tolerated else 0
        else:
            anchor_rank = 1
        # One close year is no proof that a country sheet is the group, so agreement only
        # decides between sheets that claim the same scope.
        scope_rank = 2 * int(item.scope == "group") + int(bool(agreeing))
        eligible.append(
            (
                (
                    anchor_rank,
                    scope_rank,
                    0.0 if item.is_ratio or item.scope == "group" else item.magnitude,
                    # A table in millions is more precise than a summary rounded to billions.
                    -item.unit,
                    -item.order[0],
                    -item.order[1],
                ),
                item,
            )
        )
    if not eligible:
        return []
    eligible.sort(key=lambda pair: pair[0], reverse=True)
    chosen = [eligible[0][1]]
    covered: dict[tuple[int, str, str], list[float]] = {
        slot: [value] for slot, (value, _pe) in chosen[0].values.items()
    }
    for rank, item in eligible[1:]:
        agreeing, compared = _agreement(item, covered)
        if compared and agreeing * 2 < compared:
            continue
        if not compared and (rank[0] == 0 or item.scope != "group"):
            continue
        chosen.append(item)
        for slot, (value, _pe) in item.values.items():
            covered.setdefault(slot, []).append(value)
    return chosen


def _metric_basis(metric_key: str, label: str) -> str:
    if metric_key == "cet1_ratio":
        if re.search(r"fully (implemented|loaded)", label):
            return "fully_implemented"
        if re.search(r"phase[d -]*in|transitional", label):
            return "phased_in"
    return "reported"


def _sheet_series(
    ws: Any,
    *,
    sheet_order: int,
    cfg: Mapping[str, Any],
    fy_end_month: int,
    filed_date: str,
    max_period_end: date,
) -> list[_Series]:
    """Read every mapped metric row of one sheet into candidate series."""
    rows_cfg = cfg.get("rows")
    if not isinstance(rows_cfg, dict) or not rows_cfg:
        return []
    grid = _read_sheet_grid_with_merged_fill(ws)
    if not grid:
        return []
    max_cols = max(len(r) for r in grid)
    norm_rows_cfg = {_clean_row_label(k): v for k, v in rows_cfg.items() if isinstance(v, dict)}
    tolerant_rows_cfg = {_normalize_alias_key(k): v for k, v in norm_rows_cfg.items()}

    def _mapped_spec(row: list[object]) -> dict[str, Any] | None:
        label = _extract_row_label(row)
        return norm_rows_cfg.get(label) or tolerant_rows_cfg.get(_normalize_alias_key(label))

    def _headers(r_idx: int) -> dict[int, tuple[int, str, str, str]]:
        return _parse_header_pair(
            grid[r_idx],
            grid[r_idx + 1] if r_idx + 1 < len(grid) else [],
            max_cols=max_cols,
            fy_end_month=fy_end_month,
            filed_date=filed_date,
            captions=_column_captions(grid, r_idx, max_cols),
            max_period_end=max_period_end,
        )

    col_periods: dict[int, tuple[int, str, str, str]] = {}
    best_r_idx = 0
    best_score = (0, 0, 0)
    # The first table's header stands above its first figures; later tables bring their own.
    first_figures = next(
        (
            idx
            for idx, row in enumerate(grid)
            if _mapped_spec(row) is not None
            and any(isinstance(c, float | int) and not _is_year_int(c) for c in row[1:])
        ),
        len(grid),
    )
    header_limit = min(12, len(grid))
    if first_figures > 0 and any(len(_headers(i)) for i in range(min(first_figures, header_limit))):
        header_limit = min(first_figures, header_limit)
    for r_idx in range(header_limit):
        found = _headers(r_idx)
        # Count distinct periods so a forward-filled year header ("2026", "2026")
        # never outscores the actual (year, quarter) header pair below it.
        distinct = set(found.values())
        specific = sum(1 for _fy, fp, _d, _pe in distinct if fp != "FY")
        score = (1 if specific > 0 else 0, len(distinct), specific)
        if score > best_score:
            col_periods, best_r_idx, best_score = found, r_idx, score
    if not col_periods:
        return []
    col_periods = _scope_col_periods_to_group_block(grid, best_r_idx, col_periods)
    col_periods = _filter_non_reported_subcolumns(grid, best_r_idx, col_periods)

    scale_override = int(cfg.get("scale") or 0)
    row_scales = _row_scales(grid)
    title_rows = [_norm_label(row[c]) for row in grid[:5] for c in range(min(2, len(row)))]
    scope = classify_sheet_scope(_norm_label(ws.title), title_rows)
    has_total_equity = "total equity" in norm_rows_cfg and any(
        _extract_row_label(r) == "total equity" for r in grid
    )

    out: list[_Series] = []
    seen: dict[tuple[str, int, str], _Series] = {}
    active, block, header_r_idx = col_periods, 0, best_r_idx
    for r_idx, row in enumerate(grid):
        row_lbl = _extract_row_label(row)
        spec = _mapped_spec(row)
        if spec is None:
            # Stacked tables repeat the header with other periods (e.g. a second table below).
            # The row right below a header is its second line, never a new table.
            if r_idx > header_r_idx + 1:
                stacked = _headers(r_idx)
                if len(set(stacked.values())) >= 2 or _is_period_row(row, stacked):
                    active = _filter_non_reported_subcolumns(
                        grid, r_idx, _scope_col_periods_to_group_block(grid, r_idx, stacked)
                    )
                    block, header_r_idx = block + 1, r_idx
            continue
        if has_total_equity and row_lbl == "shareholders' equity":
            continue
        if _is_qualified(row, min(active)):
            continue
        metric_key = str(spec.get("metric_key") or "")
        # The first row of a table is the group; later repeats break it down by division. Only a
        # better-stated line ("Total operating expenses") replaces an earlier component.
        row_key = (metric_key, block, _metric_basis(metric_key, row_lbl))
        earlier = seen.get(row_key)
        if not metric_key or (
            earlier is not None
            and (
                _is_preferred_row(metric_key, earlier.row_label)
                or not _is_preferred_row(metric_key, row_lbl)
            )
        ):
            continue
        cells: list[tuple[tuple[int, str, str, str], float, object]] = []
        taken: set[tuple[int, str, str]] = set()
        for c_idx, period in active.items():
            value = row[c_idx] if c_idx < len(row) else None
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            if not math.isfinite(float(value)) or period[:3] in taken:
                continue
            taken.add(period[:3])
            fmt = ws.cell(row=r_idx + 1, column=c_idx + 1).number_format
            cells.append((period, float(value), fmt))
        if not cells:
            continue
        statement = str(spec.get("statement") or "pnl")
        is_ratio = bool(spec.get("is_ratio"))
        sign = float(spec.get("sign_multiplier") or 1.0)
        scale: int | None = None
        if is_ratio:
            values = _normalize_ratio_row(metric_key, _norm_label(row[0] or row_lbl), cells)
        else:
            scale = scale_override or row_scales[r_idx]
            values = [
                v * (scale or 1) / (format_display_divisor(fmt) if scale else 1)
                for _period, v, fmt in cells
            ]
        metric = BANK_SPEC_BY_KEY.get(metric_key)
        is_flow = statement in ("pnl", "cf") or (
            is_ratio and not (metric is not None and not metric.is_flow)
        )
        item = _Series(
            sheet=str(ws.title),
            scope=scope,
            order=(sheet_order, r_idx),
            metric_key=metric_key,
            label=str(spec.get("label") or row_lbl or metric_key),
            row_label=row_lbl,
            statement=statement,
            is_ratio=is_ratio,
            unit_known=is_ratio or scale is not None,
            unit=scale or 1,
        )
        for ((fy, fp, dur, pe), _raw, _fmt), value in zip(cells, values, strict=True):
            if is_flow and dur == "unknown":
                continue
            keeps_duration = statement in ("pnl", "cf") or (
                is_flow and not cfg.get("is_balance_sheet")
            )
            slot = (fy, fp, dur if keeps_duration else "instant")
            item.values.setdefault(slot, (value * sign, pe))
        if item.values:
            if earlier is not None:
                out.remove(earlier)
            seen[row_key] = item
            out.append(item)
    return out


def extract_databook_observations(
    xlsx: bytes | openpyxl.Workbook,
    *,
    source_key: str,
    mapping: dict[str, Any],
    document_id: str = "",
    filed_date: str = "",
    fy_end_month: int = 12,
    document_period: str = "",
    anchors: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Read group-level figures from an `.xlsx` databook using a declarative mapping.

    `anchors` are independently filed observations (XBRL) for the same issuer. They choose
    between competing sheets and settle missing units; they never overwrite a value. Rows start
    `unverified`: `databook_quality.qualify_observations` decides what has been corroborated.
    """
    sheets_cfg = mapping.get("sheets")
    if not isinstance(sheets_cfg, dict) or not sheets_cfg:
        return []

    reference: dict[str, dict[tuple[int, str, str], list[float]]] = {}
    for obs in anchors:
        if int(obs.get("tier") or 3) != 1 or str(obs.get("basis") or "reported") != "reported":
            continue
        slot = (int(obs["fiscal_year"]), str(obs["fiscal_period"]), str(obs["duration"]))
        reference.setdefault(str(obs["metric_key"]), {}).setdefault(slot, []).append(
            float(obs["value"])
        )

    clean_filed = sanitize_filed_date(filed_date)
    max_period_end = _max_allowed_period_end(
        clean_filed, document_period=document_period, fy_end_month=fy_end_month
    )
    series: list[_Series] = []
    currencies: dict[str, str] = {}
    workbook_ccy = ""
    workbook_units: dict[str, int | None] = {}
    with _opened(xlsx) as wb:
        for sheet_order, (sheet_name, cfg) in enumerate(sheets_cfg.items()):
            if sheet_name not in wb.sheetnames or not isinstance(cfg, dict):
                continue
            ws = wb[sheet_name]
            _scale, _dec, sheet_ccy = detect_sheet_scale_and_currency(
                _read_sheet_grid_with_merged_fill(ws, max_rows=12)
            )
            currencies[sheet_name] = str(cfg.get("currency") or sheet_ccy)
            workbook_ccy = workbook_ccy or currencies[sheet_name]
            workbook_units[sheet_name] = _workbook_unit(
                wb, _largest_number(_read_sheet_grid_with_merged_fill(ws))
            )
            series.extend(
                _sheet_series(
                    ws,
                    sheet_order=sheet_order,
                    cfg=cfg,
                    fy_end_month=fy_end_month,
                    filed_date=clean_filed,
                    max_period_end=max_period_end,
                )
            )

    _apply_anchor_unit(series, reference)
    for item in series:
        unit = workbook_units.get(item.sheet)
        if not item.unit_known and unit is not None:
            item.values = {k: (v * unit, pe) for k, (v, pe) in item.values.items()}
            item.unit = unit
    workbook_ccy = workbook_ccy or _usual_currency(anchors)
    by_metric: dict[tuple[str, str, str], list[_Series]] = {}
    for item in series:
        basis = _metric_basis(item.metric_key, item.row_label)
        by_metric.setdefault((item.statement, item.metric_key, basis), []).append(item)

    observations: list[dict[str, Any]] = []
    for (statement, metric_key, basis), candidates in by_metric.items():
        taken: set[tuple[int, str, str]] = set()
        for item in _select_group_series(candidates, reference.get(metric_key, {})):
            for (fy, fp, dur), (value, period_end) in item.values.items():
                if (fy, fp, dur) in taken:
                    continue
                taken.add((fy, fp, dur))
                observations.append(
                    {
                        "source_key": source_key,
                        "statement": statement,
                        "metric_key": metric_key,
                        "label": item.label,
                        "fiscal_year": fy,
                        "fiscal_period": fp,
                        "period_end": period_end,
                        "duration": dur,
                        "basis": basis,
                        "value": value,
                        "currency": "ratio"
                        if item.is_ratio
                        else currencies.get(item.sheet) or workbook_ccy,
                        "scale": 1,
                        "decimals": None
                        if item.is_ratio
                        else {1_000_000_000: -9, 1_000_000: -6, 1_000: -3}.get(item.unit),
                        "document_id": document_id,
                        "locator": f"section:sheet-{_slugify(item.sheet)}",
                        "tier": 2,
                        "source_method": "databook_xlsx",
                        "concept": f"databook:{item.sheet}:{item.row_label}",
                        "verification_status": "unverified",
                        "filed_date": clean_filed,
                    }
                )
    # A wrong unit caption concerns one sheet; it says nothing about the others.
    by_sheet: dict[str, list[dict[str, Any]]] = {}
    for obs in observations:
        # The concept carries the sheet's own name; locators collapse non-Latin names.
        by_sheet.setdefault(str(obs["concept"]).rsplit(":", 1)[0], []).append(obs)
    for sheet_obs in by_sheet.values():
        _calibrate_capital_sheet_scales(sheet_obs)
    return observations


def _usual_currency(anchors: Sequence[Mapping[str, Any]]) -> str:
    counts: dict[str, int] = {}
    for obs in anchors:
        currency = str(obs.get("currency") or "")
        if re.fullmatch(r"[A-Z]{3}", currency):
            counts[currency] = counts.get(currency, 0) + 1
    return max(counts, key=lambda c: counts[c]) if counts else ""


def databook_document_period(*, fiscal_period: str, title: str, fy_end_month: int = 12) -> str:
    """Reporting period of a databook from its catalogue period, else from its title."""
    if _CANONICAL_PERIOD_RE.match(fiscal_period.strip().upper()):
        return fiscal_period.strip().upper()
    return normalize_fiscal_period(title=title, fy_end_month=fy_end_month) or ""


def _calibrate_capital_sheet_scales(
    sheet_obs: list[dict[str, Any]], *, base_scale: int = 1_000
) -> None:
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
