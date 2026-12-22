"""Personal subscriptions over native facts; preparation has no external effects."""

from __future__ import annotations

import asyncio
import concurrent.futures
from email.message import EmailMessage
from email.utils import make_msgid
import json
import os
from pathlib import Path
import smtplib
import ssl
import stat
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .engine.result_links import published_recently, result_documents
from .errors import EarningsError
from .model.events import canonicalize_tz
from .render import render_email
from .store.database import people, connect, digest, legacy_blocked
from .store.accounts import profile, effective_follows, remembered_email
from .composition import open_service
from .outbox import enqueue


class StdoutNotifier:
    async def send(self, person, key, kind, payload):
        print(json.dumps({"person": person, "delivery_key": key, "kind": kind, "payload": payload}))
        return key


class WebhookNotifier:
    def __init__(self, url, transport):
        self.url, self.transport = url, transport

    async def send(self, person, key, kind, payload):
        await self.transport.post(
            self.url,
            {"delivery_key": key, "kind": kind, "payload": payload},
            headers={"Idempotency-Key": key},
        )
        return key


def read_private_secret_file(path: Path) -> str:
    """Read a secret file without following symlinks and requiring 0600 (or stricter) permissions."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise EarningsError(
            "invalid_argument", "SMTP password file could not be opened safely"
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise EarningsError("invalid_argument", "SMTP password file must be a regular file")
        if st.st_mode & 0o077:
            raise EarningsError(
                "invalid_argument", "SMTP password file permissions must be 0600 or stricter"
            )
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            return handle.read().strip()
    finally:
        if fd >= 0:
            os.close(fd)


class SmtpNotifier:
    """TLS-only SMTP delivery channel using pure stdlib rendering."""

    def __init__(
        self,
        db_path: Path,
        *,
        host: str,
        port: int = 587,
        sender: str,
        username: str = "",
        password_file: Path | None = None,
        tls: str = "starttls",
        to_address: str = "",
        directory=None,
        smtp_factory=None,
        timeout: int = 20,
    ):
        if not host or not sender:
            raise EarningsError("invalid_argument", "SMTP requires host and from address")
        if tls not in {"starttls", "ssl"}:
            raise EarningsError("invalid_argument", "SMTP tls must be 'starttls' or 'ssl'")
        self.db_path = db_path
        self.host = host
        self.port = port
        self.sender = sender
        self.username = username
        self.password = read_private_secret_file(password_file) if password_file else ""
        self.tls = tls
        self.to_address = to_address.strip()
        self.directory = directory
        self.smtp_factory = smtp_factory
        self.timeout = timeout

    async def _recipient(self, person: str) -> str:
        if self.directory is not None:
            info = await self.directory.resolve(person)
            if not info.get("admitted") or info.get("disabled"):
                return ""
            return str(info.get("email") or "").strip()
        return remembered_email(self.db_path, person) or self.to_address

    async def ready(self, person: str, key: str, kind: str, payload: dict) -> bool:
        return bool(await self._recipient(person))

    def _deliver_sync(self, message: EmailMessage) -> None:
        context = ssl.create_default_context()
        if self.smtp_factory is not None:
            client = self.smtp_factory(self.host, self.port, timeout=self.timeout, context=context)
        elif self.tls == "ssl":
            client = smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout, context=context)
        else:
            client = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
        with client as smtp:
            if self.tls == "starttls":
                smtp.ehlo()
                smtp.starttls(context=context)
                smtp.ehlo()
            if self.username:
                smtp.login(self.username, self.password)
            smtp.send_message(message)

    async def send(self, person, key, kind, payload):
        recipient = await self._recipient(person)
        if not recipient:
            raise EarningsError("invalid_argument", "recipient email is unavailable")
        pref = profile(self.db_path, person)
        rendered = render_email(kind, payload, timezone_name=pref["timezone"])
        msg = EmailMessage()
        msg_id = make_msgid(domain="earnings-watch.local")
        msg["Message-ID"] = msg_id
        msg["Subject"] = rendered.subject
        msg["From"] = self.sender
        msg["To"] = recipient
        msg.set_content(rendered.text)
        msg.add_alternative(rendered.html, subtype="html")
        await asyncio.to_thread(self._deliver_sync, msg)
        return msg_id


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _utc(value: datetime | None = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def timing_signature(event):
    date_str = event.get("date")
    release_time = event.get("release_time")
    raw_tz = event.get("release_tz")
    tz_name = canonicalize_tz(str(raw_tz)) if raw_tz else raw_tz
    timing_issue = event.get("timing_issue")
    status = event.get("status")
    if date_str and release_time and tz_name and not timing_issue:
        try:
            instant = (
                datetime.fromisoformat(f"{date_str}T{release_time}")
                .replace(tzinfo=ZoneInfo(str(tz_name)))
                .astimezone(timezone.utc)
                .isoformat()
            )
            return ("instant", instant, timing_issue, status)
        except (ValueError, ZoneInfoNotFoundError):
            pass
    return ("raw", date_str, release_time, tz_name, timing_issue, status)


def urgent_transition(db, identifier):
    """Latest material transition, stable across later evidence-only revisions."""
    rows = db.execute(
        "SELECT * FROM event_revisions WHERE event_id=? ORDER BY seq DESC", (identifier,)
    )
    latest = next(rows, None)
    if latest is None:
        return None
    material = dict(latest)
    current = json.loads(material["doc"])
    for row in rows:
        old = json.loads(row["doc"])
        if (
            material["change"] == "removed"
            or row["change"] == "removed"
            or timing_signature(old) != timing_signature(current)
        ):
            return material | {"doc": current, "previous": old}
        material = dict(row)
    return None


def _brief_material_signature(event: dict) -> tuple:
    return (timing_signature(event), event.get("time_hint"), event.get("date_precision"))


def _curate_brief_changes(
    db,
    raw_changes: list[dict],
    *,
    today_iso: str,
    enrich,
    max_items: int = 20,
) -> tuple[list[dict], int, int]:
    """Coalesce revisions by event_id, drop past/non-material noise, and sort by priority."""
    grouped: dict[str, list[dict]] = {}
    for row in raw_changes:
        grouped.setdefault(row["event_id"], []).append(row)

    curated: list[dict] = []
    suppressed = 0
    for event_id, rows in grouped.items():
        first_seq = rows[0]["seq"]
        latest = rows[-1]
        latest_doc = latest["doc"]
        latest_change = str(latest["change"])
        prev_row = db.execute(
            "SELECT change, doc FROM event_revisions WHERE event_id=? AND seq<? ORDER BY seq DESC LIMIT 1",
            (event_id, first_seq),
        ).fetchone()
        prior_doc = (
            json.loads(prev_row["doc"])
            if prev_row is not None and prev_row["change"] != "removed"
            else None
        )

        latest_date = str(latest_doc.get("date") or "")
        prior_date = str(prior_doc.get("date") or "") if prior_doc else ""
        if latest_change == "removed":
            if (
                latest_date
                and latest_date < today_iso
                and (not prior_date or prior_date < today_iso)
            ):
                continue
            if prior_doc is None:
                suppressed += 1
                continue
            net_change = "removed"
            previous = None
        else:
            if (
                latest_date
                and latest_date < today_iso
                and (not prior_date or prior_date < today_iso)
            ):
                continue
            if prior_doc is None:
                net_change = "added"
                previous = None
            else:
                if _brief_material_signature(prior_doc) == _brief_material_signature(latest_doc):
                    suppressed += 1
                    continue
                net_change = "redated" if prior_date != latest_date else "updated"
                previous = prior_doc

        entry = dict(latest) | {"change": net_change, "doc": enrich(latest_doc)}
        if previous is not None:
            entry["previous"] = previous
        curated.append(entry)

    change_rank = {"redated": 0, "removed": 1, "added": 2, "updated": 3}
    curated.sort(
        key=lambda item: (
            0 if "holding" in (item["doc"].get("why_followed") or []) else 1,
            change_rank.get(str(item["change"]), 9),
            str(item["doc"].get("date") or "9999-99-99"),
            str(item["doc"].get("ticker") or ""),
        )
    )
    omitted = max(0, len(curated) - max_items)
    return curated[:max_items], suppressed, omitted


def _upcoming_sort_key(ev: dict) -> tuple:
    return (
        str(ev.get("date") or "9999-99-99"),
        str(ev.get("release_time") or "99:99"),
        0 if "holding" in (ev.get("why_followed") or []) else 1,
        str(ev.get("ticker") or ""),
    )


_TRACKING = ("utm_", "gclid", "fbclid", "mc_cid", "mc_eid")


def _file_keys(doc: dict) -> set[tuple[str, str]]:
    """What identifies one published file: its address without tracking, and its content."""
    event = str(doc.get("event_id") or "")
    parts = urlsplit(str(doc.get("url") or ""))
    query = "&".join(
        sorted(q for q in parts.query.split("&") if q and not q.lower().startswith(_TRACKING))
    )
    address = f"{(parts.hostname or '').removeprefix('www.')}{parts.path.rstrip('/')}?{query}"
    keys = {(event, address)}
    if doc.get("sha256"):
        keys.add((event, str(doc["sha256"])))
    return keys


def _one_per_file(documents: list[dict]) -> list[dict]:
    """Merge records of the same file; "release" is the role that decides about an alert."""
    merged: list[tuple[set[tuple[str, str]], dict]] = []
    for doc in documents:
        keys = _file_keys(doc)
        for known, first in merged:
            if known & keys:
                known |= keys
                if doc.get("role") == "release":
                    first["role"] = "release"
                break
        else:
            merged.append((keys, dict(doc)))
    return [doc for _keys, doc in merged]


def notices(
    settings,
    person: str,
    at: datetime | None = None,
    *,
    include_holdings: bool = True,
    pref_override: dict | None = None,
) -> list[tuple[str, str, dict]]:
    """Preview is nonmutating. Unknown submissions never generate replacement effects."""
    at = _utc(at)
    at_iso = at.isoformat()
    pref = profile(settings.db, person)
    if pref_override:
        pref = dict(pref)
        if pref_override.get("timezone"):
            pref["timezone"] = str(pref_override["timezone"])
        merged_settings = dict(pref["settings"])
        for k in ("results", "brief", "weekly_brief", "urgent", "hour"):
            if k in pref_override:
                merged_settings[k] = pref_override[k]
        pref["settings"] = merged_settings
    zone = ZoneInfo(pref["timezone"])
    local = at.astimezone(zone)
    today = local.date()
    service = open_service(settings, person)
    follows = effective_follows(settings.db, person)
    if not include_holdings:
        follows = [r for r in follows if not r["origin"].startswith("holdings:")]
    keys = {r["source_key"] for r in follows}
    has_holdings = any(r["origin"].startswith("holdings:") for r in follows)
    why_by_source: dict[str, set[str]] = {}
    for row in follows:
        sk = row["source_key"]
        if sk:
            why_by_source.setdefault(sk, set()).add(
                "holding" if row["origin"].startswith("holdings:") else "watchlist"
            )
    issuer_names = {s.key: s.name for s in service.library.sources()}

    def _enrich(ev: dict) -> dict:
        enriched = dict(ev)
        ik = ev.get("issuer_key", "")
        if ik in why_by_source:
            enriched["why_followed"] = sorted(why_by_source[ik])
        if issuer_names.get(ik):
            enriched["issuer_name"] = issuer_names[ik]
        return enriched

    events = [_enrich(e) for e in service.library.events() if e["issuer_key"] in keys]
    events_by_id = {e["id"]: e for e in events}

    def _enrich_doc(doc: dict) -> dict:
        enriched = dict(doc)
        ev = events_by_id.get(doc.get("event_id", ""))
        if ev:
            if ev.get("ticker"):
                enriched["ticker"] = ev["ticker"]
            if ev.get("issuer_name"):
                enriched["issuer_name"] = ev["issuer_name"]
            if ev.get("period"):
                enriched["period"] = ev["period"]
            if ev.get("type"):
                enriched["event_type"] = ev["type"]
            if ev.get("why_followed"):
                enriched["why_followed"] = list(ev["why_followed"])
        return enriched

    common_meta: dict = {"timezone": pref["timezone"], "has_holdings": has_holdings}
    app_url = settings.public_url.rstrip("/") if settings.public_url else ""
    manage_url = (
        settings.digests_external_url.rstrip("/")
        if settings.digests_external_url
        else (f"{app_url}/?view=digests" if app_url else "")
    )
    if app_url:
        common_meta["app_url"] = app_url
    if manage_url:
        common_meta["manage_url"] = manage_url
    documents = [
        _enrich_doc(d)
        for d in (
            service.library.documents()
            + result_documents(
                [e for e in events_by_id.values() if published_recently(e, today)],
                service.library.ir_assets(),
            )
        )
        if d["verified"] and d["event_id"] in events_by_id
    ]
    documents = _one_per_file(documents)
    with connect(settings.db) as db:
        metadata = dict(
            db.execute(
                "SELECT key,value FROM metadata WHERE key IN (?,?,?)",
                ("baseline:" + person, "brief-cutoff:" + person, "weekly-brief-cutoff:" + person),
            )
        )
        cutoff = metadata.get("baseline:" + person, pref["created_at"])
        brief_cutoff = metadata.get("brief-cutoff:" + person, cutoff)
        weekly_cutoff = metadata.get("weekly-brief-cutoff:" + person, cutoff)
        cursor = db.execute("SELECT notify_seq FROM people WHERE id=?", (person,)).fetchone()[0]
        deliveries = {
            r["key"]: dict(r)
            for r in db.execute(
                "SELECT key,state,payload,kind FROM deliveries WHERE person=?", (person,)
            )
        }
        all_changes = [
            dict(r) | {"doc": json.loads(r["doc"])}
            for r in db.execute("SELECT * FROM event_revisions WHERE seq>? ORDER BY seq", (cursor,))
        ]
        weekly_revisions = (
            [
                dict(r) | {"doc": json.loads(r["doc"])}
                for r in db.execute("SELECT * FROM event_revisions ORDER BY seq")
            ]
            if pref["settings"]["weekly_brief"]
            else []
        )
    cutoff_at = _parse_timestamp(cutoff)
    brief_cutoff_at = _parse_timestamp(brief_cutoff)
    weekly_cutoff_at = _parse_timestamp(weekly_cutoff)
    recent_docs = [d for d in documents if _parse_timestamp(d["first_seen"]) > cutoff_at]
    pre_cutoff_released = {
        d["event_id"]
        for d in documents
        if d["role"] == "release" and _parse_timestamp(d["first_seen"]) <= cutoff_at
    }
    result: list[tuple[str, str, dict]] = []
    if pref["settings"]["results"]:
        for event in events:
            if event["id"] in pre_cutoff_released:
                continue
            docs = [d for d in recent_docs if d["event_id"] == event["id"]]
            if not any(d["role"] == "release" for d in docs):
                continue
            key = "results:" + event["id"] + ":initial"
            previous = deliveries.get(key)
            if previous:
                if previous["state"] != "sent":
                    # Pending initial payload can gather documents; uncertain sends remain immutable.
                    if previous["state"] == "pending":
                        result.append(
                            (
                                key,
                                "results",
                                {
                                    "event": event,
                                    "documents": docs,
                                    "day": str(today),
                                    "sent_at": at_iso,
                                }
                                | common_meta,
                            )
                        )
                    continue
                initial = json.loads(previous["payload"])
                known = set().union(*(_file_keys(d) for d in initial["documents"]))
                if all(_file_keys(d) & known for d in docs):
                    continue
                initial_sent_at = initial.get("sent_at")
                if initial_sent_at:
                    if at - _parse_timestamp(initial_sent_at) > timedelta(hours=24):
                        continue
                elif initial.get("day") != str(today):
                    continue
                key = "results:" + event["id"] + ":followup"
            result.append(
                (
                    key,
                    "results",
                    {"event": event, "documents": docs, "day": str(today), "sent_at": at_iso}
                    | common_meta,
                )
            )
    changes = [
        r
        for r in all_changes
        if r["doc"].get("issuer_key") in keys and _parse_timestamp(r["at"]) > cutoff_at
    ]
    if pref["settings"]["urgent"]:
        # Brief submission must never consume changes still in urgent coalescing.
        urgent_since = max(cutoff_at, at - timedelta(hours=72))
        with connect(settings.db) as db:
            identifiers = list(
                dict.fromkeys(
                    r["event_id"]
                    for r in db.execute("SELECT event_id, at FROM event_revisions")
                    if _parse_timestamp(r["at"]) > urgent_since
                )
            )
            transitions = [urgent_transition(db, identifier) for identifier in identifiers]
        for change in transitions:
            if change is None or change["doc"].get("issuer_key") not in keys:
                continue
            changed_at = _parse_timestamp(change["at"])
            if changed_at <= cutoff_at or (at - changed_at).total_seconds() < 600:
                continue
            old, current = change["previous"], change["doc"]
            if old.get("status") != "ir-confirmed" or (
                change["change"] != "removed"
                and (
                    current.get("status") != "ir-confirmed"
                    or timing_signature(old) == timing_signature(current)
                )
            ):
                continue
            instant = datetime.fromisoformat(old["date"]).replace(tzinfo=zone)
            if old.get("release_time") and old.get("release_tz"):
                old_tz = canonicalize_tz(str(old["release_tz"])) or str(old["release_tz"])
                try:
                    instant = datetime.fromisoformat(
                        old["date"] + "T" + old["release_time"]
                    ).replace(tzinfo=ZoneInfo(old_tz))
                except (ValueError, ZoneInfoNotFoundError):
                    pass
            if not at - timedelta(hours=24) <= instant <= at + timedelta(hours=48):
                continue
            result.append(
                (
                    "urgent:" + digest([change["event_id"], change["seq"]]),
                    "urgent",
                    {
                        "event": _enrich(current),
                        "previous": old,
                        "change": change["change"],
                        "sequence": change["seq"],
                    }
                    | common_meta,
                )
            )
    if (
        pref["settings"]["brief"]
        and local.hour >= pref["settings"]["hour"]
        and not any(r["kind"] == "brief" and r["state"] == "unknown" for r in deliveries.values())
    ):
        monday_week_ahead = today.weekday() == 0 and not pref["settings"]["weekly_brief"]
        lookahead_days = 7 if monday_week_ahead else 1
        upcoming = sorted(
            (
                e
                for e in events
                if str(today) <= e["date"] <= str(today + timedelta(days=lookahead_days))
            ),
            key=_upcoming_sort_key,
        )
        brief_docs = [d for d in documents if _parse_timestamp(d["first_seen"]) > brief_cutoff_at]
        with connect(settings.db) as db:
            curated_changes, suppressed_updates, omitted_changes = _curate_brief_changes(
                db, changes, today_iso=str(today), enrich=_enrich
            )
        if upcoming or curated_changes or brief_docs:
            brief_payload: dict = {
                "day": str(today),
                "events": upcoming,
                "changes": curated_changes,
                "documents": brief_docs,
                "sequence": all_changes[-1]["seq"] if all_changes else cursor,
                "cutoff": at.isoformat(),
            }
            if monday_week_ahead:
                brief_payload["lookahead_days"] = 7
            if suppressed_updates:
                brief_payload["suppressed_updates_count"] = suppressed_updates
            if omitted_changes:
                brief_payload["omitted_changes_count"] = omitted_changes
            result.append(("brief:" + str(today), "brief", brief_payload | common_meta))
    if (
        pref["settings"]["weekly_brief"]
        and local.hour >= pref["settings"]["hour"]
        and not any(
            r["kind"] == "weekly_brief" and r["state"] == "unknown" for r in deliveries.values()
        )
    ):
        iso = today.isocalendar()
        week_label = f"{iso.year}-W{iso.week:02d}"
        upcoming_week = sorted(
            (e for e in events if str(today) <= e["date"] <= str(today + timedelta(days=7))),
            key=_upcoming_sort_key,
        )
        weekly_docs = [d for d in documents if _parse_timestamp(d["first_seen"]) > weekly_cutoff_at]
        weekly_changes_raw = [
            r
            for r in weekly_revisions
            if r["doc"].get("issuer_key") in keys and _parse_timestamp(r["at"]) > weekly_cutoff_at
        ]
        with connect(settings.db) as db:
            curated_weekly, suppressed_weekly, omitted_weekly = _curate_brief_changes(
                db, weekly_changes_raw, today_iso=str(today), enrich=_enrich
            )
        if upcoming_week or curated_weekly or weekly_docs:
            weekly_payload: dict = {
                "day": str(today),
                "week": week_label,
                "events": upcoming_week,
                "changes": curated_weekly,
                "documents": weekly_docs,
                "cutoff": at.isoformat(),
            }
            if suppressed_weekly:
                weekly_payload["suppressed_updates_count"] = suppressed_weekly
            if omitted_weekly:
                weekly_payload["omitted_changes_count"] = omitted_weekly
            result.append(
                ("weekly_brief:" + week_label, "weekly_brief", weekly_payload | common_meta)
            )
    return [
        entry
        for entry in result
        if entry[0] not in deliveries or deliveries[entry[0]]["state"] == "pending"
    ]


def _resolve_directory_person(directory, identifier: str) -> dict:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(directory.resolve(identifier))
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, directory.resolve(identifier)).result()


def prepare(settings, directory=None, *, pref_overrides: dict[str, dict] | None = None) -> None:
    if directory is None and settings.directory_url:
        key = os.environ.get(settings.directory_key_env, "").strip()
        if key:
            from .transport import IdentityDirectory

            directory = IdentityDirectory(settings.directory_url, key)
    for person in people(settings.db):
        identifier = person["id"]
        if legacy_blocked(settings.db, identifier):
            continue
        include_holdings = True
        if directory is not None:
            try:
                info = _resolve_directory_person(directory, identifier)
            except Exception:
                continue
            if not info.get("admitted") or info.get("disabled"):
                continue
            include_holdings = bool(info.get("portfolio_admitted") is True)
        person_override = pref_overrides.get(identifier) if pref_overrides is not None else None
        for key, kind, payload in notices(
            settings,
            identifier,
            include_holdings=include_holdings,
            pref_override=person_override,
        ):
            if kind in {"brief", "weekly_brief"}:
                with connect(settings.db, write=True) as db:
                    db.execute(
                        "UPDATE deliveries SET state='superseded' WHERE person=? AND kind=? AND state='pending' AND key!=?",
                        (identifier, kind, key),
                    )
            enqueue(settings.db, identifier, key, kind, payload)


def event_notices(events, documents, today, *, at: datetime | None = None):
    """Legacy adoption baseline only; never schedules new reminder effects."""
    sent_at = _utc(at).isoformat()
    for e in events:
        docs = [d for d in documents if d["event_id"] == e["id"] and d["verified"]]
        if docs:
            yield (
                "results:" + e["id"] + ":initial",
                "results",
                {"event": e, "documents": docs, "day": str(today), "sent_at": sent_at},
            )
