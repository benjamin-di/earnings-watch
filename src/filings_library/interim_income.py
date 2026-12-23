"""Deterministic trailing interim ordinary shareholder earnings from stored filings.

Extracts validated trailing 12-month ordinary shareholder earnings (in base currency units,
after non-controlling interests and other equity instrument / AT1 distributions once) from
stored non-OCR PDF and 6-K sections combined with a verified annual parent-profit comparator.

Scope is intentionally restricted to three audited structural patterns:

1. **6-K consolidated interim income statement** (markdown pipe tables) with explicit
   parent-attributable profit and non-controlling interests reconciling to total profit.
2. **PDF group interim financial statements** with a consolidated/group income statement
   reconciled to an EPS note that explicitly deducts AT1 / other equity distributions (with
   prior year-end AT1 status verified on the balance sheet or annual report).
3. **PDF statutory consolidated interim income statement + interim EPS note + FY annual
   report EPS note** where issuer EPS is stated on parent profit before separate AT1 coupons,
   combined with reconciled interim and annual AT1 coupon outflows to produce both
   coupon-adjusted ordinary earnings (``value``) and parent earnings (``parent_value``).

No network fetches, issuer names, company constants, or silent fallbacks are used. Any
missing anchor, unit/currency ambiguity, scope mismatch, or arithmetic contradiction fails
closed and returns ``None``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from filings_library.printed_numbers import (
    PRINTED_NIL_VALUES,
    PrintedNumber,
    detect_currency_and_scale,
    parse_printed_number,
)
from filings_library.store import FilingsStore

# ---------------------------------------------------------------------------
# General accounting, date, currency, and scope patterns
# ---------------------------------------------------------------------------

_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_INTERIM_QUARTER_MONTHS: dict[str, tuple[int, int]] = {
    "03-31": (1, 3),
    "06-30": (2, 6),
    "09-30": (3, 9),
}

_MONTH_NUM: dict[str, int] = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}
_MONTH_NAMES_RE = "|".join(sorted(_MONTH_NUM.keys(), key=len, reverse=True))

_SLASH_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b")
_DOT_DATE_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(20\d{2})\b")
_ISO_INLINE_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
_DMY_TEXT_RE = re.compile(rf"\b(\d{{1,2}})\s+({_MONTH_NAMES_RE})\s+(20\d{{2}})\b", re.I)
_MDY_TEXT_RE = re.compile(rf"\b({_MONTH_NAMES_RE})\s+(\d{{1,2}}),?\s+(20\d{{2}})\b", re.I)
_DM_NO_YEAR_RE = re.compile(rf"\b(\d{{1,2}})\s+({_MONTH_NAMES_RE})\b", re.I)
_MD_NO_YEAR_RE = re.compile(rf"\b({_MONTH_NAMES_RE})\s+(\d{{1,2}})\b", re.I)

_DURATION_PATTERNS: tuple[tuple[int, re.Pattern[str]], ...] = (
    (3, re.compile(r"\b(?:three|3)[\s-]*months?(?:\s+period)?\b", re.I)),
    (6, re.compile(r"\b(?:six|6)[\s-]*months?(?:\s+period)?\b", re.I)),
    (9, re.compile(r"\b(?:nine|9)[\s-]*months?(?:\s+period)?\b", re.I)),
    (12, re.compile(r"\b(?:twelve|12)[\s-]*months?(?:\s+period)?\b|\byear\s+ended\b", re.I)),
)

_EXPLICIT_CURRENCIES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:\bEUR\b|€|\beuros?\b)", re.I), "EUR"),
    (
        re.compile(r"(?:\bUSD\b|US\$|\bu\.s\.\s+dollars?\b|\bunited\s+states\s+dollars?\b)", re.I),
        "USD",
    ),
    (re.compile(r"(?:\bGBP\b|£|\bsterling\b|\bpounds?\s+sterling\b)", re.I), "GBP"),
    (re.compile(r"\bCHF\b", re.I), "CHF"),
    (re.compile(r"(?:\bHKD\b|HK\$)", re.I), "HKD"),
    (re.compile(r"(?:\bAUD\b|A\$)", re.I), "AUD"),
    (re.compile(r"(?:\bCNY\b|\bRMB\b|\brenminbi\b)", re.I), "CNY"),
    (re.compile(r"(?:\bKRW\b|₩|\bkorean\s+won\b)", re.I), "KRW"),
    (re.compile(r"\bJPY\b", re.I), "JPY"),
    (re.compile(r"\bSEK\b", re.I), "SEK"),
    (re.compile(r"\bNOK\b", re.I), "NOK"),
    (re.compile(r"\bDKK\b", re.I), "DKK"),
)

_EXPLICIT_SCALES: tuple[tuple[re.Pattern[str], float], ...] = (
    (re.compile(r"\b(?:in\s+)?billions?\b|(?:€|£|\$|EUR|USD|GBP)\s*(?:bn|billion)\b", re.I), 1e9),
    (
        re.compile(
            r"\b(?:in\s+)?millions?\b|(?:€|£|\$|EUR|USD|GBP)\s*(?:m|mn|million)\b",
            re.I,
        ),
        1e6,
    ),
    (
        re.compile(
            r"\b(?:in\s+)?thousands?\b|(?:€|£|\$|EUR|USD|GBP)\s*[’'`]?\s*000\b",
            re.I,
        ),
        1e3,
    ),
)

_SIX_K_IS_HEADING_RE = re.compile(
    r"\bconsolidated\s+(?:(?:unaudited|interim|condensed)\s+)*"
    r"(?:income\s+statements?|statements?\s+of\s+(?:income|operations|profit\s+(?:or|and)\s+loss))\b",
    re.I,
)
_SIX_K_SCOPE_REJECT_RE = re.compile(
    r"\b(?:comprehensive\s+income|changes\s+in\s+equity|cash\s+flows?"
    r"|financial\s+position|balance\s+sheet|parent\s+company\s+only"
    r"|separate\s+(?:income|statement|financial)|standalone|stand-alone|bank[\s-]?only"
    r"|pro[\s-]?forma|reconciliation|underlying\s+basis|adjusted|non[\s-]?(?:gaap|ifrs)"
    r"|segment\s+information|constant\s+currency)\b",
    re.I,
)

_PDF_IS_HEADING_RE = re.compile(
    r"\b(?:(?:interim|condensed|consolidated)\s+)*"
    r"(?:income\s+statement|statement\s+of\s+profit\s+(?:or|and)\s+loss)\b",
    re.I,
)
_PDF_BS_HEADING_RE = re.compile(
    r"\b(?:(?:interim|condensed|consolidated)\s+)*"
    r"(?:statements?\s+of\s+financial\s+position|balance\s+sheets?)\b",
    re.I,
)
_PDF_SOCE_HEADING_RE = re.compile(
    r"\b(?:(?:interim|condensed)\s+)*consolidated\s+statement\s+of\s+changes\s+in\s+equity\b",
    re.I,
)
_PDF_CF_HEADING_RE = re.compile(
    r"\bconsolidated\s+statement\s+of\s+cash\s+flows?\b",
    re.I,
)
_PDF_SCOPE_REJECT_RE = re.compile(
    r"\b(?:comprehensive\s+income|company\s+(?:income\s+statement|statement\s+of|balance\s+sheet)"
    r"|separate\s+(?:income|statement|financial)|standalone|stand-alone|bank[\s-]?only"
    r"|pro[\s-]?forma|non[\s-]?(?:gaap|ifrs)|reclassified|table\s+of\s+contents)\b",
    re.I,
)

_PARENT_CONCEPT_ALLOW = frozenset(
    {
        "profitlossattributabletoownersofparent",
    }
)
_TOTAL_CONCEPT_REJECT = frozenset(
    {
        "profitloss",
        "netincomeloss",
        "netincomelossavailabletocommonstockholdersbasic",
        "netincomelossavailabletocommonstockholdersdiluted",
        "netincomelossincludingportionattributabletononcontrollinginterest",
    }
)
_COMPARATIVE_RESTATEMENT_RE = re.compile(
    r"\b(?:restated|re-?presented|as\s+represented|as\s+revised|revised\s+comparative)\b"
    r"|\(\s*(?:restated|re-?presented|represented|reclassified|revised)\s*\)",
    re.I,
)
_PAGE_RESTATEMENT_RE = re.compile(r"\b(?:restated|re-?presented)\b", re.I)

# Row-level accounting label patterns
_TOTAL_PROFIT_RE = re.compile(
    r"^(?:net\s+)?(?:income|profit)(?:\s*/?\s*\(loss\))?"
    r"(?:\s+after\s+tax)?\s+for\s+the\s+(?:period|year)$",
    re.I,
)
_PARENT_PROFIT_RE = re.compile(
    r"^(?:(?:net\s+)?(?:income|profit)(?:\s*/?\s*\(loss\))?(?:\s+after\s+tax)?(?:\s+for\s+the\s+(?:period|year))?\s+)?"
    r"(?:attributable\s+to\s+(?:the\s+)?)?"
    r"(?:(?:shareholders|owners|equity\s+holders)\s+of\s+the\s+(?:parent(?:\s+company)?|company)"
    r"|(?:[a-z][a-z0-9&.'-]{1,24}\s+)?equity\s+(?:shareholders|holders))$",
    re.I,
)
_NCI_PROFIT_RE = re.compile(
    r"^(?:(?:net\s+)?(?:income|profit)(?:\s*/?\s*\(loss\))?\s+attributable\s+to\s+)?"
    r"(?:non-?controlling|minority)\s+interests?$",
    re.I,
)
_AT1_DEDUCTION_RE = re.compile(
    r"^(?:less\s*:?\s*)?(?:payments?\s+of\s+coupon\s+to|payments?\s+to\s+holders?\s+of|"
    r"coupon\s+(?:payments?\s+)?(?:on|to)|distributions?\s+(?:on|to\s+holders?\s+of))\s+"
    r"(?:at1|additional\s+tier\s+1|other\s+equity\s+instruments?).*$",
    re.I,
)
_ORDINARY_PROFIT_RE = re.compile(
    r"^(?:net\s+)?(?:income|profit)(?:\s*/?\s*\(loss\))?(?:\s+after\s+tax)?(?:\s+for\s+the\s+(?:period|year))?\s+"
    r"attributable\s+to\s+(?:the\s+)?(?:[a-z][a-z0-9&.'-]{1,24}\s+)?(?:ordinary|common)\s+(?:shareholders|stockholders|equity\s+holders).*$",
    re.I,
)
_EPS_NUMERATOR_PARENT_RE = re.compile(
    r"^(?:net\s+)?(?:income|profit)(?:\s*/?\s*\(loss\))?(?:\s+after\s+tax)?(?:\s+for\s+the\s+(?:period|year))?\s*"
    r"\(?attributable\s+to\s+(?:the\s+)?(?:owners|shareholders|equity\s+holders)\s+of\s+the\s+(?:company|parent)\)?.*$",
    re.I,
)
_EPS_NUMERATOR_EQUITY_RE = re.compile(
    r"^(?:net\s+)?(?:income|profit)(?:\s*/?\s*\(loss\))?(?:\s+for\s+the\s+(?:period|year))?\s+"
    r"attributable\s+to\s+(?:the\s+)?(?:[a-z][a-z0-9&.'-]{1,24}\s+)?equity\s+shareholders.*$",
    re.I,
)
_WEIGHTED_SHARES_RE = re.compile(
    r"^weighted\s+average\s+(?:number\s+of\s+)?(?:outstanding\s+)?(?:ordinary\s+)?shares\b.*$",
    re.I,
)
_BASIC_EPS_RE = re.compile(
    r"^(?:basic\s+earnings\s+per\s+share|earnings\s+per\s+share\b.*\bbasic\b).*$",
    re.I,
)
_AT1_BS_ROW_RE = re.compile(
    r"^(?:other\s+equity\s+instruments?|additional\s+tier\s+1(?:\s+(?:capital|instruments?|notes?|securities))?"
    r"|at1(?:\s+(?:capital|instruments?|notes?|securities))?"
    r"|perpetual\s+(?:subordinated\s+)?(?:notes?|bonds?|capital|securities|debt|instruments?)"
    r"|hybrid\s+(?:capital|equity|instruments?|securities)"
    r"|(?:preferred|preference)\s+(?:shares?|stock|equity))$",
    re.I,
)
_NON_ORDINARY_EQUITY_HINT_RE = re.compile(
    r"\b(?:at1|additional\s+tier\s+1|other\s+equity\s+instruments?|perpetual|hybrid"
    r"|preferred|preference|subordinated\s+(?:notes?|bonds?|securities|capital))\b",
    re.I,
)
_ORDINARY_EQUITY_COMPONENT_RE = re.compile(
    r"^(?:share\s+capital|common\s+(?:stock|shares?)|ordinary\s+(?:shares?|share\s+capital)|issued\s+capital"
    r"|share\s+premium(?:\s+reserve)?|additional\s+paid[\s-]in\s+capital|paid[\s-]in\s+capital"
    r"|capital\s+(?:reserve|reserves|surplus)|retained\s+earnings"
    r"|accumulated\s+(?:gains?|losses?|deficit|profits?)"
    r"|(?:accumulated\s+)?other\s+comprehensive\s+(?:income|loss)(?:\s*\((?:loss|income)\))?"
    r"|(?:other|legal|statutory|translation|hedging|fair\s+value|share[\s-]based\s+payment|revaluation)\s+reserves?"
    r"|treasury\s+(?:shares?|stock)|own\s+shares?)$",
    re.I,
)
_PARENT_EQUITY_ROW_RE = re.compile(
    r"^(?:(?:total\s+)?equity\s+attributable\s+to\s+(?:the\s+)?"
    r"(?:shareholders|owners|equity\s+holders)\s+of\s+the\s+(?:parent(?:\s+company)?|company)"
    r"|(?:total\s+)?(?:common|ordinary)\s+(?:shareholders'?|stockholders'?)\s+equity)$",
    re.I,
)
_NCI_EQUITY_ROW_RE = re.compile(
    r"^(?:equity\s+attributable\s+to\s+)?(?:non-?controlling|minority)\s+interests?$",
    re.I,
)
_TOTAL_EQUITY_ROW_RE = re.compile(r"^total\s+(?:shareholders'?\s+)?equity$", re.I)
_AT1_COUPON_ROW_RE = re.compile(
    r"^(?:payment\s+of\s+coupon\s+to\s+at1\s+holders?"
    r"|coupon\s+(?:paid|payment)\s+(?:on|to)\s+at1.*"
    r"|distributions?\s+(?:paid\s+)?(?:on|to\s+holders?\s+of)\s+(?:at1|other\s+equity\s+instruments?).*)$",
    re.I,
)
_RECON_PARENT_RE = re.compile(
    r"^(?:net\s+)?(?:income|profit)\s+after\s+tax\s+for\s+the\s+(?:period|year)\s+"
    r"attributable\s+to\s+(?:the\s+)?owners\s+of\s+the\s+(?:company|parent)\s+as\s+per\s+the\s+"
    r"(?:interim\s+)?consolidated\s+income\s+statement$",
    re.I,
)

_SUBTABLE_HEADER_RE = re.compile(
    r"^\s*(?:NOTE\s+\d+\b|\d+\.\s+[A-Z])",
)


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ParsedRow:
    label: str
    values: tuple[PrintedNumber, ...]


@dataclass(frozen=True)
class _PdfIncomePage:
    locator: str
    currency: str
    scale: float
    total_cur: float
    total_prev: float
    parent_cur: float
    parent_prev: float
    nci_cur: float
    nci_prev: float
    basic_eps_cur: float | None
    basic_eps_prev: float | None
    eps_unit: float


@dataclass(frozen=True)
class _PdfEpsNote:
    locator: str
    currency: str
    scale: float
    parent_cur: float | None
    parent_prev: float | None
    at1_cur: float | None
    at1_prev: float | None
    ordinary_cur: float
    ordinary_prev: float
    shares_cur: float
    shares_prev: float
    basic_eps_cur: float
    basic_eps_prev: float
    eps_unit: float
    eps_decimals: int
    explicit_ordinary_label: bool


@dataclass(frozen=True)
class _FyEpsNote:
    locator: str
    currency: str
    scale: float
    parent_fy: float
    shares_fy: float
    basic_eps_fy: float
    eps_unit: float
    eps_decimals: int


# ---------------------------------------------------------------------------
# Generic parsing helpers
# ---------------------------------------------------------------------------


def _rounding_tol(scale: float, *, terms: int = 3) -> float:
    return max(0.5 * float(scale) * max(1, terms), 1e-6)


def _close(a: float, b: float, tol: float) -> bool:
    return abs(a - b) <= tol


def _parse_iso_interim_quarter(end: str) -> tuple[int, int, int, str, str] | None:
    """Validate `end` as an interim calendar quarter (`-03-31`, `-06-30`, `-09-30`)."""
    m = _ISO_DATE_RE.fullmatch((end or "").strip())
    if not m:
        return None
    year = int(m.group(1))
    md = f"{m.group(2)}-{m.group(3)}"
    qm = _INTERIM_QUARTER_MONTHS.get(md)
    if qm is None or year < 1990:
        return None
    quarter, ytd_months = qm
    if end > date.today().isoformat():
        return None
    prior_end = f"{year - 1}-{md}"
    fy_end = f"{year - 1}-12-31"
    return year, quarter, ytd_months, prior_end, fy_end


def _detect_single_currency(text: str) -> str | None:
    """Return the single unambiguous currency in `text`, or `None` if absent or conflicting."""
    cleaned = re.sub(r"\bexcept\b[^)\n]*", "", text, flags=re.I)
    found: set[str] = set()
    for pat, ccy in _EXPLICIT_CURRENCIES:
        if pat.search(cleaned):
            found.add(ccy)
    if len(found) == 1:
        return next(iter(found))
    if len(found) > 1:
        return None
    ccy, _scale = detect_currency_and_scale(cleaned)
    return ccy or None


def _detect_single_scale(text: str) -> float | None:
    """Return the single unambiguous monetary scale in `text`, or `None` if absent or conflicting."""
    cleaned = re.sub(r"\bexcept\b[^)\n]*", "", text, flags=re.I)
    cleaned = re.sub(r"\([^)]*shares[^)]*\)", "", cleaned, flags=re.I)
    found: set[float] = set()
    for pat, sc in _EXPLICIT_SCALES:
        if pat.search(cleaned):
            found.add(sc)
    if len(found) == 1:
        return next(iter(found))
    return None


def _parse_single_date(text: str) -> str | None:
    """Parse one explicit full date into ISO `YYYY-MM-DD`, or `None`."""
    t = text.strip()
    m = _ISO_INLINE_RE.search(t)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = _DOT_DATE_RE.search(t)
    if m:
        dy, mo, yr = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= dy <= 31:
            return f"{yr:04d}-{mo:02d}-{dy:02d}"
    m = _SLASH_DATE_RE.search(t)
    if m:
        a, b, yr = int(m.group(1)), int(m.group(2)), int(m.group(3))
        # Prefer MM/DD/YYYY (SEC 6-K standard), fall back to DD/MM/YYYY if a > 12
        if 1 <= a <= 12 and 1 <= b <= 31:
            return f"{yr:04d}-{a:02d}-{b:02d}"
        if 1 <= b <= 12 and 1 <= a <= 31:
            return f"{yr:04d}-{b:02d}-{a:02d}"
    m = _DMY_TEXT_RE.search(t)
    if m:
        dy = int(m.group(1))
        mo = _MONTH_NUM[m.group(2).lower()]
        yr = int(m.group(3))
        if 1 <= dy <= 31:
            return f"{yr:04d}-{mo:02d}-{dy:02d}"
    m = _MDY_TEXT_RE.search(t)
    if m:
        mo = _MONTH_NUM[m.group(1).lower()]
        dy = int(m.group(2))
        yr = int(m.group(3))
        if 1 <= dy <= 31:
            return f"{yr:04d}-{mo:02d}-{dy:02d}"
    return None


def _detect_duration_months(text: str) -> set[int]:
    found: set[int] = set()
    for months, pat in _DURATION_PATTERNS:
        if pat.search(text):
            found.add(months)
    return found


def _eps_unit_from_text(text: str) -> float:
    return 0.01 if re.search(r"\b(?:cents?|pence)\b", text, re.I) else 1.0


def _share_scale_from_text(text: str) -> float:
    if re.search(r"\b(?:in\s+)?millions?\b|\(million\)", text, re.I):
        return 1_000_000.0
    if re.search(r"\b(?:in\s+)?thousands?\b|\(thousand\)", text, re.I):
        return 1_000.0
    return 1.0


def _eps_matches(
    numerator_base: float,
    shares_base: float,
    printed_eps: float,
    eps_unit: float,
    eps_decimals: int,
) -> bool:
    if shares_base <= 0:
        return False
    computed = (numerator_base / shares_base) / eps_unit
    step = 10.0 ** (-max(0, eps_decimals))
    tol = max(0.6 * step, 0.06 if eps_unit < 1.0 else 0.006)
    return abs(computed - printed_eps) <= tol


@dataclass(frozen=True)
class _ObsAt1Evidence:
    has_nonzero_any: bool
    has_nonzero_prev_year: bool
    fy_at1_value: float | None
    fy_at1_conflict: bool
    ytd_cur_at1: float | None
    ytd_prev_at1: float | None
    ytd_at1_conflict: bool


def _has_comparative_restatement(text: str) -> bool:
    return bool(_COMPARATIVE_RESTATEMENT_RE.search(text))


def _inspect_observation_at1_evidence(
    observations: Sequence[dict[str, Any]],
    *,
    prev_year: int,
    year: int,
    fy_end: str,
    end: str,
    prior_end: str,
    ytd_months: int,
    currency: str,
    fy_annual: float,
) -> _ObsAt1Evidence:
    """Summarize AT1 / preferred-dividend evidence from `observations` for fail-closed checks."""
    ytd_dur = f"{ytd_months}M"
    has_nonzero_any = False
    has_nonzero_prev_year = False
    fy_vals: list[float] = []
    fy_conflict = False
    cur_vals: list[float] = []
    prev_vals: list[float] = []
    ytd_conflict = False

    for obs in observations:
        mk = str(obs.get("metric_key") or "")
        raw_val = obs.get("value")
        if raw_val is None:
            continue
        val = float(raw_val)
        obs_fy = int(obs.get("fiscal_year") or 0)
        obs_fp = str(obs.get("fiscal_period") or "").upper()
        obs_pe = str(obs.get("period_end") or "")
        obs_dur = str(obs.get("duration") or "").upper()
        obs_ccy = str(obs.get("currency") or "").upper()

        if mk == "at1_coupon":
            mag = abs(val)
            if obs_fy in (prev_year, year) and mag > 0:
                has_nonzero_any = True
                if obs_fy == prev_year:
                    has_nonzero_prev_year = True
            is_prev_fy = (
                obs_fy == prev_year
                and (obs_fp == "FY" or obs_dur == "12M")
                and (not obs_pe or obs_pe == fy_end)
            )
            if is_prev_fy:
                if obs_ccy and obs_ccy != currency:
                    fy_conflict = True
                else:
                    fy_vals.append(mag)
            elif obs_pe == end and obs_dur == ytd_dur:
                if obs_ccy and obs_ccy != currency:
                    ytd_conflict = True
                else:
                    cur_vals.append(mag)
            elif obs_pe == prior_end and obs_dur == ytd_dur:
                if obs_ccy and obs_ccy != currency:
                    ytd_conflict = True
                else:
                    prev_vals.append(mag)
            continue

        # Also catch FY common-stockholder income diverging from parent income (preferred/AT1 gap)
        if (
            mk == "net_income"
            and obs_fy == prev_year
            and obs_fp == "FY"
            and obs_pe == fy_end
            and obs_dur == "12M"
            and str(obs.get("basis") or "").lower() == "reported"
            and obs_ccy == currency
            and str(obs.get("source_method") or "") in ("sec_xbrl", "esef_json")
            and str(obs.get("verification_status") or "").lower() == "verified"
            and int(obs.get("tier") or 99) == 1
        ):
            local = str(obs.get("concept") or "").split(":")[-1].lower()
            if "availabletocommonstockholders" in local:
                tol = max(1.0, abs(fy_annual) * 1e-6)
                if not _close(val, fy_annual, tol):
                    has_nonzero_any = True
                    has_nonzero_prev_year = True

    fy_at1_value: float | None = None
    if fy_vals:
        ref = fy_vals[0]
        tol = max(1.0, abs(ref) * 1e-4)
        if any(not _close(v, ref, tol) for v in fy_vals[1:]):
            fy_conflict = True
        else:
            fy_at1_value = ref

    ytd_cur_at1: float | None = None
    if cur_vals:
        ref = cur_vals[0]
        tol = max(1.0, abs(ref) * 1e-4)
        if any(not _close(v, ref, tol) for v in cur_vals[1:]):
            ytd_conflict = True
        else:
            ytd_cur_at1 = ref

    ytd_prev_at1: float | None = None
    if prev_vals:
        ref = prev_vals[0]
        tol = max(1.0, abs(ref) * 1e-4)
        if any(not _close(v, ref, tol) for v in prev_vals[1:]):
            ytd_conflict = True
        else:
            ytd_prev_at1 = ref

    return _ObsAt1Evidence(
        has_nonzero_any=has_nonzero_any or fy_conflict,
        has_nonzero_prev_year=has_nonzero_prev_year or fy_conflict,
        fy_at1_value=fy_at1_value,
        fy_at1_conflict=fy_conflict,
        ytd_cur_at1=ytd_cur_at1,
        ytd_prev_at1=ytd_prev_at1,
        ytd_at1_conflict=ytd_conflict,
    )


def _prior_interim_obs_contradicts(
    observations: Sequence[dict[str, Any]],
    *,
    prior_end: str,
    ytd_months: int,
    currency: str,
    parent_prev: float,
    scale: float,
) -> bool:
    """Return True if a verified tier-1 parent-profit observation for `prior_end` contradicts `parent_prev`."""
    ytd_dur = f"{ytd_months}M"
    tol = _rounding_tol(scale, terms=2)
    for obs in observations:
        if str(obs.get("metric_key") or "") != "net_income":
            continue
        if str(obs.get("period_end") or "") != prior_end:
            continue
        if str(obs.get("duration") or "").upper() != ytd_dur:
            continue
        if str(obs.get("basis") or "").lower() != "reported":
            continue
        if str(obs.get("currency") or "").upper() != currency:
            continue
        if str(obs.get("source_method") or "") not in ("sec_xbrl", "esef_json"):
            continue
        if str(obs.get("verification_status") or "").lower() != "verified":
            continue
        if int(obs.get("tier") or 99) != 1:
            continue
        local = str(obs.get("concept") or "").split(":")[-1].lower()
        if local not in _PARENT_CONCEPT_ALLOW:
            continue
        raw_val = obs.get("value")
        if raw_val is None:
            continue
        if not _close(float(raw_val), parent_prev, tol):
            return True
    return False


def _select_annual_parent_income(
    observations: Sequence[dict[str, Any]],
    *,
    prev_year: int,
    fy_end: str,
    currency: str,
) -> tuple[float, str | None] | None:
    """Return verified annual parent net income for `prev_year` in `currency`, or `None`."""
    matches: list[tuple[float, str | None]] = []
    for obs in observations:
        if str(obs.get("metric_key") or "") != "net_income":
            continue
        if int(obs.get("fiscal_year") or 0) != prev_year:
            continue
        if str(obs.get("fiscal_period") or "").upper() != "FY":
            continue
        if str(obs.get("period_end") or "") != fy_end:
            continue
        if str(obs.get("duration") or "").upper() != "12M":
            continue
        if str(obs.get("basis") or "").lower() != "reported":
            continue
        if str(obs.get("currency") or "").upper() != currency:
            continue
        if str(obs.get("source_method") or "") not in ("sec_xbrl", "esef_json"):
            continue
        if str(obs.get("verification_status") or "").lower() != "verified":
            continue
        if int(obs.get("tier") or 99) != 1:
            continue
        concept = str(obs.get("concept") or "")
        local = concept.split(":")[-1].lower()
        if local in _TOTAL_CONCEPT_REJECT or local not in _PARENT_CONCEPT_ALLOW:
            continue
        raw_val = obs.get("value")
        if raw_val is None:
            continue
        val = float(raw_val)
        doc_id = str(obs.get("document_id") or "") or None
        matches.append((val, doc_id))

    if not matches:
        return None
    ref_val, ref_doc = matches[0]
    tol = max(1.0, abs(ref_val) * 1e-6)
    if any(not _close(val, ref_val, tol) for val, _d in matches[1:]):
        return None
    return ref_val, ref_doc


# ---------------------------------------------------------------------------
# Case A: 6-K IFRS Consolidated Interim Income Statement (markdown pipe tables)
# ---------------------------------------------------------------------------


def _split_pipe_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_separator_row(cells: Sequence[str]) -> bool:
    return bool(cells) and all(
        re.fullmatch(r":?-{2,}:?", c.strip()) or not c.strip() for c in cells
    )


def _iter_markdown_tables(text: str) -> list[tuple[list[str], list[list[str]]]]:
    """Extract `(preceding_lines, rows)` for every markdown pipe table in `text`."""
    lines = text.splitlines()
    tables: list[tuple[list[str], list[list[str]]]] = []
    i = 0
    while i < len(lines):
        if "|" in lines[i] and lines[i].strip().startswith("|"):
            start = i
            raw_rows: list[list[str]] = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                cells = _split_pipe_row(lines[i])
                if not _is_separator_row(cells):
                    raw_rows.append(cells)
                i += 1
            if len(raw_rows) >= 3:
                pre: list[str] = []
                j = start - 1
                while j >= 0 and len(pre) < 6:
                    ln = lines[j].strip()
                    if ln and not ln.startswith("Field:") and not ln.startswith("|"):
                        pre.append(ln)
                    j -= 1
                pre.reverse()
                tables.append((pre, raw_rows))
        else:
            i += 1
    return tables


def _six_k_has_at1_evidence(text: str) -> bool:
    """Return True if any 6-K statement table shows non-zero AT1/hybrid/preferred equity or coupon."""
    for pre, rows in _iter_markdown_tables(text):
        header_blob = " ".join(pre)
        is_bs = bool(_PDF_BS_HEADING_RE.search(header_blob))
        is_is = bool(_SIX_K_IS_HEADING_RE.search(header_blob))
        is_eps = bool(re.search(r"\bearnings\s+per\s+share\b", header_blob, re.I))
        if not (is_bs or is_is or is_eps):
            continue
        for row in rows:
            if not row:
                continue
            label = re.sub(r"\s+", " ", row[0]).strip()
            if not label:
                continue
            if (
                is_bs
                and (_AT1_BS_ROW_RE.fullmatch(label) or _NON_ORDINARY_EQUITY_HINT_RE.search(label))
            ) or ((is_is or is_eps) and _AT1_DEDUCTION_RE.fullmatch(label)):
                for cell in row[1:]:
                    num = parse_printed_number(cell)
                    if num is not None and not num.nil and abs(num.preferred_reading) > 0:
                        return True
    return False


def _six_k_verify_ordinary_equity_bs(
    text: str,
    *,
    end: str,
    fy_end: str,
    currency: str,
) -> str:
    """Positively verify reconciled pure-ordinary equity on a 6-K consolidated balance sheet.

    Returns:
        ``"verified"`` if at least one consolidated balance sheet for ``(end, fy_end)``
        reconciles recognized ordinary equity components to parent equity and total equity
        with zero non-ordinary/unrecognized rows;
        ``"failed"`` if a consolidated balance sheet for ``(end, fy_end)`` exists but fails
        reconciliation, has restatement markers, or contains non-ordinary/unrecognized equity;
        ``"missing"`` if no consolidated balance sheet table for ``(end, fy_end)`` is present.
    """
    verified_hits: list[tuple[float, float, float]] = []
    saw_target_bs = False

    for pre, rows in _iter_markdown_tables(text):
        header_blob = " ".join(pre)
        if not _PDF_BS_HEADING_RE.search(header_blob):
            continue
        if not re.search(r"\b(?:consolidated|group)\b", header_blob, re.I):
            continue
        if _SIX_K_SCOPE_REJECT_RE.search(
            re.sub(r"financial\s+position|balance\s+sheet", "", header_blob, flags=re.I)
        ):
            continue

        # Identify dated columns from header rows
        header_rows: list[list[str]] = []
        body_start = 0
        for idx, row in enumerate(rows[:3]):
            joined = " ".join(row)
            if _parse_single_date(joined) or (idx == 0 and not row[0].strip()):
                header_rows.append(row)
                body_start = idx + 1
            else:
                break
        if not header_rows:
            continue

        ncols = max(len(r) for r in header_rows)
        col_dates: list[str | None] = [None] * ncols
        for hrow in header_rows:
            for c_idx, cell in enumerate(hrow):
                d = _parse_single_date(cell)
                if d:
                    col_dates[c_idx] = d

        cur_cols = [i for i in range(ncols) if col_dates[i] == end]
        fy_cols = [i for i in range(ncols) if col_dates[i] == fy_end]
        if len(cur_cols) != 1 or len(fy_cols) != 1:
            continue

        # Only treat tables that actually contain the Equity section (BS is often split Assets / L&E)
        eq_start_idx: int | None = None
        total_eq_idx: int | None = None
        for r_idx in range(body_start, len(rows)):
            lbl = re.sub(r"\s+", " ", rows[r_idx][0]).strip() if rows[r_idx] else ""
            if eq_start_idx is None and (
                lbl.lower() in ("equity", "shareholders' equity", "stockholders' equity")
                or _ORDINARY_EQUITY_COMPONENT_RE.fullmatch(lbl)
            ):
                eq_start_idx = r_idx
            if eq_start_idx is not None and _TOTAL_EQUITY_ROW_RE.fullmatch(lbl):
                total_eq_idx = r_idx
                break
        if eq_start_idx is None or total_eq_idx is None:
            continue

        saw_target_bs = True
        stated = " ".join([*pre, *(" ".join(r) for r in header_rows)])
        if _has_comparative_restatement(stated):
            return "failed"
        ccy = _detect_single_currency(stated)
        scale = _detect_single_scale(stated)
        if ccy != currency or scale is None:
            return "failed"

        cur_idx, fy_idx = cur_cols[0], fy_cols[0]
        comp_cur = 0.0
        comp_fy = 0.0
        comp_count = 0
        parent_eq: tuple[float, float] | None = None
        nci_eq: tuple[float, float] | None = None
        total_eq: tuple[float, float] | None = None
        in_parent_section = True

        for r_idx in range(eq_start_idx, total_eq_idx + 1):
            row = rows[r_idx]
            if not row:
                continue
            lbl = re.sub(r"\s+", " ", row[0]).strip()
            if not lbl or lbl.lower() in ("equity", "shareholders' equity", "stockholders' equity"):
                continue
            if _has_comparative_restatement(lbl):
                return "failed"
            if len(row) <= max(cur_idx, fy_idx):
                return "failed"
            c_num = parse_printed_number(row[cur_idx])
            f_num = parse_printed_number(row[fy_idx])
            if c_num is None or f_num is None or c_num.percent or f_num.percent:
                return "failed"
            c_val = c_num.preferred_reading * scale
            f_val = f_num.preferred_reading * scale

            if _PARENT_EQUITY_ROW_RE.fullmatch(lbl):
                if parent_eq is not None:
                    return "failed"
                parent_eq = (c_val, f_val)
                in_parent_section = False
            elif _NCI_EQUITY_ROW_RE.fullmatch(lbl):
                if nci_eq is not None:
                    return "failed"
                nci_eq = (c_val, f_val)
                in_parent_section = False
            elif _TOTAL_EQUITY_ROW_RE.fullmatch(lbl):
                total_eq = (c_val, f_val)
                in_parent_section = False
            else:
                if not in_parent_section:
                    return "failed"
                if _NON_ORDINARY_EQUITY_HINT_RE.search(
                    lbl
                ) or not _ORDINARY_EQUITY_COMPONENT_RE.fullmatch(lbl):
                    return "failed"
                comp_cur += c_val
                comp_fy += f_val
                comp_count += 1

        if parent_eq is None or total_eq is None or comp_count < 2:
            return "failed"
        tol = _rounding_tol(scale, terms=max(3, comp_count + 1))
        if not _close(comp_cur, parent_eq[0], tol) or not _close(comp_fy, parent_eq[1], tol):
            return "failed"
        nci_cur = nci_eq[0] if nci_eq is not None else 0.0
        nci_fy = nci_eq[1] if nci_eq is not None else 0.0
        if not _close(parent_eq[0] + nci_cur, total_eq[0], tol) or not _close(
            parent_eq[1] + nci_fy, total_eq[1], tol
        ):
            return "failed"
        verified_hits.append((parent_eq[0], parent_eq[1], scale))

    if not saw_target_bs:
        return "missing"
    if not verified_hits:
        return "failed"
    p0, f0, sc0 = verified_hits[0]
    tol = _rounding_tol(sc0, terms=2)
    if any(not _close(p, p0, tol) or not _close(f, f0, tol) for p, f, _s in verified_hits[1:]):
        return "failed"
    return "verified"


def _parse_six_k_income_table(
    pre: Sequence[str],
    rows: Sequence[list[str]],
    *,
    end: str,
    prior_end: str,
    ytd_months: int,
    currency: str,
) -> dict[str, Any] | None:
    title_blob = " ".join(pre)
    if not _SIX_K_IS_HEADING_RE.search(title_blob):
        return None
    if _SIX_K_SCOPE_REJECT_RE.search(title_blob):
        return None

    # Find header rows (rows before body rows start; stop once a row has numeric data values)
    header_rows: list[list[str]] = []
    body_start = 0
    for idx, row in enumerate(rows[:4]):
        joined = " ".join(row)
        has_date = bool(_parse_single_date(joined))
        has_dur = bool(_detect_duration_months(joined))
        if has_date or has_dur or (idx == 0 and not row[0].strip()):
            header_rows.append(row)
            body_start = idx + 1
        else:
            break
    if not header_rows:
        return None

    stated = " ".join([*pre, *(" ".join(r) for r in header_rows)])
    if _has_comparative_restatement(stated):
        return None
    ccy = _detect_single_currency(stated)
    scale = _detect_single_scale(stated)
    if ccy != currency or scale is None:
        return None

    ncols = max(len(r) for r in header_rows)
    col_dates: list[str | None] = [None] * ncols
    col_durs: list[int | None] = [None] * ncols

    for hrow in header_rows:
        # First pass: direct cell matches
        row_durs: list[int | None] = [None] * ncols
        for c_idx, cell in enumerate(hrow):
            d = _parse_single_date(cell)
            if d:
                if col_dates[c_idx] is not None and col_dates[c_idx] != d:
                    return None
                col_dates[c_idx] = d
            durs = _detect_duration_months(cell)
            if len(durs) == 1:
                row_durs[c_idx] = next(iter(durs))
        # Propagate spanned duration headers across immediately following empty cells
        if any(d is not None for d in row_durs):
            active: int | None = None
            for c_idx in range(ncols):
                cell_txt = hrow[c_idx].strip() if c_idx < len(hrow) else ""
                if row_durs[c_idx] is not None:
                    active = row_durs[c_idx]
                    col_durs[c_idx] = active
                elif not cell_txt and active is not None:
                    col_durs[c_idx] = active
                elif cell_txt:
                    active = None

    # If duration is stated only in title and there are only 2 dated columns, apply it
    if all(d is None for d in col_durs):
        title_durs = _detect_duration_months(title_blob)
        if title_durs == {ytd_months}:
            for c_idx, dt in enumerate(col_dates):
                if dt is not None:
                    col_durs[c_idx] = ytd_months

    cur_cols = [i for i in range(ncols) if col_dates[i] == end and col_durs[i] == ytd_months]
    prev_cols = [i for i in range(ncols) if col_dates[i] == prior_end and col_durs[i] == ytd_months]
    if len(cur_cols) != 1 or len(prev_cols) != 1:
        return None
    cur_idx, prev_idx = cur_cols[0], prev_cols[0]

    extracted: dict[str, tuple[PrintedNumber, PrintedNumber]] = {}
    share_scale = 1.0
    eps_unit = 1.0
    explicit_ordinary_attribution = False
    for row in rows[body_start:]:
        if len(row) <= max(cur_idx, prev_idx):
            continue
        label = re.sub(r"\s+", " ", row[0]).strip()
        if not label:
            continue
        if _has_comparative_restatement(label):
            return None
        if _AT1_DEDUCTION_RE.fullmatch(label):
            c_at1 = parse_printed_number(row[cur_idx])
            p_at1 = parse_printed_number(row[prev_idx])
            if (c_at1 is not None and not c_at1.nil and abs(c_at1.preferred_reading) > 0) or (
                p_at1 is not None and not p_at1.nil and abs(p_at1.preferred_reading) > 0
            ):
                return None
            continue
        key: str | None = None
        if _TOTAL_PROFIT_RE.fullmatch(label):
            key = "total_profit"
        elif _ORDINARY_PROFIT_RE.fullmatch(label):
            key = "parent_profit"
            explicit_ordinary_attribution = True
        elif _PARENT_PROFIT_RE.fullmatch(label):
            key = "parent_profit"
        elif _NCI_PROFIT_RE.fullmatch(label):
            key = "nci"
        elif _BASIC_EPS_RE.fullmatch(label) and "diluted" not in label.lower():
            key = "basic_eps"
            eps_unit = _eps_unit_from_text(label)
        elif (
            _WEIGHTED_SHARES_RE.fullmatch(label)
            and "basic" in label.lower()
            and "diluted" not in label.lower()
        ):
            key = "basic_shares"
            share_scale = _share_scale_from_text(label)
        if key is None:
            continue

        c_num = parse_printed_number(row[cur_idx])
        p_num = parse_printed_number(row[prev_idx])
        if c_num is None or p_num is None or c_num.percent or p_num.percent:
            return None
        if key in extracted:
            prev_c, prev_p = extracted[key]
            if (
                prev_c.preferred_reading != c_num.preferred_reading
                or prev_p.preferred_reading != p_num.preferred_reading
            ):
                return None
            continue
        extracted[key] = (c_num, p_num)

    if not {"total_profit", "parent_profit", "nci"} <= set(extracted):
        return None

    tol = _rounding_tol(scale, terms=3)
    tot_cur = extracted["total_profit"][0].preferred_reading * scale
    tot_prev = extracted["total_profit"][1].preferred_reading * scale
    par_cur = extracted["parent_profit"][0].preferred_reading * scale
    par_prev = extracted["parent_profit"][1].preferred_reading * scale
    nci_cur = extracted["nci"][0].preferred_reading * scale
    nci_prev = extracted["nci"][1].preferred_reading * scale

    if not _close(par_cur + nci_cur, tot_cur, tol):
        return None
    if not _close(par_prev + nci_prev, tot_prev, tol):
        return None

    eps_verified = False
    if "basic_eps" in extracted and "basic_shares" in extracted:
        eps_c, eps_p = extracted["basic_eps"]
        sh_c, sh_p = extracted["basic_shares"]
        if not _eps_matches(
            par_cur,
            sh_c.preferred_reading * share_scale,
            eps_c.preferred_reading,
            eps_unit,
            eps_c.decimals,
        ):
            return None
        if not _eps_matches(
            par_prev,
            sh_p.preferred_reading * share_scale,
            eps_p.preferred_reading,
            eps_unit,
            eps_p.decimals,
        ):
            return None
        eps_verified = True

    return {
        "scale": scale,
        "parent_cur": par_cur,
        "parent_prev": par_prev,
        "total_cur": tot_cur,
        "total_prev": tot_prev,
        "nci_cur": nci_cur,
        "nci_prev": nci_prev,
        "explicit_ordinary_attribution": explicit_ordinary_attribution,
        "eps_verified": eps_verified,
    }


def _extract_six_k_case(
    store: FilingsStore,
    source_key: str,
    *,
    end: str,
    prior_end: str,
    fy_end: str,
    year: int,
    quarter: int,
    ytd_months: int,
    currency: str,
    fy_annual: float,
    observations: Sequence[dict[str, Any]],
    at1_obs: _ObsAt1Evidence,
) -> dict[str, Any] | None:
    if at1_obs.has_nonzero_any:
        return None
    today = date.today().isoformat()
    expected_fp = f"{year}Q{quarter}"
    rows = store.conn.execute(
        """
        SELECT document_id, filing_date, fiscal_period, period_end
        FROM documents
        WHERE source_key = ?
          AND adapter = 'sec_edgar'
          AND form_type LIKE '6-K%'
          AND source_bytes >= 100000
          AND filing_date <> 'undated'
        ORDER BY filing_date DESC, document_id
        LIMIT 24
        """,
        (source_key,),
    ).fetchall()

    candidates: list[dict[str, Any]] = []
    for row in rows:
        filed = str(row["filing_date"])[:10]
        if not (end <= filed <= today):
            continue
        fp = str(row["fiscal_period"] or "")
        if fp and re.fullmatch(r"\d{4}Q[1-4]", fp) and fp != expected_fp:
            continue
        pe = str(row["period_end"] or "")
        if pe and _ISO_DATE_RE.fullmatch(pe) and pe != end:
            continue

        doc_id = str(row["document_id"])
        sections = [s for s in store.get_sections(doc_id) if not s.ocr_used]
        if not sections:
            continue
        full_text = "\n".join(s.markdown for s in sections)
        if _six_k_has_at1_evidence(full_text):
            continue
        bs_equity_status = _six_k_verify_ordinary_equity_bs(
            full_text, end=end, fy_end=fy_end, currency=currency
        )
        if bs_equity_status == "failed":
            continue

        doc_hits: list[tuple[str, dict[str, Any]]] = []
        for sec in sections:
            for pre, table_rows in _iter_markdown_tables(sec.markdown):
                parsed = _parse_six_k_income_table(
                    pre,
                    table_rows,
                    end=end,
                    prior_end=prior_end,
                    ytd_months=ytd_months,
                    currency=currency,
                )
                if parsed is None:
                    continue
                has_positive_no_at1_proof = bs_equity_status == "verified" or (
                    bs_equity_status == "missing"
                    and bool(parsed["explicit_ordinary_attribution"])
                    and bool(parsed["eps_verified"])
                )
                if not has_positive_no_at1_proof:
                    continue
                if _prior_interim_obs_contradicts(
                    observations,
                    prior_end=prior_end,
                    ytd_months=ytd_months,
                    currency=currency,
                    parent_prev=float(parsed["parent_prev"]),
                    scale=float(parsed["scale"]),
                ):
                    continue
                doc_hits.append((sec.locator, parsed))
        if not doc_hits:
            continue
        ref_loc, ref = doc_hits[0]
        tol = _rounding_tol(ref["scale"], terms=2)
        if any(
            not _close(h["parent_cur"], ref["parent_cur"], tol)
            or not _close(h["parent_prev"], ref["parent_prev"], tol)
            for _loc, h in doc_hits[1:]
        ):
            return None
        candidates.append({"document_id": doc_id, "locator": ref_loc, **ref})

    if not candidates:
        return None
    ref = candidates[0]
    tol = _rounding_tol(ref["scale"], terms=2)
    if any(
        not _close(c["parent_cur"], ref["parent_cur"], tol)
        or not _close(c["parent_prev"], ref["parent_prev"], tol)
        for c in candidates[1:]
    ):
        return None

    value = round(fy_annual + ref["parent_cur"] - ref["parent_prev"], 6)
    return {
        "value": value,
        "parent_value": value,
        "period_end": end,
        "currency": currency,
        "document_id": ref["document_id"],
        "locator": ref["locator"],
        "detail": (
            f"Trailing 12M ordinary/parent profit from 6-K consolidated interim income statement "
            f"(excluding NCI): FY {fy_annual:,.0f} + {ytd_months}M {end} {ref['parent_cur']:,.0f} "
            f"- {ytd_months}M {prior_end} {ref['parent_prev']:,.0f} = {value:,.0f} {currency}."
        ),
    }


# ---------------------------------------------------------------------------
# PDF whitespace-aligned table helpers (Cases B & C)
# ---------------------------------------------------------------------------

_NUMERIC_CELL_RE = re.compile(
    r"(?:(?<!\w)(?:€|£|\$|US\$)?\s*\(\s*\d[\d,]*(?:\.\d+)?\s*\)"
    r"|(?<!\w)(?:€|£|\$|US\$)?\s*-?\d[\d,]*(?:\.\d+)?%?"
    r"|(?<!\S)[-–—−](?!\S))"
)


def _split_pdf_numeric_tail(line: str) -> tuple[str, list[PrintedNumber]]:
    """Split a whitespace-aligned PDF row into `(label_prefix, parsed_numeric_tokens)`."""
    tokens = [tok for tok in re.split(r"\s{2,}|\t+", line.strip()) if tok]
    if not tokens:
        return "", []

    # Collect trailing tokens that parse as printed numbers (splitting space-separated runs)
    parsed_tail: list[PrintedNumber] = []
    label_end = len(tokens)
    for idx in range(len(tokens) - 1, -1, -1):
        chunk = tokens[idx]
        sub_toks = chunk.split()
        sub_nums: list[PrintedNumber] = []
        split_at = len(sub_toks)
        for j in range(len(sub_toks) - 1, -1, -1):
            st = sub_toks[j]
            if st in PRINTED_NIL_VALUES:
                pn = parse_printed_number(st)
            elif re.search(r"[A-Za-z]", st):
                pn = None
            else:
                pn = parse_printed_number(st)
            if pn is None:
                break
            sub_nums.insert(0, pn)
            split_at = j
        if split_at == 0 and sub_nums:
            parsed_tail = sub_nums + parsed_tail
            label_end = idx
        elif sub_nums and split_at < len(sub_toks):
            # Trailing number(s) attached by a single space to the end of a label chunk
            parsed_tail = sub_nums + parsed_tail
            tokens[idx] = " ".join(sub_toks[:split_at])
            label_end = idx + 1
            break
        else:
            break
    label = " ".join(tokens[:label_end]).strip()
    return label, parsed_tail


def _parse_pdf_rows(lines: Sequence[str]) -> list[_ParsedRow]:
    """Stitch wrapped multi-line PDF rows into `(label, values)` records."""
    rows: list[_ParsedRow] = []
    pending_label: str = ""
    i = 0
    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()
        if not stripped or stripped.startswith("<!--"):
            pending_label = ""
            i += 1
            continue
        label, nums = _split_pdf_numeric_tail(raw)
        if nums:
            if pending_label and (
                not label
                or label.startswith("(")
                or label[0].islower()
                or re.search(
                    r"(?:[,\-/]|\b(?:of|to|for|the|and|in|per|on|as|by|from|excluding|attributable|owners|holders|company|period|year))$",
                    pending_label,
                    re.I,
                )
            ):
                full_label = f"{pending_label} {label}".strip()
            else:
                full_label = label
            pending_label = ""
            # Check for a trailing wrapped continuation line (short text, no numbers)
            if i + 1 < len(lines):
                nxt = lines[i + 1].strip()
                if nxt and not nxt.startswith("<!--"):
                    nxt_label, nxt_nums = _split_pdf_numeric_tail(lines[i + 1])
                    if (
                        not nxt_nums
                        and nxt_label
                        and len(nxt_label) <= 70
                        and not _SUBTABLE_HEADER_RE.match(nxt)
                        and (
                            nxt_label.startswith("(")
                            or nxt_label[0].islower()
                            or re.search(
                                r"^(?:the\s+|basis|shares|holders|treasury|excluding)",
                                nxt_label,
                                re.I,
                            )
                        )
                    ):
                        full_label = f"{full_label} {nxt_label}".strip()
                        i += 1
            if full_label:
                rows.append(_ParsedRow(label=re.sub(r"\s+", " ", full_label), values=tuple(nums)))
        else:
            if (
                not stripped.endswith(":")
                and not _SUBTABLE_HEADER_RE.match(stripped)
                and len(stripped) <= 120
            ):
                pending_label = f"{pending_label} {stripped}".strip() if pending_label else stripped
            else:
                pending_label = ""
        i += 1
    return rows


def _extract_group_column_slice(
    header_lines: Sequence[str],
    *,
    expected_dates: Sequence[str],
    allow_year_only: bool = False,
) -> tuple[int, int, int, bool, int] | None:
    """Locate `(total_cols, idx_0, idx_1, has_note_col, body_start_idx)` under Group scope.

    Handles both single-entity `Group` headers (`2` columns) and side-by-side `Group | Bank`
    headers (`4` columns, selecting only the `Group` slice). Returns `None` if ambiguous or
    non-Group.
    """
    has_note_col = any(re.search(r"\bNotes?\b", ln) for ln in header_lines)
    # Detect side-by-side Group / Bank column headers
    group_bank_line = next(
        (ln for ln in header_lines if re.search(r"\bGroup\b", ln) and re.search(r"\bBank\b", ln)),
        None,
    )
    bank_only = any(
        re.search(r"\bBank\b", ln)
        and not re.search(r"\bGroup\b", ln)
        and not re.search(r"\bBank\s+of\b", ln, re.I)
        for ln in header_lines
    )
    if bank_only and group_bank_line is None:
        return None

    # First try explicit full dates (e.g. `30.09.2026  30.09.2025` or `30.09.2026 30.09.2025 30.09.2026 30.09.2025`)
    for ln_idx, ln in enumerate(header_lines):
        found: list[tuple[int, str]] = []
        for pat in (_DOT_DATE_RE, _ISO_INLINE_RE, _SLASH_DATE_RE, _DMY_TEXT_RE, _MDY_TEXT_RE):
            for m in pat.finditer(ln):
                iso = _parse_single_date(m.group(0))
                if iso:
                    found.append((m.start(), iso))
            if found:
                break
        if len(found) >= 2:
            found.sort(key=lambda pair: pair[0])
            dates_only = [d for _x, d in found]
            body_start = ln_idx + 1
            if (
                body_start < len(header_lines)
                and re.fullmatch(r"[\s€£$0,.'a-zA-Z]*", header_lines[body_start].strip())
                and _detect_single_scale(header_lines[body_start]) is not None
            ):
                body_start += 1
            if group_bank_line is not None and len(found) == 4:
                g_pos = group_bank_line.find("Group")
                b_pos = group_bank_line.find("Bank")
                if g_pos < 0 or b_pos < 0 or g_pos >= b_pos:
                    return None
                # Left pair is Group, right pair is Bank
                group_dates = dates_only[:2]
                if tuple(group_dates) == tuple(expected_dates):
                    return 4, 0, 1, has_note_col, body_start
                return None
            if len(found) == len(set(dates_only)):
                idxs = [dates_only.index(d) for d in expected_dates if d in dates_only]
                if len(idxs) == len(expected_dates):
                    return len(found), idxs[0], idxs[1], has_note_col, body_start
            return None

    # Second: day+month header line(s) above a year-only column line:
    # - single shared day+month (`Nine months ended 30 September` / `2026  2025`)
    # - paired distinct day+months (`30 September   31 December` / `2026   2025`)
    header_text = " ".join(header_lines)
    dm_all = [
        (m.start(), int(m.group(1)), _MONTH_NUM[m.group(2).lower()])
        for m in _DM_NO_YEAR_RE.finditer(header_text)
    ]
    md_all = (
        [
            (m.start(), int(m.group(2)), _MONTH_NUM[m.group(1).lower()])
            for m in _MD_NO_YEAR_RE.finditer(header_text)
        ]
        if not dm_all
        else []
    )
    day_mos = dm_all or md_all

    if day_mos or allow_year_only:
        for ln_idx, ln in enumerate(header_lines):
            # Skip title lines that contain words other than years/notes/currency
            if re.search(r"\b(?:ended|as\s+at|for\s+the|statement|report)\b", ln, re.I):
                continue
            years = [int(m.group(1)) for m in re.finditer(r"\b(20\d{2})\b", ln)]
            if len(years) == 2 and years[0] != years[1]:
                body_start = ln_idx + 1
                if (
                    body_start < len(header_lines)
                    and _detect_single_scale(header_lines[body_start]) is not None
                ):
                    if not re.search(
                        r"\b(?:profit|income|loss|equity|assets|payment|total|weighted|basic)\b",
                        header_lines[body_start],
                        re.I,
                    ):
                        body_start += 1
                if len(day_mos) == 2:
                    col_dates = [
                        f"{yr:04d}-{mo:02d}-{dy:02d}"
                        for (_p, dy, mo), yr in zip(day_mos, years, strict=True)
                    ]
                    if tuple(col_dates) == tuple(expected_dates):
                        return 2, 0, 1, has_note_col, body_start
                elif len(day_mos) >= 1:
                    _p, dy, mo = day_mos[0]
                    col_dates = [f"{yr:04d}-{mo:02d}-{dy:02d}" for yr in years]
                    if tuple(col_dates) == tuple(expected_dates):
                        return 2, 0, 1, has_note_col, body_start
                elif allow_year_only:
                    exp_years = [int(d[:4]) for d in expected_dates]
                    if years == exp_years:
                        return 2, 0, 1, has_note_col, body_start
    return None


def _align_row_values(
    values: Sequence[PrintedNumber],
    *,
    total_cols: int,
    idx0: int,
    idx1: int,
    has_note_col: bool,
) -> tuple[PrintedNumber, PrintedNumber] | None:
    """Align a PDF row's trailing numbers to `(col[idx0], col[idx1])`, stripping a Note ref if present."""
    if len(values) == total_cols:
        return values[idx0], values[idx1]
    if has_note_col and len(values) == total_cols + 1:
        lead = values[0]
        if (
            not lead.parenthesized
            and not lead.explicit_sign
            and not lead.percent
            and lead.decimals == 0
            and 1 <= lead.preferred_reading <= 99
        ):
            return values[idx0 + 1], values[idx1 + 1]
    return None


