"""Tier 3 bounded LLM financial & KPI extractor with literal number-in-section verification."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from filings_library import financials
from filings_library.financials import (
    BANK_METRICS,
    CORPORATE_METRICS,
    LEGACY_STATEMENT_MAP,
    TemplateKind,
    build_financial_statements,
    sanitize_filed_date,
)

if TYPE_CHECKING:
    from earnings_watch.llm.runner import AgentRunner
    from filings_library.models import CompanyTarget
    from filings_library.store import FilingsStore

DEFAULT_TIER3_MAX_CALLS_PER_RUN = 15
BANK_CAPITAL_EXTRACTOR_VERSION = "llm-bank-capital-2"
BANK_AQ_EXTRACTOR_VERSION = "llm-bank-aq-2"
BANK_CAPITAL_METRICS: tuple[str, ...] = (
    "cet1_capital",
    "rwa",
    "cet1_ratio",
    "foreseeable_distributions",
    "tier1_capital",
    "tier1_ratio",
    "total_capital_ratio",
    "leverage_ratio",
    "cet1_mda_requirement",
    "lcr",
    "nsfr",
    "at1_coupon",
)
BANK_ASSET_QUALITY_METRICS: tuple[str, ...] = (
    "cost_of_risk",
    "npl_ratio",
    "npl_coverage_ratio",
    "npl_gross",
    "npl_ratio_net",
    "stage2_loans",
    "loan_loss_allowances",
)
_CAPITAL_KEYWORD_RE = re.compile(
    r"\b(?:cet\s*1|common\s+equity\s+tier\s+[1i]|risk[\s-]+weighted|rwa|trea|"
    r"foreseeable|dividend\s+accrual|buyback|mda|srep|p2r|pillar\s*2|"
    r"tier\s+[1i]\s+capital|total\s+capital\s+ratio|leverage\s+ratio|"
    r"lcr|liquidity\s+coverage|nsfr|net\s+stable\s+funding|"
    r"at\s*1|additional\s+tier\s+[1i])\b",
    re.IGNORECASE,
)
_AQ_KEYWORD_RE = re.compile(
    r"\b(?:asset\s+quality|npl|npe|non[\s-]+performing|stage\s*2|stage\s*3|"
    r"cost\s+of\s+risk|coverage\s+ratio|provision\s+coverage|impairment\s+allowance|"
    r"loan\s+loss\s+allowance|ecl|90\+\s*dpd|90\+\s*npl|bad\s+loans|unlikely\s+to\s+pay|"
    r"credit[\s-]+impaired|gross\s+doubtful|doubtful\s+outstandings|doubtful\s+loans|"
    r"gross\s+carrying\s+amount|defaulted\s+exposures)\b",
    re.IGNORECASE,
)
_VALID_DURATIONS = frozenset({"3M", "6M", "9M", "12M", "instant"})
_VALID_PERIODS = frozenset({"FY", "Q1", "Q2", "Q3", "Q4", "H1", "H2"})


class BankCapitalObservationItem(BaseModel):
    statement: str = "capital"
    metric_key: str
    label: str = ""
    fiscal_year: int
    fiscal_period: str
    period_end: str
    duration: str = "instant"
    basis: str = "reported"
    value: float
    currency: str = ""
    scale: int = 1
    locator: str


class BankCapitalExtractionPayload(BaseModel):
    observations: list[BankCapitalObservationItem] = Field(default_factory=list)


def build_financials_extraction_prompt(
    *,
    company_name: str,
    template_kind: TemplateKind,
    sections: Sequence[Mapping[str, str]],
    target_periods: Sequence[str] = ("FY2023", "FY2024", "FY2025", "2026Q1", "2026Q2", "2026Q3"),
) -> str:
    """Build a strict JSON-only extraction prompt with sign-convention and citation rules."""
    specs = BANK_METRICS if template_kind == "bank" else CORPORATE_METRICS
    metric_list = ", ".join(f"{m.key} ({m.statement})" for m in specs)
    section_blocks = "\n\n".join(
        f"### LOCATOR: {s['locator']} ({s.get('title', '')})\n{s['markdown']}" for s in sections
    )
    return (
        f"Extract historical financial statements and key management KPIs for {company_name}.\n"
        f"Template: {template_kind}. Target periods: {', '.join(target_periods)}.\n"
        f"Allowed standard metric_keys: {metric_list}.\n"
        "For company-specific KPIs (5-10 max), use statement='kpi' and metric_key='kpi:<snake_case>'.\n"
        "Rules:\n"
        '1. Return ONLY a JSON object: {"observations": [...]}.\n'
        "2. Every observation MUST include: statement, metric_key, label, fiscal_year (int), "
        "fiscal_period (FY|Q1|Q2|Q3|Q4|H1|H2), period_end (YYYY-MM-DD), duration (3M|6M|9M|12M|instant), "
        "basis (reported|adjusted), value (number in raw base currency units), currency (ISO code or 'ratio'), "
        "scale (reported table scale e.g. 1000000 for millions), and locator (exact LOCATOR string above).\n"
        "3. Preserve exact signs from the filing; never invent or interpolate missing numbers.\n"
        "4. Do NOT confuse revenue/operating income with net income, or YTD (6M/9M) with standalone quarters.\n\n"
        f"{section_blocks}"
    )


def validate_llm_extracted_observations(
    raw_items: Sequence[Mapping[str, Any]],
    *,
    source_key: str,
    document_id: str,
    filed_date: str,
    sections_by_locator: Mapping[str, str],
    default_currency: str = "",
) -> list[dict[str, Any]]:
    """Validate Tier 3 LLM observations with literal number-in-section checks and tie-outs.

    Fail-open with visibility:
    - Numbers that literally occur in the cited section start as `'verified'`.
    - Numbers that fail the literal-occurrence check are flagged `'unverified'` (never silently trusted).
    - Observations whose period fails an arithmetic tie-out check are flagged `'mismatch'`.
    """
    clean_filed = sanitize_filed_date(filed_date)
    validated: list[dict[str, Any]] = []
    # Both Tier 3 selectors normally return at most four sections per document.
    tokens_for = lru_cache(maxsize=4)(financials.extract_all_numeric_tokens)

    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        stmt = LEGACY_STATEMENT_MAP.get(str(item.get("statement") or "").strip().lower())
        metric_key = str(item.get("metric_key") or "").strip()
        fp = str(item.get("fiscal_period") or "").strip().upper()
        dur = str(item.get("duration") or "").strip()
        pe = sanitize_filed_date(str(item.get("period_end") or ""))
        locator = str(item.get("locator") or "").strip()
        raw_val = item.get("value")
        try:
            fy = int(item.get("fiscal_year") or 0)
            val = float(raw_val)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if (
            stmt is None
            or not metric_key
            or fy < 2000
            or fy > 2099
            or fp not in _VALID_PERIODS
            or dur not in _VALID_DURATIONS
            or not pe
            or not math.isfinite(val)
        ):
            continue

        scale = int(item.get("scale") or 1)
        if scale <= 0:
            scale = 1
        section_text = sections_by_locator.get(locator, "")
        literal_ok = bool(section_text) and financials.number_occurs_in_tokens(
            val, tokens_for(section_text), scale=scale
        )
        status = "verified" if literal_ok else "unverified"
        decimals = -int(round(math.log10(scale))) if scale >= 10 else None

        validated.append(
            {
                "source_key": source_key,
                "statement": stmt,
                "metric_key": metric_key,
                "label": str(item.get("label") or metric_key),
                "fiscal_year": fy,
                "fiscal_period": fp,
                "period_end": pe,
                "duration": dur,
                "basis": str(item.get("basis") or "reported"),
                "value": val,
                "currency": str(item.get("currency") or default_currency),
                "scale": 1,
                "decimals": decimals,
                "document_id": document_id,
                "locator": locator,
                "tier": 3,
                "source_method": "llm_pdf",
                "concept": f"llm:{metric_key}",
                "verification_status": status,
                "filed_date": clean_filed,
            }
        )

    tokens_for.cache_clear()
    # Run arithmetic tie-out checks and mark periods with failed checks as 'mismatch'
    if validated:
        built = build_financial_statements(validated, periodicity="combined")
        warn_periods = {
            str(c["period"]) for c in built.get("checks", []) if c.get("status") == "warn"
        }
        if warn_periods:
            for obs in validated:
                pkey = (
                    f"FY{obs['fiscal_year']}"
                    if obs["fiscal_period"] == "FY"
                    else f"{obs['fiscal_year']}{obs['fiscal_period']}"
                )
                if pkey in warn_periods and obs["verification_status"] == "verified":
                    obs["verification_status"] = "mismatch"

    return validated


def parse_llm_json_response(raw_text: str) -> list[dict[str, Any]]:
    """Extract the `observations` array from raw LLM output (handles fenced JSON blocks)."""
    text = (raw_text or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3:
            text = "\n".join(lines[1:-1]).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return []
    try:
        parsed = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return []
    items = parsed.get("observations") if isinstance(parsed, dict) else None
    return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []


def select_bank_capital_sections(
    sections: Sequence[Mapping[str, Any]],
    *,
    max_sections: int = 4,
    max_chars: int = 24_000,
) -> list[dict[str, str]]:
    """Score and select the highest-signal capital sections from a bank filing."""
    scored: list[tuple[int, int, str, str, str]] = []
    for idx, sec in enumerate(sections):
        locator = str(sec.get("locator") or "")
        title = str(sec.get("title") or "")
        markdown = str(sec.get("markdown") or "")
        if not locator or not markdown:
            continue
        title_hits = len(_CAPITAL_KEYWORD_RE.findall(title))
        body_hits = len(_CAPITAL_KEYWORD_RE.findall(markdown))
        score = title_hits * 8 + body_hits
        if score <= 0:
            continue
        scored.append((score, -idx, locator, title, markdown))

    scored.sort(reverse=True)
    chosen: list[dict[str, str]] = []
    used_chars = 0
    for _score, _neg_idx, locator, title, markdown in scored[:max_sections]:
        remaining = max_chars - used_chars
        if remaining < 500:
            break
        trimmed = markdown[:remaining]
        chosen.append({"locator": locator, "title": title, "markdown": trimmed})
        used_chars += len(trimmed)
    return chosen


def build_bank_capital_extraction_prompt(
    *,
    company_name: str,
    sections: Sequence[Mapping[str, str]],
    target_periods: Sequence[str] = ("FY2024", "FY2025", "2026Q1", "2026Q2", "2026Q3"),
) -> str:
    """Build a focused JSON-only prompt for bank regulatory capital & foreseeable distributions."""
    metric_list = ", ".join(BANK_CAPITAL_METRICS)
    section_blocks = "\n\n".join(
        f"### LOCATOR: {s['locator']} ({s.get('title', '')})\n{s['markdown']}" for s in sections
    )
    return (
        f"Extract regulatory capital, liquidity, and AT1 distribution metrics for {company_name}.\n"
        f"Target periods: {', '.join(target_periods)}.\n"
        f"Allowed metric_keys: {metric_list}.\n"
        "Definitions:\n"
        "- cet1_capital: Common Equity Tier 1 (CET1) regulatory capital (transitional default; statement='capital', duration='instant', base currency units).\n"
        "- rwa: Total Risk-Weighted Assets / Total Risk Exposure Amount (TREA) in base currency units (statement='capital', duration='instant').\n"
        "- cet1_ratio: CET1 ratio as a decimal fraction (e.g. 0.142 for 14.2%; statement='capital', duration='instant').\n"
        "- foreseeable_distributions: Foreseeable dividends + authorised share buybacks deducted from CET1 (positive magnitude, base currency units; statement='capital', duration='instant').\n"
        "- tier1_capital: Tier 1 regulatory capital (base currency units; statement='capital', duration='instant').\n"
        "- tier1_ratio / total_capital_ratio / leverage_ratio / cet1_mda_requirement: decimal fractions (e.g. 0.1021 for 10.21%; statement='capital', duration='instant'). "
        "Note: cet1_mda_requirement is the CET1 SREP / MDA trigger (Pillar 1 + P2R CET1 + CBR).\n"
        "- lcr: Liquidity Coverage Ratio as a decimal fraction (NOTE: LCR usually exceeds 100%, e.g. 1.45 for 145%; statement='capital', duration='instant').\n"
        "- nsfr: Net Stable Funding Ratio as a decimal fraction (NOTE: NSFR usually exceeds 100%, e.g. 1.28 for 128%; statement='capital', duration='instant').\n"
        "- at1_coupon: Additional Tier 1 (AT1) coupon / interest distribution paid or accrued to AT1 holders in the period "
        "(positive magnitude in base currency units; statement='pnl', duration='12M'/'9M'/'6M'/'3M').\n"
        "Rules:\n"
        '1. Return ONLY a JSON object: {"observations": [...]}.\n'
        "2. Every observation MUST include: statement ('capital' for stock/ratios; 'pnl' for at1_coupon), metric_key, label, fiscal_year (int), "
        "fiscal_period (FY|Q1|Q2|Q3|Q4|H1|H2), period_end (YYYY-MM-DD), duration ('instant' for capital/liquidity; '12M'/'9M'/'6M'/'3M' for at1_coupon), "
        "basis='reported', value (raw base currency units for monetary items; decimal fraction for ratios), "
        "currency (ISO code like EUR/GBP/USD or 'ratio'), scale (table scale e.g. 1000000 for millions, 1 for ratios), "
        "and locator (exact LOCATOR string above).\n"
        "3. Extract ONLY numbers explicitly printed in the text/tables. Never invent or interpolate.\n"
        "4. Verify cet1_capital / rwa matches cet1_ratio before outputting.\n\n"
        f"{section_blocks}"
    )


async def extract_bank_capital_for_company(
    store: FilingsStore,
    company: CompanyTarget,
    *,
    runner: AgentRunner,
    max_documents: int = 2,
    force: bool = False,
) -> dict[str, Any]:
    """Run bounded, cached Tier 3 bank capital extraction on recent filings for one bank."""
    from earnings_watch.llm.runner import AgentTask, NotStarted

    doc_rows = store.conn.execute(
        """
        SELECT document_id, title, form_family, filing_date, period_end
        FROM documents
        WHERE source_key = ?
          AND form_family IN ('results_release', 'quarterly_report', 'interim_report', 'annual_report', 'databook')
        ORDER BY
          CASE form_family
            WHEN 'results_release' THEN 0
            WHEN 'quarterly_report' THEN 1
            WHEN 'interim_report' THEN 2
            WHEN 'annual_report' THEN 3
            ELSE 4
          END,
          CASE WHEN filing_date = 'undated' OR filing_date = '' THEN '0000-00-00' ELSE filing_date END DESC,
          created_at DESC
        LIMIT ?
        """,
        (company.source_key, max(1, max_documents * 3)),
    ).fetchall()

    docs_processed = 0
    docs_cached = 0
    obs_written = 0
    llm_calls = 0

    for row in doc_rows:
        if docs_processed >= max_documents:
            break
        doc_id = str(row["document_id"])
        if not force:
            cached = store.get_financial_mapping(
                company.source_key, BANK_CAPITAL_EXTRACTOR_VERSION, signature=doc_id
            )
            if cached is not None:
                docs_cached += 1
                continue

        raw_sections = store.get_sections(doc_id)
        sec_dicts = [
            {"locator": s.locator, "title": s.title, "markdown": s.markdown} for s in raw_sections
        ]
        selected = select_bank_capital_sections(sec_dicts)
        if not selected:
            continue

        prompt = build_bank_capital_extraction_prompt(
            company_name=company.name,
            sections=selected,
        )
        try:
            res = await runner.run(
                AgentTask(
                    system=(
                        "You are a precision financial analyst extracting bank regulatory capital "
                        "figures strictly from the provided filing excerpts."
                    ),
                    prompt=prompt,
                    schema=BankCapitalExtractionPayload,
                    kind="json",
                    max_turns=1,
                )
            )
        except NotStarted:
            break

        llm_calls += 2 if res.repaired else 1
        docs_processed += 1

        raw_items: list[dict[str, Any]] = []
        if isinstance(res.parsed, BankCapitalExtractionPayload):
            for item in res.parsed.observations:
                d = item.model_dump()
                if d.get("metric_key") not in BANK_CAPITAL_METRICS:
                    continue
                # Normalize percentage-point ratio responses
                mk = str(d.get("metric_key") or "")
                if mk in ("lcr", "nsfr"):
                    # Liquidity ratios routinely exceed 100% (e.g. 145% -> 1.45)
                    v = float(d["value"])
                    if abs(v) > 5.0:
                        d["value"] = v / 100.0
                    d["currency"] = "ratio"
                    d["scale"] = 1
                elif mk.endswith("_ratio") or mk == "cet1_mda_requirement":
                    v = float(d["value"])
                    if 1.0 < abs(v) <= 100.0:
                        d["value"] = v / 100.0
                    d["currency"] = "ratio"
                    d["scale"] = 1
                elif mk == "at1_coupon":
                    d["statement"] = "pnl"
                    if d.get("duration") == "instant":
                        fp = str(d.get("fiscal_period") or "").upper()
                        d["duration"] = (
                            "12M"
                            if fp == "FY"
                            else ("6M" if fp == "H1" else ("9M" if fp == "Q3" else "3M"))
                        )
                raw_items.append(d)

        sections_by_loc = {s["locator"]: s["markdown"] for s in selected}
        validated = validate_llm_extracted_observations(
            raw_items,
            source_key=company.source_key,
            document_id=doc_id,
            filed_date=str(row["filing_date"] or ""),
            sections_by_locator=sections_by_loc,
        )
        if validated:
            obs_written += store.upsert_financial_observations(validated)

        store.upsert_financial_mapping(
            company.source_key,
            BANK_CAPITAL_EXTRACTOR_VERSION,
            signature=doc_id,
            template_kind="bank",
            mapping={"document_id": doc_id, "observations_written": len(validated)},
        )

    return {
        "source_key": company.source_key,
        "docs_processed": docs_processed,
        "docs_cached": docs_cached,
        "llm_calls": llm_calls,
        "observations_written": obs_written,
    }


def select_bank_asset_quality_sections(
    sections: Sequence[Mapping[str, Any]],
    *,
    max_sections: int = 4,
    max_chars: int = 24_000,
) -> list[dict[str, str]]:
    """Score and select the highest-signal asset-quality sections from a bank filing or databook."""
    scored: list[tuple[int, int, str, str, str]] = []
    for idx, sec in enumerate(sections):
        locator = str(sec.get("locator") or "")
        title = str(sec.get("title") or "")
        markdown = str(sec.get("markdown") or "")
        if not locator or not markdown:
            continue
        title_hits = len(_AQ_KEYWORD_RE.findall(title))
        body_hits = len(_AQ_KEYWORD_RE.findall(markdown))
        score = title_hits * 10 + body_hits
        if score <= 0:
            continue
        scored.append((score, -idx, locator, title, markdown))

    scored.sort(reverse=True)
    chosen: list[dict[str, str]] = []
    used_chars = 0
    for _score, _neg_idx, locator, title, markdown in scored[:max_sections]:
        remaining = max_chars - used_chars
        if remaining < 500:
            break
        trimmed = markdown[:remaining]
        chosen.append({"locator": locator, "title": title, "markdown": trimmed})
        used_chars += len(trimmed)
    return chosen


def build_bank_asset_quality_extraction_prompt(
    *,
    company_name: str,
    sections: Sequence[Mapping[str, str]],
    target_periods: Sequence[str] = ("FY2024", "FY2025", "2026Q1", "2026Q2", "2026Q3"),
) -> str:
    """Build a focused JSON-only prompt for bank asset quality (EU NPE, UK IFRS 9 Stage 2/3, 90+ NPL)."""
    metric_list = ", ".join(BANK_ASSET_QUALITY_METRICS)
    section_blocks = "\n\n".join(
        f"### LOCATOR: {s['locator']} ({s.get('title', '')})\n{s['markdown']}" for s in sections
    )
    return (
        f"Extract consolidated Group-level asset quality metrics for {company_name}.\n"
        f"Target periods: {', '.join(target_periods)}.\n"
        f"Allowed metric_keys (all statement='capital'): {metric_list}.\n"
        "Definitions:\n"
        "- cost_of_risk: Annualised cost of risk (loan loss provisions / average customer loans) as a decimal fraction "
        "(e.g. 0.0035 for 35 bps or 0.35%; duration='3M'/'6M'/'9M'/'12M').\n"
        "- npl_ratio: Gross NPL / NPE / Stage 3 / gross doubtful outstandings ratio "
        "(UK banks: Stage 3 or credit-impaired loans % of gross loans; French banks: gross doubtful outstandings ratio; "
        "Nu Holdings: 90+ NPL ratio) as a decimal fraction (e.g. 0.0254 for 2.54%; duration='instant').\n"
        "- npl_coverage_ratio: Cash provision coverage of gross NPLs / NPEs / Stage 3 / doubtful outstandings as a decimal fraction "
        "(NOTE: coverage CAN exceed 100%, e.g. 1.444 for 144.4% or 1.070 for 107.0%; duration='instant').\n"
        "- npl_gross: Total consolidated Gross NPLs / Gross Non-Performing Exposures / Stage 3 credit-impaired gross loans / "
        "gross doubtful outstandings in base currency units (duration='instant'). Do NOT extract sub-buckets like Bad Loans or UTP alone.\n"
        "- npl_ratio_net: Net NPL / NPE ratio after allowances as a decimal fraction (duration='instant').\n"
        "- stage2_loans: Consolidated IFRS 9 Stage 2 gross customer loans in base currency units (duration='instant').\n"
        "- loan_loss_allowances: Total consolidated ECL / accumulated impairment allowance on customer loans "
        "(positive magnitude, base currency units; duration='instant').\n"
        "Rules:\n"
        '1. Return ONLY a JSON object: {"observations": [...]}.\n'
        "2. Always pick consolidated GROUP totals (never Domestic-only or divisional sub-tables).\n"
        "3. Watch for tables printed in thousands (€k) even if the sheet title says 'm' (verify npl_gross / loans ≈ npl_ratio).\n"
        "4. Every observation MUST include: statement='capital', metric_key, label, fiscal_year (int), "
        "fiscal_period (FY|Q1|Q2|Q3|Q4|H1|H2), period_end (YYYY-MM-DD), duration, basis='reported', "
        "value (raw base currency units for monetary items; decimal fraction for ratios), "
        "currency (ISO code or 'ratio'), scale (table scale e.g. 1000000 for millions, 1 for ratios), "
        "and locator (exact LOCATOR string above).\n"
        "5. Extract ONLY numbers explicitly printed in the text/tables. Never invent or interpolate.\n\n"
        f"{section_blocks}"
    )


def normalize_asset_quality_ratio(metric_key: str, raw_val: float) -> float:
    """Normalize percentage-point ratios to decimal while safely preserving >100% coverage ratios."""
    if metric_key == "npl_coverage_ratio":
        # Coverage can legitimately be 1.07 (107%) or 1.444 (144.4%) in decimal, or 45.3 / 144.4 in %.
        return raw_val / 100.0 if abs(raw_val) > 5.0 else raw_val
    if metric_key == "cost_of_risk":
        # CoR in bps (e.g. 35) vs % (e.g. 0.35 or 1.2) vs decimal (0.0035):
        # if > 1.0 and <= 500, treat > 5.0 as bps (35 bps -> 0.0035) and 1..5 as % (1.2% -> 0.012).
        if abs(raw_val) > 5.0:
            return raw_val / 10_000.0
        if abs(raw_val) > 1.0:
            return raw_val / 100.0
        return raw_val
    # npl_ratio / npl_ratio_net: always < 100%
    return raw_val / 100.0 if 1.0 < abs(raw_val) <= 100.0 else raw_val


async def extract_bank_asset_quality_for_company(
    store: FilingsStore,
    company: CompanyTarget,
    *,
    runner: AgentRunner,
    max_documents: int = 2,
    force: bool = False,
) -> dict[str, Any]:
    """Run bounded, cached Tier 3 bank asset-quality extraction over databooks & recent filings."""
    from earnings_watch.llm.runner import AgentTask, NotStarted

    doc_rows = store.conn.execute(
        """
        SELECT document_id, title, form_family, filing_date, period_end
        FROM documents
        WHERE source_key = ?
          AND form_family IN ('databook', 'results_release', 'quarterly_report', 'interim_report', 'annual_report')
        ORDER BY
          CASE form_family
            WHEN 'databook' THEN 0
            WHEN 'results_release' THEN 1
            WHEN 'quarterly_report' THEN 2
            WHEN 'interim_report' THEN 3
            ELSE 4
          END,
          CASE WHEN filing_date = 'undated' OR filing_date = '' THEN '0000-00-00' ELSE filing_date END DESC,
          created_at DESC
        LIMIT ?
        """,
        (company.source_key, max(1, max_documents * 3)),
    ).fetchall()

    docs_processed = 0
    docs_cached = 0
    obs_written = 0
    llm_calls = 0

    for row in doc_rows:
        if docs_processed >= max_documents:
            break
        doc_id = str(row["document_id"])
        if not force:
            cached = store.get_financial_mapping(
                company.source_key, BANK_AQ_EXTRACTOR_VERSION, signature=doc_id
            )
            if cached is not None:
                docs_cached += 1
                continue

        raw_sections = store.get_sections(doc_id)
        sec_dicts = [
            {"locator": s.locator, "title": s.title, "markdown": s.markdown} for s in raw_sections
        ]
        selected = select_bank_asset_quality_sections(sec_dicts)
        if not selected:
            continue

        prompt = build_bank_asset_quality_extraction_prompt(
            company_name=company.name,
            sections=selected,
        )
        try:
            res = await runner.run(
                AgentTask(
                    system=(
                        "You are a precision bank credit analyst extracting consolidated Group "
                        "asset-quality figures strictly from the provided filing excerpts."
                    ),
                    prompt=prompt,
                    schema=BankCapitalExtractionPayload,
                    kind="json",
                    max_turns=1,
                )
            )
        except NotStarted:
            break

        llm_calls += 2 if res.repaired else 1
        docs_processed += 1

        raw_items: list[dict[str, Any]] = []
        if isinstance(res.parsed, BankCapitalExtractionPayload):
            for item in res.parsed.observations:
                d = item.model_dump()
                mk = str(d.get("metric_key") or "")
                if mk not in BANK_ASSET_QUALITY_METRICS:
                    continue
                if mk in ("npl_ratio", "npl_ratio_net", "npl_coverage_ratio", "cost_of_risk"):
                    d["value"] = normalize_asset_quality_ratio(mk, float(d["value"]))
                    d["currency"] = "ratio"
                    d["scale"] = 1
                elif mk == "loan_loss_allowances":
                    d["value"] = abs(float(d["value"]))
                raw_items.append(d)

        sections_by_loc = {s["locator"]: s["markdown"] for s in selected}
        validated = validate_llm_extracted_observations(
            raw_items,
            source_key=company.source_key,
            document_id=doc_id,
            filed_date=str(row["filing_date"] or ""),
            sections_by_locator=sections_by_loc,
        )
        if validated:
            obs_written += store.upsert_financial_observations(validated)

        store.upsert_financial_mapping(
            company.source_key,
            BANK_AQ_EXTRACTOR_VERSION,
            signature=doc_id,
            template_kind="bank",
            mapping={"document_id": doc_id, "observations_written": len(validated)},
        )

    return {
        "source_key": company.source_key,
        "docs_processed": docs_processed,
        "docs_cached": docs_cached,
        "llm_calls": llm_calls,
        "observations_written": obs_written,
    }
