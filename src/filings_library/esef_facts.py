"""Tier 1 ESEF OIM xBRL-JSON parser and rate-limited fetcher (filings.xbrl.org)."""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from datetime import date, timedelta
from typing import Any

import httpx

from filings_library.esef_http import ask_index
from filings_library.esef_listing import EsefIndexUnavailableError, fetch_esef_listing
from filings_library.adapters.esef_xbrl import _detect_esef_language, _parse_esef_revision
from filings_library.cas import ContentAddressedStore
from filings_library.financials import BANK_SIGNAL_METRICS, sanitize_filed_date
from filings_library.models import ArtifactKind, CompanyTarget
from filings_library.periods import iso_date_to_fiscal_period
from filings_library.store import FilingsStore
from filings_library.url_safety import ESEF_ALLOWED_HOSTS, HostResolver, validate_public_https_url

ESEF_API_BASE = "https://filings.xbrl.org"
DEFAULT_MIN_INTERVAL_SECONDS = 1.5

_CORE_OIM_DIMENSIONS = frozenset({"concept", "entity", "period", "unit"})
_CANONICAL_RE = re.compile(r"^(\d{4})(FY|Q[1-4]|H[12])$")

# Standard IFRS concept map for EU/UK ESEF annual reports (corporate + bank metrics).
ESEF_IFRS_CONCEPT_MAP: dict[str, tuple[str, str, str]] = {
    # Corporate P&L
    "Revenue": ("revenue", "Revenue", "pnl"),
    "RevenueFromContractsWithCustomers": ("revenue", "Revenue", "pnl"),
    "CostOfSales": ("cost_of_revenue", "Cost of Revenue", "pnl"),
    "GrossProfit": ("gross_profit", "Gross Profit", "pnl"),
    "ResearchAndDevelopmentExpense": ("rd_expense", "R&D Expense", "pnl"),
    "ProfitLossFromOperatingActivities": ("operating_income", "Operating Income", "pnl"),
    "FinanceCosts": ("interest_expense", "Interest Expense", "pnl"),
    "ProfitLossBeforeTax": ("pretax_income", "Pre-Tax Income", "pnl"),
    "IncomeTaxExpenseContinuingOperations": ("income_tax", "Income Tax", "pnl"),
    "ProfitLoss": ("net_income", "Net Income", "pnl"),
    "ProfitLossAttributableToOwnersOfParent": ("net_income", "Net Income", "pnl"),
    "BasicEarningsLossPerShare": ("eps_basic", "Basic EPS", "pnl"),
    "DilutedEarningsLossPerShare": ("eps_diluted", "Diluted EPS", "pnl"),
    # Bank IFRS P&L
    "InterestRevenueCalculatedUsingEffectiveInterestMethod": (
        "_interest_revenue",
        "Interest Revenue",
        "pnl",
    ),
    "InterestRevenueExpense": ("net_interest_income", "Net Interest Income", "pnl"),
    "NetInterestIncome": ("net_interest_income", "Net Interest Income", "pnl"),
    "InterestExpense": ("_interest_expense", "Interest Expense", "pnl"),
    "FeeAndCommissionIncome": ("net_fee_income", "Net Fee & Commission Income", "pnl"),
    "NetFeeAndCommissionIncome": ("net_fee_income", "Net Fee & Commission Income", "pnl"),
    "TotalOperatingIncome": ("operating_income", "Total Operating Income", "pnl"),
    "OperatingIncome": ("operating_income", "Total Operating Income", "pnl"),
    "NetBankingIncome": ("operating_income", "Total Operating Income", "pnl"),
    "OperatingExpense": ("operating_expenses", "Operating Expenses", "pnl"),
    "ImpairmentLossImpairmentGainAndReversalOfImpairmentLossDeterminedInAccordanceWithIFRS9": (
        "loan_loss_provisions",
        "Loan Loss Provisions",
        "pnl",
    ),
    # Balance Sheet
    "CashAndCashEquivalents": ("cash", "Cash & Equivalents", "bs"),
    "CashAndBalancesWithCentralBanks": (
        "cash_and_central_bank",
        "Cash & Central Bank Balances",
        "bs",
    ),
    "LoansAndAdvancesToCustomers": (
        "loans_and_advances",
        "Loans & Advances to Customers",
        "bs",
    ),
    "DepositsFromCustomers": ("customer_deposits", "Customer Deposits", "bs"),
    "Assets": ("total_assets", "Total Assets", "bs"),
    "CurrentAssets": ("current_assets", "Current Assets", "bs"),
    "Liabilities": ("total_liabilities", "Total Liabilities", "bs"),
    "CurrentLiabilities": ("current_liabilities", "Current Liabilities", "bs"),
    "Equity": ("stockholders_equity", "Stockholders' Equity", "bs"),
    "EquityAttributableToOwnersOfParent": ("stockholders_equity", "Stockholders' Equity", "bs"),
    "perpetual_capital": ("perpetual_capital", "Perpetual Capital (AT1) in Equity", "bs"),
    # Cash Flow
    "CashFlowsFromUsedInOperatingActivities": (
        "operating_cash_flow",
        "Operating Cash Flow",
        "cf",
    ),
    "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities": (
        "capex",
        "Capital Expenditures",
        "cf",
    ),
    "DividendsPaid": ("dividends_paid", "Dividends Paid", "cf"),
}


