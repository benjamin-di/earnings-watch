"""Peers can be compared and looked up, and appear in nothing personal."""

from __future__ import annotations

import io
import json
import sqlite3
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import openpyxl
import pytest

from conftest import source
from earnings_watch import market_sync
from earnings_watch.connections import create_app
from earnings_watch.errors import EarningsError
from earnings_watch.filings_bridge import InProcessScopeResolver, open_optional_filings_service
from earnings_watch.peers import sync_group
from earnings_watch.store.database import Catalogue, LibraryReader, PersonalStore
from earnings_watch.store.market import read_fx_rate
from filings_library.bank_snapshot import stale_bank_snapshots, write_bank_snapshot
from filings_library.models import CompanyTarget, LibraryTargetsPayload
from filings_library.store import FilingsStore
from filings_library.worker import SyncConfig, sync_once
from test_library_targets import _Directory
from test_unified_filings import _seed_dual_dbs


def _row(key: str, ticker: str, exchange: str = "XWBO", **changes: Any) -> dict[str, Any]:
    return source(key, ticker, exchange).model_dump(mode="json") | changes


def _with_peer(tmp_path: Path) -> Any:
    """Alice follows acme and holds beta; gamma is a peer that shares acme's ticker."""
    settings, _, fl_dir = _seed_dual_dbs(tmp_path)
    catalogue = Catalogue(settings.db)
    sync_group(catalogue, "banks", {"sources": [_row("gamma", "ACME"), {"key": "acme"}]})
    store = FilingsStore(settings.filings_data_dir / "filings.sqlite3")
    acme = store.get_document("doc-acme-10k")
    assert acme is not None
    store.upsert_company(CompanyTarget(source_key="gamma", ticker="ACME", name="Gamma Bank"))
    store.upsert_document(
        acme.model_copy(
            update={"document_id": "doc-gamma", "source_key": "gamma", "external_id": "ext-gamma"}
        )
    )
    store.replace_sections("doc-gamma", store.get_sections("doc-acme-10k"))
    store.close()
    return settings


# ---- the group itself --------------------------------------------------------------------------


def test_a_group_never_becomes_a_follow(settings) -> None:
    catalogue = Catalogue(settings.db)
    done = sync_group(catalogue, "banks", [_row("one", "ONE"), _row("two", "TWO")])
    assert done["added"] == ["one", "two"] and done["sources_written"] == 2
    assert catalogue.peer_groups() == {"banks": ["one", "two"]}
    assert catalogue.active_keys() == set()

    again = sync_group(catalogue, "banks", [_row("one", "ONE"), _row("two", "TWO")])
    assert (again["added"], again["removed"], again["sources_written"]) == ([], [], 0)
    assert sync_group(catalogue, "banks", [{"key": "one"}])["removed"] == ["two"]
    assert {s.key for s in catalogue.sources()} == {"one", "two"}, "the company itself is kept"


def test_a_followed_company_keeps_its_own_definition(tmp_path) -> None:
    settings, _, _ = _seed_dual_dbs(tmp_path)
    catalogue = Catalogue(settings.db)
    before = {s.key: s for s in catalogue.sources()}["acme"]
    changed = _row("acme", "ACME", "XNAS", calendar_url="https://elsewhere.example/calendar")
    assert sync_group(catalogue, "banks", [changed])["sources_written"] == 0
    assert {s.key: s for s in catalogue.sources()}["acme"] == before


@pytest.mark.parametrize(
    "rows",
    [
        [{"key": "nobody"}],
        [_row("one", "ONE"), _row("one", "ONE")],
        [_row("one", "ONE"), _row("two", "ONE")],
        ["one"],
        None,
    ],
)
def test_a_wrong_manifest_changes_nothing(settings, rows) -> None:
    catalogue = Catalogue(settings.db)
    with pytest.raises(EarningsError):
        sync_group(catalogue, "banks", rows)
    assert catalogue.peer_groups() == {} and catalogue.sources() == []


def test_a_database_from_before_peers_has_none_and_takes_a_group(settings) -> None:
    with sqlite3.connect(settings.db) as db:
        db.execute("DROP TABLE peer_group_members")
    assert LibraryReader(settings.db).peer_keys() == set()
    sync_group(Catalogue(settings.db), "banks", [_row("one", "ONE")])
    assert LibraryReader(settings.db).peer_keys() == {"one"}


