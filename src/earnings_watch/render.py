"""Pure stdlib HTML and plain-text email renderer for standalone notifications."""

from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .labels import (
    format_document_role,
    format_event_summary,
    format_status_label,
)
from .model.events import canonicalize_tz


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    text: str
    html: str


_FONT = "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;"

_EMAIL_STYLE = """
@media(max-width:480px){.content{padding:18px 14px!important}.card{padding:12px 14px!important}}
@media(prefers-color-scheme:dark){
  body,.surface{background:#181a1d!important;color:#e8eaed!important}
  .card{background:#22252a!important;border-color:#343942!important}
  .pill{background:#2a2e35!important;color:#d6dce4!important;border-color:#3d434d!important}
  .pill-holding{background:#1a2b44!important;color:#8ab8ff!important;border-color:#2c4a75!important}
  .pill-confirmed,.pill-added{background:#163020!important;color:#6ee79c!important;border-color:#26593a!important}
  .pill-redated{background:#302612!important;color:#f5c451!important;border-color:#5c471b!important}
  .pill-removed{background:#381c1e!important;color:#f28b82!important;border-color:#692c30!important}
  .muted{color:#9aa1ac!important}
  .secondary{color:#cfd5de!important}
  .rule{border-color:#343942!important}
  .header-rule{border-color:#e8eaed!important}
  a{color:#7ab4ff!important}
}
""".strip()

_PILL_STYLES: dict[str, tuple[str, str]] = {
    "holding": (
        "pill pill-holding",
        "background:#e8f1fc;color:#1a56db;border:1px solid #bfdbfe;",
    ),
    "confirmed": (
        "pill pill-confirmed",
        "background:#e6f5ea;color:#0a6b1f;border:1px solid #b5dfc0;",
    ),
    "added": (
        "pill pill-added",
        "background:#e6f5ea;color:#0a6b1f;border:1px solid #b5dfc0;",
    ),
    "redated": (
        "pill pill-redated",
        "background:#fdf3d9;color:#8a5a00;border:1px solid #f0d48a;",
    ),
    "removed": (
        "pill pill-removed",
        "background:#fde8e8;color:#b3261e;border:1px solid #f5c2c0;",
    ),
    "neutral": (
        "pill",
        "background:#f1f3f6;color:#363c44;border:1px solid #d8dee4;",
    ),
}


def _safe_url(value: Any) -> str:
    if not isinstance(value, str) or not value:
        return ""
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return ""
    try:
        parsed = urlsplit(value)
    except ValueError:
        return ""
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ""
    return value


def _clean_subject(value: str) -> str:
    return " ".join(value.replace("\r", " ").replace("\n", " ").split())


def _tz_display(timezone_name: str, ref_day: str = "") -> str:
    canon = canonicalize_tz(timezone_name) or timezone_name
    try:
        tz = ZoneInfo(canon)
        ref = (
            datetime.fromisoformat(ref_day) if ref_day and len(ref_day) == 10 else datetime.now(tz)
        )
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=tz)
        abbr = ref.astimezone(tz).tzname()
        return abbr or canon
    except (ValueError, ZoneInfoNotFoundError):
        return timezone_name


def _format_header_date(day: str, timezone_name: str, *, is_weekly: bool = False) -> str:
    tz_label = _tz_display(timezone_name, day if not is_weekly else "")
    if not day:
        return tz_label
    if is_weekly:
        return f"{day} · {tz_label}"
    try:
        pretty = datetime.fromisoformat(day).strftime("%a, %d %b %Y")
        return f"{pretty} · {tz_label}"
    except ValueError:
        return f"{day} · {tz_label}"


def _format_event_time(event: dict[str, Any], timezone_name: str) -> str:
    date_str = str(event.get("date") or "")
    if not date_str:
        return ""
    canon_target = canonicalize_tz(timezone_name) or timezone_name
    try:
        tz = ZoneInfo(canon_target)
    except (ValueError, ZoneInfoNotFoundError):
        tz = ZoneInfo("UTC")
    if event.get("release_time") and event.get("release_tz") and not event.get("timing_issue"):
        try:
            tz_name = canonicalize_tz(str(event["release_tz"])) or str(event["release_tz"])
            dt = (
                datetime.fromisoformat(f"{date_str}T{event['release_time']}")
                .replace(tzinfo=ZoneInfo(tz_name))
                .astimezone(tz)
            )
            return dt.strftime("%a %d %b %Y, %H:%M %Z")
        except (ValueError, ZoneInfoNotFoundError):
            pass
    try:
        label = datetime.fromisoformat(date_str).strftime("%a %d %b %Y")
    except ValueError:
        label = date_str
    hint = {
        "BMO": "before market open",
        "AMC": "after market close",
        "DURING": "during market hours",
    }.get(str(event.get("time_hint") or ""))
    return f"{label}, {hint}" if hint else label


