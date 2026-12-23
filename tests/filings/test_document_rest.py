"""A file that was fetched for nothing is not fetched again in every pass."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest

from filings_library import worker
from filings_library.adapters import FilingCandidate
from filings_library.cas import ContentAddressedStore
from filings_library.extractor.app import ExtractorClient
from filings_library.models import (
    CompanyTarget,
    FormFamily,
    LibraryTargetsPayload,
    SourceAdapter,
)
from filings_library.store import FilingsStore
from filings_library.worker import SyncConfig, SyncResult, sync_once

OLD_SHEET = "application/vnd.ms-excel"


class _Hub:
    async def fetch_targets(self) -> LibraryTargetsPayload:
        company = CompanyTarget(source_key="alpha", ticker="ALPH", name="Alpha Corp")
        return LibraryTargetsPayload(
            schema=2, generated_at="2026-11-29T00:00:00Z", companies=[company], scopes=[]
        )


class _Nothing:
    async def discover(self, company: CompanyTarget, *, today: Any = None) -> list[Any]:
        return []


class _Site:
    """Lists files by address and counts what is fetched."""

    def __init__(self) -> None:
        self.files: dict[str, tuple[str, bytes]] = {}
        self.fetched: list[str] = []

    async def discover(self, company: CompanyTarget, *, today: Any = None) -> list[Any]:
        return [
            FilingCandidate(
                source_key="alpha",
                adapter=SourceAdapter.EARNINGS_WATCH,
                external_id=name.split(".")[0],
                form_type="databook",
                form_family=FormFamily.DATABOOK,
                title=name,
                filing_date="2026-03-01",
                period_end="2025-12-31",
                language="en",
                source_url=f"https://files.example/{name}",
                source_mime=mime,
            )
            for name, (mime, _) in self.files.items()
        ]

    def serve(self, request: httpx.Request) -> httpx.Response:
        name = request.url.path.strip("/")
        self.fetched.append(name)
        mime, body = self.files[name]
        return httpx.Response(200, headers={"Content-Type": mime}, content=body)


async def _pass(
    tmp_path: Path, site: _Site, reader: ExtractorClient | None = None
) -> tuple[SyncResult, list[str]]:
    site.fetched.clear()
    store = FilingsStore(tmp_path / "f.sqlite3")
    nothing: Any = _Nothing()
    try:
        done = await sync_once(
            store=store,
            cas=ContentAddressedStore(tmp_path / "cas"),
            targets_client=_Hub(),  # type: ignore[arg-type]
            extractor_client=reader or ExtractorClient.in_process(),
            config=SyncConfig(),
            earnings_watch_adapter=site,  # type: ignore[arg-type]
            hkex_adapter=nothing,
            esef_adapter=nothing,
            asx_adapter=nothing,
            download_transport=httpx.MockTransport(site.serve),
            url_resolver=lambda host, port: ["93.184.216.34"],
            today=date(2026, 12, 22),
        )
    finally:
        store.close()
    return done, list(site.fetched)


@pytest.mark.asyncio
async def test_a_file_of_an_unreadable_kind_rests_for_a_week(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _Site()
    site.files = {"sheet.xls": (OLD_SHEET, b"old"), "page.html": ("text/html", b"<p>Results</p>")}
    done, fetched = await _pass(tmp_path, site)
    assert sorted(fetched) == ["page.html", "sheet.xls"]
    assert (len(done.errors), done.documents_ingested) == (1, 1)

    done, fetched = await _pass(tmp_path, site)
    assert (fetched, done.errors, done.documents_skipped_resting) == ([], [], 1)

    # A new address is a new file.
    site.files["sheet.xlsx"] = ("text/html", b"<p>New edition</p>")
    del site.files["sheet.xls"]
    done, fetched = await _pass(tmp_path, site)
    assert (fetched, done.documents_ingested) == (["sheet.xlsx"], 1)

    site.files["other.xls"] = (OLD_SHEET, b"old too")
    await _pass(tmp_path, site)
    now = worker.time.time()
    monkeypatch.setattr(worker.time, "time", lambda: now + 8 * 86400)
    assert (await _pass(tmp_path, site))[1] == ["other.xls"]


@pytest.mark.asyncio
async def test_a_copy_of_a_stored_document_is_fetched_once(tmp_path: Path) -> None:
    site = _Site()
    page = ("text/html", b"<p>Results</p>")
    site.files = {"first.html": page, "copy.html": page}
    done, fetched = await _pass(tmp_path, site)
    assert (len(fetched), done.documents_ingested) == (2, 1)
    assert (await _pass(tmp_path, site))[1] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "again"), [(503, False), (502, True)])
async def test_a_stopped_reader_rests_and_an_unreachable_one_does_not(
    tmp_path: Path, status: int, again: bool
) -> None:
    site = _Site()
    site.files = {"page.html": ("text/html", b"<p>Results</p>")}
    broken = ExtractorClient(
        base_url="http://reader.example",
        transport=httpx.MockTransport(lambda _: httpx.Response(status)),
    )
    done, _ = await _pass(tmp_path, site, broken)
    assert len(done.errors) == 1
    assert (await _pass(tmp_path, site))[1] == (["page.html"] if again else [])
