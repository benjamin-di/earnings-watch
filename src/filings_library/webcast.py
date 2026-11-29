"""Allowlisted webcast audio resolvers for corporate IR players (Media-Server, Q4 Inc).

Pure-HTTP resolvers that extract direct audio/HLS stream URLs from known
corporate webcast platforms without requiring a headless browser. Never solves
or bypasses CAPTCHAs or proof-of-work challenges (e.g. Altcha).
"""

from __future__ import annotations

import os
import random
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from filings_library.url_safety import HostResolver, validate_public_https_url

_MEDIA_SERVER_PATH_RE = re.compile(r"^/mmc/p/([A-Za-z0-9_-]+)(?:/lan/([A-Za-z0-9_-]+))?/?$")
_MEDIA_SERVER_VERSION_RE = re.compile(r"MMC\.player\.Env\.VERSIONTIME\s*=\s*'(\d+)'")
_Q4_ATTENDEE_PATH_RE = re.compile(r"^/attendee/(\d+)(?:/.*)?$")

_MEDIA_SERVER_ALLOWED_HOSTS = frozenset({"edge.media-server.com"})
_Q4_ALLOWED_HOSTS = frozenset({"events.q4inc.com", "attendees.events.q4inc.com"})

_DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; FilingsLibrary/1.0)"
_DEFAULT_GUESTBOOK_EMAIL = "research@example.net"


class WebcastResolveError(RuntimeError):
    """Base error for webcast audio resolution failures."""


class WebcastUnsupportedError(WebcastResolveError):
    """Raised when a URL does not match a supported webcast vendor pattern."""


class WebcastCaptchaRequiredError(WebcastResolveError):
    """Raised when a webcast guestbook requires a CAPTCHA or proof-of-work challenge."""


class WebcastAccessDeniedError(WebcastResolveError):
    """Raised when a webcast player denies access (e.g. Media-Server code 1011)."""


class WebcastNotReadyError(WebcastResolveError):
    """Raised when a webcast has no playable on-demand recording yet."""


@dataclass(frozen=True)
class ResolvedWebcastAudio:
    """Resolved media stream ready for `ffmpeg` normalization and ASR."""

    vendor: str
    media_url: str
    title: str | None = None
    is_hls: bool = False
    duration_seconds: float | None = None
    chapters: tuple[dict[str, Any], ...] = ()


def is_media_server_url(url: str) -> bool:
    """Return True for `https://edge.media-server.com/mmc/p/<hash>` webcast URLs."""
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme.lower() != "https":
        return False
    if host != "edge.media-server.com":
        return False
    return _MEDIA_SERVER_PATH_RE.match(parsed.path or "") is not None


def is_q4_attendee_url(url: str) -> bool:
    """Return True for `https://events.q4inc.com/attendee/<meetingId>` webcast URLs."""
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme.lower() != "https":
        return False
    if host != "events.q4inc.com":
        return False
    return _Q4_ATTENDEE_PATH_RE.match(parsed.path or "") is not None


def is_resolvable_webcast_url(url: str) -> bool:
    """Return True if a webcast URL is supported by an allowlisted resolver."""
    return is_media_server_url(url) or is_q4_attendee_url(url)


def _guestbook_contact(email: str | None = None) -> dict[str, str]:
    addr = (
        (email or "").strip()
        or os.environ.get("FILINGS_WEBCAST_EMAIL", "").strip()
        or _DEFAULT_GUESTBOOK_EMAIL
    )
    return {
        "firstname": "Research",
        "lastname": "Desk",
        "email": addr,
        "institution": "Independent",
        "company": "Independent",
        "country": "United States",
        "occupation": "Individual Investor",
        "title": "Analyst",
    }


