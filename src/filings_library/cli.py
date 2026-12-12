"""Command-line interface (`filings-library`) for sync, query, export, and servers."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import uvicorn

from filings_library.cas import ContentAddressedStore
from filings_library.extractor.app import ExtractorClient, create_extractor_app
from filings_library.mcp_server import create_http_app
from filings_library.service import (
    AllCompaniesScopeResolver,
    FilingsService,
    ScopeResolver,
    TargetsScopeResolver,
)
from filings_library.store import DEFAULT_GLOBAL_CAP_BYTES, FilingsStore
from filings_library.targets_client import LibraryTargetsClient
from filings_library.worker import (
    DEFAULT_PER_ISSUER_CAP_BYTES,
    DEFAULT_PER_ISSUER_MAX_DOCS,
    SyncConfig,
    export_markdown,
    sync_once,
)

DEFAULT_DATA_DIR = "data"
DB_FILENAME = "filings.sqlite3"


def _open_store_and_cas(data_dir: Path | str) -> tuple[FilingsStore, ContentAddressedStore]:
    root = Path(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    store = FilingsStore(root / DB_FILENAME)
    cas = ContentAddressedStore(root)
    return store, cas


def _build_targets_client(args: argparse.Namespace) -> LibraryTargetsClient:
    targets_url = getattr(args, "targets_url", None) or os.environ.get("FILINGS_TARGETS_URL", "")
    if not targets_url:
        raise ValueError(
            "Targets hub URL is required (pass --targets-url or set FILINGS_TARGETS_URL)"
        )
    token = getattr(args, "targets_token", None) or os.environ.get("FILINGS_TARGETS_TOKEN")
    token_file = getattr(args, "targets_token_file", None) or os.environ.get(
        "FILINGS_TARGETS_TOKEN_FILE"
    )
    return LibraryTargetsClient(
        base_url=targets_url,
        token=token,
        token_file=token_file,
    )


def _build_scope_resolver(
    args: argparse.Namespace, store: FilingsStore
) -> tuple[ScopeResolver, str]:
    if getattr(args, "all", False):
        return AllCompaniesScopeResolver(store), "__all__"
    person = getattr(args, "person", None)
    if not person:
        raise ValueError("Specify --person ID or --all")
    return TargetsScopeResolver(_build_targets_client(args)), str(person)


def _add_common_data_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("FILINGS_DATA_DIR", DEFAULT_DATA_DIR),
        help="Directory containing filings.sqlite3 and objects/sha256 CAS",
    )


def _add_targets_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--targets-url",
        default=None,
        help="Base URL of targets hub (env: FILINGS_TARGETS_URL)",
    )
    parser.add_argument(
        "--targets-token",
        default=None,
        help="Bearer token for targets hub (env: FILINGS_TARGETS_TOKEN)",
    )
    parser.add_argument(
        "--targets-token-file",
        default=None,
        help="Path to 0600 bearer token file (env: FILINGS_TARGETS_TOKEN_FILE)",
    )


def _add_scope_args(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--person", help="Person/subject identifier scoped via targets hub")
    group.add_argument(
        "--all",
        action="store_true",
        help="Local operator mode across all companies in the local store",
    )
    _add_targets_args(parser)


def _print_output(data: Any, *, as_json: bool, text_formatter: Any = None) -> None:
    if as_json:
        print(json.dumps(data, indent=2, sort_keys=True))
    elif text_formatter is not None:
        print(text_formatter(data))
    else:
        print(json.dumps(data, indent=2, sort_keys=True))


def _format_search(hits: list[dict[str, Any]]) -> str:
    if not hits:
        return "No matching filings found."
    lines: list[str] = []
    for hit in hits:
        lines.append(
            f"[{hit['score']:.3f}] {hit['source_key']} {hit['form_type']} "
            f"({hit['filing_date']}) {hit['document_id']}#{hit['locator']}"
        )
        if hit.get("snippet"):
            lines.append(f"  {hit['snippet']}")
    return "\n".join(lines)


def _format_read(payload: dict[str, Any]) -> str:
    doc = payload["document"]
    lines = [
        f"# {doc['title']} ({doc['source_key']} {doc['form_type']} {doc['filing_date']})",
        f"document_id: {doc['document_id']} | truncated: {payload['truncated']}",
        "",
    ]
    for sec in payload["sections"]:
        lines.append(f"## [{sec['locator']}] {sec['title']}")
        lines.append(sec["markdown"])
        lines.append("")
    return "\n".join(lines).rstrip()


def _format_facts(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "No matching XBRL facts found."
    lines: list[str] = []
    for r in rows:
        lines.append(
            f"{r['source_key']} ({r['ticker']}) {r['concept']} = {r['val']} {r['unit']} "
            f"[end={r['end']} fy={r['fy']} fp={r['fp']} form={r['form']}]"
        )
    return "\n".join(lines)


def _format_status(report: dict[str, Any]) -> str:
    lines = [f"Person: {report['person']} | Companies: {report['company_count']}"]
    for c in report["companies"]:
        families = ", ".join(f"{k}={v}" for k, v in c["counts_by_form_family"].items()) or "none"
        adapters = ",".join(c["adapters"]) or "none"
        lines.append(
            f"- {c['source_key']} ({c['ticker']}): {c['document_count']} docs "
            f"[{families}] adapters=[{adapters}] latest={c['latest_filing_date'] or 'n/a'} "
            f"facts={'yes' if c['has_company_facts'] else 'no'}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="filings-library",
        description="Multi-user company financial filings library CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # sync
    p_sync = sub.add_parser("sync", help="Run one bounded sync pass against targets hub")
    _add_common_data_args(p_sync)
    _add_targets_args(p_sync)
    p_sync.add_argument(
        "--extractor-url",
        default=os.environ.get("FILINGS_EXTRACTOR_URL"),
        help="Extractor service URL (defaults to in-process extractor when omitted)",
    )
    p_sync.add_argument(
        "--sec-user-agent",
        default=os.environ.get("FILINGS_SEC_USER_AGENT"),
        help="SEC EDGAR User-Agent with contact email (env: FILINGS_SEC_USER_AGENT)",
    )
    p_sync.add_argument("--backfill-years", type=int, default=3)
    p_sync.add_argument("--global-cap-bytes", type=int, default=DEFAULT_GLOBAL_CAP_BYTES)
    p_sync.add_argument("--per-issuer-cap-bytes", type=int, default=DEFAULT_PER_ISSUER_CAP_BYTES)
    p_sync.add_argument("--per-issuer-max-docs", type=int, default=DEFAULT_PER_ISSUER_MAX_DOCS)
    p_sync.add_argument("--json", action="store_true", dest="as_json")

    # search
    p_search = sub.add_parser("search", help="Search filings with FTS5 financial ranking")
    p_search.add_argument("query", help="Search query")
    _add_common_data_args(p_search)
    _add_scope_args(p_search)
    p_search.add_argument("--source-key", default=None)
    p_search.add_argument("--form-family", default=None)
    p_search.add_argument("--since", default=None)
    p_search.add_argument("--limit", type=int, default=20)
    p_search.add_argument("--json", action="store_true", dest="as_json")

    # read
    p_read = sub.add_parser("read", help="Read bounded sections of a filing")
    p_read.add_argument("document_id", help="Document ID to read")
    _add_common_data_args(p_read)
    _add_scope_args(p_read)
    p_read.add_argument("--start", default=None, help="Start locator (e.g. page:1)")
    p_read.add_argument("--end", default=None, help="End locator (e.g. page:3)")
    p_read.add_argument("--max-chars", type=int, default=24000)
    p_read.add_argument("--json", action="store_true", dest="as_json")

    # facts
    p_facts = sub.add_parser("facts", help="Query cached SEC XBRL companyfacts")
    p_facts.add_argument("concepts", nargs="+", help="XBRL concept names (e.g. Revenues)")
    _add_common_data_args(p_facts)
    _add_scope_args(p_facts)
    p_facts.add_argument(
        "--source-key",
        action="append",
        dest="source_keys",
        default=None,
        help="Restrict to specific source_key (repeatable)",
    )
    p_facts.add_argument("--limit-per-company", type=int, default=8)
    p_facts.add_argument("--json", action="store_true", dest="as_json")

    # status
    p_status = sub.add_parser("status", help="Show per-issuer coverage report")
    _add_common_data_args(p_status)
    _add_scope_args(p_status)
    p_status.add_argument("--json", action="store_true", dest="as_json")

    # export-md
    p_export = sub.add_parser("export-md", help="One-way disposable Markdown export")
    p_export.add_argument("out_dir", help="Destination directory for Markdown files")
    _add_common_data_args(p_export)
    p_export.add_argument("--json", action="store_true", dest="as_json")

    # rebuild-fts
    p_rebuild = sub.add_parser("rebuild-fts", help="Rebuild FTS5 index from stored sections")
    _add_common_data_args(p_rebuild)
    p_rebuild.add_argument("--json", action="store_true", dest="as_json")

    # backfill-capital-returns
    p_capret = sub.add_parser(
        "backfill-capital-returns",
        help="Deterministically extract dividend declarations and buyback events from stored filings",
    )
    _add_common_data_args(p_capret)
    p_capret.add_argument(
        "--source-key",
        default=None,
        help="Optional source_key to restrict backfill to one company",
    )
    p_capret.add_argument(
        "--dry-run",
        action="store_true",
        help="Extract and report counts without writing to SQLite",
    )
    p_capret.add_argument(
        "--rebuild",
        action="store_true",
        help="Clear existing capital-returns rows (for --source-key or all) before re-extracting",
    )
    p_capret.add_argument("--json", action="store_true", dest="as_json")

    # backfill-statements
    p_stmts = sub.add_parser(
        "backfill-statements",
        help="Build and cache As-Reported statement trees (SEC XBRL, ESEF, PDF layout, Excel databooks)",
    )
    _add_common_data_args(p_stmts)
    p_stmts.add_argument(
        "--source-key",
        default=None,
        help="Optional source_key to restrict backfill to one company",
    )
    p_stmts.add_argument(
        "--max-filings-per-company",
        type=int,
        default=12,
        help="Maximum filings to parse per company (default: 12)",
    )
    p_stmts.add_argument(
        "--sec-user-agent",
        default=os.environ.get("FILINGS_SEC_USER_AGENT"),
        help="SEC EDGAR User-Agent with contact email (env: FILINGS_SEC_USER_AGENT)",
    )
    p_stmts.add_argument(
        "--force",
        action="store_true",
        help="Force re-extraction of existing SEC/ESEF statement trees (recommended with --source-key)",
    )
    p_stmts.add_argument("--json", action="store_true", dest="as_json")

    # backfill-capital
    p_cap = sub.add_parser(
        "backfill-capital",
        help="Backfill bank regulatory capital (CET1, RWA, foreseeable distributions, MDA) from databooks & filings",
    )
    _add_common_data_args(p_cap)
    p_cap.add_argument(
        "--source-key",
        default=None,
        help="Optional source_key to restrict backfill to one bank",
    )
    p_cap.add_argument(
        "--use-llm",
        action="store_true",
        help="Run bounded Tier 3 LLM extraction on results releases / annual reports for banks missing capital data",
    )
    p_cap.add_argument(
        "--max-calls",
        type=int,
        default=15,
        help="Maximum Tier 3 LLM calls for this run (default: 15)",
    )
    p_cap.add_argument(
        "--max-docs-per-bank",
        type=int,
        default=2,
        help="Maximum filings to inspect per bank in Tier 3 LLM mode (default: 2)",
    )
    p_cap.add_argument(
        "--force",
        action="store_true",
        help="Force re-extraction even when cached",
    )
    p_cap.add_argument("--json", action="store_true", dest="as_json")

    # backfill-asset-quality
    p_aq = sub.add_parser(
        "backfill-asset-quality",
        help="Backfill bank asset quality (Cost of Risk, NPL/NPE ratio & coverage, Stage 2, ECL) from databooks & filings",
    )
    _add_common_data_args(p_aq)
    p_aq.add_argument(
        "--source-key",
        default=None,
        help="Optional source_key to restrict backfill to one bank",
    )
    p_aq.add_argument(
        "--max-calls",
        type=int,
        default=20,
        help="Maximum Tier 3 LLM calls for this run (default: 20)",
    )
    p_aq.add_argument(
        "--max-docs-per-bank",
        type=int,
        default=2,
        help="Maximum filings/databooks to inspect per bank (default: 2)",
    )
    p_aq.add_argument(
        "--force",
        action="store_true",
        help="Force re-extraction even when cached",
    )
    p_aq.add_argument("--json", action="store_true", dest="as_json")

    # prune-statement-trees
    p_prune = sub.add_parser(
        "prune-statement-trees",
        help="List (default dry-run) or remove superseded duplicate and mis-dated statement trees",
    )
    _add_common_data_args(p_prune)
    p_prune.add_argument(
        "--source-key",
        default=None,
        help="Optional source_key to restrict pruning to one company",
    )
    p_prune.add_argument(
        "--apply",
        action="store_true",
        help="Actually delete matching rows from filing_statement_trees (default: dry-run)",
    )
    p_prune.add_argument("--json", action="store_true", dest="as_json")

    # repair-asx-html
    p_asx = sub.add_parser(
        "repair-asx-html",
        help="Guarded repair removing only ASX text/html terms-gate documents so sync re-fetches real PDFs",
    )
    _add_common_data_args(p_asx)
    p_asx.add_argument(
        "--source-key",
        default=None,
        help="Optional source_key to restrict repair to one company",
    )
    p_asx.add_argument(
        "--dry-run",
        action="store_true",
        help="Report matched ASX gate-page documents without deleting",
    )
    p_asx.add_argument("--json", action="store_true", dest="as_json")

    # backup
    p_backup = sub.add_parser("backup", help="Create a verified SQLite online backup")
    p_backup.add_argument("out_dir", help="Destination directory for dated online backup")
    _add_common_data_args(p_backup)
    p_backup.add_argument("--json", action="store_true", dest="as_json")

    # serve
    p_serve = sub.add_parser("serve", help="Run hosted HTTP/MCP server via uvicorn")
    _add_common_data_args(p_serve)
    _add_targets_args(p_serve)
    p_serve.add_argument("--host", default=os.environ.get("FILINGS_HOST", "0.0.0.0"))
    p_serve.add_argument("--port", type=int, default=int(os.environ.get("FILINGS_PORT", "8080")))
    p_serve.add_argument(
        "--bearer-token",
        default=os.environ.get("FILINGS_BACKEND_BEARER_TOKEN"),
        help="Backend bearer token (>=32 chars; env: FILINGS_BACKEND_BEARER_TOKEN)",
    )
    p_serve.add_argument(
        "--allowed-hosts",
        default=os.environ.get("FILINGS_ALLOWED_HOSTS", "localhost,127.0.0.1"),
        help="Comma-separated allowed Host header values (env: FILINGS_ALLOWED_HOSTS)",
    )
    p_serve.add_argument(
        "--public-url",
        default=os.environ.get("FILINGS_PUBLIC_URL", ""),
        help="Canonical public web URL for OIDC and MCP citation deep-links (env: FILINGS_PUBLIC_URL)",
    )
    p_serve.add_argument(
        "--oidc-issuer",
        default=os.environ.get("FILINGS_OIDC_ISSUER", ""),
        help="OIDC issuer URL for browser workspace authentication (env: FILINGS_OIDC_ISSUER)",
    )
    p_serve.add_argument(
        "--oidc-client-id",
        default=os.environ.get("FILINGS_OIDC_CLIENT_ID", "filings-web"),
        help="Public PKCE OIDC client ID (env: FILINGS_OIDC_CLIENT_ID)",
    )
    p_serve.add_argument(
        "--oidc-required-group",
        default=os.environ.get("FILINGS_OIDC_REQUIRED_GROUP", ""),
        help="Required OIDC group claim for browser workspace access (env: FILINGS_OIDC_REQUIRED_GROUP)",
    )

    # extractor
    p_ext = sub.add_parser("extractor", help="Run stateless filings-extractor HTTP service")
    p_ext.add_argument("--host", default=os.environ.get("FILINGS_EXTRACTOR_HOST", "0.0.0.0"))
    p_ext.add_argument(
        "--port", type=int, default=int(os.environ.get("FILINGS_EXTRACTOR_PORT", "8081"))
    )

    return parser


def _cmd_sync(args: argparse.Namespace) -> int:
    store, cas = _open_store_and_cas(args.data_dir)
    try:
        targets_client = _build_targets_client(args)
        extractor_client = (
            ExtractorClient(base_url=args.extractor_url)
            if args.extractor_url
            else ExtractorClient.in_process()
        )
        webcast_asr_env = os.environ.get("FILINGS_WEBCAST_ASR_ENABLED", "1").strip().lower()
        cfg = SyncConfig(
            backfill_years=args.backfill_years,
            global_cap_bytes=args.global_cap_bytes,
            per_issuer_cap_bytes=args.per_issuer_cap_bytes,
            per_issuer_max_docs=args.per_issuer_max_docs,
            sec_user_agent=args.sec_user_agent,
            enable_webcast_asr=webcast_asr_env not in {"0", "false", "no", "off"},
            webcast_guestbook_email=os.environ.get("FILINGS_WEBCAST_EMAIL", "").strip() or None,
        )
        result = asyncio.run(
            sync_once(
                store=store,
                cas=cas,
                targets_client=targets_client,
                extractor_client=extractor_client,
                config=cfg,
            )
        )
        payload = {
            "companies_synced": result.companies_synced,
            "documents_ingested": result.documents_ingested,
            "documents_skipped_existing": result.documents_skipped_existing,
            "documents_skipped_quota": result.documents_skipped_quota,
            "facts_updated": result.facts_updated,
            "errors": result.errors,
        }
        _print_output(payload, as_json=args.as_json)
        return 0
    finally:
        store.close()


def _cmd_search(args: argparse.Namespace) -> int:
    store, cas = _open_store_and_cas(args.data_dir)
    try:
        resolver, person = _build_scope_resolver(args, store)
        svc = FilingsService(store, cas, resolver)
        hits = asyncio.run(
            svc.search(
                person,
                args.query,
                source_key=args.source_key,
                form_family=args.form_family,
                since=args.since,
                limit=args.limit,
            )
        )
        _print_output(hits, as_json=args.as_json, text_formatter=_format_search)
        return 0
    finally:
        store.close()


def _cmd_read(args: argparse.Namespace) -> int:
    store, cas = _open_store_and_cas(args.data_dir)
    try:
        resolver, person = _build_scope_resolver(args, store)
        svc = FilingsService(store, cas, resolver)
        payload = asyncio.run(
            svc.read(
                person,
                args.document_id,
                start_locator=args.start,
                end_locator=args.end,
                max_chars=args.max_chars,
            )
        )
        _print_output(payload, as_json=args.as_json, text_formatter=_format_read)
        return 0
    finally:
        store.close()


def _cmd_facts(args: argparse.Namespace) -> int:
    store, cas = _open_store_and_cas(args.data_dir)
    try:
        resolver, person = _build_scope_resolver(args, store)
        svc = FilingsService(store, cas, resolver)
        rows = asyncio.run(
            svc.facts(
                person,
                args.concepts,
                source_keys=args.source_keys,
                limit_per_company=args.limit_per_company,
            )
        )
        _print_output(rows, as_json=args.as_json, text_formatter=_format_facts)
        return 0
    finally:
        store.close()


def _cmd_status(args: argparse.Namespace) -> int:
    store, cas = _open_store_and_cas(args.data_dir)
    try:
        resolver, person = _build_scope_resolver(args, store)
        svc = FilingsService(store, cas, resolver)
        report = asyncio.run(svc.status(person))
        _print_output(report, as_json=args.as_json, text_formatter=_format_status)
        return 0
    finally:
        store.close()


def _cmd_export_md(args: argparse.Namespace) -> int:
    store, cas = _open_store_and_cas(args.data_dir)
    try:
        written = export_markdown(store, cas, args.out_dir)
        payload = {"exported": len(written), "files": [str(p) for p in written]}
        _print_output(
            payload,
            as_json=args.as_json,
            text_formatter=lambda d: f"Exported {d['exported']} Markdown file(s) to {args.out_dir}",
        )
        return 0
    finally:
        store.close()


def _cmd_rebuild_fts(args: argparse.Namespace) -> int:
    store, _cas = _open_store_and_cas(args.data_dir)
    try:
        count = store.rebuild_fts()
        payload = {"indexed_chunks": count}
        _print_output(
            payload,
            as_json=args.as_json,
            text_formatter=lambda d: f"Rebuilt FTS5 index with {d['indexed_chunks']} chunk(s).",
        )
        return 0
    finally:
        store.close()


def _cmd_backfill_capital_returns(args: argparse.Namespace) -> int:
    from filings_library.capital_returns import (
        extract_buyback_events,
        extract_dividend_declarations,
        is_us_domestic_issuer,
    )

    store, _cas = _open_store_and_cas(args.data_dir)
    try:
        clauses = ["form_family IN ('current_report', 'results_release')"]
        params: list[Any] = []
        if args.source_key:
            clauses.append("source_key = ?")
            params.append(str(args.source_key))
        rows = store.conn.execute(
            f"""
            SELECT document_id, source_key, form_type, form_family, title,
                   filing_date, source_url, source_sha256
            FROM documents
            WHERE {" AND ".join(clauses)}
            ORDER BY source_key ASC,
                     CASE WHEN filing_date = 'undated' THEN '' ELSE filing_date END ASC,
                     document_id ASC
            """,
            params,
        ).fetchall()

        if getattr(args, "rebuild", False) and not args.dry_run:
            with store.conn:
                if args.source_key:
                    store.conn.execute(
                        "DELETE FROM dividend_declarations WHERE source_key = ?",
                        (str(args.source_key),),
                    )
                    store.conn.execute(
                        "DELETE FROM buyback_events WHERE source_key = ?",
                        (str(args.source_key),),
                    )
                else:
                    store.conn.execute("DELETE FROM dividend_declarations")
                    store.conn.execute("DELETE FROM buyback_events")

        company_cache: dict[str, Any] = {}
        docs_scanned = 0
        dividends_extracted = 0
        buybacks_extracted = 0
        dividends_stored = 0
        buybacks_stored = 0

        for row in rows:
            docs_scanned += 1
            doc_id = str(row["document_id"])
            sk = str(row["source_key"])
            if sk not in company_cache:
                company_cache[sk] = store.get_company(sk)
            company = company_cache[sk]
            sections = store.get_sections(doc_id)
            markdown = "\n\n".join(s.markdown for s in sections)
            if not markdown.strip():
                continue
            doc_meta = dict(row)
            is_us = is_us_domestic_issuer(company, form_type=str(row["form_type"] or ""))
            divs = extract_dividend_declarations(doc_meta, markdown, is_us_issuer=is_us)
            bbs = extract_buyback_events(doc_meta, markdown)
            dividends_extracted += len(divs)
            buybacks_extracted += len(bbs)
            if not args.dry_run:
                if divs:
                    dividends_stored += store.upsert_dividend_declarations(divs)
                if bbs:
                    buybacks_stored += store.upsert_buyback_events(bbs)

        payload = {
            "dry_run": bool(args.dry_run),
            "source_key": args.source_key,
            "documents_scanned": docs_scanned,
            "dividends_extracted": dividends_extracted,
            "buybacks_extracted": buybacks_extracted,
            "dividends_stored": dividends_stored,
            "buybacks_stored": buybacks_stored,
        }
        _print_output(
            payload,
            as_json=args.as_json,
            text_formatter=lambda d: (
                f"Scanned {d['documents_scanned']} doc(s): "
                f"dividends={d['dividends_extracted']} (stored={d['dividends_stored']}), "
                f"buybacks={d['buybacks_extracted']} (stored={d['buybacks_stored']})"
                + (" [dry-run]" if d["dry_run"] else "")
            ),
        )
        return 0
    finally:
        store.close()


def _cmd_backfill_statements(args: argparse.Namespace) -> int:
    from filings_library.databook_extract import (
        compute_databook_signature,
        extract_databook_observations,
        infer_default_databook_mapping,
    )
    from filings_library.databook_statements import sync_databook_statement_trees_for_company
    from filings_library.esef_statements import sync_esef_statement_trees_for_company
    from filings_library.html_statements import sync_html_statement_trees_for_company
    from filings_library.pdf_statements import sync_pdf_statement_trees_for_company
    from filings_library.sec_statements import sync_sec_statement_trees_for_company
    from filings_library.tree_projection import sync_projected_observations_for_company

    store, cas = _open_store_and_cas(args.data_dir)
    try:
        sk_rows = store.conn.execute(
            "SELECT source_key FROM companies ORDER BY source_key ASC"
        ).fetchall()
        companies = []
        for r in sk_rows:
            sk = str(r["source_key"])
            if args.source_key and sk != args.source_key:
                continue
            comp = store.get_company(sk)
            if comp is not None:
                companies.append(comp)

        async def _run() -> dict[str, Any]:
            total_written = 0
            per_company: dict[str, int] = {}
            errors: list[str] = []
            for comp in companies:
                n_comp = 0
                if comp.sec_cik and args.sec_user_agent:
                    try:
                        n_comp += await sync_sec_statement_trees_for_company(
                            comp,
                            store,
                            cas,
                            user_agent=args.sec_user_agent,
                            max_filings=args.max_filings_per_company,
                            force=bool(args.force),
                        )
                    except Exception as exc:
                        errors.append(f"{comp.source_key}/sec: {exc}")
                if comp.lei:
                    try:
                        n_comp += await sync_esef_statement_trees_for_company(
                            comp,
                            store,
                            cas,
                            max_filings=args.max_filings_per_company,
                            force=bool(args.force),
                        )
                    except Exception as exc:
                        errors.append(f"{comp.source_key}/esef: {exc}")

                # Backfill databook Balance Sheet tree + standardized Group observations
                try:
                    n_comp += sync_databook_statement_trees_for_company(comp, store, cas)
                    db_docs = store.conn.execute(
                        """
                        SELECT document_id, filing_date, source_sha256
                        FROM documents
                        WHERE source_key = ?
                          AND LOWER(source_mime) LIKE '%spreadsheetml%'
                        ORDER BY filing_date DESC, created_at DESC
                        LIMIT 1
                        """,
                        (comp.source_key,),
                    ).fetchall()
                    for db_doc in db_docs:
                        sha = str(db_doc["source_sha256"] or "")
                        if sha and cas.has(sha):
                            raw_xlsx = cas.get_bytes(sha)
                            if not raw_xlsx.startswith(b"PK"):
                                continue
                            sig = compute_databook_signature(raw_xlsx)
                            tmpl, mapping = infer_default_databook_mapping(raw_xlsx)
                            if mapping.get("sheets"):
                                store.upsert_financial_mapping(
                                    comp.source_key,
                                    "databook_xlsx",
                                    signature=sig,
                                    template_kind=tmpl,
                                    mapping=mapping,
                                )
                                obs = extract_databook_observations(
                                    raw_xlsx,
                                    source_key=comp.source_key,
                                    mapping=mapping,
                                    document_id=str(db_doc["document_id"]),
                                    filed_date=str(db_doc["filing_date"] or ""),
                                    fy_end_month=comp.fy_end_month,
                                )
                                store.replace_financial_observations(
                                    comp.source_key,
                                    document_id=str(db_doc["document_id"]),
                                    source_method="databook_xlsx",
                                    observations=obs,
                                )
                except Exception as exc:
                    errors.append(f"{comp.source_key}/databook: {exc}")

                # Deterministic PDF statements (per-period XBRL gate inside sync_pdf_statement_trees_for_company)
                if not comp.sec_cik:
                    try:
                        n_comp += sync_pdf_statement_trees_for_company(
                            comp,
                            store,
                            cas,
                            max_filings=args.max_filings_per_company,
                        )
                    except Exception as exc:
                        errors.append(f"{comp.source_key}/pdf: {exc}")

                # Deterministic HTML pipe-table statements (424B4/S-1/F-1/6-K) when XBRL trees are absent
                from filings_library.pdf_statements import has_any_xbrl_statement_tree

                if not has_any_xbrl_statement_tree(store, cas, comp.source_key):
                    try:
                        n_comp += sync_html_statement_trees_for_company(
                            comp,
                            store,
                            cas,
                            max_filings=args.max_filings_per_company,
                        )
                    except Exception as exc:
                        errors.append(f"{comp.source_key}/html: {exc}")

                # Project tier-2 PDF/HTML statement trees into canonical financial_observations
                try:
                    sync_projected_observations_for_company(comp, store, cas)
                except Exception as exc:
                    errors.append(f"{comp.source_key}/tree_projection: {exc}")

                per_company[comp.source_key] = n_comp
                total_written += n_comp
            return {
                "companies_scanned": len(companies),
                "trees_written": total_written,
                "per_company": per_company,
                "errors": errors,
            }

        payload = asyncio.run(_run())
        _print_output(
            payload,
            as_json=args.as_json,
            text_formatter=lambda d: (
                f"Scanned {d['companies_scanned']} company(ies): "
                f"trees_written={d['trees_written']}, errors={len(d['errors'])}"
            ),
        )
        return 0
    finally:
        store.close()


def _cmd_repair_asx_html(args: argparse.Namespace) -> int:
    store, _cas = _open_store_and_cas(args.data_dir)
    try:
        payload = store.repair_asx_gate_documents(
            source_key=args.source_key,
            dry_run=bool(args.dry_run),
        )
        _print_output(
            payload,
            as_json=args.as_json,
            text_formatter=lambda d: (
                f"Matched {d['matched']} ASX gate-page HTML doc(s), deleted={d['deleted']}"
                + (" [dry-run]" if d["dry_run"] else "")
            ),
        )
        return 0
    finally:
        store.close()


def _cmd_backup(args: argparse.Namespace) -> int:
    import fcntl
    import hashlib
    import shutil
    import sqlite3
    import tempfile
    from datetime import UTC, datetime

    data_dir = Path(args.data_dir)
    src_db = data_dir / "filings.sqlite3"
    if not src_db.is_file():
        raise FileNotFoundError(f"Database not found: {src_db}")
    out_root = Path(args.out_dir)
    if out_root.is_symlink():
        raise ValueError("backup out_dir must not be a symlink")
    out_root.mkdir(parents=True, exist_ok=True)
    lock_fd = open(out_root / ".backup.lock", "w", encoding="utf-8")
    try:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX)
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        final_dir = out_root / day
        if final_dir.is_symlink():
            raise ValueError(f"backup target must not be a symlink: {final_dir}")
        stage_dir = Path(tempfile.mkdtemp(prefix=f".backup-{day}-", dir=out_root))
        try:
            dst_db = stage_dir / "filings.sqlite3"
            src_conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=10.0)
            try:
                dst_conn = sqlite3.connect(dst_db)
                try:
                    src_conn.backup(dst_conn)
                    check = dst_conn.execute("PRAGMA quick_check").fetchone()
                    if not check or check[0] != "ok":
                        raise RuntimeError(f"Backup integrity check failed: {check}")
                finally:
                    dst_conn.close()
            finally:
                src_conn.close()
            with dst_db.open("rb") as fh:
                sha = hashlib.file_digest(fh, "sha256").hexdigest()
            size_bytes = dst_db.stat().st_size
            manifest = {
                "schema": 1,
                "created_at": datetime.now(UTC).isoformat(),
                "day": day,
                "files": {"filings.sqlite3": {"sha256": sha, "bytes": size_bytes}},
            }
            (stage_dir / "manifest.json").write_text(
                json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            old_dir: Path | None = None
            if final_dir.is_symlink():
                raise ValueError(f"backup target must not be a symlink: {final_dir}")
            if final_dir.exists():
                old_dir = out_root / f".backup-old-{day}-{os.getpid()}"
                if old_dir.exists():
                    shutil.rmtree(old_dir)
                os.replace(final_dir, old_dir)
            try:
                os.replace(stage_dir, final_dir)
            except Exception:
                if old_dir is not None and old_dir.exists() and not final_dir.exists():
                    os.replace(old_dir, final_dir)
                raise
            if old_dir is not None and old_dir.exists():
                shutil.rmtree(old_dir, ignore_errors=True)
            payload = {
                "backup_dir": str(final_dir),
                "sha256": sha,
                "bytes": size_bytes,
            }
            _print_output(
                payload,
                as_json=args.as_json,
                text_formatter=lambda d: (
                    f"Backed up SQLite DB to {d['backup_dir']} ({d['bytes']} bytes)"
                ),
            )
            return 0
        except Exception:
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise
    finally:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
        lock_fd.close()


def _cmd_serve(args: argparse.Namespace) -> int:
    store, cas = _open_store_and_cas(args.data_dir)
    try:
        resolver = TargetsScopeResolver(_build_targets_client(args))
        svc = FilingsService(store, cas, resolver)
        hosts = [h.strip() for h in str(args.allowed_hosts).split(",") if h.strip()]
        public_url = str(args.public_url or "").strip().rstrip("/") or None
        oidc_issuer = str(args.oidc_issuer or "").strip()
        browser_auth = None
        if oidc_issuer and public_url:
            from signin_window.oidc import BrowserAuth, OIDCConfig

            from filings_library.navigation import browser_return_path

            browser_auth = BrowserAuth(
                OIDCConfig(
                    issuer=oidc_issuer,
                    client_id=str(args.oidc_client_id or "filings-web").strip(),
                    public_url=public_url,
                    state_dir=Path(args.data_dir) / "browser",
                    required_group=str(args.oidc_required_group or "").strip(),
                    cookie_name="__Host-filings",
                    claim_names=("person_id",),
                ),
                home="/",
                return_path=browser_return_path,
            )
        app = create_http_app(
            svc,
            backend_bearer_token=args.bearer_token,
            allowed_hosts=hosts,
            browser_auth=browser_auth,
            public_base_url=public_url,
        )
        uvicorn.run(app, host=args.host, port=args.port, timeout_keep_alive=65)
        return 0
    finally:
        store.close()


def _cmd_extractor(args: argparse.Namespace) -> int:
    app = create_extractor_app()
    uvicorn.run(app, host=args.host, port=args.port, timeout_keep_alive=65)
    return 0


def _cmd_prune_statement_trees(args: argparse.Namespace) -> int:
    """List (default dry-run) or delete superseded duplicate and mis-dated statement trees."""
    from filings_library.financials import sanitize_filed_date
    from filings_library.pdf_statements import _exceeds_filing_date, xbrl_covered_period_ends

    data_dir = Path(args.data_dir)
    store = FilingsStore(data_dir / "filings.sqlite3")
    cas = ContentAddressedStore(data_dir)
    try:
        if args.source_key:
            source_keys = [str(args.source_key)]
        else:
            source_keys = sorted(
                {
                    str(r["source_key"])
                    for r in store.conn.execute(
                        "SELECT DISTINCT source_key FROM filing_statement_trees"
                    ).fetchall()
                }
            )

        candidates: list[dict[str, Any]] = []
        for sk in source_keys:
            covered_xbrl = xbrl_covered_period_ends(store, cas, sk)
            rows = store.conn.execute(
                """
                SELECT t.document_id, t.form_type, t.filing_date, t.period_end, t.tree_sha256,
                       d.form_family, d.filing_date AS doc_filing_date, d.period_end AS doc_period_end,
                       d.title
                FROM filing_statement_trees t
                LEFT JOIN documents d ON d.document_id = t.document_id
                WHERE t.source_key = ?
                ORDER BY t.period_end DESC, t.filing_date DESC
                """,
                (sk,),
            ).fetchall()
            for r in rows:
                sha = str(r["tree_sha256"] or "")
                method: str | None = None
                if sha and cas.has(sha):
                    try:
                        method = json.loads(cas.get_bytes(sha).decode("utf-8")).get("source_method")
                    except Exception:
                        method = None
                if method is None or method in {"sec_xbrl", "esef_xbrl"}:
                    continue

                doc_id = str(r["document_id"])
                form_family = str(r["form_family"] or "")
                doc_fd = sanitize_filed_date(str(r["doc_filing_date"] or r["filing_date"] or ""))
                eff_pe = sanitize_filed_date(str(r["period_end"] or r["doc_period_end"] or ""))

                reason: str | None = None
                if method == "pdf_layout" and (
                    not doc_fd or (eff_pe and _exceeds_filing_date(eff_pe, doc_fd))
                ):
                    reason = "invalid_or_future_period_date"
                elif (
                    method in {"pdf_layout", "sec_html_table"}
                    and form_family == "annual_report"
                    and eff_pe
                    and eff_pe in covered_xbrl
                ):
                    reason = "superseded_by_xbrl_annual"

                if reason:
                    candidates.append(
                        {
                            "source_key": sk,
                            "document_id": doc_id,
                            "form_type": str(r["form_type"] or ""),
                            "form_family": form_family,
                            "source_method": method,
                            "filing_date": doc_fd or "undated",
                            "period_end": eff_pe or "",
                            "title": str(r["title"] or "")[:80],
                            "reason": reason,
                        }
                    )

        deleted = 0
        if args.apply and candidates:
            with store.transaction():
                for c in candidates:
                    cur = store.conn.execute(
                        "DELETE FROM filing_statement_trees WHERE document_id = ?",
                        (c["document_id"],),
                    )
                    deleted += int(cur.rowcount or 0)

        _print_output(
            {
                "dry_run": not bool(args.apply),
                "candidate_count": len(candidates),
                "deleted": deleted,
                "candidates": candidates,
            },
            as_json=args.as_json,
        )
        return 0
    finally:
        store.close()


def _build_tier3_runner(max_calls: int) -> Any:
    """Construct a bounded Tier 3 runner, auto-wiring EARNINGS_MODEL_HUB_URL / KEY_FILE when set."""
    from earnings_watch.llm.runner import BudgetRunner, CliRunner

    hub_url = os.environ.get("EARNINGS_MODEL_HUB_URL", "").strip()
    key_file = os.environ.get("EARNINGS_MODEL_KEY_FILE", "").strip()
    if hub_url and key_file and Path(key_file).is_file():
        os.environ["EARNINGS_HUB_KEY"] = Path(key_file).read_text(encoding="utf-8").strip()
        ep = (hub_url.rstrip("/") + "/v1", "EARNINGS_HUB_KEY")
        return BudgetRunner(CliRunner(["codex"], codex_endpoint=ep), limit=max(1, max_calls))
    return BudgetRunner(CliRunner(["claude-code", "codex"]), limit=max(1, max_calls))


def _cmd_backfill_capital(args: argparse.Namespace) -> int:
    from filings_library.databook_extract import (
        compute_databook_signature,
        extract_databook_observations,
        infer_default_databook_mapping,
    )
    from filings_library.financials import detect_template_kind
    from filings_library.llm_financials import extract_bank_capital_for_company

    store, cas = _open_store_and_cas(args.data_dir)
    try:
        sk_rows = store.conn.execute(
            "SELECT source_key FROM companies ORDER BY source_key ASC"
        ).fetchall()
        companies = []
        for r in sk_rows:
            sk = str(r["source_key"])
            if args.source_key and sk != args.source_key:
                continue
            comp = store.get_company(sk)
            if comp is None:
                continue
            if not args.source_key:
                existing_obs = store.list_financial_observations(sk)
                if detect_template_kind(existing_obs) != "bank":
                    continue
            companies.append(comp)

        async def _run() -> dict[str, Any]:
            runner = _build_tier3_runner(int(args.max_calls)) if args.use_llm else None

            per_bank: dict[str, dict[str, Any]] = {}
            errors: list[str] = []
            for comp in companies:
                db_written = 0
                llm_summary: dict[str, Any] = {}
                try:
                    db_docs = store.conn.execute(
                        """
                        SELECT document_id, filing_date, source_sha256
                        FROM documents
                        WHERE source_key = ?
                          AND LOWER(source_mime) LIKE '%spreadsheetml%'
                        ORDER BY
                          CASE WHEN filing_date = 'undated' OR filing_date = '' THEN '0000-00-00' ELSE filing_date END DESC,
                          created_at DESC
                        LIMIT 2
                        """,
                        (comp.source_key,),
                    ).fetchall()
                    for db_doc in db_docs:
                        sha = str(db_doc["source_sha256"] or "")
                        if not (sha and cas.has(sha)):
                            continue
                        raw_xlsx = cas.get_bytes(sha)
                        if not raw_xlsx.startswith(b"PK"):
                            continue
                        sig = compute_databook_signature(raw_xlsx)
                        tmpl, mapping = infer_default_databook_mapping(raw_xlsx)
                        if mapping.get("sheets"):
                            store.upsert_financial_mapping(
                                comp.source_key,
                                "databook_xlsx",
                                signature=sig,
                                template_kind=tmpl,
                                mapping=mapping,
                            )
                            obs = extract_databook_observations(
                                raw_xlsx,
                                source_key=comp.source_key,
                                mapping=mapping,
                                document_id=str(db_doc["document_id"]),
                                filed_date=str(db_doc["filing_date"] or ""),
                                fy_end_month=comp.fy_end_month,
                            )
                            db_written += store.replace_financial_observations(
                                comp.source_key,
                                document_id=str(db_doc["document_id"]),
                                source_method="databook_xlsx",
                                observations=obs,
                            )
                except Exception as exc:
                    errors.append(f"{comp.source_key}/databook: {exc}")

                if runner is not None:
                    try:
                        llm_summary = await extract_bank_capital_for_company(
                            store,
                            comp,
                            runner=runner,
                            max_documents=max(1, int(args.max_docs_per_bank)),
                            force=bool(args.force),
                        )
                    except Exception as exc:
                        errors.append(f"{comp.source_key}/llm: {exc}")

                per_bank[comp.source_key] = {
                    "databook_observations": db_written,
                    **llm_summary,
                }
            return {"banks_scanned": len(companies), "per_bank": per_bank, "errors": errors}

        payload = asyncio.run(_run())
        _print_output(payload, as_json=args.as_json)
        return 0
    finally:
        store.close()


def _cmd_backfill_asset_quality(args: argparse.Namespace) -> int:
    from filings_library.financials import detect_template_kind
    from filings_library.llm_financials import extract_bank_asset_quality_for_company

    store, _cas = _open_store_and_cas(args.data_dir)
    try:
        sk_rows = store.conn.execute(
            "SELECT source_key FROM companies ORDER BY source_key ASC"
        ).fetchall()
        companies = []
        for r in sk_rows:
            sk = str(r["source_key"])
            if args.source_key and sk != args.source_key:
                continue
            comp = store.get_company(sk)
            if comp is None:
                continue
            if not args.source_key:
                existing_obs = store.list_financial_observations(sk)
                if detect_template_kind(existing_obs) != "bank":
                    continue
            companies.append(comp)

        async def _run() -> dict[str, Any]:
            runner = _build_tier3_runner(int(args.max_calls))
            per_bank: dict[str, dict[str, Any]] = {}
            errors: list[str] = []
            for comp in companies:
                try:
                    per_bank[comp.source_key] = await extract_bank_asset_quality_for_company(
                        store,
                        comp,
                        runner=runner,
                        max_documents=max(1, int(args.max_docs_per_bank)),
                        force=bool(args.force),
                    )
                except Exception as exc:
                    errors.append(f"{comp.source_key}/aq: {exc}")
            return {"banks_scanned": len(companies), "per_bank": per_bank, "errors": errors}

        payload = asyncio.run(_run())
        _print_output(payload, as_json=args.as_json)
        return 0
    finally:
        store.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    dispatch = {
        "sync": _cmd_sync,
        "search": _cmd_search,
        "read": _cmd_read,
        "facts": _cmd_facts,
        "status": _cmd_status,
        "export-md": _cmd_export_md,
        "rebuild-fts": _cmd_rebuild_fts,
        "backfill-capital-returns": _cmd_backfill_capital_returns,
        "backfill-statements": _cmd_backfill_statements,
        "backfill-capital": _cmd_backfill_capital,
        "backfill-asset-quality": _cmd_backfill_asset_quality,
        "prune-statement-trees": _cmd_prune_statement_trees,
        "repair-asx-html": _cmd_repair_asx_html,
        "backup": _cmd_backup,
        "serve": _cmd_serve,
        "extractor": _cmd_extractor,
    }
    try:
        return dispatch[args.command](args)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