@pytest.mark.parametrize("isin", ["US0378331005", "US5949181045"])
def test_a_peer_answers_nobodys_open_request(settings, isin) -> None:
    PersonalStore(settings.db, "alice").watch("ABC", "", isin="US0378331005")
    catalogue = Catalogue(settings.db)
    sync_group(catalogue, "banks", [_row("abc", "ABC", isin=isin)])
    follows = PersonalStore(settings.db, "alice").follows()
    assert [(f["ticker"], f["source_key"], f["state"]) for f in follows] == [
        ("ABC", None, "queued")
    ]
    assert catalogue.active_keys() == set()


def test_a_key_that_belongs_to_another_company_is_refused(tmp_path) -> None:
    settings, _, _ = _seed_dual_dbs(tmp_path)
    catalogue = Catalogue(settings.db)
    with pytest.raises(EarningsError, match="already another company"):
        sync_group(catalogue, "banks", [_row("beta", "OTHER")])
    same_listing = {**_row("beta", "BETA", "XNYS"), "sec_cik": 654321}
    held = {s.key: s for s in catalogue.sources()}["beta"]
    catalogue.put_source(held.model_copy(update={"sec_cik": 123456}))
    with pytest.raises(EarningsError, match="already another company"):
        sync_group(catalogue, "banks", [same_listing])
    assert catalogue.peer_keys() == set()


# ---- what the filings worker is told -----------------------------------------------------------


async def test_targets_name_peers_apart_from_every_persons_scope(tmp_path, monkeypatch) -> None:
    settings = _with_peer(tmp_path)
    monkeypatch.setenv("TEST_LIB", "l" * 40)
    settings.library_targets_tokens_env = ["TEST_LIB"]
    app = create_app(settings, directory=_Directory())
    async with (
        app.earnings_app.router.lifespan_context(app.earnings_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
            headers={"Authorization": "Bearer " + "l" * 40},
        ) as client,
    ):
        two = (await client.get("/internal/library-targets?schema=2")).json()
        one = (await client.get("/internal/library-targets")).json()
    assert {c["source_key"]: c["followed"] for c in two["companies"]} == {
        "acme": True,
        "gamma": False,
    }
    assert two["peer_source_keys"] == ["acme", "gamma"]
    assert all("gamma" not in scope["source_keys"] for scope in two["scopes"])
    assert [c["source_key"] for c in one["companies"]] == ["acme"]


# ---- what a person sees ------------------------------------------------------------------------


async def test_peers_open_by_name_and_stay_out_of_feeds(tmp_path) -> None:
    settings = _with_peer(tmp_path)
    service = open_optional_filings_service(settings, directory=_Directory())
    assert service is not None

    def keys(rows: list[dict[str, Any]]) -> set[str]:
        return {row["source_key"] for row in rows}

    assert keys(await service.list_companies("alice")) == {"acme"}
    listed = await service.list_companies("alice", include_peers=True)
    assert {row["source_key"]: row["followed"] for row in listed} == {"acme": True, "gamma": False}
    assert keys(await service.list_documents("alice")) == {"acme"}
    assert keys(await service.list_documents("alice", source_key="gamma")) == {"gamma"}
    assert keys(await service.list_documents("alice", source_key="ACME")) == {"acme"}
    assert keys(await service.search("alice", "revenue")) == {"acme"}
    assert keys(await service.search("alice", "revenue", source_key="gamma")) == {"gamma"}
    assert keys(await service.search("alice", "revenue", include_peers=True)) == {"acme", "gamma"}
    assert keys((await service.status("alice"))["companies"]) == {"acme"}
    assert keys((await service.status("alice", peers=True))["companies"]) == {"gamma"}
    assert await service.read("alice", "doc-gamma")
    assert set(await service.list_capital_returns_summary("alice")) <= {"acme"}
    # Beta is held by Alice, who may not see holdings here: a peer group must not open it.
    with pytest.raises(Exception, match="not found"):
        await service.read("alice", "doc-beta-10k")


async def test_someone_not_admitted_has_no_peers(tmp_path) -> None:
    settings = _with_peer(tmp_path)
    for blocked in ({"admitted": False}, {"disabled": True}):
        resolver = InProcessScopeResolver(settings, directory=_Directory({"alice": blocked}))
        assert await resolver.peer_source_keys("alice") == set()
    assert (
        await InProcessScopeResolver(settings, directory=_Directory()).peer_source_keys("") == set()
    )