def _pick_field_option(field: dict[str, Any]) -> str | None:
    """Pick an allowed option value from Media-Server `multiValues` or `value_parameters`."""
    for key in ("multiValues", "value_parameters"):
        opts = field.get(key)
        if not isinstance(opts, list) or not opts:
            continue
        parsed_opts: list[tuple[str, str]] = []
        for opt in opts:
            if isinstance(opt, dict):
                raw_val = opt.get("value")
                if raw_val is None or str(raw_val).strip() == "":
                    continue
                val_str = str(raw_val).strip()
                raw_label = opt.get("label") or opt.get("labels") or ""
                if isinstance(raw_label, list):
                    label_str = " ".join(str(x) for x in raw_label).lower()
                else:
                    label_str = str(raw_label).lower()
                parsed_opts.append((val_str, label_str))
            elif opt is not None and str(opt).strip():
                val_str = str(opt).strip()
                parsed_opts.append((val_str, val_str.lower()))
        if not parsed_opts:
            continue
        for pref in ("individual investor", "other"):
            for val_str, label_str in parsed_opts:
                if pref in label_str:
                    return val_str
        return parsed_opts[0][0]
    return None


async def _resolve_media_server(
    url: str,
    *,
    client: httpx.AsyncClient,
    resolver: HostResolver | None = None,
    guestbook_email: str | None = None,
) -> ResolvedWebcastAudio:
    validated = validate_public_https_url(
        url, allowed_hosts=_MEDIA_SERVER_ALLOWED_HOSTS, resolver=resolver
    )
    parsed = urlparse(validated)
    match = _MEDIA_SERVER_PATH_RE.match(parsed.path or "")
    if not match:
        raise WebcastUnsupportedError(f"Unsupported media-server path: {parsed.path}")
    player_hash = match.group(1)
    path_lang = (match.group(2) or "").strip()
    base = f"https://{parsed.hostname}"
    headers = {
        "User-Agent": _DEFAULT_USER_AGENT,
        "Origin": base,
        "Referer": validated,
    }

    page_resp = await client.get(validated, headers=headers)
    page_resp.raise_for_status()
    ver_match = _MEDIA_SERVER_VERSION_RE.search(page_resp.text)
    version = ver_match.group(1) if ver_match else "1793892791"

    rnd1 = str(random.randint(10_000_000, 99_999_999))
    init_url = (
        f"{base}/version/{version}/mmc/d/linkrnd/{rnd1}"
        f"/p/{player_hash}/load_content/true/html5/true/?nogzip=true"
    )
    init_resp = await client.post(
        init_url,
        files={"omit_control_elements": (None, "true"), "token": (None, "")},
        headers=headers,
    )
    init_resp.raise_for_status()
    data = init_resp.json()

    init_errors = data.get("errors")
    if init_errors:
        is_access_denied = isinstance(init_errors, list) and any(
            isinstance(err, dict)
            and (
                err.get("code") == 1011
                or str(err.get("msgid") or "") == "player.error.access_denied"
            )
            for err in init_errors
        )
        if is_access_denied:
            raise WebcastAccessDeniedError(
                f"Media-Server webcast {player_hash} access denied: {init_errors}"
            )
        raise WebcastResolveError(f"Media-Server init rejected: {init_errors}")

    if data.get("captcha_challenge_url"):
        raise WebcastCaptchaRequiredError(
            f"Media-Server webcast {player_hash} requires CAPTCHA/Altcha challenge"
        )

    if data.get("authentication_required"):
        if not data.get("player_view_id") and not data.get("design"):
            raise WebcastAccessDeniedError(
                f"Media-Server webcast {player_hash} requires authentication without guestbook"
            )
        defaults = _guestbook_contact(guestbook_email)
        containers = (data.get("design") or {}).get("content_containers") or []
        fields = [
            f
            for c in containers
            if isinstance(c, dict)
            for f in (c.get("fields") or [])
            if isinstance(f, dict)
        ]
        now_ms = str(int(time.time() * 1000))
        multipart_fields: dict[str, tuple[None, str]] = {
            "tstmp": (None, now_ms),
            "player_view_id": (None, str(data.get("player_view_id") or "")),
            "menu": (None, "data"),
            "show_request": (None, "true"),
            "omit_control_elements": (None, "true"),
            "request_key": (None, str(int(time.time()) & 65535)),
        }
        for field in fields:
            data_name = str(field.get("data_name") or "").strip()
            ftype = str(field.get("type") or "").strip().lower()
            if not data_name or ftype in {"submit", "privacy-out", "richtext-out", "welcome"}:
                continue
            if ftype == "altcha" or "captcha" in ftype:
                raise WebcastCaptchaRequiredError(
                    f"Media-Server guestbook {player_hash} includes CAPTCHA field {ftype}"
                )
            if field.get("mandatory") or data_name in defaults:
                picked = _pick_field_option(field)
                if picked is not None:
                    val = picked
                elif data_name in defaults:
                    val = defaults[data_name]
                else:
                    val = "Other"
                multipart_fields[f"user_data[{data_name}]"] = (None, val)

        rnd2 = str(random.randint(10_000_000, 99_999_999))
        lang = str(data.get("language") or "").strip()
        lan_seg = f"lan/{lang}/" if lang else ""
        sign_url = (
            f"{base}/version/{version}/mmc/d/linkrnd/{rnd2}"
            f"/p/{player_hash}/load_content/true/html5/true/{lan_seg}?nogzip=true"
        )
        sign_resp = await client.post(sign_url, files=multipart_fields, headers=headers)
        sign_resp.raise_for_status()
        data = sign_resp.json()
        if data.get("errors"):
            raise WebcastResolveError(f"Media-Server guestbook rejected: {data['errors']}")

    playlists = data.get("playlists") or []
    if not playlists or not isinstance(playlists[0], dict):
        raise WebcastNotReadyError(f"Media-Server webcast {player_hash} has no playlist")
    playlist = playlists[0]
    items = playlist.get("items") or []
    if not items or not isinstance(items[0], dict):
        raise WebcastNotReadyError(f"Media-Server webcast {player_hash} has no playable items")

    item_hash = str(items[0].get("hash") or "").strip()
    pl_hash = str(playlist.get("hash") or "").strip()
    lang = str(data.get("language") or path_lang or "en").strip() or "en"
    if not item_hash or not pl_hash:
        raise WebcastNotReadyError(f"Media-Server webcast {player_hash} missing item/playlist hash")

    rnd3 = str(random.randint(10_000_000, 99_999_999))
    now_ms = str(int(time.time() * 1000))
    item_url = (
        f"{base}/version/{version}/mmc/d/linkrnd/{rnd3}"
        f"/bw/2000/i/{item_hash}/pl/{pl_hash}/lan/{lang}/html5/true/?_dc={now_ms}"
    )
    item_resp = await client.post(
        item_url,
        files={
            "tstmp": (None, now_ms),
            "player_view_id": (None, str(data.get("player_view_id") or "")),
        },
        headers=headers,
    )
    item_resp.raise_for_status()
    item_data = item_resp.json()
    item = item_data.get("item") or {}
    mode = str(item.get("mode") or "").strip().lower()
    if mode and mode not in {"ondemand", "archive", "replay"}:
        raise WebcastNotReadyError(
            f"Media-Server webcast {player_hash} is not on-demand (mode={mode})"
        )
    clip = item.get("clip") or {}
    raw_media_url = str(clip.get("master_path") or clip.get("meta_path") or "").strip()
    if not raw_media_url:
        raise WebcastNotReadyError(f"Media-Server webcast {player_hash} has no clip URL")
    if raw_media_url.startswith("//"):
        raw_media_url = f"https:{raw_media_url}"
    safe_media_url = validate_public_https_url(raw_media_url, resolver=resolver)
    title = str(item.get("title") or data.get("default_title") or "").strip() or None
    is_hls = urlparse(safe_media_url).path.lower().endswith(".m3u8")
    return ResolvedWebcastAudio(
        vendor="media_server",
        media_url=safe_media_url,
        title=title,
        is_hls=is_hls,
    )


