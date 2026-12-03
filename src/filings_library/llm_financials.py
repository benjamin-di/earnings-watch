"""Tier 3 bounded LLM financial & KPI extractor with literal number-in-section verification."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from filings_library.financials import (
    BANK_METRICS,
    CORPORATE_METRICS,
    LEGACY_STATEMENT_MAP,
    TemplateKind,
    build_financial_statements,
    number_occurs_in_text,
    sanitize_filed_date,
)

if TYPE_CHECKING:
    from earnings_watch.llm.runner import AgentRunner
    from filings_library.models import CompanyTarget
    from filings_library.store import FilingsStore

DEFAULT_TIER3_MAX_CALLS_PER_RUN = 15
BANK_CAPITAL_EXTRACTOR_VERSION = "llm-bank-capital-1"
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
)
_CAPITAL_KEYWORD_RE = re.compile(
    r"\b(?:cet\s*1|common\s+equity\s+tier\s+[1i]|risk[\s-]+weighted|rwa|trea|"
    r"foreseeable|dividend\s+accrual|buyback|mda|srep|tier\s+[1i]\s+capital|"
    r"total\s+capital\s+ratio|leverage\s+ratio)\b",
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
        literal_ok = bool(section_text) and number_occurs_in_text(val, section_text, scale=scale)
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
        f"Extract regulatory capital metrics and foreseeable distributions for {company_name}.\n"
        f"Target periods: {', '.join(target_periods)}.\n"
        f"Allowed metric_keys (all statement='capital', duration='instant'): {metric_list}.\n"
        "Definitions:\n"
        "- cet1_capital: Common Equity Tier 1 (CET1) regulatory capital (transitional default; base currency units).\n"
        "- rwa: Total Risk-Weighted Assets / Total Risk Exposure Amount (TREA) in base currency units.\n"
        "- cet1_ratio: CET1 ratio as a decimal fraction (e.g. 0.142 for 14.2%).\n"
        "- foreseeable_distributions: Foreseeable dividends + authorised share buybacks deducted from CET1 (positive magnitude, base currency units).\n"
        "- tier1_capital: Tier 1 regulatory capital (base currency units).\n"
        "- tier1_ratio / total_capital_ratio / leverage_ratio / cet1_mda_requirement: decimal fractions (e.g. 0.1021 for 10.21%).\n"
        "Rules:\n"
        '1. Return ONLY a JSON object: {"observations": [...]}.\n'
        "2. Every observation MUST include: statement='capital', metric_key, label, fiscal_year (int), "
        "fiscal_period (FY|Q1|Q2|Q3|Q4|H1|H2), period_end (YYYY-MM-DD), duration='instant', "
        "basis='reported', value (raw base currency units for monetary items; decimal 0..1 for ratios), "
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
                # Normalize percentage-point ratio responses (e.g. 14.2 -> 0.142)
                if d["metric_key"].endswith("_ratio") or d["metric_key"] == "cet1_mda_requirement":
                    v = float(d["value"])
                    if 1.0 < abs(v) <= 100.0:
                        d["value"] = v / 100.0
                    d["currency"] = "ratio"
                    d["scale"] = 1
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
