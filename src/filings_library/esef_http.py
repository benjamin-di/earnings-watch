"""Requests to the ESEF index, which drops about one in three.

A step made of several requests would almost never get through if each had one chance, so every
request is repeated on its own.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

import httpx

WAITS_BEFORE_REPEATING = (2.0, 5.0, 10.0)


async def ask_index(
    client: httpx.AsyncClient,
    url: str,
    *,
    method: str = "GET",
    params: Mapping[str, str] | None = None,
    headers: Mapping[str, str] | None = None,
) -> httpx.Response:
    """The answer; a dropped request or a server error is repeated, a refusal is returned."""
    for wait in (*WAITS_BEFORE_REPEATING, None):
        try:
            response = await client.request(
                method, url, params=dict(params) if params else None, headers=dict(headers or {})
            )
            if response.status_code < 500 or wait is None:
                return response
        except httpx.TransportError:
            if wait is None:
                raise
        await asyncio.sleep(wait)
    raise AssertionError("unreachable")
