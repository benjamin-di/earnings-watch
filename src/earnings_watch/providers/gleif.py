"""Deterministic GLEIF LEI enrichment via the public GLEIF API v1."""

from __future__ import annotations

import json
import re
from urllib.parse import quote

from earnings_watch.model.sources import Source
from earnings_watch.providers.sec_edgar import _company_names_match
from earnings_watch.transport import Transport

_LEI_RE = re.compile(r"^[A-Z0-9]{18}[0-9]{2}$")
_GLEIF_BASE = "https://api.gleif.org/api/v1/lei-records"
_LEGAL_SUFFIX_TOKENS = frozenset(
    {
        "ag",
        "aktiengesellschaft",
        "asa",
        "ab",
        "bv",
        "co",
        "company",
        "corp",
        "corporation",
        "gmbh",
        "inc",
        "incorporated",
        "kgaa",
        "limited",
        "llc",
        "lp",
        "ltd",
        "nv",
        "oyj",
        "plc",
        "sa",
        "se",
        "spa",
        "srl",
    }
)
_EXCLUDED_CATEGORIES = frozenset({"BRANCH", "FUND"})


def _normalize_core_name(raw: str) -> str:
    collapsed = re.sub(r"\b([a-z])\.\s*(?=[a-z]\.)", r"\1", raw.lower())
    collapsed = re.sub(r"\b([a-z])\.([a-z])\.([a-z])\.?", r"\1\2\3", collapsed)
    collapsed = re.sub(r"\b([a-z])\.([a-z])\.?", r"\1\2", collapsed)
    tokens = re.findall(r"[a-z0-9]+", collapsed)
    while tokens and tokens[-1] in _LEGAL_SUFFIX_TOKENS:
        tokens.pop()
    return " ".join(tokens)


def _extract_lei(
    records: object,
    source: Source,
    *,
    require_name_match: bool,
) -> str | None:
    if not isinstance(records, list):
        return None
    target_core = _normalize_core_name(source.name or source.issuer or "")
    exact_active_matches: list[str] = []
    active_matches: list[str] = []
    other_matches: list[str] = []
    for item in records:
        if not isinstance(item, dict):
            continue
        attrs = item.get("attributes")
        if not isinstance(attrs, dict):
            attrs = {}
        raw_lei = str(attrs.get("lei") or item.get("id") or "").strip().upper()
        if not _LEI_RE.fullmatch(raw_lei):
            continue
        entity = attrs.get("entity")
        if not isinstance(entity, dict):
            entity = {}
        category = str(entity.get("category") or "").strip().upper()
        if category in _EXCLUDED_CATEGORIES:
            continue
        registration = attrs.get("registration")
        if isinstance(registration, dict):
            reg_status = str(registration.get("status") or "").strip().upper()
            if reg_status and reg_status != "ISSUED":
                continue
        legal_name_obj = entity.get("legalName")
        legal_name = (
            str(legal_name_obj.get("name") or "")
            if isinstance(legal_name_obj, dict)
            else str(legal_name_obj or "")
        )
        if require_name_match and not _company_names_match(source, legal_name):
            continue
        status = str(entity.get("status") or "").strip().upper()
        if status == "ACTIVE":
            if target_core and _normalize_core_name(legal_name) == target_core:
                if raw_lei not in exact_active_matches:
                    exact_active_matches.append(raw_lei)
            if raw_lei not in active_matches:
                active_matches.append(raw_lei)
        elif raw_lei not in other_matches:
            other_matches.append(raw_lei)
    if len(exact_active_matches) == 1:
        return exact_active_matches[0]
    if len(active_matches) == 1:
        return active_matches[0]
    if not active_matches and len(other_matches) == 1:
        return other_matches[0]
    return None


async def _fetch_gleif_records(transport: Transport, url: str) -> list[dict] | None:
    try:
        resp = await transport.get(url)
    except Exception:
        return None
    if resp.status == 304 or not resp.body:
        return None
    try:
        payload = json.loads(resp.body)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    return data if isinstance(data, list) else None


async def resolve_lei(
    source: Source,
    *,
    transport: Transport | None = None,
) -> str | None:
    """Deterministically resolve an issuer's 20-character LEI from GLEIF API v1."""
    if source.lei:
        return source.lei
    client = transport or Transport({"api.gleif.org"})

    if source.isin:
        isin_url = f"{_GLEIF_BASE}?filter[isin]={quote(source.isin, safe='')}"
        records = await _fetch_gleif_records(client, isin_url)
        if records:
            matched = _extract_lei(records, source, require_name_match=False)
            if matched is None:
                matched = _extract_lei(records, source, require_name_match=True)
            if matched is not None:
                return matched

    query_name = (source.name or source.issuer or "").strip()
    if not query_name:
        return None
    name_url = f"{_GLEIF_BASE}?filter[entity.legalName]={quote(query_name, safe='')}"
    records = await _fetch_gleif_records(client, name_url)
    if records:
        return _extract_lei(records, source, require_name_match=True)
    return None