def _issuer_label(item: dict[str, Any]) -> str:
    ticker = str(item.get("ticker") or "").strip()
    company = str(
        item.get("issuer_name") or item.get("company_name") or item.get("name") or ""
    ).strip()
    if ticker and company and company.lower() != ticker.lower():
        return f"{ticker} · {company}"
    return ticker or company


def _event_title(event: dict[str, Any]) -> str:
    issuer = _issuer_label(event)
    summary = format_event_summary(
        str(event.get("period") or ""),
        str(event.get("type") or "earnings"),
        omit_iso_date=True,
    )
    if issuer and summary:
        return f"{issuer} — {summary}"
    return issuer or summary


def _event_short_title(event: dict[str, Any]) -> str:
    ticker = str(event.get("ticker") or "").strip()
    summary = format_event_summary(
        str(event.get("period") or ""),
        str(event.get("type") or "earnings"),
        omit_iso_date=True,
    )
    if ticker and summary:
        return f"{ticker} {summary}"
    return ticker or summary


def _is_holding(item: dict[str, Any]) -> bool:
    why = item.get("why_followed")
    return isinstance(why, list) and "holding" in why


def _pill_html(label: str, variant: str = "neutral") -> str:
    cls, style = _PILL_STYLES.get(variant, _PILL_STYLES["neutral"])
    return (
        f'<span class="{cls}" style="display:inline-block;padding:2px 7px;'
        f"margin:0 6px 2px 0;font-size:11px;font-weight:700;letter-spacing:0.03em;"
        f'text-transform:uppercase;border-radius:4px;vertical-align:middle;{style}">'
        f"{html.escape(label)}</span>"
    )


def _html_link(url: str, label: str, *, arrow: bool = False) -> str:
    safe = _safe_url(url)
    escaped_label = html.escape(label)
    if not safe:
        return escaped_label
    suffix = " &#8599;" if arrow else ""
    return (
        f'<a href="{html.escape(safe, quote=True)}" rel="noreferrer" '
        f'style="color:#1a73e8;text-decoration:none;font-weight:500;">'
        f"{escaped_label}{suffix}</a>"
    )


def _section_heading(title: str) -> str:
    return (
        '<h2 class="rule muted" style="margin:22px 0 10px 0;font-size:12px;font-weight:700;'
        "letter-spacing:0.07em;text-transform:uppercase;color:#62676f;"
        f'border-bottom:1px solid #dce1e5;padding-bottom:5px;">{html.escape(title)}</h2>'
    )


def _footer_html(payload: dict[str, Any]) -> str:
    links: list[str] = []
    app_url = _safe_url(payload.get("app_url"))
    manage_url = _safe_url(payload.get("manage_url"))
    if app_url:
        links.append(_html_link(app_url, "Open Earnings Watch", arrow=True))
    if manage_url and manage_url != app_url:
        links.append(_html_link(manage_url, "Manage brief preferences", arrow=True))
    if not links:
        return ""
    return (
        '<div class="rule muted" style="margin-top:24px;padding-top:12px;'
        'border-top:1px solid #dce1e5;font-size:12px;color:#62676f;">'
        + " &middot; ".join(links)
        + "</div>"
    )