def _bank(key: str, period_end: str) -> dict[str, Any]:
    return {
        "source_key": key,
        "ticker": key.upper(),
        "name": key,
        "warnings": [],
        "inputs": {
            "template": "bank",
            "currency": "EUR",
            "bs_period": "FY",
            "bs_period_end": period_end,
            "book_value": 100.0,
            "cet1_ratio_pct": 16.0,
            "cet1_ratio_period": "2026-Q3",
            "cet1_ratio_period_end": "2026-09-30",
            "cet1_ratio_verification_status": "verified",
            "cet1_mda_headroom_bps": 600,
            "cet1_mda_headroom_verification_status": "unverified",
            "tangible_book_value": 80.0,
            "net_income": 9.0,
            "ordinary_net_income": 8.0,
            "ordinary_income_period_end": period_end,
            "opening_tbv_date": str(int(period_end[:4]) - 1) + period_end[4:],
            "avg_rotbv_pct": 10.0,
            "rotbv_basis": "avg",
            "net_income_period": "FY",
            "cost_to_income_pct": 50.0,
        },
    }


async def test_the_page_separates_peers_and_values_no_old_balance_sheet(tmp_path) -> None:
    settings = _with_peer(tmp_path).model_copy(update={"directory_required": False})
    recent, old = (date.today() - timedelta(days=days) for days in (300, 700))
    store = FilingsStore(settings.filings_data_dir / "filings.sqlite3")
    write_bank_snapshot(store, "acme", _bank("acme", recent.isoformat()))
    write_bank_snapshot(store, "gamma", _bank("gamma", old.isoformat()))
    store.close()

    class _Auth:
        def identity(self, request):
            return {"sub": "alice", "name": "Alice"}

        def suite(self, request):
            return None

        def routes(self, prefix="/connections"):
            return []

        def middleware(self, app):
            return app

        def origin_ok(self, request):
            return True

    app = create_app(settings, "gateway", auth=_Auth())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        listed = (await client.get("/api/companies")).json()
        comps = (await client.get("/api/banks/comps")).json()
        export = await client.get("/api/banks/comps/export/xlsx")
        scoped = await client.get("/api/banks/comps/export/xlsx?scope=followed")
        latest = (await client.get("/api/documents")).json()
        news = await client.get("/api/companies/gamma/news")
    followed = {c["source_key"] for c in listed["companies"]}
    assert "acme" in followed and "gamma" not in followed
    assert [(c["source_key"], c["is_peer"]) for c in listed["peers"]] == [("gamma", True)]
    assert listed["company_count"] == len(listed["companies"])
    assert "gamma" not in {d["source_key"] for d in latest["documents"]}
    assert news.status_code == 200

    banks = {b["source_key"]: b for b in comps["banks"]}
    assert (banks["acme"]["followed"], banks["acme"]["outdated"]) == (True, False)
    assert (banks["gamma"]["followed"], banks["gamma"]["outdated"]) == (False, True)
    for bank in banks.values():
        assert bank["cet1_ratio_period"] == "2026-Q3"
        assert bank["cet1_ratio_period_end"] == "2026-09-30"
        assert bank["cet1_ratio_verification_status"] == "verified"
        assert bank["cet1_mda_headroom_verification_status"] == "unverified"
    sheet = openpyxl.load_workbook(io.BytesIO(export.content)).worksheets[0]
    assert tuple(c.value for c in sheet["I3:J3"][0]) == (16.0, 600)
    assert tuple(c.value for c in sheet["P3:S3"][0]) == (
        "2026-Q3",
        "2026-09-30",
        "verified",
        "unverified",
    )
    scoped_sheet = openpyxl.load_workbook(io.BytesIO(scoped.content)).worksheets[0]
    assert scoped_sheet["A3"].value == sheet["A3"].value
    assert "Median" in scoped_sheet["A4"].value
    assert comps["counts"]["rotbv_pct"] == comps["counts_followed"]["rotbv_pct"] == 1
    assert banks["acme"]["rotbv_pct"] == 10.0
    assert banks["gamma"]["rotbv_pct"] is None and banks["gamma"]["cost_to_income_pct"] == 50.0
    assert comps["medians"]["rotbv_pct"] == comps["medians_followed"]["rotbv_pct"] == 10.0


