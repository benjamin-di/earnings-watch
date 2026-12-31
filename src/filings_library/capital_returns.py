"""Deterministic extraction of dividend declarations and buyback programs from filings."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from filings_library.store import FilingsStore

ELIGIBLE_FORM_FAMILIES = frozenset({"current_report", "results_release"})
_US_EXCHANGES = frozenset({"XNYS", "XNAS", "ARCX", "XASE", "BATS", ""})
_FPI_FORM_PREFIXES = ("6-K", "20-F", "40-F")

_DIVIDEND_GATE_RE = re.compile(
    r"\b(?:dividend|payable|record\s+date|ex-?dividend)\b",
    re.IGNORECASE,
)

_DAILY_BUYBACK_EXCLUDE_RE = re.compile(
    r"(?:"
    r"\btransactions?\s+in\s+own\s+shares\b|"
    r"\bpurchase\s+of\s+own\s+(?:shares|securities)\b|"
    r"\bown\s+share\s+purchase\b|"
    r"\bdaily\s+share\s+buy-?back\b|"
    r"\bpurchased\s+for\s+cancellation\s+the\s+following\s+number\s+of\b|"
    r"\bhighest\s+price\s+paid\s+per\s+share\b|"
    r"\bvolume\s+weighted\s+average\s+price\s+paid\s+per\s+share\b"
    r")",
    re.IGNORECASE,
)

_BUYBACK_PROGRAM_RE = re.compile(
    r"\b(?:"
    r"share\s+buy-?back\s+program(?:me)?|"
    r"share\s+repurchase\s+program(?:me)?|"
    r"commencement\s+of\b[^.\n]{0,60}\bbuy-?back|"
    r"completion\s+of\b[^.\n]{0,60}\bbuy-?back|"
    r"extension\s+of\b[^.\n]{0,60}\bbuy-?back|"
    r"authoriz\w*\b[^.\n]{0,60}\brepurchase|"
    r"buy-?back\s+(?:program(?:me)?|tranche)|"
    r"repurchase\s+authorization|"
    r"programma\s+di\s+acquisto\s+di\s+azioni\s+proprie"
    r")\b",
    re.IGNORECASE,
)

_MONTHS: dict[str, int] = {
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
    "sept": 9,
    "sep": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}

_MONTH_PAT = (
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December|"
    r"Jan\.?|Feb\.?|Mar\.?|Apr\.?|Jun\.?|Jul\.?|Aug\.?|Sept?\.?|Oct\.?|Nov\.?|Dec\.?)"
)

_DATE_PAT = (
    rf"(?:"
    rf"(?P<iso>\d{{4}}-\d{{2}}-\d{{2}})|"
    rf"(?P<m1>{_MONTH_PAT})\s+(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?,?\s+(?P<y1>\d{{4}})|"
    rf"(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<m2>{_MONTH_PAT}),?\s+(?P<y2>\d{{4}})"
    rf")"
)
_DATE_ANON_PAT = (
    rf"(?:"
    rf"\d{{4}}-\d{{2}}-\d{{2}}|"
    rf"{_MONTH_PAT}\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}|"
    rf"\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH_PAT},?\s+\d{{4}}"
    rf")"
)
_DATE_RE = re.compile(_DATE_PAT, re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_SCALE_WORDS = r"(?:million|billion|thousand|mn|bn|m|b)\b"

_PER_SHARE_AMOUNT_RE = re.compile(
    r"(?:"
    r"(?P<sym_cur>US\$|HK\$|A\$|C\$|S\$|NZ\$|\$|£|€|¥)\s*(?P<sym_val>\d+(?:,\d{3})*(?:\.\d+)?)"
    r"|"
    r"\b(?P<iso_cur>USD|EUR|GBP|HKD|RMB|CNY|AUD|CAD|CHF|JPY|SGD|SEK|DKK|NOK|KRW|TWD|ZAR)\s*"
    r"(?P<iso_val>\d+(?:,\d{3})*(?:\.\d+)?)"
    r"|"
    r"(?P<pence_val>\d+(?:\.\d+)?)\s*(?:pence|GBp|GBX|p(?=\s*(?:per\b|ordinary|share|,|\.|;|\)|$)))"
    r")"
    r"(?!\d|\.\d|\s*" + _SCALE_WORDS + r")",
    re.IGNORECASE,
)

_PROGRAM_AMOUNT_RE = re.compile(
    r"(?:"
    r"(?P<sym_cur>US\$|HK\$|A\$|C\$|S\$|\$|£|€|¥)\s*(?P<sym_val>\d+(?:,\d{3})*(?:\.\d+)?)"
    r"|"
    r"\b(?P<iso_cur>USD|EUR|GBP|HKD|RMB|CNY|AUD|CAD|CHF|JPY|SGD|SEK|DKK|NOK|KRW|TWD|ZAR)\s*"
    r"(?P<iso_val>\d+(?:,\d{3})*(?:\.\d+)?)"
    r"|"
    r"\b(?P<it_val>\d+(?:,\d+)?)\s*(?P<it_scale>miliard[io]|milion[ei])\b"
    r")\s*(?P<scale>billion|bn|b|million|mn|m)?\b",
    re.IGNORECASE,
)

_MAX_SHARES_RE = re.compile(
    r"(?:up\s+to|maximum\s+of|not\s+exceed(?:ing)?)\s+"
    r"(?P<val>\d+(?:,\d{3})*(?:\.\d+)?)\s*"
    r"(?P<scale>billion|bn|million|mn|m|thousand)?\s*"
    r"(?:ordinary\s+|common\s+|class\s+[a-z]\s+)?shares\b",
    re.IGNORECASE,
)

_CURRENCY_SYMBOL_MAP: dict[str, str] = {
    "$": "USD",
    "US$": "USD",
    "HK$": "HKD",
    "A$": "AUD",
    "C$": "CAD",
    "S$": "SGD",
    "NZ$": "NZD",
    "£": "GBP",
    "€": "EUR",
    "¥": "CNY",
}

_CURRENCY_ALIAS_MAP: dict[str, str] = {
    "RMB": "CNY",
}

_EX_DATE_PATTERNS = (
    re.compile(
        rf"(?:ex-?dividend\s+date|ex-?date)\s*(?:is|of|:|will\s+be|on)?\s*{_DATE_PAT}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"trade\s+ex-?dividend\s+(?:on|from)\s+{_DATE_PAT}",
        re.IGNORECASE,
    ),
)

_RECORD_DATE_PATTERNS = (
    re.compile(
        rf"record\s+date\s*(?:is|of|:|will\s+be|on)?\s*{_DATE_PAT}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?:shareholders|stockholders|holders)\s+of\s+record\s+"
        rf"(?:as\s+of\s+(?:the\s+close\s+of\s+business\s+on\s+)?|"
        rf"at\s+(?:the\s+)?close\s+of\s+business\s+on\s+|on\s+|as\s+at\s+"
        rf"|for\s+each\b[^.;]{{0,90}}?\bas\s+of\s+)?{_DATE_PAT}",
        re.IGNORECASE,
    ),
)

_PAY_DATE_PATTERNS = (
    re.compile(
        rf"(?:payment|pay|payable|distribution)\s+date\s*(?:is|of|:|will\s+be|on)?\s*{_DATE_PAT}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?:will\s+be\s+|to\s+be\s+)?(?:paid|payable|distributed)\s+"
        rf"(?:on\s+or\s+(?:about|around)\s+|on\s+|by\s+)?{_DATE_PAT}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\bwill\s+pay\b(?:(?!\.\s)[^\n]){{0,100}}?\bon\s+{_DATE_PAT}",
        re.IGNORECASE,
    ),
)

_DECL_DATE_PATTERNS = (
    re.compile(
        rf"(?:declaration\s+date\s*(?:is|of|:)?|declared\s+on|approved\s+on)\s*{_DATE_PAT}",
        re.IGNORECASE,
    ),
)

_STOCK_DIVIDEND_RE = re.compile(
    # Not "common stock dividend": that is cash paid on the common stock.
    r"\b(?:(?<!common\s)(?<!preferred\s)(?<!ordinary\s)stock\s+dividend|scrip\s+dividend|(?<!per\s)share\s+dividend|"
    r"class\s+[a-z]\s+share\s+distribution|distribution\s+in\s+specie|bonus\s+share)\b",
    re.IGNORECASE,
)

_WINDOW_RANGE_RE = re.compile(
    rf"(?:from|between)\s+(?P<start>{_DATE_ANON_PAT})\s+(?:to|through|until|and)\s+(?P<end>{_DATE_ANON_PAT})",
    re.IGNORECASE,
)
_WINDOW_START_RE = re.compile(
    rf"(?:commenc(?:e|es|ed|ing)|start(?:s|ed|ing)?|begin(?:s|ning)?|began|launch(?:ed|es|ing)?|effective)\s+"
    rf"(?:on\s+|from\s+)?{_DATE_PAT}",
    re.IGNORECASE,
)
_WINDOW_END_RE = re.compile(
    rf"(?:end(?:s|ed|ing)?\s+(?:no\s+later\s+than|on\s+or\s+before|by|on)?|"
    rf"no\s+later\s+than|through|until|expir(?:e|es|ing)\s+(?:on\s+)?|up\s+to)\s*{_DATE_PAT}",
    re.IGNORECASE,
)
_WINDOW_NOTE_RE = re.compile(
    r"((?:commencing\s+|starting\s+)?(?:following|after)\s+completion\s+of\b[^.;\n]{0,120}|"
    r"subject\s+to\s+(?:completion\s+of|shareholder\s+approval|regulatory\s+approval)\b[^.;\n]{0,120}|"
    r"no\s+(?:fixed\s+)?expiration\s+date|open-?ended)",
    re.IGNORECASE,
)


def is_us_domestic_issuer(
    company: Any | None,
    *,
    form_type: str = "",
) -> bool:
    """Return True when company metadata identifies a US domestic issuer (eligible for US T+1)."""
    upper_form = (form_type or "").strip().upper()
    if any(upper_form.startswith(prefix) for prefix in _FPI_FORM_PREFIXES):
        return False
    if company is None:
        return False
    if isinstance(company, Mapping):
        sec_cik = company.get("sec_cik")
        isin = str(company.get("isin") or "").strip().upper()
        exchange = str(company.get("exchange") or "").strip().upper()
    else:
        sec_cik = getattr(company, "sec_cik", None)
        isin = str(getattr(company, "isin", None) or "").strip().upper()
        exchange = str(getattr(company, "exchange", None) or "").strip().upper()
    if not sec_cik:
        return False
    return isin.startswith("US") or exchange in _US_EXCHANGES


def _valid_iso_date(value: str | None) -> str | None:
    cleaned = (value or "").strip()
    if not cleaned or not _ISO_DATE_RE.match(cleaned):
        return None
    try:
        parsed = date.fromisoformat(cleaned)
    except ValueError:
        return None
    if not (2000 <= parsed.year <= 2100):
        return None
    return parsed.isoformat()


def _parse_date_match(match: re.Match[str]) -> str | None:
    iso = match.group("iso")
    if iso:
        return _valid_iso_date(iso)
    m_raw = match.group("m1") or match.group("m2")
    d_raw = match.group("d1") or match.group("d2")
    y_raw = match.group("y1") or match.group("y2")
    if not (m_raw and d_raw and y_raw):
        return None
    month = _MONTHS.get(m_raw.rstrip(".").lower())
    if month is None:
        return None
    try:
        parsed = date(int(y_raw), month, int(d_raw))
    except ValueError:
        return None
    if not (2000 <= parsed.year <= 2100):
        return None
    return parsed.isoformat()


def _parse_first_date(text: str, patterns: Sequence[re.Pattern[str]]) -> str | None:
    for pat in patterns:
        match = pat.search(text)
        if match is not None:
            parsed = _parse_date_match(match)
            if parsed is not None:
                return parsed
    return None


def _clean_text(text: str) -> str:
    cleaned = re.sub(r"[*_`#]+", "", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _make_evidence(text: str, *, max_len: int = 360) -> str:
    cleaned = _clean_text(text)
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip(" ,;:-") + "..."


def _normalize_currency(raw: str) -> str:
    upper = raw.strip().upper()
    if upper in _CURRENCY_SYMBOL_MAP:
        return _CURRENCY_SYMBOL_MAP[upper]
    return _CURRENCY_ALIAS_MAP.get(upper, upper)


# Words that may stand between "from the prior" and the amount it is compared with.
_DIVIDEND_WORDS = (
    r"(?:(?:the|a|an|its|our|last|previous|prior|preceding|earlier|current|year.?s|quarter.?s|"
    r"quarterly|annual|interim|final|regular|cash|dividend|distribution|payment|rate|amount|of|"
    r"paid|per|share|was|were|is|stood)\s+){0,10}\Z"
)
# "..., an increase of 15 percent from the prior quarterly dividend of $1.73 per share"
_COMPARED_AMOUNT_RE = re.compile(
    r"\b(?:from|compared\s+(?:to|with)|versus|vs\.?|than|previous|prior|preceding)\s+"
    + _DIVIDEND_WORDS,
    re.IGNORECASE,
)
# "an increase of $0.05", "raised by $0.05"; not "an increased dividend of $0.50"
_STEP_AMOUNT_RE = re.compile(
    r"\b(?:(?:increase|raise|rise|decrease|reduction|cut)\s+of"
    r"|(?:increas|rais|ris|decreas|reduc|cut|up|down|higher|lower)\w*"
    r"(?:\s+(?:in|its|the|our|quarterly|annual|regular|cash|dividend|rate))*\s+by)\s*\Z",
    re.IGNORECASE,
)
# "a $0.10 per share increase"
_STEP_AFTER_RE = re.compile(
    r"\A\s*(?:per\s+(?:common\s+|ordinary\s+)?share\s+)?(?:increase|raise|rise|decrease|reduction|cut)\b",
    re.IGNORECASE,
)
# "diluted earnings per share of $3.10", "par value of $0.01 per share"
_OTHER_PER_SHARE_RE = re.compile(
    r"\b(?:(?<!retained\s)(?:earnings|income|profit|loss)|eps|(?:par|book|nominal)\s+value)"
    r"(?:\s+per\s+(?:(?:basic|diluted|common|ordinary)\s+)*share)?(?:\s*\([^)]{0,20}\))?"
    r"(?:\s+(?:of|was|were|is|at|to|totaled))?\s*\Z",
    re.IGNORECASE,
)
# "declared a dividend from net investment income of $0.50": the income only funds it.
_DIVIDEND_OF_RE = re.compile(r"\b(?:dividend|distribution)\b[^.;$€£¥]{0,80}\Z", re.IGNORECASE)
# "from the current level of $0.40 to $0.50 per share"
_RAISED_FROM_RE = re.compile(
    r"\A\s*(?:(?:per|a)\s+(?:common\s+|ordinary\s+)?share\s*)?,?\s*to\s+(?:(?:a|an|the|new|level|rate|"
    r"of)\s+){0,5}(?:(?:US|HK|A|C|S|NZ)?[$€£¥]|(?:USD|EUR|GBP|HKD|RMB|CNY|AUD|CAD|CHF|JPY|SGD)\b|"
    r"\d+(?:\.\d+)?\s*(?:pence|p\b))",
    re.IGNORECASE,
)
# "equivalent to an annual dividend of $2.00 per share"
_ANNUAL_LEAD_RE = re.compile(
    r"\b(?:annuali[sz]ed|(?:indicated|equivalent\s+to|representing|or)\s+(?:an\s+)?annual)\s+"
    + _DIVIDEND_WORDS,
    re.IGNORECASE,
)
# "$0.50 per share, or $2.00 per share on an annual basis"
_ANNUAL_AMOUNT_RE = re.compile(
    r"\A\s*(?:per\s+(?:common\s+|ordinary\s+)?share\s*)?,?\s*"
    r"(?:on\s+an\s+annual(?:i[sz]ed)?\s+basis|annually|annuali[sz]ed|per\s+(?:year|annum)|a\s+year)\b",
    re.IGNORECASE,
)
# "There were 2,012 stockholders of record as of December 31" counts owners; it sets no record
# date.
_HOLDER_COUNT_RE = re.compile(
    r"\b(?:were|was|had|has|have|by|approximately|about|over)\s+(?:approximately\s+|about\s+|over\s+)?"
    r"\d[\d,]*\s+(?:registered\s+)?(?:shareholders|stockholders|holders)\s+of\s+record\b"
    r"(?:\s+of\s+(?:our|the\s+company.?s)\s+[^.;,$€£¥]{0,60}?)?"
    rf"(?:\s+(?:as\s+of|as\s+at|at|on)\s+{_DATE_ANON_PAT})?",
    re.IGNORECASE,
)
_DECLARES_RE = re.compile(
    r"\bdeclar(?:e|ed|es|ing)\b[^.;]{0,120}\bdividend\b|\bdividend\s+of\b", re.IGNORECASE
)


def _amount_rank(before: str, after: str) -> int:
    """2 for a declared amount, 1 for an annual total, 0 for what is only mentioned with it."""
    if (
        _COMPARED_AMOUNT_RE.search(before)
        or _STEP_AMOUNT_RE.search(before)
        or _STEP_AFTER_RE.search(after)
        or _RAISED_FROM_RE.search(after)
        or (_OTHER_PER_SHARE_RE.search(before) and not _DIVIDEND_OF_RE.search(before))
    ):
        return 0
    return 1 if _ANNUAL_LEAD_RE.search(before) or _ANNUAL_AMOUNT_RE.search(after) else 2


def _extract_per_share_amount(text: str) -> tuple[float | None, str]:
    candidates: list[tuple[int, int, float, str]] = []
    for match in _PER_SHARE_AMOUNT_RE.finditer(text):
        pence_val = match.group("pence_val")
        if pence_val is not None:
            val = round(float(pence_val) / 100.0, 6)
            cur = "GBP"
        elif match.group("sym_val") is not None:
            val = float(match.group("sym_val").replace(",", ""))
            cur = _normalize_currency(match.group("sym_cur"))
        elif match.group("iso_val") is not None:
            val = float(match.group("iso_val").replace(",", ""))
            cur = _normalize_currency(match.group("iso_cur"))
        else:
            continue
        if val <= 0:
            continue
        # Score candidates that appear near "per share" / "dividend" higher.
        start = max(0, match.start() - 40)
        end = min(len(text), match.end() + 45)
        ctx = text[start:end].lower()
        score = 0
        if re.search(
            r"\bper\s+(?:common\s+|ordinary\s+|class\s+[a-z]\s+)?(?:share|ads|adr|unit)\b", ctx
        ):
            score += 3
        if "dividend" in ctx or "distribution" in ctx:
            score += 2
        if score < 2:
            continue
        if pence_val is None and val >= 100 and score < 3:
            continue
        rank = _amount_rank(text[: match.start()], text[match.end() :])
        candidates.append((rank, score, val, cur))
    if not candidates:
        return None, ""
    candidates.sort(key=lambda item: item[:2], reverse=True)
    rank, _, best_val, best_cur = candidates[0]
    # "50 cents per share, up from $0.40": unknown is better than the amount it replaced.
    return (best_val, best_cur) if rank else (None, "")


def _classify_dividend_kind(text: str) -> str:
    if _STOCK_DIVIDEND_RE.search(text):
        return "stock"
    if re.search(r"\bspecial\s+(?:cash\s+)?dividend\b", text, re.IGNORECASE):
        return "special"
    if re.search(r"\binterim\s+(?:cash\s+)?dividend\b", text, re.IGNORECASE):
        return "interim"
    if re.search(r"\bfinal\s+(?:cash\s+)?dividend\b", text, re.IGNORECASE):
        return "final"
    return "regular"


def _build_paragraph_windows(markdown: str) -> list[str]:
    raw_paras = [p.strip() for p in re.split(r"\n\s*\n+", markdown) if p.strip()]
    if not raw_paras:
        return []
    windows: list[str] = []
    idx = 0
    while idx < len(raw_paras):
        para = raw_paras[idx]
        # Merge immediately following short label/date paragraphs (e.g. bullet/table rows)
        # when the current paragraph introduces a dividend without all dates.
        if _DIVIDEND_GATE_RE.search(para):
            combined = para
            j = idx + 1
            while j < len(raw_paras) and len(combined) < 900:
                nxt = raw_paras[j]
                if (
                    len(nxt) <= 320
                    and re.search(
                        r"\b(?:ex-?dividend|ex-?date|record\s+date|payment\s+date|pay\s+date|payable)\b",
                        nxt,
                        re.IGNORECASE,
                    )
                    and not re.search(
                        r"\b(?:special|interim|final|quarterly|stock)\s+dividend\b",
                        nxt,
                        re.IGNORECASE,
                    )
                ):
                    combined = f"{combined} {nxt}"
                    j += 1
                else:
                    break
            windows.append(combined)
            idx = j
        else:
            idx += 1
    return windows


_PREFERRED_RE = re.compile(r"\bpreferred\b|\bdepositary\s+shares?\b", re.IGNORECASE)
_ORDINARY_RE = re.compile(
    r"\b(?:common|ordinary)\s+(?:stock|shares?)\b|\bclass\s+[a-c]\b", re.IGNORECASE
)
_CLAUSE_SPLIT_RE = re.compile(
    r"(?<=[.;])\s+(?=[A-Z])"
    r"|,?\s+and\s+(?=(?:a\s+(?:quarterly\s+)?(?:cash\s+)?dividend|(?:US)?\$\s?\d|t\s?he\s+(?:common|ordinary)\b))"
)


def _ordinary_share_text(text: str) -> str:
    """Drop the clauses about preferred stock from a paragraph that declares both dividends.

    "$1,625 per share of our Preferred Stock and $0.50 per share of our common stock" would
    otherwise lend the preferred amount and dates to the common dividend.
    """
    if not _PREFERRED_RE.search(text):
        return text
    if not _ORDINARY_RE.search(text):
        return ""
    clauses = _CLAUSE_SPLIT_RE.split(text)
    return " ".join(c for c in clauses if c and not _PREFERRED_RE.search(c))


def _dividend_row_id(source_key: str, kind: str, dedupe_date: str) -> str:
    raw = f"div|{source_key}|{kind}|{dedupe_date}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _buyback_row_id(source_key: str, document_id: str, event_kind: str, dedupe_date: str) -> str:
    raw = f"bb|{source_key}|{document_id}|{event_kind}|{dedupe_date}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _may_declare(doc: Mapping[str, Any]) -> bool:
    """Announcements, plus any 6-K: foreign issuers put dividends inside their reports."""
    family = str(doc.get("form_family") or "").strip().lower()
    return family in ELIGIBLE_FORM_FAMILIES or str(doc.get("form_type") or "").startswith("6-K")


def extract_dividend_declarations(
    doc: dict[str, Any],
    markdown: str,
    *,
    is_us_issuer: bool = False,
) -> list[dict[str, Any]]:
    """Deterministically extract dividend declarations from a filing's markdown."""
    if not _may_declare(doc):
        return []
    if not markdown or not _DIVIDEND_GATE_RE.search(markdown):
        return []

    source_key = str(doc.get("source_key") or "").strip()
    document_id = str(doc.get("document_id") or "").strip()
    source_url = str(doc.get("source_url") or "").strip()
    source_sha256 = str(doc.get("source_sha256") or "").strip()
    filing_date = _valid_iso_date(str(doc.get("filing_date") or ""))

    windows = _build_paragraph_windows(markdown)
    by_key: dict[tuple[str, str, str], dict[str, Any]] = {}

    for window in windows:
        cleaned = _clean_text(window)
        if not cleaned:
            continue
        if re.search(
            r"\b(?:no\s+(?:interim|final|special|cash)?\s*dividend|not\s+recommend(?:ed|ing)?\s+(?:a|any)\s+dividend|"
            r"does\s+not\s+intend\s+to\s+pay\s+a\s+dividend)\b",
            cleaned,
            re.IGNORECASE,
        ):
            continue
        cleaned = _HOLDER_COUNT_RE.sub(" ", _ordinary_share_text(cleaned))
        if not cleaned.strip():
            continue

        ex_date = _parse_first_date(cleaned, _EX_DATE_PATTERNS)
        record_date = _parse_first_date(cleaned, _RECORD_DATE_PATTERNS)
        pay_date = _parse_first_date(cleaned, _PAY_DATE_PATTERNS)
        if not (ex_date or record_date or pay_date):
            continue

        kind = _classify_dividend_kind(cleaned)
        if kind == "stock":
            amount: float | None = None
            currency = ""
        else:
            amount, currency = _extract_per_share_amount(cleaned)

        if (
            is_us_issuer
            and kind != "stock"
            and amount is None
            and not (ex_date or pay_date)
            and (re.search(r"\bsplit\b", cleaned, re.I) or not _DECLARES_RE.search(cleaned))
        ):
            continue  # A record date alone also belongs to splits, votes and meetings.

        ex_date_basis = "stated"
        if ex_date is None and record_date is not None and kind != "stock" and is_us_issuer:
            ex_date = record_date
            ex_date_basis = "derived_us_t1"

        declaration_date = _parse_first_date(cleaned, _DECL_DATE_PATTERNS) or filing_date
        dedupe_date = ex_date or record_date or pay_date
        assert dedupe_date is not None

        # Reject implausibly far-future dates (> 400 days after filing_date),
        # which typically come from debt maturity or M&A closing clauses.
        if filing_date:
            try:
                f_dt = date.fromisoformat(filing_date)
                check_dt = date.fromisoformat(pay_date or dedupe_date)
                if (check_dt - f_dt).days > 400:
                    continue
            except ValueError:
                pass

        row = {
            "id": _dividend_row_id(source_key, kind, dedupe_date),
            "source_key": source_key,
            "kind": kind,
            "dedupe_date": dedupe_date,
            "amount": amount,
            "currency": currency,
            "declaration_date": declaration_date,
            "ex_date": ex_date,
            "ex_date_basis": ex_date_basis,
            "record_date": record_date,
            "pay_date": pay_date,
            "document_id": document_id,
            "source_url": source_url,
            "source_sha256": source_sha256,
            "evidence": _make_evidence(cleaned),
            "filing_date": filing_date,
        }
        key = (source_key, kind, dedupe_date)
        existing = by_key.get(key)
        if existing is None or _dividend_richness(row) > _dividend_richness(existing):
            by_key[key] = row

    return list(by_key.values())