def _footer_text(payload: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    app_url = _safe_url(payload.get("app_url"))
    manage_url = _safe_url(payload.get("manage_url"))
    if app_url:
        lines.append(f"Earnings Watch: {app_url}")
    if manage_url and manage_url != app_url:
        lines.append(f"Preferences: {manage_url}")
    return lines


def _wrap_html(
    *,
    title: str,
    kicker: str,
    summary_line: str,
    preheader: str,
    body_html: str,
    footer_html: str = "",
) -> str:
    preheader_html = (
        '<div style="display:none;max-height:0;overflow:hidden;mso-hide:all;">'
        f"{html.escape(preheader)}</div>"
        if preheader
        else ""
    )
    summary_html = (
        f'<div class="muted" style="font-size:13px;color:#62676f;margin-top:4px;">'
        f"{html.escape(summary_line)}</div>"
        if summary_line
        else ""
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        '<meta name="supported-color-schemes" content="light dark">'
        f"<style>{_EMAIL_STYLE}</style>"
        f"<title>{html.escape(title)}</title></head>"
        f'<body class="surface" style="margin:0;background:#ffffff;{_FONT}'
        'font-size:14.5px;line-height:1.55;color:#1b1f24;">'
        f"{preheader_html}"
        '<!--[if mso]><table role="presentation" width="680" align="center" '
        'cellpadding="0" cellspacing="0" border="0"><tr><td><![endif]-->'
        '<table role="presentation" width="100%" align="center" cellpadding="0" '
        'cellspacing="0" border="0" '
        'style="width:100%;max-width:680px;border-collapse:collapse;margin:0 auto;">'
        f'<tr><td class="surface content" style="padding:26px 22px;{_FONT}'
        'font-size:14.5px;line-height:1.55;color:#1b1f24;">'
        '<div class="header-rule" style="border-bottom:2px solid #1b1f24;'
        'padding-bottom:12px;margin-bottom:16px;">'
        '<div class="muted" style="font-size:11px;font-weight:700;'
        'letter-spacing:0.08em;text-transform:uppercase;color:#62676f;">'
        f"{html.escape(kicker)}</div>"
        f"{summary_html}"
        "</div>"
        f"{body_html}"
        f"{footer_html}"
        "</td></tr></table><!--[if mso]></td></tr></table><![endif]--></body></html>"
    )


def _render_documents_html(documents: list[dict[str, Any]]) -> str:
    if not documents:
        return ""
    cards: list[str] = []
    for doc in documents:
        label = str(doc.get("title") or doc.get("role") or "Document")
        role_label = format_document_role(str(doc.get("role") or ""))
        issuer = _issuer_label(doc)
        holding_pill = _pill_html("Holding", "holding") if _is_holding(doc) else ""
        role_pill = (
            _pill_html(role_label, "neutral")
            if role_label and role_label.lower() != label.lower()
            else ""
        )
        link = _html_link(str(doc.get("url") or ""), label, arrow=True)
        meta_row = ""
        if holding_pill or issuer or role_pill:
            issuer_html = (
                f'<strong style="font-size:13.5px;">{html.escape(issuer)}</strong> '
                if issuer
                else ""
            )
            meta_row = (
                f'<div style="margin-bottom:4px;">{holding_pill}{issuer_html}{role_pill}</div>'
            )
        cards.append(
            '<div class="card" style="background:#fbfbfc;border:1px solid #e2e6ea;'
            'border-radius:8px;padding:12px 14px;margin-bottom:10px;">'
            f"{meta_row}"
            f'<div style="font-size:14.5px;line-height:1.45;">{link}</div>'
            "</div>"
        )
    return "".join(cards)


def _render_documents_text(documents: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for doc in documents:
        label = str(doc.get("title") or doc.get("role") or "Document")
        role_label = format_document_role(str(doc.get("role") or ""))
        issuer = _issuer_label(doc)
        prefix = f"[{issuer}] " if issuer else ""
        suffix = f" ({role_label})" if role_label and role_label.lower() != label.lower() else ""
        url = _safe_url(doc.get("url"))
        lines.append(
            f"  - {prefix}{label}{suffix}: {url}" if url else f"  - {prefix}{label}{suffix}"
        )
    return lines


def _render_results(payload: dict[str, Any], timezone_name: str) -> RenderedEmail:
    event = payload.get("event") or {}
    documents = payload.get("documents") or []
    short_title = _event_short_title(event)
    full_title = _event_title(event)
    subject = _clean_subject(f"Results out: {short_title}")
    when = _format_event_time(event, timezone_name)
    source_url = _safe_url(event.get("source_url"))
    tz_label = _tz_display(timezone_name)

    text_lines = [subject, ""]
    if full_title != short_title:
        text_lines.append(full_title)
    if when:
        text_lines.append(f"Scheduled: {when}")
    if source_url:
        text_lines.append(f"Source: {source_url}")
    if documents:
        text_lines.append("")
        text_lines.append("Verified documents:")
        text_lines.extend(_render_documents_text(documents))
    footer_lines = _footer_text(payload)
    if footer_lines:
        text_lines.extend(["", *footer_lines])

    holding_pill = _pill_html("Holding", "holding") if _is_holding(event) else ""
    meta_parts = [p for p in (html.escape(when) if when else "",) if p]
    if source_url:
        meta_parts.append(_html_link(source_url, "Official source", arrow=True))
    body_parts = [
        '<div class="card" style="background:#fbfbfc;border:1px solid #e2e6ea;'
        'border-radius:8px;padding:13px 15px;margin-bottom:12px;">'
        f'<div style="font-weight:700;font-size:15.5px;line-height:1.4;margin-bottom:4px;">'
        f"{holding_pill}{html.escape(full_title)}</div>"
        + (
            f'<div class="muted" style="font-size:13px;color:#62676f;">'
            f"{' &middot; '.join(meta_parts)}</div>"
            if meta_parts
            else ""
        )
        + "</div>"
    ]
    if documents:
        body_parts.append(_section_heading("Verified documents"))
        body_parts.append(_render_documents_html(documents))

    doc_count = len(documents)
    summary_line = (
        f"{doc_count} verified {'document' if doc_count == 1 else 'documents'}"
        if doc_count
        else "Official results released"
    )
    return RenderedEmail(
        subject=subject,
        text="\n".join(text_lines).strip() + "\n",
        html=_wrap_html(
            title=subject,
            kicker=f"Results out · {tz_label}",
            summary_line=summary_line,
            preheader=f"{full_title} — {summary_line}",
            body_html="".join(body_parts),
            footer_html=_footer_html(payload),
        ),
    )


def _render_urgent(payload: dict[str, Any], timezone_name: str) -> RenderedEmail:
    event = payload.get("event") or {}
    previous = payload.get("previous") or {}
    change = str(payload.get("change") or "updated")
    ref_event = event or previous
    short_title = _event_short_title(ref_event)
    full_title = _event_title(ref_event)
    subject = _clean_subject(f"Urgent timing change: {short_title}")
    prev_when = _format_event_time(previous, timezone_name)
    curr_when = (
        "Removed from issuer calendar"
        if change == "removed"
        else _format_event_time(event, timezone_name)
    )
    source_url = _safe_url(event.get("source_url") or previous.get("source_url"))
    tz_label = _tz_display(timezone_name)

    text_lines = [
        subject,
        "",
        f"Event: {full_title}",
        f"Change: {change}",
        f"Previous: {prev_when or 'Unknown'}",
        f"Current: {curr_when or 'Unknown'}",
    ]
    if source_url:
        text_lines.append(f"Source: {source_url}")
    footer_lines = _footer_text(payload)
    if footer_lines:
        text_lines.extend(["", *footer_lines])

    variant = change if change in {"redated", "removed", "added"} else "neutral"
    holding_pill = _pill_html("Holding", "holding") if _is_holding(ref_event) else ""
    body_parts = [
        '<div class="card" style="background:#fbfbfc;border:1px solid #e2e6ea;'
        'border-radius:8px;padding:13px 15px;margin-bottom:12px;">'
        f'<div style="font-weight:700;font-size:15.5px;line-height:1.4;margin-bottom:8px;">'
        f"{_pill_html(change.upper(), variant)}{holding_pill}{html.escape(full_title)}</div>"
        f'<div class="secondary" style="font-size:14px;color:#363c44;margin-bottom:4px;">'
        f"<strong>Previous:</strong> {html.escape(prev_when or 'Unknown')}</div>"
        f'<div class="secondary" style="font-size:14px;color:#363c44;margin-bottom:6px;">'
        f"<strong>Current:</strong> {html.escape(curr_when or 'Unknown')}</div>"
        + (
            f'<div class="muted" style="font-size:12.5px;color:#62676f;">'
            f"{_html_link(source_url, 'Official source', arrow=True)}</div>"
            if source_url
            else ""
        )
        + "</div>"
    ]

    return RenderedEmail(
        subject=subject,
        text="\n".join(text_lines).strip() + "\n",
        html=_wrap_html(
            title=subject,
            kicker=f"Urgent timing change · {tz_label}",
            summary_line=f"{prev_when or 'Unknown'} → {curr_when or 'Unknown'}",
            preheader=f"{change.upper()} {full_title}: {prev_when or 'Unknown'} -> {curr_when or 'Unknown'}",
            body_html="".join(body_parts),
            footer_html=_footer_html(payload),
        ),
    )


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    word = singular if count == 1 else (plural or f"{singular}s")
    return f"{count} {word}"


def _render_brief(kind: str, payload: dict[str, Any], timezone_name: str) -> RenderedEmail:
    is_weekly = kind == "weekly_brief"
    day = str(payload.get("week") or payload.get("day") or "")
    heading = "Weekly earnings brief" if is_weekly else "Daily earnings brief"
    subject = _clean_subject(f"{heading} · {day}" if day else heading)
    events = payload.get("events") or []
    changes = payload.get("changes") or []
    documents = payload.get("documents") or []
    suppressed = int(payload.get("suppressed_updates_count") or 0)
    omitted = int(payload.get("omitted_changes_count") or 0)

    kicker_date = _format_header_date(day, timezone_name, is_weekly=is_weekly)
    kicker = f"{heading} · {kicker_date}" if kicker_date else heading

    lookahead_7d = is_weekly or int(payload.get("lookahead_days") or 0) >= 7
    summary_bits: list[str] = []
    if events:
        window_note = "next 7 days" if lookahead_7d else "next 48h"
        summary_bits.append(f"{_plural(len(events), 'upcoming event')} ({window_note})")
    if documents:
        summary_bits.append(_plural(len(documents), "new release", "new documents"))
    if changes:
        summary_bits.append(_plural(len(changes), "calendar change"))
    summary_line = " · ".join(summary_bits) if summary_bits else "No new items"

    preheader_bits: list[str] = []
    if events:
        first_ev = events[0]
        preheader_bits.append(
            f"{_event_short_title(first_ev)} ({_format_event_time(first_ev, timezone_name)})"
        )
    if documents:
        preheader_bits.append(_plural(len(documents), "new document"))
    if changes:
        preheader_bits.append(_plural(len(changes), "calendar change"))
    preheader = " · ".join(preheader_bits) or summary_line

    text_lines = [subject, summary_line, ""]
    body_parts: list[str] = []

    if events:
        sec_label = (
            "Upcoming events (next 7 days)" if lookahead_7d else "Upcoming events (next 48h)"
        )
        text_lines.append(f"{sec_label}:")
        body_parts.append(_section_heading(sec_label))
        for ev in events:
            ev_title = _event_title(ev)
            when = _format_event_time(ev, timezone_name)
            source_url = _safe_url(ev.get("source_url"))
            status_raw = str(ev.get("status") or "")
            status_label = format_status_label(status_raw)
            holding_tag = "[Holding] " if _is_holding(ev) else ""
            status_txt = f" [{status_label}]" if status_label else ""
            text_lines.append(
                f"  - {holding_tag}{ev_title} — {when}{status_txt}"
                + (f" ({source_url})" if source_url else "")
            )

            holding_pill = _pill_html("Holding", "holding") if _is_holding(ev) else ""
            status_variant = "confirmed" if status_raw == "ir-confirmed" else "neutral"
            status_pill = _pill_html(status_label, status_variant) if status_label else ""
            meta_parts = [html.escape(when)] if when else []
            if source_url:
                meta_parts.append(_html_link(source_url, "Source", arrow=True))
            body_parts.append(
                '<div class="card" style="background:#fbfbfc;border:1px solid #e2e6ea;'
                'border-radius:8px;padding:12px 14px;margin-bottom:10px;">'
                f'<div style="font-weight:700;font-size:15px;line-height:1.4;margin-bottom:4px;">'
                f"{holding_pill}{html.escape(ev_title)}"
                + (f" {status_pill}" if status_pill else "")
                + "</div>"
                f'<div class="muted" style="font-size:13px;color:#62676f;">'
                f"{' &middot; '.join(meta_parts)}</div>"
                "</div>"
            )
        text_lines.append("")

    if documents:
        text_lines.append("New verified documents:")
        text_lines.extend(_render_documents_text(documents))
        text_lines.append("")
        body_parts.append(_section_heading("New verified documents"))
        body_parts.append(_render_documents_html(documents))

    if changes:
        text_lines.append("Calendar changes:")
        body_parts.append(_section_heading("Calendar changes"))
        rows_html: list[str] = []
        for idx, ch in enumerate(changes):
            doc = ch.get("doc") or {}
            prev_doc = ch.get("previous") or {}
            ch_title = _event_title(doc)
            ch_kind = str(ch.get("change") or "updated")
            when = _format_event_time(doc, timezone_name)
            prev_when = _format_event_time(prev_doc, timezone_name) if prev_doc else ""
            if ch_kind == "removed":
                timing_text = f"Was {when}" if when else "Removed"
            elif prev_when and prev_when != when:
                timing_text = f"{prev_when} → {when}"
            else:
                timing_text = when

            source_url = _safe_url(doc.get("source_url"))
            holding_tag = "[Holding] " if _is_holding(doc) else ""
            text_lines.append(f"  - [{ch_kind.upper()}] {holding_tag}{ch_title} — {timing_text}")

            variant = ch_kind if ch_kind in {"redated", "removed", "added"} else "neutral"
            holding_pill = _pill_html("Holding", "holding") if _is_holding(doc) else ""
            meta_parts = [html.escape(timing_text)] if timing_text else []
            if source_url:
                meta_parts.append(_html_link(source_url, "Source", arrow=True))
            border_css = (
                "border-bottom:1px solid #eceff2;padding-bottom:10px;margin-bottom:10px;"
                if idx < len(changes) - 1
                else "padding-bottom:2px;"
            )
            rows_html.append(
                f'<div class="rule" style="{border_css}">'
                f'<div style="font-size:14.5px;line-height:1.4;margin-bottom:3px;">'
                f"{_pill_html(ch_kind.upper(), variant)}{holding_pill}"
                f"<strong>{html.escape(ch_title)}</strong></div>"
                f'<div class="muted" style="font-size:13px;color:#62676f;">'
                f"{' &middot; '.join(meta_parts)}</div>"
                "</div>"
            )
        body_parts.append("".join(rows_html))
        text_lines.append("")

    omission_bits: list[str] = []
    if omitted > 0:
        omission_bits.append(f"{_plural(omitted, 'additional calendar change')} omitted")
    if suppressed > 0:
        omission_bits.append(
            f"{_plural(suppressed, 'routine refresh', 'routine refreshes')} omitted"
        )
    if omission_bits:
        note = " · ".join(omission_bits) + "."
        text_lines.append(note)
        body_parts.append(
            f'<p class="muted" style="margin:12px 0 0 0;font-size:12.5px;color:#62676f;">'
            f"{html.escape(note)}</p>"
        )

    if not body_parts:
        text_lines.append("No new items.")
        body_parts.append('<p class="muted" style="color:#62676f;">No new items.</p>')

    footer_lines = _footer_text(payload)
    if footer_lines:
        text_lines.extend(["", *footer_lines])

    return RenderedEmail(
        subject=subject,
        text="\n".join(text_lines).strip() + "\n",
        html=_wrap_html(
            title=subject,
            kicker=kicker,
            summary_line=summary_line,
            preheader=preheader,
            body_html="".join(body_parts),
            footer_html=_footer_html(payload),
        ),
    )


def render_email(
    kind: str,
    payload: dict[str, Any],
    *,
    timezone_name: str = "UTC",
    footer_slot: bool = False,
) -> RenderedEmail:
    """Render a notification payload into subject, plain text, and dark/light HTML."""
    if kind == "results":
        rendered = _render_results(payload, timezone_name)
    elif kind == "urgent":
        rendered = _render_urgent(payload, timezone_name)
    elif kind in {"brief", "weekly_brief"}:
        rendered = _render_brief(kind, payload, timezone_name)
    else:
        raise ValueError(f"unsupported email notification kind: {kind}")
    if not footer_slot:
        return rendered
    slot = "<!-- BRIEFS_FOOTER -->"
    footer_html = _footer_html(payload)
    html_out = rendered.html
    if footer_html and footer_html in html_out:
        html_out = html_out.replace(footer_html, slot, 1)
    elif "</td></tr></table><!--[if mso]></td></tr></table><![endif]--></body></html>" in html_out:
        html_out = html_out.replace(
            "</td></tr></table><!--[if mso]></td></tr></table><![endif]--></body></html>",
            f"{slot}</td></tr></table><!--[if mso]></td></tr></table><![endif]--></body></html>",
            1,
        )
    else:
        html_out = html_out + slot
    return RenderedEmail(subject=rendered.subject, text=rendered.text, html=html_out)