_OWNERS_PROFIT_CONCEPT = "ProfitLossAttributableToOwnersOfParent"


def strip_oim_unit(raw_unit: str | None) -> str:
    """Normalize OIM unit strings (`iso4217:EUR` -> `EUR`, `iso4217:EUR/xbrli:shares` -> `EUR/shares`)."""
    cleaned = (raw_unit or "").strip()
    if not cleaned:
        return ""
    parts = [p.split(":", 1)[-1] for p in cleaned.split("/")]
    return "/".join(parts)


def normalize_oim_instant(raw_ts: str) -> str | None:
    """Convert OIM exclusive `T00:00:00` end instant (`2026-01-01T00:00:00`) to inclusive ISO date (`2025-12-31`)."""
    text = (raw_ts or "").strip()
    if len(text) < 10:
        return None
    try:
        parsed = date.fromisoformat(text[:10])
    except ValueError:
        return None
    if "T00:00:00" in text:
        parsed = parsed - timedelta(days=1)
    return parsed.isoformat()


def parse_oim_period(raw_period: str) -> tuple[str | None, str | None, str | None]:
    """Parse OIM `period` dimension into `(start_iso, end_iso, duration)`."""
    text = (raw_period or "").strip()
    if not text:
        return None, None, None
    if "/" in text:
        start_raw, end_raw = text.split("/", 1)
        start_iso = start_raw.strip()[:10]
        end_iso = normalize_oim_instant(end_raw)
        if not start_iso or not end_iso:
            return None, None, None
        try:
            days = (date.fromisoformat(end_iso) - date.fromisoformat(start_iso)).days
        except ValueError:
            return None, None, None
        if 330 <= days <= 385:
            dur = "12M"
        elif 160 <= days <= 200:
            dur = "6M"
        elif 250 <= days <= 295:
            dur = "9M"
        elif 70 <= days <= 105:
            dur = "3M"
        else:
            return None, None, None
        return start_iso, end_iso, dur
    end_iso = normalize_oim_instant(text)
    if not end_iso:
        return None, None, None
    return None, end_iso, "instant"


_EQUITY_AXIS = "ifrs-full:ComponentsOfEquityAxis"
# "Other equity interest" is missing on purpose: Spanish banks tag share-based pay with it.
# From the start of the name on: a total "before other equity instruments" is the opposite.
_PERPETUAL_MEMBER = re.compile(
    r"[^:]+:(?:undated|perpetual|deeplysubordinated|supersubordinated|additionaltier1"
    r"|otherequitysecurities|otherequityinstruments)",
    re.IGNORECASE,
)
_PERPETUAL_CONCEPT = "equity-part:perpetual_capital"
# Among the kept facts, one that names the rules they were chosen by. Reports kept before have none.
_RULES_CONCEPT = "kept-facts:rules"
_RULES = 2


def _keeps_equity_parts(compact_facts: list[dict[str, Any]]) -> bool:
    return any(
        f.get("concept") == _RULES_CONCEPT and float(f.get("value") or 0) >= _RULES
        for f in compact_facts
    )