def _dividend_richness(row: Mapping[str, Any]) -> int:
    score = 0
    if row.get("amount") is not None:
        score += 3
    if row.get("ex_date"):
        score += 2 if row.get("ex_date_basis") == "stated" else 1
    if row.get("record_date"):
        score += 2
    if row.get("pay_date"):
        score += 2
    return score


def _scale_multiplier(scale: str | None) -> float:
    low = (scale or "").strip().lower()
    if low in {"billion", "bn", "b", "miliardi", "miliardo"}:
        return 1_000_000_000.0
    if low in {"million", "mn", "m", "milioni", "milione"}:
        return 1_000_000.0
    if low == "thousand":
        return 1_000.0
    return 1.0


def _extract_buyback_amount(text: str) -> tuple[float | None, str]:
    best: tuple[int, float, str] | None = None
    for match in _PROGRAM_AMOUNT_RE.finditer(text):
        scale = match.group("scale")
        if match.group("sym_val") is not None:
            raw_val = float(match.group("sym_val").replace(",", ""))
            cur = _normalize_currency(match.group("sym_cur"))
        elif match.group("iso_val") is not None:
            raw_val = float(match.group("iso_val").replace(",", ""))
            cur = _normalize_currency(match.group("iso_cur"))
        elif match.group("it_val") is not None:
            raw_val = float(match.group("it_val").replace(",", "."))
            scale = match.group("it_scale")
            cur = "EUR"
        else:
            continue
        amount = raw_val * _scale_multiplier(scale)
        # Program authorizations are at least 1M in major currency units.
        if amount < 1_000_000.0:
            continue
        # Skip amounts immediately followed by "remaining" (historical remaining authorization)
        # or "returned to shareholders" (quarterly spend summary).
        after = text[match.end() : min(len(text), match.end() + 30)].lower()
        if re.search(r"\b(?:remaining|returned\s+to\s+shareholders)\b", after):
            continue
        start = max(0, match.start() - 120)
        end = min(len(text), match.end() + 120)
        ctx = text[start:end].lower()
        # Require buyback/repurchase context near the amount so unrelated fee/revenue numbers never match.
        if not re.search(
            r"\b(?:buy-?back|repurchase|azioni\s+proprie|esborso|consideration)\b", ctx
        ):
            continue
        score = 1
        if scale:
            score += 2
        if re.search(
            r"\b(?:up\s+to|aggregate|authoriz|program|tranche|increase|esborso|maximum\s+consideration)\b",
            ctx,
        ):
            score += 3
        if best is None or score > best[0]:
            best = (score, amount, cur)
    if best is None:
        return None, ""
    return best[1], best[2]


