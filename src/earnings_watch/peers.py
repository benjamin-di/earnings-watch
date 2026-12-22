"""Peer groups: companies kept for comparison that nobody follows.

A group only widens what can be compared and looked up. It never adds a follow, so the watchlist,
the Latest feed, alerts, calendars and the daily research sweep stay as each person set them.
"""

from __future__ import annotations

import re
from typing import Any

from .errors import EarningsError
from .model.sources import Source
from .store.database import Catalogue

_GROUP = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")


def _same_company(held: Source, listed: Source) -> bool:
    """Any official number both carry decides; without one, the listing does."""
    numbers = [
        (getattr(held, name), getattr(listed, name))
        for name in ("isin", "lei", "sec_cik", "hkex_stock_id")
    ]
    both = [(a, b) for a, b in numbers if a and b]
    if both:
        return all(a == b for a, b in both)
    return (held.ticker, held.exchange or "") == (listed.ticker, listed.exchange or "")


def sync_group(catalogue: Catalogue, group: str, manifest: Any) -> dict[str, Any]:
    """Make `group` exactly the companies in `manifest`, adding those the catalogue lacks.

    An entry is a full source, or only `key` for a company that is already known. A company someone
    follows keeps its own definition, because research may have refined it since.
    """
    if not _GROUP.fullmatch(group):
        raise EarningsError("invalid_argument", "group must be a lowercase path-safe slug")
    rows = manifest.get("sources") if isinstance(manifest, dict) else manifest
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise EarningsError("invalid_argument", "source file must list sources")
    known = {source.key: source for source in catalogue.sources()}
    listed_by = {(source.ticker, source.exchange or ""): source.key for source in known.values()}
    followed = catalogue.active_keys()
    keys: set[str] = set()
    changed: list[Source] = []
    for row in rows:
        if set(row) == {"key"}:
            key = str(row["key"])
            if key not in known:
                raise EarningsError("invalid_argument", f"unknown company: {key}")
        else:
            source = Source.model_validate(row)
            key = source.key
            listing = (source.ticker, source.exchange or "")
            if listed_by.setdefault(listing, key) != key:
                raise EarningsError(
                    "invalid_argument", f"{key} has the listing of {listed_by[listing]}"
                )
            held = known.get(key)
            if held is not None and not _same_company(held, source):
                raise EarningsError("invalid_argument", f"{key} is already another company")
            if key not in followed and held != source:
                changed.append(source)
        if key in keys:
            raise EarningsError("invalid_argument", f"{key} is listed twice")
        keys.add(key)
    before = set(catalogue.peer_groups().get(group, []))
    for source in changed:
        # An open request may only share the ticker; answering it here would create a follow.
        catalogue.put_source(source, claim_requests=False)
    catalogue.set_peer_group(group, keys)
    return {
        "group": group,
        "companies": len(keys),
        "added": sorted(keys - before),
        "removed": sorted(before - keys),
        "sources_written": len(changed),
    }
