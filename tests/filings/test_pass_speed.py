"""A pass asks slow services once, not once per step and issuer."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from filings_library.esef_listing import EsefIndexUnavailableError, fetch_esef_listing
from filings_library.store import FilingsStore
from filings_library.url_safety import UnsafeUrlError, remember_hosts, validate_public_https_url

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
LISTING = {
    "data": [
        {"id": "1", "attributes": {"period_end": "2025-12-31", "report_url": "/r", "noise": "x"}}
    ]
}


class _Index:
    """The ESEF index: answers, or does not."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.up = True
        self.drops = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request.url.params["filter[entity.identifier]"])
        if self.drops:
            self.drops -= 1
            raise httpx.ConnectError("closed", request=request)
        if not self.up:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json=LISTING)


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("filings_library.esef_listing._WAITS_BEFORE_REPEATING", (0.0, 0.0))


async def _ask(index: _Index, store: FilingsStore | None, lei: str, at: datetime) -> Any:
    async with httpx.AsyncClient(transport=httpx.MockTransport(index)) as client:
        return await fetch_esef_listing(client, lei, store, now=at)


async def test_the_index_is_asked_once_a_day_per_issuer(tmp_path) -> None:
    store, index = FilingsStore(tmp_path / "f.sqlite3"), _Index()
    first = await _ask(index, store, "A", NOW)
    assert first == [{"id": "1", "attributes": {"period_end": "2025-12-31", "report_url": "/r"}}]
    assert await _ask(index, store, "A", NOW + timedelta(hours=23)) == first
    await _ask(index, store, "B", NOW)
    await _ask(index, store, "A", NOW + timedelta(hours=25))
    assert index.asked == ["A", "B", "A"]
    store.close()


async def test_a_silent_index_is_left_alone_for_an_hour(tmp_path) -> None:
    store, index = FilingsStore(tmp_path / "f.sqlite3"), _Index()
    known = await _ask(index, store, "A", NOW)
    index.up = False
    later = NOW + timedelta(days=2)
    # The last known list stays in use; an issuer without one says so.
    assert await _ask(index, store, "A", later) == known
    for lei in ("B", "C", "D"):
        with pytest.raises(EsefIndexUnavailableError):
            await _ask(index, store, lei, later + timedelta(minutes=5))
    assert index.asked == ["A", "A", "A", "A"]  # one answer, then three tries before resting
    index.up = True
    assert await _ask(index, store, "B", later + timedelta(minutes=61))
    store.close()


async def test_a_dropped_request_is_repeated_not_taken_for_silence(tmp_path) -> None:
    store, index = FilingsStore(tmp_path / "f.sqlite3"), _Index()
    index.drops = 2
    assert await _ask(index, store, "A", NOW)
    assert await _ask(index, store, "B", NOW)
    assert index.asked == ["A", "A", "A", "B"]
    store.close()


async def test_without_a_store_nothing_is_remembered() -> None:
    index = _Index()
    await _ask(index, None, "A", NOW)
    await _ask(index, None, "A", NOW)
    assert index.asked == ["A", "A"]


def test_each_host_is_looked_up_once_and_failures_count() -> None:
    looked_up: list[str] = []

    def resolver(host: str, port: int) -> list[str]:
        looked_up.append(host)
        if host == "gone.example.com":
            raise UnsafeUrlError("no such host")
        return ["127.0.0.1"] if host == "inside.example.com" else ["93.184.216.34"]

    resolve = remember_hosts(resolver)
    for path in ("a", "b", "c"):
        assert validate_public_https_url(f"https://ok.example.com/{path}", resolver=resolve)
        for host in ("gone", "inside"):
            with pytest.raises(UnsafeUrlError):
                validate_public_https_url(f"https://{host}.example.com/{path}", resolver=resolve)
    assert sorted(looked_up) == ["gone.example.com", "inside.example.com", "ok.example.com"]
