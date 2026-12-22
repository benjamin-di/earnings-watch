"""EU/UK ESEF As-Reported primary financial statement extractor.

Extracts only `*_pre.xml`, `*_cal.xml`, and `*_lab-en.xml` (or `*_lab.xml`) from each ESEF
package on `filings.xbrl.org` via HTTP `Range` requests (~40 KB instead of 50 MB), joins them
against already-cached OIM `esef_json_cache` facts (including custom `ext:*` issuer extensions),
and emits Contract A `statement_tree.json` for `filing_statement_trees`.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

import httpx

from filings_library.adapters.esef_xbrl import _detect_esef_language
from filings_library.esef_facts import (
    DEFAULT_MIN_INTERVAL_SECONDS,
    ESEF_API_BASE,
    parse_oim_period,
    strip_oim_unit,
)
from filings_library.esef_listing import fetch_esef_listing
from filings_library.financials import sanitize_filed_date
from filings_library.models import ArtifactKind, CompanyTarget
from filings_library.remote_zip import fetch_remote_zip_entries
from filings_library.sec_statements import (
    _humanize_concept,
    _pick_dominant_monetary_unit,
    parse_calculation_linkbase,
    parse_label_linkbase,
    parse_presentation_linkbase,
)
from filings_library.url_safety import ESEF_ALLOWED_HOSTS, HostResolver

if TYPE_CHECKING:
    from filings_library.cas import ContentAddressedStore
    from filings_library.store import FilingsStore

_LINK_NS = "{http://www.xbrl.org/2003/linkbase}"
_XLINK_NS = "{http://www.w3.org/1999/xlink}"

# Compact friendly English labels for standard IFRS concepts (ESEF _lab-en.xml only labels ext:*).
IFRS_STANDARD_LABELS: dict[str, str] = {
    "ifrs-full:Revenue": "Revenue",
    "ifrs-full:RevenueFromContractsWithCustomers": "Revenue from contracts with customers",
    "ifrs-full:CostOfSales": "Cost of sales",
    "ifrs-full:GrossProfit": "Gross profit",
    "ifrs-full:RevenueFromInterest": "Interest income",
    "ifrs-full:InterestRevenueCalculatedUsingEffectiveInterestMethod": "Interest income (effective interest)",
    "ifrs-full:InterestIncome": "Interest income",
    "ifrs-full:InterestExpense": "Interest expense",
    "ifrs-full:InterestRevenueExpense": "Net interest income",
    "ifrs-full:NetInterestIncome": "Net interest income",
    "ifrs-full:FeeAndCommissionIncome": "Fee and commission income",
    "ifrs-full:FeeAndCommissionExpense": "Fee and commission expense",
    "ifrs-full:FeeAndCommissionIncomeExpense": "Net fee and commission income",
    "ifrs-full:NetFeeAndCommissionIncome": "Net fee and commission income",
    "ifrs-full:RevenueFromDividends": "Dividend income",
    "ifrs-full:DividendIncome": "Dividend income",
    "ifrs-full:GainsLossesOnFinancialAssetsAtFairValueThroughProfitOrLoss": "Net trading / FVTPL income",
    "ifrs-full:GainsArisingFromDerecognitionOfFinancialAssetsMeasuredAtAmortisedCost": "Gains on derecognition of financial assets at amortised cost",
    "ifrs-full:LossesArisingFromDerecognitionOfFinancialAssetsMeasuredAtAmortisedCost": "Losses on derecognition of financial assets at amortised cost",
    "ifrs-full:NetForeignExchangeGain": "Net foreign exchange gain",
    "ifrs-full:NetForeignExchangeLoss": "Net foreign exchange loss",
    "ifrs-full:OtherIncome": "Other income",
    "ifrs-full:OtherOperatingIncome": "Other operating income",
    "ifrs-full:OtherOperatingExpense": "Other operating expenses",
    "ifrs-full:OtherOperatingIncomeExpense": "Other operating income (expense)",
    "ifrs-full:OtherExpenseByNature": "Other expenses",
    "ifrs-full:OperatingIncome": "Operating income",
    "ifrs-full:OperatingExpense": "Operating expenses",
    "ifrs-full:AdministrativeExpense": "Administrative expenses",
    "ifrs-full:SellingGeneralAndAdministrativeExpense": "Selling, general and administrative expenses",
    "ifrs-full:ResearchAndDevelopmentExpense": "Research and development expenses",
    "ifrs-full:EmployeeBenefitsExpense": "Staff costs",
    "ifrs-full:DepreciationAndAmortisationExpense": "Depreciation and amortisation",
    "ifrs-full:ImpairmentLossImpairmentGainAndReversalOfImpairmentLossDeterminedInAccordanceWithIFRS9": "Impairment losses (IFRS 9)",
    "ifrs-full:ProfitLossFromOperatingActivities": "Operating profit",
    "ifrs-full:FinanceIncome": "Finance income",
    "ifrs-full:FinanceCosts": "Finance costs",
    "ifrs-full:ShareOfProfitLossOfAssociatesAndJointVenturesAccountedForUsingEquityMethod": "Share of profit of associates & JVs",
    "ifrs-full:ProfitLossBeforeTax": "Profit before tax",
    "ifrs-full:IncomeTaxExpenseContinuingOperations": "Income tax expense",
    "ifrs-full:ProfitLossFromContinuingOperations": "Profit from continuing operations",
    "ifrs-full:ProfitLossFromDiscontinuedOperations": "Profit from discontinued operations",
    "ifrs-full:ProfitLoss": "Net profit",
    "ifrs-full:ProfitLossAttributableToOwnersOfParent": "Net profit attributable to owners of parent",
    "ifrs-full:ProfitLossAttributableToNoncontrollingInterests": "Profit attributable to non-controlling interests",
    "ifrs-full:BasicEarningsLossPerShare": "Basic EPS",
    "ifrs-full:DilutedEarningsLossPerShare": "Diluted EPS",
    "ifrs-full:CashAndCashEquivalents": "Cash and cash equivalents",
    "ifrs-full:CashAndBalancesWithCentralBanks": "Cash and balances with central banks",
    "ifrs-full:LoansAndAdvancesToCustomers": "Loans and advances to customers",
    "ifrs-full:LoansAndAdvancesToBanks": "Loans and advances to banks",
    "ifrs-full:FinancialAssetsAtFairValueThroughProfitOrLoss": "Financial assets at FVTPL",
    "ifrs-full:FinancialAssetsAtFairValueThroughOtherComprehensiveIncome": "Financial assets at FVOCI",
    "ifrs-full:FinancialAssetsAtAmortisedCost": "Financial assets at amortised cost",
    "ifrs-full:DerivativeFinancialAssets": "Derivative financial assets",
    "ifrs-full:InvestmentProperty": "Investment property",
    "ifrs-full:InvestmentsInSubsidiariesJointVenturesAndAssociates": "Investments in associates & JVs",
    "ifrs-full:PropertyPlantAndEquipment": "Property, plant and equipment",
    "ifrs-full:IntangibleAssetsAndGoodwill": "Intangible assets and goodwill",
    "ifrs-full:Goodwill": "Goodwill",
    "ifrs-full:DeferredTaxAssets": "Deferred tax assets",
    "ifrs-full:CurrentTaxAssets": "Current tax assets",
    "ifrs-full:OtherAssets": "Other assets",
    "ifrs-full:CurrentAssets": "Total current assets",
    "ifrs-full:NoncurrentAssets": "Total non-current assets",
    "ifrs-full:Assets": "Total assets",
    "ifrs-full:DepositsFromCustomers": "Deposits from customers",
    "ifrs-full:DepositsFromBanks": "Deposits from banks",
    "ifrs-full:FinancialLiabilitiesAtFairValueThroughProfitOrLoss": "Financial liabilities at FVTPL",
    "ifrs-full:FinancialLiabilitiesAtAmortisedCost": "Financial liabilities at amortised cost",
    "ifrs-full:DerivativeFinancialLiabilities": "Derivative financial liabilities",
    "ifrs-full:DebtSecuritiesIssued": "Debt securities issued",
    "ifrs-full:SubordinatedLiabilities": "Subordinated liabilities",
    "ifrs-full:Provisions": "Provisions",
    "ifrs-full:DeferredTaxLiabilities": "Deferred tax liabilities",
    "ifrs-full:CurrentTaxLiabilities": "Current tax liabilities",
    "ifrs-full:OtherLiabilities": "Other liabilities",
    "ifrs-full:CurrentLiabilities": "Total current liabilities",
    "ifrs-full:NoncurrentLiabilities": "Total non-current liabilities",
    "ifrs-full:Liabilities": "Total liabilities",
    "ifrs-full:IssuedCapital": "Share capital",
    "ifrs-full:SharePremium": "Share premium",
    "ifrs-full:RetainedEarnings": "Retained earnings",
    "ifrs-full:OtherReserves": "Other reserves",
    "ifrs-full:TreasuryShares": "Treasury shares",
    "ifrs-full:EquityAttributableToOwnersOfParent": "Equity attributable to owners of parent",
    "ifrs-full:NoncontrollingInterests": "Non-controlling interests",
    "ifrs-full:Equity": "Total equity",
    "ifrs-full:EquityAndLiabilities": "Total liabilities and equity",
    "ifrs-full:CashFlowsFromUsedInOperatingActivities": "Net cash from operating activities",
    "ifrs-full:CashFlowsFromUsedInInvestingActivities": "Net cash from investing activities",
    "ifrs-full:CashFlowsFromUsedInFinancingActivities": "Net cash from financing activities",
    "ifrs-full:IncreaseDecreaseInCashAndCashEquivalents": "Net change in cash and cash equivalents",
    "ifrs-full:DividendsPaid": "Dividends paid",
    "ifrs-full:IncomeTaxesPaidRefundClassifiedAsOperatingActivities": "Income taxes paid (refunded)",
    "ifrs-full:InterestReceivedClassifiedAsOperatingActivities": "Interest received",
    "ifrs-full:InterestPaidClassifiedAsOperatingActivities": "Interest paid",
    "ifrs-full:DividendsReceivedClassifiedAsOperatingActivities": "Dividends received",
}

ESEF_TREE_EXTRACTOR_VERSION = "2.1.1"

_ESEF_TITLES: dict[str, str] = {
    "pnl": "Consolidated Income Statement",
    "bs": "Consolidated Balance Sheet",
    "cf": "Consolidated Statement of Cash Flows",
}

_EQUITY_CHANGES_ROLE_TOKENS = (
    "changesinequity",
    "changes_in_equity",
    "changes-in-equity",
    "statementofchangesinequity",
    "eigenkapitalveraender",
    "eigenkapitalverander",
    "variationsdescapitaux",
    "variazionidelpatrimonio",
)

_EQUITY_CHANGES_CONCEPTS = frozenset(
    {
        "ifrs-full:StatementOfChangesInEquityAbstract",
        "ifrs-full:ComponentsOfEquityAxis",
        "ifrs-full:StatementOfChangesInEquityTable",
        "ifrs-full:IssueOfEquity",
        "ifrs-full:IncreaseDecreaseThroughTransfersAndOtherChangesEquity",
    }
)

_EXCLUDED_ROLE_CODES = (
    "000000",
    "410000",
    "420000",
    "610000",
    "710000",
    "800",
    "810",
    "820",
    "830",
    "860",
    "870",
    "880",
    "900",
    "910",
)


def discover_esef_primary_statement_roles(pre_xml: bytes) -> dict[str, dict[str, Any]]:
    """Discover primary `pnl`, `bs`, `cf` role URIs from an ESEF `*_pre.xml` linkbase."""
    try:
        root = ET.fromstring(pre_xml)
    except ET.ParseError:
        return {}

    concepts_by_role: dict[str, set[str]] = defaultdict(set)
    for link in root.findall(f".//{_LINK_NS}presentationLink"):
        role = (link.attrib.get(f"{_XLINK_NS}role") or "").strip()
        if not role:
            continue
        for loc in link.findall(f"{_LINK_NS}loc"):
            href = loc.attrib.get(f"{_XLINK_NS}href", "")
            if "#" in href:
                frag = href.rsplit("#", 1)[-1]
                concept = frag.replace("_", ":", 1) if "_" in frag else frag
                concepts_by_role[role].add(concept)

    roles_out: dict[str, dict[str, Any]] = {}

    # Pass 1: standard IFRS numeric role codes (language-independent)
    for role, concepts in concepts_by_role.items():
        lower = role.lower()
        if any(code in lower for code in _EXCLUDED_ROLE_CODES):
            continue
        if ("200000" in lower or "210000" in lower or "220000" in lower) and "bs" not in roles_out:
            roles_out["bs"] = {"role": role, "title": _ESEF_TITLES["bs"]}
        elif ("310000" in lower or "320000" in lower) and "pnl" not in roles_out:
            roles_out["pnl"] = {"role": role, "title": _ESEF_TITLES["pnl"]}
        elif ("510000" in lower or "520000" in lower) and "cf" not in roles_out:
            roles_out["cf"] = {"role": role, "title": _ESEF_TITLES["cf"]}

    # Pass 2: anchor-concept fallback for issuers with custom role URIs
    pnl_candidates: list[tuple[int, int, str]] = []
    assets_only_candidates: list[tuple[int, str]] = []
    liab_eq_only_candidates: list[tuple[int, str]] = []

    for role, concepts in sorted(concepts_by_role.items(), key=lambda kv: len(kv[1]), reverse=True):
        lower = role.lower()
        if any(code in lower for code in _EXCLUDED_ROLE_CODES) or "anchoring" in lower:
            continue
        is_equity_changes = any(tok in lower for tok in _EQUITY_CHANGES_ROLE_TOKENS) or bool(
            concepts & _EQUITY_CHANGES_CONCEPTS
        )
        has_assets = "ifrs-full:Assets" in concepts or (
            "ifrs-full:AssetsAbstract" in concepts and len(concepts) >= 5
        )
        has_eq_liab = (
            "ifrs-full:Equity" in concepts
            or "ifrs-full:Liabilities" in concepts
            or "ifrs-full:EquityAndLiabilities" in concepts
        )
        if "bs" not in roles_out and has_assets and has_eq_liab and not is_equity_changes:
            roles_out["bs"] = {"role": role, "title": _ESEF_TITLES["bs"]}
        elif "cf" not in roles_out and (
            "ifrs-full:CashFlowsFromUsedInOperatingActivities" in concepts
            or "ifrs-full:CashFlowsFromUsedInInvestingActivities" in concepts
        ):
            roles_out["cf"] = {"role": role, "title": _ESEF_TITLES["cf"]}
        elif not is_equity_changes:
            if "bs" not in roles_out:
                if has_assets and not has_eq_liab:
                    assets_only_candidates.append((len(concepts), role))
                elif "ifrs-full:EquityAndLiabilities" in concepts and not has_assets:
                    liab_eq_only_candidates.append((len(concepts), role))
            if "pnl" not in roles_out:
                score = 0
                if "ifrs-full:ProfitLossBeforeTax" in concepts:
                    score += 4
                if "ifrs-full:IncomeTaxExpenseContinuingOperations" in concepts:
                    score += 3
                if (
                    "ifrs-full:Revenue" in concepts
                    or "ifrs-full:RevenueFromInterest" in concepts
                    or "ifrs-full:InterestRevenueExpense" in concepts
                    or "ifrs-full:InterestRevenueCalculatedUsingEffectiveInterestMethod" in concepts
                    or "ifrs-full:NetInterestIncome" in concepts
                ):
                    score += 3
                if "ifrs-full:IncomeStatementAbstract" in concepts:
                    score += 2
                if "ifrs-full:ProfitLoss" in concepts:
                    score += 2
                is_profit_or_loss_uri = (
                    "profitorloss" in lower
                    or "profit_or_loss" in lower
                    or "incomestatement" in lower
                )
                if (
                    "comprehensive" in lower or "gesamtergebnis" in lower or "oci" in lower
                ) and not is_profit_or_loss_uri:
                    score -= 5
                if score >= 2:
                    pnl_candidates.append((score, len(concepts), role))

    if "pnl" not in roles_out and pnl_candidates:
        pnl_candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        roles_out["pnl"] = {"role": pnl_candidates[0][2], "title": _ESEF_TITLES["pnl"]}

    if "bs" not in roles_out and assets_only_candidates and liab_eq_only_candidates:
        assets_only_candidates.sort(reverse=True)
        liab_eq_only_candidates.sort(reverse=True)
        roles_out["bs"] = {
            "role": assets_only_candidates[0][1],
            "extra_roles": [liab_eq_only_candidates[0][1]],
            "title": _ESEF_TITLES["bs"],
        }

    return roles_out


_HOMOGLYPH_TO_LATIN = str.maketrans(
    {
        # Greek uppercase & lowercase Latin lookalikes
        "\u0391": "A",
        "\u0392": "B",
        "\u0395": "E",
        "\u0396": "Z",
        "\u0397": "H",
        "\u0399": "I",
        "\u039a": "K",
        "\u039c": "M",
        "\u039d": "N",
        "\u039f": "O",
        "\u03a1": "P",
        "\u03a4": "T",
        "\u03a5": "Y",
        "\u03a7": "X",
        "\u03bf": "o",
        # Cyrillic Latin lookalikes
        "\u0410": "A",
        "\u0412": "B",
        "\u0415": "E",
        "\u041a": "K",
        "\u041c": "M",
        "\u041d": "H",
        "\u041e": "O",
        "\u0420": "P",
        "\u0421": "C",
        "\u0422": "T",
        "\u0425": "X",
        "\u0430": "a",
        "\u0435": "e",
        "\u043e": "o",
        "\u0440": "p",
        "\u0441": "c",
        "\u0445": "x",
    }
)

_GLUED_FINANCE_WORDS = frozenset(
    {
        "after",
        "amortised",
        "amortized",
        "and",
        "assets",
        "at",
        "attributable",
        "before",
        "between",
        "by",
        "calculated",
        "cost",
        "costs",
        "effective",
        "equity",
        "expens",
        "expense",
        "expenses",
        "fair",
        "financial",
        "for",
        "from",
        "gain",
        "gains",
        "in",
        "income",
        "interest",
        "into",
        "liabilities",
        "loss",
        "losses",
        "measured",
        "method",
        "net",
        "of",
        "on",
        "operating",
        "or",
        "other",
        "over",
        "owners",
        "parent",
        "profit",
        "recognised",
        "recognized",
        "revenue",
        "tax",
        "the",
        "through",
        "to",
        "under",
        "using",
        "value",
        "with",
        "without",
    }
)
_GLUED_TYPO_FIXES: dict[str, str] = {"expens": "expense"}


def _split_glued_lowercase_token(token: str) -> str:
    """Split occasional un-CamelCased lowercase runs in issuer extension QNames.

    Only splits when the entire token (>=16 alpha chars) partitions cleanly into
    3+ known financial words, so ordinary long words (e.g. Administrative) are untouched.
    """
    if len(token) < 16 or not token.isalpha():
        return token
    low = token.lower()
    if low != token and not (token[0].isupper() and token[1:].islower()):
        return token
    n = len(low)
    dp: list[list[str] | None] = [None] * (n + 1)
    dp[0] = []
    for i in range(n):
        cur = dp[i]
        if cur is None:
            continue
        for j in range(i + 2, n + 1):
            w = low[i:j]
            if w in _GLUED_FINANCE_WORDS:
                cand = [*cur, _GLUED_TYPO_FIXES.get(w, w)]
                prev = dp[j]
                if prev is None or len(cand) < len(prev):
                    dp[j] = cand
    parts = dp[n]
    if not parts or len(parts) < 3:
        return token
    if token[0].isupper():
        parts[0] = parts[0][:1].upper() + parts[0][1:]
    return " ".join(parts)


def _esef_humanize_concept(concept: str) -> str:
    raw = _humanize_concept(concept.translate(_HOMOGLYPH_TO_LATIN))
    words = [_split_glued_lowercase_token(w) for w in raw.split()]
    text = " ".join(words).strip()
    if not text:
        return concept
    # Sentence-case normal words while preserving acronyms (IFRS, EPS, AT1, FVOCI, etc.)
    tokens = text.split()
    out: list[str] = []
    for idx, tok in enumerate(tokens):
        if idx == 0:
            out.append(
                tok if (tok.isupper() and len(tok) > 1) else tok[:1].upper() + tok[1:].lower()
            )
        elif tok.isupper() or any(ch.isdigit() for ch in tok):
            out.append(tok)
        else:
            out.append(tok.lower())
    return " ".join(out)


def _esef_display_label(
    concept: str,
    preferred_label: str,
    labels_map: Mapping[str, Mapping[str, str]],
) -> str:
    c_labels = labels_map.get(concept) or {}
    for key in (preferred_label, "terseLabel", "label"):
        if key and c_labels.get(key):
            return str(c_labels[key])
    if c_labels:
        return str(next(iter(c_labels.values())))
    if concept in IFRS_STANDARD_LABELS:
        return IFRS_STANDARD_LABELS[concept]
    return _esef_humanize_concept(concept)


def _index_oim_compact_facts(
    compact_facts: Sequence[Mapping[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    by_concept: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in compact_facts:
        concept = str(item.get("concept") or "").strip()
        if not concept:
            continue
        raw_val = item.get("value")
        if not isinstance(raw_val, (int, float)) or not math.isfinite(raw_val):
            continue
        start_iso, end_iso, dur = parse_oim_period(str(item.get("period") or ""))
        if not end_iso or not dur:
            continue
        unit = strip_oim_unit(str(item.get("unit") or ""))
        raw_dec = item.get("decimals")
        decimals = int(raw_dec) if isinstance(raw_dec, (int, float)) else None
        by_concept[concept].append(
            {
                "start": start_iso or "",
                "end": end_iso,
                "duration": dur,
                "val": float(raw_val),
                "unit": unit,
                "decimals": decimals,
            }
        )

    deduped: dict[str, list[dict[str, Any]]] = {}
    for concept, items in by_concept.items():
        by_slot: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for f in items:
            slot = (f["start"], f["end"], f["duration"], f["unit"])
            prev = by_slot.get(slot)
            cur_d = f["decimals"] if f["decimals"] is not None else -999
            prev_d = (
                prev["decimals"] if (prev is not None and prev["decimals"] is not None) else -999
            )
            if prev is None or cur_d > prev_d:
                by_slot[slot] = f
        deduped[concept] = sorted(
            by_slot.values(), key=lambda x: (x["end"], x["duration"]), reverse=True
        )
    return deduped


def build_esef_statement_tree(
    *,
    fxo_id: str,
    document_id: str,
    filing_date: str,
    period_end: str,
    pre_xml: bytes,
    cal_xml: bytes,
    lab_xml: bytes,
    compact_facts: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Assemble Contract A `statement_tree.json` from ESEF linkbases + OIM compact facts."""
    roles_by_kind = discover_esef_primary_statement_roles(pre_xml)
    if not roles_by_kind:
        return {
            "schema": 1,
            "source_method": "esef_xbrl",
            "extractor_version": ESEF_TREE_EXTRACTOR_VERSION,
            "accession": fxo_id,
            "document_id": document_id,
            "form_type": "ESEF",
            "filing_date": filing_date,
            "period_end": period_end,
            "statements": {},
        }

    role_uris: set[str] = set()
    for role_info in roles_by_kind.values():
        role_uris.add(str(role_info["role"]))
        for extra in role_info.get("extra_roles") or ():
            role_uris.add(str(extra))
    pre_by_role = parse_presentation_linkbase(pre_xml, role_uris)
    cal_by_role = parse_calculation_linkbase(cal_xml, role_uris)
    labels_map = parse_label_linkbase(lab_xml, lang="en") if lab_xml else {}
    facts_by_concept = _index_oim_compact_facts(compact_facts)

    # Also build local-name fallback map for extension concepts whose prefix differs
    facts_by_local: dict[str, list[dict[str, Any]]] = {}
    for c, vals in facts_by_concept.items():
        local = c.split(":", 1)[-1]
        if local not in facts_by_local:
            facts_by_local[local] = vals

    statements_out: dict[str, dict[str, Any]] = {}
    for kind in ("pnl", "bs", "cf"):
        info = roles_by_kind.get(kind)
        if not info:
            continue
        role = str(info["role"])
        kind_roles = [role, *(str(r) for r in (info.get("extra_roles") or ()))]
        pre_rows: list[dict[str, Any]] = []
        calcs: list[dict[str, Any]] = []
        for kr in kind_roles:
            pre_rows.extend(pre_by_role.get(kr) or [])
            calcs.extend(cal_by_role.get(kr) or [])
        calc_parents = {str(c["parent"]) for c in calcs}

        assembled_rows: list[dict[str, Any]] = []
        seen_concepts: set[str] = set()
        for pr in pre_rows:
            concept = str(pr["concept"])
            if concept in seen_concepts:
                continue
            seen_concepts.add(concept)
            pref = str(pr.get("preferred_label") or "label")
            vals = facts_by_concept.get(concept) or facts_by_local.get(
                concept.split(":", 1)[-1], []
            )
            is_abstract = (not vals) and (
                concept.endswith("Abstract") or bool(pr.get("has_children"))
            )
            is_total = (not is_abstract) and ("total" in pref.lower() or concept in calc_parents)
            label = _esef_display_label(concept, pref, labels_map)
            assembled_rows.append(
                {
                    "concept": concept,
                    "label": label,
                    "depth": int(pr.get("depth") or 0),
                    "is_abstract": is_abstract,
                    "is_total": is_total,
                    "preferred_label": pref,
                    "parent_concept": str(pr.get("parent_concept") or ""),
                    "values": vals,
                }
            )

        filtered_rows = [r for r in assembled_rows if r["is_abstract"] or r["values"]]
        if not filtered_rows:
            continue

        statements_out[kind] = {
            "role": role,
            "title": info["title"],
            "unit": _pick_dominant_monetary_unit(filtered_rows),
            "rows": filtered_rows,
            "calculations": calcs,
        }

    return {
        "schema": 1,
        "source_method": "esef_xbrl",
        "extractor_version": ESEF_TREE_EXTRACTOR_VERSION,
        "accession": fxo_id,
        "document_id": document_id,
        "form_type": "ESEF",
        "filing_date": filing_date,
        "period_end": period_end,
        "statements": statements_out,
    }


