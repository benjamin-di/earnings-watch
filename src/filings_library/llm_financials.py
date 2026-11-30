"""Tier 3 bounded LLM financial & KPI extractor with literal number-in-section verification."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from typing import Any

from filings_library.financials import (
    BANK_METRICS,
    CORPORATE_METRICS,
    LEGACY_STATEMENT_MAP,
    TemplateKind,
    build_financial_statements,
    number_occurs_in_text,
    sanitize_filed_date,
)

DEFAULT_TIER3_MAX_CALLS_PER_RUN = 15
_VALID_DURATIONS = frozenset({"3M", "6M", "9M", "12M", "instant"})
_VALID_PERIODS = frozenset({"FY", "Q1", "Q2", "Q3", "Q4", "H1", "H2"})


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