def _split_page_subtables(markdown: str) -> list[list[str]]:
    """Split a PDF page into sub-blocks starting at `NOTE N` or numbered `N. Heading` lines."""
    lines = markdown.splitlines()
    blocks: list[list[str]] = []
    current: list[str] = []
    for ln in lines:
        if _SUBTABLE_HEADER_RE.match(ln) and current:
            blocks.append(current)
            current = [ln]
        else:
            current.append(ln)
    if current:
        blocks.append(current)
    return blocks


# ---------------------------------------------------------------------------
# PDF Page Parsers (IS, EPS Note, BS AT1, SOCE AT1, Recon AT1, FY AR)
# ---------------------------------------------------------------------------


def _parse_pdf_income_page(
    locator: str,
    markdown: str,
    *,
    end: str,
    prior_end: str,
    ytd_months: int,
    currency: str,
) -> _PdfIncomePage | None:
    lines = markdown.splitlines()
    head_zone = "\n".join(lines[:16])
    if not _PDF_IS_HEADING_RE.search(head_zone):
        return None
    if _PDF_SCOPE_REJECT_RE.search(head_zone):
        return None
    if _has_comparative_restatement("\n".join(lines[:18])) or _PAGE_RESTATEMENT_RE.search(markdown):
        return None
    if re.search(r"\bunderlying\s+basis\b", head_zone, re.I) and not re.search(
        r"\bstatutory\s+basis\b", head_zone, re.I
    ):
        return None
    if not re.search(r"\b(?:consolidated|group)\b", head_zone, re.I):
        return None

    durs = _detect_duration_months(head_zone)
    if durs != {ytd_months}:
        return None

    ccy = _detect_single_currency(head_zone)
    scale = _detect_single_scale(head_zone)
    if ccy != currency or scale is None:
        return None

    col_spec = _extract_group_column_slice(lines[:18], expected_dates=(end, prior_end))
    if col_spec is None:
        return None
    total_cols, idx0, idx1, has_note, body_start = col_spec

    parsed_rows = _parse_pdf_rows(lines[body_start:])
    total_vals: tuple[PrintedNumber, PrintedNumber] | None = None
    parent_vals: tuple[PrintedNumber, PrintedNumber] | None = None
    nci_vals: tuple[PrintedNumber, PrintedNumber] | None = None
    eps_vals: tuple[PrintedNumber, PrintedNumber] | None = None
    eps_unit = 1.0

    for pr in parsed_rows:
        aligned = _align_row_values(
            pr.values, total_cols=total_cols, idx0=idx0, idx1=idx1, has_note_col=has_note
        )
        if aligned is None:
            continue
        lbl = pr.label
        if _TOTAL_PROFIT_RE.fullmatch(lbl):
            if total_vals is not None:
                if (
                    total_vals[0].preferred_reading != aligned[0].preferred_reading
                    or total_vals[1].preferred_reading != aligned[1].preferred_reading
                ):
                    return None
            else:
                total_vals = aligned
        elif _PARENT_PROFIT_RE.fullmatch(lbl):
            if parent_vals is not None:
                return None
            parent_vals = aligned
        elif _NCI_PROFIT_RE.fullmatch(lbl):
            if nci_vals is not None:
                return None
            nci_vals = aligned
        elif (
            _BASIC_EPS_RE.fullmatch(lbl)
            and "diluted" not in lbl.lower()
            or (re.search(r"^earnings\s+per\s+share\b", lbl, re.I) and "basic" in lbl.lower())
        ):
            if eps_vals is None:
                eps_vals = aligned
                eps_unit = _eps_unit_from_text(lbl)

    if total_vals is None or parent_vals is None or nci_vals is None:
        return None

    tol = _rounding_tol(scale, terms=3)
    tot_cur = total_vals[0].preferred_reading * scale
    tot_prev = total_vals[1].preferred_reading * scale
    par_cur = parent_vals[0].preferred_reading * scale
    par_prev = parent_vals[1].preferred_reading * scale
    nci_cur = nci_vals[0].preferred_reading * scale
    nci_prev = nci_vals[1].preferred_reading * scale

    if not _close(par_cur + nci_cur, tot_cur, tol) or not _close(
        par_prev + nci_prev, tot_prev, tol
    ):
        return None

    return _PdfIncomePage(
        locator=locator,
        currency=currency,
        scale=scale,
        total_cur=tot_cur,
        total_prev=tot_prev,
        parent_cur=par_cur,
        parent_prev=par_prev,
        nci_cur=nci_cur,
        nci_prev=nci_prev,
        basic_eps_cur=eps_vals[0].preferred_reading if eps_vals else None,
        basic_eps_prev=eps_vals[1].preferred_reading if eps_vals else None,
        eps_unit=eps_unit,
    )


