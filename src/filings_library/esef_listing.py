"""The list of an issuer's ESEF filings, asked for once a day.

Three steps of a pass need it: finding reports, reading their figures and reading their
statements. The index is slow, drops single requests and at times does not answer at all. So its
answer is kept, a dropped request is repeated, and only an index that stays silent for several
issuers in a row is left alone for a while. Meanwhile the last known list stays in use: annual
reports do not change by the hour.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from filings_library.store import FilingsStore

ESEF_FILINGS_URL = "https://filings.xbrl.org/api/filings"
_FRESH = timedelta(hours=24)
# Shorter than the time between two passes, so that a silent spell never costs the next pass too.
_REST_AFTER_FAILURES = timedelta(minutes=15)
_FAILURES_BEFORE_REST = 3
_WAITS_BEFORE_REPEATING = (2.0, 5.0)
_FAILED_KEY = "esef_listing_failures"
_KEPT_ATTRIBUTES = (
    "report_url",
    "json_url",
    "package_url",
    "fxo_id",
    "period_end",
    "date_added",
    "processed",
    "country",
    "language",
    "lang",
)


class EsefIndexUnavailableError(RuntimeError):
    """The index did not answer and no earlier list is known."""


def _within(moment: str | None, span: timedelta, now: datetime) -> bool:
    try:
        return moment is not None and now - datetime.fromisoformat(moment) < span
    except ValueError:
        return False


def _failures(store: FilingsStore) -> tuple[int, str | None]:
    """How many issuers in a row got no answer, and when the last one did not."""
    count, _, moment = (store.get_meta(_FAILED_KEY) or "").partition(" ")
    return (int(count), moment) if count.isdigit() else (0, None)


async def _ask(client: httpx.AsyncClient, lei: str) -> list[Any]:
    """The index's answer; a dropped request or a server error is repeated, a refusal is not."""
    for wait in (*_WAITS_BEFORE_REPEATING, None):
        try:
            response = await client.get(
                ESEF_FILINGS_URL,
                params={"filter[entity.identifier]": lei},
                headers={"Accept": "application/vnd.api+json, application/json"},
            )
            response.raise_for_status()
            return list(response.json().get("data") or [])
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            refused = isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500
            if wait is None or refused:
                raise
        await asyncio.sleep(wait)
    raise AssertionError("unreachable")


async def fetch_esef_listing(
    client: httpx.AsyncClient,
    lei: str,
    store: FilingsStore | None,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """The filings the index lists for a LEI, each with its `id` and `attributes`."""
    at = now or datetime.now(UTC)
    key = f"esef_listing:{lei}"
    known = json.loads(store.get_meta(key) or "null") if store is not None else None
    if known and _within(known["at"], _FRESH, at):
        return list(known["items"])
    failures, last_failure = _failures(store) if store is not None else (0, None)
    if failures >= _FAILURES_BEFORE_REST and _within(last_failure, _REST_AFTER_FAILURES, at):
        if known:
            return list(known["items"])
        raise EsefIndexUnavailableError("the ESEF index is silent and left alone for now")
    try:
        data = await _ask(client, lei)
    except (httpx.HTTPError, ValueError) as exc:
        if store is not None:
            store.set_meta(_FAILED_KEY, f"{failures + 1} {at.isoformat()}")
        if known:
            return list(known["items"])
        raise EsefIndexUnavailableError(
            f"the ESEF index did not answer: {type(exc).__name__}"
        ) from exc
    items = [
        {
            "id": item.get("id"),
            "attributes": {
                k: v for k, v in (item.get("attributes") or {}).items() if k in _KEPT_ATTRIBUTES
            },
        }
        for item in data
        if isinstance(item, dict) and isinstance(item.get("attributes") or {}, dict)
    ]
    if store is not None:
        store.set_meta(key, json.dumps({"at": at.isoformat(), "items": items}))
        if failures:
            store.set_meta(_FAILED_KEY, "0")
    return items
