"""Scoped filings service layer shared by FastMCP server, Web API, and CLI."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import date
from typing import Any, Literal, Protocol, TypeVar

from filings_library.adapters.earnings_watch import classify_webcast_vendor
from filings_library.adapters.sec_edgar import query_facts, search_concepts
from filings_library.capital_returns import derive_active_buybacks
from filings_library.bank_snapshot import bank_line, bank_lines_checked
from filings_library.cas import ContentAddressedStore
from filings_library.financials import (
    PeriodicityKind,
    build_financial_statements,
)
from filings_library.fixed_assets import intangible_component
from filings_library.guidance import add_guidance
from filings_library.models import FormFamily
from filings_library.results_summary import summarize_results
from filings_library.search import (
    DocumentNotFoundError,
    compute_section_diff,
    count_markdown_tables,
    count_phrase_hits,
    count_query_hits,
    expand_sections_for_reader,
    find_previous_document_id,
    format_display_form_type,
    read_document,
    render_diff_markdown,
    search_filings,
    transcript_origin_for,
)
from filings_library.store import FilingsStore
from filings_library.targets_client import LibraryTargetsClient
from filings_library.xbrl import (
    STANDARD_METRIC_ALIASES,
    companyfacts_financial_accessions,
    extract_sec_observations,
)
from filings_library.xlsx_export import build_financials_xlsx

T = TypeVar("T")

MIN_LIMIT = 1
MAX_LIMIT = 200
MIN_MAX_CHARS = 100
MAX_MAX_CHARS = 200_000
MIN_LIMIT_PER_COMPANY = 1
MAX_LIMIT_PER_COMPANY = 50


def clamp_limit(value: int) -> int:
    return max(MIN_LIMIT, min(int(value), MAX_LIMIT))


def clamp_max_chars(value: int) -> int:
    return max(MIN_MAX_CHARS, min(int(value), MAX_MAX_CHARS))


def clamp_limit_per_company(value: int) -> int:
    return max(MIN_LIMIT_PER_COMPANY, min(int(value), MAX_LIMIT_PER_COMPANY))


_FILING_FAMILIES = frozenset(
    {"annual_report", "quarterly_report", "interim_report", "current_report"}
)
_CORE_PACK_SLOTS = ("results_release", "filing", "presentation", "transcript")


def compute_pack_coverage(
    counts_by_family: Mapping[str, int],
    *,
    adapters: Sequence[str],
    webcast_urls: Sequence[str],
) -> dict[str, Any]:
    """Compute a deterministic Document Pack completeness summary for one issuer."""
    slots = {
        "results_release": int(counts_by_family.get("results_release", 0)) > 0,
        "filing": any(int(counts_by_family.get(fam, 0)) > 0 for fam in _FILING_FAMILIES),
        "presentation": int(counts_by_family.get("presentation", 0)) > 0,
        "transcript": int(counts_by_family.get("transcript", 0)) > 0,
        "webcast": int(counts_by_family.get("webcast", 0)) > 0,
        "databook": int(counts_by_family.get("databook", 0)) > 0,
    }
    vendor_counts: dict[str, int] = {}
    for url in webcast_urls:
        vendor = classify_webcast_vendor(url)
        vendor_counts[vendor] = vendor_counts.get(vendor, 0) + 1
    return {
        "slots": slots,
        "missing_core": [slot for slot in _CORE_PACK_SLOTS if not slots[slot]],
        "has_ir_assets": "earnings_watch" in adapters,
        "webcast_vendors": dict(sorted(vendor_counts.items())),
    }


class ScopeResolver(Protocol):
    """Resolves the allowed `source_keys` for an authenticated subject."""

    async def allowed_source_keys(self, person: str) -> Collection[str]: ...


class TargetsScopeResolver:
    """Fail-closed scope resolver backed by `LibraryTargetsClient`."""

    def __init__(self, client: LibraryTargetsClient) -> None:
        self._client = client

    async def allowed_source_keys(self, person: str) -> set[str]:
        return await self._client.allowed_source_keys_for(person)

    async def peer_source_keys(self, person: str) -> set[str]:
        return await self._client.peer_source_keys_for(person)


class StaticScopeResolver:
    """In-memory scope resolver for tests or explicit static grants."""

    def __init__(self, scopes: Mapping[str, Collection[str]]) -> None:
        self._scopes = {person: set(keys) for person, keys in scopes.items()}

    async def allowed_source_keys(self, person: str) -> set[str]:
        return set(self._scopes.get(person, set()))


class AllCompaniesScopeResolver:
    """Local operator scope resolver for CLI `--all` mode."""

    def __init__(self, store: FilingsStore) -> None:
        self._store = store

    async def allowed_source_keys(self, person: str) -> set[str]:
        del person
        rows = self._store.conn.execute("SELECT source_key FROM companies").fetchall()
        return {str(r["source_key"]) for r in rows}


class ReadableKeys(set[str]):
    """Followed companies plus peers. A ticker means the followed company when both have it."""

    def __init__(self, followed: Collection[str], peers: Collection[str]) -> None:
        super().__init__({*followed, *peers})
        self.followed = set(followed)


class FilingsService:
    """Core multi-user scoped operations over SQLite store and SHA-256 CAS.

    Every operation resolves `allowed_source_keys(person)` through `scope_resolver`
    and fails closed if the upstream hub raises `HubUnavailableError`.
    """

    def __init__(
        self,
        store: FilingsStore,
        cas: ContentAddressedStore,
        scope_resolver: ScopeResolver,
    ) -> None:
        self._store = store
        self._cas = cas
        self._scope_resolver = scope_resolver
        self._db_lock = threading.Lock()

    @property
    def store(self) -> FilingsStore:
        return self._store

    @property
    def cas(self) -> ContentAddressedStore:
        return self._cas

    async def _run_db(self, fn: Callable[[], T]) -> T:
        def _locked() -> T:
            with self._db_lock:
                return fn()

        return await asyncio.to_thread(_locked)

    async def _allowed_keys(self, person: str) -> set[str]:
        keys = await self._scope_resolver.allowed_source_keys(person)
        return set(keys)

    async def _peer_keys(self, person: str) -> set[str]:
        """Companies kept for comparison; a resolver without peer groups has none."""
        peers = getattr(self._scope_resolver, "peer_source_keys", None)
        return set(await peers(person)) if peers is not None else set()

    async def _readable_keys(self, person: str) -> ReadableKeys:
        """What `person` may open by name. Feeds and lists use `_allowed_keys`: follows only."""
        followed = await self._allowed_keys(person)
        return ReadableKeys(followed, await self._peer_keys(person))

    def _resolve_identifier_sync(self, allowed: set[str], identifier: str) -> str | None:
        """Resolve a `source_key` or case-insensitive `ticker` strictly within `allowed`."""
        cleaned = (identifier or "").strip()
        if not cleaned or not allowed:
            return None
        if cleaned in allowed:
            return cleaned
        low = cleaned.lower()
        followed = allowed.followed if isinstance(allowed, ReadableKeys) else allowed
        for keys in (followed, allowed - followed):
            for company in self._store.list_companies(keys) if keys else []:
                if company.source_key.lower() == low:
                    return company.source_key
                if company.ticker and company.ticker.lower() == low:
                    return company.source_key
        return None

    async def health_check(self) -> bool:
        """Verify SQLite liveness via a lightweight `SELECT 1` off the event loop."""

        def _check() -> bool:
            try:
                row = self._store.conn.execute("SELECT 1;").fetchone()
                return row is not None and int(row[0]) == 1
            except Exception:
                return False

        return await self._run_db(_check)

    async def list_companies(
        self, person: str, *, include_peers: bool = False
    ) -> list[dict[str, Any]]:
        """Return the companies `person` follows, and on request the peers, marked as such."""
        allowed = await self._allowed_keys(person)
        peers = (await self._peer_keys(person)) - allowed if include_peers else set()

        def _query() -> list[dict[str, Any]]:
            rows = [c.model_dump() for c in self._store.list_companies(allowed | peers)]
            for row in rows:
                row["followed"] = row["source_key"] in allowed
            return rows

        return await self._run_db(_query)

    async def list_documents(
        self,
        person: str,
        *,
        source_key: str | None = None,
        form_family: FormFamily | str | None = None,
        form_families: Sequence[FormFamily | str] | None = None,
        exclude_family: FormFamily | str | None = None,
        since: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List documents strictly within `person`'s allowed `source_keys`."""
        allowed = await (
            self._allowed_keys(person) if source_key is None else self._readable_keys(person)
        )
        bounded_limit = clamp_limit(limit)

        def _query() -> list[dict[str, Any]]:
            resolved_key: str | None = None
            if source_key is not None:
                resolved_key = self._resolve_identifier_sync(allowed, source_key)
                if resolved_key is None:
                    return []
            docs = self._store.list_documents(
                allowed,
                source_key=resolved_key,
                form_family=form_family,
                form_families=form_families,
                exclude_family=exclude_family,
                exclude_superseded_webcasts=True,
                since=since,
                limit=bounded_limit,
            )
            return [d.model_dump() for d in docs]

        return await self._run_db(_query)

    async def search(
        self,
        person: str,
        query: str,
        *,
        source_key: str | None = None,
        form_family: FormFamily | str | None = None,
        form_families: Sequence[FormFamily | str] | None = None,
        language: str | None = None,
        since: str | None = None,
        limit: int = 20,
        include_peers: bool = False,
    ) -> list[dict[str, Any]]:
        """Search followed companies; peers only when named or asked for."""
        allowed = await (
            self._readable_keys(person)
            if include_peers or source_key is not None
            else self._allowed_keys(person)
        )
        bounded_limit = clamp_limit(limit)

        def _query() -> list[dict[str, Any]]:
            resolved_key: str | None = None
            if source_key is not None:
                resolved_key = self._resolve_identifier_sync(allowed, source_key)
                if resolved_key is None:
                    return []
            citations = search_filings(
                self._store,
                query,
                allowed_source_keys=allowed,
                source_key=resolved_key,
                form_family=form_family,
                form_families=form_families,
                language=language,
                since=since,
                limit=bounded_limit,
            )
            return [c.model_dump() for c in citations]

        return await self._run_db(_query)

    async def read(
        self,
        person: str,
        document_id: str,
        *,
        start_locator: str | None = None,
        end_locator: str | None = None,
        max_chars: int = 24000,
        char_offset: int = 0,
    ) -> dict[str, Any]:
        """Read bounded sections of a document within `person`'s allowed scope."""
        allowed = await self._readable_keys(person)
        bounded_max_chars = clamp_max_chars(max_chars)

        def _query() -> dict[str, Any]:
            return read_document(
                self._store,
                document_id=document_id,
                allowed_source_keys=allowed,
                start_locator=start_locator,
                end_locator=end_locator,
                max_chars=bounded_max_chars,
                char_offset=char_offset,
            )

        return await self._run_db(_query)

    async def outline(
        self,
        person: str,
        document_id: str,
        *,
        query: str | None = None,
    ) -> dict[str, Any]:
        """Return a document's unified section/chunk TOC and peer links within `person`'s scope."""
        allowed = await self._readable_keys(person)
        clean_query = (query or "").strip()

        def _query() -> dict[str, Any]:
            doc = self._store.get_document(document_id)
            if doc is None or doc.source_key not in allowed:
                raise DocumentNotFoundError(f"Document not found: {document_id}")
            expanded = expand_sections_for_reader(self._store.get_sections(document_id))
            company = self._store.get_company(doc.source_key)
            peer_docs = self._store.list_documents(
                {doc.source_key},
                source_key=doc.source_key,
                form_family=doc.form_family,
                limit=50,
            )
            prev_doc_id = find_previous_document_id(peer_docs, doc)
            outline_items = [
                {
                    "locator": s.locator,
                    "title": s.title,
                    "ordinal": s.ordinal,
                    "chars": len(s.markdown),
                    "table_count": count_markdown_tables(s.markdown),
                    "ocr_used": s.ocr_used,
                    "hit_count": count_query_hits(s.markdown, clean_query) if clean_query else 0,
                    "phrase_hits": count_phrase_hits(s.markdown, clean_query) if clean_query else 0,
                }
                for s in expanded
            ]
            return {
                "document": {
                    **doc.model_dump(),
                    "display_form_type": format_display_form_type(doc.form_type, str(doc.adapter)),
                    "transcript_origin": transcript_origin_for(doc.form_type, str(doc.form_family)),
                    "ticker": company.ticker if company else "",
                    "company_name": company.name if company else doc.source_key,
                    "prev_document_id": prev_doc_id,
                    "peer_documents": [
                        {
                            "document_id": p.document_id,
                            "filing_date": p.filing_date,
                            "period_end": p.period_end,
                            "display_form_type": format_display_form_type(
                                p.form_type, str(p.adapter)
                            ),
                        }
                        for p in peer_docs
                        if p.document_id != doc.document_id
                    ][:12],
                },
                "total_sections": len(outline_items),
                "total_chars": sum(item["chars"] for item in outline_items),
                "total_hits": sum(item["hit_count"] for item in outline_items),
                "outline": outline_items,
            }

        return await self._run_db(_query)

    async def diff(
        self,
        person: str,
        document_id: str,
        *,
        other_document_id: str | None = None,
        locator: str | None = None,
        changes_only: bool = True,
        format: Literal["hunks", "markdown"] = "hunks",
    ) -> dict[str, Any]:
        """Compute a word-level redline diff (or section-level overview when locator is omitted)."""
        allowed = await self._readable_keys(person)
        clean_loc = (locator or "").strip()

        def _query() -> dict[str, Any]:
            new_doc = self._store.get_document(document_id)
            if new_doc is None or new_doc.source_key not in allowed:
                raise DocumentNotFoundError(f"Document not found: {document_id}")

            target_old_id = (other_document_id or "").strip() or None
            if target_old_id is None:
                peer_docs = self._store.list_documents(
                    {new_doc.source_key},
                    source_key=new_doc.source_key,
                    form_family=new_doc.form_family,
                    limit=50,
                )
                target_old_id = find_previous_document_id(peer_docs, new_doc)
                if target_old_id is None:
                    raise DocumentNotFoundError(
                        f"No prior {new_doc.form_family.value} filing found to diff against {document_id}"
                    )

            old_doc = self._store.get_document(target_old_id)
            if old_doc is None or old_doc.source_key not in allowed:
                raise DocumentNotFoundError(f"Document not found: {target_old_id}")

            new_secs = expand_sections_for_reader(self._store.get_sections(document_id))
            old_secs = expand_sections_for_reader(self._store.get_sections(target_old_id))

            def _match_old(sec: Any) -> Any | None:
                return next(
                    (
                        s
                        for s in old_secs
                        if s.locator == sec.locator
                        or s.parent_locator == sec.parent_locator
                        or (s.title and s.title.lower() == sec.title.lower())
                    ),
                    None,
                )

            if not clean_loc:
                sections_overview: list[dict[str, Any]] = []
                total_added = 0
                total_removed = 0
                for sec in new_secs[:100]:
                    old_match = _match_old(sec)
                    old_md = old_match.markdown if old_match else ""
                    if old_md == sec.markdown:
                        added, removed = 0, 0
                    else:
                        dp = compute_section_diff(old_md, sec.markdown, changes_only=True)
                        added = int(dp["added_words"])
                        removed = int(dp["removed_words"])
                    total_added += added
                    total_removed += removed
                    changed = added > 0 or removed > 0 or old_match is None
                    if not changes_only or changed:
                        sections_overview.append(
                            {
                                "locator": sec.locator,
                                "title": sec.title,
                                "matched_old_locator": old_match.locator if old_match else None,
                                "added_words": added,
                                "removed_words": removed,
                                "changed": changed,
                            }
                        )
                return {
                    "mode": "overview",
                    "new_document_id": document_id,
                    "old_document_id": target_old_id,
                    "new_filing_date": new_doc.filing_date,
                    "old_filing_date": old_doc.filing_date,
                    "changes_only": changes_only,
                    "total_sections_compared": min(len(new_secs), 100),
                    "added_words": total_added,
                    "removed_words": total_removed,
                    "sections": sections_overview,
                }

            new_match = next(
                (s for s in new_secs if s.locator == clean_loc or s.parent_locator == clean_loc),
                None,
            )
            if new_match is None:
                raise DocumentNotFoundError(
                    f"Section locator '{clean_loc}' not found in {document_id}"
                )
            old_match = _match_old(new_match)
            diff_payload = compute_section_diff(
                old_match.markdown if old_match else "",
                new_match.markdown,
                changes_only=changes_only,
            )
            result: dict[str, Any] = {
                "mode": "section",
                "new_document_id": document_id,
                "old_document_id": target_old_id,
                "new_filing_date": new_doc.filing_date,
                "old_filing_date": old_doc.filing_date,
                "locator": new_match.locator,
                "matched_old_locator": old_match.locator if old_match else None,
                "changes_only": changes_only,
                "added_words": diff_payload["added_words"],
                "removed_words": diff_payload["removed_words"],
                "truncated": diff_payload["truncated"],
            }
            if format == "markdown":
                result["markdown_diff"] = render_diff_markdown(diff_payload)
            else:
                result["hunks"] = diff_payload["hunks"]
            return result

        return await self._run_db(_query)

    def _annual_bank_equity(
        self, sheet: dict[str, Any], documents: set[str]
    ) -> dict[str, dict[str, Any]]:
        from filings_library.financials import extract_bank_equity_bridge_from_bs_tree

        bridge = extract_bank_equity_bridge_from_bs_tree(sheet)
        for period, row in bridge.items():
            if row.get("unresolved_fixed_assets") is None or row.get("goodwill") is None:
                continue
            meta = sheet["period_meta"][period]
            doc_id = meta.get("document_id")
            if meta.get("form_type") != "ESEF" or doc_id not in documents:
                continue
            other = intangible_component(
                self._store.get_sections(doc_id),
                end=row["period_end"],
                currency=row["currency"],
                fixed_assets=row["unresolved_fixed_assets"],
            )
            if other is not None:
                row.pop("unresolved_fixed_assets")
                row["intangibles"] = row["goodwill"] + other
                row["tangible_book_value"] = row["book_value"] - row["intangibles"]
        return bridge

    def statements_sync(
        self,
        allowed: set[str],
        source_key: str,
        *,
        periodicity: PeriodicityKind = "annual",
        max_periods: int = 8,
        template: Literal["auto", "corporate", "bank"] = "auto",
        include_kpis: bool = True,
    ) -> dict[str, Any]:
        """Synchronous core for `statements()`; caller holds scope and DB lifecycle."""
        bounded_periods = max(1, min(int(max_periods), 24))
        raw_p = str(periodicity).strip().lower()
        norm_periodicity: PeriodicityKind = (
            "combined"
            if raw_p == "combined"
            else ("quarterly" if raw_p == "quarterly" else "annual")
        )
        resolved = self._resolve_identifier_sync(allowed, source_key)
        if resolved is None:
            raise DocumentNotFoundError(f"Company not found: {source_key}")
        company = self._store.get_company(resolved)
        meta = self._store.get_company_facts(resolved)
        stored_obs = self._store.list_financial_observations(resolved)
        degraded_stages: list[str] = []

        sec_obs: list[dict[str, Any]] = []
        accn_rows = self._store.conn.execute(
            """
            SELECT document_id, external_id, form_family, period_end
            FROM documents
            WHERE source_key = ?
              AND form_family IN ('annual_report', 'quarterly_report', 'interim_report', 'financial_statements')
            ORDER BY CASE WHEN filing_date = 'undated' THEN '' ELSE filing_date END DESC
            """,
            (resolved,),
        ).fetchall()
        doc_id_by_accn: dict[str, str] = {}
        esef_doc_by_ext: dict[str, str] = {}
        annual_doc_by_period_end: dict[str, str] = {}
        annual_doc_by_year: dict[int, str] = {}
        for r in accn_rows:
            ext = str(r["external_id"] or "")
            did = str(r["document_id"])
            doc_id_by_accn.setdefault(ext, did)
            if ":" in ext:
                doc_id_by_accn.setdefault(ext.split(":", 1)[0], did)
            if ext:
                esef_doc_by_ext.setdefault(ext, did)
            if str(r["form_family"] or "") == "annual_report":
                pe = str(r["period_end"] or "").strip()[:10]
                if pe:
                    annual_doc_by_period_end.setdefault(pe, did)
                    if pe[:4].isdigit():
                        annual_doc_by_year.setdefault(int(pe[:4]), did)

        if meta is not None:
            facts_sha = str(meta["facts_sha256"])
            if not self._cas.has(facts_sha):
                degraded_stages.append("facts_missing_cas")
            else:
                try:
                    facts_json = json.loads(self._cas.get_bytes(facts_sha).decode("utf-8"))
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Failed to decode company facts from CAS for %s (%s)", resolved, facts_sha
                    )
                    degraded_stages.append("facts_missing_cas")
                else:
                    sec_obs = extract_sec_observations(
                        facts_json,
                        source_key=resolved,
                        fy_end_month=company.fy_end_month if company else 12,
                        period_scheme=company.period_scheme if company else "calendar-q",
                        doc_id_by_accn=doc_id_by_accn,
                    )

        # When SEC companyfacts are freshly extracted from CAS, prefer them over previously
        # persisted `sec_xbrl` rows so legacy unlinked or TTM-polluted rows cannot shadow them.
        filtered_stored: list[dict[str, Any]] = []
        for obs in stored_obs:
            if sec_obs and obs.get("source_method") == "sec_xbrl":
                continue
            if (
                not str(obs.get("document_id") or "").strip()
                and obs.get("source_method") == "esef_json"
            ):
                loc = str(obs.get("locator") or "")
                fxo = loc.removeprefix("esef:") if loc.startswith("esef:") else ""
                pe = str(obs.get("period_end") or "").strip()[:10]
                fy = int(obs.get("fiscal_year") or 0)
                matched_doc = (
                    esef_doc_by_ext.get(fxo)
                    or annual_doc_by_period_end.get(pe)
                    or annual_doc_by_year.get(fy)
                )
                if matched_doc:
                    obs = {**obs, "document_id": matched_doc}
            filtered_stored.append(obs)

        from filings_library.databook_quality import qualify_observations, summarize_withheld
        from filings_library.release_receipts import read_receipts
        from filings_library.segment_sync import read_segments

        receipts = read_receipts(self._store, resolved)
        all_obs, withheld = qualify_observations([*filtered_stored, *sec_obs], receipts=receipts)
        if not all_obs:
            empty_payload: dict[str, Any] = {
                "source_key": resolved,
                "ticker": company.ticker if company else "",
                "name": company.name if company else resolved,
                "periodicity": norm_periodicity,
                "template": "corporate",
                "has_facts": False,
                "periods": [],
                "period_meta": {},
                "statements": {},
                "rows": [],
                "derived_rows": [],
                "checks": [],
            }
            if degraded_stages:
                empty_payload["degraded_stages"] = sorted(set(degraded_stages))
            return empty_payload

        from filings_library.financials import (
            detect_template_kind,
            extract_bank_equity_bridge_from_bs_tree,
            take_out_perpetual_capital,
            extract_bank_pnl_from_tree,
            restore_annual_equity_breakdown,
        )

        detected_template = detect_template_kind(all_obs)
        tmpl_override = template
        if tmpl_override == "auto":
            if detected_template == "bank":
                tmpl_override = "bank"
            else:
                saved_map = self._store.get_financial_mapping(resolved, "databook_xlsx")
                if saved_map and saved_map.get("template_kind") in ("bank", "corporate"):
                    tmpl_override = saved_map["template_kind"]

        eff_template = (
            tmpl_override if tmpl_override in ("bank", "corporate") else detected_template
        )
        bank_bs_bridge: dict[str, dict[str, Any]] | None = None
        if eff_template == "bank":
            try:
                from filings_library.statement_stitcher import stitch_as_reported_statement

                meta_rows = self._store.list_filing_statement_trees(resolved, limit=24)
                trees: list[dict[str, Any]] = []
                for mr in meta_rows:
                    sha = str(mr.get("tree_sha256") or "")
                    if not sha or not self._cas.has(sha):
                        degraded_stages.append("statement_tree_missing_cas")
                        continue
                    try:
                        trees.append(json.loads(self._cas.get_bytes(sha).decode("utf-8")))
                    except Exception:
                        degraded_stages.append("statement_tree_decode")
                        continue
                if trees:
                    bs_annual = stitch_as_reported_statement(
                        trees,
                        statement="bs",
                        periodicity="annual",
                        fy_end_month=company.fy_end_month if company else 12,
                        period_scheme=company.period_scheme if company else "calendar-q",
                        max_periods=8,
                    )
                    documents = {str(m["document_id"]) for m in meta_rows}
                    bank_bs_bridge = self._annual_bank_equity(bs_annual, documents)
                    # A very wide workbook can win on cell count even when its FY
                    # comparator omits instruments broken out in the annual report.
                    reports = [t for t in trees if t.get("source_method") != "databook_xlsx"]
                    if reports and len(reports) < len(trees):
                        annual_reports = stitch_as_reported_statement(
                            reports,
                            statement="bs",
                            periodicity="annual",
                            fy_end_month=company.fy_end_month if company else 12,
                            period_scheme=company.period_scheme if company else "calendar-q",
                            max_periods=8,
                        )
                        bank_bs_bridge = restore_annual_equity_breakdown(
                            bank_bs_bridge, self._annual_bank_equity(annual_reports, documents)
                        )
                    bs_quarterly = stitch_as_reported_statement(
                        trees,
                        statement="bs",
                        periodicity="quarterly",
                        fy_end_month=company.fy_end_month if company else 12,
                        period_scheme=company.period_scheme if company else "calendar-q",
                        max_periods=16,
                    )
                    quarterly_bridge = extract_bank_equity_bridge_from_bs_tree(bs_quarterly)
                    for pkey, bval in quarterly_bridge.items():
                        bank_bs_bridge.setdefault(pkey, bval)
                    # Filter out mislabelled bank EBIT rows (e.g. ProfitLossFromOperatingActivities
                    # or databook 'operating result') from operating_income so true Revenue / NBI wins.
                    _bogus_bank_opinc_tokens = (
                        "profitlossfromoperatingactivities",
                        "operating_profit_loss",
                        ":operating result",
                        "groupe - en:operating income",
                    )
                    _partial_bank_opex_tokens = (
                        "generalandadministrativeexpense",
                        "administrativeexpense",
                    )
                    all_obs = [
                        o
                        for o in all_obs
                        if not (
                            str(o.get("metric_key") or "") == "operating_income"
                            and any(
                                tok in str(o.get("concept") or "").lower()
                                for tok in _bogus_bank_opinc_tokens
                            )
                        )
                        and not (
                            str(o.get("metric_key") or "") == "operating_expenses"
                            and any(
                                str(o.get("concept") or "").split(":")[-1].lower() == tok
                                for tok in _partial_bank_opex_tokens
                            )
                        )
                    ]
                    existing_pnl_slots = {
                        (
                            str(o.get("metric_key") or ""),
                            int(o.get("fiscal_year") or 0),
                            str(o.get("fiscal_period") or "").upper(),
                            str(o.get("duration") or ""),
                        )
                        for o in all_obs
                        if str(o.get("statement") or "") in ("pnl", "income")
                    }
                    pnl_annual = stitch_as_reported_statement(
                        trees,
                        statement="pnl",
                        periodicity="annual",
                        fy_end_month=company.fy_end_month if company else 12,
                        period_scheme=company.period_scheme if company else "calendar-q",
                        max_periods=8,
                    )
                    pnl_quarterly = stitch_as_reported_statement(
                        trees,
                        statement="pnl",
                        periodicity="quarterly",
                        fy_end_month=company.fy_end_month if company else 12,
                        period_scheme=company.period_scheme if company else "calendar-q",
                        max_periods=16,
                    )
                    fallback_obs: list[dict[str, Any]] = []
                    for tree_payload in (pnl_annual, pnl_quarterly):
                        for obs in extract_bank_pnl_from_tree(tree_payload, source_key=resolved):
                            slot = (
                                str(obs["metric_key"]),
                                int(obs["fiscal_year"]),
                                str(obs["fiscal_period"]).upper(),
                                str(obs["duration"]),
                            )
                            if slot not in existing_pnl_slots:
                                existing_pnl_slots.add(slot)
                                fallback_obs.append(obs)
                    if fallback_obs:
                        all_obs, rejected = qualify_observations(
                            [*all_obs, *fallback_obs], receipts=receipts
                        )
                        withheld.extend(rejected)
                    # Classify disclosure bases after the last qualification pass so
                    # adding income lines cannot change the capital arithmetic checks.
                    if (
                        company
                        and company.fy_end_month == 12
                        and company.period_scheme == "calendar-q"
                    ):
                        from filings_library.bank_disclosures import supplement_bank_statements

                        supplement_bank_statements(
                            self._store,
                            resolved,
                            bank_bs_bridge,
                            bs_quarterly.get("period_meta", {}),
                            trees,
                            all_obs,
                        )
                    # Whatever went wrong before: equity in other units than the tagged balance
                    # sheet total never reaches a valuation.
                    assets = self._store.tagged_total_assets(resolved)
                    largest = max(assets.values(), default=None)
                    bank_bs_bridge = {
                        pkey: bval
                        for pkey, bval in bank_bs_bridge.items()
                        if (total := assets.get(str(bval.get("period_end") or ""), largest)) is None
                        or 0.001 * total < float(bval["book_value"]) < total
                    }
                    take_out_perpetual_capital(
                        bank_bs_bridge, self._store.tagged_perpetual_capital(resolved)
                    )
            except Exception:
                logging.getLogger(__name__).exception("Bank equity unavailable for %s", resolved)
                degraded_stages.append("bank_tree_enrichment")
                bank_bs_bridge = None

        ordinary_income = None
        if eff_template == "bank":
            today = date.today().isoformat()
            # A misdated future filing cannot displace a completed accounting period.
            all_obs = [o for o in all_obs if str(o.get("period_end") or "") <= today]
            if bank_bs_bridge:
                bank_bs_bridge = {
                    k: b
                    for k, b in bank_bs_bridge.items()
                    if str(b.get("period_end") or "") <= today
                }
        if (
            bank_bs_bridge
            and company
            and company.fy_end_month == 12
            and company.period_scheme == "calendar-q"
        ):
            from filings_library.supplemental_income import supplementary_income
            from filings_library.workbook_income import workbook_income
            from filings_library.interim_income import interim_income

            latest = max(bank_bs_bridge.values(), key=lambda b: str(b.get("period_end") or ""))
            currency = str(latest.get("currency") or "")
            end = max(
                [
                    str(latest.get("period_end") or ""),
                    *(
                        str(o.get("period_end") or "")
                        for o in all_obs
                        if o["metric_key"]
                        in (
                            "net_income",
                            "stockholders_equity",
                            "total_assets",
                            "net_interest_income",
                        )
                        and o.get("currency") == currency
                    ),
                ]
            )
            if (
                currency
                and len(end) == 10
                and end[:4].isdigit()
                and end[4:] in ("-03-31", "-06-30", "-09-30")
                and end <= date.today().isoformat()
            ):
                ordinary_income = workbook_income(self._store, resolved, end, currency)
                if ordinary_income is None:
                    ordinary_income = interim_income(self._store, resolved, end, currency, all_obs)
                ordinary_income = supplementary_income(
                    self._store, resolved, end, currency, bank_bs_bridge, ordinary_income
                )

        stmts = build_financial_statements(
            all_obs,
            periodicity=norm_periodicity,
            template=tmpl_override,
            include_kpis=include_kpis,
            max_periods=bounded_periods,
            bank_bs_bridge=bank_bs_bridge,
            ordinary_income=ordinary_income,
        )
        inputs = stmts.get("valuation_inputs")
        if inputs and inputs.get("template") == "bank":
            from filings_library.bank_capital import prudential_inputs, reconcile_capital_rows

            prudential_inputs(self._store, resolved, inputs)
            if inputs.get("cet1_mda_headroom_bps") is not None and not inputs.get(
                "cet1_mda_evidence"
            ):
                inputs["cet1_mda_evidence"] = dict(
                    method="calculated",
                    cet1_only=True,
                    detail="CET1 less requirement only. Other capital tiers have not been reconciled.",
                )
            reconcile_capital_rows(stmts)
        payload: dict[str, Any] = {
            "source_key": resolved,
            "ticker": company.ticker if company else "",
            "name": company.name if company else resolved,
            "cik": int(meta["cik"]) if meta is not None and meta.get("cik") is not None else None,
            "fetched_at": str(meta["fetched_at"]) if meta is not None else "",
            "periodicity": norm_periodicity,
            "has_facts": True,
            **stmts,
            "withheld": summarize_withheld(withheld),
            "segments": read_segments(
                self._store,
                self._cas,
                resolved,
                periodicity=norm_periodicity,
                max_periods=bounded_periods,
            ),
        }
        if degraded_stages:
            payload["degraded_stages"] = sorted(set(degraded_stages))
        return payload

    def _releases_after(self, source_key: str, period_end: str) -> list[dict[str, str]]:
        """The issuer's results releases of the weeks after a quarter's end, first one first.

        The newest one usually comes through the calendar, hours before the SEC index is read.
        """
        rows = self._store.conn.execute(
            """
            SELECT document_id FROM documents
            WHERE source_key = ? AND form_family = 'results_release'
              AND filing_date > ? AND filing_date <= date(?, '+75 days')
            ORDER BY filing_date, source_url LIKE 'https://www.sec.gov/%' DESC, document_id LIMIT 6
            """,
            (source_key, period_end, period_end),
        ).fetchall()
        return [
            {
                "document_id": str(r["document_id"]),
                "text": "\n".join(
                    s.markdown or "" for s in self._store.get_sections(str(r["document_id"]))
                ),
            }
            for r in rows
        ]

    def latest_results_sync(self, allowed: set[str], source_key: str) -> dict[str, Any] | None:
        """Newest interim result against the year before; caller holds scope and DB lifecycle.

        An extra on top of other answers: when it cannot be built, those answers still stand.
        """
        try:
            summary = summarize_results(
                self.statements_sync(allowed, source_key, periodicity="quarterly", max_periods=8)
            )
            if summary is not None:
                resolved = self._resolve_identifier_sync(allowed, source_key)
                add_guidance(summary, lambda end: self._releases_after(str(resolved), end))
            return summary
        except Exception:
            logging.getLogger(__name__).exception("latest results unavailable for %s", source_key)
            return None

    async def statements(
        self,
        person: str,
        source_key: str,
        *,
        periodicity: PeriodicityKind = "annual",
        max_periods: int = 8,
        template: Literal["auto", "corporate", "bank"] = "auto",
        include_kpis: bool = True,
        include_latest_results: bool = False,
    ) -> dict[str, Any]:
        """Return standardized multi-tier financial statements, KPIs, and tie-out checks for one issuer."""
        allowed = await self._readable_keys(person)

        def _query() -> dict[str, Any]:
            payload = self.statements_sync(
                allowed,
                source_key,
                periodicity=periodicity,
                max_periods=max_periods,
                template=template,
                include_kpis=include_kpis,
            )
            if include_latest_results:
                payload["latest_results"] = self.latest_results_sync(allowed, source_key)
            return payload

        return await self._run_db(_query)

    def compute_bank_line_sync(self, source_key: str) -> dict[str, Any] | None:
        """Strict bank comparison inputs; raises on calculation or degraded-stage errors."""
        stmts = self.statements_sync(
            {source_key}, source_key, periodicity="combined", max_periods=8
        )
        degraded = stmts.get("degraded_stages")
        if degraded:
            raise RuntimeError(f"degraded bank statements for {source_key}: {','.join(degraded)}")
        return bank_line(stmts)

    def bank_line_sync(self, source_key: str) -> dict[str, Any] | None:
        """One company's inputs for the bank comparison; `None` when it is no bank or has no figures."""
        try:
            return self.compute_bank_line_sync(source_key)
        except Exception:
            logging.getLogger(__name__).exception("bank comparison unavailable for %s", source_key)
            return None

    async def bank_comparison_report(self, person: str) -> dict[str, Any]:
        """Comparison inputs of followed and peer banks plus scope-split incomplete keys."""
        readable = await self._readable_keys(person)

        def _query() -> dict[str, Any]:
            lines, incomplete = bank_lines_checked(
                self._store, readable, self.compute_bank_line_sync
            )
            banks = [
                {**line, "followed": line["source_key"] in readable.followed} for line in lines
            ]
            incomplete_followed = sorted(k for k in incomplete if k in readable.followed)
            incomplete_peers = sorted(k for k in incomplete if k not in readable.followed)
            incomplete_keys = sorted(set(incomplete_followed) | set(incomplete_peers))
            return {
                "banks": banks,
                "incomplete_followed": incomplete_followed,
                "incomplete_peers": incomplete_peers,
                "incomplete_keys": incomplete_keys,
            }

        return await self._run_db(_query)

    async def bank_comparison(self, person: str) -> list[dict[str, Any]]:
        """Comparison inputs of every bank `person` follows and of every peer, marked which is which."""
        report = await self.bank_comparison_report(person)
        return list(report["banks"])

    async def export_financials_xlsx(
        self,
        person: str,
        source_key: str,
        *,
        periodicity: PeriodicityKind = "combined",
        template: Literal["auto", "corporate", "bank"] = "auto",
        max_periods: int | None = None,
        public_base_url: str | None = None,
    ) -> tuple[str, bytes]:
        """Build a 3-tab `.xlsx` workbook (`Statements`, `Checks`, `Lineage`) for one authorized issuer."""
        effective_periods = (
            max_periods if max_periods is not None else (20 if periodicity == "quarterly" else 12)
        )
        payload = await self.statements(
            person,
            source_key,
            periodicity=periodicity,
            template=template,
            max_periods=effective_periods,
        )
        ticker = str(payload.get("ticker") or payload.get("source_key") or "company")
        safe_slug = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in ticker)
        filename = f"{safe_slug}_financials_{periodicity}.xlsx"
        xlsx_bytes = build_financials_xlsx(
            str(payload.get("name") or source_key),
            ticker,
            payload,
            public_base_url=public_base_url,
        )
        return filename, xlsx_bytes

    async def as_reported_statements(
        self,
        person: str,
        source_key: str,
        *,
        statement: Literal["pnl", "bs", "cf", "segments"] = "pnl",
        periodicity: Literal["annual", "quarterly", "interim"] = "annual",
        cf_mode: Literal["ytd", "standalone"] = "ytd",
        max_periods: int = 8,
        include_latest_results: bool = False,
    ) -> dict[str, Any]:
        """Return multi-period As-Reported SEC financial statements with `_cal.xml` tie-outs."""
        from filings_library.segment_sync import read_segments
        from filings_library.statement_stitcher import stitch_as_reported_statement

        allowed = await self._readable_keys(person)
        bounded_periods = max(1, min(int(max_periods), 24))

        def _query() -> dict[str, Any]:
            resolved = self._resolve_identifier_sync(allowed, source_key)
            if resolved is None:
                raise DocumentNotFoundError(f"Company not found: {source_key}")
            company = self._store.get_company(resolved)
            meta_rows = self._store.list_filing_statement_trees(resolved, limit=40)
            trees: list[dict[str, Any]] = []
            for mr in meta_rows:
                sha = str(mr.get("tree_sha256") or "")
                if sha and self._cas.has(sha):
                    try:
                        trees.append(json.loads(self._cas.get_bytes(sha).decode("utf-8")))
                    except Exception:
                        continue
            segments = read_segments(
                self._store,
                self._cas,
                resolved,
                periodicity=periodicity,
                max_periods=bounded_periods,
            )
            stitched = stitch_as_reported_statement(
                trees,
                statement="pnl" if statement == "segments" else statement,
                periodicity=periodicity,
                cf_mode=cf_mode,
                fy_end_month=company.fy_end_month if company else 12,
                period_scheme=company.period_scheme if company else "calendar-q",
                max_periods=bounded_periods,
            )
            return {
                "source_key": resolved,
                "ticker": company.ticker if company else "",
                "name": company.name if company else resolved,
                **stitched,
                "has_segments": segments["available"],
                **({"segments": segments} if statement == "segments" else {}),
                **(
                    {"latest_results": self.latest_results_sync(allowed, resolved)}
                    if include_latest_results
                    else {}
                ),
            }

        return await self._run_db(_query)

    async def export_as_reported_xlsx(
        self,
        person: str,
        source_key: str,
        *,
        periodicity: Literal["annual", "quarterly", "interim"] = "annual",
        cf_mode: Literal["ytd", "standalone"] = "ytd",
        max_periods: int | None = None,
        public_base_url: str | None = None,
    ) -> tuple[str, bytes]:
        """Build a multi-tab As-Reported `.xlsx` workbook (`Income Statement`, `Balance Sheet`, `Cash Flow`, `Tie-Out Checks`)."""
        from filings_library.xlsx_export import build_as_reported_xlsx

        effective_periods = (
            max_periods if max_periods is not None else (20 if periodicity == "quarterly" else 10)
        )
        by_stmt: dict[str, dict[str, Any]] = {}
        ticker = source_key
        name = source_key
        for sk in ("pnl", "bs", "cf"):
            payload = await self.as_reported_statements(
                person,
                source_key,
                statement=sk,  # type: ignore[arg-type]
                periodicity=periodicity,
                cf_mode=cf_mode,
                max_periods=effective_periods,
            )
            by_stmt[sk] = payload
            ticker = str(payload.get("ticker") or payload.get("source_key") or ticker)
            name = str(payload.get("name") or name)
        safe_slug = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in ticker)
        filename = f"{safe_slug}_as_reported_{periodicity}.xlsx"
        return filename, build_as_reported_xlsx(
            name, ticker, by_stmt, public_base_url=public_base_url
        )

    async def facts(
        self,
        person: str,
        concepts: Sequence[str] | None = None,
        *,
        concept_search: str | None = None,
        source_keys: Sequence[str] | None = None,
        periods: Sequence[str] | None = None,
        forms: Sequence[str] | None = None,
        limit_per_company: int = 8,
    ) -> list[dict[str, Any]]:
        """Query cached SEC XBRL `companyfacts` (or discover concepts) across `person`'s allowed companies."""
        allowed = await (
            self._allowed_keys(person) if source_keys is None else self._readable_keys(person)
        )
        clean_search = (concept_search or "").strip()
        if not concepts and not clean_search:
            return []
        bounded_limit = clamp_limit_per_company(limit_per_company)

        def _query() -> list[dict[str, Any]]:
            if source_keys is not None:
                resolved_set: set[str] = set()
                for raw_key in source_keys:
                    rk = self._resolve_identifier_sync(allowed, raw_key)
                    if rk is not None:
                        resolved_set.add(rk)
                target_keys = sorted(resolved_set)
            else:
                target_keys = sorted(allowed)

            if not target_keys:
                return []

            results: list[dict[str, Any]] = []
            for sk in target_keys:
                meta = self._store.get_company_facts(sk)
                if meta is None:
                    continue
                facts_sha = str(meta["facts_sha256"])
                if not self._cas.has(facts_sha):
                    continue
                raw_bytes = self._cas.get_bytes(facts_sha)
                facts_json = json.loads(raw_bytes.decode("utf-8"))
                company = self._store.get_company(sk)
                if clean_search:
                    matched = search_concepts(facts_json, clean_search, limit=bounded_limit)
                else:
                    matched = query_facts(
                        facts_json,
                        concepts or (),
                        periods=periods,
                        forms=forms,
                        limit_per_concept=bounded_limit,
                        aliases=STANDARD_METRIC_ALIASES,
                    )
                for row in matched:
                    enriched = dict(row)
                    enriched["source_key"] = sk
                    enriched["ticker"] = company.ticker if company else ""
                    enriched["company_name"] = company.name if company else ""
                    enriched["cik"] = int(meta["cik"])
                    results.append(enriched)
            return results

        return await self._run_db(_query)

    async def status(
        self,
        person: str,
        *,
        detail: Literal["summary", "full"] = "full",
        source_key: str | None = None,
        peers: bool = False,
    ) -> dict[str, Any]:
        """Return a coverage report for the companies `person` follows, one company, or the peers.

        Never exposes corpus-wide totals or which companies other people follow.
        """
        readable = await self._readable_keys(person)
        allowed: set[str] = readable
        if source_key is None:
            allowed = readable - readable.followed if peers else readable.followed

        def _query() -> dict[str, Any]:
            if source_key is not None:
                resolved = self._resolve_identifier_sync(allowed, source_key)
                if resolved is None:
                    raise DocumentNotFoundError(f"Company not found: {source_key}")
                companies = self._store.list_companies({resolved})
            else:
                companies = self._store.list_companies(allowed)
            bank_source_keys = {
                str(r["source_key"])
                for r in self._store.conn.execute(
                    """
                    SELECT DISTINCT source_key FROM financial_mappings WHERE template_kind = 'bank'
                    UNION
                    SELECT DISTINCT source_key FROM financial_observations
                    WHERE metric_key IN (
                        'net_interest_income', 'cet1_ratio', 'rwa', 'customer_deposits', 'loan_loss_provisions'
                    )
                    """
                ).fetchall()
            }
            issuer_reports: list[dict[str, Any]] = []
            for company in companies:
                sk = company.source_key
                family_rows = self._store.conn.execute(
                    """
                    SELECT form_family, COUNT(*) AS cnt
                    FROM documents
                    WHERE source_key = ?
                    GROUP BY form_family
                    ORDER BY form_family ASC
                    """,
                    (sk,),
                ).fetchall()
                counts_by_family = {str(r["form_family"]): int(r["cnt"]) for r in family_rows}
                doc_count = sum(counts_by_family.values())

                adapter_rows = self._store.conn.execute(
                    """
                    SELECT DISTINCT adapter
                    FROM documents
                    WHERE source_key = ?
                    ORDER BY adapter ASC
                    """,
                    (sk,),
                ).fetchall()
                adapters = [str(r["adapter"]) for r in adapter_rows]

                non_webcast_count = sum(
                    cnt for fam, cnt in counts_by_family.items() if fam != str(FormFamily.WEBCAST)
                )
                if non_webcast_count > 0:
                    latest_row = self._store.conn.execute(
                        """
                        SELECT MAX(filing_date) AS latest
                        FROM documents
                        WHERE source_key = ?
                          AND filing_date != 'undated'
                          AND form_family != 'webcast'
                        """,
                        (sk,),
                    ).fetchone()
                else:
                    latest_row = self._store.conn.execute(
                        """
                        SELECT MAX(filing_date) AS latest
                        FROM documents
                        WHERE source_key = ? AND filing_date != 'undated'
                        """,
                        (sk,),
                    ).fetchone()
                if latest_row is not None and latest_row["latest"] is not None:
                    latest_filing_date: str | None = str(latest_row["latest"])
                elif doc_count > 0:
                    latest_filing_date = "undated"
                else:
                    latest_filing_date = None

                obs_methods = {
                    str(r["source_method"])
                    for r in self._store.conn.execute(
                        "SELECT DISTINCT source_method FROM financial_observations WHERE source_key = ?",
                        (sk,),
                    ).fetchall()
                    if r["source_method"]
                }
                has_facts = bool(obs_methods)
                has_sec_facts = False
                if not has_facts or not (obs_methods & {"sec_xbrl", "esef_json"}):
                    facts_meta = self._store.get_company_facts(sk)
                    if facts_meta is not None:
                        fsha = str(facts_meta["facts_sha256"])
                        if self._cas.has(fsha):
                            try:
                                facts_json = json.loads(self._cas.get_bytes(fsha).decode("utf-8"))
                                has_sec_facts = bool(companyfacts_financial_accessions(facts_json))
                            except Exception:
                                has_sec_facts = False
                if not has_facts:
                    has_facts = has_sec_facts

                has_as_reported = self._store.has_statement_trees(sk)
                financials_source: str | None = None
                if has_sec_facts or (obs_methods & {"sec_xbrl", "esef_json"}):
                    financials_source = "xbrl"
                elif "databook_xlsx" in obs_methods:
                    financials_source = "databook"
                else:
                    has_pdf_tree = "pdf_tree" in obs_methods
                    if not has_pdf_tree and has_as_reported:
                        tree_rows = self._store.conn.execute(
                            "SELECT tree_sha256 FROM filing_statement_trees WHERE source_key = ? ORDER BY period_end DESC, filing_date DESC LIMIT 20",
                            (sk,),
                        ).fetchall()
                        for tr in tree_rows:
                            tsha = str(tr["tree_sha256"] or "")
                            if tsha and self._cas.has(tsha):
                                try:
                                    if (
                                        json.loads(self._cas.get_bytes(tsha).decode("utf-8")).get(
                                            "source_method"
                                        )
                                        == "pdf_layout"
                                    ):
                                        has_pdf_tree = True
                                        break
                                except Exception:
                                    pass
                    if has_pdf_tree:
                        financials_source = "pdf"
                    elif "html_tree" in obs_methods or has_as_reported:
                        financials_source = "html"
                webcast_rows = self._store.conn.execute(
                    """
                    SELECT source_url
                    FROM documents
                    WHERE source_key = ? AND form_family = 'webcast'
                    """,
                    (sk,),
                ).fetchall()
                webcast_urls = [str(r["source_url"]) for r in webcast_rows if r["source_url"]]
                pack = compute_pack_coverage(
                    counts_by_family,
                    adapters=adapters,
                    webcast_urls=webcast_urls,
                )
                from filings_library.periods import reconcile_issuer_periods

                doc_cols = {
                    str(r["name"])
                    for r in self._store.conn.execute("PRAGMA table_info(documents)").fetchall()
                }
                fp_select = (
                    "fiscal_period" if "fiscal_period" in doc_cols else "NULL AS fiscal_period"
                )
                period_doc_rows = self._store.conn.execute(
                    f"""
                    SELECT form_family, filing_date, period_end, title, {fp_select}
                    FROM documents
                    WHERE source_key = ?
                    """,
                    (sk,),
                ).fetchall()
                period_coverage = reconcile_issuer_periods(
                    [dict(r) for r in period_doc_rows],
                    fy_end_month=company.fy_end_month,
                    period_scheme=company.period_scheme,
                )
                reported_period_coverage = (
                    {
                        "expected_count": period_coverage["expected_count"],
                        "complete_count": period_coverage["complete_count"],
                        "overdue_count": period_coverage["overdue_count"],
                        "overdue_missing": period_coverage["overdue_missing"],
                        "unmatched_periodic_docs": period_coverage["unmatched_periodic_docs"],
                    }
                    if detail == "summary"
                    else period_coverage
                )

                issuer_reports.append(
                    {
                        "source_key": sk,
                        "ticker": company.ticker,
                        "exchange": company.exchange,
                        "name": company.name,
                        "document_count": doc_count,
                        "counts_by_form_family": counts_by_family,
                        "adapters": adapters,
                        "latest_filing_date": latest_filing_date,
                        "has_company_facts": has_facts,
                        "has_as_reported": has_as_reported,
                        "template": "bank" if sk in bank_source_keys else "corporate",
                        "financials_source": financials_source,
                        "period_scheme": company.period_scheme,
                        "pack_coverage": pack,
                        "period_coverage": reported_period_coverage,
                        "webcast_vendors": pack["webcast_vendors"],
                    }
                )

            agg_vendors: dict[str, int] = {}
            for rep in issuer_reports:
                for vendor, cnt in rep["webcast_vendors"].items():
                    agg_vendors[vendor] = agg_vendors.get(vendor, 0) + int(cnt)
            coverage_summary = {
                "companies_with_transcript": sum(
                    1 for rep in issuer_reports if rep["pack_coverage"]["slots"]["transcript"]
                ),
                "companies_with_webcast": sum(
                    1 for rep in issuer_reports if rep["pack_coverage"]["slots"]["webcast"]
                ),
                "companies_with_presentation": sum(
                    1 for rep in issuer_reports if rep["pack_coverage"]["slots"]["presentation"]
                ),
                "companies_missing_ir_assets": [
                    rep["source_key"]
                    for rep in issuer_reports
                    if not rep["pack_coverage"]["has_ir_assets"]
                ],
                "total_overdue_periods": sum(
                    int(rep["period_coverage"]["overdue_count"]) for rep in issuer_reports
                ),
                "companies_with_overdue_periods": [
                    rep["source_key"]
                    for rep in issuer_reports
                    if int(rep["period_coverage"]["overdue_count"]) > 0
                ],
                "webcast_vendors": dict(sorted(agg_vendors.items())),
            }

            return {
                "person": person,
                "company_count": len(issuer_reports),
                "coverage_summary": coverage_summary,
                "companies": issuer_reports,
            }

        return await self._run_db(_query)

    async def get_company_capital_returns(
        self,
        subject: str,
        source_key: str,
    ) -> dict[str, Any]:
        """Return dividend declarations, buyback events, and active buybacks for one authorized issuer."""
        allowed = await self._readable_keys(subject)

        def _query() -> dict[str, Any]:
            resolved = self._resolve_identifier_sync(allowed, source_key)
            if resolved is None:
                raise DocumentNotFoundError(f"Company not found: {source_key}")
            dividends = self._store.list_dividend_declarations([resolved])
            buybacks = self._store.list_buyback_events([resolved])
            active_buybacks = derive_active_buybacks(buybacks)
            return {
                "source_key": resolved,
                "dividends": dividends,
                "buybacks": buybacks,
                "active_buybacks": active_buybacks,
            }

        return await self._run_db(_query)

    async def list_capital_returns_summary(
        self,
        subject: str,
    ) -> dict[str, dict[str, Any]]:
        """Return per-source active buybacks and next upcoming dividend for `subject`'s scope."""
        allowed = await self._allowed_keys(subject)

        def _query() -> dict[str, dict[str, Any]]:
            if not allowed:
                return {}
            keys = sorted(allowed)
            today_iso = date.today().isoformat()
            dividends = self._store.list_dividend_declarations(keys, limit=1000)
            buybacks = self._store.list_buyback_events(keys, limit=1000)
            active_buybacks = derive_active_buybacks(buybacks)

            active_by_source: dict[str, list[dict[str, Any]]] = {}
            for bb in active_buybacks:
                sk = str(bb.get("source_key") or "")
                if sk:
                    active_by_source.setdefault(sk, []).append(bb)

            next_div_by_source: dict[str, dict[str, Any]] = {}
            upcoming_divs = [
                d
                for d in dividends
                if str(
                    d.get("ex_date")
                    or d.get("record_date")
                    or d.get("pay_date")
                    or d.get("dedupe_date")
                    or ""
                )
                >= today_iso
                or (d.get("pay_date") and str(d["pay_date"]) >= today_iso)
            ]
            upcoming_divs.sort(key=lambda d: str(d.get("dedupe_date") or "9999-12-31"))
            for d in upcoming_divs:
                sk = str(d.get("source_key") or "")
                if sk and sk not in next_div_by_source:
                    next_div_by_source[sk] = d

            summary: dict[str, dict[str, Any]] = {}
            for sk in sorted(set(active_by_source) | set(next_div_by_source)):
                summary[sk] = {
                    "active_buybacks": active_by_source.get(sk, []),
                    "next_dividend": next_div_by_source.get(sk),
                }
            return summary

        return await self._run_db(_query)