def _parse_pdf_eps_note_page(
    locator: str,
    markdown: str,
    *,
    end: str,
    prior_end: str,
    ytd_months: int,
    currency: str,
    fallback_scale: float,
) -> _PdfEpsNote | None:
    if re.search(r"\btable\s+of\s+contents\b", markdown, re.I):
        return None
    if not re.search(r"\bearnings\s+per\s+share\b", markdown, re.I):
        return None

    page_head = "\n".join(markdown.splitlines()[:6])
    if _PDF_SCOPE_REJECT_RE.search(page_head):
        return None

    for block in _split_page_subtables(markdown):
        block_text = "\n".join(block)
        if not re.search(r"\bearnings\s+per\s+share\b", block_text, re.I):
            continue
        if _PDF_SCOPE_REJECT_RE.search("\n".join(block[:6])):
            continue
        if _has_comparative_restatement("\n".join(block[:14])) or _PAGE_RESTATEMENT_RE.search(
            block_text
        ):
            continue
        durs = _detect_duration_months("\n".join(block[:12]))
        if durs != {ytd_months}:
            continue
        col_spec = _extract_group_column_slice(block[:12], expected_dates=(end, prior_end))
        if col_spec is None:
            continue
        total_cols, idx0, idx1, has_note, body_start = col_spec

        # Scale/currency may be explicit in the EPS block or inherited from the same doc's IS
        blk_ccy = _detect_single_currency(block_text)
        if blk_ccy is not None and blk_ccy != currency:
            continue
        blk_scale = _detect_single_scale("\n".join(block[:14]))
        scale = blk_scale if blk_scale is not None else fallback_scale

        rows = _parse_pdf_rows(block[body_start:])
        parent_vals: tuple[PrintedNumber, PrintedNumber] | None = None
        at1_vals: tuple[PrintedNumber, PrintedNumber] | None = None
        ordinary_vals: tuple[PrintedNumber, PrintedNumber] | None = None
        eps_num_vals: tuple[PrintedNumber, PrintedNumber] | None = None
        shares_vals: tuple[PrintedNumber, PrintedNumber] | None = None
        basic_eps_vals: tuple[PrintedNumber, PrintedNumber] | None = None
        share_scale = 1.0
        eps_unit = 1.0
        row_scale_override: float | None = None

        for pr in rows:
            aligned = _align_row_values(
                pr.values, total_cols=total_cols, idx0=idx0, idx1=idx1, has_note_col=has_note
            )
            if aligned is None:
                continue
            lbl = pr.label
            if _AT1_DEDUCTION_RE.fullmatch(lbl):
                at1_vals = aligned
            elif _ORDINARY_PROFIT_RE.fullmatch(lbl):
                ordinary_vals = aligned
                sc = _detect_single_scale(lbl)
                if sc is not None:
                    row_scale_override = sc
            elif _EPS_NUMERATOR_EQUITY_RE.fullmatch(lbl):
                parent_vals = aligned
                sc = _detect_single_scale(lbl)
                if sc is not None:
                    row_scale_override = sc
            elif _EPS_NUMERATOR_PARENT_RE.fullmatch(lbl):
                eps_num_vals = aligned
                sc = _detect_single_scale(lbl)
                if sc is not None:
                    row_scale_override = sc
            elif _WEIGHTED_SHARES_RE.fullmatch(lbl) and (
                "basic" in lbl.lower() or "diluted" not in lbl.lower()
            ):
                if shares_vals is None:
                    shares_vals = aligned
                    share_scale = _share_scale_from_text(lbl)
            elif _BASIC_EPS_RE.fullmatch(lbl) and ("basic" in lbl.lower()):
                if basic_eps_vals is None:
                    basic_eps_vals = aligned
                    eps_unit = _eps_unit_from_text(lbl)

        if row_scale_override is not None:
            scale = row_scale_override
        if shares_vals is None or basic_eps_vals is None:
            continue

        explicit_ordinary = ordinary_vals is not None
        if ordinary_vals is not None:
            ord_cur = ordinary_vals[0].preferred_reading * scale
            ord_prev = ordinary_vals[1].preferred_reading * scale
        elif eps_num_vals is not None:
            ord_cur = eps_num_vals[0].preferred_reading * scale
            ord_prev = eps_num_vals[1].preferred_reading * scale
        else:
            continue

        par_cur = parent_vals[0].preferred_reading * scale if parent_vals else None
        par_prev = parent_vals[1].preferred_reading * scale if parent_vals else None
        at1_cur = abs(at1_vals[0].preferred_reading) * scale if at1_vals else None
        at1_prev = abs(at1_vals[1].preferred_reading) * scale if at1_vals else None

        tol = _rounding_tol(scale, terms=2)
        if at1_cur is not None and at1_prev is not None:
            if par_cur is None or par_prev is None:
                continue
            if not _close(par_cur - at1_cur, ord_cur, tol) or not _close(
                par_prev - at1_prev, ord_prev, tol
            ):
                continue

        sh_cur = shares_vals[0].preferred_reading * share_scale
        sh_prev = shares_vals[1].preferred_reading * share_scale
        eps_cur = basic_eps_vals[0].preferred_reading
        eps_prev = basic_eps_vals[1].preferred_reading
        eps_dec = min(basic_eps_vals[0].decimals, basic_eps_vals[1].decimals)

        if not _eps_matches(ord_cur, sh_cur, eps_cur, eps_unit, eps_dec):
            continue
        if not _eps_matches(ord_prev, sh_prev, eps_prev, eps_unit, eps_dec):
            continue

        return _PdfEpsNote(
            locator=locator,
            currency=currency,
            scale=scale,
            parent_cur=par_cur,
            parent_prev=par_prev,
            at1_cur=at1_cur,
            at1_prev=at1_prev,
            ordinary_cur=ord_cur,
            ordinary_prev=ord_prev,
            shares_cur=sh_cur,
            shares_prev=sh_prev,
            basic_eps_cur=eps_cur,
            basic_eps_prev=eps_prev,
            eps_unit=eps_unit,
            eps_decimals=eps_dec,
            explicit_ordinary_label=explicit_ordinary,
        )
    return None