def _extract_max_shares(text: str) -> float | None:
    match = _MAX_SHARES_RE.search(text)
    if match is None:
        return None
    raw_val = float(match.group("val").replace(",", ""))
    return raw_val * _scale_multiplier(match.group("scale"))


_PROGRAM_CANCELLED_RE = re.compile(
    r"\b(?:program(?:me)?|buy-?back|repurchase|tranche|authoriz\w*)\s+"
    r"(?:has\s+been\s+|was\s+|is\s+)?(?:cancel(?:led|ed)|terminat(?:ed|ing)|revok(?:ed|ing)|suspend(?:ed|ing))\b",
    re.IGNORECASE,
)
_COMPLETION_LEAD_RE = re.compile(
    r"\b(?:complet(?:ed|ion)|conclud(?:ed|ing)|concluso)\b",
    re.IGNORECASE,
)
_CHAINED_COMMENCE_RE = re.compile(
    r"\b(?:will\s+commence|future\s+commencement|commencement\s+of\b[^.\n]{0,60}\bbuy-?back|"
    r"(?:has\s+launched|decided\s+to\s+launch|new\s+[^\n]{0,30}buy-?back))\b",
    re.IGNORECASE,
)
_ITALIAN_MONTHS: dict[str, int] = {
    "gennaio": 1,
    "febbraio": 2,
    "marzo": 3,
    "aprile": 4,
    "maggio": 5,
    "giugno": 6,
    "luglio": 7,
    "agosto": 8,
    "settembre": 9,
    "ottobre": 10,
    "novembre": 11,
    "dicembre": 12,
}
_ITALIAN_DATE_RE = re.compile(
    r"\b(?P<d>\d{1,2})\s+(?P<m>gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre)\s+(?P<y>\d{4})\b",
    re.IGNORECASE,
)
_DMY_SLASH_RE = re.compile(r"\b(?P<d>[0-3]?\d)/(?P<m>[01]?\d)/(?P<y>20\d{2})\b")


