"""Find a workbook figure in the issuer's own results release (pure matching, stored per issuer).

A bank prints its quarter twice: in a data workbook and in the release. Where the release for the
same period shows the same number next to the same label, the reader gets that line as evidence.
It is not a verification: plain text does not say which column, entity or basis a number belongs
to, so the figure keeps its status and the line speaks for itself.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from filings_library.store import FilingsStore

RECEIPTS_VERSION = "receipts-3"

LABELS: Mapping[str, re.Pattern[str]] = {
    key: re.compile(pattern, re.IGNORECASE)
    for key, pattern in {
        "net_interest_income": r"\bnet\s+interest\s+income\b|\bnii\b",
        "net_fee_income": r"\bnet\s+(?:fees?|commissions?)\b|\bfees?\s+and\s+commissions?\b|\bnet\s+commission\s+income\b",
        "operating_income": r"\b(?:total\s+)?(?:operating\s+income|net\s+banking\s+income|(?:net\s+)?revenues?|"
        r"total\s+income)\b",
        "loan_loss_provisions": r"\bprovisions?\b|\brisk\s+result\b|\bcost\s+of\s+risk\b|\bimpairments?\b|\brisk\s+costs?\b|"
        r"\bnet\s+adjustments\s+to\s+loans\b",
        "pretax_income": r"\b(?:profit|income|result|loss)\b[^|\d]{0,30}\bbefore\s+(?:income\s+)?tax(?:es|ation)?\b|"
        r"\bpre-?tax\s+(?:profit|result|income)\b",
        "net_income": r"\bnet\s+(?:profit|income|result)\b|\bprofit\s+(?:for\s+the\s+period|after\s+tax)\b|"
        r"\bconsolidated\s+(?:profit|result)\b",
        "operating_expenses": r"\b(?:total\s+)?(?:operating\s+)?(?:expenses|costs)\b",
        "total_assets": r"\btotal\s+assets\b",
        "customer_deposits": r"\b(?:customer\s+)?deposits\b",
        "loans_and_advances": r"\bloans\b",
        "rwa": r"\brisk[\s-]weighted\s+assets\b|\brwas?\b",
        "cost_to_income": r"\bcost\s*(?:[-/]|to|:)?\s*income\s+ratio\b|\bc/i\s+ratio\b",
        "npl_ratio": r"\bnp[le]\b[^|\d]{0,20}\bratio\b",
        "lcr": r"\bliquidity\s+coverage\s+ratio\b|\blcr\b",
        "nsfr": r"\bnet\s+stable\s+funding\s+ratio\b|\bnsfr\b",
        "leverage_ratio": r"\bleverage\s+ratio\b",
        "total_capital_ratio": r"\btotal\s+capital\b[^|\d]{0,20}\bratio\b|\btotal\s+capital\b",
        "rote": r"\brote\b|\breturn\s+on\s+(?:average\s+)?tangible\b",
    }.items()
}
_NUMBER_RE = re.compile(
    r"(?<![\d.,])\d{1,3}(?:[.,\s]\d{3})+(?:[.,]\d{1,2})?(?![\d])|(?<![\d.,])\d+(?:[.,]\d{1,3})?(?![\d])"
)
Receipts = dict[tuple[str, str, str, str], dict[str, Any]]
_RATIOS = frozenset(
    {"cost_to_income", "npl_ratio", "lcr", "nsfr", "leverage_ratio", "total_capital_ratio", "rote"}
)
_SIGNED = frozenset({"net_income", "pretax_income", "operating_income"})
_SMALLEST_AMOUNT = 5e6


def _readings(token: str) -> Iterable[tuple[float, float, int]]:
    """Value, half of the last printed digit, and significant digits, for each way to read it."""
    compact = re.sub(r"\s", "", token)
    grouped = re.fullmatch(r"(\d{1,3})((?:[.,]\d{3})+)(?:[.,](\d{1,2}))?", compact)
    if grouped:
        whole = grouped.group(1) + re.sub(r"[.,]", "", grouped.group(2))
        decimals = grouped.group(3) or ""
        yield float(f"{whole}.{decimals or 0}"), 0.5 * 10 ** -len(decimals), len(whole + decimals)
    plain = re.fullmatch(r"(\d+)(?:[.,](\d{1,3}))?", compact)
    if plain:
        whole, decimals = plain.group(1), plain.group(2) or ""
        digits = len((whole + decimals).lstrip("0"))
        yield float(f"{whole}.{decimals or 0}"), 0.5 * 10 ** -len(decimals), digits


# Another measure between the label and a number means the number is not the label's.
_OTHER_MEASURE_RE = re.compile(
    r"\b(?:equity|capital|dividends?|eps|per\s+share|shares|rote|roe|ratio|margin|goodwill|provisions?|"
    r"expenses|costs|assets|deposits|loans|tax|income|profit|revenues?|result)\b",
    re.I,
)
# "core revenues", "adjusted net profit": a part of the figure, or another basis.
_QUALIFIER_RE = re.compile(
    r"\b(?:core|adjusted|underlying|normali[sz]ed|recurring|other|non)[\s-]*\Z", re.I
)


def _scales(metric: str, line: str, token: re.Match[str]) -> tuple[float, ...]:
    """The units this number can be printed in; none when it is no amount at all."""
    after = line[token.end() :]
    percent = bool(re.match(r"\s*(?:%|percent|pp|p\.p|bps?)", after, re.I))
    if metric in _RATIOS:
        return (0.01,)
    if percent or re.fullmatch(r"(?:19|20)\d{2}", token.group()):
        return ()  # A rate, or a year.
    if re.match(r"\s*(?:bn|billion)\b", after, re.I):
        return (1e9,)
    if re.match(r"\s*(?:thousand|k)\b", after, re.I):
        return (1e3,)
    if re.match(r"\s*(?:mn|m|million)\b", after, re.I):
        return (1e6,)
    return (1e6, 1e3) if re.search(r"\d[.,\s]\d{3}", token.group()) else (1e6,)


def _signed_as(metric: str, value: float, line: str, token: re.Match[str]) -> bool:
    """Profit and loss are printed with their sign; costs and balances come either way."""
    if metric not in _SIGNED:
        return True
    negative = bool(re.search(r"[-−–(]\s*[€£$]?\s*\Z", line[: token.start()]))
    return negative == (value < 0)


def printed_next_to_label(text: str, metric: str, value: float) -> str | None:
    """The line that shows this value beside the metric's label, to at least three digits."""
    label = LABELS.get(metric)
    if label is None or (metric not in _RATIOS and abs(value) < _SMALLEST_AMOUNT) or not value:
        return None
    target = abs(value)
    for line in text.split("\n"):
        for found in label.finditer(line):
            if _QUALIFIER_RE.search(line[: found.start()]):
                continue
            # A short bracket such as "(NII)" or a cell of another heading may follow the label.
            for token in _NUMBER_RE.finditer(line, found.end(), found.end() + 260):
                if _OTHER_MEASURE_RE.search(line[found.end() : token.start()]):
                    break
                if not _signed_as(metric, value, line, token):
                    continue
                scales = _scales(metric, line, token)
                for number, half, digits in _readings(token.group()):
                    if digits >= 3 and any(
                        abs(number * scale - target) <= half * scale * 1.02 for scale in scales
                    ):
                        excerpt = line[max(0, found.start() - 40) : token.end() + 60]
                        return re.sub(r"\s+", " ", excerpt).strip()
    return None


