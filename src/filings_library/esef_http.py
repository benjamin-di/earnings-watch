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
    max_bytes: int | None = None,
) -> httpx.Response:
    """The answer; a dropped request or a server error is repeated, a refusal is returned."""
    req_params = dict(params) if params else None
    req_headers = dict(headers or {})
    bounded_stream = max_bytes is not None and method.upper() != "HEAD"
    for wait in (*WAITS_BEFORE_REPEATING, None):
        try:
            if bounded_stream:
                assert max_bytes is not None
                async with client.stream(
                    method, url, params=req_params, headers=req_headers
                ) as response:
                    if response.status_code >= 500 and wait is not None:
                        pass
                    else:
                        chunks = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(chunks) + len(chunk) > max_bytes:
                                raise ValueError(
                                    f"Response body exceeded max_bytes limit ({max_bytes})"
                                )
                            chunks.extend(chunk)
                        clean_headers = [
                            (k, v)
                            for k, v in response.headers.raw
                            if k.lower() != b"content-encoding"
                        ]
                        return httpx.Response(
                            status_code=response.status_code,
                            headers=clean_headers,
                            content=bytes(chunks),
                            request=response.request,
                            extensions=response.extensions,
                        )
            else:
                response = await client.request(method, url, params=req_params, headers=req_headers)
                if response.status_code < 500 or wait is None:
                    return response
        except httpx.TransportError:
            if wait is None:
                raise
        assert wait is not None
        await asyncio.sleep(wait)
    raise AssertionError("unreachable")