def _parse_pdf_bs_at1_balances(
    sections: Sequence[tuple[str, str]],
    *,
    end: str,
    fy_end: str,
    currency: str,
) -> tuple[float, float] | None:
    """Return `(cur_at1_balance, fy_at1_balance)` from Group balance sheet, or `None`."""
    hits: list[tuple[float, float, float]] = []
    for _loc, md in sections:
        lines = md.splitlines()
        head = "\n".join(lines[:14])
        if not _PDF_BS_HEADING_RE.search(head) or _PDF_SCOPE_REJECT_RE.search(head):
            continue
        if _has_comparative_restatement("\n".join(lines[:16])) or _PAGE_RESTATEMENT_RE.search(md):
            continue
        if not re.search(r"\b(?:consolidated|group)\b", head, re.I):
            continue
        ccy = _detect_single_currency(head)
        scale = _detect_single_scale(head)
        if ccy != currency or scale is None:
            continue
        col_spec = _extract_group_column_slice(lines[:16], expected_dates=(end, fy_end))
        if col_spec is None:
            continue
        total_cols, idx0, idx1, has_note, body_start = col_spec
        for pr in _parse_pdf_rows(lines[body_start:]):
            if not _AT1_BS_ROW_RE.fullmatch(pr.label):
                continue
            aligned = _align_row_values(
                pr.values, total_cols=total_cols, idx0=idx0, idx1=idx1, has_note_col=has_note
            )
            if aligned is not None:
                hits.append(
                    (
                        aligned[0].preferred_reading * scale,
                        aligned[1].preferred_reading * scale,
                        scale,
                    )
                )
                break
    if not hits:
        return None
    c0, f0, sc0 = hits[0]
    tol = _rounding_tol(sc0, terms=2)
    if any(not _close(c, c0, tol) or not _close(f, f0, tol) for c, f, _s in hits[1:]):
        return None
    return c0, f0