async def _resolve_q4_attendee(
    url: str,
    *,
    client: httpx.AsyncClient,
    resolver: HostResolver | None = None,
) -> ResolvedWebcastAudio:
    validated = validate_public_https_url(url, allowed_hosts=_Q4_ALLOWED_HOSTS, resolver=resolver)
    parsed = urlparse(validated)
    match = _Q4_ATTENDEE_PATH_RE.match(parsed.path or "")
    if not match:
        raise WebcastUnsupportedError(f"Unsupported Q4 attendee path: {parsed.path}")
    meeting_id = match.group(1)
    api_url = f"https://attendees.events.q4inc.com/rest/v1/event/{meeting_id}"
    validate_public_https_url(api_url, allowed_hosts=_Q4_ALLOWED_HOSTS, resolver=resolver)

    resp = await client.get(
        api_url,
        headers={
            "User-Agent": _DEFAULT_USER_AGENT,
            "Origin": "https://events.q4inc.com",
            "Referer": validated,
        },
    )
    resp.raise_for_status()
    payload = resp.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise WebcastNotReadyError(f"Q4 event {meeting_id} returned no data")

    status = str(data.get("status") or "").strip().upper()
    if status and status not in {"ENDED", "FINALIZED", "ARCHIVED"}:
        raise WebcastNotReadyError(f"Q4 event {meeting_id} is not ended (status={status})")

    title = str(data.get("title") or "").strip() or None

    # Prefer customRecordings (direct audio/video with optional chapter markers)
    custom = data.get("customRecordings") or []
    if isinstance(custom, list):
        # Prefer AUDIO over VIDEO when multiple exist
        ordered = sorted(
            (r for r in custom if isinstance(r, dict) and r.get("name")),
            key=lambda r: 0 if str(r.get("assetType") or "").upper() == "AUDIO" else 1,
        )
        for rec in ordered:
            raw_media_url = str(rec.get("name") or "").strip()
            if not raw_media_url.startswith("https://"):
                continue
            safe_media_url = validate_public_https_url(raw_media_url, resolver=resolver)
            dur_raw = rec.get("duration")
            duration = float(dur_raw) if isinstance(dur_raw, (int, float)) else None
            chapters_raw = rec.get("chapters")
            chapters = (
                tuple(c for c in chapters_raw if isinstance(c, dict))
                if isinstance(chapters_raw, list)
                else ()
            )
            return ResolvedWebcastAudio(
                vendor="q4inc",
                media_url=safe_media_url,
                title=title,
                is_hls=urlparse(safe_media_url).path.lower().endswith(".m3u8"),
                duration_seconds=duration,
                chapters=chapters,
            )

    # Fallback: broadcastRecordings
    broadcast = data.get("broadcastRecordings") or []
    if isinstance(broadcast, list):
        for rec in broadcast:
            if not isinstance(rec, dict) or rec.get("hide"):
                continue
            raw_media_url = str(rec.get("url") or "").strip()
            if not raw_media_url.startswith("https://"):
                continue
            safe_media_url = validate_public_https_url(raw_media_url, resolver=resolver)
            return ResolvedWebcastAudio(
                vendor="q4inc",
                media_url=safe_media_url,
                title=title,
                is_hls=urlparse(safe_media_url).path.lower().endswith(".m3u8"),
            )

    raise WebcastNotReadyError(f"Q4 event {meeting_id} has no downloadable recording")


async def resolve_webcast_audio(
    url: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: HostResolver | None = None,
    timeout: float = 30.0,
    guestbook_email: str | None = None,
) -> ResolvedWebcastAudio:
    """Resolve an allowlisted corporate webcast page URL to a direct audio/HLS stream URL."""
    async with httpx.AsyncClient(
        transport=transport,
        timeout=timeout,
        follow_redirects=False,
    ) as client:
        if is_media_server_url(url):
            return await _resolve_media_server(
                url,
                client=client,
                resolver=resolver,
                guestbook_email=guestbook_email,
            )
        if is_q4_attendee_url(url):
            return await _resolve_q4_attendee(
                url,
                client=client,
                resolver=resolver,
            )
    raise WebcastUnsupportedError(f"No webcast resolver registered for URL: {url}")