# ---- the stored comparison line ----------------------------------------------------------------


def test_a_line_from_other_code_is_not_used(tmp_path) -> None:
    store = FilingsStore(tmp_path / "f.sqlite3")
    write_bank_snapshot(store, "one", _bank("one", "2025-12-31"))
    write_bank_snapshot(store, "shop", None)
    assert stale_bank_snapshots(store, ["one", "shop", "new"]) == ["new"]
    row = json.loads(store.get_meta("bank_snapshot:one") or "")
    store.set_meta("bank_snapshot:one", json.dumps(row | {"code": "earlier"}))
    assert stale_bank_snapshots(store, ["one", "shop"]) == ["one"]
    store.close()


def test_a_line_older_than_the_figures_is_not_used(tmp_path) -> None:
    store = FilingsStore(tmp_path / "f.sqlite3")
    store.upsert_company(CompanyTarget(source_key="one", ticker="ONE", name="One"))

    def figure(value: float, metric: str = "stockholders_equity") -> dict[str, Any]:
        return {
            "source_key": "one",
            "statement": "bs",
            "metric_key": metric,
            "label": "Equity",
            "fiscal_year": 2025,
            "fiscal_period": "FY",
            "period_end": "2025-12-31",
            "duration": "instant",
            "basis": "reported",
            "value": value,
            "currency": "EUR",
            "tier": 1,
            "source_method": "esef_json",
        }

    store.upsert_financial_observations([figure(1000.0), figure(9000.0, "total_liabilities")])
    write_bank_snapshot(store, "one", _bank("one", "2025-12-31"))
    assert stale_bank_snapshots(store, ["one"]) == []
    # Within the same second, and with the same total.
    store.upsert_financial_observations([figure(800.0), figure(9200.0, "total_liabilities")])
    assert stale_bank_snapshots(store, ["one"]) == ["one"]
    # Next to a large balance sheet, a small ratio counts as much.
    store.upsert_financial_observations([figure(8e11), figure(0.135, "cet1_ratio")])
    write_bank_snapshot(store, "one", _bank("one", "2025-12-31"))
    store.upsert_financial_observations([figure(0.136, "cet1_ratio")])
    assert stale_bank_snapshots(store, ["one"]) == ["one"]
    store.close()


# ---- the worker --------------------------------------------------------------------------------


class _Hub:
    def __init__(self, *companies: dict[str, Any]) -> None:
        self.payload = LibraryTargetsPayload.model_validate(
            {"schema": 2, "generated_at": "2026-12-22", "companies": companies, "scopes": []}
        )

    async def fetch_targets(self, **_: Any) -> LibraryTargetsPayload:
        return self.payload


class _Asked:
    """Every source of filings: notes who was asked for, and may fail for some."""

    def __init__(self, failing: tuple[str, ...] = ()) -> None:
        self.keys: list[str] = []
        self.failing = failing

    async def discover(self, company: CompanyTarget, *, today: Any = None) -> list[Any]:
        self.keys.append(company.source_key)
        if company.source_key in self.failing:
            raise TimeoutError("silent")
        return []


async def _pass(store: FilingsStore, tmp_path: Path, hub: _Hub, asked: _Asked, **cfg: Any) -> Any:
    from filings_library.cas import ContentAddressedStore

    nothing = _Asked()
    return await sync_once(
        store=store,
        cas=ContentAddressedStore(tmp_path / "cas"),
        targets_client=hub,  # type: ignore[arg-type]
        extractor_client=None,  # type: ignore[arg-type]
        config=SyncConfig(**cfg),
        earnings_watch_adapter=asked,  # type: ignore[arg-type]
        hkex_adapter=nothing,  # type: ignore[arg-type]
        esef_adapter=nothing,  # type: ignore[arg-type]
        asx_adapter=nothing,  # type: ignore[arg-type]
    )


def _company(key: str, followed: bool) -> dict[str, Any]:
    return {"source_key": key, "ticker": key.upper(), "name": key, "followed": followed}


