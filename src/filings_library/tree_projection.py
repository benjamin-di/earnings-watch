"""Deterministic Tier-2 statement tree -> canonical `financial_observations` projection.

Projects PDF (`pdf_layout`) and HTML (`sec_html_table`) As-Reported statement trees into
canonical `CORPORATE_METRICS` observations (`tier=2`, `source_method='pdf_tree'` /
`'html_tree'`, `verification_status='unverified'`; `databook_quality.qualify_observations`
qualifies them on read). SEC and ESEF XBRL trees are skipped because they already produce
Tier-1 observations.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from filings_library.financials import sanitize_filed_date
from filings_library.models import CompanyTarget
from filings_library.periods import iso_date_to_fiscal_period

if TYPE_CHECKING:
    from filings_library.cas import ContentAddressedStore
    from filings_library.store import FilingsStore

_TREE_SOURCE_METHOD_MAP: dict[str, str] = {
    "pdf_layout": "pdf_tree",
    "sec_html_table": "html_tree",
}

_CANONICAL_PERIOD_SPLIT_RE = re.compile(r"^(\d{4})(FY|Q[1-4]|H[12])$")

# Exact canonical concepts produced by pdf_statements / html_statements
_EXACT_PNL_CONCEPTS: dict[str, str] = {
    "pdf:pnl:revenue": "revenue",
    "pdf:pnl:cost_of_revenue": "cost_of_revenue",
    "pdf:pnl:gross_profit": "gross_profit",
    "pdf:pnl:operating_profit_loss": "operating_income",
    "pdf:pnl:profit_loss_before_tax": "pretax_income",
    "pdf:pnl:income_tax": "income_tax",
    "pdf:pnl:net_profit_loss": "net_income",
}

_EXACT_BS_CONCEPTS: dict[str, str] = {
    "pdf:bs:total_current_assets": "current_assets",
    "pdf:bs:total_assets": "total_assets",
    "pdf:bs:total_current_liabilities": "current_liabilities",
    "pdf:bs:total_liabilities": "total_liabilities",
    "pdf:bs:total_equity": "stockholders_equity",
    "pdf:bs:net_assets": "stockholders_equity",
}

_EXACT_CF_CONCEPTS: dict[str, str] = {
    "pdf:cf:operating_cash_flow": "operating_cash_flow",
}

# Label patterns for P&L
_PNL_LABEL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^(?:total\s+)?(?:revenues?|turnover|sales)$", re.I), "revenue"),
    (re.compile(r"^cost\s+of\s+(?:sales|revenues?|goods\s+sold)$", re.I), "cost_of_revenue"),
    (
        re.compile(r"^gross\s+\(?(?:profit|loss)\)?(?:\s*/?\s*\(?(?:loss|profit)\)?)?$", re.I),
        "gross_profit",
    ),
    (
        re.compile(r"^(?:research\s+and\s+development|r&d)\s*(?:expenses?|costs?)?$", re.I),
        "rd_expense",
    ),
    (
        re.compile(
            r"^(?:selling,?\s+general\s+and\s+administrative|sg&a|general\s+and\s+administrative|"
            r"administrative\s+expenses?)(?:\s+expenses?)?$",
            re.I,
        ),
        "sga_expense",
    ),
    (
        re.compile(
            r"^(?:operating\s+(?:profit|loss|income)(?:\s*/?\s*\(?(?:loss|profit)\)?)?|"
            r"(?:profit|loss)\s+from\s+operations)$",
            re.I,
        ),
        "operating_income",
    ),
    (
        re.compile(r"^(?:interest\s+expense|finance\s+costs?|borrowing\s+costs?)$", re.I),
        "interest_expense",
    ),
    (
        re.compile(
            r"^(?:\(?(?:profit|loss|income)\)?(?:\s*/?\s*\(?(?:loss|profit)\)?)?\s+before\s+"
            r"(?:income\s+)?tax(?:es|ation)?|income\s+before\s+provision\s+for\s+income\s+tax(?:es)?)$",
            re.I,
        ),
        "pretax_income",
    ),
    (
        re.compile(
            r"^(?:income\s+tax(?:es)?(?:\s+(?:expense|provision|credit|benefit)"
            r"(?:\s*/\s*\(?(?:credit|benefit|expense)\)?)?)?|"
            r"provision\s+for\s+income\s+tax(?:es)?|taxation)$",
            re.I,
        ),
        "income_tax",
    ),
    (
        re.compile(
            r"^(?:net\s+\(?(?:income|profit|loss)\)?(?:\s*/?\s*\(?(?:loss|profit|income)\)?)?|"
            r"(?:\d{3}\.\s*)?\(?(?:profit|loss)\)?(?:\s*/?\s*\(?(?:loss|profit)\)?)?\s+(?:for|of)\s+the\s+(?:year(?:\s*/\s*period)?|period))$",
            re.I,
        ),
        "net_income",
    ),
)

# Label patterns for Cash Flow
_CF_LABEL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"^net\s+cash(?:\s+flows?)?\s+(?:\(used\s+in\)|generated\s+from|provided\s+by|"
            r"from|used\s+in).*operating\s+activities$",
            re.I,
        ),
        "operating_cash_flow",
    ),
    (
        re.compile(
            r"^(?:purchases?\s+of\s+property,?\s+plant\s+and\s+equipment|"
            r"additions?\s+to\s+property,?\s+plant\s+and\s+equipment|"
            r"payments?\s+for\s+property,?\s+plant\s+and\s+equipment|"
            r"capital\s+expenditures?)$",
            re.I,
        ),
        "capex",
    ),
    (
        re.compile(
            r"^(?:dividends?\s+paid(?:\s+to\s+(?:shareholders|owners|equity\s+holders))?|"
            r"payment\s+of\s+dividends?)$",
            re.I,
        ),
        "dividends_paid",
    ),
    (
        re.compile(
            r"^(?:repurchases?\s+of\s+(?:ordinary\s+|common\s+)?shares?|"
            r"payments?\s+for\s+(?:share\s+)?repurchases?|"
            r"purchase\s+of\s+treasury\s+shares?|share\s+buybacks?)$",
            re.I,
        ),
        "share_repurchases",
    ),
)

_DEBT_LABEL_RE = re.compile(
    r"\b(?:borrowings?|bank\s+loans?|short[- ]?term\s+debt|long[- ]?term\s+debt|"
    r"lease\s+liabilities|senior\s+notes?|corporate\s+bonds?|convertible\s+(?:bonds?|notes?)|"
    r"notes?\s+payable|bonds?\s+payable|debentures?|medium[- ]?term\s+notes?|"
    r"current\s+portion\s+of\s+long[- ]?term\s+debt|debt\s+securities\s+issued)\b",
    re.I,
)
_DEBT_EXCLUDE_RE = re.compile(
    r"\b(?:right[- ]?of[- ]?use|lease\s+assets?|receivables?|prepayments?|deposits?|"
    r"deferred\s+tax|trade\s+payables?|accounts?\s+payable|contract\s+liabilities)\b",
    re.I,
)

_STI_LABEL_RE = re.compile(
    r"\b(?:short[- ]?term\s+investments?|time\s+deposits?|term\s+deposits?|"
    r"fixed\s+deposits?|marketable\s+securities|short[- ]?term\s+deposits?)\b",
    re.I,
)
_RESTRICTED_CASH_RE = re.compile(r"\b(?:restricted|pledged|escrow)\b", re.I)

_TAX_EXPENSE_HINT_RE = re.compile(r"\b(?:expense|provision|charge)\b", re.I)
_TAX_CREDIT_ONLY_RE = re.compile(r"\b(?:credit|benefit)\b", re.I)


def _normalize_currency(raw: str | None) -> str:
    ccy = (raw or "").strip().upper()
    if ccy == "RMB":
        return "CNY"
    return ccy


def _infer_bs_section(row: Mapping[str, Any], active_section: str) -> str:
    concept = str(row.get("concept") or "").lower()
    parent = str(row.get("parent_concept") or "").lower()
    for sec in (
        "non_current_liabilities",
        "current_liabilities",
        "non_current_assets",
        "current_assets",
        "equity",
    ):
        token = f":{sec}:"
        if token in concept or token in parent:
            return sec
    return active_section


def _map_pnl_metric(concept: str, label: str) -> str | None:
    if concept in _EXACT_PNL_CONCEPTS:
        return _EXACT_PNL_CONCEPTS[concept]
    cleaned = re.sub(r"\s+", " ", label.strip())
    for pat, mkey in _PNL_LABEL_PATTERNS:
        if pat.match(cleaned):
            return mkey
    return None


def _map_cf_metric(concept: str, label: str) -> str | None:
    if concept in _EXACT_CF_CONCEPTS:
        return _EXACT_CF_CONCEPTS[concept]
    cleaned = re.sub(r"\s+", " ", label.strip())
    for pat, mkey in _CF_LABEL_PATTERNS:
        if pat.match(cleaned):
            return mkey
    return None


def _map_bs_metric(concept: str, label: str, section: str) -> str | None:
    if concept in _EXACT_BS_CONCEPTS:
        return _EXACT_BS_CONCEPTS[concept]
    cleaned = re.sub(r"\s+", " ", label.strip())
    low = cleaned.lower()

    # Guard against combined Liabilities & Equity or Non-controlling interests
    if "liabilities and" in low or "equity and liabilities" in low:
        return None
    if "non-controlling" in low or "noncontrolling" in low or "minority interest" in low:
        return None

    if re.fullmatch(r"total\s+current\s+assets", low):
        return "current_assets"
    if re.fullmatch(r"total\s+assets", low):
        return "total_assets"
    if re.fullmatch(r"total\s+current\s+liabilities", low):
        return "current_liabilities"
    if re.fullmatch(r"total\s+liabilities", low):
        return "total_liabilities"
    if re.fullmatch(
        r"(?:total\s+(?:shareholders['’]?\s+|stockholders['’]?\s+)?(?:equity|deficits?)|"
        r"net\s+assets)",
        low,
    ):
        return "stockholders_equity"

    # Cash & cash equivalents (exclude restricted / pledged cash)
    if re.fullmatch(
        r"cash(?:\s+and\s+cash\s+equivalents)?", low
    ) and not _RESTRICTED_CASH_RE.search(low):
        return "cash"

    # Short-term investments / time deposits (explicitly exclude restricted/pledged cash)
    if _STI_LABEL_RE.search(low) and not _RESTRICTED_CASH_RE.search(low):
        if section in ("", "current_assets"):
            return "short_term_investments"

    if re.search(r"\b(?:trade|accounts?)\s+receivables?\b", low) and section in (
        "",
        "current_assets",
    ):
        return "accounts_receivable"
    if re.fullmatch(r"inventor(?:y|ies)", low) and section in ("", "current_assets"):
        return "inventory"

    # Financial debt rows (summed per section & period)
    if _DEBT_LABEL_RE.search(low) and not _DEBT_EXCLUDE_RE.search(low):
        if section == "current_liabilities" or re.search(
            r"\b(?:short[- ]?term|current\s+(?:portion|borrowings?|lease|notes?|bonds?))\b", low
        ):
            return "short_term_debt"
        if section == "non_current_liabilities" or re.search(
            r"\b(?:long[- ]?term|non[- ]?current|senior\s+notes?|corporate\s+bonds?|debentures?)\b",
            low,
        ):
            return "long_term_debt"

    return None


def _resolve_fiscal_year_and_period(
    end_iso: str,
    duration: str,
    *,
    tree_form_family: str,
    fy_end_month: int,
    period_scheme: str,
) -> tuple[int, str] | None:
    clean_end = sanitize_filed_date(end_iso)
    if not clean_end:
        return None
    dur = duration.strip()
    if dur == "12M":
        ff = "annual_report"
    elif dur == "instant":
        ff = ""
    elif dur == "6M" and (period_scheme == "half-year" or tree_form_family == "interim_report"):
        ff = "interim_report"
    else:
        ff = "quarterly_report"

    canonical = iso_date_to_fiscal_period(
        clean_end,
        form_family=ff,
        fy_end_month=fy_end_month,
        period_scheme=period_scheme,
    )
    if not canonical:
        return None
    m = _CANONICAL_PERIOD_SPLIT_RE.match(canonical)
    if not m:
        return None
    return int(m.group(1)), m.group(2)


def project_statement_tree_observations(
    tree: Mapping[str, Any],
    *,
    fy_end_month: int = 12,
    period_scheme: str = "calendar-q",
) -> list[dict[str, Any]]:
    """Project a single `pdf_layout` or `sec_html_table` statement tree into tier-2 observations."""
    raw_method = str(tree.get("source_method") or "").strip()
    out_method = _TREE_SOURCE_METHOD_MAP.get(raw_method)
    if out_method is None:
        return []

    source_key = str(tree.get("source_key") or "").strip()
    document_id = str(tree.get("document_id") or "").strip()
    filed_date = sanitize_filed_date(str(tree.get("filing_date") or ""))
    tree_form_family = str(tree.get("form_family") or "").strip()
    statements = tree.get("statements")
    if not source_key or not isinstance(statements, Mapping):
        return []

    # Key: (stmt_kind, metric_key, fy, fp, duration) -> obs dict
    projected: dict[tuple[str, str, int, str, str], dict[str, Any]] = {}
    # Track tax row labels so we can apply pretax-aware sign normalization after scanning P&L
    tax_meta: dict[tuple[int, str, str], str] = {}

    for stmt_kind in ("pnl", "bs", "cf"):
        stmt = statements.get(stmt_kind)
        if not isinstance(stmt, Mapping):
            continue
        stmt_unit = _normalize_currency(str(stmt.get("unit") or ""))
        rows = stmt.get("rows")
        if not isinstance(rows, list):
            continue

        active_section = ""
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            concept = str(row.get("concept") or "")
            label = str(row.get("label") or "").strip()

            if row.get("is_abstract"):
                if stmt_kind == "bs":
                    active_section = _infer_bs_section(row, active_section)
                continue

            # Skip memo sub-lines like "of which:"
            if int(row.get("depth") or 0) >= 2 and re.match(
                r"^(?:of\s+which\b|[a-z]\))", label, re.I
            ):
                continue

            if stmt_kind == "pnl":
                mkey = _map_pnl_metric(concept, label)
            elif stmt_kind == "bs":
                eff_sec = _infer_bs_section(row, active_section)
                mkey = _map_bs_metric(concept, label, eff_sec)
            else:
                mkey = _map_cf_metric(concept, label)

            if mkey is None:
                continue

            values = row.get("values")
            if not isinstance(values, list):
                continue

            for cell in values:
                if not isinstance(cell, Mapping):
                    continue
                raw_val = cell.get("val")
                if not isinstance(raw_val, (int, float)) or not math.isfinite(raw_val):
                    continue
                val = float(raw_val)
                end_iso = sanitize_filed_date(str(cell.get("end") or ""))
                duration = str(cell.get("duration") or ("instant" if stmt_kind == "bs" else "12M"))
                fy_fp = _resolve_fiscal_year_and_period(
                    end_iso,
                    duration,
                    tree_form_family=tree_form_family,
                    fy_end_month=fy_end_month,
                    period_scheme=period_scheme,
                )
                if fy_fp is None:
                    continue
                fy, fp = fy_fp
                ccy = _normalize_currency(str(cell.get("unit") or "")) or stmt_unit
                locator = str(cell.get("locator") or "")
                slot = (stmt_kind, mkey, fy, fp, duration)

                if mkey in ("short_term_debt", "long_term_debt"):
                    existing = projected.get(slot)
                    if existing is not None:
                        if existing["currency"] == ccy or not existing["currency"]:
                            existing["value"] = round(float(existing["value"]) + val, 6)
                            if not existing["currency"]:
                                existing["currency"] = ccy
                    else:
                        projected[slot] = {
                            "source_key": source_key,
                            "statement": stmt_kind,
                            "metric_key": mkey,
                            "label": label,
                            "fiscal_year": fy,
                            "fiscal_period": fp,
                            "period_end": end_iso,
                            "duration": duration,
                            "basis": "reported",
                            "value": round(val, 6),
                            "currency": ccy,
                            "scale": 1,
                            "decimals": 0,
                            "document_id": document_id,
                            "locator": locator,
                            "tier": 2,
                            "source_method": out_method,
                            "concept": concept,
                            "verification_status": "unverified",
                            "filed_date": filed_date,
                        }
                elif slot not in projected:
                    projected[slot] = {
                        "source_key": source_key,
                        "statement": stmt_kind,
                        "metric_key": mkey,
                        "label": label,
                        "fiscal_year": fy,
                        "fiscal_period": fp,
                        "period_end": end_iso,
                        "duration": duration,
                        "basis": "reported",
                        "value": round(val, 6),
                        "currency": ccy,
                        "scale": 1,
                        "decimals": 0,
                        "document_id": document_id,
                        "locator": locator,
                        "tier": 2,
                        "source_method": out_method,
                        "concept": concept,
                        "verification_status": "unverified",
                        "filed_date": filed_date,
                    }
                    if mkey == "income_tax":
                        tax_meta[(fy, fp, duration)] = label

    # Tax sign normalization: IFRS PDFs often print tax expense as negative "(12,345)".
    # Normalize income_tax so positive = tax expense (matching financials.py ROIC eff_tax = tax / pretax).
    for (fy, fp, duration), tax_label in tax_meta.items():
        tax_obs = projected.get(("pnl", "income_tax", fy, fp, duration))
        if tax_obs is None or float(tax_obs["value"]) >= 0:
            continue
        has_expense_hint = bool(_TAX_EXPENSE_HINT_RE.search(tax_label))
        is_credit_only = bool(_TAX_CREDIT_ONLY_RE.search(tax_label)) and not has_expense_hint
        pretax_obs = projected.get(("pnl", "pretax_income", fy, fp, duration))
        pretax_pos = pretax_obs is not None and float(pretax_obs["value"]) > 0
        if has_expense_hint or (pretax_pos and not is_credit_only):
            tax_obs["value"] = round(abs(float(tax_obs["value"])), 6)

    return list(projected.values())


def sync_projected_observations_for_company(
    company: CompanyTarget,
    store: FilingsStore,
    cas: ContentAddressedStore,
) -> int:
    """Project all `pdf_layout` / `sec_html_table` statement trees for `company` into SQLite."""
    total_written = 0
    meta_rows = store.list_filing_statement_trees(company.source_key, limit=200)
    for mr in meta_rows:
        doc_id = str(mr.get("document_id") or "").strip()
        sha = str(mr.get("tree_sha256") or "").strip()
        if not doc_id or not sha or not cas.has(sha):
            continue
        try:
            tree = json.loads(cas.get_bytes(sha).decode("utf-8"))
        except Exception:
            continue
        if not isinstance(tree, Mapping):
            continue
        raw_method = str(tree.get("source_method") or "").strip()
        out_method = _TREE_SOURCE_METHOD_MAP.get(raw_method)
        if out_method is None:
            continue
        obs = project_statement_tree_observations(
            tree,
            fy_end_month=company.fy_end_month,
            period_scheme=company.period_scheme,
        )
        total_written += store.replace_financial_observations_for_document(doc_id, out_method, obs)

    store.delete_orphaned_tree_observations(company.source_key)
    return total_written


__all__ = [
    "project_statement_tree_observations",
    "sync_projected_observations_for_company",
]