def _parse_any_date(text: str) -> str | None:
    m = _DATE_RE.search(text)
    if m is not None:
        iso = _parse_date_match(m)
        if iso:
            return iso
    mi = _ITALIAN_DATE_RE.search(text)
    if mi is not None:
        try:
            return date(
                int(mi.group("y")),
                _ITALIAN_MONTHS[mi.group("m").lower()],
                int(mi.group("d")),
            ).isoformat()
        except ValueError:
            pass
    ms = _DMY_SLASH_RE.search(text)
    if ms is not None:
        try:
            return date(int(ms.group("y")), int(ms.group("m")), int(ms.group("d"))).isoformat()
        except ValueError:
            pass
    return None


def _classify_buyback_event_kind(text: str, title: str) -> str:
    combined = f"{title} {text}"
    lead = f"{title} {text[:220]}"
    # Chained commencement ("Future commencement ... following completion of prior tranche")
    # must stay "commenced".
    if _CHAINED_COMMENCE_RE.search(lead):
        return "commenced"
    # Completion reports that mention when the programme "had begun" / "was launched" are "completed".
    if _COMPLETION_LEAD_RE.search(lead):
        return "completed"
    if re.search(
        r"\b(?:commenc(?:e|es|ed|ement|ing)|launch(?:es|ed|ing)?|initiat(?:e|es|ed|ing)|begin(?:s|ning)?|began)\b",
        combined,
        re.IGNORECASE,
    ):
        return "commenced"
    if re.search(r"\bexten(?:d|ds|ded|sion|ding)\b", combined, re.IGNORECASE):
        return "extended"
    if _PROGRAM_CANCELLED_RE.search(combined):
        return "cancelled"
    if _COMPLETION_LEAD_RE.search(combined):
        return "completed"
    if re.search(r"\bapprov(?:ed|al|ato)\b", combined, re.IGNORECASE):
        return "approved"
    return "authorized"