async def test_followed_companies_come_first_and_every_time(tmp_path) -> None:
    store = FilingsStore(tmp_path / "f.sqlite3")
    hub = _Hub(_company("a-peer", False), _company("mine", True), _company("b-peer", False))
    asked = _Asked()
    for _ in range(2):
        await _pass(store, tmp_path, hub, asked)
    assert asked.keys == ["mine", "a-peer", "b-peer", "mine"]
    assert stale_bank_snapshots(store, store.company_keys()) == []
    store.close()


async def test_peers_that_do_not_fit_wait_for_the_next_pass(tmp_path) -> None:
    store = FilingsStore(tmp_path / "f.sqlite3")
    hub = _Hub(*(_company(key, False) for key in ("a", "b", "c")))
    asked = _Asked()
    for _ in range(3):
        await _pass(store, tmp_path, hub, asked, peer_budget_seconds=0.0)
    assert asked.keys == ["a", "b", "c"]
    store.close()


async def test_a_peer_whose_source_was_silent_is_asked_again_within_the_hour(
    tmp_path, monkeypatch
) -> None:
    store = FilingsStore(tmp_path / "f.sqlite3")
    hub = _Hub(_company("fine", False), _company("silent", False))
    asked, at = _Asked(failing=("silent",)), time.time()
    await _pass(store, tmp_path, hub, asked)
    monkeypatch.setattr("filings_library.worker.time.time", lambda: at + 4000)
    await _pass(store, tmp_path, hub, asked)
    assert asked.keys == ["fine", "silent", "silent"]
    store.close()


async def test_a_company_on_us_forms_is_not_looked_up_in_the_european_index(tmp_path) -> None:
    from filings_library.cas import ContentAddressedStore
    from filings_library.models import DocumentRecord, FormFamily, SourceAdapter

    store, index, nothing = FilingsStore(tmp_path / "f.sqlite3"), _Asked(), _Asked()
    companies = [
        {**_company(key, True), "sec_cik": cik, "lei": f"{key.upper():0<18}00"}
        for key, cik in (("us", 1), ("foreign", 2), ("euro", None))
    ]
    for key, form in (("us", "10-K"), ("foreign", "20-F")):
        store.upsert_company(CompanyTarget(source_key=key, ticker=key, name=key))
        store.upsert_document(
            DocumentRecord(
                document_id=key,
                source_key=key,
                adapter=SourceAdapter.SEC_EDGAR,
                external_id=key,
                form_type=form,
                form_family=FormFamily.ANNUAL_REPORT,
                title="Annual report",
                filing_date="2026-02-01",
                language="en",
                source_url=f"https://www.sec.gov/{key}.htm",
                source_sha256="a" * 64,
                source_mime="text/html",
                source_bytes=1,
                converter_id="html",
                converter_version="1",
                markdown_sha256="b" * 64,
            )
        )
    await sync_once(
        store=store,
        cas=ContentAddressedStore(tmp_path / "cas"),
        targets_client=_Hub(*companies),  # type: ignore[arg-type]
        extractor_client=None,  # type: ignore[arg-type]
        earnings_watch_adapter=nothing,  # type: ignore[arg-type]
        hkex_adapter=nothing,  # type: ignore[arg-type]
        esef_adapter=index,  # type: ignore[arg-type]
        asx_adapter=nothing,  # type: ignore[arg-type]
        download_transport=httpx.MockTransport(lambda _request: httpx.Response(404)),
        url_resolver=lambda host, port: ["93.184.216.34"],
    )
    assert index.keys == ["foreign", "euro"]
    store.close()


async def test_a_recording_queued_before_an_unfollow_is_not_transcribed(tmp_path) -> None:
    from filings_library.cas import ContentAddressedStore

    async def transcriber(audio: bytes, name: str) -> Any:
        raise AssertionError("transcribed for nobody")

    store = FilingsStore(tmp_path / "f.sqlite3")
    store.enqueue_job_if_absent(
        "audio_transcribe",
        {"source_key": "peer", "external_id": "call", "source_url": "https://a.example/call.mp3"},
    )
    nothing = _Asked()
    done = await sync_once(
        store=store,
        cas=ContentAddressedStore(tmp_path / "cas"),
        targets_client=_Hub(_company("peer", False)),  # type: ignore[arg-type]
        extractor_client=None,  # type: ignore[arg-type]
        earnings_watch_adapter=nothing,  # type: ignore[arg-type]
        hkex_adapter=nothing,  # type: ignore[arg-type]
        esef_adapter=nothing,  # type: ignore[arg-type]
        asx_adapter=nothing,  # type: ignore[arg-type]
        transcriber=transcriber,
    )
    assert done.errors == [] and done.transcriptions_completed == 0
    assert store.lease_job("anyone") is None
    assert not store.has_recent_audio_job("peer", "call"), "a new follow may queue it again"
    store.close()