def _before(period: str, quarters: int) -> str:
    index = int(period[:4]) * 4 + int(period[5]) - 1 - quarters
    return f"{index // 4}Q{index % 4 + 1}"


def workbook_receipts(
    observations: Iterable[Mapping[str, Any]], releases: Mapping[str, Sequence[Mapping[str, Any]]]
) -> Receipts:
    """Receipts by (document, concept, metric, period) for one issuer's workbook figures.

    `releases` holds the issuer's own results documents by quarter ("2026Q3"). A sheet is trusted
    as a whole, because columns are read as a whole: if they were off by a quarter or a year, its
    figures would already stand in the release of that earlier period. So at least three of its
    figures must be new in their own quarter although the release of the quarter before is known,
    one of them also with the release of the year before, and hardly any may be old.
    """
    shown: dict[tuple[str, str, float], tuple[str, str] | None] = {}

    def first_line(period: str, metric: str, value: float) -> tuple[str, str] | None:
        key = (period, metric, value)
        if key not in shown:
            shown[key] = None
            for document in releases.get(period, ()):
                line = printed_next_to_label(str(document["text"]), metric, value)
                if line is not None:
                    shown[key] = (str(document["document_id"]), line)
                    break
        return shown[key]

    mentions = {
        (period, metric)
        for period, documents in releases.items()
        for metric, label in LABELS.items()
        if any(label.search(str(d["text"])) for d in documents)
    }
    sheets: dict[tuple[str, str], list[tuple[str, str, str, float]]] = {}
    for obs in observations:
        metric, quarter = str(obs.get("metric_key")), str(obs.get("fiscal_period"))
        value = obs.get("value")
        if (
            metric not in LABELS
            or quarter not in ("Q1", "Q2", "Q3", "Q4")
            or obs.get("duration") not in ("3M", "instant")
            or not isinstance(value, (int, float))
            or not value
        ):
            continue
        concept = str(obs.get("concept") or "")
        sheet = concept.split(":")[1] if concept.count(":") else concept
        sheets.setdefault((str(obs.get("document_id")), sheet), []).append(
            (concept, metric, f"{obs['fiscal_year']}{quarter}", float(value))
        )
    receipts: Receipts = {}
    for (document_id, _sheet), cells in sheets.items():
        fresh: list[tuple[str, str, str, float, tuple[str, str]]] = []
        old = checked = checked_a_year = 0
        for concept, metric, period, value in cells:
            if period not in releases:
                continue
            if any(r < period and first_line(r, metric, value) for r in releases):
                old += 1
                continue
            line = first_line(period, metric, value)
            if line is None:
                continue
            fresh.append((concept, metric, period, value, line))
            if (_before(period, 1), metric) in mentions:
                checked += 1
                checked_a_year += (_before(period, 4), metric) in mentions
        if checked >= 3 and checked_a_year >= 1 and old <= 0.15 * len(fresh):
            for concept, metric, period, value, (release_id, quote) in fresh:
                receipts[(document_id, concept, metric, period)] = {
                    "document_id": release_id,
                    "quote": quote,
                    "value": value,
                }
    return receipts