def _one_per_date(parts: dict[tuple[str, str], dict[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """The perpetual capital of each date, from the columns that hold it.

    A bank can show each series in a column of its own, with or without their total beside them.
    A column that equals all others together is that total, give or take rounding when it has
    several parts; so is one of two equal columns.
    """
    facts = []
    for columns in parts.values():
        values = [float(fact["value"]) for fact in columns.values()]
        everything = sum(values)
        slack = 0.001 if len(values) > 2 else 0.0
        total = next((v for v in values if v and abs(2 * v - everything) <= slack * abs(v)), None)
        value = everything if total is None else total
        facts.append({**next(iter(columns.values())), "value": value})
    return facts


def extract_compact_esef_numeric_facts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Filter a raw 26-62MB OIM xBRL-JSON down to compact numeric facts.

    Kept are the facts without a breakdown, and one part of equity: the perpetual capital that
    French banks print inside shareholders' equity and show only in the statement of its changes.
    """
    facts = payload.get("facts")
    if not isinstance(facts, dict):
        return []
    compact: list[dict[str, Any]] = []
    parts: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for fact in facts.values():
        if not isinstance(fact, dict):
            continue
        dims = fact.get("dimensions")
        if not isinstance(dims, dict):
            continue
        breakdown = set(dims) - _CORE_OIM_DIMENSIONS
        perpetual = (
            breakdown == {_EQUITY_AXIS}
            and dims.get("concept") == "ifrs-full:Equity"
            and _PERPETUAL_MEMBER.match(str(dims[_EQUITY_AXIS])) is not None
        )
        if breakdown and not perpetual:
            continue
        raw_val = fact.get("value")
        if raw_val is None or isinstance(raw_val, bool):
            continue
        if isinstance(raw_val, (int, float)):
            num_val = float(raw_val)
        elif isinstance(raw_val, str):
            stripped = raw_val.strip()
            if not stripped or len(stripped) > 40:
                continue
            try:
                num_val = float(stripped)
            except ValueError:
                continue
        else:
            continue
        if not math.isfinite(num_val):
            continue
        concept = _PERPETUAL_CONCEPT if perpetual else str(dims.get("concept") or "").strip()
        period = str(dims.get("period") or "").strip()
        if not concept or not period:
            continue
        raw_dec = fact.get("decimals")
        decimals: int | None = None
        if isinstance(raw_dec, int):
            decimals = raw_dec
        elif isinstance(raw_dec, str) and raw_dec.lstrip("-").isdigit():
            decimals = int(raw_dec)
        unit = strip_oim_unit(str(dims.get("unit") or ""))
        kept = {
            "concept": concept,
            "period": period,
            "unit": unit,
            "value": num_val,
            "decimals": decimals,
        }
        if perpetual:
            parts.setdefault((period, unit), {})[str(dims[_EQUITY_AXIS])] = kept
        else:
            compact.append(kept)
    compact.extend(_one_per_date(parts))
    compact.append(
        {"concept": _RULES_CONCEPT, "period": "", "unit": "", "value": _RULES, "decimals": None}
    )
    return compact


def parse_esef_xbrl_json(
    payload: dict[str, Any] | list[dict[str, Any]],
    *,
    source_key: str,
    fxo_id: str = "",
    document_id: str = "",
    filed_date: str = "",
    fy_end_month: int = 12,
    period_scheme: str = "calendar-q",
) -> list[dict[str, Any]]:
    """Map raw OIM xBRL-JSON (or compact cached facts list) into Tier-1 `financial_observations`."""
    compact_facts = (
        payload if isinstance(payload, list) else extract_compact_esef_numeric_facts(payload)
    )
    clean_filed = sanitize_filed_date(filed_date)
    observations: list[dict[str, Any]] = []
    # Track gross interest revenue/expense per period to derive NII for banks that don't tag NII directly
    interest_parts: dict[tuple[int, str, str, str], dict[str, float]] = {}

    for item in compact_facts:
        full_concept = str(item.get("concept") or "")
        local_name = full_concept.split(":", 1)[-1]
        mapped = ESEF_IFRS_CONCEPT_MAP.get(local_name)
        if mapped is None:
            continue
        metric_key, label, statement = mapped
        _start_iso, end_iso, duration = parse_oim_period(str(item.get("period") or ""))
        if not end_iso or not duration:
            continue
        if statement in ("pnl", "cf") and duration == "instant":
            continue
        if statement == "bs" and duration != "instant":
            continue
        form_family = "annual_report" if duration in ("12M", "instant") else "quarterly_report"
        canonical = iso_date_to_fiscal_period(
            end_iso,
            form_family=form_family,
            fy_end_month=fy_end_month,
            period_scheme=period_scheme,
        )
        if not canonical:
            continue
        m = _CANONICAL_RE.match(canonical)
        if not m:
            continue
        fy, fp = int(m.group(1)), m.group(2)
        if duration == "12M":
            fp = "FY"
        unit = str(item.get("unit") or "")
        val = float(item["value"])

        if metric_key in ("_interest_revenue", "_interest_expense"):
            interest_parts.setdefault((fy, fp, end_iso, unit), {})[metric_key] = val
            continue

        observations.append(
            {
                "source_key": source_key,
                "statement": statement,
                "metric_key": metric_key,
                "label": label,
                "fiscal_year": fy,
                "fiscal_period": fp,
                "period_end": end_iso,
                "duration": duration,
                "basis": "reported",
                "value": val,
                "currency": unit,
                "scale": 1,
                "decimals": item.get("decimals"),
                "document_id": document_id,
                "locator": f"esef:{fxo_id}" if fxo_id else "",
                "tier": 1,
                "source_method": "esef_json",
                "concept": full_concept,
                "verification_status": "verified",
                "filed_date": clean_filed,
            }
        )

    # Net income is the shareholders' part, as in US filings and in the issuers' own headlines. The
    # total, which includes the part of minority owners, only stands in where no split is tagged.
    def _slot(o: dict[str, Any]) -> tuple[Any, ...]:
        return o["fiscal_year"], o["fiscal_period"], o["duration"], o["currency"]

    owners = {_slot(o) for o in observations if o["concept"].endswith(":" + _OWNERS_PROFIT_CONCEPT)}
    observations = [
        o for o in observations if not (o["concept"].endswith(":ProfitLoss") and _slot(o) in owners)
    ]

    # Derive Net Interest Income where gross interest revenue & expense are both present and NII isn't
    existing_nii = {
        (o["fiscal_year"], o["fiscal_period"])
        for o in observations
        if o["metric_key"] == "net_interest_income"
    }
    for (fy, fp, end_iso, unit), parts in interest_parts.items():
        if (fy, fp) in existing_nii:
            continue
        if "_interest_revenue" in parts and "_interest_expense" in parts:
            nii_val = parts["_interest_revenue"] - abs(parts["_interest_expense"])
            observations.append(
                {
                    "source_key": source_key,
                    "statement": "pnl",
                    "metric_key": "net_interest_income",
                    "label": "Net Interest Income",
                    "fiscal_year": fy,
                    "fiscal_period": fp,
                    "period_end": end_iso,
                    "duration": "12M" if fp == "FY" else "6M",
                    "basis": "derived",
                    "value": nii_val,
                    "currency": unit,
                    "scale": 1,
                    "decimals": None,
                    "document_id": document_id,
                    "locator": f"esef:{fxo_id}" if fxo_id else "",
                    "tier": 1,
                    "source_method": "esef_json",
                    "concept": "derived:net_interest_income",
                    "verification_status": "verified",
                    "filed_date": clean_filed,
                }
            )

    return observations


async def sync_esef_json_for_company(
    company: CompanyTarget,
    store: FilingsStore,
    cas: ContentAddressedStore,
    *,
    min_interval_seconds: float = DEFAULT_MIN_INTERVAL_SECONDS,
    last_request_ts: list[float] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: HostResolver | None = None,
    max_filings: int = 4,
    timeout: float = 60.0,
) -> int:
    """Rate-limited fetch of `filings.xbrl.org` xBRL-JSON per LEI with permanent `fxo_id` caching."""
    lei = (company.lei or "").strip()
    if not lei:
        return 0

    ts_box = last_request_ts if last_request_ts is not None else [0.0]

    async def _throttle() -> None:
        if min_interval_seconds <= 0:
            return
        elapsed = time.monotonic() - ts_box[0]
        if elapsed < min_interval_seconds:
            await asyncio.sleep(min_interval_seconds - elapsed)
        ts_box[0] = time.monotonic()

    written_total = 0
    written: dict[str, tuple[str, str]] = {}
    silent: EsefIndexUnavailableError | None = None
    async with httpx.AsyncClient(transport=transport, timeout=timeout) as client:
        await _throttle()
        try:
            items = await fetch_esef_listing(client, lei, store)
        except EsefIndexUnavailableError as exc:
            items, silent = [], exc

        # Newest period_end first; deduplicate by period_end preferring English packages
        best_by_period: dict[str, tuple[tuple[int, str, int, str], tuple[str, str, str, str]]] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            attrs = item.get("attributes") or {}
            if not isinstance(attrs, dict):
                continue
            json_url = str(attrs.get("json_url") or "").strip()
            if not json_url:
                continue
            fxo_id = str(attrs.get("fxo_id") or item.get("id") or "").strip()
            period_end = str(attrs.get("period_end") or "").strip()[:10]
            filed = sanitize_filed_date(
                str(attrs.get("date_added") or attrs.get("processed") or "")
            )
            if not fxo_id or not period_end:
                continue
            report_url = str(attrs.get("report_url") or "").strip()
            is_en = 1 if _detect_esef_language(report_url, attrs) == "en" else 0
            full_url = (
                json_url
                if json_url.startswith(("http://", "https://"))
                else f"{ESEF_API_BASE}{json_url if json_url.startswith('/') else '/' + json_url}"
            )
            rank = (is_en, filed, _parse_esef_revision(fxo_id), fxo_id)
            prev = best_by_period.get(period_end)
            if prev is None or rank > prev[0]:
                best_by_period[period_end] = (rank, (period_end, fxo_id, full_url, filed))

        candidates = [pair[1] for pair in best_by_period.values()]
        if silent is not None:
            # The reports read before are at hand; today's rules apply to them all the same.
            candidates = store.list_esef_json_cache(company.source_key)
        candidates.sort(key=lambda c: c[0], reverse=True)
        for number, (period_end, fxo_id, full_url, filed) in enumerate(candidates[:max_filings]):
            cached = store.get_esef_json_cache(fxo_id)
            compact_facts: list[dict[str, Any]] | None = None
            if cached is not None and cas.has(str(cached["facts_sha256"])):
                compact_facts = json.loads(
                    cas.get_bytes(str(cached["facts_sha256"])).decode("utf-8")
                )
            # A bank's newest report, kept before the parts of equity were, is read once more.
            outdated = (
                compact_facts is not None
                and number == 0
                and not _keeps_equity_parts(compact_facts)
                and store.has_any_metric(company.source_key, BANK_SIGNAL_METRICS)
            )
            if full_url and (compact_facts is None or outdated):
                safe_url = validate_public_https_url(
                    full_url, allowed_hosts=ESEF_ALLOWED_HOSTS, resolver=resolver
                )
                await _throttle()
                fresh: list[dict[str, Any]] | None = None
                try:
                    jresp = await ask_index(
                        client, safe_url, headers={"Accept": "application/json"}
                    )
                    if jresp.status_code == 429 and not outdated:
                        break
                    jresp.raise_for_status()
                    answer = jresp.json()
                    # An answer without the report is neither kept nor in the way of older ones.
                    if isinstance(answer, dict) and answer.get("facts"):
                        fresh = extract_compact_esef_numeric_facts(answer)
                except (httpx.HTTPError, ValueError):
                    if not outdated:
                        raise
                if fresh is not None:
                    compact_facts = fresh
                    compact_bytes = json.dumps(fresh, separators=(",", ":")).encode("utf-8")
                    sha = cas.put_bytes(compact_bytes)
                    store.put_artifact(
                        source_sha256=sha,
                        kind=ArtifactKind.FACTS_JSON,
                        converter_id="esef-xbrl-json",
                        converter_version="1.0.0",
                        artifact_sha256=sha,
                        byte_size=len(compact_bytes),
                    )
                    store.upsert_esef_json_cache(
                        fxo_id,
                        company.source_key,
                        period_end=period_end,
                        facts_sha256=sha,
                        fact_count=len(fresh),
                    )
            if compact_facts is None:
                continue

            doc_row = store.conn.execute(
                """
                SELECT document_id
                FROM documents
                WHERE source_key = ?
                  AND (external_id = ? OR (form_family = 'annual_report' AND period_end = ?))
                ORDER BY CASE WHEN external_id = ? THEN 0 ELSE 1 END,
                         CASE WHEN filing_date = 'undated' THEN '' ELSE filing_date END DESC
                LIMIT 1
                """,
                (company.source_key, fxo_id, period_end, fxo_id),
            ).fetchone()
            matched_doc_id = str(doc_row["document_id"]) if doc_row is not None else ""
            obs = parse_esef_xbrl_json(
                compact_facts,
                source_key=company.source_key,
                fxo_id=fxo_id,
                document_id=matched_doc_id,
                filed_date=filed,
                fy_end_month=company.fy_end_month,
                period_scheme=company.period_scheme,
            )
            written_total += store.upsert_financial_observations(obs)
            written[fxo_id] = (period_end, matched_doc_id)

    # The same report in another language or an earlier edition was read by earlier rules, and its
    # figures would go on competing with these.
    store.delete_sibling_esef_observations(company.source_key, written)
    if silent is not None:
        raise silent
    return written_total
