"""The list of an issuer's ESEF filings, asked for once a day.

Three steps of a pass need it: finding reports, reading their figures and reading their
statements. The index is slow and at times does not answer at all, so its answer is kept, and
after a failure it is left alone for a while. Meanwhile the last known list stays in use: annual
reports do not change by the hour.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from filings_library.store import FilingsStore

ESEF_FILINGS_URL = "https://filings.xbrl.org/api/filings"
_FRESH = timedelta(hours=24)
_REST_AFTER_FAILURE = timedelta(hours=1)
_FAILED_KEY = "esef_listing_failed_at"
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
    if store is not None and _within(store.get_meta(_FAILED_KEY), _REST_AFTER_FAILURE, at):
        if known:
            return list(known["items"])
        raise EsefIndexUnavailableError("the ESEF index did not answer within the last hour")
    try:
        response = await client.get(
            ESEF_FILINGS_URL,
            params={"filter[entity.identifier]": lei},
            headers={"Accept": "application/vnd.api+json, application/json"},
        )
        response.raise_for_status()
        data = response.json().get("data") or []
    except (httpx.HTTPError, ValueError) as exc:
        if store is not None:
            store.set_meta(_FAILED_KEY, at.isoformat())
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
    return items