async def test_peers_leave_half_the_store_to_followed_companies(tmp_path) -> None:
    from datetime import date as day

    from filings_library.adapters.__init__ import FilingCandidate
    from filings_library.cas import ContentAddressedStore
    from filings_library.extractor.app import ExtractorClient
    from filings_library.models import FormFamily, SourceAdapter

    body = {"peer": b"<p>" + b"p" * 9000 + b"</p>", "mine": b"<p>" + b"m" * 9000 + b"</p>"}

    class _Reports:
        def __init__(self, *published: str) -> None:
            self.published = published

        async def discover(self, company: CompanyTarget, *, today: Any = None) -> list[Any]:
            if company.source_key not in self.published:
                return []
            return [
                FilingCandidate(
                    source_key=company.source_key,
                    adapter=SourceAdapter.EARNINGS_WATCH,
                    external_id="r",
                    form_type="annual_report",
                    form_family=FormFamily.ANNUAL_REPORT,
                    title="Annual report",
                    filing_date="2026-03-01",
                    period_end="2025-12-31",
                    language="en",
                    source_url=f"https://reports.example/{company.source_key}.html",
                    source_mime="text/html",
                )
            ]

    def web(request: httpx.Request) -> httpx.Response:
        key = request.url.path.strip("/").removesuffix(".html")
        return httpx.Response(200, headers={"Content-Type": "text/html"}, content=body[key])

    store = FilingsStore(tmp_path / "f.sqlite3")
    nothing = _Asked()
    for published in (("peer",), ("peer", "mine")):
        done = await sync_once(
            store=store,
            cas=ContentAddressedStore(tmp_path / "cas"),
            targets_client=_Hub(_company("mine", True), _company("peer", False)),  # type: ignore[arg-type]
            extractor_client=ExtractorClient.in_process(),
            config=SyncConfig(global_cap_bytes=30_000, peer_refresh_seconds=0.0),
            earnings_watch_adapter=_Reports(*published),  # type: ignore[arg-type]
            hkex_adapter=nothing,  # type: ignore[arg-type]
            esef_adapter=nothing,  # type: ignore[arg-type]
            asx_adapter=nothing,  # type: ignore[arg-type]
            download_transport=httpx.MockTransport(web),
            url_resolver=lambda host, port: ["93.184.216.34"],
            today=day(2026, 12, 22),
        )
        assert done.errors == []
    assert {d.source_key for d in store.list_documents({"mine", "peer"})} == {"mine"}
    store.close()


async def test_a_peers_report_is_a_link_until_someone_follows(tmp_path) -> None:
    from datetime import date as day

    from filings_library.adapters.__init__ import FilingCandidate
    from filings_library.cas import ContentAddressedStore
    from filings_library.extractor.app import ExtractorClient
    from filings_library.models import FormFamily, SourceAdapter

    address = "https://filings.xbrl.org/alpha/reports/alpha.html"

    class _Index:
        async def discover(self, company: CompanyTarget, *, today: Any = None) -> list[Any]:
            return [
                FilingCandidate(
                    source_key=company.source_key,
                    adapter=SourceAdapter.ESEF_XBRL,
                    external_id="LEI-2025-12-31",
                    form_type="ESEF-AR",
                    form_family=FormFamily.ANNUAL_REPORT,
                    title="Annual report 2025",
                    filing_date="2026-03-01",
                    period_end="2025-12-31",
                    language="en",
                    source_url=address,
                    source_mime="text/html",
                )
            ]

    fetched: list[str] = []

    def web(request: httpx.Request) -> httpx.Response:
        fetched.append(str(request.url))
        return httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"<p>Equity</p>")

    store = FilingsStore(tmp_path / "f.sqlite3")
    nothing = _Asked()
    seen = []
    for followed in (False, False, True, True):
        done = await sync_once(
            store=store,
            cas=ContentAddressedStore(tmp_path / "cas"),
            targets_client=_Hub(_company("alpha", followed)),  # type: ignore[arg-type]
            extractor_client=ExtractorClient.in_process(),
            config=SyncConfig(peer_refresh_seconds=0.0),
            earnings_watch_adapter=nothing,  # type: ignore[arg-type]
            hkex_adapter=nothing,  # type: ignore[arg-type]
            esef_adapter=_Index(),  # type: ignore[arg-type]
            asx_adapter=nothing,  # type: ignore[arg-type]
            download_transport=httpx.MockTransport(web),
            url_resolver=lambda host, port: ["93.184.216.34"],
            today=day(2026, 12, 22),
        )
        assert done.errors == []
        (document,) = store.list_documents({"alpha"})
        text = store.conn.execute("SELECT markdown FROM sections").fetchall()
        seen.append((document.document_id, document.converter_id, len(fetched), len(text)))
        if not followed:
            assert address in text[0]["markdown"]
    first = seen[0][0]
    assert [row[0] for row in seen] == [first] * 4, "what refers to the document stays valid"
    assert [row[1:] for row in seen[:2]] == [("report-link", 0, 1)] * 2
    assert [row[1:] for row in seen[2:]] == [("html-ixbrl", 1, 1)] * 2
    store.close()