def _extract_buyback_window(text: str) -> tuple[str | None, str | None, str]:
    window_start: str | None = None
    window_end: str | None = None
    range_match = _WINDOW_RANGE_RE.search(text)
    if range_match is not None:
        start_str = range_match.group("start")
        end_str = range_match.group("end")
        s_m = _DATE_RE.search(start_str)
        e_m = _DATE_RE.search(end_str)
        if s_m is not None:
            window_start = _parse_date_match(s_m)
        if e_m is not None:
            window_end = _parse_date_match(e_m)
    if window_start is None:
        s_match = _WINDOW_START_RE.search(text)
        if s_match is not None:
            window_start = _parse_date_match(s_match)
    if window_end is None:
        e_match = _WINDOW_END_RE.search(text)
        if e_match is not None:
            window_end = _parse_date_match(e_match)
    note_match = _WINDOW_NOTE_RE.search(text)
    window_note = _clean_text(note_match.group(1))[:160] if note_match is not None else ""
    return window_start, window_end, window_note


def _format_program_key(
    *,
    year: str,
    currency: str,
    authorized_amount: float | None,
) -> str:
    if authorized_amount is not None and authorized_amount > 0 and currency:
        if authorized_amount >= 1_000_000_000.0:
            scaled = authorized_amount / 1_000_000_000.0
            label = f"{scaled:g}b"
        elif authorized_amount >= 1_000_000.0:
            scaled = authorized_amount / 1_000_000.0
            label = f"{scaled:g}m"
        else:
            label = f"{authorized_amount:g}"
        return f"{year}-{currency.lower()}-{label}"
    return f"{year}-buyback"