def _is_en_label_filename(fname: str) -> bool:
    """True for English (`*_lab-en.xml`, `*_lab_en.xml`) or language-neutral (`*_lab.xml`) label files."""
    low = fname.lower()
    return low.endswith(("_lab-en.xml", "_lab_en.xml", "-lab-en.xml", "_lab.xml", "-lab.xml"))


def _pick_esef_linkbases(entries: Mapping[str, bytes]) -> tuple[bytes, bytes, bytes]:
    pre_xml = b""
    cal_xml = b""
    lab_en = b""
    lab_neutral = b""
    for fname, data in entries.items():
        lower = fname.lower()
        if lower.endswith("_pre.xml") and not pre_xml:
            pre_xml = data
        elif lower.endswith("_cal.xml") and not cal_xml:
            cal_xml = data
        elif lower.endswith(("_lab-en.xml", "_lab_en.xml", "-lab-en.xml")) and not lab_en:
            lab_en = data
        elif lower.endswith(("_lab.xml", "-lab.xml")) and not lab_neutral:
            lab_neutral = data
    return pre_xml, cal_xml, lab_en or lab_neutral


class EsefPackageUnavailableError(RuntimeError):
    """The index listed a report package and did not deliver it."""


async def sync_esef_statement_trees_for_company(
    company: CompanyTarget,
    store: FilingsStore,
    cas: ContentAddressedStore,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: HostResolver | None = None,
    max_filings: int = 6,
    min_interval_seconds: float = DEFAULT_MIN_INTERVAL_SECONDS,
    timeout: float = 45.0,
    force: bool = False,
) -> int:
    """Fetch ESEF linkbases via HTTP Range and store Contract A statement trees for one LEI issuer."""
    lei = (company.lei or "").strip()
    if not lei:
        return 0

    all_cached = store.conn.execute(
        """
        SELECT fxo_id, period_end, facts_sha256, fetched_at
        FROM esef_json_cache
        WHERE source_key = ?
        ORDER BY period_end DESC, fetched_at DESC
        """,
        (company.source_key,),
    ).fetchall()
    if not all_cached:
        return 0
    # Deduplicate by period_end so dual-package filers (e.g. PT-0 + PT-1) do not
    # exhaust `max_filings` and leave older fiscal years on stale extractor versions.
    cached_rows = []
    seen_cache_periods: set[str] = set()
    limit_periods = max(1, int(max_filings))
    for r in all_cached:
        pe = str(r["period_end"] or "").strip()[:10]
        if pe and pe in seen_cache_periods:
            continue
        if pe:
            seen_cache_periods.add(pe)
        cached_rows.append(r)
        if len(cached_rows) >= limit_periods:
            break

    def _prune_stale_sibling_esef_trees(keep_doc_id: str, pe: str) -> None:
        if not pe:
            return
        with store.transaction():
            store.conn.execute(
                """
                DELETE FROM filing_statement_trees
                WHERE source_key = ?
                  AND form_type = 'ESEF'
                  AND period_end = ?
                  AND document_id != ?
                """,
                (company.source_key, pe, keep_doc_id),
            )

    # Map each cached ESEF filing to its matching annual_report document_id (skip if tree already exists)
    pending: list[tuple[str, str, str, str, str]] = []
    for r in cached_rows:
        fxo_id = str(r["fxo_id"])
        period_end = str(r["period_end"] or "").strip()[:10]
        facts_sha = str(r["facts_sha256"] or "")
        if not cas.has(facts_sha):
            continue
        doc_row = store.conn.execute(
            """
            SELECT document_id, filing_date
            FROM documents
            WHERE source_key = ?
              AND (external_id = ? OR (form_family = 'annual_report' AND period_end = ?))
            ORDER BY CASE WHEN external_id = ? THEN 0 ELSE 1 END,
                     CASE WHEN filing_date = 'undated' THEN '' ELSE filing_date END DESC
            LIMIT 1
            """,
            (company.source_key, fxo_id, period_end, fxo_id),
        ).fetchone()
        if doc_row is None:
            continue
        doc_id = str(doc_row["document_id"])
        existing = store.get_filing_statement_tree(doc_id)
        if existing is not None and not force:
            ex_sha = str(existing.get("tree_sha256") or "")
            if ex_sha and cas.has(ex_sha):
                try:
                    ex_tree = json.loads(cas.get_bytes(ex_sha).decode("utf-8"))
                    if (
                        ex_tree.get("source_method") == "esef_xbrl"
                        and ex_tree.get("extractor_version") == ESEF_TREE_EXTRACTOR_VERSION
                    ):
                        _prune_stale_sibling_esef_trees(doc_id, period_end)
                        continue
                except Exception:
                    pass
        filed = sanitize_filed_date(str(doc_row["filing_date"] or ""))
        pending.append((fxo_id, period_end, facts_sha, doc_id, filed))

    if not pending:
        return 0

    last_req_ts = 0.0

    async def _throttle() -> None:
        nonlocal last_req_ts
        now = time.monotonic()
        wait = min_interval_seconds - (now - last_req_ts)
        if wait > 0:
            await asyncio.sleep(wait)
        last_req_ts = time.monotonic()

    written = 0
    missing: list[str] = []
    async with httpx.AsyncClient(transport=transport, timeout=timeout) as client:
        await _throttle()
        items = await fetch_esef_listing(client, lei, store)

        pkg_by_fxo: dict[str, str] = {}
        pkg_by_period: dict[str, str] = {}
        pkgs_by_period: dict[str, list[tuple[int, str]]] = defaultdict(list)
        for item in items:
            if not isinstance(item, dict):
                continue
            attrs = item.get("attributes") or {}
            pkg = str(attrs.get("package_url") or "").strip()
            if not pkg:
                continue
            full_pkg = (
                pkg
                if pkg.startswith(("http://", "https://"))
                else f"{ESEF_API_BASE}{pkg if pkg.startswith('/') else '/' + pkg}"
            )
            fxo = str(attrs.get("fxo_id") or item.get("id") or "").strip()
            pe = str(attrs.get("period_end") or "").strip()[:10]
            report_url = str(attrs.get("report_url") or "").strip()
            is_en = 1 if _detect_esef_language(report_url, attrs) == "en" else 0
            if fxo:
                pkg_by_fxo[fxo] = full_pkg
            if pe:
                if pe not in pkg_by_period or is_en:
                    pkg_by_period[pe] = full_pkg
                if all(existing_url != full_pkg for _, existing_url in pkgs_by_period[pe]):
                    pkgs_by_period[pe].append((is_en, full_pkg))

        def _is_linkbase(fname: str) -> bool:
            low = fname.lower()
            return low.endswith(("_pre.xml", "_cal.xml")) or _is_en_label_filename(low)

        for fxo_id, period_end, facts_sha, doc_id, filed in pending:
            pkg_url = pkg_by_fxo.get(fxo_id) or pkg_by_period.get(period_end)
            if not pkg_url:
                continue
            entries = None
            for _attempt in range(2):  # the index drops single requests
                try:
                    await _throttle()
                    entries = await fetch_remote_zip_entries(
                        client,
                        pkg_url,
                        _is_linkbase,
                        allowed_hosts=ESEF_ALLOWED_HOSTS,
                        resolver=resolver,
                    )
                    break
                except Exception:
                    continue
            if entries is None:
                missing.append(period_end)
                continue

            pre_xml, cal_xml, lab_xml = _pick_esef_linkbases(entries)
            if not pre_xml:
                continue

            # If primary package lacks an English label linkbase (e.g. dual-language filers
            # publishing separate PT/EN or IT/EN packages), probe sibling packages for _lab-en.xml.
            if not lab_xml and period_end in pkgs_by_period:
                sibling_urls = [
                    u
                    for _, u in sorted(pkgs_by_period[period_end], key=lambda p: p[0], reverse=True)
                    if u != pkg_url
                ]
                for sib_url in sibling_urls:
                    try:
                        await _throttle()
                        sib_entries = await fetch_remote_zip_entries(
                            client,
                            sib_url,
                            _is_en_label_filename,
                            allowed_hosts=ESEF_ALLOWED_HOSTS,
                            resolver=resolver,
                        )
                    except Exception:
                        continue
                    _, _, sib_lab = _pick_esef_linkbases(sib_entries)
                    if sib_lab:
                        lab_xml = sib_lab
                        break

            compact_facts = json.loads(cas.get_bytes(facts_sha).decode("utf-8"))
            tree = build_esef_statement_tree(
                fxo_id=fxo_id,
                document_id=doc_id,
                filing_date=filed,
                period_end=period_end,
                pre_xml=pre_xml,
                cal_xml=cal_xml,
                lab_xml=lab_xml,
                compact_facts=compact_facts,
            )
            stmt_kinds = sorted((tree.get("statements") or {}).keys())
            if not stmt_kinds:
                continue

            tree_bytes = json.dumps(tree, separators=(",", ":")).encode("utf-8")
            tree_sha = cas.put_bytes(tree_bytes)
            store.put_artifact(
                source_sha256=tree_sha,
                kind=ArtifactKind.STATEMENT_TREE,
                converter_id="esef-linkbase-statements",
                converter_version=ESEF_TREE_EXTRACTOR_VERSION,
                artifact_sha256=tree_sha,
                byte_size=len(tree_bytes),
            )
            store.upsert_filing_statement_tree(
                document_id=doc_id,
                source_key=company.source_key,
                accession=fxo_id,
                form_type="ESEF",
                filing_date=filed,
                period_end=period_end,
                tree_sha256=tree_sha,
                statement_kinds=stmt_kinds,
            )
            _prune_stale_sibling_esef_trees(doc_id, period_end)
            written += 1

    if missing:
        # What did arrive is stored; the rest is asked for again by the next pass.
        raise EsefPackageUnavailableError(f"no statements yet for {', '.join(missing)}")
    return written


__all__ = [
    "IFRS_STANDARD_LABELS",
    "build_esef_statement_tree",
    "discover_esef_primary_statement_roles",
    "sync_esef_statement_trees_for_company",
]
