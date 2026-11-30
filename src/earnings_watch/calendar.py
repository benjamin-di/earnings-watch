"""Optional calendar delegation. This package never writes to Outlook itself."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .errors import EarningsError
from .store.database import PersonalStore, digest, encode, legacy_blocked


_CALENDAR_TYPES = frozenset(
    {"earnings", "earnings-call", "agm", "cmd", "dividend", "conference", "trading-update"}
)


def desired(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    entries = []
    for event in events:
        if event["type"] not in _CALENDAR_TYPES or event["status"] == "past":
            continue
        day = event["date"]
        exact = (
            event.get("release_time") and event.get("release_tz") and not event.get("timing_issue")
        )
        title = str(event.get("calendar_title") or "").strip() or (
            f"{event['ticker']} {event['period']} {event['type']}"
        )
        if event["status"] == "expected" and not title.startswith("[Est.]"):
            title = f"[Est.] {title}"
        body_lines = [event["evidence"], event["source_url"]]
        precision = event.get("date_precision")
        if precision is not None and precision != "exact":
            body_lines.append(f"Date precision: {precision}")
        entry = {
            "key": "earnings-watch:" + event["id"],
            "title": title,
            "body": "\n".join(body_lines),
            "all_day": not bool(exact),
        }
        if exact:
            start = datetime.fromisoformat(day + "T" + event["release_time"]).replace(
                tzinfo=ZoneInfo(event["release_tz"])
            )
            entry.update(start=start.isoformat(), end=start.isoformat())
        else:
            entry.update(
                start=day, end=(datetime.fromisoformat(day) + timedelta(days=1)).date().isoformat()
            )
        entry["fingerprint"] = digest(entry)
        entry["revision"] = event["revision"]
        entries.append(entry)
    return entries


def plan(
    person: PersonalStore,
    *,
    key: bytes,
    sink: str = "delegated",
    full: bool = False,
    event_ids: list[str] | None = None,
    include_holdings: bool = True,
) -> dict[str, Any]:
    if legacy_blocked(person.path, person.person):
        raise EarningsError("temporarily_unavailable", "legacy calendar reconciliation required")
    if not sink or len(sink) > 64:
        raise EarningsError("invalid_argument", "invalid calendar sink")
    if event_ids is not None and (
        not 1 <= len(event_ids) <= 20 or len(set(event_ids)) != len(event_ids)
    ):
        raise EarningsError("invalid_argument", "select 1 to 20 distinct event ids")
    snapshot = person.calendar_snapshot(sink, event_ids=event_ids)
    rev, ledger = snapshot["ledger_rev"], snapshot["ledger"]
    previous = {row["key"]: row for row in ledger}
    events = snapshot["events"]
    if not include_holdings:
        follows = person.follows()
        non_holding_keys = {
            row["source_key"]
            for row in follows
            if row.get("source_key") and not row["origin"].startswith("holdings:")
        }
        events = [ev for ev in events if ev.get("issuer_key") in non_holding_keys]
    entries = {row["key"]: row for row in desired(events)}
    ops = []
    for identifier, entry in entries.items():
        old = previous.get(identifier)
        if full or not old or old["fingerprint"] != entry["fingerprint"]:
            ops.append(
                entry
                | {
                    "action": "update" if old else "create",
                    "provider_id": old["provider_id"] if old else None,
                }
            )
    # Unfollowing never deletes personal entries. Deletion remains an explicit
    # action in the external calendar app, rather than a bulk synchronization side effect.
    if len(ops) > 100:
        raise EarningsError("over_cap", "calendar plan exceeds 100 operations")
    # Only revisions of the events being written can invalidate this plan; the
    # scope stays bounded by the 100-operation cap.
    scope = sorted(op["key"].removeprefix("earnings-watch:") for op in ops)
    sequences = snapshot["event_sequences"]
    payload = {
        "purpose": "calendar_plan",
        "person": person.person,
        "sink": sink,
        "ledger_rev": rev,
        "sequence": max((sequences.get(identifier, 0) for identifier in scope), default=0),
        "scope": scope,
        "follows": snapshot["follows"],
        "exp": int(time.time()) + 1800,
        "operations": ops,
    }
    data = base64.urlsafe_b64encode(encode(payload).encode()).decode()
    signature = hmac.new(key, data.encode(), hashlib.sha256).hexdigest()
    return {"handle": data + "." + signature, "operations": ops, "expires_at": payload["exp"]}


def ack(
    person: PersonalStore, handle: str, results: list[dict[str, Any]], *, key: bytes
) -> dict[str, Any]:
    if len(handle) > 262144 or len(results) > 100:
        raise EarningsError("invalid_argument", "calendar acknowledgement exceeds its budget")
    try:
        data, signature = handle.rsplit(".", 1)
        expected = hmac.new(key, data.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("signature")
        payload = json.loads(base64.urlsafe_b64decode(data))
        if (
            not isinstance(payload, dict)
            or payload.get("purpose") != "calendar_plan"
            or payload["person"] != person.person
            or payload["exp"] < time.time()
        ):
            raise ValueError("identity, purpose or expiry")
    except (ValueError, KeyError, TypeError):
        raise EarningsError("plan_stale", "invalid or expired calendar handle") from None
    return person.acknowledge(payload, results, hashlib.sha256(handle.encode()).hexdigest())