def extract_buyback_events(
    doc: dict[str, Any],
    markdown: str,
) -> list[dict[str, Any]]:
    """Deterministically extract buyback program/tranche events from a filing's markdown."""
    if not _may_declare(doc):
        return []
    if not markdown:
        return []

    title = str(doc.get("title") or "").strip()
    opening = markdown[:4000]
    if _DAILY_BUYBACK_EXCLUDE_RE.search(title) or _DAILY_BUYBACK_EXCLUDE_RE.search(opening):
        return []

    if not _BUYBACK_PROGRAM_RE.search(markdown) and not _BUYBACK_PROGRAM_RE.search(title):
        return []

    source_key = str(doc.get("source_key") or "").strip()
    document_id = str(doc.get("document_id") or "").strip()
    source_url = str(doc.get("source_url") or "").strip()
    source_sha256 = str(doc.get("source_sha256") or "").strip()
    filing_date = _valid_iso_date(str(doc.get("filing_date") or ""))

    doc_fallback_date = _parse_any_date(f"{title} {markdown[:600]}")

    raw_paras = [p.strip() for p in re.split(r"\n\s*\n+", markdown) if p.strip()]
    selected_indices: list[int] = []
    for idx, para in enumerate(raw_paras):
        if _BUYBACK_PROGRAM_RE.search(para) or re.search(
            r"\b(?:buy-?back|repurchase|azioni\s+proprie)\b", para, re.IGNORECASE
        ):
            if idx not in selected_indices:
                selected_indices.append(idx)
            # Include the immediately following paragraph if it carries programme dates/limits.
            if idx + 1 < len(raw_paras) and (idx + 1) not in selected_indices:
                nxt = raw_paras[idx + 1]
                if re.search(
                    r"\b(?:program(?:me)?|tranche|no\s+later\s+than|through|until|from|commenc|began|shares)\b",
                    nxt,
                    re.IGNORECASE,
                ):
                    selected_indices.append(idx + 1)
    if not selected_indices:
        return []

    # Group contiguous/adjacent paragraphs so multi-tranche results releases emit separate events.
    groups: list[list[int]] = []
    for idx in selected_indices:
        if not groups or idx - groups[-1][-1] > 2:
            groups.append([idx])
        elif len(groups[-1]) < 3:
            groups[-1].append(idx)

    emitted: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()
    for group in groups[:4]:
        combined_text = _clean_text(" ".join(raw_paras[i] for i in group))
        if not combined_text or _DAILY_BUYBACK_EXCLUDE_RE.search(combined_text):
            continue
        if not _BUYBACK_PROGRAM_RE.search(combined_text) and not _BUYBACK_PROGRAM_RE.search(title):
            continue

        # Skip pure execution-progress / remaining-balance updates when no new program action occurred.
        if re.search(
            r"\b(?:remaining\s+under\s+(?:its|the|our)\s+share\s+repurchase\s+authorization|"
            r"has\s+repurchased\s+and\s+cancelled\s+a\s+further|"
            r"we\s+purchased\s+(?:around|approximately)|"
            r"executed\s+approximately\s+[^.\n]{0,40}\bof\s+(?:previously\s+announced|its))\b",
            combined_text,
            re.IGNORECASE,
        ) and not re.search(
            r"\b(?:approved\s+(?:an\s+increase|a\s+new|an\s+additional)|"
            r"authorized\s+(?:an\s+increase|a\s+new|an\s+additional)|"
            r"commenc(?:e|ed|ing)\s+a\s+(?:share\s+)?buy-?back|"
            r"completed\s+(?:its|the)\s+(?:share\s+)?buy-?back)\b",
            combined_text,
            re.IGNORECASE,
        ):
            continue

        event_kind = _classify_buyback_event_kind(combined_text, title)
        authorized_amount, currency = _extract_buyback_amount(combined_text)
        max_shares = _extract_max_shares(combined_text)
        window_start, window_end, window_note = _extract_buyback_window(combined_text)

        if (
            authorized_amount is None
            and max_shares is None
            and window_end is None
            and event_kind not in {"completed", "cancelled"}
        ):
            continue

        para_date = _parse_any_date(combined_text)
        announced_date = filing_date or para_date or window_start or window_end or doc_fallback_date
        dedupe_date = window_end or announced_date or filing_date or window_start or "undated"

        year_source = window_start or announced_date or window_end or filing_date or ""
        year = year_source[:4] if len(year_source) >= 4 and year_source[:4].isdigit() else "unknown"
        program_key = _format_program_key(
            year=year,
            currency=currency,
            authorized_amount=authorized_amount,
        )

        ukey = (document_id, event_kind, dedupe_date)
        if ukey in seen_keys:
            continue
        seen_keys.add(ukey)

        emitted.append(
            {
                "id": _buyback_row_id(source_key, document_id, event_kind, dedupe_date),
                "source_key": source_key,
                "program_key": program_key,
                "event_kind": event_kind,
                "dedupe_date": dedupe_date,
                "authorized_amount": authorized_amount,
                "currency": currency,
                "max_shares": max_shares,
                "announced_date": announced_date,
                "window_start": window_start,
                "window_end": window_end,
                "window_note": window_note,
                "document_id": document_id,
                "source_url": source_url,
                "source_sha256": source_sha256,
                "evidence": _make_evidence(combined_text),
            }
        )
    return emitted


