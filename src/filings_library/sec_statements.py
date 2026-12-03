"""SEC EDGAR As-Reported primary financial statement extractor (FilingSummary + XBRL linkbases).

Parses `FilingSummary.xml`, `*_pre.xml` (Presentation), `*_cal.xml` (Calculation), `*_lab.xml`
(Labels), and streams `*_htm.xml` (XBRL Instance) via `ElementTree.iterparse` to capture every
issuer-reported line item (including custom extension concepts such as `amzn:FulfillmentExpense`)
and exact parent-child calculation weights while discarding raw multi-megabyte XML payloads.
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import re
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

import httpx

from filings_library.models import ArtifactKind, CompanyTarget
from filings_library.url_safety import SEC_ALLOWED_HOSTS, HostResolver, validate_public_https_url
from filings_library.xbrl import _classify_flow_duration

if TYPE_CHECKING:
    from filings_library.cas import ContentAddressedStore
    from filings_library.store import FilingsStore

SEC_ARCHIVES_BASE = "https://www.sec.gov/Archives/edgar/data"
DEFAULT_SEC_MIN_INTERVAL_SECONDS = 0.15
SEC_STATEMENT_FORMS = frozenset({"10-K", "10-K/A", "10-Q", "10-Q/A", "20-F", "20-F/A", "40-F"})

_XLINK_NS = "{http://www.w3.org/1999/xlink}"
_LINK_NS = "{http://www.xbrl.org/2003/linkbase}"
_XBRLI_NS = "http://www.xbrl.org/2003/instance"
_XSI_NIL_ATTR = "{http://www.w3.org/2001/XMLSchema-instance}nil"

_EXCLUDE_STATEMENT_KEYWORDS = (
    "parenthetical",
    "comprehensive",
    "stockholders' equity",
    "shareholders' equity",
    "stockholders equity",
    "shareholders equity",
    "changes in equity",
    "changes in shareholders",
    "changes in stockholders",
    "parent company",
    "stand-alone",
    "standalone",
    "deficit",
    "supplemental",
)

_PNL_KEYWORDS = (
    "statements of operations",
    "statement of operations",
    "statements of income",
    "statement of income",
    "statements of (loss) income",
    "statement of (loss) income",
    "statements of income (loss)",
    "statement of income (loss)",
    "income statement",
    "statements of earnings",
    "statement of earnings",
    "profit and loss",
    "profit or loss",
    "results of operations",
)
_BS_KEYWORDS = (
    "balance sheet",
    "financial position",
    "financial condition",
    "assets and liabilities",
)
_CF_KEYWORDS = (
    "cash flow",
    "cash flows",
)

StatementKind = Literal["pnl", "bs", "cf"]


def _humanize_concept(concept: str) -> str:
    local = concept.split(":", 1)[-1]
    if local.endswith("Abstract"):
        local = local[: -len("Abstract")]
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", local)
    spaced = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", spaced)
    return spaced.strip() or concept


def _href_to_concept(href: str) -> str:
    if "#" not in href:
        return ""
    frag = href.rsplit("#", 1)[-1].strip()
    if not frag:
        return ""
    if "_" in frag:
        prefix, local = frag.split("_", 1)
        return f"{prefix}:{local}"
    return frag


def _normalize_unit_measure(raw: str) -> str:
    cleaned = (raw or "").strip()
    if ":" in cleaned:
        return cleaned.split(":", 1)[-1]
    return cleaned


def _classify_statement_short_name(short_name: str) -> StatementKind | None:
    lower = re.sub(r"\s+", " ", (short_name or "").strip().lower())
    if not lower:
        return None
    for bad in _EXCLUDE_STATEMENT_KEYWORDS:
        if bad in lower:
            # Allow combined P&L + OCI ("Statements of Profit or Loss and Other Comprehensive Income")
            if bad == "comprehensive" and any(kw in lower for kw in _PNL_KEYWORDS):
                continue
            return None
    if any(kw in lower for kw in _CF_KEYWORDS):
        return "cf"
    if any(kw in lower for kw in _BS_KEYWORDS):
        return "bs"
    if any(kw in lower for kw in _PNL_KEYWORDS):
        return "pnl"
    return None


def discover_primary_statement_roles(filing_summary_xml: bytes) -> dict[str, dict[str, str]]:
    """Return `{'pnl': {'role': ..., 'title': ...}, 'bs': ..., 'cf': ...}` from `FilingSummary.xml`."""
    try:
        root = ET.fromstring(filing_summary_xml)
    except ET.ParseError:
        return {}

    found: dict[str, tuple[int, dict[str, str]]] = {}
    for idx, rep in enumerate(root.findall(".//Report")):
        menu_cat = (rep.findtext("MenuCategory") or "").strip()
        if menu_cat not in ("Statements", "Uncategorized"):
            continue
        short_name = (rep.findtext("ShortName") or "").strip()
        role = (rep.findtext("Role") or "").strip()
        if not short_name or not role:
            continue
        kind = _classify_statement_short_name(short_name)
        if kind is None:
            continue
        # Prefer explicit MenuCategory="Statements" over "Uncategorized", then "consolidated",
        # pure P&L over combined P&L+OCI, then earliest report position.
        low = short_name.lower()
        cat_prio = 0 if menu_cat == "Statements" else 10
        priority = (
            cat_prio + (0 if "consolidated" in low else 2) + (1 if "comprehensive" in low else 0)
        )
        rank = priority * 10_000 + idx
        prev = found.get(kind)
        if prev is None or rank < prev[0]:
            found[kind] = (rank, {"role": role, "title": short_name})

    return {k: v[1] for k, v in found.items()}


_XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"


def _matches_xml_lang(raw_lang: str, target_lang: str) -> bool:
    """Return True if an XBRL `xml:lang` attribute matches `target_lang` (or is omitted)."""
    cleaned = raw_lang.strip().lower()
    if not cleaned:
        return True
    target = target_lang.strip().lower()
    return cleaned == target or cleaned.startswith((f"{target}-", f"{target}_"))


def parse_label_linkbase(
    lab_xml: bytes, *, lang: str | None = None
) -> dict[str, dict[str, str]]:
    """Parse XBRL `*_lab.xml` into `{concept: {role_suffix: label_text}}`.

    When `lang` is set (e.g. `"en"`), `<link:label>` elements declaring a different
    `xml:lang` (such as `"de"`, `"it"`, `"fr"`) are skipped.
    """
    try:
        root = ET.fromstring(lab_xml)
    except ET.ParseError:
        return {}

    labels: dict[str, dict[str, str]] = {}
    for link in root.findall(f".//{_LINK_NS}labelLink"):
        loc_to_concept: dict[str, str] = {}
        for loc in link.findall(f"{_LINK_NS}loc"):
            concept = _href_to_concept(loc.attrib.get(f"{_XLINK_NS}href", ""))
            lbl_id = loc.attrib.get(f"{_XLINK_NS}label", "")
            if concept and lbl_id:
                loc_to_concept[lbl_id] = concept

        res_by_id: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for lbl in link.findall(f"{_LINK_NS}label"):
            if lang is not None:
                xml_lang = lbl.attrib.get(_XML_LANG, "")
                if not _matches_xml_lang(xml_lang, lang):
                    continue
            lbl_id = lbl.attrib.get(f"{_XLINK_NS}label", "")
            role = (lbl.attrib.get(f"{_XLINK_NS}role", "") or "").rsplit("/", 1)[-1] or "label"
            text = re.sub(r"\s+", " ", (lbl.text or "").strip())
            if lbl_id and text:
                res_by_id[lbl_id].append((role, text))

        for arc in link.findall(f"{_LINK_NS}labelArc"):
            concept = loc_to_concept.get(arc.attrib.get(f"{_XLINK_NS}from", ""), "")
            to_id = arc.attrib.get(f"{_XLINK_NS}to", "")
            if not concept or to_id not in res_by_id:
                continue
            dest = labels.setdefault(concept, {})
            for role, text in res_by_id[to_id]:
                dest.setdefault(role, text)

    return labels


def parse_presentation_linkbase(
    pre_xml: bytes, role_uris: set[str]
) -> dict[str, list[dict[str, Any]]]:
    """Parse XBRL `*_pre.xml` for `role_uris` into DFS-ordered statement row descriptors."""
    if not role_uris:
        return {}
    try:
        root = ET.fromstring(pre_xml)
    except ET.ParseError:
        return {}

    # Merge arcs across ALL presentationLink blocks sharing the same role URI (required for ESEF).
    arcs_by_role: dict[str, dict[str, list[tuple[float, int, str, str]]]] = {}
    parents_by_role: dict[str, set[str]] = defaultdict(set)
    children_by_role: dict[str, set[str]] = defaultdict(set)
    seq_counter = 0

    for link in root.findall(f".//{_LINK_NS}presentationLink"):
        role = link.attrib.get(f"{_XLINK_NS}role", "").strip()
        if role not in role_uris:
            continue

        locs: dict[str, str] = {}
        for loc in link.findall(f"{_LINK_NS}loc"):
            lbl_id = loc.attrib.get(f"{_XLINK_NS}label", "")
            concept = _href_to_concept(loc.attrib.get(f"{_XLINK_NS}href", ""))
            if lbl_id and concept:
                locs[lbl_id] = concept

        role_children = arcs_by_role.setdefault(role, defaultdict(list))
        for arc in link.findall(f"{_LINK_NS}presentationArc"):
            seq_counter += 1
            if arc.attrib.get("use", "").lower() == "prohibited":
                continue
            parent = locs.get(arc.attrib.get(f"{_XLINK_NS}from", ""), "")
            child = locs.get(arc.attrib.get(f"{_XLINK_NS}to", ""), "")
            if not parent or not child:
                continue
            try:
                order = float(arc.attrib.get("order", str(seq_counter)))
            except ValueError:
                order = float(seq_counter)
            pref_uri = arc.attrib.get("preferredLabel", "")
            pref_role = pref_uri.rsplit("/", 1)[-1] if pref_uri else "label"
            role_children[parent].append((order, seq_counter, child, pref_role))
            parents_by_role[role].add(parent)
            children_by_role[role].add(child)

    result: dict[str, list[dict[str, Any]]] = {}
    for role, children_by_parent in arcs_by_role.items():
        all_parents = parents_by_role[role]
        all_children = children_by_role[role]
        roots = sorted(all_parents - all_children)
        if not roots and all_parents:
            roots = [next(iter(sorted(all_parents)))]

        ordered_rows: list[dict[str, Any]] = []
        visited_path: set[str] = set()

        def _dfs(
            node: str, depth: int, parent_concept: str, pref_role: str, *, is_root: bool = False
        ) -> None:
            if node in visited_path:
                return
            visited_path.add(node)
            kids = sorted(children_by_parent.get(node, []), key=lambda x: (x[0], x[1]))
            # Skip only the synthetic top-level StatementAbstract wrapper at root
            emit = not (is_root and node.endswith("Abstract") and kids)
            child_depth = depth if not emit else depth + 1
            if emit:
                ordered_rows.append(
                    {
                        "concept": node,
                        "depth": depth,
                        "preferred_label": pref_role,
                        "parent_concept": parent_concept,
                        "has_children": bool(kids),
                    }
                )
            for _order, _seq, child, c_pref in kids:
                _dfs(child, child_depth, node if emit else "", c_pref, is_root=False)
            visited_path.remove(node)

        for r_node in roots:
            _dfs(r_node, 0, "", "label", is_root=True)

        # Normalize minimum depth to 0
        if ordered_rows:
            min_d = min(int(r["depth"]) for r in ordered_rows)
            if min_d > 0:
                for r in ordered_rows:
                    r["depth"] = int(r["depth"]) - min_d

        result[role] = ordered_rows

    return result


def parse_calculation_linkbase(
    cal_xml: bytes, role_uris: set[str]
) -> dict[str, list[dict[str, Any]]]:
    """Parse XBRL `*_cal.xml` for `role_uris` into parent->children weighted rollup lists."""
    if not role_uris:
        return {}
    try:
        root = ET.fromstring(cal_xml)
    except ET.ParseError:
        return {}

    by_role_parent: dict[str, dict[str, list[tuple[float, int, str, float]]]] = {}
    seq_counter = 0
    for link in root.findall(f".//{_LINK_NS}calculationLink"):
        role = link.attrib.get(f"{_XLINK_NS}role", "").strip()
        if role not in role_uris:
            continue

        locs: dict[str, str] = {}
        for loc in link.findall(f"{_LINK_NS}loc"):
            lbl_id = loc.attrib.get(f"{_XLINK_NS}label", "")
            concept = _href_to_concept(loc.attrib.get(f"{_XLINK_NS}href", ""))
            if lbl_id and concept:
                locs[lbl_id] = concept

        by_parent = by_role_parent.setdefault(role, defaultdict(list))
        for arc in link.findall(f"{_LINK_NS}calculationArc"):
            seq_counter += 1
            if arc.attrib.get("use", "").lower() == "prohibited":
                continue
            parent = locs.get(arc.attrib.get(f"{_XLINK_NS}from", ""), "")
            child = locs.get(arc.attrib.get(f"{_XLINK_NS}to", ""), "")
            if not parent or not child:
                continue
            try:
                order = float(arc.attrib.get("order", str(seq_counter)))
            except ValueError:
                order = float(seq_counter)
            try:
                weight = float(arc.attrib.get("weight", "1.0"))
            except ValueError:
                weight = 1.0
            by_parent[parent].append((order, seq_counter, child, weight))

    result: dict[str, list[dict[str, Any]]] = {}
    for role, by_parent in by_role_parent.items():
        calcs: list[dict[str, Any]] = []
        for parent, kids in by_parent.items():
            kids_sorted = sorted(kids, key=lambda x: (x[0], x[1]))
            calcs.append(
                {
                    "parent": parent,
                    "children": [{"concept": c, "weight": w} for _o, _s, c, w in kids_sorted],
                }
            )
        result[role] = calcs

    return result


def extract_statement_facts_from_instance_xml(
    xml_source: bytes | io.IOBase,
    target_concepts: set[str],
) -> dict[str, list[dict[str, Any]]]:
    """Stream-parse SEC `*_htm.xml` via `ET.iterparse`, retaining only consolidated target facts.

    Filters out dimensional contexts (segments/explicitMember/typedMember) and clears XML
    elements as it streams so 50 MB 20-F instance files stay low-memory.
    """
    if not target_concepts:
        return {}

    stream: io.IOBase = (
        io.BytesIO(xml_source) if isinstance(xml_source, (bytes, bytearray)) else xml_source
    )
    local_to_targets: dict[str, set[str]] = defaultdict(set)
    for c in target_concepts:
        local_to_targets[c.split(":", 1)[-1]].add(c)

    ns_to_prefix: dict[str, str] = {}
    contexts: dict[str, dict[str, Any]] = {}
    units: dict[str, str] = {}
    facts_by_concept: dict[str, list[dict[str, Any]]] = defaultdict(list)

    ctx_tag = f"{{{_XBRLI_NS}}}context"
    unit_tag = f"{{{_XBRLI_NS}}}unit"

    try:
        for event, raw_ev in ET.iterparse(stream, events=("start-ns", "end")):
            if event == "start-ns":
                ns_pair: Any = raw_ev
                prefix_s, uri_s = str(ns_pair[0]), str(ns_pair[1])
                if uri_s and prefix_s:
                    ns_to_prefix[uri_s] = prefix_s
                continue

            elem: ET.Element = raw_ev  # type: ignore[assignment]
            tag = elem.tag
            if tag == ctx_tag:
                ctx_id = elem.attrib.get("id", "")
                if ctx_id:
                    # Prefer non-dimensional contexts, with a single-member consolidated
                    # dei:LegalEntityAxis fallback (case-insensitive, e.g. db:ConsolidatedBankEntityMember
                    # / db:consolidatedBankEntityMember) when issuers tag primary statements there.
                    explicit_members: list[tuple[str, str]] = []
                    has_typed_dim = False
                    for sub in elem.iter():
                        local_sub = sub.tag.rsplit("}", 1)[-1].lower()
                        if local_sub == "typedmember":
                            has_typed_dim = True
                            break
                        if local_sub == "explicitmember":
                            explicit_members.append(
                                (
                                    str(sub.attrib.get("dimension") or "").strip(),
                                    (sub.text or "").strip(),
                                )
                            )
                    is_nondim = (not has_typed_dim) and (len(explicit_members) == 0)
                    is_consolidated_legal_entity = False
                    if (not has_typed_dim) and len(explicit_members) == 1:
                        dim_s, mem_s = explicit_members[0]
                        dim_local = dim_s.rsplit(":", 1)[-1].lower()
                        mem_local = mem_s.rsplit(":", 1)[-1].lower()
                        if (
                            dim_local == "legalentityaxis"
                            and "consolidated" in mem_local
                            and not any(
                                ex in mem_local
                                for ex in (
                                    "parent",
                                    "standalone",
                                    "eliminat",
                                    "guarantor",
                                    "subsidiar",
                                )
                            )
                        ):
                            is_consolidated_legal_entity = True

                    if is_nondim or is_consolidated_legal_entity:
                        period = elem.find(f"{{{_XBRLI_NS}}}period")
                        if period is not None:
                            instant = period.findtext(f"{{{_XBRLI_NS}}}instant")
                            start = period.findtext(f"{{{_XBRLI_NS}}}startDate")
                            end = period.findtext(f"{{{_XBRLI_NS}}}endDate")
                            if instant:
                                end_iso = instant.strip()[:10]
                                contexts[ctx_id] = {
                                    "start": "",
                                    "end": end_iso,
                                    "duration": "instant",
                                    "is_nondim": is_nondim,
                                }
                            elif start and end:
                                s_iso = start.strip()[:10]
                                e_iso = end.strip()[:10]
                                dur = _classify_flow_duration(s_iso, e_iso)
                                if dur is not None:
                                    contexts[ctx_id] = {
                                        "start": s_iso,
                                        "end": e_iso,
                                        "duration": dur,
                                        "is_nondim": is_nondim,
                                    }
                elem.clear()
                continue

            if tag == unit_tag:
                unit_id = elem.attrib.get("id", "")
                if unit_id:
                    divide = elem.find(f"{{{_XBRLI_NS}}}divide")
                    if divide is not None:
                        num = divide.findtext(
                            f"{{{_XBRLI_NS}}}unitNumerator/{{{_XBRLI_NS}}}measure"
                        )
                        den = divide.findtext(
                            f"{{{_XBRLI_NS}}}unitDenominator/{{{_XBRLI_NS}}}measure"
                        )
                        if num and den:
                            units[unit_id] = (
                                f"{_normalize_unit_measure(num)}/{_normalize_unit_measure(den)}"
                            )
                    else:
                        measure = elem.findtext(f"{{{_XBRLI_NS}}}measure")
                        if measure:
                            units[unit_id] = _normalize_unit_measure(measure)
                elem.clear()
                continue

            # Candidate fact element
            ctx_ref = elem.attrib.get("contextRef")
            if not ctx_ref:
                continue

            if "}" in tag:
                uri, local_name = tag[1:].split("}", 1)
                prefix = ns_to_prefix.get(uri, "")
                concept = f"{prefix}:{local_name}" if prefix else local_name
            else:
                local_name = tag
                concept = tag

            matched_concept: str | None = None
            if concept in target_concepts:
                matched_concept = concept
            elif local_name in local_to_targets and len(local_to_targets[local_name]) == 1:
                matched_concept = next(iter(local_to_targets[local_name]))

            if matched_concept is None:
                elem.clear()
                continue

            ctx = contexts.get(ctx_ref)
            if ctx is None:
                elem.clear()
                continue

            if elem.attrib.get(_XSI_NIL_ATTR, "").lower() == "true":
                elem.clear()
                continue

            raw_text = (elem.text or "").strip()
            if not raw_text:
                elem.clear()
                continue
            try:
                val = float(raw_text)
            except ValueError:
                elem.clear()
                continue
            if not math.isfinite(val):
                elem.clear()
                continue

            unit_ref = elem.attrib.get("unitRef", "")
            unit_name = units.get(unit_ref, unit_ref)
            raw_dec = elem.attrib.get("decimals", "")
            decimals: int | None = None
            if raw_dec and raw_dec.lstrip("-").isdigit():
                decimals = int(raw_dec)

            fact_id = str(elem.attrib.get("id") or "").strip() or None
            facts_by_concept[matched_concept].append(
                {
                    "start": ctx["start"],
                    "end": ctx["end"],
                    "duration": ctx["duration"],
                    "val": val,
                    "unit": unit_name,
                    "decimals": decimals,
                    "fact_id": fact_id,
                    "context_ref": ctx_ref,
                    "_is_nondim": bool(ctx.get("is_nondim", True)),
                }
            )
            elem.clear()
    except ET.ParseError:
        return dict(facts_by_concept)

    # Deduplicate identical (start, end, duration, unit) keeping highest precision (largest decimals)
    # first, then preferring non-dimensional contexts over consolidated LegalEntityAxis fallback.
    deduped: dict[str, list[dict[str, Any]]] = {}
    for concept, items in facts_by_concept.items():
        by_slot: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for fact_item in items:
            slot = (
                fact_item["start"],
                fact_item["end"],
                fact_item["duration"],
                fact_item["unit"],
            )
            prev = by_slot.get(slot)
            cur_dec = fact_item["decimals"] if fact_item["decimals"] is not None else -999
            cur_rank = (cur_dec, 1 if fact_item.get("_is_nondim", True) else 0)
            prev_rank = (
                (
                    prev["decimals"] if prev["decimals"] is not None else -999,
                    1 if prev.get("_is_nondim", True) else 0,
                )
                if prev is not None
                else (-1000, -1)
            )
            if prev is None or cur_rank > prev_rank:
                by_slot[slot] = fact_item
        deduped[concept] = sorted(
            ({k: v for k, v in f.items() if k != "_is_nondim"} for f in by_slot.values()),
            key=lambda x: (x["end"], x["duration"]),
            reverse=True,
        )

    return deduped


def _pick_display_label(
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
    return _humanize_concept(concept)


def _pick_dominant_monetary_unit(rows: Sequence[Mapping[str, Any]]) -> str:
    counts: dict[str, int] = defaultdict(int)
    for row in rows:
        for v in row.get("values") or ():
            u = str(v.get("unit") or "")
            if u and "/" not in u and u.lower() not in ("shares", "pure"):
                counts[u] += 1
    if not counts:
        return ""
    return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]


def build_filing_statement_tree(
    *,
    accession: str,
    document_id: str,
    form_type: str,
    filing_date: str,
    period_end: str,
    filing_summary_xml: bytes,
    pre_xml: bytes,
    cal_xml: bytes,
    lab_xml: bytes,
    instance_xml: bytes | io.IOBase,
) -> dict[str, Any]:
    """Assemble Contract A `statement_tree.json` from one SEC filing's linkbases and instance XML."""
    roles_by_kind = discover_primary_statement_roles(filing_summary_xml)
    if not roles_by_kind:
        return {
            "schema": 1,
            "source_method": "sec_xbrl",
            "extractor_version": SEC_TREE_EXTRACTOR_VERSION,
            "accession": accession,
            "document_id": document_id,
            "form_type": form_type,
            "filing_date": filing_date,
            "period_end": period_end,
            "statements": {},
        }

    role_uris = {info["role"] for info in roles_by_kind.values()}
    pre_by_role = parse_presentation_linkbase(pre_xml, role_uris)
    cal_by_role = parse_calculation_linkbase(cal_xml, role_uris)
    labels_map = parse_label_linkbase(lab_xml)

    target_concepts: set[str] = set()
    for rows in pre_by_role.values():
        for r in rows:
            target_concepts.add(str(r["concept"]))
    for calcs in cal_by_role.values():
        for c in calcs:
            target_concepts.add(str(c["parent"]))
            for child in c["children"]:
                target_concepts.add(str(child["concept"]))

    facts_by_concept = extract_statement_facts_from_instance_xml(instance_xml, target_concepts)

    statements_out: dict[str, dict[str, Any]] = {}
    for kind in ("pnl", "bs", "cf"):
        info = roles_by_kind.get(kind)
        if not info:
            continue
        role = info["role"]
        pre_rows = pre_by_role.get(role) or []
        calcs = cal_by_role.get(role) or []
        calc_parents = {str(c["parent"]) for c in calcs}

        assembled_rows: list[dict[str, Any]] = []
        for pr in pre_rows:
            concept = str(pr["concept"])
            pref = str(pr.get("preferred_label") or "label")
            vals = facts_by_concept.get(concept, [])
            is_abstract = (not vals) and (
                concept.endswith("Abstract") or bool(pr.get("has_children"))
            )
            is_total = (not is_abstract) and ("total" in pref.lower() or concept in calc_parents)
            label = _pick_display_label(concept, pref, labels_map)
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

        # Drop trailing/empty non-abstract rows with zero values unless they are section headers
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
        "source_method": "sec_xbrl",
        "extractor_version": SEC_TREE_EXTRACTOR_VERSION,
        "accession": accession,
        "document_id": document_id,
        "form_type": form_type,
        "filing_date": filing_date,
        "period_end": period_end,
        "statements": statements_out,
    }