_RELEASE_FAMILIES = ("results_release", "presentation", "interim_report", "quarterly_report")


def _meta_key(source_key: str) -> str:
    return f"release_receipts:{source_key}"


def read_receipts(store: FilingsStore, source_key: str) -> Receipts:
    """Stored lines whose workbook and release are both still in the library."""
    stored = json.loads(store.get_meta(_meta_key(source_key)) or "{}").get("receipts", [])
    if not stored:
        return {}
    known = {
        str(row["document_id"])
        for row in store.conn.execute(
            "SELECT document_id FROM documents WHERE source_key = ?", (source_key,)
        )
    }
    return {
        (r["workbook"], r["concept"], r["metric"], r["period"]): {
            "document_id": r["document_id"],
            "quote": r["quote"],
            "value": r["value"],
        }
        for r in stored
        if r["document_id"] in known and r["workbook"] in known
    }


def sync_release_receipts_for_company(source_key: str, store: FilingsStore) -> int:
    """Compare workbooks and releases again whenever either has changed."""
    figures = [
        o
        for o in store.list_financial_observations(source_key)
        if o["source_method"] == "databook_xlsx" and int(o["fiscal_year"] or 0) >= 2024
    ]
    if not figures:
        return 0
    marks = ",".join("?" * len(_RELEASE_FAMILIES))
    rows = store.conn.execute(
        f"""
        SELECT document_id, fiscal_period FROM documents
        WHERE source_key = ? AND form_family IN ({marks}) AND fiscal_period >= '2024'
        ORDER BY document_id
        """,
        (source_key, *_RELEASE_FAMILIES),
    ).fetchall()
    releases: dict[str, list[dict[str, str]]] = {}
    documents = []
    for row in rows:
        quarter = _as_quarter(str(row["fiscal_period"] or ""))
        if quarter is None:
            continue
        document_id = str(row["document_id"])
        text = "\n".join(s.markdown or "" for s in store.get_sections(document_id))
        releases.setdefault(quarter, []).append({"document_id": document_id, "text": text})
        documents.append((document_id, quarter, hashlib.sha256(text.encode()).hexdigest()))
    state = [
        RECEIPTS_VERSION,
        documents,
        sorted(
            [
                str(o["document_id"]),
                str(o["concept"]),
                str(o["fiscal_year"]) + str(o["fiscal_period"]),
                str(o["duration"]),
                repr(o["value"]),
            ]
            for o in figures
        ),
    ]
    fingerprint = hashlib.sha256(json.dumps(state).encode()).hexdigest()
    if json.loads(store.get_meta(_meta_key(source_key)) or "{}").get("inputs") == fingerprint:
        return 0
    receipts = workbook_receipts(figures, releases)
    store.set_meta(
        _meta_key(source_key),
        json.dumps(
            {
                "inputs": fingerprint,
                "receipts": [
                    {
                        "workbook": workbook,
                        "concept": concept,
                        "metric": metric,
                        "period": period,
                        **receipt,
                    }
                    for (workbook, concept, metric, period), receipt in sorted(receipts.items())
                ],
            },
            ensure_ascii=False,
        ),
    )
    return len(receipts)


def _as_quarter(period: str) -> str | None:
    """Annual and half-year results are those of the fourth and second quarter."""
    quarter = re.sub(r"FY\Z", "Q4", re.sub(r"H1\Z", "Q2", period))
    return quarter if re.fullmatch(r"20\d{2}Q[1-4]", quarter) else None