def derive_active_buybacks(
    events: Sequence[dict[str, Any]],
    *,
    as_of: date | None = None,
) -> list[dict[str, Any]]:
    """Collapse append-only buyback events per (source_key, program_key) into active programs."""
    ref_date = as_of or date.today()
    ref_iso = ref_date.isoformat()
    cutoff_iso = (ref_date - timedelta(days=365)).isoformat()

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for ev in events:
        sk = str(ev.get("source_key") or "").strip()
        pk = str(ev.get("program_key") or "").strip()
        if not sk or not pk:
            continue
        grouped.setdefault((sk, pk), []).append(dict(ev))

    active: list[dict[str, Any]] = []
    for (_sk, _pk), group in grouped.items():
        group.sort(
            key=lambda e: (
                str(e.get("announced_date") or e.get("dedupe_date") or ""),
                str(e.get("extracted_at") or ""),
                str(e.get("document_id") or ""),
            )
        )
        merged: dict[str, Any] = {}
        for ev in group:
            for key, val in ev.items():
                if val is not None and val != "":
                    merged[key] = val
                elif key not in merged:
                    merged[key] = val
        latest = group[-1]
        status = str(latest.get("event_kind") or "").strip().lower()
        merged["event_kind"] = status
        merged["status"] = status
        merged["event_count"] = len(group)

        if status in {"completed", "cancelled"}:
            continue

        window_end = _valid_iso_date(str(merged.get("window_end") or ""))
        announced = _valid_iso_date(
            str(merged.get("announced_date") or merged.get("dedupe_date") or "")
        )
        if window_end is not None:
            if window_end < ref_iso:
                continue
        else:
            if announced is None or announced < cutoff_iso:
                continue

        active.append(merged)

    active.sort(
        key=lambda item: (
            str(item.get("source_key") or ""),
            str(item.get("window_end") or "9999-12-31"),
            str(item.get("announced_date") or ""),
            str(item.get("program_key") or ""),
        )
    )
    return active


