"""Fetch and cache segment facts of recent SEC reports, a few filings per pass."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any

import httpx

from filings_library.cas import ContentAddressedStore
from filings_library.models import ArtifactKind, CompanyTarget
from filings_library.sec_statements import (
    DEFAULT_SEC_MIN_INTERVAL_SECONDS,
    SEC_ARCHIVES_BASE,
    parse_label_linkbase,
)
from filings_library.segments import (
    SEGMENT_EXTRACTOR_VERSION,
    parse_member_tables,
    parse_segment_facts,
    present_segments,
)
from filings_library.store import FilingsStore
from filings_library.url_safety import SEC_ALLOWED_HOSTS, HostResolver, validate_public_https_url

_CONVERTER_ID = "sec-segments"
_MAX_REPORTS = 16
_RETRY_DAYS = 7
MAX_INSTANCE_BYTES = 60 * 1024 * 1024


def _cache_key(accession: str) -> str:
    return hashlib.sha256(f"{_CONVERTER_ID}:{accession}".encode()).hexdigest()


def _reports(store: FilingsStore, source_key: str) -> list[dict[str, str]]:
    rows = store.conn.execute(
        """
        SELECT document_id, external_id, filing_date FROM documents
        WHERE source_key = ? AND adapter = 'sec_edgar' AND form_type IN ('10-K', '10-Q', '20-F')
        ORDER BY CASE WHEN filing_date = 'undated' THEN '' ELSE filing_date END DESC
        LIMIT ?
        """,
        (source_key, _MAX_REPORTS),
    ).fetchall()
    return [
        {
            "document_id": str(r["document_id"]),
            "accession": str(r["external_id"] or "").split(":", 1)[0].strip(),
            "filed": str(r["filing_date"] or ""),
        }
        for r in rows
    ]


def _cached(store: FilingsStore, accession: str) -> dict[str, Any] | None:
    return store.get_artifact(
        source_sha256=_cache_key(accession),
        kind=ArtifactKind.FACTS_JSON,
        converter_id=_CONVERTER_ID,
        converter_version=SEGMENT_EXTRACTOR_VERSION,
    )


def _set_aside(store: FilingsStore, accession: str) -> None:
    """Skip an unreadable report for a while; SEC may still publish or repair its files."""
    until = date.today() + timedelta(days=_RETRY_DAYS)
    store.set_meta(f"segments_retry:{accession}", f"{SEGMENT_EXTRACTOR_VERSION}|{until}")


def _is_set_aside(store: FilingsStore, accession: str) -> bool:
    version, _, until = (store.get_meta(f"segments_retry:{accession}") or "").partition("|")
    return version == SEGMENT_EXTRACTOR_VERSION and until > date.today().isoformat()


def member_labels(linkbase: bytes) -> dict[str, str]:
    """Standard label of every member, keyed by its local name."""
    out: dict[str, str] = {}
    for concept, roles in parse_label_linkbase(linkbase).items():
        name = concept.split(":")[-1].split("_")[-1]
        text = roles.get("terseLabel") or roles.get("label") or next(iter(roles.values()), "")
        if text and name.endswith("Member"):
            out.setdefault(name, text)
    return out


async def sync_segments_for_company(
    company: CompanyTarget,
    store: FilingsStore,
    cas: ContentAddressedStore,
    *,
    user_agent: str,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: HostResolver | None = None,
    max_filings: int = 4,
    min_interval_seconds: float = DEFAULT_SEC_MIN_INTERVAL_SECONDS,
) -> int:
    """Cache segment facts of reports not read yet; a report without segments is cached empty."""
    if not company.sec_cik:
        return 0
    cik = int(company.sec_cik)
    pending = [
        r
        for r in _reports(store, company.source_key)
        if r["accession"]
        and not _cached(store, r["accession"])
        and not _is_set_aside(store, r["accession"])
    ]
    if not pending:
        return 0
    last_request = 0.0

    async def fetch(client: httpx.AsyncClient, url: str) -> bytes:
        nonlocal last_request
        safe_url = validate_public_https_url(
            url, allowed_hosts=SEC_ALLOWED_HOSTS, resolver=resolver
        )
        await asyncio.sleep(max(0.0, min_interval_seconds - (time.monotonic() - last_request)))
        last_request = time.monotonic()
        async with client.stream("GET", safe_url) as response:
            response.raise_for_status()
            chunks = bytearray()
            async for chunk in response.aiter_bytes():
                if len(chunks) + len(chunk) > MAX_INSTANCE_BYTES:
                    raise ValueError("SEC file exceeds the size limit")
                chunks.extend(chunk)
            return bytes(chunks)

    written = 0
    headers = {"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"}
    async with httpx.AsyncClient(
        transport=transport, headers=headers, timeout=45.0, follow_redirects=False
    ) as client:

        async def read(report: Mapping[str, str]) -> None:
            accession = report["accession"]
            base = f"{SEC_ARCHIVES_BASE}/{cik}/{accession.replace('-', '')}"
            index = store.get_sec_index_cache(cik, accession)
            if index is None:
                index = json.loads(await fetch(client, f"{base}/index.json"))
                store.put_sec_index_cache(cik, accession, index)
            names = [
                str(i.get("name") or "") for i in (index.get("directory") or {}).get("item") or []
            ]

            def find(suffix: str) -> str | None:
                return next((n for n in names if n.lower().endswith(suffix)), None)

            payload: dict[str, Any] = {"facts": [], "labels": {}, "tables": []}
            instance, schema = find("_htm.xml"), find(".xsd")
            if instance is not None:
                payload["facts"] = parse_segment_facts(
                    await fetch(client, f"{base}/{instance}"), cik=cik
                )
            if any(f["members"] for f in payload["facts"]):
                # Some issuers embed the label and definition linkbases in the schema file.
                label_file, definition_file = find("_lab.xml") or schema, find("_def.xml") or schema
                used = {m for f in payload["facts"] for m in f["members"].values()}
                if label_file is not None:
                    labels = member_labels(await fetch(client, f"{base}/{label_file}"))
                    payload["labels"] = {m: t for m, t in labels.items() if m in used}
                if definition_file is not None:
                    tables = parse_member_tables(await fetch(client, f"{base}/{definition_file}"))
                    kept = [[line for line in table if line[0] in used] for table in tables]
                    payload["tables"] = [t for t in kept if len(t) >= 2]
            else:
                payload["facts"] = []
            blob = json.dumps(payload, separators=(",", ":")).encode()
            store.put_artifact(
                source_sha256=_cache_key(accession),
                kind=ArtifactKind.FACTS_JSON,
                converter_id=_CONVERTER_ID,
                converter_version=SEGMENT_EXTRACTOR_VERSION,
                artifact_sha256=cas.put_bytes(blob),
                byte_size=len(blob),
            )

        for report in pending[:max_filings]:
            try:
                await read(report)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (404, 410):
                    raise  # Throttling and outages concern every request, so stop this pass.
                _set_aside(store, report["accession"])
                continue
            except (ValueError, ET.ParseError):
                # A malformed or oversized report must not keep the older ones waiting.
                _set_aside(store, report["accession"])
                continue
            written += 1
    return written


def read_segments(
    store: FilingsStore,
    cas: ContentAddressedStore,
    source_key: str,
    *,
    periodicity: str,
    max_periods: int = 8,
) -> dict[str, Any]:
    """Segment payload for one issuer from cached reports; no network access."""
    company = store.get_company(source_key)
    filings: list[dict[str, Any]] = []
    for report in _reports(store, source_key):
        artifact = _cached(store, report["accession"])
        if artifact is None or not cas.has(str(artifact["artifact_sha256"])):
            continue
        payload = json.loads(cas.get_bytes(str(artifact["artifact_sha256"])))
        if payload.get("facts"):
            filings.append(
                {**payload, "filed": report["filed"], "document_id": report["document_id"]}
            )
    return present_segments(
        filings,
        periodicity="annual" if periodicity == "annual" else "quarterly",
        max_periods=max_periods,
        fy_end_month=company.fy_end_month if company else 12,
    )
