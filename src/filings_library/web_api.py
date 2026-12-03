"""Read-only Web Workspace JSON API, formatting helpers, redline diff, and XBRL mapper.

Kept strictly read-only and scoped per authenticated subject via `FilingsService`.
Zero write/upload endpoints; raw HTML responses are strictly sandboxed via CSP.
"""

from __future__ import annotations

import hashlib
import html
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlencode

from signin_window.connections import Suite
from signin_window.connections import page as connection_page
from signin_window.oidc import PAGE_HEADERS, BrowserAuth
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import BaseRoute, Route

from filings_library.adapters.earnings_watch import classify_webcast_vendor
from filings_library.models import DocumentRecord
from filings_library.search import (
    LARGE_SECTION_CHUNK_THRESHOLD,
    TARGET_CHUNK_CHARS,
    DocumentNotFoundError,
    VirtualSection,
    compute_section_diff,
    count_query_hits,
    expand_sections_for_reader,
    format_display_form_type,
    transcript_origin_for,
)
from filings_library.search import (
    find_previous_document_id as _find_previous_document_id,
)
from filings_library.service import FilingsService, clamp_limit
from filings_library.targets_client import HubUnavailableError
from filings_library.xbrl import STANDARD_XBRL_METRICS, build_xbrl_statements

__all__ = [
    "LARGE_SECTION_CHUNK_THRESHOLD",
    "STANDARD_XBRL_METRICS",
    "TARGET_CHUNK_CHARS",
    "VirtualSection",
    "WebAuthResolver",
    "build_viewer_url",
    "build_web_routes",
    "build_xbrl_statements",
    "compute_section_diff",
    "count_query_hits",
    "expand_sections_for_reader",
    "format_display_form_type",
    "transcript_origin_for",
]

WEB_STATIC_DIR = Path(__file__).resolve().parent / "web_static"

PAGE_SECURITY_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "strict-origin",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; frame-src 'self'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'self'"
    ),
}

API_SECURITY_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def build_viewer_url(
    public_base_url: str | None,
    document_id: str,
    *,
    locator: str | None = None,
    query: str | None = None,
) -> str | None:
    """Return a canonical deep-link URL into the web workspace when configured."""
    if not public_base_url:
        return None
    base = public_base_url.rstrip("/")
    params: dict[str, str] = {}
    if locator:
        params["loc"] = locator
    if query:
        params["q"] = query
    qs = f"?{urlencode(params)}" if params else ""
    return f"{base}/d/{quote(document_id, safe='')}{qs}"


def _sanitize_download_filename(doc: DocumentRecord) -> str:
    mime = (doc.source_mime or "").lower()
    if "pdf" in mime:
        ext = ".pdf"
    elif "presentationml" in mime or "powerpoint" in mime:
        ext = ".pptx"
    elif "spreadsheetml" in mime or "excel" in mime:
        ext = ".xlsx"
    elif "html" in mime or "xhtml" in mime:
        ext = ".html"
    else:
        ext = ".bin"
    safe_base = re.sub(
        r"[^A-Za-z0-9._-]+", "_", f"{doc.source_key}_{doc.filing_date}_{doc.document_id}"
    )
    return f"{safe_base[:90]}{ext}"


WebAuthResolver = Callable[[Request], dict[str, Any] | None]


@dataclass(frozen=True)
class WebShellConfig:
    brand_label: str = "Earnings Watch"
    brand_subtitle: str = "Connections"
    brand_href: str = "/"
    spa_base: str = "/filings"
    page_title: str = "Filings · Earnings Watch"
    nav_links: tuple[tuple[str, str, bool], ...] = ()
    utility_links: tuple[tuple[str, str], ...] = ()


_SLIDERS_ICON = (
    '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" '
    'stroke-linecap="round" aria-hidden="true">'
    '<line x1="2" y1="4" x2="14" y2="4"/>'
    '<circle cx="5.5" cy="4" r="1.75" fill="currentColor"/>'
    '<line x1="2" y1="8" x2="14" y2="8"/>'
    '<circle cx="10.5" cy="8" r="1.75" fill="currentColor"/>'
    '<line x1="2" y1="12" x2="14" y2="12"/>'
    '<circle cx="6.5" cy="12" r="1.75" fill="currentColor"/></svg>'
)


def _render_spa_shell(
    template: str, shell_config: WebShellConfig | None, *, suite: Suite | None = None
) -> str:
    if shell_config is None:
        spa_base = "/"
        page_title = "Filings Library"
        brand_html = (
            '<a href="/" class="brand" id="brand-home">'
            '<span class="suite-mark h1" aria-hidden="true">F</span>'
            '<span class="brand-title">'
            "<b>Filings Library</b>"
            '<small id="brand-sub">Workspace</small>'
            "</span></a>"
        )
        nav_html = (
            '<nav class="nav-tabs" aria-label="Primary views">'
            '<button type="button" class="nav-tab" data-view="companies">Companies</button>'
            '<button type="button" class="nav-tab" data-view="xbrl">XBRL Compare</button>'
            "</nav>"
        )
    else:
        spa_base = shell_config.spa_base
        page_title = shell_config.page_title
        current = next((link for link in suite.links if link.current), None) if suite else None
        resolved_label = current.label if current else shell_config.brand_label
        resolved_sub = suite.name if suite and suite.name else shell_config.brand_subtitle
        label_text = resolved_label.strip() or "?"
        hue = sum(label_text.lower().encode()) % 9
        hue_class = f" h{hue}" if hue else ""
        brand_href = html.escape(shell_config.brand_href, quote=True)
        brand_initial = html.escape(label_text[0], quote=True)
        brand_label_esc = html.escape(resolved_label, quote=True)
        brand_sub_esc = html.escape(resolved_sub, quote=True)
        brand_html = (
            f'<a href="{brand_href}" class="brand" id="brand-home">'
            f'<span class="suite-mark{hue_class}" aria-hidden="true">{brand_initial}</span>'
            f'<span class="brand-title"><b>{brand_label_esc}</b>'
            f'<small id="brand-sub">{brand_sub_esc}</small></span></a>'
        )
        nav_anchors = "".join(
            f'<a class="nav-tab{" active" if is_active else ""}" '
            f'href="{html.escape(href, quote=True)}"'
            + (' aria-current="page"' if is_active else "")
            + f">{html.escape(label, quote=True)}</a>"
            for href, label, is_active in shell_config.nav_links
        )
        nav_html = f'<nav class="nav-tabs" aria-label="Page sections">{nav_anchors}</nav>'
        utility_html = "".join(
            f'<a class="suite-manage" href="{html.escape(href, quote=True)}" '
            f'aria-label="{html.escape(label, quote=True)}">'
            f"{_SLIDERS_ICON}<span>{html.escape(label, quote=True)}</span></a>"
            for href, label in shell_config.utility_links
        )
    if shell_config is None:
        utility_html = ""
    return (
        template.replace("{{SPA_BASE}}", html.escape(spa_base, quote=True))
        .replace("{{PAGE_TITLE}}", html.escape(page_title, quote=True))
        .replace("{{BRAND_HTML}}", brand_html)
        .replace("{{NAV_HTML}}", nav_html)
        .replace("{{UTILITY_HTML}}", utility_html)
    )


