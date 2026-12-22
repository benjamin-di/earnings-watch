"""Store group-level spreadsheet figures, rebuilding them whenever the extractor improves."""

from __future__ import annotations

import json
from typing import Any

from filings_library.cas import ContentAddressedStore
from filings_library.databook_extract import (
    DATABOOK_EXTRACTOR_VERSION,
    compute_databook_signature,
    databook_document_period,
    extract_databook_observations,
    infer_default_databook_mapping,
    load_databook,
)
from filings_library.models import CompanyTarget
from filings_library.store import FilingsStore


def _filed_anchors(store: FilingsStore, source_key: str) -> list[dict[str, Any]]:
    return [o for o in store.list_financial_observations(source_key) if int(o["tier"]) == 1]


def store_databook_observations(
    store: FilingsStore,
    company: CompanyTarget,
    *,
    document_id: str,
    xlsx_bytes: bytes,
    anchors: list[dict[str, Any]] | None = None,
) -> int:
    """Extract one stored spreadsheet and atomically replace its observations."""
    doc = store.conn.execute(
        "SELECT title, filing_date, fiscal_period FROM documents WHERE document_id = ?",
        (document_id,),
    ).fetchone()
    if doc is None or not xlsx_bytes.startswith(b"PK"):
        return 0
    workbook = load_databook(xlsx_bytes)
    signature = compute_databook_signature(workbook)
    saved = store.get_financial_mapping(company.source_key, "databook_xlsx", signature=signature)
    if saved is not None:
        mapping = saved["mapping"]
    else:
        template_kind, mapping = infer_default_databook_mapping(workbook)
        if mapping.get("sheets"):
            store.upsert_financial_mapping(
                company.source_key,
                "databook_xlsx",
                signature=signature,
                template_kind=template_kind,
                mapping=mapping,
            )
    observations = extract_databook_observations(
        workbook,
        source_key=company.source_key,
        mapping=mapping,
        document_id=document_id,
        filed_date=str(doc["filing_date"] or ""),
        fy_end_month=company.fy_end_month,
        document_period=databook_document_period(
            fiscal_period=str(doc["fiscal_period"] or ""),
            title=str(doc["title"] or ""),
            fy_end_month=company.fy_end_month,
        ),
        anchors=_filed_anchors(store, company.source_key) if anchors is None else anchors,
    )
    return store.replace_financial_observations(
        company.source_key,
        document_id=document_id,
        source_method="databook_xlsx",
        observations=observations,
    )


def _rebuilt(raw: str | None, marker: str) -> set[str]:
    """Documents already rebuilt under `marker`."""
    try:
        state = json.loads(raw or "{}")
    except ValueError:
        return set()
    if not isinstance(state, dict) or state.get("marker") != marker:
        return set()
    return {str(d) for d in state.get("documents") or []}


def sync_databook_observations_for_company(
    company: CompanyTarget,
    store: FilingsStore,
    cas: ContentAddressedStore,
    *,
    force: bool = False,
) -> int:
    """Rebuild each spreadsheet of an issuer once per extractor version.

    Runs again when filed figures first become available, because they settle units and choose
    between sheets. Otherwise this is a single metadata read.
    """
    anchors = _filed_anchors(store, company.source_key)
    marker = f"{DATABOOK_EXTRACTOR_VERSION}|{'anchored' if anchors else 'unanchored'}"
    meta_key = f"databook_observations:{company.source_key}"
    done = set() if force else _rebuilt(store.get_meta(meta_key), marker)
    rows = store.conn.execute(
        """
        SELECT document_id, source_sha256 FROM documents
        WHERE source_key = ?
          AND LOWER(source_mime) LIKE '%spreadsheetml%'
          AND (
              form_family IN ('databook', 'financial_statements')
              OR document_id IN (
                  SELECT document_id FROM financial_observations
                  WHERE source_key = ? AND source_method = 'databook_xlsx'
              )
          )
        """,
        (company.source_key, company.source_key),
    ).fetchall()
    pending = [row for row in rows if str(row["document_id"]) not in done]
    if not pending:
        return 0
    written = 0
    failures: list[str] = []
    for row in pending:
        document_id, sha = str(row["document_id"]), str(row["source_sha256"] or "")
        if not (sha and cas.has(sha)):
            continue  # Stays pending until the original file is available again.
        try:
            written += store_databook_observations(
                store,
                company,
                document_id=document_id,
                xlsx_bytes=cas.get_bytes(sha),
                anchors=anchors,
            )
            done.add(document_id)
        except Exception as exc:  # One malformed workbook must not block the others.
            failures.append(f"{document_id}: {type(exc).__name__}")
    store.set_meta(meta_key, json.dumps({"marker": marker, "documents": sorted(done)}))
    if failures:
        raise RuntimeError(f"{len(failures)} spreadsheet(s) failed: {', '.join(failures[:5])}")
    return written