# Bump whenever extraction rules change; stored rows of older versions are rebuilt on sync.
CAPITAL_RETURNS_VERSION = "capital-returns-4"


def extract_capital_returns_for_company(
    store: FilingsStore,
    source_key: str,
    *,
    company: Any | None = None,
) -> tuple[int, list[dict[str, Any]], list[dict[str, Any]]]:
    """Deterministically extract all dividends and buybacks for one issuer without writing."""
    resolved_company = company if company is not None else store.get_company(source_key)
    docs = store.conn.execute(
        """
        SELECT document_id, source_key, form_type, form_family, title, filing_date,
               source_url, source_sha256
        FROM documents
        WHERE source_key = ?
          AND (form_family IN ('current_report', 'results_release') OR form_type LIKE '6-K%')
        ORDER BY CASE WHEN filing_date = 'undated' THEN '' ELSE filing_date END ASC,
                 document_id ASC
        """,
        (source_key,),
    ).fetchall()
    dividends: list[dict[str, Any]] = []
    buybacks: list[dict[str, Any]] = []
    docs_scanned = 0
    for row in docs:
        docs_scanned += 1
        doc = dict(row)
        markdown = "\n\n".join(s.markdown for s in store.get_sections(doc["document_id"]))
        if not markdown.strip():
            continue
        us_issuer = is_us_domestic_issuer(resolved_company, form_type=str(doc["form_type"] or ""))
        dividends.extend(extract_dividend_declarations(doc, markdown, is_us_issuer=us_issuer))
        buybacks.extend(extract_buyback_events(doc, markdown))
    return docs_scanned, dividends, buybacks


def sync_capital_returns_for_company(company: Any, store: FilingsStore) -> int:
    """Rebuild an issuer's dividends and buybacks once per rule version."""
    meta_key = f"capital_returns:{company.source_key}"
    if store.get_meta(meta_key) == CAPITAL_RETURNS_VERSION:
        return 0
    _scanned, dividends, buybacks = extract_capital_returns_for_company(
        store, company.source_key, company=company
    )
    store.replace_capital_returns(company.source_key, dividends=dividends, buybacks=buybacks)
    store.set_meta(meta_key, CAPITAL_RETURNS_VERSION)
    return len(dividends) + len(buybacks)


def extract_and_store_capital_returns(
    store: FilingsStore,
    doc: dict[str, Any],
    markdown: str,
    *,
    is_us_issuer: bool = False,
) -> dict[str, int]:
    """Extract and upsert dividend declarations and buyback events for one document."""
    dividends = extract_dividend_declarations(doc, markdown, is_us_issuer=is_us_issuer)
    buybacks = extract_buyback_events(doc, markdown)
    div_written = store.upsert_dividend_declarations(dividends) if dividends else 0
    bb_written = store.upsert_buyback_events(buybacks) if buybacks else 0
    return {"dividends": div_written, "buybacks": bb_written}