def _parse_soce_at1_coupon(
    sections: Sequence[tuple[str, str]],
    *,
    year: int,
    period_end: str,
    expected_parent_profit: float,
    currency: str,
) -> tuple[str, float] | None:
    """Extract AT1 coupon outflow from Interim Consolidated Statement of Changes in Equity."""
    day_mo_end = _format_day_month_year_variants(period_end)
    hits: list[tuple[str, float, float]] = []
    for loc, md in sections:
        lines = md.splitlines()
        head = "\n".join(lines[:16])
        if not _PDF_SOCE_HEADING_RE.search(head) or _PDF_SCOPE_REJECT_RE.search(head):
            continue
        if _has_comparative_restatement(head) or _PAGE_RESTATEMENT_RE.search(md):
            continue
        if not re.search(rf"\b1\s+January\s+{year}\b", md, re.I):
            continue
        if not any(re.search(pat, md, re.I) for pat in day_mo_end):
            continue
        ccy = _detect_single_currency(head)
        scale = _detect_single_scale(head)
        if ccy != currency or scale is None:
            continue
        rows = _parse_pdf_rows(lines[6:])
        tol = _rounding_tol(scale, terms=2)
        profit_verified = False
        coupon_val: float | None = None
        for pr in rows:
            if _TOTAL_PROFIT_RE.fullmatch(pr.label):
                if any(
                    _close(v.preferred_reading * scale, expected_parent_profit, tol)
                    for v in pr.values
                ):
                    profit_verified = True
            elif _AT1_COUPON_ROW_RE.fullmatch(pr.label):
                non_zero = [
                    v.preferred_reading for v in pr.values if not v.nil and v.preferred_reading != 0
                ]
                if not non_zero or any(v > 0 for v in non_zero):
                    return None
                mags = {abs(v) for v in non_zero}
                if len(mags) != 1:
                    return None
                coupon_val = next(iter(mags)) * scale
        if profit_verified and coupon_val is not None:
            hits.append((loc, coupon_val, scale))
    if not hits:
        return None
    loc0, val0, sc0 = hits[0]
    tol = _rounding_tol(sc0, terms=2)
    if any(not _close(v, val0, tol) for _l, v, _s in hits[1:]):
        return None
    return loc0, val0


