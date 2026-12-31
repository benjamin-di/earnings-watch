"""A pass asks slow services once, not once per step and issuer."""

from __future__ import annotations

import io
import zipfile
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from filings_library.esef_http import ask_index
from filings_library.esef_listing import EsefIndexUnavailableError, fetch_esef_listing
from filings_library.remote_zip import fetch_remote_zip_entries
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
    monkeypatch.setattr("filings_library.esef_http.WAITS_BEFORE_REPEATING", (0.0, 0.0))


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


async def test_an_index_silent_for_three_issuers_is_left_alone_until_the_next_pass(
    tmp_path,
) -> None:
    store, index = FilingsStore(tmp_path / "f.sqlite3"), _Index()
    known = await _ask(index, store, "A", NOW)
    index.up = False
    later = NOW + timedelta(days=2)
    # The last known list stays in use; an issuer without one says so.
    assert await _ask(index, store, "A", later) == known
    for lei in ("B", "C", "D", "E"):
        with pytest.raises(EsefIndexUnavailableError):
            await _ask(index, store, lei, later + timedelta(minutes=1))
    assert index.asked == ["A"] + ["A"] * 3 + ["B"] * 3 + ["C"] * 3
    index.up = True
    # The next pass starts half an hour after the last one and must not find the door still shut.
    for lei in ("B", "C"):
        assert await _ask(index, store, lei, later + timedelta(minutes=30))
    index.up = False
    with pytest.raises(EsefIndexUnavailableError):
        await _ask(index, store, "D", later + timedelta(minutes=30))
    index.up = True
    assert await _ask(index, store, "E", later + timedelta(minutes=31)), "one failure is no silence"
    assert await _ask(index, store, "D", later + timedelta(minutes=31))
    store.close()


async def test_one_unlucky_issuer_does_not_cost_the_others(tmp_path) -> None:
    store, index = FilingsStore(tmp_path / "f.sqlite3"), _Index()
    index.drops = 3
    with pytest.raises(EsefIndexUnavailableError):
        await _ask(index, store, "A", NOW)
    assert await _ask(index, store, "B", NOW)
    store.close()


async def test_the_steps_of_one_issuer_count_as_one_failure(tmp_path) -> None:
    store, index = FilingsStore(tmp_path / "f.sqlite3"), _Index()
    index.up = False
    for _step in ("reports", "figures", "statements"):
        with pytest.raises(EsefIndexUnavailableError):
            await _ask(index, store, "A", NOW)
    assert index.asked == ["A"] * 3, "one request and its repeats, shared by the steps"
    index.up = True
    assert await _ask(index, store, "B", NOW)
    assert await _ask(index, store, "A", NOW + timedelta(minutes=30))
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


async def test_a_package_arrives_although_two_of_three_requests_are_dropped(monkeypatch) -> None:
    """Its parts come in several requests; one lost part must not cost the whole."""
    monkeypatch.setattr("filings_library.esef_http.WAITS_BEFORE_REPEATING", (0.0, 0.0, 0.0))
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("reports/report.xhtml", "x" * 50_000)
        for name in ("a_pre.xml", "a_cal.xml", "a_lab-en.xml"):
            archive.writestr(name, name * 200)
    data, asked = packed.getvalue(), 0

    def index(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        asked += 1
        if asked % 3 == 1:
            raise httpx.ConnectError("closed", request=request)
        if asked % 3 == 2:
            return httpx.Response(502)
        if request.method == "HEAD":
            return httpx.Response(
                200, headers={"content-length": str(len(data)), "accept-ranges": "bytes"}
            )
        start, end = map(int, request.headers["range"].removeprefix("bytes=").split("-"))
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(data)}"},
            content=data[start : end + 1],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(index)) as client:
        parts = await fetch_remote_zip_entries(
            client,
            "https://filings.xbrl.org/x/report.zip",
            lambda name: name.endswith(".xml"),
            allowed_hosts=frozenset({"filings.xbrl.org"}),
            resolver=lambda host, port: ["93.184.216.34"],
        )
    assert parts == {
        name: (name * 200).encode() for name in ("a_pre.xml", "a_cal.xml", "a_lab-en.xml")
    }


async def test_a_refusal_is_not_repeated() -> None:
    asked: list[str] = []

    def index(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(index)) as client:
        assert (await ask_index(client, "https://filings.xbrl.org/x")).status_code == 404
    assert len(asked) == 1