# ---- exchange rates ----------------------------------------------------------------------------


def test_rates_load_when_the_job_names_its_companies(settings, monkeypatch) -> None:
    asked: list[str] = []

    class _Ticker:
        def __init__(self, symbol: str) -> None:
            asked.append(symbol)
            self.fast_info = {"lastPrice": 0.9}

    # The market extra is optional, so the module may be absent.
    monkeypatch.setitem(sys.modules, "yfinance", SimpleNamespace(Ticker=_Ticker))
    Catalogue(settings.db).put_source(source())
    monkeypatch.setattr(market_sync, "_sync_single_source", lambda *a, **k: {"status": "ok"})
    first = market_sync.sync_market_data(settings, source_keys=["alpha"])
    assert first["fx_synced"] == len(asked) > 0
    assert read_fx_rate(settings.market_db, "EUR", "USD") is not None
    # Known for today: not asked again by the next run of the same day.
    assert market_sync.sync_market_data(settings, source_keys=["alpha"])["fx_synced"] == 0


def test_replacing_undated_supplement_invalidates_bank_comparison(tmp_path):
    from filings_library.models import FormFamily

    settings = _with_peer(tmp_path)
    store = FilingsStore(settings.filings_data_dir / "filings.sqlite3")
    try:
        original = store.get_document("doc-acme-10k")
        report = original.model_copy(
            update=dict(
                document_id="supplement",
                external_id="supplement",
                fiscal_period=None,
                filing_date="undated",
                form_family=FormFamily.FINANCIAL_STATEMENTS,
            )
        )
        store.upsert_document(report)
        write_bank_snapshot(store, "acme", _bank("acme", "2025-12-31"))
        assert not stale_bank_snapshots(store, ["acme"])
        store.replace_sections("supplement", store.get_sections("doc-acme-10k"))
        assert stale_bank_snapshots(store, ["acme"]) == ["acme"]
    finally:
        store.close()


def test_refreshing_facts_or_company_metadata_expires_the_bank_line(tmp_path):
    store = FilingsStore(tmp_path / "filings.sqlite3")
    try:
        company = CompanyTarget(source_key="demo", ticker="DEMO", name="Example")
        store.upsert_company(company)
        store.upsert_company_facts("demo", 123, "a" * 64)

        def snapshot():
            write_bank_snapshot(store, "demo", _bank("demo", "2025-12-31"))
            assert stale_bank_snapshots(store, ["demo"]) == []

        snapshot()
        store.upsert_company_facts("demo", 123, "b" * 64)
        assert stale_bank_snapshots(store, ["demo"]) == ["demo"]
        snapshot()
        store.upsert_company(company.model_copy(update={"fy_end_month": 6}))
        assert stale_bank_snapshots(store, ["demo"]) == ["demo"]
        snapshot()
        store.conn.execute(
            "INSERT INTO financial_mappings(source_key,source_kind,template_kind,mapping_json,updated_at) VALUES('demo','databook_xlsx','bank','{}','2025-01-01')"
        )
        assert stale_bank_snapshots(store, ["demo"]) == ["demo"]
    finally:
        store.close()