def _parse_recon_at1_coupon(
    sections: Sequence[tuple[str, str]],
    *,
    end: str,
    prior_end: str,
    ytd_months: int,
    expected_cur_parent: float,
    expected_prev_parent: float,
    currency: str,
) -> tuple[str, float, float] | None:
    """Extract `(locator, cur_at1, prev_at1)` from a same-document reconciliation to statutory parent profit."""
    hits: list[tuple[str, float, float, float]] = []
    for loc, md in sections:
        if "reconcil" not in md.lower() or "at1" not in md.lower():
            continue
        for block in _split_page_subtables(md):
            btext = "\n".join(block)
            if "at1" not in btext.lower() or "reconcil" not in btext.lower():
                continue
            if _has_comparative_restatement("\n".join(block[:14])) or _PAGE_RESTATEMENT_RE.search(
                btext
            ):
                continue
            durs = _detect_duration_months("\n".join(block[:12]))
            if durs != {ytd_months}:
                continue
            ccy = _detect_single_currency("\n".join(block[:14]))
            scale = _detect_single_scale("\n".join(block[:14]))
            if ccy != currency or scale is None:
                continue
            col_spec = _extract_group_column_slice(block[:14], expected_dates=(end, prior_end))
            if col_spec is None:
                continue
            total_cols, idx0, idx1, has_note, body_start = col_spec
            at1_pair: tuple[float, float] | None = None
            parent_tied = False
            tol = _rounding_tol(scale, terms=2)
            for pr in _parse_pdf_rows(block[body_start:]):
                aligned = _align_row_values(
                    pr.values, total_cols=total_cols, idx0=idx0, idx1=idx1, has_note_col=has_note
                )
                if aligned is None:
                    continue
                if _AT1_COUPON_ROW_RE.fullmatch(pr.label):
                    at1_pair = (
                        abs(aligned[0].preferred_reading) * scale,
                        abs(aligned[1].preferred_reading) * scale,
                    )
                elif _RECON_PARENT_RE.fullmatch(pr.label):
                    if _close(
                        aligned[0].preferred_reading * scale, expected_cur_parent, tol
                    ) and _close(aligned[1].preferred_reading * scale, expected_prev_parent, tol):
                        parent_tied = True
            if at1_pair is not None and parent_tied:
                hits.append((loc, at1_pair[0], at1_pair[1], scale))
    if not hits:
        return None
    loc0, c0, p0, sc0 = hits[0]
    tol = _rounding_tol(sc0, terms=2)
    if any(not _close(c, c0, tol) or not _close(p, p0, tol) for _l, c, p, _s in hits[1:]):
        return None
    return loc0, c0, p0


