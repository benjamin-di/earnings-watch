"""Pure scheduling rules: one full nightly check, plus bounded retries that never replace it."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

NIGHTLY_HOUR, NIGHTLY_MINUTE = 23, 10
FAILED_SWEEP_COOLDOWN = timedelta(minutes=60)
REPEATED_FAILED_SWEEP_COOLDOWN = timedelta(minutes=240)

Run = Mapping[str, Any]


def _utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def run_doc(run: Run) -> dict[str, Any]:
    raw = run.get("doc")
    if isinstance(raw, str) and raw:
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return dict(raw) if isinstance(raw, Mapping) else {}


def is_retry(run: Run) -> bool:
    """True for a run that only repeated the companies that had failed."""
    return int(run_doc(run).get("retry_attempt") or 0) >= 1


def _covers_part(run: Run) -> bool:
    doc = run_doc(run)
    return is_retry(run) or bool(doc.get("partial")) or bool(doc.get("aborted"))


def latest_nightly_window(now: datetime) -> datetime:
    """Most recent 23:10 UTC at or before `now`."""
    at = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    window = at.astimezone(timezone.utc).replace(
        hour=NIGHTLY_HOUR, minute=NIGHTLY_MINUTE, second=0, microsecond=0
    )
    return window if window <= at else window - timedelta(days=1)


def full_sweep_due(status: Mapping[str, Any], now: datetime) -> bool:
    """True when no full check has started since the latest nightly window."""
    last = status.get("last_sweep")
    full = status.get("last_full_sweep")
    if "last_full_sweep" not in status and last and not _covers_part(last):
        full = last
    if not full:
        # A new installation starts with its first nightly window.
        at = now.astimezone(timezone.utc) if now.tzinfo is not None else now
        return bool(last) or (at.hour, at.minute) >= (NIGHTLY_HOUR, NIGHTLY_MINUTE)
    started = _utc(full.get("started"))
    return started is None or started < latest_nightly_window(now)


def _cooled_down(run: Run, now: datetime) -> bool:
    ended = _utc(run.get("ended"))
    if ended is None:
        return True
    cooldown = REPEATED_FAILED_SWEEP_COOLDOWN if is_retry(run) else FAILED_SWEEP_COOLDOWN
    return now - ended >= cooldown


def sweep_due(status: Mapping[str, Any], now: datetime) -> bool:
    """Decide whether the worker should start a sweep (full or retry) on this tick."""
    last: Run | None = status.get("last_sweep")
    due = full_sweep_due(status, now)
    if not last or last["exit"] == 0:
        return due
    # A retry's cooldown must not postpone the check of every other company.
    return (due and is_retry(last)) or _cooled_down(last, now)