SEC_TREE_EXTRACTOR_VERSION = "1.2.0"


def _find_linkbase_files(index_items: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Locate `FilingSummary.xml`, `*_pre.xml`, `*_cal.xml`, `*_lab.xml`, `*.xsd`, and `*_htm.xml`."""
    names = [str(it.get("name") or "") for it in index_items if isinstance(it, Mapping)]
    out: dict[str, str] = {}
    for name in names:
        lower = name.lower()
        if lower == "filingsummary.xml":
            out["summary"] = name
        elif lower.endswith("_pre.xml") and "pre" not in out:
            out["pre"] = name
        elif lower.endswith("_cal.xml") and "cal" not in out:
            out["cal"] = name
        elif lower.endswith("_lab.xml") and "lab" not in out:
            out["lab"] = name
        elif lower.endswith(".xsd") and "xsd" not in out:
            out["xsd"] = name
        elif lower.endswith("_htm.xml") and "instance" not in out:
            out["instance"] = name
    return out


async def sync_sec_statement_trees_for_company(
    company: CompanyTarget,
    store: FilingsStore,
    cas: ContentAddressedStore,
    *,
    user_agent: str,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: HostResolver | None = None,
    max_filings: int = 8,
    min_interval_seconds: float = DEFAULT_SEC_MIN_INTERVAL_SECONDS,
    timeout: float = 45.0,
    force: bool = False,
) -> int:
    """Fetch & cache compact `statement_tree.json` artifacts for SEC 10-K/10-Q/20-F filings."""
    if not company.sec_cik:
        return 0

    cik = int(company.sec_cik)
    candidate_rows = store.conn.execute(
        """
        SELECT d.document_id, d.external_id, d.form_type, d.filing_date, d.period_end,
               t.tree_sha256
        FROM documents d
        LEFT JOIN filing_statement_trees t ON t.document_id = d.document_id
        WHERE d.source_key = ?
          AND d.adapter = 'sec_edgar'
          AND d.form_type IN ('10-K', '10-K/A', '10-Q', '10-Q/A', '20-F', '20-F/A', '40-F')
        ORDER BY CASE WHEN d.period_end IS NULL OR d.period_end = '' THEN '' ELSE d.period_end END DESC,
                 CASE WHEN d.filing_date = 'undated' THEN '' ELSE d.filing_date END DESC
        LIMIT ?
        """,
        (company.source_key, max(1, int(max_filings)) * 4),
    ).fetchall()

    rows = []
    for r in candidate_rows:
        ex_sha = str(r["tree_sha256"] or "")
        if ex_sha and not force:
            if cas.has(ex_sha):
                try:
                    ex_tree = json.loads(cas.get_bytes(ex_sha).decode("utf-8"))
                    ex_method = ex_tree.get("source_method")
                    # Preserve existing SEC XBRL trees unless force=True; rebuild if overwritten by non-XBRL
                    if ex_method in {"sec_xbrl", None}:
                        continue
                except Exception:
                    pass
            else:
                continue
        rows.append(r)
        if len(rows) >= max(1, int(max_filings)):
            break
    if not rows:
        return 0

    last_req_ts = 0.0

    async def _throttle() -> None:
        nonlocal last_req_ts
        now = time.monotonic()
        wait = min_interval_seconds - (now - last_req_ts)
        if wait > 0:
            await asyncio.sleep(wait)
        last_req_ts = time.monotonic()

    async def _fetch_bytes(client: httpx.AsyncClient, url: str) -> bytes:
        safe_url = validate_public_https_url(
            url, allowed_hosts=SEC_ALLOWED_HOSTS, resolver=resolver
        )
        await _throttle()
        resp = await client.get(safe_url)
        resp.raise_for_status()
        return resp.content

    written = 0
    headers = {"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"}
    async with httpx.AsyncClient(
        transport=transport, headers=headers, timeout=timeout, follow_redirects=False
    ) as client:
        for r in rows:
            doc_id = str(r["document_id"])
            ext = str(r["external_id"] or "")
            accession = ext.split(":", 1)[0].strip()
            if not accession:
                continue
            accn_nodash = accession.replace("-", "")
            base_url = f"{SEC_ARCHIVES_BASE}/{cik}/{accn_nodash}"

            cached_idx = store.get_sec_index_cache(cik, accession)
            if cached_idx is not None:
                index_data = cached_idx
            else:
                try:
                    raw_idx = await _fetch_bytes(client, f"{base_url}/index.json")
                    index_data = json.loads(raw_idx.decode("utf-8"))
                    store.put_sec_index_cache(cik, accession, index_data)
                except Exception:
                    continue

            items = (index_data.get("directory") or {}).get("item") or []
            files = _find_linkbase_files(items)
            has_loose = {"pre", "cal", "lab"}.issubset(files.keys())
            if (
                "summary" not in files
                or "instance" not in files
                or (not has_loose and "xsd" not in files)
            ):
                continue

            try:
                summary_xml = await _fetch_bytes(client, f"{base_url}/{files['summary']}")
                xsd_xml: bytes | None = None
                if not has_loose and "xsd" in files:
                    xsd_xml = await _fetch_bytes(client, f"{base_url}/{files['xsd']}")
                pre_xml = (
                    await _fetch_bytes(client, f"{base_url}/{files['pre']}")
                    if "pre" in files
                    else (xsd_xml or b"")
                )
                cal_xml = (
                    await _fetch_bytes(client, f"{base_url}/{files['cal']}")
                    if "cal" in files
                    else (xsd_xml or b"")
                )
                lab_xml = (
                    await _fetch_bytes(client, f"{base_url}/{files['lab']}")
                    if "lab" in files
                    else (xsd_xml or b"")
                )
                inst_xml = await _fetch_bytes(client, f"{base_url}/{files['instance']}")
            except Exception:
                continue

            tree = build_filing_statement_tree(
                accession=accession,
                document_id=doc_id,
                form_type=str(r["form_type"] or ""),
                filing_date=str(r["filing_date"] or ""),
                period_end=str(r["period_end"] or ""),
                filing_summary_xml=summary_xml,
                pre_xml=pre_xml,
                cal_xml=cal_xml,
                lab_xml=lab_xml,
                instance_xml=inst_xml,
            )
            stmt_kinds = sorted((tree.get("statements") or {}).keys())
            if not stmt_kinds:
                continue

            # Same-form-type row-coverage regression guard (excludes amendments)
            ft_upper = str(r["form_type"] or "").strip().upper()
            if ft_upper and not ft_upper.endswith("/A"):
                prior_rows = store.list_filing_statement_trees(company.source_key, limit=20)
                for pmr in prior_rows:
                    if str(pmr.get("document_id") or "") == doc_id:
                        continue
                    if str(pmr.get("form_type") or "").strip().upper() != ft_upper:
                        continue
                    psha = str(pmr.get("tree_sha256") or "")
                    if not psha or not cas.has(psha):
                        continue
                    try:
                        ptree = json.loads(cas.get_bytes(psha).decode("utf-8"))
                    except Exception:
                        continue
                    for k, pblock in (ptree.get("statements") or {}).items():
                        p_cnt = sum(
                            1
                            for row in (pblock.get("rows") or ())
                            if not row.get("is_abstract") and row.get("values")
                        )
                        if p_cnt < 10:
                            continue
                        cblock = (tree.get("statements") or {}).get(k) or {}
                        c_cnt = sum(
                            1
                            for row in (cblock.get("rows") or ())
                            if not row.get("is_abstract") and row.get("values")
                        )
                        if c_cnt < p_cnt * 0.5:
                            store.append_document_warning(
                                doc_id, f"sec_statements:coverage_drop_{k}"
                            )
                    break

            tree_bytes = json.dumps(tree, separators=(",", ":")).encode("utf-8")
            tree_sha = cas.put_bytes(tree_bytes)
            store.put_artifact(
                source_sha256=tree_sha,
                kind=ArtifactKind.STATEMENT_TREE,
                converter_id="sec-linkbase-statements",
                converter_version=SEC_TREE_EXTRACTOR_VERSION,
                artifact_sha256=tree_sha,
                byte_size=len(tree_bytes),
            )
            store.upsert_filing_statement_tree(
                document_id=doc_id,
                source_key=company.source_key,
                accession=accession,
                form_type=str(r["form_type"] or ""),
                filing_date=str(r["filing_date"] or ""),
                period_end=str(r["period_end"] or ""),
                tree_sha256=tree_sha,
                statement_kinds=stmt_kinds,
            )
            written += 1

    return written


__all__ = [
    "SEC_STATEMENT_FORMS",
    "build_filing_statement_tree",
    "discover_primary_statement_roles",
    "extract_statement_facts_from_instance_xml",
    "parse_calculation_linkbase",
    "parse_label_linkbase",
    "parse_presentation_linkbase",
    "sync_sec_statement_trees_for_company",
]