def _format_day_month_year_variants(iso_date: str) -> tuple[str, ...]:
    yr, mo, dy = int(iso_date[:4]), int(iso_date[5:7]), int(iso_date[8:10])
    month_full = {
        3: "March",
        6: "June",
        9: "September",
        12: "December",
    }[mo]
    return (
        rf"\b{dy}\s+{month_full}\s+{yr}\b",
        rf"\b{month_full}\s+{dy},?\s+{yr}\b",
        rf"\b{dy:02d}\.{mo:02d}\.{yr}\b",
    )


def _find_fy_annual_eps_and_at1(
    store: FilingsStore,
    source_key: str,
    *,
    prev_year: int,
    fy_annual: float,
    currency: str,
) -> tuple[str, _FyEpsNote, str, float] | None:
    """Locate consolidated FY annual report EPS note + AT1 coupon matching `fy_annual`."""
    rows = store.conn.execute(
        """
        SELECT document_id, fiscal_period, period_end, filing_date
        FROM documents
        WHERE source_key = ?
          AND source_mime = 'application/pdf'
          AND form_family = 'annual_report'
        ORDER BY filing_date DESC, document_id
        LIMIT 12
        """,
        (source_key,),
    ).fetchall()

    exp_dates = (f"{prev_year}-12-31", f"{prev_year - 1}-12-31")
    matches: list[tuple[str, _FyEpsNote, str, float]] = []

    for row in rows:
        fp = str(row["fiscal_period"] or "")
        if fp and re.fullmatch(r"\d{4}FY", fp) and fp != f"{prev_year}FY":
            continue
        doc_id = str(row["document_id"])
        sections = [(s.locator, s.markdown) for s in store.get_sections(doc_id) if not s.ocr_used]
        if not sections:
            continue

        fy_eps_hits: list[_FyEpsNote] = []
        fy_at1_hits: list[tuple[str, float, float]] = []

        for loc, md in sections:
            low = md.lower()
            # 1. Consolidated FY EPS Note
            if (
                "earnings per share" in low
                and "notes to the consolidated financial statements" in low
            ):
                for block in _split_page_subtables(md):
                    btext = "\n".join(block)
                    if "earnings per share" not in btext.lower():
                        continue
                    if _has_comparative_restatement(
                        "\n".join(block[:14])
                    ) or _PAGE_RESTATEMENT_RE.search(btext):
                        continue
                    col_spec = _extract_group_column_slice(
                        block[:14], expected_dates=exp_dates, allow_year_only=True
                    )
                    if col_spec is None:
                        continue
                    total_cols, idx0, idx1, has_note, body_start = col_spec
                    blk_ccy = _detect_single_currency(btext)
                    if blk_ccy != currency:
                        continue
                    blk_scale = _detect_single_scale(btext)
                    if blk_scale is None:
                        continue
                    num_val: PrintedNumber | None = None
                    sh_val: PrintedNumber | None = None
                    eps_val: PrintedNumber | None = None
                    sh_scale = 1.0
                    eps_unit = 1.0
                    for pr in _parse_pdf_rows(block[body_start:]):
                        aligned = _align_row_values(
                            pr.values,
                            total_cols=total_cols,
                            idx0=idx0,
                            idx1=idx1,
                            has_note_col=has_note,
                        )
                        if aligned is None:
                            continue
                        lbl = pr.label
                        if _EPS_NUMERATOR_PARENT_RE.fullmatch(lbl) and num_val is None:
                            num_val = aligned[0]
                            sc = _detect_single_scale(lbl)
                            if sc is not None:
                                blk_scale = sc
                        elif (
                            _WEIGHTED_SHARES_RE.fullmatch(lbl)
                            and "diluted" not in lbl.lower()
                            and sh_val is None
                        ):
                            sh_val = aligned[0]
                            sh_scale = _share_scale_from_text(lbl)
                        elif (
                            _BASIC_EPS_RE.fullmatch(lbl)
                            and "diluted" not in lbl.lower()
                            and eps_val is None
                        ):
                            eps_val = aligned[0]
                            eps_unit = _eps_unit_from_text(lbl)
                    if num_val is None or sh_val is None or eps_val is None:
                        continue
                    parent_fy = num_val.preferred_reading * blk_scale
                    tol = _rounding_tol(blk_scale, terms=2)
                    if not _close(parent_fy, fy_annual, tol):
                        continue
                    shares_fy = sh_val.preferred_reading * sh_scale
                    if not _eps_matches(
                        parent_fy, shares_fy, eps_val.preferred_reading, eps_unit, eps_val.decimals
                    ):
                        continue
                    fy_eps_hits.append(
                        _FyEpsNote(
                            locator=loc,
                            currency=currency,
                            scale=blk_scale,
                            parent_fy=parent_fy,
                            shares_fy=shares_fy,
                            basic_eps_fy=eps_val.preferred_reading,
                            eps_unit=eps_unit,
                            eps_decimals=eps_val.decimals,
                        )
                    )

            # 2. Consolidated Statement of Cash Flows AT1 coupon outflow
            if _PDF_CF_HEADING_RE.search(
                "\n".join(md.splitlines()[:10])
            ) and not _PDF_SCOPE_REJECT_RE.search("\n".join(md.splitlines()[:10])):
                lines = md.splitlines()
                head = "\n".join(lines[:14])
                if _has_comparative_restatement(head) or _PAGE_RESTATEMENT_RE.search(md):
                    continue
                ccy = _detect_single_currency(head)
                scale = _detect_single_scale(head)
                if ccy == currency and scale is not None:
                    col_spec = _extract_group_column_slice(
                        lines[:14], expected_dates=exp_dates, allow_year_only=True
                    )
                    if col_spec is not None:
                        total_cols, idx0, idx1, has_note, body_start = col_spec
                        for pr in _parse_pdf_rows(lines[body_start:]):
                            if not _AT1_COUPON_ROW_RE.fullmatch(pr.label):
                                continue
                            aligned = _align_row_values(
                                pr.values,
                                total_cols=total_cols,
                                idx0=idx0,
                                idx1=idx1,
                                has_note_col=has_note,
                            )
                            if aligned is not None and aligned[0].preferred_reading < 0:
                                fy_at1_hits.append(
                                    (loc, abs(aligned[0].preferred_reading) * scale, scale)
                                )

        if not fy_eps_hits or not fy_at1_hits:
            continue
        eps0 = fy_eps_hits[0]
        at1_loc, at1_val, at1_sc = fy_at1_hits[0]
        tol = _rounding_tol(at1_sc, terms=2)
        if any(not _close(v, at1_val, tol) for _l, v, _s in fy_at1_hits[1:]):
            return None
        matches.append((doc_id, eps0, at1_loc, at1_val))

    if not matches:
        return None
    ref = matches[0]
    tol = _rounding_tol(ref[1].scale, terms=2)
    if any(not _close(m[3], ref[3], tol) for m in matches[1:]):
        return None
    return ref


