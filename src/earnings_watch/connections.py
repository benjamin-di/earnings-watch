"""Connections UI, private calendar subscriptions, and read-only internal targets API."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
import hmac
import html
from importlib import resources
import json
import os
from urllib.parse import quote, urlencode, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from signin_window.oidc import BrowserAuth, OIDCConfig
from starlette.applications import Starlette
from starlette.datastructures import UploadFile
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import BaseRoute, Mount, Route

from . import interests, notify
from .composition import open_service
from .errors import EarningsError
from .http_server import AuthenticatedApp
from .ir_harvest import (
    MAX_IR_ASSET_BYTES,
    _source_hosts,
    is_valid_asset_id,
    normalize_media_type,
    read_cached_ir_asset,
    write_cached_ir_asset,
)
from .model.urls import apex_domain, public_url
from .presentation import format_event_summary, format_utc_slot, group_upcoming_calendar
from .render import _safe_url, render_email
from .store import accounts
from .store.database import Catalogue, LibraryReader, PersonalStore, integrity, people
from .transport import IdentityDirectory, Transport
from .ui import HUB_CSP, hub_page, renderer_options

MAX_BODY = 65536
MAX_NEWS_LINKS_BODY = 512 * 1024
MAX_NEWS_LINKS_ITEMS = 200
_VIEWS = frozenset({"upcoming", "companies", "digests", "calendar", "preview"})
_FILTERS = frozenset({"all", "holdings", "watchlist", "earnings"})
_SCOPES = frozenset({"all", "holdings", "watchlist"})
_TYPES = frozenset({"all", "earnings", "other"})
_DISPLAYS = frozenset({"agenda", "month"})
_STATIC_ASSETS = {
    "app.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
}
_COMMON_TIMEZONES = (
    "UTC",
    "America/New_York",
    "America/Chicago",
    "America/Los_Angeles",
    "Europe/London",
    "Europe/Berlin",
    "Europe/Zurich",
    "Europe/Paris",
    "Asia/Hong_Kong",
    "Asia/Singapore",
    "Asia/Tokyo",
    "Australia/Sydney",
)
_ALL_IANA_TIMEZONES = tuple(
    sorted(
        tz
        for tz in available_timezones()
        if "/" in tz and not tz.startswith("Etc/") and tz not in _COMMON_TIMEZONES
    )
)


def _is_windows_client(headers) -> bool:
    platform = headers.get("sec-ch-ua-platform", "").strip().strip('"').lower()
    if platform:
        return platform == "windows"
    return "windows" in headers.get("user-agent", "").lower()


def _render_timezone_select(selected_tz: str) -> str:
    def _opt(tz: str) -> str:
        sel = " selected" if tz == selected_tz else ""
        esc = html.escape(tz, quote=True)
        return f'<option value="{esc}"{sel}>{html.escape(tz)}</option>'

    common = list(_COMMON_TIMEZONES)
    if (
        selected_tz
        and selected_tz not in _COMMON_TIMEZONES
        and selected_tz not in _ALL_IANA_TIMEZONES
    ):
        common.insert(0, selected_tz)
    common_opts = "".join(_opt(tz) for tz in common)
    all_opts = "".join(_opt(tz) for tz in _ALL_IANA_TIMEZONES)
    return (
        '<select id="pref-tz" name="timezone" required>'
        f'<optgroup label="Common">{common_opts}</optgroup>'
        f'<optgroup label="All timezones">{all_opts}</optgroup>'
        "</select>"
    )


def _render_hour_select(selected_hour: int) -> str:
    options = "".join(
        f'<option value="{h}"'
        + (" selected" if h == selected_hour else "")
        + f">{h:02d}:00</option>"
        for h in range(24)
    )
    return f'<select id="pref-hour" name="hour" required>{options}</select>'


def _wants_json(request) -> bool:
    return "application/json" in request.headers.get("accept", "").lower()


def _hub_html(content: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        content,
        status_code=status_code,
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": HUB_CSP,
        },
    )


def _valid_bearer(headers, env_names: list[str]) -> bool:
    if hasattr(headers, "getlist"):
        auth_headers = headers.getlist("authorization")
        if len(auth_headers) != 1:
            return False
        auth_header = auth_headers[0]
    elif isinstance(headers, dict):
        auth_header = headers.get("authorization", "")
    else:
        auth_headers = [
            (v.decode("latin-1") if isinstance(v, bytes) else str(v))
            for k, v in headers
            if (k.decode("latin-1") if isinstance(k, bytes) else str(k)).lower() == "authorization"
        ]
        if len(auth_headers) != 1:
            return False
        auth_header = auth_headers[0]
    token = auth_header[7:] if auth_header.startswith("Bearer ") else ""
    if len(token) < 32:
        return False
    configured = [os.environ.get(name, "") for name in env_names]
    return any(len(t) >= 32 and hmac.compare_digest(token.encode(), t.encode()) for t in configured)


def _build_company_queries(name: str, ticker: str) -> list[str]:
    queries: list[str] = []
    for candidate in (name.strip(), ticker.strip()):
        if candidate and candidate not in queries:
            queries.append(candidate)
    return queries


async def _targets_payload(settings, directory) -> dict:
    generated_at = datetime.now(timezone.utc).isoformat()
    result_people: list[dict] = []
    for person_row in await asyncio.to_thread(people, settings.db):
        subject = person_row["id"]
        if directory is not None:
            info = await directory.resolve(subject)
            if not info["admitted"] or info["disabled"]:
                continue
            email = str(info.get("email") or "")
            portfolio_admitted = bool(info.get("portfolio_admitted") is True)
        else:
            email = await asyncio.to_thread(accounts.remembered_email, settings.db, subject)
            portfolio_admitted = False
        prof = await asyncio.to_thread(accounts.profile, settings.db, subject)
        prefs = prof["settings"]
        follows = await asyncio.to_thread(lambda: PersonalStore(settings.db, subject).follows())
        if directory is None:
            portfolio_admitted = any(r["origin"].startswith("holdings:") for r in follows)
        muted = await asyncio.to_thread(accounts.mutes, settings.db, subject)
        news_mutes = set(prefs.get("news_mutes") or [])
        by_pair: dict[tuple[str, str], dict] = {}
        for row in follows:
            is_holding = row["origin"].startswith("holdings:")
            if is_holding and not portfolio_admitted:
                continue
            origin = "holding" if is_holding else "watchlist"
            ticker = row["ticker"]
            exchange = row["exchange"]
            hints = json.loads(row.get("hints") or "{}")
            name = (row.get("company_name") or hints.get("name") or ticker).strip() or ticker
            cal_muted = (ticker, exchange) in muted or (ticker, "") in muted
            news_muted = f"{ticker}:{exchange}" in news_mutes or f"{ticker}:" in news_mutes
            entry = {
                "source_key": row.get("source_key") or None,
                "ticker": ticker,
                "exchange": exchange,
                "name": name,
                "queries": _build_company_queries(name, ticker),
                "origin": origin,
                "state": row["state"],
                "calendar": not cal_muted,
                "news": not news_muted,
            }
            pair = (ticker, exchange)
            existing = by_pair.get(pair)
            if existing is None or (origin == "holding" and existing["origin"] != "holding"):
                by_pair[pair] = entry
        scope = str(prefs.get("news_scope") or "both")
        if not portfolio_admitted:
            scope = "watchlist"
        result_people.append(
            {
                "person": subject,
                "email": email,
                "timezone": prof["timezone"],
                "portfolio_admitted": portfolio_admitted,
                "news_digest": {
                    "enabled": bool(prefs.get("news_digest", False)),
                    "cadence": str(prefs.get("news_cadence") or "twice_daily"),
                    "weekdays_only": bool(prefs.get("news_weekdays_only", False)),
                    "pause_until": str(prefs.get("news_pause_until") or ""),
                    "scope": scope,
                },
                "companies": list(by_pair.values()),
            }
        )
    return {"schema": 1, "generated_at": generated_at, "people": result_people}


_ROLE_TO_CATEGORY: dict[str, str] = {
    "release": "results_release",
    "results_release": "results_release",
    "earnings_release": "results_release",
    "press_release": "results_release",
    "statements": "financial_statements",
    "financial_statements": "financial_statements",
    "presentation": "presentation",
    "slides": "presentation",
    "deck": "presentation",
    "transcript": "transcript",
    "prepared_remarks": "transcript",
    "databook": "databook",
    "spreadsheet": "databook",
}


async def _library_targets_payload(settings, directory, *, schema_version: int = 1) -> dict:
    generated_at = datetime.now(timezone.utc).isoformat()
    library = LibraryReader(settings.db)
    sources_by_key = {source.key: source for source in library.sources()}
    event_to_source = {ev["id"]: ev["issuer_key"] for ev in library.events()}
    docs_by_source: dict[str, list[dict]] = {}
    for doc in library.documents():
        if doc.get("verified") is not True:
            continue
        source_key = event_to_source.get(str(doc.get("event_id") or ""))
        if not source_key:
            continue
        role_val = str(doc.get("role") or "")
        entry = {
            "id": str(doc.get("id") or ""),
            "event_id": str(doc.get("event_id") or ""),
            "url": str(doc.get("url") or ""),
            "title": str(doc.get("title") or ""),
            "role": role_val,
            "first_seen": str(doc.get("first_seen") or ""),
        }
        if schema_version == 2:
            entry["category"] = _ROLE_TO_CATEGORY.get(role_val.strip().lower(), "other")
        docs_by_source.setdefault(source_key, []).append(entry)

    ir_assets_by_source: dict[str, list[dict]] = {}
    if schema_version == 2:
        for asset in library.ir_assets():
            skey = str(asset.get("source_key") or "")
            if not skey:
                continue
            cat = str(asset.get("category") or "other")
            ir_assets_by_source.setdefault(skey, []).append(
                {
                    "id": str(asset.get("id") or ""),
                    "event_id": str(asset.get("event_id") or ""),
                    "url": str(asset.get("url") or ""),
                    "title": str(asset.get("title") or ""),
                    "role": str(asset.get("role") or cat),
                    "category": cat,
                    "published_date": asset.get("published_date"),
                    "period": asset.get("period"),
                    "evidence_url": str(asset.get("evidence_url") or ""),
                    "first_seen": str(asset.get("first_seen") or ""),
                }
            )

    active_source_keys: set[str] = set()
    scopes: list[dict] = []
    for person_row in await asyncio.to_thread(people, settings.db):
        subject = person_row["id"]
        if directory is not None:
            info = await directory.resolve(subject)
            if not info["admitted"] or info["disabled"]:
                continue
            portfolio_admitted = bool(info.get("portfolio_admitted") is True)
        else:
            portfolio_admitted = False
        follows = await asyncio.to_thread(lambda: PersonalStore(settings.db, subject).follows())
        if directory is None:
            portfolio_admitted = any(r["origin"].startswith("holdings:") for r in follows)
        person_keys: set[str] = set()
        for row in follows:
            if row["origin"].startswith("holdings:") and not portfolio_admitted:
                continue
            source_key = row.get("source_key")
            if source_key and source_key in sources_by_key:
                person_keys.add(source_key)
                active_source_keys.add(source_key)
        scopes.append({"person": subject, "source_keys": sorted(person_keys)})

    if schema_version == 2:
        peer_keys = library.peer_keys() & sources_by_key.keys()
        v2_companies: list[dict] = [
            {
                "source_key": source.key,
                "ticker": source.ticker,
                "exchange": source.exchange or "",
                "name": source.name,
                "isin": source.isin,
                "sec_cik": source.sec_cik,
                "hkex_stock_id": source.hkex_stock_id,
                "lei": source.lei,
                "fy_end_month": source.fy_end_month,
                "period_scheme": source.period_scheme.value,
                "ir_urls": {
                    "calendar": source.calendar_url,
                    "results": source.results_url,
                    "announcements": source.announcements_url,
                    "presentations": source.presentations_url,
                    "transcripts": source.transcripts_url,
                    "archive": source.archive_url,
                    "extra": [],
                },
                "verified_documents": docs_by_source.get(source.key, []),
                "ir_assets": ir_assets_by_source.get(source.key, []),
                "followed": source.key in active_source_keys,
            }
            for source_key in sorted(active_source_keys | peer_keys)
            for source in (sources_by_key[source_key],)
        ]
        return {
            "schema": 2,
            "generated_at": generated_at,
            "companies": v2_companies,
            "scopes": scopes,
            "peer_source_keys": sorted(peer_keys),
        }

    companies: list[dict] = []
    for source_key in sorted(active_source_keys):
        source = sources_by_key[source_key]
        ir_urls: list[str] = []
        for raw_url in (source.calendar_url, source.results_url, source.announcements_url):
            url = (raw_url or "").strip()
            if url and url not in ir_urls:
                ir_urls.append(url)
        companies.append(
            {
                "source_key": source.key,
                "ticker": source.ticker,
                "exchange": source.exchange or "",
                "name": source.name,
                "isin": source.isin,
                "sec_cik": source.sec_cik,
                "hkex_stock_id": source.hkex_stock_id,
                "lei": source.lei,
                "ir_urls": ir_urls,
                "verified_documents": docs_by_source.get(source.key, []),
            }
        )

    return {
        "schema": 1,
        "generated_at": generated_at,
        "companies": companies,
        "scopes": scopes,
    }


# A year's balance sheet is replaced within some four months of the next year end.
_OUTDATED_AFTER_DAYS = 500


def _is_outdated(period_end: str, today: date | None = None) -> bool:
    try:
        age = (today or datetime.now(timezone.utc).date()) - date.fromisoformat(period_end)
    except ValueError:
        return False
    return age.days > _OUTDATED_AFTER_DAYS


def _current_bank_valuation(val: dict | None) -> dict | None:
    """Apply the same age limits to the company page, comparison and export."""
    if not val:
        return val
    if _is_outdated(str(val.get("bs_period_end") or "")):
        val.update(dict.fromkeys(("p_to_tbv", "p_to_bv", "roe_pct", "rotbv_pct")))
        val["return_warning"] = "Book value is more than 500 days old."
    if _is_outdated(str(val.get("ordinary_income_period_end") or "")):
        val.update(
            pe_ltm=None,
            pe_ltm_nm=False,
            implied_coe_pct=None,
            rotbv_pct=None,
            roe_pct=None,
            income_warning="Ordinary earnings are more than 500 days old.",
        )
    if _is_outdated(str(val.get("cet1_ratio_period_end") or "")):
        val.update(cet1_ratio_pct=None, cet1_mda_headroom_bps=None)
    return val


def _merge_companies(follows: list[dict], *, show_holdings: bool) -> list[dict]:
    """Merge overlapping holding/watchlist rows by (ticker, exchange) into one UI row."""
    merged: dict[tuple[str, str], dict] = {}
    for row in follows:
        is_holding = row["origin"].startswith("holdings:")
        if is_holding and not show_holdings:
            continue
        pair = (row["ticker"], row["exchange"])
        entry = merged.get(pair)
        if entry is None:
            entry = {
                "ticker": row["ticker"],
                "exchange": row["exchange"],
                "company_name": row.get("company_name") or row["ticker"],
                "source_key": row.get("source_key"),
                "state": row["state"],
                "reason": row.get("reason") or "",
                "is_holding": False,
                "is_watchlist": False,
                "holding_feeds": set(),
            }
            merged[pair] = entry
        if is_holding:
            entry["is_holding"] = True
            entry["holding_feeds"].add(row["origin"].removeprefix("holdings:"))
        else:
            entry["is_watchlist"] = True
        if row.get("company_name") and entry["company_name"] == entry["ticker"]:
            entry["company_name"] = row["company_name"]
        if row.get("source_key") and not entry["source_key"]:
            entry["source_key"] = row["source_key"]
        if row["state"] == "registered":
            entry["state"] = "registered"
        if row.get("reason") and not entry["reason"]:
            entry["reason"] = row["reason"]
    return sorted(
        merged.values(),
        key=lambda item: (
            not item["is_holding"],
            item["company_name"].lower(),
            item["ticker"],
            item["exchange"],
        ),
    )


def create_app(
    settings, mode="gateway", *, auth=None, directory=None, transport=None, browser=None
):
    if directory is None and settings.directory_url:
        directory = IdentityDirectory(
            settings.directory_url, os.environ.get(settings.directory_key_env, "")
        )
    if settings.directory_required and directory is None:
        raise ValueError("The identity directory is required")
    if auth is None and settings.oidc_issuer:
        from filings_library.navigation import browser_return_path

        auth = BrowserAuth(
            OIDCConfig(
                issuer=settings.oidc_issuer,
                client_id=settings.oidc_client_id,
                public_url=settings.public_url,
                state_dir=settings.data_dir / "browser",
                required_group=settings.oidc_required_group,
                cookie_name="__Host-earnings",
                claim_names=("person_id", "email", "email_verified", "zoneinfo"),
            ),
            home="/",
            return_path=browser_return_path,
            **renderer_options(BrowserAuth),
        )
    native = AuthenticatedApp(settings, mode, directory=directory)
    shared_asset_transport = transport or Transport(
        set(),
        sec_contact=settings.sec_contact,
        max_bytes=MAX_IR_ASSET_BYTES,
    )

    async def identity(request):
        who = auth.identity(request) if auth else None
        if not who:
            return None, None
        subject = who["sub"]
        info = (
            await directory.resolve(subject)
            if directory
            else {
                "id": subject,
                "admitted": True,
                "disabled": False,
                "portfolio_admitted": False,
                "displayName": who.get("name", ""),
                "email": who.get("claims", {}).get("email", "")
                if who.get("claims", {}).get("email_verified") is True
                else "",
            }
        )
        if not info["admitted"] or info["disabled"]:
            raise EarningsError("unauthorized", "Your account no longer has access to Earnings.")
        accounts.provision(
            settings.db, subject, who.get("claims", {}).get("person_id", "") or who.get("name", "")
        )
        zoneinfo = who.get("claims", {}).get("zoneinfo", "")
        if isinstance(zoneinfo, str) and zoneinfo.strip():
            accounts.seed_timezone(settings.db, subject, zoneinfo)
        if not directory and info.get("email"):
            accounts.remember_email(settings.db, subject, info["email"])
        return subject, info

    def _is_portfolio_admitted(info: dict, follows: list[dict]) -> bool:
        if directory is not None:
            return bool(info.get("portfolio_admitted") is True)
        return any(r["origin"].startswith("holdings:") for r in follows)

    def form_fields(profile, *, view: str = ""):
        fields = '<input type="hidden" name="revision" value="' + str(profile["revision"]) + '">'
        if view in _VIEWS:
            fields += '<input type="hidden" name="view" value="' + view + '">'
        return fields

    def button(label: str, *, cls: str = "button") -> str:
        class_attr = f' class="{cls}"' if cls else ""
        return f'<button type="submit"{class_attr}>{html.escape(label)}</button>'

    def _suite_for(request):
        if auth is None or not hasattr(auth, "suite"):
            return None
        return auth.suite(request)

    def _certainty_badge(event_row: dict) -> str:
        status = event_row.get("status", "")
        if status == "ir-confirmed":
            return '<span class="status-chip ok">Confirmed</span>'
        if status == "expected":
            lead_title = ""
            if event_row.get("typical_lead_days"):
                days = int(event_row["typical_lead_days"])
                lead_title = f' title="Usually confirms ~{days} days prior"'
            return f'<span class="status-chip est"{lead_title}>Est.</span>'
        if status == "secondary":
            return '<span class="status-chip">Reported</span>'
        return '<span class="status-chip">Past</span>'

    def _render_event_row(
        event_row: dict,
        changed: set[str],
        *,
        show_holdings: bool,
        filings_enabled: bool = False,
        hidden: bool = False,
    ) -> str:
        doc_links = "".join(
            '<a class="event-doc-link" href="'
            + html.escape(safe_doc_url, quote=True)
            + '" rel="noreferrer">'
            + html.escape(d.get("title") or d["role"])
            + "</a>"
            for d in event_row.get("documents", [])
            if (safe_doc_url := _safe_url(str(d.get("url") or "")))
        )
        changed_html = (
            '<span class="pill pill-accent" data-badge="changed">Changed</span>'
            if event_row["id"] in changed
            else ""
        )
        company_name = event_row.get("company_name") or event_row["ticker"]
        ticker = event_row["ticker"]
        ticker_label = (
            f'<span class="company-ticker">{html.escape(ticker)}</span>'
            if company_name != ticker
            else ""
        )
        ev_type = str(event_row.get("type") or "").strip().lower()
        ev_category = "earnings" if ev_type == "earnings" else "other"
        summary = format_event_summary(
            str(event_row.get("period") or ""), ev_type, omit_iso_date=True
        ) or str(event_row.get("title") or "")
        why = [w for w in event_row.get("why_followed", []) if show_holdings or w != "holding"]
        is_holding = "holding" in why
        is_watchlist = "watchlist" in why
        # Show Watchlist pill only as the exception when holdings are active.
        origin_badge = (
            '<span class="pill pill-subtle">Watchlist</span>'
            if (show_holdings and is_watchlist and not is_holding)
            else ""
        )
        safe_source_url = _safe_url(str(event_row.get("source_url") or ""))
        source_link = (
            f'<a class="event-source-link" href="{html.escape(safe_source_url, quote=True)}" rel="noreferrer">Source &#8599;</a>'
            if safe_source_url
            else ""
        )
        when_iso = ""
        if (
            event_row.get("date")
            and event_row.get("release_time")
            and event_row.get("release_tz")
            and not event_row.get("timing_issue")
            and "(tentative)" not in str(event_row.get("when") or "")
            and "(month estimate)" not in str(event_row.get("when") or "")
        ):
            try:
                when_iso = (
                    datetime.fromisoformat(f"{event_row['date']}T{event_row['release_time']}")
                    .replace(tzinfo=ZoneInfo(str(event_row["release_tz"])))
                    .isoformat()
                )
            except (ValueError, ZoneInfoNotFoundError):
                when_iso = ""
        when_html = (
            f'<time datetime="{html.escape(when_iso, quote=True)}" data-local-time>'
            f"{html.escape(event_row['when'])}</time>"
            if when_iso
            else f"<span>{html.escape(event_row['when'])}</span>"
        )
        issuer_key = str(event_row.get("issuer_key") or "")
        if filings_enabled and issuer_key:
            company_href = html.escape(f"/filings?company={quote(issuer_key, safe='')}", quote=True)
            company_inner = (
                f'<a class="event-company-link" href="{company_href}">'
                f"{html.escape(company_name)}</a>"
            )
        else:
            company_inner = html.escape(company_name)
        type_cls = "event-type-earnings" if ev_category == "earnings" else "event-type-other"
        hidden_attr = " hidden" if hidden else ""
        ev_date = html.escape(str(event_row.get("date") or ""), quote=True)
        return (
            f'<li class="event-row {type_cls}" '
            f'data-event-date="{ev_date}" '
            f'data-holding="{str(is_holding).lower()}" '
            f'data-watchlist="{str(is_watchlist).lower()}" '
            f'data-event-type="{html.escape(ev_type, quote=True)}" '
            f'data-event-category="{ev_category}" '
            f'data-event-company="{html.escape(company_name, quote=True)}" '
            f'data-event-ticker="{html.escape(ticker, quote=True)}" '
            f'data-event-summary="{html.escape(summary, quote=True)}" '
            f'data-event-status="{html.escape(str(event_row.get("status") or ""), quote=True)}"'
            f"{hidden_attr}>"
            f'<div class="event-when">{when_html}</div>'
            '<div class="event-main">'
            f'<span class="event-company">{company_inner}</span>'
            f"{ticker_label}"
            f'<span class="event-summary">{html.escape(summary)}</span>'
            f"{changed_html}"
            f"{origin_badge}"
            "</div>"
            '<div class="event-right">'
            f"{_certainty_badge(event_row)}"
            '<span class="event-links">'
            f"{source_link}"
            f"{doc_links}"
            "</span></div></li>"
        )

    def _calendar_subscribe_parts(service, profile, *, is_windows: bool = False) -> dict[str, str]:
        token = accounts.feed_token(settings.db, profile["person"], service.signing_key)
        link = settings.public_url.rstrip("/") + "/calendar/" + token + ".ics"
        is_https = link.startswith("https://")
        has_webcal = is_https and not is_windows
        buttons = []
        if has_webcal:
            webcal_link = "webcal://" + link.removeprefix("https://")
            buttons.append(
                f'<a class="button primary" href="{html.escape(webcal_link, quote=True)}">'
                "Subscribe in calendar app</a>"
            )
        if is_https:
            # Outlook on the web (work or school) opens "Subscribe from web" pre-filled.
            outlook_link = "https://outlook.office.com/calendar/0/addfromweb?" + urlencode(
                {"url": link, "name": "Earnings Watch"}, quote_via=quote
            )
            outlook_cls = "button secondary" if has_webcal else "button primary"
            buttons.append(
                f'<a class="{outlook_cls}" href="{html.escape(outlook_link, quote=True)}"'
                ' target="_blank" rel="noopener noreferrer">Add to Outlook</a>'
            )
        actions_row = '<div class="actions-row">' + "".join(buttons) + "</div>" if buttons else ""
        if is_https:
            subscribe_hint = (
                '<p class="muted small">Add to Outlook opens Outlook on the web for work or '
                "school accounts with the link filled in; select <strong>Import</strong> to "
                "finish.</p>"
            )
        elif is_windows:
            subscribe_hint = (
                '<div class="callout info">'
                "In Outlook, copy the private link below and paste it into "
                "<strong>Add calendar &rarr; Subscribe from web</strong>.</div>"
            )
        else:
            subscribe_hint = ""
        copy_cls = "button secondary btn-sm" if is_https else "button primary btn-sm"
        return {
            "link": link,
            "actions_row": actions_row,
            "subscribe_hint": subscribe_hint,
            "copy_cls": copy_cls,
        }

    def _render_calendar_sync_popover(service, profile, *, is_windows: bool = False) -> str:
        cal = _calendar_subscribe_parts(service, profile, is_windows=is_windows)
        return (
            '<div id="calendar-sync-popover" popover>'
            '<div class="popover-head">'
            "<h2>Subscribe to calendar (.ics)</h2>"
            '<button type="button" class="button quiet btn-sm" popovertarget="calendar-sync-popover" '
            'popovertargetaction="hide" aria-label="Close">Close</button>'
            "</div>"
            '<p class="muted small">Subscribe to a read-only calendar of your companies. '
            "Calendar apps control refresh timing, which can take hours. Keep your private link secret.</p>"
            f"{cal['actions_row']}"
            f"{cal['subscribe_hint']}"
            '<div class="copy-box">'
            '<div class="eyebrow">Private calendar link</div>'
            '<div class="copy-row">'
            f'<code id="calendar-link">{html.escape(cal["link"], quote=True)}</code>'
            f'<button type="button" class="{cal["copy_cls"]}" data-copy-code="calendar-link" data-copied="Link copied">Copy link</button>'
            "</div></div>"
            '<details class="calendar-reset-details">'
            "<summary>Reset private link…</summary>"
            '<p class="muted small">Existing calendar subscriptions using the current link will stop updating. '
            "You will need to subscribe again with the new link.</p>"
            '<div class="actions-row">'
            '<form method="post" action="/connections/reset-feed">'
            + form_fields(profile, view="upcoming")
            + button("Reset link", cls="button danger-solid btn-sm")
            + "</form></div></details>"
            "</div>"
        )

    def _render_upcoming_tab(
        service,
        profile,
        changed: set[str],
        *,
        show_holdings: bool,
        scope_by: str,
        type_by: str,
        display_by: str,
        filings_enabled: bool = False,
        is_windows: bool = False,
    ) -> str:
        try:
            local_today = datetime.now(ZoneInfo(profile["timezone"])).date()
        except (ValueError, ZoneInfoNotFoundError):
            local_today = datetime.now(timezone.utc).date()
        current = service.upcoming(days=90, include_holdings=show_holdings)
        recent_data = service.recent(days=14, include_holdings=show_holdings)

        def _base_visible(ev: dict) -> bool:
            why = ev.get("why_followed") or []
            return not (not show_holdings and why == ["holding"])

        def _matches_filters(ev: dict) -> bool:
            if not _base_visible(ev):
                return False
            why = ev.get("why_followed") or []
            if scope_by == "holdings" and not (show_holdings and "holding" in why):
                return False
            if scope_by == "watchlist" and "watchlist" not in why:
                return False
            ev_type = str(ev.get("type") or "").strip().lower()
            if type_by == "earnings" and ev_type != "earnings":
                return False
            if type_by == "other" and ev_type == "earnings":
                return False
            return True

        base_upcoming = [e for e in current["events"] if _base_visible(e)]
        base_recent = [e for e in recent_data["events"] if _base_visible(e)]
        visible_upcoming = [e for e in base_upcoming if _matches_filters(e)]
        visible_recent = [e for e in base_recent if _matches_filters(e)]
        visible_changed = changed & (
            {e["id"] for e in visible_upcoming} | {e["id"] for e in visible_recent}
        )
        grouped = group_upcoming_calendar(base_upcoming, today=local_today)

        parts: list[str] = []
        note = current.get("coverage_note", "")
        if note:
            parts.append('<p class="callout info" role="status">' + html.escape(note) + "</p>")

        def _filter_href(*, scope: str, ev_type: str, display: str = display_by) -> str:
            q: list[tuple[str, str]] = [("view", "upcoming")]
            if scope != "all":
                q.append(("scope", scope))
            if ev_type != "all":
                q.append(("type", ev_type))
            if display != "agenda":
                q.append(("display", display))
            return "/?" + urlencode(q)

        scope_counts = {
            "all": len(base_upcoming),
            "holdings": sum(1 for e in base_upcoming if "holding" in (e.get("why_followed") or [])),
            "watchlist": sum(
                1 for e in base_upcoming if "watchlist" in (e.get("why_followed") or [])
            ),
        }
        scope_defs: list[tuple[str, str]] = [("all", "All")]
        if show_holdings:
            scope_defs.append(("holdings", "Holdings"))
        scope_defs.append(("watchlist", "Watchlist"))
        scope_pills = "".join(
            f'<a class="filter-pill" href="{html.escape(_filter_href(scope=key, ev_type=type_by), quote=True)}"'
            f' data-filter-scope="{key}"'
            + (' aria-current="true"' if key == scope_by else "")
            + f">{html.escape(label)} ({scope_counts[key]})</a>"
            for key, label in scope_defs
        )

        type_defs = [("all", "All types"), ("earnings", "Earnings"), ("other", "Other")]
        type_pills = "".join(
            f'<a class="filter-pill" href="{html.escape(_filter_href(scope=scope_by, ev_type=key), quote=True)}"'
            f' data-filter-type="{key}"'
            + (' aria-current="true"' if key == type_by else "")
            + f">{html.escape(label)}</a>"
            for key, label in type_defs
        )

        view_toggle = (
            '<div class="seg-control" role="group" aria-label="Calendar display">'
            f'<button type="button" class="seg-btn" data-display-mode="agenda" aria-pressed="{str(display_by == "agenda").lower()}">Agenda</button>'
            f'<button type="button" class="seg-btn" data-display-mode="month" aria-pressed="{str(display_by == "month").lower()}">Month</button>'
            "</div>"
        )

        header_actions = ""
        if visible_changed:
            header_actions = (
                '<form class="hub-inline-form" method="post" action="/connections/mark-seen" data-async="mark-seen">'
                + form_fields(profile, view="upcoming")
                + button("Mark changes seen", cls="button secondary btn-sm")
                + "</form>"
            )

        parts.append(
            '<div class="cal-controls" data-cal-controls '
            f'data-active-scope="{html.escape(scope_by, quote=True)}" '
            f'data-active-type="{html.escape(type_by, quote=True)}" '
            f'data-active-display="{html.escape(display_by, quote=True)}">'
            '<div class="cal-filter-groups">'
            f'<div class="filter-pills" role="navigation" aria-label="Scope">{scope_pills}</div>'
            f'<div class="filter-pills" role="navigation" aria-label="Event type">{type_pills}</div>'
            "</div>"
            f'<div class="cal-controls-right">{header_actions}{view_toggle}</div>'
            "</div>"
        )
        if settings.digests_tab:
            parts.append(
                f'<p class="muted small cal-meta">Next 90 days · {html.escape(profile["timezone"])} · '
                '<a href="/?view=digests">Change timezone</a></p>'
            )
        else:
            ext_link = (
                f' · <a href="{html.escape(settings.digests_external_url, quote=True)}">'
                "Manage email digests &amp; alerts in Briefs</a>"
                if settings.digests_external_url
                else ""
            )
            parts.append(
                '<p class="muted small cal-meta">Next 90 days · '
                f"<span data-local-tz>{html.escape(profile['timezone'])}</span>"
                f"{ext_link}</p>"
            )

        agenda_sections: list[str] = []
        for bucket_label, bucket in grouped:
            visible_in_bucket = sum(1 for e in bucket if _matches_filters(e))
            rows_html = "".join(
                _render_event_row(
                    e,
                    visible_changed,
                    show_holdings=show_holdings,
                    filings_enabled=filings_enabled,
                    hidden=not _matches_filters(e),
                )
                for e in bucket
            )
            group_hidden = " hidden" if visible_in_bucket == 0 else ""
            agenda_sections.append(
                f'<section class="cal-group" data-cal-group{group_hidden}>'
                f'<h2 class="group-title">{html.escape(bucket_label)} '
                f'<span class="group-count">({visible_in_bucket})</span></h2>'
                f'<ul class="event-list">{rows_html}</ul></section>'
            )

        empty_hidden = " hidden" if visible_upcoming else ""
        agenda_hidden = " hidden" if display_by == "month" else ""
        month_hidden = " hidden" if display_by != "month" else ""
        parts.append(
            f'<div id="calendar-agenda-view" data-today="{local_today.isoformat()}"{agenda_hidden}>'
            + "".join(agenda_sections)
            + f'<section id="calendar-filter-empty" class="empty"{empty_hidden}>'
            "<p>No upcoming events match this view.</p>"
            '<p><a class="button primary" href="/?view=companies">Add a company</a></p>'
            "</section>"
            "</div>"
            f'<section id="calendar-month-view" class="month-view" aria-label="Month calendar"{month_hidden}></section>'
        )

        if base_recent:
            recent_cards = "".join(
                _render_event_row(
                    e,
                    visible_changed,
                    show_holdings=show_holdings,
                    filings_enabled=filings_enabled,
                    hidden=not _matches_filters(e),
                )
                for e in base_recent
            )
            parts.append(
                f'<details class="section-details"><summary>Recent releases (14 days) · <span id="recent-count">{len(visible_recent)}</span></summary>'
                f'<ul class="event-list" id="recent-event-list">{recent_cards}</ul></details>'
            )
        else:
            parts.append(
                '<details class="section-details"><summary>Recent releases (14 days) · 0</summary>'
                '<p class="muted small">No releases in the last 14 days.</p></details>'
            )
        parts.append(_render_calendar_sync_popover(service, profile, is_windows=is_windows))
        return "".join(parts)

    def _render_companies_tab(
        service,
        profile,
        follows: list[dict],
        *,
        show_holdings: bool,
        news_enabled: bool,
        filings_enabled: bool = False,
    ) -> tuple[str, str, str]:
        muted = accounts.mutes(settings.db, profile["person"])
        news_mutes = set(profile["settings"].get("news_mutes") or [])
        upcoming_by_source: dict[str, dict] = {}
        for ev in service.upcoming(days=90, include_holdings=show_holdings)["events"]:
            upcoming_by_source.setdefault(ev["issuer_key"], ev)
        coverage_info_by_source: dict[str, dict] = {
            str(item["source_key"]): item
            for item in service.status().get("coverage_info", [])
            if item.get("source_key")
        }

        options = "".join(
            '<option value="'
            + html.escape(s.ticker, quote=True)
            + '">'
            + html.escape(s.name + " · " + s.ticker + " · " + (s.exchange or ""))
            + "</option>"
            for s in LibraryReader(settings.db).sources()
        )
        allow_import = directory is None or show_holdings
        import_button = (
            '<button type="button" class="button secondary btn-sm" popovertarget="import-csv-popover">Import CSV</button>'
            if allow_import
            else ""
        )
        header_action = (
            '<button type="button" class="button primary btn-sm" popovertarget="request-company-popover">+ Add company</button>'
            + import_button
        )
        import_popover = (
            '<div id="import-csv-popover" popover>'
            "<h2>Import companies from CSV</h2>"
            '<p class="muted small">Paste tickers or MIC:TICKER, or upload a CSV with ticker and exchange columns. Quantities and values are discarded. Review changes before replacing uploaded holdings.</p>'
            '<form class="stack" method="post" action="/connections/import-preview" enctype="multipart/form-data">'
            + form_fields(profile, view="companies")
            + '<div class="field"><label for="import-companies">Companies</label>'
            '<textarea id="import-companies" name="companies" rows="4" maxlength="32768"></textarea></div>'
            '<div class="field"><label for="import-file">CSV file</label>'
            '<input id="import-file" name="file" type="file" accept=".csv,text/csv"></div>'
            '<div class="actions-row">'
            + button("Preview import", cls="button primary")
            + '<button type="button" class="button" popovertarget="import-csv-popover" popovertargetaction="hide">Cancel</button>'
            "</div></form></div>"
            if allow_import
            else ""
        )
        request_company_popover = (
            '<div id="request-company-popover" popover>'
            "<h2>Add company</h2>"
            '<p class="muted small">Enter any ticker, name, or ISIN. Companies not yet in the catalogue are queued for automatic IR calendar discovery.</p>'
            '<form class="stack" method="post" action="/connections/watch" data-async="reload">'
            + form_fields(profile, view="companies")
            + '<div class="field"><label for="req-ticker">Company ticker, name, or ISIN</label>'
            '<input id="req-ticker" name="ticker" list="companies" required maxlength="100" autocomplete="off" placeholder="e.g. NVDA, 7203.T, or US67066G1040">'
            f'<datalist id="companies">{options}</datalist></div>'
            '<div class="field"><label for="req-exchange">Exchange or MIC (optional)</label>'
            '<input id="req-exchange" name="exchange" maxlength="12" autocomplete="off" placeholder="e.g. XNAS, NYSE, XHKG"></div>'
            '<details class="add-hints-details">'
            "<summary>Optional discovery hints for unlisted companies</summary>"
            '<div class="stack add-hints-body">'
            '<div class="field"><label for="req-name">Company name (optional)</label>'
            '<input id="req-name" name="name" maxlength="120" autocomplete="off" placeholder="e.g. NVIDIA Corporation"></div>'
            '<div class="field"><label for="req-ir-url">Official IR URL hint (optional)</label>'
            '<input id="req-ir-url" name="ir_url" type="url" maxlength="500" autocomplete="off" placeholder="https://investor.example.com/events"></div>'
            "</div></details>"
            '<div class="form-error" role="alert"></div>'
            '<div class="actions-row">'
            + button("Add company", cls="button primary")
            + '<button type="button" class="button" popovertarget="request-company-popover" popovertargetaction="hide">Cancel</button>'
            "</div></form></div>"
        )
        popovers_html = request_company_popover + import_popover

        merged_rows = _merge_companies(follows, show_holdings=show_holdings)
        holding_count = sum(1 for r in merged_rows if r["is_holding"])
        watchlist_count = sum(1 for r in merged_rows if r["is_watchlist"])
        sync_dates = sorted(
            {
                profile["holdings_sync"][feed][:10]
                for r in merged_rows
                for feed in r["holding_feeds"]
                if feed != "upload" and profile["holdings_sync"].get(feed)
            }
        )

        summary_bits: list[str] = []
        if show_holdings:
            sync_note = f" (synced {sync_dates[-1]})" if sync_dates else ""
            summary_bits.append(f"{holding_count} portfolio holdings{sync_note}")
        summary_bits.append(f"{watchlist_count} watchlist")
        summary_line = (
            " · ".join(summary_bits)
            if merged_rows
            else "Manage your tracked companies and calendar alerts."
        )

        muted_count = 0
        row_items: list[str] = []
        for item in merged_rows:
            ticker = item["ticker"]
            exchange = item["exchange"]
            name = item["company_name"]
            exact = (ticker, exchange) in muted
            every = (ticker, "") in muted
            is_cal_muted = exact or every
            cal_target = "" if every and not exact else exchange
            cal_action = "unmute" if is_cal_muted else "mute"
            cal_label = (
                "Unmute all exchanges"
                if (is_cal_muted and every and not exact)
                else ("Alerts: Off" if is_cal_muted else "Alerts: On")
            )
            cal_cls = (
                "button toggle-btn toggle-off" if is_cal_muted else "button toggle-btn toggle-on"
            )
            cal_form = (
                f'<form class="hub-inline-form" method="post" action="/connections/{cal_action}">'
                + form_fields(profile, view="companies")
                + f'<input type="hidden" name="ticker" value="{html.escape(ticker, quote=True)}">'
                + f'<input type="hidden" name="exchange" value="{html.escape(cal_target if is_cal_muted else exchange, quote=True)}">'
                + f'<button type="submit" class="{cal_cls}" data-async-btn="toggle">{html.escape(cal_label)}</button>'
                + "</form>"
            )

            is_news_muted = False
            news_form = ""
            if news_enabled:
                news_exact = f"{ticker}:{exchange}" in news_mutes
                news_every = f"{ticker}:" in news_mutes
                is_news_muted = news_exact or news_every
                news_target = "" if news_every and not news_exact else exchange
                news_action = "news-unmute" if is_news_muted else "news-mute"
                news_label = (
                    "Unmute all exchanges"
                    if (is_news_muted and news_every and not news_exact)
                    else ("News: Off" if is_news_muted else "News: On")
                )
                news_cls = (
                    "button toggle-btn toggle-off"
                    if is_news_muted
                    else "button toggle-btn toggle-on"
                )
                news_form = (
                    f'<form class="hub-inline-form" method="post" action="/connections/{news_action}">'
                    + form_fields(profile, view="companies")
                    + f'<input type="hidden" name="ticker" value="{html.escape(ticker, quote=True)}">'
                    + f'<input type="hidden" name="exchange" value="{html.escape(news_target if is_news_muted else exchange, quote=True)}">'
                    + f'<button type="submit" class="{news_cls}" data-async-btn="toggle">{html.escape(news_label)}</button>'
                    + "</form>"
                )
            if is_cal_muted or is_news_muted:
                muted_count += 1

            remove_form = ""
            if item["is_watchlist"]:
                remove_form = (
                    '<form class="hub-inline-form" method="post" action="/connections/unwatch">'
                    + form_fields(profile, view="companies")
                    + f'<input type="hidden" name="ticker" value="{html.escape(ticker, quote=True)}">'
                    + f'<input type="hidden" name="exchange" value="{html.escape(exchange, quote=True)}">'
                    + '<button type="submit" class="button subtle btn-sm" data-async-btn="remove">Remove</button>'
                    + "</form>"
                )

            badges: list[str] = []
            if item["is_watchlist"] and show_holdings:
                badges.append('<span class="pill" data-badge="watchlist">Watchlist</span>')
            if item["state"] == "queued":
                badges.append('<span class="badge warn">Discovering…</span>')

            ev = upcoming_by_source.get(item["source_key"]) if item.get("source_key") else None
            info_item = (
                coverage_info_by_source.get(item["source_key"]) if item.get("source_key") else None
            )
            if ev:
                ev_summary = (
                    format_event_summary(
                        str(ev.get("period") or ""), str(ev.get("type") or ""), omit_iso_date=True
                    )
                    or ev["period"]
                )
                sub_text = f"{ev['when']} · {ev_summary}"
                sub_cls = "company-next"
            elif item["state"] == "queued" and item["reason"]:
                sub_text = item["reason"]
                sub_cls = "company-next muted"
            elif item["state"] == "queued":
                sub_text = "Queued for IR calendar discovery"
                sub_cls = "company-next muted"
            elif info_item and info_item.get("kind") == "newly_listed":
                badges.append('<span class="badge">Newly listed</span>')
                ipo_raw = str(info_item.get("ipo_date") or "")
                try:
                    ipo_label = datetime.fromisoformat(ipo_raw[:10]).strftime("%b %Y")
                    sub_text = f"IPO {ipo_label} · awaiting first earnings"
                except ValueError:
                    sub_text = "Newly listed · awaiting first earnings"
                sub_cls = "company-next muted"
            elif info_item and info_item.get("kind") == "awaiting_first_event":
                sub_text = "Awaiting first scheduled event"
                sub_cls = "company-next muted"
            else:
                sub_text = "No events in next 90 days"
                sub_cls = "company-next muted"

            ticker_mic = f"{ticker} · {exchange}" if exchange else ticker
            search_blob = f"{name} {ticker} {exchange}".strip()
            muted_news_attr = (
                f' data-muted-news="{str(is_news_muted).lower()}"' if news_enabled else ""
            )
            source_key = str(item.get("source_key") or "")
            if filings_enabled and source_key:
                company_href = html.escape(
                    f"/filings?company={quote(source_key, safe='')}", quote=True
                )
                company_name_html = (
                    f'<span class="company-name">'
                    f'<a class="company-name-link" href="{company_href}">{html.escape(name)}</a>'
                    f"</span>"
                )
            else:
                company_name_html = f'<span class="company-name">{html.escape(name)}</span>'
            row_items.append(
                '<div class="company-row" '
                f'data-search="{html.escape(search_blob, quote=True)}" '
                f'data-holding="{str(item["is_holding"]).lower()}" '
                f'data-watchlist="{str(item["is_watchlist"]).lower()}" '
                f'data-muted-cal="{str(is_cal_muted).lower()}"'
                f"{muted_news_attr}>"
                '<div class="company-main">'
                '<div class="company-head">'
                f"{company_name_html}"
                f'<span class="company-ticker">{html.escape(ticker_mic)}</span>'
                f"{''.join(badges)}"
                "</div></div>"
                f'<div class="{sub_cls}">{html.escape(sub_text)}</div>'
                f'<div class="company-controls">{cal_form}{news_form}{remove_form}</div>'
                "</div>"
            )

        filter_pills_defs: list[tuple[str, str, int]] = [("all", "All", len(merged_rows))]
        if show_holdings:
            filter_pills_defs.append(("holding", "Holdings", holding_count))
        filter_pills_defs.append(("watchlist", "Watchlist", watchlist_count))
        filter_pills_defs.append(("muted", "Muted", muted_count))
        filter_pills_html = "".join(
            f'<button type="button" class="filter-pill" data-company-filter="{key}"'
            + (' aria-current="true"' if key == "all" else "")
            + f'>{html.escape(label)} (<span data-filter-count="{key}">{count}</span>)</button>'
            for key, label, count in filter_pills_defs
        )

        if row_items:
            list_block = (
                '<div class="companies-toolbar">'
                f'<div id="company-filter" class="filter-pills" role="group" aria-label="Filter companies">{filter_pills_html}</div>'
                '<div class="companies-search-wrap">'
                '<label class="sr-only" for="company-search">Search companies</label>'
                '<input id="company-search" type="search" placeholder="Filter by company, ticker, or MIC…" autocomplete="off">'
                f'<span id="company-count" class="muted small">{len(row_items)} companies</span>'
                "</div></div>"
                '<div class="company-list">'
                '<div class="company-table-head" aria-hidden="true">'
                "<span>Company</span><span>Next event</span><span>Alerts</span>"
                "</div>"
                f"{''.join(row_items)}</div>"
                '<p id="company-no-match" class="empty" hidden>No companies match your filter.</p>'
            )
        else:
            list_block = (
                '<section class="empty">'
                "<p>No companies tracked yet. Use <strong>+ Add company</strong> above to get started.</p>"
                "</section>"
            )

        body_html = (
            popovers_html + '<section aria-label="Tracked companies">' + list_block + "</section>"
        )
        return body_html, summary_line, header_action

    def _render_digests_tab(profile, info: dict, *, show_holdings: bool, news_enabled: bool) -> str:
        prefs = profile["settings"]
        tz_name = profile["timezone"]
        try:
            local_today = datetime.now(ZoneInfo(tz_name)).date()
        except (ValueError, ZoneInfoNotFoundError):
            local_today = datetime.now(timezone.utc).date()
        email_label = info.get("email") or "No email is available from your identity provider"

        alert_toggles = "".join(
            '<label class="check"><input type="checkbox" name="'
            + key
            + '"'
            + (" checked" if prefs[key] else "")
            + "> "
            + html.escape(label)
            + "</label>"
            for key, label in [
                ("results", "Results out"),
                ("brief", "Daily brief, only when useful"),
                ("weekly_brief", "Weekly brief"),
                ("urgent", "Urgent date changes"),
            ]
        )
        current_div_mode = str(prefs.get("dividend_calendar_mode") or "ex_and_pay")
        div_mode_opts = "".join(
            f'<option value="{val}"'
            + (" selected" if current_div_mode == val else "")
            + f">{html.escape(label)}</option>"
            for val, label in [
                ("ex_and_pay", "Ex-Date and Pay Date"),
                ("ex_only", "Ex-Date only"),
                ("off", "Off (hide dividends from calendar)"),
            ]
        )
        alerts_card = (
            '<article class="panel">'
            '<div class="card-head"><h2>Earnings alerts</h2></div>'
            '<p class="muted small">Sent to '
            + html.escape(email_label)
            + " (your sign-in email).</p>"
            '<div class="stack">'
            + alert_toggles
            + '<div class="field"><label for="pref-div-cal">Calendar dividends (ICS feed)</label>'
            + f'<select id="pref-div-cal" name="dividend_calendar_mode">{div_mode_opts}</select></div>'
            + '<div class="field"><label for="pref-hour">Daily brief time</label>'
            + _render_hour_select(int(prefs["hour"]))
            + "</div>"
            + '<div class="field"><label for="pref-tz">Timezone (applies to Upcoming &amp; emails)</label>'
            + _render_timezone_select(tz_name)
            + "</div></div></article>"
        )

        news_card = ""
        if news_enabled:
            pause_until = str(prefs.get("news_pause_until") or "")
            if not prefs.get("news_digest"):
                status_badge = '<span class="badge">Off</span>'
            elif pause_until and pause_until >= str(local_today):
                status_badge = (
                    f'<span class="badge warn">Paused until {html.escape(pause_until)}</span>'
                )
            else:
                status_badge = '<span class="badge ok">Active</span>'

            slot_a_local = format_utc_slot(23, 30, tz_name, ref_date=local_today)
            slot_b_local = format_utc_slot(11, 30, tz_name, ref_date=local_today)
            cadence_options = [
                ("twice_daily", f"Twice daily ({slot_a_local} and {slot_b_local})"),
                ("slot_a", f"Once daily · {slot_a_local} (23:30 UTC)"),
                ("slot_b", f"Once daily · {slot_b_local} (11:30 UTC)"),
            ]
            radios_html = "".join(
                '<label class="check"><input type="radio" name="news_cadence" value="'
                + key
                + '"'
                + (" checked" if prefs.get("news_cadence") == key else "")
                + "> "
                + html.escape(label)
                + "</label>"
                for key, label in cadence_options
            )

            scope_html = ""
            if show_holdings:
                current_scope = prefs.get("news_scope", "both")
                scope_opts = "".join(
                    f'<option value="{val}"'
                    + (" selected" if current_scope == val else "")
                    + f">{html.escape(label)}</option>"
                    for val, label in [
                        ("both", "Holdings and watchlist"),
                        ("holdings", "Portfolio holdings only"),
                        ("watchlist", "Watchlist only"),
                    ]
                )
                scope_html = (
                    '<div class="field"><label for="news-scope">Company scope</label>'
                    f'<select id="news-scope" name="news_scope">{scope_opts}</select></div>'
                )

            news_card = (
                '<article class="panel">'
                f'<div class="card-head"><h2>Company news digest</h2>{status_badge}</div>'
                '<p class="muted small">Delivered to '
                + html.escape(email_label)
                + " · times shown in "
                + html.escape(tz_name)
                + ".</p>"
                '<div class="stack">'
                '<label class="check"><input type="checkbox" name="news_digest"'
                + (" checked" if prefs.get("news_digest") else "")
                + "> Enable company news digest</label>"
                + '<div class="field"><label for="news-pause">Pause until (optional)</label>'
                + f'<input id="news-pause" type="date" name="news_pause_until" value="{html.escape(pause_until, quote=True)}"></div>'
                + f'<fieldset class="radios"><legend>Delivery cadence</legend>{radios_html}</fieldset>'
                + '<label class="check"><input type="checkbox" name="news_weekdays_only"'
                + (" checked" if prefs.get("news_weekdays_only") else "")
                + "> Weekdays only</label>"
                + scope_html
                + "</div></article>"
            )

        deliveries_rows = accounts.recent_deliveries(settings.db, profile["person"], limit=20)
        kind_labels = {
            "results": "Results",
            "brief": "Daily brief",
            "weekly_brief": "Weekly brief",
            "urgent": "Urgent",
        }
        state_labels = {
            "sent": ("Sent", "badge ok"),
            "pending": ("Pending", "badge"),
            "unknown": ("Waiting review", "badge warn"),
            "suppressed": ("Suppressed", "badge"),
            "superseded": ("Superseded", "badge"),
        }
        try:
            user_tz = ZoneInfo(tz_name)
        except (ValueError, ZoneInfoNotFoundError):
            user_tz = ZoneInfo("UTC")
        if deliveries_rows:
            d_items = []
            for drow in deliveries_rows:
                k_label = kind_labels.get(drow["kind"], drow["kind"])
                s_label, s_cls = state_labels.get(drow["state"], (drow["state"], "pill"))
                sent_str = "Not sent yet"
                if drow.get("sent_at"):
                    try:
                        dt = datetime.fromisoformat(drow["sent_at"])
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        sent_str = dt.astimezone(user_tz).strftime("%Y-%m-%d %H:%M %Z")
                    except ValueError:
                        sent_str = str(drow["sent_at"])[:19]
                d_items.append(
                    '<div class="company-row">'
                    '<div class="company-main">'
                    '<div class="company-head">'
                    f'<span class="company-name">{html.escape(k_label)}</span>'
                    f'<span class="{s_cls}">{html.escape(s_label)}</span>'
                    "</div>"
                    f'<p class="company-sub"><code>{html.escape(drow["key"])}</code></p>'
                    "</div>"
                    f'<span class="muted small">{html.escape(sent_str)}</span>'
                    "</div>"
                )
            history_html = (
                '<section class="history-section" aria-label="Recent earnings deliveries">'
                '<div class="card-head"><h2>Recent deliveries</h2></div>'
                f'<div class="company-list">{"".join(d_items)}</div></section>'
            )
        else:
            history_html = (
                '<section class="history-section" aria-label="Recent earnings deliveries">'
                '<div class="card-head"><h2>Recent deliveries</h2></div>'
                '<p class="muted small">No notifications recorded yet.</p></section>'
            )

        section_val = "all" if news_enabled else "earnings"
        return (
            '<form method="post" action="/connections/preferences" data-async="reload">'
            + form_fields(profile, view="digests")
            + f'<input type="hidden" name="section" value="{section_val}">'
            + f'<div class="cards-grid">{alerts_card}{news_card}</div>'
            + '<div class="form-error" role="alert"></div>'
            + '<div class="actions-row">'
            + button("Save preferences", cls="button primary")
            + '<a class="button secondary" href="/?view=preview">Preview next brief</a>'
            + "</div></form>"
            + history_html
        )

    def _render_preview_tab(service, profile, *, show_holdings: bool) -> str:
        tz_name = profile["timezone"]
        pending = notify.notices(settings, profile["person"], include_holdings=show_holdings)
        cards: list[str] = []

        for _key, kind, payload in pending:
            rendered = render_email(kind, payload, timezone_name=tz_name)
            cards.append(
                '<article class="panel">'
                f'<div class="card-head"><h2>{html.escape(rendered.subject)}</h2>'
                f'<span class="badge ok">{html.escape(kind)}</span></div>'
                f'<pre class="hub-preview-text">{html.escape(rendered.text.strip())}</pre>'
                "</article>"
            )

        if not cards:
            sample = service.upcoming(days=7, include_holdings=show_holdings)
            sample_events = sample["events"]
            try:
                local_today = datetime.now(ZoneInfo(tz_name)).date()
            except (ValueError, ZoneInfoNotFoundError):
                local_today = datetime.now(timezone.utc).date()
            sample_payload = {
                "day": str(local_today),
                "events": sample_events,
                "changes": [],
                "documents": [],
                "timezone": tz_name,
                "has_holdings": show_holdings,
            }
            rendered = render_email("weekly_brief", sample_payload, timezone_name=tz_name)
            cards.append(
                '<article class="panel">'
                f'<div class="card-head"><h2>{html.escape(rendered.subject)}</h2>'
                '<span class="badge">Sample (none due right now)</span></div>'
                '<p class="muted small">No notification is due at this moment (quiet day or before your brief hour). '
                "Here is what a 7-day brief looks like from your current follows:</p>"
                f'<pre class="hub-preview-text">{html.escape(rendered.text.strip())}</pre>'
                "</article>"
            )

        return (
            '<div class="actions-row preview-back">'
            '<a class="button secondary" href="/?view=digests">← Back to digests</a>'
            "</div>" + "".join(cards)
        )

    def _render_calendar_tab(service, profile, *, is_windows: bool = False) -> str:
        cal = _calendar_subscribe_parts(service, profile, is_windows=is_windows)
        return (
            '<article class="panel">'
            "<h2>Calendar subscription</h2>"
            '<p class="muted">Subscribe to a read-only calendar of your companies. Calendar apps control refresh timing, which can take hours. Your private link grants access to these events; keep it private.</p>'
            f"{cal['actions_row']}"
            f"{cal['subscribe_hint']}"
            '<div class="copy-box">'
            '<div class="eyebrow">Private calendar link</div>'
            '<div class="copy-row">'
            f'<code id="calendar-link">{html.escape(cal["link"], quote=True)}</code>'
            f'<button type="button" class="{cal["copy_cls"]}" data-copy-code="calendar-link" data-copied="Link copied">Copy link</button>'
            "</div></div>"
            '<div class="calendar-manage">'
            '<button type="button" class="button danger-link btn-sm" popovertarget="reset-feed-popover">Reset private link…</button>'
            "</div>"
            '<div id="reset-feed-popover" popover>'
            "<h2>Reset private calendar link?</h2>"
            '<p class="muted">Existing calendar subscriptions using the current link will stop updating. You will need to subscribe again with the new link.</p>'
            '<div class="actions-row">'
            '<form method="post" action="/connections/reset-feed">'
            + form_fields(profile, view="calendar")
            + button("Reset link", cls="button danger-solid")
            + "</form>"
            '<button type="button" class="button secondary" popovertarget="reset-feed-popover" popovertargetaction="hide">Cancel</button>'
            "</div></div></article>"
        )

    async def static_asset(request):
        name = request.path_params["filename"]
        media_type = _STATIC_ASSETS.get(name)
        if not media_type:
            return Response("Not found.", status_code=404)
        content = resources.files("earnings_watch.web").joinpath(name).read_bytes()
        headers = {"Cache-Control": "public, max-age=31536000, immutable"}
        if not auth:
            headers["X-Content-Type-Options"] = "nosniff"
        return Response(content, media_type=media_type, headers=headers)

    async def home(request):
        try:
            person, info = await identity(request)
            if not person:
                return (
                    auth.entry(request)
                    if auth
                    else Response("Browser sign-in is not configured.", 503)
                )
            filings_enabled = bool(native._filings_service is not None)
            if filings_enabled and not any(
                k in request.query_params for k in ("view", "filter", "scope", "type", "display")
            ):
                return RedirectResponse("/filings", 303, headers={"Cache-Control": "no-store"})

            profile = accounts.profile(settings.db, person)
            page_seq = Catalogue(settings.db).status()["sequence"]
            seen = profile.get("seen_seq") or 0
            changed = accounts.changed_ids(settings.db, person, seen, page_seq)
            follows = PersonalStore(settings.db, person).follows()
            show_holdings = _is_portfolio_admitted(info, follows)
            service = open_service(settings, person, include_holdings=show_holdings)
            news_enabled = settings.integrations.news_digest.enabled

            view = request.query_params.get("view", "upcoming")
            if view not in _VIEWS:
                view = "upcoming"
            if not settings.digests_tab and view in {"digests", "preview"}:
                return RedirectResponse("/?view=upcoming", status_code=303)
            filter_by = request.query_params.get("filter", "all")
            if filter_by not in _FILTERS:
                filter_by = "all"
            scope_by = request.query_params.get("scope", "")
            if scope_by not in _SCOPES:
                scope_by = filter_by if filter_by in {"holdings", "watchlist"} else "all"
            if scope_by == "holdings" and not show_holdings:
                scope_by = "all"
            type_by = request.query_params.get("type", "")
            if type_by not in _TYPES:
                type_by = "earnings" if filter_by == "earnings" else "all"
            display_by = request.query_params.get("display", "agenda")
            if display_by not in _DISPLAYS:
                display_by = "agenda"

            titles = {
                "upcoming": ("Calendar", "Dates and documents for the companies you follow."),
                "companies": (
                    "Tracked companies",
                    "Manage your tracked companies and calendar alerts.",
                ),
                "digests": (
                    "Digests & alerts",
                    "Choose which emails you get, when they arrive, and your timezone.",
                ),
                "calendar": (
                    "Calendar",
                    "Subscribe to a private, read-only feed of your company dates.",
                ),
                "preview": (
                    "Brief preview",
                    "A look at what your next earnings email will contain.",
                ),
            }
            page_title, page_intro = titles[view]

            is_windows = _is_windows_client(request.headers)
            header_action = ""
            if view == "upcoming":
                header_action = (
                    '<button type="button" class="button secondary btn-sm" '
                    'popovertarget="calendar-sync-popover">Subscribe (.ics)</button>'
                )
                tab_body = _render_upcoming_tab(
                    service,
                    profile,
                    changed,
                    show_holdings=show_holdings,
                    scope_by=scope_by,
                    type_by=type_by,
                    display_by=display_by,
                    filings_enabled=filings_enabled,
                    is_windows=is_windows,
                )
            elif view == "companies":
                tab_body, page_intro, header_action = _render_companies_tab(
                    service,
                    profile,
                    follows,
                    show_holdings=show_holdings,
                    news_enabled=news_enabled,
                    filings_enabled=filings_enabled,
                )
            elif view == "digests":
                tab_body = _render_digests_tab(
                    profile, info, show_holdings=show_holdings, news_enabled=news_enabled
                )
            elif view == "preview":
                tab_body = _render_preview_tab(service, profile, show_holdings=show_holdings)
            else:
                tab_body = _render_calendar_tab(service, profile, is_windows=is_windows)

            nav_view = "digests" if view == "preview" else view
            account_label = info.get("displayName") or info.get("email") or ""
            coverage_warnings = (
                service.status().get("coverage_warnings", [])
                if view in {"upcoming", "companies"}
                else []
            )
            return _hub_html(
                hub_page(
                    page_title,
                    tab_body,
                    intro=page_intro,
                    header_action=header_action,
                    active_view=nav_view,
                    account_label=account_label,
                    show_digests_tab=settings.digests_tab,
                    show_filings_tab=bool(native._filings_service is not None),
                    coverage_warnings=coverage_warnings,
                    suite=_suite_for(request),
                )
            )
        except EarningsError as exc:
            return _hub_html(
                hub_page(
                    "Earnings Watch is unavailable",
                    '<article class="panel"><p>' + html.escape(str(exc)) + "</p></article>",
                    show_nav=False,
                ),
                403,
            )
        except Exception:
            return _hub_html(
                hub_page(
                    "Earnings Watch is temporarily unavailable",
                    '<article class="panel"><p>Your companies and preferences are safe. Try again shortly.</p></article>',
                    show_nav=False,
                ),
                503,
            )

    async def change(request):
        wants_json = _wants_json(request)
        form = None
        try:
            person, info = await identity(request)
            if not person or not auth.origin_ok(request):
                if wants_json:
                    return JSONResponse(
                        {"ok": False, "error": "Sign in and refresh this page before saving."},
                        status_code=403,
                        headers={"Cache-Control": "no-store"},
                    )
                return Response("Sign in and refresh this page before saving.", 403)
            # Stream first, so chunked bodies cannot bypass the bound.
            data = bytearray()
            async for chunk in request.stream():
                data.extend(chunk)
                if len(data) > MAX_BODY:
                    return Response("Import is too large.", 413)
            request._body = bytes(data)
            form = await request.form(max_files=1, max_fields=25, max_part_size=MAX_BODY)
            action = request.path_params["action"]
            if (
                action in ("import-preview", "import-apply")
                and directory is not None
                and info.get("portfolio_admitted") is not True
            ):
                return Response("Holdings import is not available for this account.", 403)
            if not settings.integrations.news_digest.enabled and (
                action in ("news-mute", "news-unmute")
                or (action == "preferences" and str(form.get("section", "")).strip() == "news")
            ):
                return Response("Not found.", 404)
            revision = int(str(form.get("revision", "-1")))
            current_profile = accounts.profile(settings.db, person)
            if revision != current_profile["revision"]:
                raise EarningsError("conflict", "This page changed. Refresh before saving.")
            ticker = str(form.get("ticker", "")).upper().strip()
            exchange = str(form.get("exchange", "")).upper().strip()
            view = str(form.get("view", "")).strip()
            redirect_url = (
                f"/?view={view}&keep_seen=1"
                if view in _VIEWS and view != "upcoming"
                else "/?keep_seen=1"
            )
            json_extra: dict = {}
            if action == "preferences":
                section = str(form.get("section", "")).strip()
                updated = dict(current_profile["settings"])
                tz = current_profile["timezone"]
                if section in ("news", "all") and settings.integrations.news_digest.enabled:
                    follows = PersonalStore(settings.db, person).follows()
                    show_holdings = _is_portfolio_admitted(info, follows)
                    updated["news_digest"] = form.get("news_digest") == "on"
                    updated["news_cadence"] = str(
                        form.get("news_cadence", updated["news_cadence"])
                    ).strip()
                    updated["news_weekdays_only"] = form.get("news_weekdays_only") == "on"
                    updated["news_pause_until"] = str(form.get("news_pause_until", "")).strip()
                    if show_holdings and "news_scope" in form:
                        updated["news_scope"] = str(form.get("news_scope")).strip()
                    elif not show_holdings:
                        updated["news_scope"] = "watchlist"
                if section == "timezone":
                    tz = str(form.get("timezone"))
                elif section != "news":
                    for key in ("results", "brief", "weekly_brief", "urgent"):
                        updated[key] = form.get(key) == "on"
                    if form.get("dividend_calendar_mode") is not None:
                        updated["dividend_calendar_mode"] = str(
                            form.get("dividend_calendar_mode")
                        ).strip()
                    updated["hour"] = int(str(form.get("hour")))
                    tz = str(form.get("timezone"))
                accounts.preferences(settings.db, person, revision, updated, tz)
                json_extra = {"message": "Preferences saved."}
            elif action == "watch":
                ir_url = str(form.get("ir_url", "")).strip() or None
                company_name = str(form.get("name", "")).strip()[:120] or None
                result = PersonalStore(settings.db, person).watch(
                    str(form.get("ticker", "")).strip(),
                    exchange,
                    name=company_name,
                    ir_url=ir_url,
                    revision=revision,
                )
                if result["state"] == "ambiguous":
                    exchanges = sorted({r["exchange"] for r in result["candidates"]})
                    raise EarningsError(
                        "ambiguous",
                        f"Choose an exchange for {ticker}: {', '.join(exchanges)}. "
                        "Enter its MIC in the Exchange field.",
                    )
                json_extra = {"message": f"Added {ticker} to watchlist."}
            elif action == "mark-seen":
                current_seq = Catalogue(settings.db).status()["sequence"]
                raw_seq = str(form.get("seen_seq", "")).strip()
                target_seq = min(int(raw_seq), current_seq) if raw_seq else current_seq
                accounts.mark_seen(settings.db, person, max(0, target_seq))
                if wants_json:
                    latest_rev = accounts.profile(settings.db, person)["revision"]
                    return JSONResponse(
                        {"ok": True, "revision": latest_rev, "message": "Changes marked as seen."},
                        headers={"Cache-Control": "no-store"},
                    )
                return RedirectResponse("/", 303)
            elif action == "unwatch":
                PersonalStore(settings.db, person).unwatch(
                    ticker,
                    exchange,
                    revision=revision,
                    include_holdings=(
                        directory is None or bool(info.get("portfolio_admitted") is True)
                    ),
                )
                json_extra = {"message": f"Removed {ticker} from watchlist."}
            elif action in ("mute", "unmute"):
                is_muting = action == "mute"
                accounts.mute(settings.db, person, ticker, exchange, is_muting, revision=revision)
                remaining = accounts.mutes(settings.db, person)
                wildcard_active = (ticker, "") in remaining
                if exchange == "" or wildcard_active:
                    json_extra = {
                        "channel": "calendar",
                        "muted": wildcard_active or (ticker, exchange) in remaining,
                        "reload": True,
                        "message": (
                            f"Muted calendar alerts for {ticker}."
                            if is_muting
                            else f"Updated calendar alerts for {ticker}."
                        ),
                    }
                else:
                    json_extra = {
                        "channel": "calendar",
                        "muted": is_muting,
                        "next_action": "unmute" if is_muting else "mute",
                        "next_exchange": exchange,
                        "next_label": "Alerts: Off" if is_muting else "Alerts: On",
                        "message": (
                            f"Muted alerts for {ticker}."
                            if is_muting
                            else f"Enabled alerts for {ticker}."
                        ),
                    }
            elif action in ("news-mute", "news-unmute"):
                is_muting = action == "news-mute"
                accounts.news_mute(
                    settings.db, person, ticker, exchange, is_muting, revision=revision
                )
                remaining_news = set(
                    accounts.profile(settings.db, person)["settings"]["news_mutes"]
                )
                wildcard_news = f"{ticker}:" in remaining_news
                if exchange == "" or wildcard_news:
                    json_extra = {
                        "channel": "news",
                        "muted": wildcard_news or f"{ticker}:{exchange}" in remaining_news,
                        "reload": True,
                        "message": (
                            f"Muted news digest for {ticker}."
                            if is_muting
                            else f"Updated news digest for {ticker}."
                        ),
                    }
                else:
                    json_extra = {
                        "channel": "news",
                        "muted": is_muting,
                        "next_action": "news-unmute" if is_muting else "news-mute",
                        "next_exchange": exchange,
                        "next_label": "News: Off" if is_muting else "News: On",
                        "message": (
                            f"Muted news digest for {ticker}."
                            if is_muting
                            else f"Enabled news digest for {ticker}."
                        ),
                    }
            elif action == "reset-feed":
                accounts.feed_token(
                    settings.db,
                    person,
                    (settings.data_dir / "calendar.key").read_bytes(),
                    rotate=True,
                    revision=revision,
                )
                json_extra = {"message": "Private calendar link reset."}
            elif action == "import-preview":
                text = str(form.get("companies", ""))
                upload = form.get("file")
                if isinstance(upload, UploadFile) and upload.filename:
                    try:
                        text = (await upload.read(MAX_BODY)).decode("utf-8-sig")
                    except UnicodeDecodeError:
                        raise EarningsError(
                            "invalid_argument", "Upload a UTF-8 CSV or plain text file."
                        ) from None
                result = interests.preview(settings, person, text)
                unlisted_html = ""
                if result.get("unlisted"):
                    unlisted_html = (
                        "<p>Will queue "
                        + str(len(result["unlisted"]))
                        + " unlisted companies for automatic registration:</p><ul>"
                        + "".join(
                            "<li>"
                            + html.escape(
                                (r["ticker"] + (" " + r["exchange"] if r["exchange"] else ""))
                            )
                            + "</li>"
                            for r in result["unlisted"]
                        )
                        + "</ul>"
                    )
                body = (
                    '<article class="panel"><p>Adds '
                    + str(result["adds"])
                    + ", removes "
                    + str(result["removes"])
                    + " uploaded holdings. Mutes, portfolio sync and watchlist are preserved.</p><ul>"
                    + "".join(
                        "<li>" + html.escape(r["ticker"] + " " + r["exchange"]) + "</li>"
                        for r in result["items"]
                    )
                    + "</ul>"
                    + unlisted_html
                    + '<div class="actions-row"><form method="post" action="/connections/import-apply">'
                    + form_fields(accounts.profile(settings.db, person), view="companies")
                    + '<input type="hidden" name="handle" value="'
                    + html.escape(result["handle"], quote=True)
                    + '">'
                    + button("Replace uploaded holdings", cls="button primary")
                    + '</form><a class="button secondary" href="/?view=companies">Cancel</a></div></article>'
                )
                account_label = info.get("displayName") or info.get("email") or ""
                return _hub_html(
                    hub_page(
                        "Review holdings import",
                        body,
                        intro="Check what will change before replacing your uploaded holdings.",
                        active_view="companies",
                        account_label=account_label,
                        suite=_suite_for(request),
                    )
                )
            elif action == "import-apply":
                interests.apply(settings, person, str(form.get("handle", "")))
                json_extra = {"message": "Uploaded holdings replaced."}
            else:
                return Response("Unknown action.", 404)
            if wants_json:
                latest_rev = accounts.profile(settings.db, person)["revision"]
                return JSONResponse(
                    {"ok": True, "revision": latest_rev, **json_extra},
                    headers={"Cache-Control": "no-store"},
                )
            return RedirectResponse(redirect_url, 303)
        except (EarningsError, ValueError, KeyError) as exc:
            if isinstance(exc, EarningsError) and exc.code == "unauthorized":
                if wants_json:
                    return JSONResponse(
                        {"ok": False, "error": str(exc)},
                        status_code=403,
                        headers={"Cache-Control": "no-store"},
                    )
                return _hub_html(
                    hub_page(
                        "Access unavailable",
                        '<article class="panel"><p>' + html.escape(str(exc)) + "</p></article>",
                        show_nav=False,
                    ),
                    403,
                )
            if wants_json:
                return JSONResponse(
                    {"ok": False, "error": str(exc)},
                    status_code=409,
                    headers={"Cache-Control": "no-store"},
                )
            back_view = ""
            if form is not None:
                try:
                    back_view = str(form.get("view", "")).strip()
                except Exception:
                    back_view = ""
            back_href = (
                f"/?view={back_view}" if back_view in _VIEWS and back_view != "upcoming" else "/"
            )
            return _hub_html(
                hub_page(
                    "Please review your change",
                    '<article class="panel"><p>'
                    + html.escape(str(exc))
                    + f'</p><div class="actions-row"><a class="button primary" href="{back_href}">Return to Earnings Watch</a></div></article>',
                    active_view=back_view if back_view in _VIEWS else "upcoming",
                    show_nav=False,
                ),
                409,
            )
        except Exception:
            if wants_json:
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "Could not save right now. Refresh the page and try again.",
                    },
                    status_code=503,
                    headers={"Cache-Control": "no-store"},
                )
            return _hub_html(
                hub_page(
                    "Could not save right now",
                    '<article class="panel"><p>Refresh the page and try again. Your existing preferences are retained.</p></article>',
                    show_nav=False,
                ),
                503,
            )

    async def internal_targets(request):
        if not _valid_bearer(request.headers, settings.targets_tokens_env):
            return JSONResponse(
                {"error": "unauthorized"}, status_code=401, headers={"Cache-Control": "no-store"}
            )
        if settings.directory_required and directory is None:
            return JSONResponse(
                {"error": "identity directory unavailable"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        try:
            payload = await _targets_payload(settings, directory)
        except Exception:
            return JSONResponse(
                {"error": "identity directory unavailable"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(payload, status_code=200, headers={"Cache-Control": "no-store"})

    async def internal_news_links(request):
        if not _valid_bearer(request.headers, settings.targets_tokens_env):
            return JSONResponse(
                {"error": "unauthorized"}, status_code=401, headers={"Cache-Control": "no-store"}
            )
        if settings.directory_required and directory is None:
            return JSONResponse(
                {"error": "identity directory unavailable"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        raw_cl = request.headers.get("content-length")
        if raw_cl:
            try:
                parsed_cl = int(raw_cl)
            except ValueError:
                return JSONResponse(
                    {"error": "invalid content-length"},
                    status_code=400,
                    headers={"Cache-Control": "no-store"},
                )
            if parsed_cl < 0:
                return JSONResponse(
                    {"error": "invalid content-length"},
                    status_code=400,
                    headers={"Cache-Control": "no-store"},
                )
            if parsed_cl > MAX_NEWS_LINKS_BODY:
                return JSONResponse(
                    {"error": "payload too large"},
                    status_code=413,
                    headers={"Cache-Control": "no-store"},
                )
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_NEWS_LINKS_BODY:
                return JSONResponse(
                    {"error": "payload too large"},
                    status_code=413,
                    headers={"Cache-Control": "no-store"},
                )
            chunks.append(chunk)
        try:
            body = json.loads(b"".join(chunks).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JSONResponse(
                {"error": "invalid json"},
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )
        if not isinstance(body, dict) or not isinstance(body.get("links"), list):
            return JSONResponse(
                {"error": "body must contain a links array"},
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )
        raw_links = body["links"]
        if len(raw_links) > MAX_NEWS_LINKS_ITEMS:
            return JSONResponse(
                {"error": f"at most {MAX_NEWS_LINKS_ITEMS} links per request"},
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )
        validated: list[dict] = []
        pre_skipped = 0
        for item in raw_links:
            if not isinstance(item, dict):
                pre_skipped += 1
                continue
            source_key = str(item.get("source_key") or "").strip()
            raw_url = str(item.get("url") or item.get("canonical_url") or "").strip()
            headline = str(item.get("headline") or "").strip()[:500]
            if not source_key or not raw_url or not headline:
                pre_skipped += 1
                continue
            try:
                safe_url = public_url(raw_url)
            except ValueError:
                pre_skipped += 1
                continue
            raw_pub = item.get("published_at")
            if raw_pub is None:
                raw_pub = item.get("published")
            published_at = (
                str(raw_pub).strip()[:64] if raw_pub is not None and str(raw_pub).strip() else None
            )
            validated.append(
                {
                    "source_key": source_key,
                    "canonical_url": safe_url,
                    "provider": str(item.get("provider") or "").strip().lower()[:64],
                    "headline": headline,
                    "published_at": published_at,
                    "gist": str(item.get("gist") or "").strip()[:1000],
                    "story_key": str(item.get("story_key") or "").strip()[:128],
                    "origin": str(item.get("origin") or "digest").strip()[:64] or "digest",
                }
            )
        upserted, db_skipped = await asyncio.to_thread(
            Catalogue(settings.db).upsert_news_links, validated
        )
        return JSONResponse(
            {"ok": True, "upserted": upserted, "skipped": pre_skipped + db_skipped},
            status_code=200,
            headers={"Cache-Control": "no-store"},
        )

    async def internal_library_targets(request):
        if not _valid_bearer(request.headers, settings.library_targets_tokens_env):
            return JSONResponse(
                {"error": "unauthorized"}, status_code=401, headers={"Cache-Control": "no-store"}
            )
        if settings.directory_required and directory is None:
            return JSONResponse(
                {"error": "identity directory unavailable"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        raw_schema = request.query_params.get("schema", "1").strip()
        if raw_schema not in {"1", "2"}:
            return JSONResponse(
                {"error": "unsupported schema version"},
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )
        try:
            payload = await _library_targets_payload(
                settings, directory, schema_version=int(raw_schema)
            )
        except Exception:
            return JSONResponse(
                {"error": "identity directory unavailable"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(payload, status_code=200, headers={"Cache-Control": "no-store"})

    async def internal_ir_asset_download(request):
        if not _valid_bearer(request.headers, settings.library_targets_tokens_env):
            return JSONResponse(
                {"error": "unauthorized"}, status_code=401, headers={"Cache-Control": "no-store"}
            )
        asset_id = str(request.path_params.get("asset_id") or "").strip()
        if not is_valid_asset_id(asset_id):
            return JSONResponse(
                {"error": "not found"}, status_code=404, headers={"Cache-Control": "no-store"}
            )
        library = LibraryReader(settings.db)
        asset = await asyncio.to_thread(library.ir_asset, asset_id)
        if asset is None:
            return JSONResponse(
                {"error": "not found"}, status_code=404, headers={"Cache-Control": "no-store"}
            )
        cached_hit = await asyncio.to_thread(
            read_cached_ir_asset,
            settings.data_dir,
            asset_id,
            max_bytes=MAX_IR_ASSET_BYTES,
        )
        if cached_hit is not None:
            bin_path, media_type = cached_hit
            return FileResponse(
                bin_path,
                status_code=200,
                media_type=media_type,
                headers={
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                },
            )
        try:
            asset_url = public_url(str(asset.get("url") or ""))
        except ValueError:
            return JSONResponse(
                {"error": "invalid asset url"},
                status_code=502,
                headers={"Cache-Control": "no-store"},
            )
        asset_host = (urlsplit(asset_url).hostname or "").lower()
        if not asset_host:
            return JSONResponse(
                {"error": "invalid asset url"},
                status_code=502,
                headers={"Cache-Control": "no-store"},
            )
        allowed_hosts: set[str] = {asset_host}
        source_key = str(asset.get("source_key") or "")
        if source_key:
            sources = await asyncio.to_thread(library.sources)
            issuer_source = next((s for s in sources if s.key == source_key), None)
            if issuer_source is not None:
                allowed_hosts |= _source_hosts(issuer_source)
        allowed_apex = {a for h in allowed_hosts if (a := apex_domain(h))}
        data: bytes
        raw_content_type: str
        use_browser_fallback = False
        try:
            if isinstance(shared_asset_transport, Transport):
                resp = await shared_asset_transport.get(
                    asset_url,
                    allow_hosts=allowed_hosts,
                    allow_apex=allowed_apex,
                    use_cache=False,
                )
            else:
                resp = await shared_asset_transport.get(asset_url)
            if resp.status == 200:
                data = resp.body
                raw_content_type = resp.content_type
            elif resp.status in {403, 429} and browser is not None and hasattr(browser, "download"):
                use_browser_fallback = True
            else:
                return JSONResponse(
                    {"error": "asset fetch failed"},
                    status_code=502,
                    headers={"Cache-Control": "no-store"},
                )
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", 0)
            is_connect_or_tls = type(exc).__name__ in {
                "ConnectError",
                "SSLError",
                "SSLCertVerificationError",
            }
            if (
                (status in {403, 429} or is_connect_or_tls)
                and browser is not None
                and hasattr(browser, "download")
            ):
                use_browser_fallback = True
            else:
                return JSONResponse(
                    {"error": "asset fetch failed"},
                    status_code=502,
                    headers={"Cache-Control": "no-store"},
                )
        if use_browser_fallback:
            try:
                try:
                    dl = await browser.download(asset_url, max_bytes=MAX_IR_ASSET_BYTES)
                except TypeError:
                    dl = await browser.download(asset_url)
                if isinstance(dl, tuple) and len(dl) == 2:
                    data, raw_content_type = dl[0], str(dl[1] or "")
                elif hasattr(dl, "body"):
                    data = dl.body
                    raw_content_type = str(getattr(dl, "content_type", "") or "")
                elif isinstance(dl, (bytes, bytearray)):
                    data = bytes(dl)
                    raw_content_type = ""
                else:
                    raise ValueError("unsupported browser download result")
            except Exception:
                return JSONResponse(
                    {"error": "asset fetch failed"},
                    status_code=502,
                    headers={"Cache-Control": "no-store"},
                )
        if len(data) > MAX_IR_ASSET_BYTES:
            return JSONResponse(
                {"error": "asset exceeds size limit"},
                status_code=502,
                headers={"Cache-Control": "no-store"},
            )
        media_type = normalize_media_type(raw_content_type)
        await asyncio.to_thread(
            write_cached_ir_asset,
            settings.data_dir,
            asset_id,
            data,
            media_type,
            max_bytes=MAX_IR_ASSET_BYTES,
        )
        return Response(
            content=data,
            status_code=200,
            media_type=media_type,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def calendar_feed(request):
        person = await asyncio.to_thread(
            accounts.feed_person, settings.db, request.path_params["token"]
        )
        if not person:
            return Response(status_code=404)
        try:
            include_holdings = True
            if directory:
                who = await directory.resolve(person)
                if not who["admitted"] or who["disabled"]:
                    return Response(status_code=404)
                include_holdings = bool(who.get("portfolio_admitted") is True)
            elif settings.directory_required:
                return Response(status_code=503)
            content = await asyncio.to_thread(
                lambda: open_service(settings, person).calendar_ics(
                    include_holdings=include_holdings
                )
            )
            return Response(
                content,
                media_type="text/calendar; charset=utf-8",
                headers={
                    "Cache-Control": "private, no-store",
                    "Content-Disposition": 'inline; filename="earnings-watch.ics"',
                    "Referrer-Policy": "no-referrer",
                    "X-Content-Type-Options": "nosniff",
                },
            )
        except Exception:
            return Response(status_code=503)

    async def health(request):
        try:
            result = await asyncio.to_thread(integrity, settings.db)
            return JSONResponse({"integrity": result}, 200 if result == "ok" else 503)
        except Exception:
            return JSONResponse({"error": "unavailable"}, 503)

    @asynccontextmanager
    async def lifespan(app):
        async with native.app.router.lifespan_context(native.app):
            yield

    async def legacy_connections_redirect(request):
        target = f"/?{request.url.query}" if request.url.query else "/"
        return RedirectResponse(target, status_code=308, headers={"Cache-Control": "no-store"})

    routes: list[BaseRoute] = [
        Route("/", home),
        Route("/health", health),
        Route("/internal/targets", internal_targets, methods=["GET"]),
        Route("/internal/news-links", internal_news_links, methods=["POST"]),
        Route("/internal/library-targets", internal_library_targets, methods=["GET"]),
        Route(
            "/internal/ir-assets/{asset_id}/download",
            internal_ir_asset_download,
            methods=["GET"],
        ),
        Route("/connections/assets/{filename}", static_asset, methods=["GET"]),
        Route("/connections", legacy_connections_redirect, methods=["GET"]),
        Route("/connections/", legacy_connections_redirect, methods=["GET"]),
        Route("/calendar/{token}.ics", calendar_feed),
    ]
    if auth:
        routes += auth.routes()
    filings_svc = native._filings_service
    if filings_svc is not None:
        from filings_library.web_api import API_SECURITY_HEADERS, WebShellConfig, build_web_routes

        async def _resolve_web_subject(request):
            who = auth.identity(request) if auth is not None else None
            if not who or not who.get("sub"):
                return (
                    None,
                    False,
                    JSONResponse(
                        {"error": "unauthorized"}, status_code=401, headers=API_SECURITY_HEADERS
                    ),
                )
            subject = str(who["sub"])
            include_holdings = True
            if directory is not None:
                try:
                    info = await directory.resolve(subject)
                except EarningsError as exc:
                    if exc.code == "unauthorized":
                        return (
                            None,
                            False,
                            JSONResponse(
                                {"error": "unauthorized"},
                                status_code=401,
                                headers=API_SECURITY_HEADERS,
                            ),
                        )
                    return (
                        None,
                        False,
                        JSONResponse(
                            {"error": "identity directory unavailable"},
                            status_code=503,
                            headers=API_SECURITY_HEADERS,
                        ),
                    )
                except Exception:
                    return (
                        None,
                        False,
                        JSONResponse(
                            {"error": "identity directory unavailable"},
                            status_code=503,
                            headers=API_SECURITY_HEADERS,
                        ),
                    )
                if not info.get("admitted") or info.get("disabled"):
                    return (
                        None,
                        False,
                        JSONResponse(
                            {"error": "forbidden"}, status_code=403, headers=API_SECURITY_HEADERS
                        ),
                    )
                include_holdings = bool(info.get("portfolio_admitted") is True)
            elif settings.directory_required:
                return (
                    None,
                    False,
                    JSONResponse(
                        {"error": "identity directory unavailable"},
                        status_code=503,
                        headers=API_SECURITY_HEADERS,
                    ),
                )
            return subject, include_holdings, None

        async def api_company_calendar(request):
            subject, include_holdings, err = await _resolve_web_subject(request)
            if err is not None or subject is None:
                return err or JSONResponse(
                    {"error": "unauthorized"}, status_code=401, headers=API_SECURITY_HEADERS
                )
            source_key = str(request.path_params["source_key"]).strip()
            try:
                brief = await asyncio.to_thread(
                    lambda: open_service(
                        settings, subject, include_holdings=include_holdings
                    ).company_brief_calendar(source_key)
                )
            except EarningsError as exc:
                status = 404 if exc.code == "not_found" else 400
                return JSONResponse(
                    {"error": exc.code, "detail": exc.message},
                    status_code=status,
                    headers=API_SECURITY_HEADERS,
                )
            return JSONResponse(brief, status_code=200, headers=API_SECURITY_HEADERS)

        async def api_company_news(request):
            subject, _, err = await _resolve_web_subject(request)
            if err is not None or subject is None:
                return err or JSONResponse(
                    {"error": "unauthorized"}, status_code=401, headers=API_SECURITY_HEADERS
                )
            source_key = str(request.path_params["source_key"]).strip()
            from filings_library.targets_client import HubUnavailableError

            from .store.news_archive import build_company_news_feed

            try:
                allowed = await filings_svc._readable_keys(subject)
                if source_key not in allowed:
                    return JSONResponse(
                        {"error": "not_found", "detail": "Company not accessible"},
                        status_code=404,
                        headers=API_SECURITY_HEADERS,
                    )
                docs = await filings_svc.list_documents(
                    subject, source_key=source_key, form_family="current_report", limit=25
                )
            except HubUnavailableError as exc:
                return JSONResponse(
                    {"error": "hub_unavailable", "detail": str(exc)},
                    status_code=503,
                    headers=API_SECURITY_HEADERS,
                )

            def _load_news() -> tuple[bool, list[dict], list[dict]]:
                reader = LibraryReader(settings.db)
                verified_links = reader.news_links(source_key, limit=50)
                src = None
                try:
                    for candidate in reader.sources():
                        if candidate.key == source_key:
                            src = candidate
                            break
                except Exception:
                    src = None
                comp = filings_svc.store.get_company(source_key) if src is None else None
                company_name = src.name if src is not None else (comp.name if comp else source_key)
                company_issuer = src.issuer if src is not None else ""
                company_ticker = src.ticker if src is not None else (comp.ticker if comp else "")
                return build_company_news_feed(
                    settings.news_archive_path,
                    verified_links=verified_links,
                    name=company_name,
                    issuer=company_issuer,
                    ticker=company_ticker,
                    source_key=source_key,
                    limit=25,
                )

            news_archive_available, articles, mentions = await asyncio.to_thread(_load_news)
            return JSONResponse(
                {
                    "source_key": source_key,
                    "mode": (
                        "archive_and_regulatory"
                        if (news_archive_available or articles)
                        else "regulatory_v0"
                    ),
                    "news_archive_available": news_archive_available,
                    "digests_url": settings.digests_external_url or None,
                    "articles": articles,
                    "mentions": mentions,
                    "items": docs,
                },
                status_code=200,
                headers=API_SECURITY_HEADERS,
            )

        async def api_company_market(request):
            subject, _, err = await _resolve_web_subject(request)
            if err is not None or subject is None:
                return err or JSONResponse(
                    {"error": "unauthorized"}, status_code=401, headers=API_SECURITY_HEADERS
                )
            source_key = str(request.path_params["source_key"]).strip()
            range_key = str(request.query_params.get("range") or "1y").strip().lower()
            from filings_library.targets_client import HubUnavailableError

            from .engine.market import build_market_payload
            from .store.market import (
                read_bars_checked,
                read_corporate_actions,
                read_fx_rate,
                read_instrument,
            )

            try:
                allowed = await filings_svc._readable_keys(subject)
                if source_key not in allowed:
                    return JSONResponse(
                        {"error": "not_found", "detail": "Company not accessible"},
                        status_code=404,
                        headers=API_SECURITY_HEADERS,
                    )
            except HubUnavailableError as exc:
                return JSONResponse(
                    {"error": "hub_unavailable", "detail": str(exc)},
                    status_code=503,
                    headers=API_SECURITY_HEADERS,
                )

            def _load_market() -> tuple[dict, dict | None]:
                instrument = read_instrument(settings.market_db, source_key)
                bar_res = read_bars_checked(settings.market_db, source_key)
                actions = read_corporate_actions(settings.market_db, source_key)
                events = [
                    ev
                    for ev in LibraryReader(settings.db).events()
                    if str(ev.get("issuer_key") or "") == source_key
                ]
                mkt = build_market_payload(
                    source_key=source_key,
                    instrument=instrument,
                    bars=bar_res.bars,
                    actions=actions,
                    events=events,
                    release_times=LibraryReader(settings.db).release_times(),
                    range_key=range_key,
                    basis_mismatch=bar_res.basis_mismatch,
                )
                return mkt, instrument

            payload, instrument = await asyncio.to_thread(_load_market)
            valuation = None
            try:
                from datetime import date, timedelta

                from filings_library.financials import (
                    compute_bank_valuation,
                    compute_corporate_valuation,
                )

                stmts = await filings_svc.statements(
                    subject,
                    source_key,
                    periodicity="combined",
                    max_periods=8,
                )
                val_inputs = stmts.get("valuation_inputs")
                if val_inputs and val_inputs.get("template") in ("corporate", "bank"):
                    mcap = instrument.get("market_cap") if isinstance(instrument, dict) else None
                    mkt_ccy = (
                        str(instrument.get("currency") or "")
                        if isinstance(instrument, dict)
                        else ""
                    )
                    rep_ccy = str(val_inputs.get("currency") or "")
                    fx_rate: float | None = None
                    fx_date: str | None = None
                    if mkt_ccy and rep_ccy and mkt_ccy.upper() != rep_ccy.upper():
                        fx_hit = await asyncio.to_thread(
                            read_fx_rate, settings.market_db, mkt_ccy, rep_ccy
                        )
                        if fx_hit is not None:
                            fx_rate, fx_date = fx_hit
                    if val_inputs.get("template") == "corporate":
                        valuation = compute_corporate_valuation(
                            val_inputs,
                            market_cap=float(mcap) if isinstance(mcap, (int, float)) else None,
                            market_currency=mkt_ccy or None,
                            fx_rate=fx_rate,
                            fx_date=fx_date,
                        )
                    else:
                        # Bank-only: P/BV, P/TBV, RoTBV, Equity->TBV->CET1 bridge + Dividend & Buyback Yield
                        summary = payload.get("summary") or {}
                        div_y = summary.get("ttm_yield_pct")
                        div_src: str | None = "market" if div_y is not None else None
                        bb_amt: float | None = None
                        bb_ccy: str | None = None
                        bb_fx: float | None = None
                        bb_lbl: str | None = None
                        try:
                            cap = await filings_svc.get_company_capital_returns(subject, source_key)
                        except Exception:
                            cap = None
                        if isinstance(cap, dict):
                            # Fallback to filing dividend_declarations when yfinance has 0 dividends (e.g. UK .L banks)
                            close_val = summary.get("close")
                            if (
                                div_y is None
                                and isinstance(close_val, (int, float))
                                and close_val > 0
                            ):
                                as_of_raw = str(summary.get("as_of") or "")[:10]
                                ref_day = (
                                    date.fromisoformat(as_of_raw)
                                    if len(as_of_raw) == 10
                                    else date.today()
                                )
                                cutoff = ref_day - timedelta(days=365)
                                decs = [
                                    *(cap.get("dividends") or []),
                                    *(cap.get("upcoming_dividends") or []),
                                    *(cap.get("past_dividends") or []),
                                ]
                                f_divs: list[tuple[date, float]] = []
                                seen_dates: set[str] = set()
                                for d in decs:
                                    if str(d.get("kind") or "").lower() == "special":
                                        continue
                                    d_date_s = str(
                                        d.get("ex_date")
                                        or d.get("pay_date")
                                        or d.get("declaration_date")
                                        or d.get("declared_date")
                                        or ""
                                    )[:10]
                                    if len(d_date_s) != 10 or d_date_s in seen_dates:
                                        continue
                                    try:
                                        dd = date.fromisoformat(d_date_s)
                                    except ValueError:
                                        continue
                                    if not (cutoff < dd <= ref_day):
                                        continue
                                    amt = (
                                        d.get("amount")
                                        if d.get("amount") is not None
                                        else d.get("amount_per_share")
                                    )
                                    d_ccy = str(d.get("currency") or "").upper()
                                    if not isinstance(amt, (int, float)) or amt <= 0:
                                        continue
                                    if d_ccy in ("GBP", "GBX") and str(d.get("currency") or "") in (
                                        "GBp",
                                        "GBX",
                                        "GBx",
                                    ):
                                        amt = float(amt) / 100.0
                                        d_ccy = "GBP"
                                    if d_ccy and mkt_ccy and d_ccy != mkt_ccy.upper():
                                        d_fx = await asyncio.to_thread(
                                            read_fx_rate, settings.market_db, d_ccy, mkt_ccy
                                        )
                                        if d_fx is None:
                                            continue
                                        amt = float(amt) * d_fx[0]
                                    seen_dates.add(d_date_s)
                                    f_divs.append((dd, float(amt)))
                                f_divs.sort(key=lambda x: x[0])
                                if (
                                    len(f_divs) in (2, 3, 5)
                                    and (f_divs[-1][0] - f_divs[0][0]).days >= 340
                                ):
                                    f_divs = f_divs[1:]
                                if f_divs:
                                    div_y = round(
                                        sum(v for _, v in f_divs) / float(close_val) * 100.0, 2
                                    )
                                    div_src = "filings"
                            # Active buyback authorization for bank Total Shareholder Yield
                            active_bbs = cap.get("active_buybacks") or []
                            if active_bbs:
                                top_bb = active_bbs[0]
                                raw_bb = top_bb.get("authorized_amount")
                                if isinstance(raw_bb, (int, float)) and raw_bb > 0:
                                    bb_amt = float(raw_bb)
                                    bb_ccy = str(top_bb.get("currency") or rep_ccy).upper()
                                    bb_lbl = "Active auth."
                                    if bb_ccy and rep_ccy and bb_ccy != rep_ccy.upper():
                                        bb_hit = await asyncio.to_thread(
                                            read_fx_rate, settings.market_db, bb_ccy, rep_ccy
                                        )
                                        if bb_hit is not None:
                                            bb_fx = bb_hit[0]
                        valuation = compute_bank_valuation(
                            val_inputs,
                            market_cap=float(mcap) if isinstance(mcap, (int, float)) else None,
                            market_currency=mkt_ccy or None,
                            fx_rate=fx_rate,
                            fx_date=fx_date,
                            dividend_yield_pct=float(div_y)
                            if isinstance(div_y, (int, float))
                            else None,
                            dividend_yield_source=div_src,
                            buyback_amount=bb_amt,
                            buyback_currency=bb_ccy,
                            buyback_fx_rate=bb_fx,
                            buyback_label=bb_lbl,
                        )
            except Exception:
                valuation = None
            payload["valuation"] = (
                _current_bank_valuation(valuation)
                if valuation and valuation.get("template") == "bank"
                else valuation
            )
            return JSONResponse(payload, status_code=200, headers=API_SECURITY_HEADERS)

        async def _build_bank_comps_payload(subject):
            from statistics import median
            from typing import Any

            from filings_library.financials import compute_bank_valuation

            from .engine.market import build_market_payload
            from .store.market import (
                read_bars_checked,
                read_corporate_actions,
                read_fx_rate,
                read_instrument,
            )

            report = await filings_svc.bank_comparison_report(subject)
            rows: list[dict[str, Any]] = []
            for bank in report["banks"]:
                sk = bank["source_key"]
                val_inputs = bank["inputs"]

                def _load_mkt(key: str = sk) -> tuple[dict[str, Any], dict[str, Any] | None]:
                    inst = read_instrument(settings.market_db, key)
                    bar_res = read_bars_checked(settings.market_db, key)
                    actions = read_corporate_actions(settings.market_db, key)
                    mkt = build_market_payload(
                        source_key=key,
                        instrument=inst,
                        bars=bar_res.bars,
                        actions=actions,
                        events=[],
                        range_key="1y",
                        basis_mismatch=bar_res.basis_mismatch,
                    )
                    return mkt, inst

                try:
                    mkt_payload, instrument = await asyncio.to_thread(_load_mkt)
                except Exception:
                    mkt_payload, instrument = {}, None

                mcap = instrument.get("market_cap") if isinstance(instrument, dict) else None
                mkt_ccy = (
                    str(instrument.get("currency") or "") if isinstance(instrument, dict) else ""
                )
                rep_ccy = str(val_inputs.get("currency") or "")
                fx_rate: float | None = None
                fx_date: str | None = None
                if mkt_ccy and rep_ccy and mkt_ccy.upper() != rep_ccy.upper():
                    try:
                        fx_hit = await asyncio.to_thread(
                            read_fx_rate, settings.market_db, mkt_ccy, rep_ccy
                        )
                        if fx_hit is not None:
                            fx_rate, fx_date = fx_hit
                    except Exception:
                        pass

                summary = mkt_payload.get("summary") or {}
                div_y = summary.get("ttm_yield_pct")
                div_src: str | None = "market" if div_y is not None else None
                bb_amt: float | None = None
                bb_ccy: str | None = None
                bb_fx: float | None = None
                bb_lbl: str | None = None
                try:
                    cap = await filings_svc.get_company_capital_returns(subject, sk)
                except Exception:
                    cap = None
                if isinstance(cap, dict):
                    active_bbs = cap.get("active_buybacks") or []
                    if active_bbs:
                        top_bb = active_bbs[0]
                        raw_bb = top_bb.get("authorized_amount")
                        if isinstance(raw_bb, (int, float)) and raw_bb > 0:
                            bb_amt = float(raw_bb)
                            bb_ccy = str(top_bb.get("currency") or rep_ccy).upper()
                            bb_lbl = "Active auth."
                            if bb_ccy and rep_ccy and bb_ccy != rep_ccy.upper():
                                try:
                                    bb_hit = await asyncio.to_thread(
                                        read_fx_rate, settings.market_db, bb_ccy, rep_ccy
                                    )
                                    if bb_hit is not None:
                                        bb_fx = bb_hit[0]
                                except Exception:
                                    pass

                val = compute_bank_valuation(
                    val_inputs,
                    market_cap=float(mcap) if isinstance(mcap, (int, float)) else None,
                    market_currency=mkt_ccy or None,
                    fx_rate=fx_rate,
                    fx_date=fx_date,
                    dividend_yield_pct=float(div_y) if isinstance(div_y, (int, float)) else None,
                    dividend_yield_source=div_src,
                    buyback_amount=bb_amt,
                    buyback_currency=bb_ccy,
                    buyback_fx_rate=bb_fx,
                    buyback_label=bb_lbl,
                )
                val = _current_bank_valuation(val)
                if not val:
                    continue
                warn_msgs = bank["warnings"]
                outdated = _is_outdated(str(val_inputs.get("bs_period_end") or ""))
                rows.append(
                    {
                        "source_key": sk,
                        "ticker": bank["ticker"] or sk.upper(),
                        "name": bank["name"] or sk,
                        "followed": bank["followed"],
                        "outdated": outdated,
                        "currency": val.get("currency") or "",
                        "market_cap": val.get("market_cap"),
                        "p_to_tbv": val.get("p_to_tbv"),
                        "p_to_bv": val.get("p_to_bv"),
                        "rotbv_pct": val.get("rotbv_pct"),
                        "rotbv_basis": val.get("rotbv_basis"),
                        "pe_ltm": val.get("pe_ltm"),
                        "pe_ltm_nm": bool(val.get("pe_ltm_nm")),
                        "implied_coe_pct": val.get("implied_coe_pct"),
                        "total_shareholder_yield_pct": val.get("total_shareholder_yield_pct"),
                        "dividend_yield_pct": val.get("dividend_yield_pct"),
                        "buyback_yield_pct": val.get("buyback_yield_pct"),
                        "cet1_ratio_pct": val.get("cet1_ratio_pct"),
                        "cet1_ratio_period": val.get("cet1_ratio_period"),
                        "cet1_ratio_period_end": val.get("cet1_ratio_period_end"),
                        "cet1_ratio_verification_status": val.get("cet1_ratio_verification_status"),
                        "cet1_mda_headroom_verification_status": val.get(
                            "cet1_mda_headroom_verification_status"
                        ),
                        "cet1_mda_headroom_bps": val.get("cet1_mda_headroom_bps"),
                        "cost_to_income_pct": val.get("cost_to_income_pct"),
                        "operating_jaws_pp": val.get("operating_jaws_pp"),
                        "cost_of_risk_bps": val.get("cost_of_risk_bps"),
                        "npl_ratio_pct": val.get("npl_ratio_pct"),
                        "npl_coverage_pct": val.get("npl_coverage_pct"),
                        "bs_period": val.get("bs_period") or "",
                        "net_income_period": val.get("net_income_period") or "",
                        **{
                            key: val.get(key)
                            for key in (
                                "net_income_period_end",
                                "ordinary_net_income",
                                "ordinary_income_period_end",
                                "ordinary_income_evidence",
                                "opening_tbv_date",
                                "income_warning",
                                "return_warning",
                                "intangibles_carried_from",
                                "cet1_scope",
                                "cet1_scope_evidence",
                                "cet1_verification_method",
                                "bs_period_end",
                                "equity_evidence",
                                "equity_warning",
                                "cet1_ratio_basis",
                                "cet1_ratios_by_basis",
                                "cet1_mda_evidence",
                                "cet1_ratio_estimated",
                                "cet1_estimate_evidence",
                            )
                        },
                        "warn_count": len(warn_msgs),
                        "warn_messages": warn_msgs,
                    }
                )

            metric_cols = (
                "p_to_tbv",
                "p_to_bv",
                "rotbv_pct",
                "pe_ltm",
                "implied_coe_pct",
                "total_shareholder_yield_pct",
                "cet1_ratio_pct",
                "cet1_mda_headroom_bps",
                "cost_to_income_pct",
                "operating_jaws_pp",
                "cost_of_risk_bps",
                "npl_ratio_pct",
            )

            def _statistics(group: list[dict[str, Any]], suffix: str = "") -> dict:
                medians: dict[str, float | None] = {}
                counts: dict[str, int] = {}
                for col in metric_cols:
                    values = [float(r[col]) for r in group if isinstance(r.get(col), (int, float))]
                    medians[col] = round(float(median(values)), 2) if values else None
                    counts[col] = len(values)
                return {"medians" + suffix: medians, "counts" + suffix: counts}

            return {
                "banks": rows,
                "count": len(rows),
                "incomplete_followed": list(report["incomplete_followed"]),
                "incomplete_peers": list(report["incomplete_peers"]),
                "incomplete_keys": list(report["incomplete_keys"]),
                **_statistics(rows),
                **_statistics([r for r in rows if r["followed"]], "_followed"),
            }

        async def api_bank_comps(request):
            subject, _, err = await _resolve_web_subject(request)
            if err is not None or subject is None:
                return err or JSONResponse(
                    {"error": "unauthorized"}, status_code=401, headers=API_SECURITY_HEADERS
                )
            from filings_library.targets_client import HubUnavailableError

            try:
                payload = await _build_bank_comps_payload(subject)
            except HubUnavailableError as exc:
                return JSONResponse(
                    {"error": "hub_unavailable", "detail": str(exc)},
                    status_code=503,
                    headers=API_SECURITY_HEADERS,
                )
            return JSONResponse(payload, status_code=200, headers=API_SECURITY_HEADERS)

        async def api_bank_comps_export_xlsx(request):
            subject, _, err = await _resolve_web_subject(request)
            if err is not None or subject is None:
                return err or JSONResponse(
                    {"error": "unauthorized"}, status_code=401, headers=API_SECURITY_HEADERS
                )
            from filings_library.targets_client import HubUnavailableError
            from filings_library.xlsx_export import build_bank_comps_xlsx

            try:
                payload = await _build_bank_comps_payload(subject)
            except HubUnavailableError as exc:
                return JSONResponse(
                    {"error": "hub_unavailable", "detail": str(exc)},
                    status_code=503,
                    headers=API_SECURITY_HEADERS,
                )
            scope = "all"
            if request.query_params.get("scope", "").strip().lower() == "followed":
                scope = "followed"
                payload["scope"] = "followed"
                payload["banks"] = [b for b in payload["banks"] if b["followed"]]
                payload["count"] = len(payload["banks"])
                payload["medians"] = payload["medians_followed"]
                payload["counts"] = payload["counts_followed"]
            incomplete_banks = (
                payload.get("incomplete_followed")
                if scope == "followed"
                else payload.get("incomplete_keys")
            )
            xlsx_bytes = await asyncio.to_thread(
                build_bank_comps_xlsx, payload, incomplete_banks=incomplete_banks
            )
            return Response(
                content=xlsx_bytes,
                status_code=200,
                media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={
                    **API_SECURITY_HEADERS,
                    "Content-Disposition": 'attachment; filename="bank-peer-comps.xlsx"',
                },
            )

        async def api_company_capital_returns(request):
            subject, _, err = await _resolve_web_subject(request)
            if err is not None or subject is None:
                return err or JSONResponse(
                    {"error": "unauthorized"}, status_code=401, headers=API_SECURITY_HEADERS
                )
            source_key = str(request.path_params["source_key"]).strip()
            from filings_library.targets_client import HubUnavailableError

            from .store.market import read_upcoming_dividend

            try:
                allowed = await filings_svc._readable_keys(subject)
                if source_key not in allowed:
                    return JSONResponse(
                        {"error": "not_found", "detail": "Company not accessible"},
                        status_code=404,
                        headers=API_SECURITY_HEADERS,
                    )
                payload = await filings_svc.get_company_capital_returns(subject, source_key)
            except HubUnavailableError as exc:
                return JSONResponse(
                    {"error": "hub_unavailable", "detail": str(exc)},
                    status_code=503,
                    headers=API_SECURITY_HEADERS,
                )
            mkt_up = await asyncio.to_thread(read_upcoming_dividend, settings.market_db, source_key)
            payload["upcoming_market_dividend"] = mkt_up
            return JSONResponse(payload, status_code=200, headers=API_SECURITY_HEADERS)

        async def api_news_article(request):
            subject, _, err = await _resolve_web_subject(request)
            if err is not None or subject is None:
                return err or JSONResponse(
                    {"error": "unauthorized"}, status_code=401, headers=API_SECURITY_HEADERS
                )
            if settings.news_archive_path is None:
                return JSONResponse(
                    {"error": "unavailable", "detail": "News archive is not configured"},
                    status_code=503,
                    headers=API_SECURITY_HEADERS,
                )
            article_id = (request.query_params.get("id") or "").strip()
            if not article_id or len(article_id) > 512:
                return JSONResponse(
                    {"error": "invalid_argument", "detail": "Article id is required"},
                    status_code=400,
                    headers=API_SECURITY_HEADERS,
                )
            from .store.news_archive import get_archived_article

            article = await asyncio.to_thread(
                get_archived_article, settings.news_archive_path, article_id
            )
            if article is None:
                return JSONResponse(
                    {"error": "not_found", "detail": "Article not found"},
                    status_code=404,
                    headers=API_SECURITY_HEADERS,
                )
            return JSONResponse(article, status_code=200, headers=API_SECURITY_HEADERS)

        async def api_unified_companies(request):
            subject, include_holdings, err = await _resolve_web_subject(request)
            if err is not None or subject is None:
                return err or JSONResponse(
                    {"error": "unauthorized"}, status_code=401, headers=API_SECURITY_HEADERS
                )
            from filings_library.targets_client import HubUnavailableError

            try:
                status_payload = await filings_svc.status(subject)
                peer_status = await filings_svc.status(subject, peers=True)
            except HubUnavailableError as exc:
                return JSONResponse(
                    {"error": "hub_unavailable", "detail": str(exc)},
                    status_code=503,
                    headers=API_SECURITY_HEADERS,
                )

            def _enrich() -> dict:
                follows = PersonalStore(settings.db, subject).follows()
                if not include_holdings:
                    follows = [r for r in follows if not r["origin"].startswith("holdings:")]
                flags_by_key: dict[str, dict] = {}
                for row in follows:
                    sk = str(row.get("source_key") or "").strip()
                    if not sk:
                        continue
                    entry = flags_by_key.setdefault(
                        sk,
                        {
                            "is_holding": False,
                            "is_watchlist": False,
                            "ticker": str(row.get("ticker") or ""),
                            "exchange": str(row.get("exchange") or ""),
                            "name": str(row.get("company_name") or row.get("ticker") or sk),
                        },
                    )
                    if row["origin"].startswith("holdings:"):
                        entry["is_holding"] = True
                    else:
                        entry["is_watchlist"] = True
                    if row.get("company_name") and entry["name"] in {entry["ticker"], sk}:
                        entry["name"] = str(row["company_name"])

                sources_by_key = {s.key: s for s in LibraryReader(settings.db).sources()}
                svc = open_service(settings, subject, include_holdings=include_holdings)
                upcoming_events = svc.upcoming(days=90, include_holdings=include_holdings)["events"]
                next_event_by_key: dict[str, dict] = {}
                for ev in upcoming_events:
                    ik = str(ev.get("issuer_key") or "")
                    if ik and ik not in next_event_by_key:
                        ev_summary = format_event_summary(
                            str(ev.get("period") or ""),
                            str(ev.get("type") or ""),
                            omit_iso_date=True,
                        ) or str(ev.get("title") or "")
                        next_event_by_key[ik] = {
                            "date": ev.get("date"),
                            "summary": ev_summary,
                            "status": ev.get("status"),
                            "when": ev.get("when"),
                            "type": ev.get("type"),
                        }

                companies_by_key: dict[str, dict] = {}
                for comp in status_payload.get("companies", []):
                    sk = str(comp.get("source_key") or "")
                    if not sk:
                        continue
                    flags = flags_by_key.get(sk) or {}
                    enriched = dict(comp)
                    enriched["is_holding"] = bool(flags.get("is_holding", False))
                    enriched["is_watchlist"] = bool(flags.get("is_watchlist", False))
                    enriched["next_event"] = next_event_by_key.get(sk)
                    companies_by_key[sk] = enriched

                for sk, flags in flags_by_key.items():
                    if sk in companies_by_key:
                        continue
                    src = sources_by_key.get(sk)
                    companies_by_key[sk] = {
                        "source_key": sk,
                        "ticker": src.ticker if src is not None else flags["ticker"],
                        "exchange": (src.exchange or "") if src is not None else flags["exchange"],
                        "name": src.name if src is not None else flags["name"],
                        "document_count": 0,
                        "counts_by_form_family": {},
                        "has_company_facts": False,
                        "has_as_reported": False,
                        "financials_source": None,
                        "period_scheme": "calendar-q",
                        "adapters": [],
                        "latest_filing_date": None,
                        "is_holding": bool(flags["is_holding"]),
                        "is_watchlist": bool(flags["is_watchlist"]),
                        "next_event": next_event_by_key.get(sk),
                    }

                peer_reports = [
                    comp
                    for comp in peer_status.get("companies", [])
                    if comp["source_key"] not in companies_by_key
                ]
                for comp in peer_reports:
                    companies_by_key[comp["source_key"]] = {**comp, "is_peer": True}

                from datetime import timedelta

                from .engine.market import build_market_summary
                from .store.market import (
                    read_all_actions_for_summary,
                    read_all_bars_checked_for_summary,
                    read_all_instruments,
                )

                since_iso = (datetime.now(timezone.utc).date() - timedelta(days=400)).isoformat()
                mkt_instruments = read_all_instruments(settings.market_db)
                mkt_bars = read_all_bars_checked_for_summary(
                    settings.market_db, since_date=since_iso
                )
                mkt_actions = read_all_actions_for_summary(settings.market_db, since_date=since_iso)

                merged = sorted(
                    companies_by_key.values(),
                    key=lambda c: str(c.get("name") or c.get("source_key") or "").lower(),
                )
                for c in merged:
                    sk = str(c.get("source_key") or "")
                    inst = mkt_instruments.get(sk)
                    bar_res = mkt_bars.get(sk)
                    bars = bar_res.bars if bar_res is not None else []
                    acts = mkt_actions.get(sk, [])
                    summary = build_market_summary(
                        inst,
                        bars,
                        acts,
                        basis_mismatch=bar_res is not None and bar_res.basis_mismatch,
                    )
                    if summary is not None:
                        c["market"] = summary
                return {
                    **status_payload,
                    "companies": [c for c in merged if not c.get("is_peer")],
                    "peers": [c for c in merged if c.get("is_peer")],
                    "company_count": len(companies_by_key) - len(peer_reports),
                    "covered_companies": sum(
                        1
                        for c in merged
                        if not c.get("is_peer") and int(c.get("document_count") or 0) > 0
                    ),
                }

            enriched_payload = await asyncio.to_thread(_enrich)
            return JSONResponse(enriched_payload, status_code=200, headers=API_SECURITY_HEADERS)

        async def _web_admission_check(request):
            _, _, err = await _resolve_web_subject(request)
            return err

        shell_config = WebShellConfig(
            brand_label="Earnings Watch",
            brand_subtitle="Connections",
            brand_href="/",
            spa_base="/filings",
            page_title="Companies · Earnings Watch",
            nav_links=(
                ("/filings", "Companies", True),
                ("/?view=upcoming", "Calendar", False),
                *((("/?view=digests", "Digests & alerts", False),) if settings.digests_tab else ()),
            ),
            utility_links=(("/?view=companies", "Manage"),),
        )
        routes += [
            Route("/api/companies", api_unified_companies, methods=["GET"]),
            Route("/api/banks/comps", api_bank_comps, methods=["GET"]),
            Route(
                "/api/banks/comps/export/xlsx",
                api_bank_comps_export_xlsx,
                methods=["GET"],
            ),
            Route("/api/companies/{source_key}/calendar", api_company_calendar, methods=["GET"]),
            Route("/api/companies/{source_key}/news", api_company_news, methods=["GET"]),
            Route("/api/companies/{source_key}/market", api_company_market, methods=["GET"]),
            Route(
                "/api/companies/{source_key}/capital-returns",
                api_company_capital_returns,
                methods=["GET"],
            ),
            Route("/api/news-article", api_news_article, methods=["GET"]),
            *build_web_routes(
                filings_svc,
                browser_auth=auth,
                public_base_url=settings.public_url or None,
                allow_inline_html=False,
                include_root_route=False,
                include_connections_routes=False,
                spa_prefix_route="/filings",
                admission_check=_web_admission_check,
                shell_config=shell_config,
            ),
        ]
    routes += [Route("/connections/{action}", change, methods=["POST"]), Mount("/", app=native)]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.earnings_auth = auth
    app.state.earnings_native = native
    app.state.asset_transport = shared_asset_transport
    wrapped = auth.middleware(app) if auth else app

    # Deduplicate headers appended by BrowserAuth.middleware so app-owned Referrer-Policy,
    # CSP, and immutable static-asset Cache-Control take precedence cleanly.
    async def normalize_headers(scope, receive, send):
        if scope["type"] != "http":
            return await wrapped(scope, receive, send)
        path = scope.get("path", "")
        is_asset = path.startswith("/connections/assets/")

        async def send_clean(message):
            if message["type"] == "http.response.start" and (
                path == "/" or path.startswith("/connections/")
            ):
                seen: set[bytes] = set()
                cleaned: list[tuple[bytes, bytes]] = []
                for key, val in message.get("headers", []):
                    lower = key.lower()
                    if lower == b"set-cookie":
                        cleaned.append((key, val))
                        continue
                    if is_asset and lower == b"content-security-policy":
                        continue
                    if lower in seen:
                        continue
                    seen.add(lower)
                    cleaned.append((key, val))
                message = {**message, "headers": cleaned}
            await send(message)

        return await wrapped(scope, receive, send_clean)

    # All surfaces, including the bearer calendar URL and internal targets API, share one Host boundary.
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    outer = TrustedHostMiddleware(normalize_headers, allowed_hosts=settings.allowed_hosts)
    setattr(outer, "earnings_app", app)
    return outer