def _serialize_suite(suite: Suite | None) -> dict[str, Any] | None:
    """Serialize a visitor's suite navigation to plain JSON without endpoint rows."""
    if suite is None:
        return None
    return {
        "name": suite.name,
        "account": suite.account,
        "links": [
            {
                "label": link.label,
                "url": link.url,
                "section": link.section,
                "description": link.description,
                "current": link.current,
            }
            for link in suite.links
        ],
    }


def build_web_routes(
    service: FilingsService,
    *,
    browser_auth: BrowserAuth | None = None,
    web_auth_resolver: WebAuthResolver | None = None,
    public_base_url: str | None = None,
    static_dir: Path | None = None,
    allow_inline_html: bool = True,
    include_root_route: bool = True,
    include_connections_routes: bool = True,
    spa_prefix_route: str | None = None,
    admission_check: Callable[[Request], Awaitable[Response | None]] | None = None,
    shell_config: WebShellConfig | None = None,
) -> list[BaseRoute]:
    """Build Starlette routes for the strictly read-only Web Workspace and JSON API."""
    resolved_static = static_dir or WEB_STATIC_DIR

    def _resolve_identity(request: Request) -> dict[str, Any] | None:
        if web_auth_resolver is not None:
            return web_auth_resolver(request)
        if browser_auth is not None:
            who = browser_auth.identity(request)
            return dict(who) if who else None
        return None

    def _require_subject_api(
        request: Request,
    ) -> tuple[str | None, dict[str, Any] | None, JSONResponse | None]:
        who = _resolve_identity(request)
        if not who or not who.get("sub"):
            return (
                None,
                None,
                JSONResponse(
                    {"error": "unauthorized", "detail": "Sign in required"},
                    status_code=401,
                    headers=API_SECURITY_HEADERS,
                ),
            )
        return str(who["sub"]), who, None

    def _json(payload: Any, status_code: int = 200) -> JSONResponse:
        return JSONResponse(payload, status_code=status_code, headers=API_SECURITY_HEADERS)

    async def _api_me(request: Request) -> Response:
        subject, who, err = _require_subject_api(request)
        if err is not None or subject is None or who is None:
            return err or _json({"error": "unauthorized"}, 401)
        try:
            st = await service.status(subject)
        except HubUnavailableError as exc:
            return _json({"error": "hub_unavailable", "detail": str(exc)}, 503)
        raw_claims = who.get("claims")
        claims: dict[str, Any] = raw_claims if isinstance(raw_claims, dict) else {}
        suite_payload = (
            _serialize_suite(browser_auth.suite(request)) if browser_auth is not None else None
        )
        return _json(
            {
                "subject": subject,
                "name": str(
                    who.get("label") or who.get("name") or claims.get("person_id") or "User"
                ),
                "person_id": str(claims.get("person_id") or ""),
                "company_count": st["company_count"],
                "covered_companies": sum(1 for c in st["companies"] if c["document_count"] > 0),
                "overdue_periods": int(
                    st.get("coverage_summary", {}).get("total_overdue_periods", 0)
                ),
                "total_documents": sum(int(c["document_count"]) for c in st["companies"]),
                "public_base_url": public_base_url or "",
                "allow_inline_html": allow_inline_html,
                "has_logout": browser_auth is not None,
                "suite": suite_payload,
                "spa_base": shell_config.spa_base if shell_config else "/",
                "embedded": shell_config is not None,
            }
        )

    async def _api_companies(request: Request) -> Response:
        subject, _, err = _require_subject_api(request)
        if err is not None or subject is None:
            return err or _json({"error": "unauthorized"}, 401)
        try:
            st = await service.status(subject)
        except HubUnavailableError as exc:
            return _json({"error": "hub_unavailable", "detail": str(exc)}, 503)
        return _json(st)

    async def _api_documents(request: Request) -> Response:
        subject, _, err = _require_subject_api(request)
        if err is not None or subject is None:
            return err or _json({"error": "unauthorized"}, 401)
        source_key = request.query_params.get("source_key") or None
        form_family = request.query_params.get("form_family") or None
        exclude_family = request.query_params.get("exclude_family") or None
        since = request.query_params.get("since") or None
        try:
            limit = clamp_limit(int(request.query_params.get("limit", "100")))
        except ValueError:
            limit = 100
        try:
            docs = await service.list_documents(
                subject,
                source_key=source_key,
                form_family=form_family,
                exclude_family=exclude_family,
                since=since,
                limit=limit,
            )
        except HubUnavailableError as exc:
            return _json({"error": "hub_unavailable", "detail": str(exc)}, 503)
        enriched = []
        for d in docs:
            item = dict(d)
            item["display_form_type"] = format_display_form_type(
                str(d.get("form_type") or ""), str(d.get("adapter") or "")
            )
            item["transcript_origin"] = transcript_origin_for(
                str(d.get("form_type") or ""), str(d.get("form_family") or "")
            )
            item["webcast_vendor"] = (
                classify_webcast_vendor(str(d.get("source_url") or ""))
                if str(d.get("form_family") or "") == "webcast"
                else None
            )
            item["viewer_url"] = build_viewer_url(public_base_url, str(d["document_id"]))
            enriched.append(item)
        return _json({"documents": enriched, "count": len(enriched)})

    async def _api_search(request: Request) -> Response:
        subject, _, err = _require_subject_api(request)
        if err is not None or subject is None:
            return err or _json({"error": "unauthorized"}, 401)
        query = (request.query_params.get("q") or "").strip()
        if not query:
            return _json({"query": "", "results": [], "count": 0})
        source_key = request.query_params.get("source_key") or None
        form_family = request.query_params.get("form_family") or None
        since = request.query_params.get("since") or None
        try:
            limit = clamp_limit(int(request.query_params.get("limit", "30")))
        except ValueError:
            limit = 30
        try:
            hits = await service.search(
                subject,
                query,
                source_key=source_key,
                form_family=form_family,
                since=since,
                limit=limit,
            )
        except HubUnavailableError as exc:
            return _json({"error": "hub_unavailable", "detail": str(exc)}, 503)
        enriched = []
        for h in hits:
            item = dict(h)
            item["display_form_type"] = format_display_form_type(str(h.get("form_type") or ""))
            item["viewer_url"] = build_viewer_url(
                public_base_url,
                str(h["document_id"]),
                locator=str(h["locator"]),
                query=query,
            )
            enriched.append(item)
        return _json({"query": query, "results": enriched, "count": len(enriched)})

    async def _api_document_detail(request: Request) -> Response:
        subject, _, err = _require_subject_api(request)
        if err is not None or subject is None:
            return err or _json({"error": "unauthorized"}, 401)
        document_id = request.path_params["document_id"]
        query = (request.query_params.get("q") or "").strip()
        try:
            allowed = await service._allowed_keys(subject)

            def _load() -> dict[str, Any] | None:
                doc = service.store.get_document(document_id)
                if doc is None or doc.source_key not in allowed:
                    return None
                raw_sections = service.store.get_sections(document_id)
                expanded = expand_sections_for_reader(raw_sections)
                company = service.store.get_company(doc.source_key)
                peer_docs = service.store.list_documents(
                    {doc.source_key},
                    source_key=doc.source_key,
                    form_family=doc.form_family,
                    limit=50,
                )
                prev_doc_id = _find_previous_document_id(peer_docs, doc)
                outline = [
                    {
                        "locator": s.locator,
                        "title": s.title,
                        "ordinal": s.ordinal,
                        "chars": len(s.markdown),
                        "ocr_used": s.ocr_used,
                        "hit_count": count_query_hits(s.markdown, query) if query else 0,
                    }
                    for s in expanded
                ]
                return {
                    "document": {
                        **doc.model_dump(),
                        "display_form_type": format_display_form_type(
                            doc.form_type, str(doc.adapter)
                        ),
                        "transcript_origin": transcript_origin_for(
                            doc.form_type, str(doc.form_family)
                        ),
                        "webcast_vendor": (
                            classify_webcast_vendor(doc.source_url)
                            if str(doc.form_family) == "webcast"
                            else None
                        ),
                        "ticker": company.ticker if company else "",
                        "company_name": company.name if company else doc.source_key,
                        "has_raw_artifact": service.cas.has(doc.source_sha256),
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
                    "total_hits": sum(o["hit_count"] for o in outline),
                    "outline": outline,
                }

            result = await service._run_db(_load)
        except HubUnavailableError as exc:
            return _json({"error": "hub_unavailable", "detail": str(exc)}, 503)
        if result is None:
            return _json(
                {"error": "not_found", "detail": "Document not found or not accessible"}, 404
            )
        return _json(result)

    _ixbrl_anchor_cache: dict[str, dict[str, Any]] = {}

    def _parse_md_tables(md: str) -> list[tuple[list[str], list[list[str]]]]:
        lines = (md or "").replace("\r\n", "\n").split("\n")
        tables: list[tuple[list[str], list[list[str]]]] = []
        idx = 0
        while idx < len(lines):
            line = lines[idx]
            if (
                "|" in line
                and idx + 1 < len(lines)
                and re.match(r"^\s*\|?[\s:-]+\|[\s|:-]*$", lines[idx + 1])
            ):
                headers = [c.strip() for c in line.strip().strip("|").split("|")]
                idx += 2
                rows: list[list[str]] = []
                while idx < len(lines) and "|" in lines[idx] and lines[idx].strip():
                    rows.append([c.strip() for c in lines[idx].strip().strip("|").split("|")])
                    idx += 1
                tables.append((headers, rows))
                continue
            idx += 1
        return tables

    def _parse_cell_floats(raw: str) -> list[float]:
        """Parse numeric cell text, supporting both US (`1,234.56`) and European (`1.234,56` / `10.183`) formats."""
        s = (raw or "").strip()
        if not s:
            return []
        neg = ("(" in s and ")" in s) or s.startswith("-") or s.startswith("−")
        cleaned = re.sub(r"[^0-9.,]", "", s)
        if not cleaned or not any(ch.isdigit() for ch in cleaned):
            return []
        out: list[float] = []

        def _add(val_str: str) -> None:
            try:
                v = float(val_str)
            except ValueError:
                return
            signed = -abs(v) if neg else v
            if signed not in out:
                out.append(signed)

        has_dot = "." in cleaned
        has_comma = "," in cleaned
        if has_dot and has_comma:
            # Whichever separator appears last is the decimal separator
            if cleaned.rfind(",") > cleaned.rfind("."):
                _add(cleaned.replace(".", "").replace(",", "."))
            else:
                _add(cleaned.replace(",", ""))
        elif has_dot:
            if re.fullmatch(r"\d{1,3}(?:\.\d{3}){2,}", cleaned):
                # Multiple dot groups (e.g. 1.234.567) are unambiguously European thousands
                _add(cleaned.replace(".", ""))
            elif re.fullmatch(r"\d{1,3}\.\d{3}", cleaned):
                # Single 3-digit dot group (e.g. 10.183): accept both EU thousands and US 3-dp
                _add(cleaned.replace(".", ""))
                _add(cleaned)
            else:
                _add(cleaned)
        elif has_comma:
            if re.fullmatch(r"\d{1,3}(?:,\d{3})+", cleaned):
                _add(cleaned.replace(",", ""))
            elif cleaned.count(",") == 1:
                _add(cleaned.replace(",", "."))
                _add(cleaned.replace(",", ""))
            else:
                _add(cleaned.replace(",", ""))
        else:
            _add(cleaned)
        return out

    def _parse_cell_float(raw: str) -> float | None:
        vals = _parse_cell_floats(raw)
        return vals[0] if vals else None

    def _map_section_table_to_chunk(
        expanded: list[VirtualSection], section_locator: str, table_idx: int
    ) -> tuple[str, int] | None:
        chunks = [
            s
            for s in expanded
            if s.parent_locator == section_locator or s.locator == section_locator
        ]
        if not chunks:
            return None
        seen = 0
        for ch in chunks:
            cnt = len(_parse_md_tables(ch.markdown))
            if seen <= table_idx < seen + cnt:
                return ch.locator, table_idx - seen
            seen += cnt
        return chunks[0].locator, 0

    def _map_section_text_to_chunk(
        expanded: list[VirtualSection],
        section_locator: str,
        printed_text: str,
        label: str,
        concept: str,
    ) -> str:
        """Resolve which virtual chunk of `section_locator` contains a non-table iXBRL fact."""
        chunks = [
            s
            for s in expanded
            if s.parent_locator == section_locator or s.locator == section_locator
        ]
        if not chunks:
            chunks = expanded
        if not chunks:
            return section_locator
        if len(chunks) == 1:
            return chunks[0].locator
        tok = (printed_text or "").strip()
        if not tok:
            return chunks[0].locator

        raw_words = re.sub(r"[^a-z0-9]+", " ", (label or "").lower()).split()
        if not raw_words and concept:
            local = concept.split(":", 1)[-1]
            camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", local)
            raw_words = re.sub(r"[^a-z0-9]+", " ", camel_split.lower()).split()
        label_words = [w for w in raw_words if len(w) >= 3]
        tok_pat = re.compile(rf"(?<!\d){re.escape(tok)}(?!\d)")

        best_loc = chunks[0].locator
        best_score = -1.0
        for ch in chunks:
            md = ch.markdown or ""
            if tok not in md:
                continue
            low_md = md.lower()
            for m in tok_pat.finditer(md):
                win_start = max(0, m.start() - 320)
                win_end = min(len(low_md), m.end() + 120)
                window = low_md[win_start:win_end]
                l_hits = sum(1 for w in label_words if w in window)
                l_ratio = (l_hits / len(label_words)) if label_words else 0.0
                before_win = low_md[win_start : m.start()]
                b_hits = sum(1 for w in label_words if w in before_win)
                b_ratio = (b_hits / len(label_words)) if label_words else 0.0
                score = 1.0 + l_ratio * 3.0 + b_ratio * 2.0
                if score > best_score:
                    best_score = score
                    best_loc = ch.locator
        return best_loc

    def _anchor_priority(a: dict[str, Any]) -> tuple[int, int]:
        sec_loc = str(a.get("section_locator") or "").lower()
        in_table = 1 if a.get("table_idx") is not None else 0
        is_primary = (
            2
            if sec_loc.startswith("item:8") or "statement" in sec_loc or "financial" in sec_loc
            else (1 if not sec_loc.startswith(("item:1", "item:7")) else 0)
        )
        return (is_primary, in_table)

    async def _api_document_locate_fact(request: Request) -> Response:
        subject, _, err = _require_subject_api(request)
        if err is not None or subject is None:
            return err or _json({"error": "unauthorized"}, 401)
        document_id = request.path_params["document_id"]
        locator_hint = (request.query_params.get("locator") or "").strip()
        fact_id = (request.query_params.get("fact_id") or "").strip()
        concept = (request.query_params.get("concept") or "").strip()
        label = (request.query_params.get("label") or "").strip()
        printed_value = (request.query_params.get("printed_value") or "").strip()
        raw_val = (request.query_params.get("val") or "").strip()
        raw_scale = (request.query_params.get("source_scale") or "").strip()
        period_end = (request.query_params.get("period_end") or "").strip()
        period_label = (request.query_params.get("period") or "").strip()
        year_match = re.search(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)", period_end or period_label)
        target_year = year_match.group(1) if year_match else ""
        target_val: float | None = None
        if raw_val:
            try:
                target_val = float(raw_val)
            except ValueError:
                target_val = None
        target_scale: float | None = None
        if raw_scale:
            try:
                sc = float(raw_scale)
                if sc > 0:
                    target_scale = sc
            except ValueError:
                target_scale = None

        try:
            allowed = await service._allowed_keys(subject)

            def _resolve() -> dict[str, Any] | None:
                doc = service.store.get_document(document_id)
                if doc is None or doc.source_key not in allowed:
                    return None
                expanded = expand_sections_for_reader(service.store.get_sections(document_id))
                mime = (doc.source_mime or "").lower()

                # 1. PDF fast path (with optional pre-rendered WebP + CropBox bbox overlay)
                if "pdf" in mime:
                    import json as _json

                    from filings_library.models import ArtifactKind
                    from filings_library.pdf_proof import (
                        PDF_PROOF_VERSION,
                        bbox_converter_id,
                        locate_pdf_bbox,
                        parse_page_locator,
                        webp_converter_id,
                    )

                    clean_loc = locator_hint if locator_hint.startswith("page:") else ""
                    page_num = parse_page_locator(clean_loc)
                    page_image_url: str | None = None
                    bbox_result: dict[str, Any] | None = None
                    if page_num is not None and doc.source_sha256:
                        webp_art = service.store.get_artifact(
                            source_sha256=doc.source_sha256,
                            kind=ArtifactKind.PDF_PAGE_WEBP,
                            converter_id=webp_converter_id(page_num),
                            converter_version=PDF_PROOF_VERSION,
                        )
                        if webp_art is not None and service.cas.has(
                            str(webp_art["artifact_sha256"])
                        ):
                            page_image_url = (
                                f"/api/documents/{quote(document_id, safe='')}/raw"
                                f"?page={page_num}&format=webp"
                            )
                        bbox_art = service.store.get_artifact(
                            source_sha256=doc.source_sha256,
                            kind=ArtifactKind.PDF_PAGE_BBOX,
                            converter_id=bbox_converter_id(page_num),
                            converter_version=PDF_PROOF_VERSION,
                        )
                        if bbox_art is not None and service.cas.has(
                            str(bbox_art["artifact_sha256"])
                        ):
                            try:
                                bbox_idx = _json.loads(
                                    service.cas.get_bytes(str(bbox_art["artifact_sha256"])).decode(
                                        "utf-8"
                                    )
                                )
                                bbox_result = locate_pdf_bbox(
                                    bbox_idx,
                                    label=label,
                                    printed_value=printed_value,
                                    target_val=target_val,
                                    source_scale=target_scale,
                                    period_end=period_end,
                                )
                            except Exception:
                                bbox_result = None

                    if bbox_result is not None:
                        return {
                            "document_id": document_id,
                            "locator": clean_loc,
                            "table_idx": None,
                            "row_idx": None,
                            "col_idx": None,
                            "printed_text": bbox_result.get("printed_text")
                            or printed_value
                            or None,
                            "bbox": bbox_result.get("bbox"),
                            "page_image_url": page_image_url,
                            "match_count": int(bbox_result.get("match_count") or 0),
                            "confidence": str(bbox_result.get("confidence") or "page-only"),
                        }
                    return {
                        "document_id": document_id,
                        "locator": clean_loc,
                        "table_idx": None,
                        "row_idx": None,
                        "col_idx": None,
                        "printed_text": printed_value or None,
                        "bbox": None,
                        "page_image_url": page_image_url,
                        "match_count": 1 if clean_loc else 0,
                        "confidence": "exact"
                        if (clean_loc and printed_value)
                        else ("page-only" if clean_loc else "none"),
                    }

                # 2. iXBRL HTML / XHTML anchor index (SEC & ESEF)
                if (
                    ("html" in mime or "xhtml" in mime)
                    and doc.source_sha256
                    and service.cas.has(doc.source_sha256)
                    and (fact_id or concept)
                ):
                    from filings_library.extractor.html_ixbrl import extract_ixbrl_fact_anchors

                    cached = _ixbrl_anchor_cache.get(doc.source_sha256)
                    if cached is None:
                        raw_bytes = service.cas.get_bytes(doc.source_sha256)
                        cached = extract_ixbrl_fact_anchors(raw_bytes)
                        if len(_ixbrl_anchor_cache) >= 24:
                            _ixbrl_anchor_cache.pop(next(iter(_ixbrl_anchor_cache)))
                        _ixbrl_anchor_cache[doc.source_sha256] = cached

                    by_id: dict[str, Any] = cached.get("by_id") or {}
                    by_concept: dict[str, list[dict[str, Any]]] = cached.get("by_concept") or {}
                    chosen: dict[str, Any] | None = None
                    match_count = 0

                    if fact_id and fact_id in by_id:
                        chosen = by_id[fact_id]
                        match_count = len(by_concept.get(str(chosen.get("name") or ""), [chosen]))
                    elif concept:
                        cands = by_concept.get(concept) or []
                        if not cands and ":" in concept:
                            local = concept.split(":", 1)[-1]
                            for k, v in by_concept.items():
                                if k.split(":", 1)[-1] == local:
                                    cands = v
                                    break
                        if not cands and target_val is not None:
                            # Extension QName renamed across years (e.g. Italian ext: -> English isp:):
                            # fall back to exact scaled numeric match across all iXBRL facts.
                            val_cands: list[dict[str, Any]] = []
                            for facts_list in by_concept.values():
                                for a in facts_list:
                                    pvs = _parse_cell_floats(str(a.get("printed_text") or ""))
                                    if not pvs:
                                        continue
                                    sc = a.get("scale")
                                    mult = 10.0 ** int(sc) if isinstance(sc, int) else 1.0
                                    if any(
                                        abs(abs(pv * mult) - abs(target_val))
                                        <= max(1.0, abs(target_val) * 1e-3)
                                        for pv in pvs
                                    ):
                                        val_cands.append(a)
                            cands = val_cands
                        if cands:
                            # Filter by numeric match when target_val is known
                            filtered = cands
                            if target_val is not None:
                                num_hits = []
                                for a in cands:
                                    pvs = _parse_cell_floats(str(a.get("printed_text") or ""))
                                    if not pvs:
                                        continue
                                    sc = a.get("scale")
                                    mult = 10.0 ** int(sc) if isinstance(sc, int) else 1.0
                                    if any(
                                        abs(abs(pv * mult) - abs(target_val))
                                        <= max(1.0, abs(target_val) * 1e-3)
                                        for pv in pvs
                                    ):
                                        num_hits.append(a)
                                if num_hits:
                                    filtered = num_hits
                            if len(filtered) > 1 and target_year:
                                yr_hits = [
                                    a
                                    for a in filtered
                                    if target_year in str(a.get("context_ref") or "")
                                ]
                                if yr_hits:
                                    filtered = yr_hits
                            match_count = len(filtered)
                            chosen = max(filtered, key=_anchor_priority)

                    if chosen is not None:
                        sec_loc = str(chosen.get("section_locator") or "")
                        t_idx = chosen.get("table_idx")
                        if isinstance(t_idx, int):
                            mapped = _map_section_table_to_chunk(expanded, sec_loc, t_idx)
                            chunk_loc = mapped[0] if mapped else sec_loc
                            chunk_t_idx = mapped[1] if mapped else t_idx
                            return {
                                "document_id": document_id,
                                "locator": chunk_loc,
                                "table_idx": chunk_t_idx,
                                "row_idx": chosen.get("row_idx"),
                                "col_idx": chosen.get("col_idx"),
                                "printed_text": chosen.get("printed_text"),
                                "match_count": match_count,
                                "confidence": "exact",
                            }
                        resolved_chunk_loc = _map_section_text_to_chunk(
                            expanded,
                            sec_loc,
                            str(chosen.get("printed_text") or printed_value),
                            label,
                            concept,
                        )
                        return {
                            "document_id": document_id,
                            "locator": resolved_chunk_loc,
                            "table_idx": None,
                            "row_idx": None,
                            "col_idx": None,
                            "printed_text": chosen.get("printed_text"),
                            "match_count": match_count,
                            "confidence": "exact",
                        }

                # 3. Markdown pipe-table numeric-tolerance match (Databooks & non-iXBRL HTML)
                cand_chunks = [
                    s
                    for s in expanded
                    if not locator_hint
                    or locator_hint.startswith("esef:")
                    or s.locator == locator_hint
                    or s.parent_locator == locator_hint
                ]
                if not cand_chunks:
                    cand_chunks = expanded
                label_words = [
                    w for w in re.sub(r"[^a-z0-9]+", " ", label.lower()).split() if len(w) >= 2
                ]
                expected_nums: list[float] = []
                if printed_value:
                    pv_f = _parse_cell_float(printed_value)
                    if pv_f is not None:
                        expected_nums.append(pv_f)
                if target_val is not None:
                    scales = [target_scale] if target_scale else []
                    for sc in (1.0, 1e3, 1e6, 1e9):
                        if sc not in scales:
                            scales.append(sc)
                    for sc in scales:
                        expected_nums.append(target_val / sc)

                best: tuple[float, dict[str, Any]] | None = None
                if expected_nums:
                    for ch in cand_chunks:
                        tables = _parse_md_tables(ch.markdown)
                        for t_idx, (_headers, rows) in enumerate(tables):
                            for r_idx, row in enumerate(rows):
                                if not row:
                                    continue
                                r_label = row[0].lower()
                                l_score = (
                                    sum(1 for w in label_words if w in r_label) / len(label_words)
                                    if label_words
                                    else 0.0
                                )
                                for c_idx in range(1, len(row)):
                                    cell_raw = row[c_idx]
                                    c_val = _parse_cell_float(cell_raw)
                                    if c_val is None:
                                        continue
                                    for exp in expected_nums:
                                        tol = max(1e-3, abs(exp) * 5e-4)
                                        if abs(abs(c_val) - abs(exp)) <= tol:
                                            exact_sign = 1.0 if (c_val * exp >= 0) else 0.0
                                            score = l_score * 4.0 + exact_sign + 1.0
                                            if best is None or score > best[0]:
                                                best = (
                                                    score,
                                                    {
                                                        "document_id": document_id,
                                                        "locator": ch.locator,
                                                        "table_idx": t_idx,
                                                        "row_idx": r_idx,
                                                        "col_idx": c_idx,
                                                        "printed_text": cell_raw,
                                                        "match_count": 1,
                                                        "confidence": "exact",
                                                    },
                                                )
                                            break
                if best is not None:
                    return best[1]

                fallback_loc = (
                    locator_hint
                    if (locator_hint and not locator_hint.startswith("esef:"))
                    else (expanded[0].locator if expanded else "")
                )
                return {
                    "document_id": document_id,
                    "locator": fallback_loc,
                    "table_idx": None,
                    "row_idx": None,
                    "col_idx": None,
                    "printed_text": printed_value or None,
                    "match_count": 0,
                    "confidence": "page-only" if fallback_loc else "none",
                }

            result = await service._run_db(_resolve)
        except HubUnavailableError as exc:
            return _json({"error": "hub_unavailable", "detail": str(exc)}, 503)
        if result is None:
            return _json({"error": "not_found"}, 404)
        return _json(result)

    async def _api_document_section(request: Request) -> Response:
        if request.query_params.get("locate") in ("1", "true", "True"):
            return await _api_document_locate_fact(request)
        subject, _, err = _require_subject_api(request)
        if err is not None or subject is None:
            return err or _json({"error": "unauthorized"}, 401)
        document_id = request.path_params["document_id"]
        locator = (request.query_params.get("locator") or "").strip()
        query = (request.query_params.get("q") or "").strip()
        try:
            allowed = await service._allowed_keys(subject)

            def _load() -> dict[str, Any] | None:
                doc = service.store.get_document(document_id)
                if doc is None or doc.source_key not in allowed:
                    return None
                expanded = expand_sections_for_reader(service.store.get_sections(document_id))
                if not expanded:
                    return {
                        "document_id": document_id,
                        "locator": "",
                        "title": doc.title,
                        "markdown": "",
                        "citation": f"[{doc.source_key} {doc.form_type} {doc.filing_date}]",
                        "viewer_url": build_viewer_url(public_base_url, document_id),
                    }
                chosen = next(
                    (s for s in expanded if s.locator == locator or s.parent_locator == locator),
                    expanded[0],
                )
                company = service.store.get_company(doc.source_key)
                label_ticker = company.ticker if company and company.ticker else doc.source_key
                disp_form = format_display_form_type(doc.form_type, str(doc.adapter))
                period = doc.period_end or doc.filing_date
                return {
                    "document_id": document_id,
                    "locator": chosen.locator,
                    "parent_locator": chosen.parent_locator,
                    "title": chosen.title,
                    "ordinal": chosen.ordinal,
                    "ocr_used": chosen.ocr_used,
                    "markdown": chosen.markdown,
                    "hit_count": count_query_hits(chosen.markdown, query) if query else 0,
                    "citation": f"[{label_ticker} {disp_form} {period} · {chosen.locator}]",
                    "viewer_url": build_viewer_url(
                        public_base_url, document_id, locator=chosen.locator, query=query or None
                    ),
                }

            result = await service._run_db(_load)
        except HubUnavailableError as exc:
            return _json({"error": "hub_unavailable", "detail": str(exc)}, 503)
        if result is None:
            return _json({"error": "not_found"}, 404)
        return _json(result)

    async def _api_document_diff(request: Request) -> Response:
        subject, _, err = _require_subject_api(request)
        if err is not None or subject is None:
            return err or _json({"error": "unauthorized"}, 401)
        new_id = request.path_params["document_id"]
        old_id = request.path_params["other_id"]
        locator = (request.query_params.get("locator") or "").strip()
        changes_only = request.query_params.get("changes_only", "1") not in ("0", "false", "False")
        try:
            allowed = await service._allowed_keys(subject)

            def _load() -> dict[str, Any] | None:
                new_doc = service.store.get_document(new_id)
                old_doc = service.store.get_document(old_id)
                if (
                    new_doc is None
                    or old_doc is None
                    or new_doc.source_key not in allowed
                    or old_doc.source_key not in allowed
                ):
                    return None
                new_secs = expand_sections_for_reader(service.store.get_sections(new_id))
                old_secs = expand_sections_for_reader(service.store.get_sections(old_id))
                new_match = next(
                    (s for s in new_secs if s.locator == locator or s.parent_locator == locator),
                    new_secs[0] if new_secs else None,
                )
                old_match = next(
                    (
                        s
                        for s in old_secs
                        if new_match is not None
                        and (
                            s.locator == new_match.locator
                            or s.parent_locator == new_match.parent_locator
                            or (s.title and s.title.lower() == new_match.title.lower())
                        )
                    ),
                    None,
                )
                diff_payload = compute_section_diff(
                    old_match.markdown if old_match else "",
                    new_match.markdown if new_match else "",
                    changes_only=changes_only,
                )
                return {
                    "new_document_id": new_id,
                    "old_document_id": old_id,
                    "new_filing_date": new_doc.filing_date,
                    "old_filing_date": old_doc.filing_date,
                    "locator": new_match.locator if new_match else locator,
                    "matched_old_locator": old_match.locator if old_match else None,
                    "changes_only": changes_only,
                    **diff_payload,
                }

            result = await service._run_db(_load)
        except HubUnavailableError as exc:
            return _json({"error": "hub_unavailable", "detail": str(exc)}, 503)
        if result is None:
            return _json({"error": "not_found"}, 404)
        return _json(result)

    def _parse_max_periods(raw: str | None, *, default: int, cap: int = 24) -> int:
        if raw is None or not raw.strip():
            return default
        try:
            parsed = int(raw.strip())
        except ValueError:
            return default
        return max(1, min(parsed, cap))

    async def _api_company_facts(request: Request) -> Response:
        subject, _, err = _require_subject_api(request)
        if err is not None or subject is None:
            return err or _json({"error": "unauthorized"}, 401)
        source_key = request.path_params["source_key"]
        raw_periodicity = (request.query_params.get("periodicity") or "annual").strip().lower()
        periodicity: Literal["combined", "annual", "quarterly"] = (
            "combined"
            if raw_periodicity == "combined"
            else ("quarterly" if raw_periodicity == "quarterly" else "annual")
        )
        raw_template = (request.query_params.get("template") or "auto").strip().lower()
        template: Literal["auto", "corporate", "bank"] = (
            "bank"
            if raw_template == "bank"
            else ("corporate" if raw_template == "corporate" else "auto")
        )
        max_periods = _parse_max_periods(
            request.query_params.get("max_periods"),
            default=20 if periodicity == "quarterly" else 10,
        )
        try:
            result = await service.statements(
                subject,
                source_key,
                periodicity=periodicity,
                template=template,
                max_periods=max_periods,
            )
        except DocumentNotFoundError:
            return _json({"error": "not_found"}, 404)
        except HubUnavailableError as exc:
            return _json({"error": "hub_unavailable", "detail": str(exc)}, 503)
        return _json(result)

    async def _api_company_financials_xlsx(request: Request) -> Response:
        subject, _, err = _require_subject_api(request)
        if err is not None or subject is None:
            return err or _json({"error": "unauthorized"}, 401)
        source_key = request.path_params["source_key"]
        raw_periodicity = (request.query_params.get("periodicity") or "combined").strip().lower()
        periodicity: Literal["combined", "annual", "quarterly"] = (
            "annual"
            if raw_periodicity == "annual"
            else ("quarterly" if raw_periodicity == "quarterly" else "combined")
        )
        max_periods = _parse_max_periods(
            request.query_params.get("max_periods"),
            default=20 if periodicity == "quarterly" else 12,
        )
        try:
            filename, xlsx_bytes = await service.export_financials_xlsx(
                subject,
                source_key,
                periodicity=periodicity,
                max_periods=max_periods,
                public_base_url=public_base_url,
            )
        except DocumentNotFoundError:
            return _json({"error": "not_found"}, 404)
        except HubUnavailableError as exc:
            return _json({"error": "hub_unavailable", "detail": str(exc)}, 503)
        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                **API_SECURITY_HEADERS,
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )

    async def _api_company_as_reported(request: Request) -> Response:
        subject, _, err = _require_subject_api(request)
        if err is not None or subject is None:
            return err or _json({"error": "unauthorized"}, 401)
        source_key = request.path_params["source_key"]
        raw_stmt = (request.query_params.get("statement") or "pnl").strip().lower()
        statement: Literal["pnl", "bs", "cf"] = (
            "bs" if raw_stmt == "bs" else ("cf" if raw_stmt == "cf" else "pnl")
        )
        raw_periodicity = (request.query_params.get("periodicity") or "annual").strip().lower()
        periodicity: Literal["annual", "quarterly", "interim"] = (
            "quarterly"
            if raw_periodicity == "quarterly"
            else ("interim" if raw_periodicity == "interim" else "annual")
        )
        raw_cf_mode = (request.query_params.get("cf_mode") or "ytd").strip().lower()
        cf_mode: Literal["ytd", "standalone"] = (
            "standalone" if raw_cf_mode == "standalone" else "ytd"
        )
        max_periods = _parse_max_periods(
            request.query_params.get("max_periods"),
            default=16 if periodicity == "quarterly" else 8,
        )
        try:
            result = await service.as_reported_statements(
                subject,
                source_key,
                statement=statement,
                periodicity=periodicity,
                cf_mode=cf_mode,
                max_periods=max_periods,
            )
        except DocumentNotFoundError:
            return _json({"error": "not_found"}, 404)
        except HubUnavailableError as exc:
            return _json({"error": "hub_unavailable", "detail": str(exc)}, 503)
        return _json(result)

    async def _api_company_as_reported_xlsx(request: Request) -> Response:
        subject, _, err = _require_subject_api(request)
        if err is not None or subject is None:
            return err or _json({"error": "unauthorized"}, 401)
        source_key = request.path_params["source_key"]
        raw_periodicity = (request.query_params.get("periodicity") or "annual").strip().lower()
        periodicity: Literal["annual", "quarterly", "interim"] = (
            "quarterly"
            if raw_periodicity == "quarterly"
            else ("interim" if raw_periodicity == "interim" else "annual")
        )
        raw_cf_mode = (request.query_params.get("cf_mode") or "ytd").strip().lower()
        cf_mode: Literal["ytd", "standalone"] = (
            "standalone" if raw_cf_mode == "standalone" else "ytd"
        )
        max_periods = _parse_max_periods(
            request.query_params.get("max_periods"),
            default=20 if periodicity == "quarterly" else 10,
        )
        try:
            filename, xlsx_bytes = await service.export_as_reported_xlsx(
                subject,
                source_key,
                periodicity=periodicity,
                cf_mode=cf_mode,
                max_periods=max_periods,
                public_base_url=public_base_url,
            )
        except DocumentNotFoundError:
            return _json({"error": "not_found"}, 404)
        except HubUnavailableError as exc:
            return _json({"error": "hub_unavailable", "detail": str(exc)}, 503)
        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                **API_SECURITY_HEADERS,
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )

    async def _api_document_raw(request: Request) -> Response:
        subject, _, err = _require_subject_api(request)
        if err is not None or subject is None:
            return err or _json({"error": "unauthorized"}, 401)
        document_id = request.path_params["document_id"]
        req_format = (request.query_params.get("format") or "").strip().lower()
        req_page_raw = (request.query_params.get("page") or "").strip()
        if req_format == "webp":
            try:
                req_page = int(req_page_raw)
            except ValueError:
                return _json({"error": "invalid_page"}, 400)
            if req_page < 1 or req_page > 10000:
                return _json({"error": "invalid_page"}, 400)
            try:
                allowed = await service._allowed_keys(subject)

                def _load_webp() -> bytes | None:
                    from filings_library.models import ArtifactKind
                    from filings_library.pdf_proof import PDF_PROOF_VERSION, webp_converter_id

                    doc = service.store.get_document(document_id)
                    if doc is None or doc.source_key not in allowed or not doc.source_sha256:
                        return None
                    art = service.store.get_artifact(
                        source_sha256=doc.source_sha256,
                        kind=ArtifactKind.PDF_PAGE_WEBP,
                        converter_id=webp_converter_id(req_page),
                        converter_version=PDF_PROOF_VERSION,
                    )
                    if art is None:
                        return None
                    sha = str(art["artifact_sha256"])
                    if not service.cas.has(sha):
                        return None
                    return service.cas.get_bytes(sha)

                webp_bytes = await service._run_db(_load_webp)
            except HubUnavailableError as exc:
                return _json({"error": "hub_unavailable", "detail": str(exc)}, 503)
            if webp_bytes is None:
                return _json({"error": "not_found"}, 404)
            return Response(
                content=webp_bytes,
                media_type="image/webp",
                headers={
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "no-referrer",
                },
            )
        try:
            allowed = await service._allowed_keys(subject)

            def _load() -> tuple[DocumentRecord, bytes] | None:
                doc = service.store.get_document(document_id)
                if doc is None or doc.source_key not in allowed:
                    return None
                if not service.cas.has(doc.source_sha256):
                    return None
                return doc, service.cas.get_bytes(doc.source_sha256)

            loaded = await service._run_db(_load)
        except HubUnavailableError as exc:
            return _json({"error": "hub_unavailable", "detail": str(exc)}, 503)
        if loaded is None:
            return _json({"error": "not_found"}, 404)
        doc, payload = loaded
        mime = (doc.source_mime or "application/octet-stream").split(";")[0].strip().lower()
        filename = _sanitize_download_filename(doc)
        headers = {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Content-Disposition": f'inline; filename="{filename}"',
        }
        if mime in ("text/html", "application/xhtml+xml"):
            if allow_inline_html:
                # Strictly sandbox untrusted issuer HTML: zero JS execution, zero cookies, zero network.
                headers["Content-Security-Policy"] = (
                    "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'; frame-ancestors 'self'"
                )
                media_type = "text/html; charset=utf-8"
            else:
                # Never inline-render untrusted issuer HTML on an origin that has write endpoints.
                headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
                headers["Content-Disposition"] = f'attachment; filename="{filename}"'
                media_type = "application/octet-stream"
        elif mime == "application/pdf":
            headers["Content-Security-Policy"] = (
                "default-src 'none'; object-src 'self'; frame-ancestors 'self'"
            )
            media_type = "application/pdf"
        else:
            headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
            headers["Content-Disposition"] = f'attachment; filename="{filename}"'
            media_type = "application/octet-stream"
        return Response(content=payload, media_type=media_type, headers=headers)

    async def _serve_spa(request: Request) -> Response:
        who = _resolve_identity(request)
        if not who or not who.get("sub"):
            if browser_auth is not None:
                next_url = request.url.path
                if request.url.query:
                    next_url = f"{next_url}?{request.url.query}"
                return RedirectResponse(
                    f"/connections/login?next={quote(next_url, safe='')}",
                    status_code=303,
                    headers={"Cache-Control": "no-store"},
                )
            return JSONResponse(
                {"error": "unauthorized", "detail": "Web UI authentication is not configured"},
                status_code=401,
                headers=API_SECURITY_HEADERS,
            )
        index_file = resolved_static / "index.html"
        if not index_file.is_file():
            return HTMLResponse(
                connection_page(
                    "Filings Library",
                    "<article><p>Web workspace assets are not built.</p></article>",
                    suite=browser_auth.suite(request) if browser_auth is not None else None,
                ),
                status_code=503,
                headers=PAGE_HEADERS,
            )
        return HTMLResponse(
            content=_render_spa_shell(
                index_file.read_text(encoding="utf-8"),
                shell_config,
                suite=browser_auth.suite(request) if browser_auth is not None else None,
            ),
            headers=PAGE_SECURITY_HEADERS,
        )

    async def _serve_asset(request: Request) -> Response:
        # Static assets require no secrets, but still prevent path traversal.
        rel = request.path_params["asset_path"]
        assets_root = (resolved_static / "assets").resolve()
        candidate = (assets_root / rel).resolve()
        if not candidate.is_relative_to(assets_root) or not candidate.is_file():
            return Response(status_code=404, headers=API_SECURITY_HEADERS)
        suffix = candidate.suffix.lower()
        media_types = {
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
            ".json": "application/json; charset=utf-8",
            ".woff2": "font/woff2",
        }
        raw_bytes = candidate.read_bytes()
        etag = f'"{hashlib.sha256(raw_bytes).hexdigest()[:16]}"'
        asset_headers = {
            "Cache-Control": "no-cache",
            "ETag": etag,
            "X-Content-Type-Options": "nosniff",
        }
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=asset_headers)
        return Response(
            content=raw_bytes,
            media_type=media_types.get(suffix, "application/octet-stream"),
            headers=asset_headers,
        )

    async def _connections_home(request: Request) -> Response:
        who = _resolve_identity(request)
        if not who or not who.get("sub"):
            if browser_auth is not None:
                return RedirectResponse(
                    "/connections/login",
                    status_code=303,
                    headers={"Cache-Control": "no-store"},
                )
            return JSONResponse(
                {"error": "unauthorized", "detail": "Web UI authentication is not configured"},
                status_code=401,
                headers=API_SECURITY_HEADERS,
            )
        return RedirectResponse(
            "/",
            status_code=308,
            headers={"Cache-Control": "no-store"},
        )

    def _guard(
        handler: Callable[[Request], Awaitable[Response]],
    ) -> Callable[[Request], Awaitable[Response]]:
        if admission_check is None:
            return handler

        async def _wrapped(request: Request) -> Response:
            who = _resolve_identity(request)
            if who and who.get("sub"):
                denied = await admission_check(request)
                if denied is not None:
                    return denied
            return await handler(request)

        return _wrapped

    routes: list[BaseRoute] = [
        Route("/api/me", _guard(_api_me), methods=["GET"]),
        Route("/api/companies", _guard(_api_companies), methods=["GET"]),
        Route("/api/companies/{source_key}/facts", _guard(_api_company_facts), methods=["GET"]),
        Route(
            "/api/companies/{source_key}/financials.xlsx",
            _guard(_api_company_financials_xlsx),
            methods=["GET"],
        ),
        Route(
            "/api/companies/{source_key}/as-reported",
            _guard(_api_company_as_reported),
            methods=["GET"],
        ),
        Route(
            "/api/companies/{source_key}/as-reported.xlsx",
            _guard(_api_company_as_reported_xlsx),
            methods=["GET"],
        ),
        Route("/api/documents", _guard(_api_documents), methods=["GET"]),
        Route("/api/documents/{document_id}", _guard(_api_document_detail), methods=["GET"]),
        Route(
            "/api/documents/{document_id}/locate-fact",
            _guard(_api_document_locate_fact),
            methods=["GET"],
        ),
        Route(
            "/api/documents/{document_id}/section",
            _guard(_api_document_section),
            methods=["GET"],
        ),
        Route(
            "/api/documents/{document_id}/diff/{other_id}",
            _guard(_api_document_diff),
            methods=["GET"],
        ),
        Route("/api/documents/{document_id}/raw", _guard(_api_document_raw), methods=["GET"]),
        Route("/api/search", _guard(_api_search), methods=["GET"]),
        Route("/assets/{asset_path:path}", _serve_asset, methods=["GET"]),
        Route("/d/{document_id}", _guard(_serve_spa), methods=["GET"]),
    ]
    if spa_prefix_route:
        clean_prefix = spa_prefix_route.rstrip("/")
        routes.append(Route(clean_prefix, _guard(_serve_spa), methods=["GET"]))
        routes.append(Route(f"{clean_prefix}/", _guard(_serve_spa), methods=["GET"]))
    if include_connections_routes:
        routes.append(Route("/connections", _connections_home, methods=["GET"]))
        routes.append(Route("/connections/", _connections_home, methods=["GET"]))
    if include_root_route:
        routes.append(Route("/", _serve_spa, methods=["GET"]))
    if browser_auth is not None and include_connections_routes:
        routes.extend(browser_auth.routes("/connections"))
    return routes