def _extract_pdf_cases(
    store: FilingsStore,
    source_key: str,
    *,
    end: str,
    prior_end: str,
    fy_end: str,
    year: int,
    quarter: int,
    ytd_months: int,
    currency: str,
    fy_annual: float,
    observations: Sequence[dict[str, Any]],
    at1_obs: _ObsAt1Evidence,
) -> dict[str, Any] | None:
    today = date.today().isoformat()
    expected_fp = f"{year}Q{quarter}"
    rows = store.conn.execute(
        """
        SELECT document_id, form_family, form_type, fiscal_period, period_end, filing_date, title
        FROM documents
        WHERE source_key = ?
          AND source_mime = 'application/pdf'
          AND form_family IN ('financial_statements', 'interim_report', 'quarterly_report', 'results_release')
        ORDER BY filing_date DESC, document_id
        LIMIT 30
        """,
        (source_key,),
    ).fetchall()

    candidates: list[dict[str, Any]] = []
    for row in rows:
        filed = str(row["filing_date"] or "undated")
        if filed != "undated" and not (end <= filed[:10] <= today):
            continue
        fp = str(row["fiscal_period"] or "")
        if fp:
            if re.fullmatch(r"\d{4}FY", fp):
                continue
            if re.fullmatch(r"\d{4}Q[1-4]", fp) and fp != expected_fp:
                continue
            if re.fullmatch(r"\d{4}H1", fp) and not (quarter == 2 and fp[:4] == str(year)):
                continue

        doc_id = str(row["document_id"])
        sections = [(s.locator, s.markdown) for s in store.get_sections(doc_id) if not s.ocr_used]
        if not sections:
            continue

        is_pages = [
            p
            for loc, md in sections
            if (
                p := _parse_pdf_income_page(
                    loc,
                    md,
                    end=end,
                    prior_end=prior_end,
                    ytd_months=ytd_months,
                    currency=currency,
                )
            )
            is not None
        ]
        if not is_pages:
            continue
        is_ref = is_pages[0]
        tol = _rounding_tol(is_ref.scale, terms=2)
        if any(
            not _close(p.parent_cur, is_ref.parent_cur, tol)
            or not _close(p.parent_prev, is_ref.parent_prev, tol)
            for p in is_pages[1:]
        ):
            return None

        eps_notes = [
            e
            for loc, md in sections
            if (
                e := _parse_pdf_eps_note_page(
                    loc,
                    md,
                    end=end,
                    prior_end=prior_end,
                    ytd_months=ytd_months,
                    currency=currency,
                    fallback_scale=is_ref.scale,
                )
            )
            is not None
        ]
        if not eps_notes:
            continue
        eps_ref = eps_notes[0]
        eps_tol = max(tol, _rounding_tol(eps_ref.scale, terms=2))
        if any(
            not _close(e.ordinary_cur, eps_ref.ordinary_cur, eps_tol)
            or not _close(e.ordinary_prev, eps_ref.ordinary_prev, eps_tol)
            for e in eps_notes[1:]
        ):
            return None

        # Cross-check EPS between IS and EPS note when IS prints basic EPS
        if is_ref.basic_eps_cur is not None and is_ref.basic_eps_prev is not None:
            if is_ref.eps_unit != eps_ref.eps_unit:
                continue
            eps_step = 10.0 ** (-max(0, eps_ref.eps_decimals))
            if not _close(is_ref.basic_eps_cur, eps_ref.basic_eps_cur, eps_step) or not _close(
                is_ref.basic_eps_prev, eps_ref.basic_eps_prev, eps_step
            ):
                continue

        if _prior_interim_obs_contradicts(
            observations,
            prior_end=prior_end,
            ytd_months=ytd_months,
            currency=currency,
            parent_prev=is_ref.parent_prev,
            scale=is_ref.scale,
        ):
            continue

        bs_at1 = _parse_pdf_bs_at1_balances(sections, end=end, fy_end=fy_end, currency=currency)

        # ---- Case B: EPS note deducts AT1 directly (or explicitly labels ordinary profit) ----
        if eps_ref.at1_cur is not None and eps_ref.at1_prev is not None:
            if at1_obs.has_nonzero_prev_year or at1_obs.ytd_at1_conflict:
                continue
            if at1_obs.ytd_cur_at1 is not None and not _close(
                at1_obs.ytd_cur_at1, eps_ref.at1_cur, eps_tol
            ):
                continue
            if eps_ref.parent_cur is None or eps_ref.parent_prev is None:
                continue
            if not _close(eps_ref.parent_cur, is_ref.parent_cur, eps_tol) or not _close(
                eps_ref.parent_prev, is_ref.parent_prev, eps_tol
            ):
                continue
            # Verify prior FY had zero AT1 before combining with FY parent net income
            if bs_at1 is None:
                continue
            _cur_bs_at1, fy_bs_at1 = bs_at1
            if fy_bs_at1 != 0.0 or eps_ref.at1_prev != 0.0:
                continue
            parent_val = round(fy_annual + is_ref.parent_cur - is_ref.parent_prev, 6)
            ord_val = round(fy_annual + eps_ref.ordinary_cur - eps_ref.ordinary_prev, 6)
            at1_val = round(parent_val - ord_val, 6)
            candidates.append(
                {
                    "value": ord_val,
                    "parent_value": parent_val,
                    "at1_coupon": at1_val,
                    "period_end": end,
                    "currency": currency,
                    "document_id": doc_id,
                    "locator": f"{is_ref.locator},{eps_ref.locator}",
                    "scale": eps_ref.scale,
                    "detail": (
                        f"Trailing 12M ordinary shareholder profit from group interim income statement "
                        f"({is_ref.locator}) and EPS note ({eps_ref.locator}) after AT1 distributions "
                        f"(prior FY AT1 balance verified nil): FY {fy_annual:,.0f} + {ytd_months}M {end} "
                        f"{eps_ref.ordinary_cur:,.0f} - {ytd_months}M {prior_end} "
                        f"{eps_ref.ordinary_prev:,.0f} = {ord_val:,.0f} {currency} "
                        f"(AT1 deducted: {at1_val:,.0f} {currency})."
                    ),
                }
            )
            continue

        # ---- Case C: Statutory IS + interim EPS note on parent profit, AT1 coupon separate ----
        if not _close(eps_ref.ordinary_cur, is_ref.parent_cur, eps_tol) or not _close(
            eps_ref.ordinary_prev, is_ref.parent_prev, eps_tol
        ):
            continue
        if bs_at1 is None or (bs_at1[0] <= 0.0 and bs_at1[1] <= 0.0):
            continue

        soce_cur = _parse_soce_at1_coupon(
            sections,
            year=year,
            period_end=end,
            expected_parent_profit=is_ref.parent_cur,
            currency=currency,
        )
        soce_prev = _parse_soce_at1_coupon(
            sections,
            year=year - 1,
            period_end=prior_end,
            expected_parent_profit=is_ref.parent_prev,
            currency=currency,
        )
        recon_at1 = _parse_recon_at1_coupon(
            sections,
            end=end,
            prior_end=prior_end,
            ytd_months=ytd_months,
            expected_cur_parent=is_ref.parent_cur,
            expected_prev_parent=is_ref.parent_prev,
            currency=currency,
        )

        if soce_cur is not None and soce_prev is not None:
            at1_cur, at1_prev = soce_cur[1], soce_prev[1]
            at1_locs = [soce_cur[0], soce_prev[0]]
            if recon_at1 is not None:
                if not _close(recon_at1[1], at1_cur, eps_tol) or not _close(
                    recon_at1[2], at1_prev, eps_tol
                ):
                    return None
        elif recon_at1 is not None:
            at1_cur, at1_prev = recon_at1[1], recon_at1[2]
            at1_locs = [recon_at1[0]]
        else:
            continue

        fy_support = _find_fy_annual_eps_and_at1(
            store,
            source_key,
            prev_year=year - 1,
            fy_annual=fy_annual,
            currency=currency,
        )
        if fy_support is None:
            continue
        fy_doc_id, fy_eps, fy_cf_loc, fy_at1 = fy_support
        if at1_obs.fy_at1_conflict or at1_obs.ytd_at1_conflict:
            continue
        if at1_obs.fy_at1_value is not None and not _close(
            at1_obs.fy_at1_value, fy_at1, max(eps_tol, _rounding_tol(fy_eps.scale, terms=2))
        ):
            continue
        if at1_obs.ytd_cur_at1 is not None and not _close(at1_obs.ytd_cur_at1, at1_cur, eps_tol):
            continue
        if at1_obs.ytd_prev_at1 is not None and not _close(at1_obs.ytd_prev_at1, at1_prev, eps_tol):
            continue

        parent_val = round(fy_annual + is_ref.parent_cur - is_ref.parent_prev, 6)
        at1_trailing = round(fy_at1 + at1_cur - at1_prev, 6)
        ord_val = round(parent_val - at1_trailing, 6)
        locs = sorted(
            {is_ref.locator, eps_ref.locator, *at1_locs},
            key=lambda s: (
                (0, int(s.split(":")[1]))
                if s.startswith("page:") and s.split(":")[1].isdigit()
                else (1, s)
            ),
        )
        candidates.append(
            {
                "value": ord_val,
                "parent_value": parent_val,
                "at1_coupon": at1_trailing,
                "period_end": end,
                "currency": currency,
                "document_id": doc_id,
                "locator": ",".join(locs),
                "scale": is_ref.scale,
                "detail": (
                    f"Trailing 12M ordinary shareholder profit from statutory consolidated income "
                    f"statement ({is_ref.locator}) and EPS note ({eps_ref.locator}), reconciled to "
                    f"FY annual report EPS note ({fy_doc_id} {fy_eps.locator}): parent profit "
                    f"excluding NCI = FY {fy_annual:,.0f} + {ytd_months}M {end} {is_ref.parent_cur:,.0f} "
                    f"- {ytd_months}M {prior_end} {is_ref.parent_prev:,.0f} = {parent_val:,.0f} {currency}; "
                    f"less separate AT1 coupon ({fy_doc_id} {fy_cf_loc} FY {fy_at1:,.0f} + {ytd_months}M "
                    f"{at1_cur:,.0f} - {at1_prev:,.0f} = {at1_trailing:,.0f} {currency}) = "
                    f"{ord_val:,.0f} {currency}."
                ),
            }
        )

    if not candidates:
        return None
    ref = candidates[0]
    tol = _rounding_tol(float(ref["scale"]), terms=2)
    if any(
        not _close(float(c["value"]), float(ref["value"]), tol)
        or not _close(float(c["parent_value"]), float(ref["parent_value"]), tol)
        for c in candidates[1:]
    ):
        return None
    result = {k: v for k, v in ref.items() if k != "scale"}
    return result


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def interim_income(
    store: FilingsStore,
    source_key: str,
    end: str,
    currency: str,
    observations: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Return trailing 12-month ordinary shareholder earnings for an interim calendar quarter.

    Args:
        store: Local read-only or read-write `FilingsStore`.
        source_key: Company identifier in `store`.
        end: ISO calendar quarter end (`YYYY-03-31`, `YYYY-06-30`, or `YYYY-09-30`).
        currency: Expected ISO currency code (e.g. `"EUR"`, `"USD"`).
        observations: Qualified financial observations from `service.py`.

    Returns:
        Dict with `value`, `period_end`, `currency`, `detail`, `document_id`, `locator`
        (plus `parent_value` and `at1_coupon` when supported), or `None` when not
        unambiguously supported by the three audited structural patterns.
    """
    parsed_end = _parse_iso_interim_quarter(end)
    norm_ccy = (currency or "").strip().upper()
    if parsed_end is None or not norm_ccy or not source_key:
        return None
    year, quarter, ytd_months, prior_end, fy_end = parsed_end

    annual = _select_annual_parent_income(
        observations,
        prev_year=year - 1,
        fy_end=fy_end,
        currency=norm_ccy,
    )
    if annual is None:
        return None
    fy_annual, _fy_doc_id = annual
    at1_obs = _inspect_observation_at1_evidence(
        observations,
        prev_year=year - 1,
        year=year,
        fy_end=fy_end,
        end=end,
        prior_end=prior_end,
        ytd_months=ytd_months,
        currency=norm_ccy,
        fy_annual=fy_annual,
    )

    six_k_res = _extract_six_k_case(
        store,
        source_key,
        end=end,
        prior_end=prior_end,
        fy_end=fy_end,
        year=year,
        quarter=quarter,
        ytd_months=ytd_months,
        currency=norm_ccy,
        fy_annual=fy_annual,
        observations=observations,
        at1_obs=at1_obs,
    )
    pdf_res = _extract_pdf_cases(
        store,
        source_key,
        end=end,
        prior_end=prior_end,
        fy_end=fy_end,
        year=year,
        quarter=quarter,
        ytd_months=ytd_months,
        currency=norm_ccy,
        fy_annual=fy_annual,
        observations=observations,
        at1_obs=at1_obs,
    )

    if six_k_res is not None and pdf_res is not None:
        tol = max(1.0, abs(float(six_k_res["value"])) * 1e-4)
        if not _close(float(six_k_res["value"]), float(pdf_res["value"]), tol):
            return None
        return pdf_res
    return pdf_res if pdf_res is not None else six_k_res


__all__ = ["interim_income"]
