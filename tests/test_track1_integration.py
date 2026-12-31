"""Integration tests for Track 1 cross-slice wiring in worker.py and connections.py."""

from __future__ import annotations

import io
import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import openpyxl
import pytest

from earnings_watch.connections import create_app
from earnings_watch.model.sources import FetchStrategy, PeriodScheme, Source
from earnings_watch.peers import sync_group
from earnings_watch.settings import Settings
from earnings_watch.store.database import Catalogue, add_person, initialize, sync_holdings
from earnings_watch.store.market import init_market_db
from filings_library.bank_snapshot import write_bank_snapshot
from filings_library.cas import ContentAddressedStore
from filings_library.models import CompanyTarget
from filings_library.store import FilingsStore
from filings_library.transcribe import ParakeetProvenance, UnsupportedHlsStreamError
from filings_library.webcast import ResolvedWebcastAudio
from filings_library.worker import (
    SyncConfig,
    SyncResult,
    _drain_audio_transcriptions,
    _refresh_bank_snapshot,
)


def _dummy_parakeet_json() -> bytes:
    return json.dumps(
        {
            "segments": [
                {"start": 0.0, "end": 5.0, "text": "Welcome to the quarterly earnings call."}
            ]
        }
    ).encode("utf-8")


@pytest.mark.asyncio
async def test_direct_audio_production_branch_avoids_audio_wav_filename_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a direct-audio URL ends in /audio.wav, worker writes input.media -> audio.wav."""
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path / "cas")
    store.upsert_company(
        CompanyTarget(
            source_key="alpha-bank",
            name="Alpha Bank",
            ticker="ALPH",
            exchange="XNYS",
        )
    )
    store.enqueue_job(
        kind="audio_transcribe",
        payload={
            "source_key": "alpha-bank",
            "external_id": "call-2026q1",
            "source_url": "https://cdn.example.com/calls/audio.wav",
            "title": "Q1 2026 Earnings Call",
            "filing_date": "2026-04-20",
            "period_end": "2026-03-31",
        },
    )

    seen_paths: list[tuple[Path, Path]] = []

    async def fake_normalize_audio(raw_path: Path, wav_path: Path, **kwargs: Any) -> None:
        seen_paths.append((raw_path, wav_path))
        assert raw_path != wav_path
        assert raw_path.name == "input.media"
        assert wav_path.name == "audio.wav"
        assert raw_path.read_bytes() == b"RIFF-fake-wav-payload"
        wav_path.write_bytes(b"RIFF" + b"\x00" * 64)

    async def fake_run_parakeet(
        wav_path: Path, out_json: Path, *, command: Any
    ) -> ParakeetProvenance:
        assert wav_path.name == "audio.wav"
        out_json.write_bytes(_dummy_parakeet_json())
        return ParakeetProvenance(
            engine_version="parakeet-test-1",
            model_sha256="a" * 64,
            threads=4,
            source_revision="rev1",
        )

    monkeypatch.setattr("filings_library.worker.normalize_audio_to_wav", fake_normalize_audio)
    monkeypatch.setattr("filings_library.worker.run_remote_parakeet", fake_run_parakeet)

    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            content=b"RIFF-fake-wav-payload",
            headers={"content-type": "audio/wav"},
        )
    )
    cfg = SyncConfig(parakeet_ssh_config="/tmp/fake-ssh-config")
    result = SyncResult()
    try:
        await _drain_audio_transcriptions(
            store=store,
            cas=cas,
            cfg=cfg,
            result=result,
            download_transport=transport,
            url_resolver=lambda host, port: ["93.184.216.34"],
            transcriber=None,
            followed={"alpha-bank"},
            today=date(2026, 4, 21),
        )
    finally:
        store.close()

    assert len(seen_paths) == 1
    assert result.transcriptions_completed == 1
    assert result.errors == []


@pytest.mark.asyncio
async def test_webcast_non_hls_production_branch_downloads_and_uses_file_only_normalizer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolved non-HLS webcast downloads via _download_bytes -> input.media -> normalize_audio_to_wav."""
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path / "cas")
    store.upsert_company(
        CompanyTarget(
            source_key="beta-corp",
            name="Beta Corp",
            ticker="BETA",
            exchange="XNYS",
        )
    )
    store.enqueue_job(
        kind="audio_transcribe",
        payload={
            "source_key": "beta-corp",
            "external_id": "webcast-2026q1",
            "source_url": "https://events.q4inc.com/attendee/123456",
            "title": "Webcast",
            "filing_date": "2026-04-20",
            "period_end": "2026-03-31",
        },
    )

    async def fake_resolve_webcast(*args: Any, **kwargs: Any) -> ResolvedWebcastAudio:
        return ResolvedWebcastAudio(
            media_url="https://media.example.com/archive/audio.wav",
            is_hls=False,
            title="Beta Corp Q1 Call",
            vendor="q4",
        )

    stream_called = False

    async def fail_stream(*args: Any, **kwargs: Any) -> None:
        nonlocal stream_called
        stream_called = True
        raise AssertionError("normalize_stream_to_wav must not be called for non-HLS media")

    normalized: list[tuple[Path, Path]] = []

    async def fake_normalize_audio(raw_path: Path, wav_path: Path, **kwargs: Any) -> None:
        normalized.append((raw_path, wav_path))
        assert raw_path != wav_path
        assert raw_path.name == "input.media"
        assert raw_path.read_bytes() == b"direct-media-bytes"
        wav_path.write_bytes(b"RIFF" + b"\x00" * 64)

    async def fake_run_parakeet(
        wav_path: Path, out_json: Path, *, command: Any
    ) -> ParakeetProvenance:
        out_json.write_bytes(_dummy_parakeet_json())
        return ParakeetProvenance(
            engine_version="parakeet-test-1",
            model_sha256="b" * 64,
            threads=4,
            source_revision="rev1",
        )

    monkeypatch.setattr("filings_library.worker.resolve_webcast_audio", fake_resolve_webcast)
    monkeypatch.setattr("filings_library.worker.normalize_stream_to_wav", fail_stream)
    monkeypatch.setattr("filings_library.worker.normalize_audio_to_wav", fake_normalize_audio)
    monkeypatch.setattr("filings_library.worker.run_remote_parakeet", fake_run_parakeet)

    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            content=b"direct-media-bytes",
            headers={"content-type": "audio/mpeg"},
        )
    )
    cfg = SyncConfig(parakeet_ssh_config="/tmp/fake-ssh-config", enable_webcast_asr=True)
    result = SyncResult()
    try:
        await _drain_audio_transcriptions(
            store=store,
            cas=cas,
            cfg=cfg,
            result=result,
            download_transport=transport,
            url_resolver=lambda host, port: ["93.184.216.34"],
            transcriber=None,
            followed={"beta-corp"},
            today=date(2026, 4, 21),
        )
    finally:
        store.close()

    assert not stream_called
    assert len(normalized) == 1
    assert result.transcriptions_completed == 1
    assert result.errors == []


@pytest.mark.asyncio
async def test_unsupported_hls_stream_error_completes_job_without_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """UnsupportedHlsStreamError retires the ASR job cleanly instead of burning retries."""
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path / "cas")
    store.upsert_company(
        CompanyTarget(
            source_key="gamma-corp",
            name="Gamma Corp",
            ticker="GAMA",
            exchange="XNYS",
        )
    )
    job_id = store.enqueue_job(
        kind="audio_transcribe",
        payload={
            "source_key": "gamma-corp",
            "external_id": "webcast-hls-1",
            "source_url": "https://events.q4inc.com/attendee/987654",
            "title": "Gamma Webcast",
            "filing_date": "2026-04-20",
            "period_end": "2026-03-31",
        },
    )

    async def fake_resolve_webcast(*args: Any, **kwargs: Any) -> ResolvedWebcastAudio:
        return ResolvedWebcastAudio(
            media_url="https://stream.example.com/live/playlist.m3u8",
            is_hls=True,
            title="Gamma Live",
            vendor="q4",
        )

    async def fake_stream_unsupported(*args: Any, **kwargs: Any) -> None:
        raise UnsupportedHlsStreamError("live/non-VOD playlist")

    monkeypatch.setattr("filings_library.worker.resolve_webcast_audio", fake_resolve_webcast)
    monkeypatch.setattr("filings_library.worker.normalize_stream_to_wav", fake_stream_unsupported)

    cfg = SyncConfig(parakeet_ssh_config="/tmp/fake-ssh-config", enable_webcast_asr=True)
    result = SyncResult()
    try:
        await _drain_audio_transcriptions(
            store=store,
            cas=cas,
            cfg=cfg,
            result=result,
            download_transport=None,
            url_resolver=lambda host, port: ["93.184.216.34"],
            transcriber=None,
            followed={"gamma-corp"},
            today=date(2026, 4, 21),
        )
        row = store.conn.execute(
            "SELECT status, attempts, last_error FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
    finally:
        store.close()

    assert row is not None
    assert row["status"] == "done"
    assert int(row["attempts"]) == 1
    assert "UnsupportedHlsStreamError" in str(row["last_error"])
    assert result.errors == []
    assert result.transcriptions_completed == 0


def test_worker_refresh_bank_snapshot_records_error_without_poisoning_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_refresh_bank_snapshot uses strict refresh_bank_snapshot and does not write bank=null on failure."""
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path / "cas")
    store.upsert_company(
        CompanyTarget(
            source_key="delta-bank",
            name="Delta Bank",
            ticker="DLTB",
            exchange="XNYS",
        )
    )
    # Record a company_facts row pointing to a missing CAS blob so statements_sync is degraded.
    store.upsert_company_facts("delta-bank", 999999, "f" * 64)

    result = SyncResult()
    try:
        _refresh_bank_snapshot(store, cas, "delta-bank", result)
        raw_meta = store.get_meta("bank_snapshot:delta-bank")
    finally:
        store.close()

    assert raw_meta is None
    assert any("delta-bank/bank_snapshot:" in err for err in result.errors)


def _sample_bank_line(source_key: str, period_end: str) -> dict[str, Any]:
    return {
        "source_key": source_key,
        "ticker": source_key.upper(),
        "name": f"{source_key.title()} Bank",
        "warnings": [],
        "inputs": {
            "template": "bank",
            "currency": "USD",
            "bs_period": "FY2025",
            "bs_period_end": period_end,
            "tangible_book_value": 10_000.0,
            "book_value": 11_000.0,
            "ordinary_net_income": 1_200.0,
            "ordinary_income_period_end": period_end,
            "opening_tbv_date": str(int(period_end[:4]) - 1) + period_end[4:],
            "avg_rotbv_pct": 12.0,
            "rotbv_basis": "avg",
            "net_income_period": "FY",
            "cost_to_income_pct": 48.0,
        },
    }


@pytest.mark.asyncio
async def test_api_bank_comps_and_xlsx_propagate_scope_split_incomplete_warnings(
    tmp_path: Path,
) -> None:
    """/api/banks/comps and /api/banks/comps/export/xlsx propagate incomplete_followed/peers/keys."""
    settings = Settings(
        data_dir=tmp_path,
        directory_required=False,
        filings_data_dir=tmp_path / "filings",
    )
    initialize(settings.db)
    init_market_db(settings.market_db)
    add_person(settings.db, "alice")

    cat = Catalogue(settings.db)
    for key, ticker, isin, cik in (
        ("good-followed", "GFBK", "US0000000001", 100001),
        ("bad-followed", "BFBK", "US0000000002", 100002),
        ("bad-peer", "BPBK", "US0000000003", 100003),
    ):
        cat.put_source(
            Source(
                key=key,
                issuer=key,
                ticker=ticker,
                exchange="XNYS",
                name=f"{key.title()} Bank",
                isin=isin,
                sec_cik=cik,
                calendar_url=f"https://ir.example.com/{key}",
                fetch=FetchStrategy.PLAIN,
                period_scheme=PeriodScheme.CALENDAR_Q,
                fy_end_month=12,
            )
        )
    sync_group(
        cat,
        "eu-banks",
        {"sources": [{"key": "good-followed"}, {"key": "bad-followed"}, {"key": "bad-peer"}]},
    )
    sync_holdings(
        settings.db,
        "alice",
        "portfolio",
        [
            {"ticker": "GFBK", "exchange": ""},
            {"ticker": "BFBK", "exchange": ""},
        ],
    )

    recent = (date.today() - timedelta(days=90)).isoformat()
    settings.filings_data_dir.mkdir(parents=True, exist_ok=True)
    store = FilingsStore(settings.filings_data_dir / "filings.sqlite3")
    for key, ticker in (
        ("good-followed", "GFBK"),
        ("bad-followed", "BFBK"),
        ("bad-peer", "BPBK"),
    ):
        store.upsert_company(
            CompanyTarget(
                source_key=key, name=f"{key.title()} Bank", ticker=ticker, exchange="XNYS"
            )
        )
    write_bank_snapshot(store, "good-followed", _sample_bank_line("good-followed", recent))
    # Give bad-followed and bad-peer missing CAS facts so compute_bank_line_sync marks them incomplete.
    for key, cik in (("bad-followed", 100002), ("bad-peer", 100003)):
        store.upsert_company_facts(key, cik, "e" * 64)
    store.close()

    class _Auth:
        def identity(self, request: Any) -> dict[str, str]:
            return {"sub": "alice", "name": "Alice"}

        def suite(self, request: Any) -> Any:
            return None

        def routes(self, prefix: str = "/connections") -> list[Any]:
            return []

        def middleware(self, app: Any) -> Any:
            return app

        def origin_ok(self, request: Any) -> bool:
            return True

    app = create_app(settings, "gateway", auth=_Auth())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        comps_resp = await client.get("/api/banks/comps")
        xlsx_all_resp = await client.get("/api/banks/comps/export/xlsx")
        xlsx_fol_resp = await client.get("/api/banks/comps/export/xlsx?scope=followed")

    assert comps_resp.status_code == 200
    comps = comps_resp.json()
    assert [b["source_key"] for b in comps["banks"]] == ["good-followed"]
    assert comps["incomplete_followed"] == ["bad-followed"]
    assert comps["incomplete_peers"] == ["bad-peer"]
    assert comps["incomplete_keys"] == ["bad-followed", "bad-peer"]

    assert xlsx_all_resp.status_code == 200
    wb_all = openpyxl.load_workbook(io.BytesIO(xlsx_all_resp.content))
    checks_all = [[cell.value for cell in row] for row in wb_all["Checks"].iter_rows()]
    coverage_all = [r for r in checks_all if r and r[0] == "COVERAGE"]
    assert len(coverage_all) == 1
    assert "bad-followed" in str(coverage_all[0][2])
    assert "bad-peer" in str(coverage_all[0][2])

    assert xlsx_fol_resp.status_code == 200
    wb_fol = openpyxl.load_workbook(io.BytesIO(xlsx_fol_resp.content))
    checks_fol = [[cell.value for cell in row] for row in wb_fol["Checks"].iter_rows()]
    coverage_fol = [r for r in checks_fol if r and r[0] == "COVERAGE"]
    assert len(coverage_fol) == 1
    assert "bad-followed" in str(coverage_fol[0][2])
    assert "bad-peer" not in str(coverage_fol[0][2])


@pytest.mark.asyncio
async def test_transient_hls_errors_retry_instead_of_retiring_asr_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transient HTTP 503 and ReadTimeout during HLS staging fail/retry, not retire as done."""
    from filings_library.transcribe import TranscriptionError, normalize_stream_to_wav

    def handler_503(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    with pytest.raises(TranscriptionError) as exc_503:
        await normalize_stream_to_wav(
            "https://media.example.com/call/playlist.m3u8",
            tmp_path / "out.wav",
            transport=httpx.MockTransport(handler_503),
            resolver=lambda h, port: ["93.184.216.34"],
        )
    assert not isinstance(exc_503.value, UnsupportedHlsStreamError)

    def handler_timeout(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    with pytest.raises(TranscriptionError) as exc_to:
        await normalize_stream_to_wav(
            "https://media.example.com/call/playlist.m3u8",
            tmp_path / "out.wav",
            transport=httpx.MockTransport(handler_timeout),
            resolver=lambda h, port: ["93.184.216.34"],
        )
    assert not isinstance(exc_to.value, UnsupportedHlsStreamError)

    # End-to-end through _drain_audio_transcriptions: job must stay retryable ('pending'), not 'done'.
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path / "cas")
    store.upsert_company(
        CompanyTarget(source_key="delta-corp", name="Delta Corp", ticker="DLTA", exchange="XNYS")
    )
    job_id = store.enqueue_job(
        kind="audio_transcribe",
        payload={
            "source_key": "delta-corp",
            "external_id": "webcast-503",
            "source_url": "https://events.q4inc.com/attendee/555555",
            "title": "Delta Q1 Call",
            "filing_date": "2026-04-20",
            "period_end": "2026-03-31",
        },
    )

    async def fake_resolve(*args: Any, **kwargs: Any) -> ResolvedWebcastAudio:
        return ResolvedWebcastAudio(
            vendor="q4",
            media_url="https://media.example.com/call/playlist.m3u8",
            title="Delta Q1 Call",
            is_hls=True,
        )

    monkeypatch.setattr("filings_library.worker.resolve_webcast_audio", fake_resolve)
    result = SyncResult()
    try:
        await _drain_audio_transcriptions(
            store=store,
            cas=cas,
            cfg=SyncConfig(
                parakeet_ssh_config="/tmp/fake-ssh-config",
                enable_webcast_asr=True,
                max_transcriptions_per_sync=1,
            ),
            result=result,
            download_transport=httpx.MockTransport(handler_503),
            url_resolver=lambda h, port: ["93.184.216.34"],
            transcriber=None,
            followed={"delta-corp"},
            today=date(2026, 4, 21),
        )
        row = store.conn.execute(
            "SELECT status, attempts, last_error FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
    finally:
        store.close()

    assert row is not None
    assert row["status"] == "pending"
    assert int(row["attempts"]) == 1
    assert "503" in str(row["last_error"])
    assert len(result.errors) == 1


@pytest.mark.asyncio
async def test_transient_dns_eai_again_retries_hls_job_instead_of_retiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Temporary DNS EAI_AGAIN retries once per sync under production defaults and scrubs signed URLs."""
    import socket

    from filings_library.transcribe import TranscriptionError, normalize_stream_to_wav

    signed_url = "https://media.example.com/call/playlist.m3u8?signature=example-only&token=secret"

    def _dns_eai_again(host: str, port: int) -> list[str]:
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    with pytest.raises(TranscriptionError) as exc_info:
        await normalize_stream_to_wav(
            signed_url,
            tmp_path / "out.wav",
            resolver=_dns_eai_again,
        )
    assert not isinstance(exc_info.value, UnsupportedHlsStreamError)
    assert "signature=example-only" not in str(exc_info.value)
    assert "token=secret" not in str(exc_info.value)
    assert "media.example.com" in str(exc_info.value)

    # HTTP 403, HTTP 503, and ReadTimeout diagnostics must also omit signed query strings.
    with pytest.raises(UnsupportedHlsStreamError) as exc_403:
        await normalize_stream_to_wav(
            signed_url,
            tmp_path / "out403.wav",
            transport=httpx.MockTransport(lambda _r: httpx.Response(403, text="Forbidden")),
            resolver=lambda _h, _p: ["93.184.216.34"],
        )
    assert "403" in str(exc_403.value) and "media.example.com" in str(exc_403.value)
    assert "signature=example-only" not in str(exc_403.value)

    with pytest.raises(TranscriptionError) as exc_503:
        await normalize_stream_to_wav(
            signed_url,
            tmp_path / "out503.wav",
            transport=httpx.MockTransport(lambda _r: httpx.Response(503, text="Unavailable")),
            resolver=lambda _h, _p: ["93.184.216.34"],
        )
    assert not isinstance(exc_503.value, UnsupportedHlsStreamError)
    assert "503" in str(exc_503.value) and "media.example.com" in str(exc_503.value)
    assert "signature=example-only" not in str(exc_503.value)

    def _raise_url_leak_timeout(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timed out reading {req.url}")

    with pytest.raises(TranscriptionError) as exc_to:
        await normalize_stream_to_wav(
            signed_url,
            tmp_path / "outto.wav",
            transport=httpx.MockTransport(_raise_url_leak_timeout),
            resolver=lambda _h, _p: ["93.184.216.34"],
        )
    assert "ReadTimeout" in str(exc_to.value) and "media.example.com" in str(exc_to.value)
    assert "signature=example-only" not in str(exc_to.value)

    # Also verify default socket.getaddrinfo EAI_AGAIN path raises retryable TranscriptionError.
    def _fake_getaddrinfo(*args: Any, **kwargs: Any) -> Any:
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    monkeypatch.setattr("filings_library.url_safety.socket.getaddrinfo", _fake_getaddrinfo)
    with pytest.raises(TranscriptionError) as exc_default:
        await normalize_stream_to_wav(
            signed_url,
            tmp_path / "out2.wav",
        )
    assert not isinstance(exc_default.value, UnsupportedHlsStreamError)
    assert "signature=example-only" not in str(exc_default.value)

    # Permanent private-IP rejection still raises UnsupportedHlsStreamError.
    with pytest.raises(UnsupportedHlsStreamError):
        await normalize_stream_to_wav(
            signed_url,
            tmp_path / "out3.wav",
            resolver=lambda _h, _p: ["127.0.0.1"],
        )

    # End-to-end through _drain_audio_transcriptions using production default max_transcriptions_per_sync (5):
    # a transient DNS failure must burn only 1 attempt per sync (status='pending'), never exhaust retries to 'dead',
    # and neither jobs.last_error nor result.errors may contain the signed query string.
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path / "cas")
    store.upsert_company(
        CompanyTarget(source_key="dns-corp", name="DNS Corp", ticker="DNSC", exchange="XNYS")
    )
    job_id = store.enqueue_job(
        kind="audio_transcribe",
        payload={
            "source_key": "dns-corp",
            "external_id": "webcast-dns",
            "source_url": "https://events.q4inc.com/attendee/777777",
            "title": "DNS Corp Call",
            "filing_date": "2026-04-20",
            "period_end": "2026-03-31",
        },
    )
    job_403_id = store.enqueue_job(
        kind="audio_transcribe",
        payload={
            "source_key": "dns-corp",
            "external_id": "webcast-403",
            "source_url": "https://events.q4inc.com/attendee/888888",
            "title": "DNS Corp 403 Call",
            "filing_date": "2026-04-19",
            "period_end": "2026-03-31",
        },
    )

    async def fake_resolve(source_url: str, *args: Any, **kwargs: Any) -> ResolvedWebcastAudio:
        if "888888" in source_url:
            return ResolvedWebcastAudio(
                vendor="q4",
                media_url="https://forbidden.example.com/call/playlist.m3u8?signature=example-only",
                title="DNS Corp 403 Call",
                is_hls=True,
            )
        return ResolvedWebcastAudio(
            vendor="q4",
            media_url=signed_url,
            title="DNS Corp Call",
            is_hls=True,
        )

    def _split_resolver(host: str, port: int) -> list[str]:
        if host == "media.example.com":
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        return ["93.184.216.34"]

    monkeypatch.setattr("filings_library.worker.resolve_webcast_audio", fake_resolve)
    result = SyncResult()
    default_cfg = SyncConfig(
        parakeet_ssh_config="/tmp/fake-ssh-config",
        enable_webcast_asr=True,
    )
    assert default_cfg.max_transcriptions_per_sync == 5
    try:
        await _drain_audio_transcriptions(
            store=store,
            cas=cas,
            cfg=default_cfg,
            result=result,
            download_transport=httpx.MockTransport(
                lambda _r: httpx.Response(403, text="Forbidden")
            ),
            url_resolver=_split_resolver,
            transcriber=None,
            followed={"dns-corp"},
            today=date(2026, 4, 21),
        )
        row = store.conn.execute(
            "SELECT status, attempts, last_error FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        row_403 = store.conn.execute(
            "SELECT status, attempts, last_error FROM jobs WHERE id = ?",
            (job_403_id,),
        ).fetchone()
    finally:
        store.close()

    assert row is not None
    assert row["status"] == "pending"
    assert int(row["attempts"]) == 1
    assert "DNS" in str(row["last_error"])
    assert "media.example.com" in str(row["last_error"])
    assert "signature=example-only" not in str(row["last_error"])
    assert "token=secret" not in str(row["last_error"])
    assert len(result.errors) == 1
    assert "signature=example-only" not in result.errors[0]
    assert "token=secret" not in result.errors[0]

    assert row_403 is not None
    assert row_403["status"] == "done"
    assert "403" in str(row_403["last_error"])
    assert "forbidden.example.com" in str(row_403["last_error"])
    assert "signature=example-only" not in str(row_403["last_error"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_name", "expected_tokens"),
    [
        ("http_403", ("403", "HTTPStatusError")),
        ("http_503", ("503", "HTTPStatusError")),
        ("read_timeout", ("ReadTimeout",)),
        ("redirect_exhaustion", ("ValueError",)),
    ],
)
async def test_non_hls_webcast_download_errors_scrub_signed_media_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    expected_tokens: tuple[str, ...],
) -> None:
    """Non-HLS resolved webcast download errors preserve host/status/class and scrub signed URLs."""
    signed_wav_url = "https://media.example.com/audio/call.wav?signature=example-only&token=secret"

    def _handler(request: httpx.Request) -> httpx.Response:
        if case_name == "http_403":
            return httpx.Response(403, text="Forbidden", request=request)
        if case_name == "http_503":
            return httpx.Response(503, text="Unavailable", request=request)
        if case_name == "read_timeout":
            raise httpx.ReadTimeout(f"timed out reading {request.url}")
        if case_name == "redirect_exhaustion":
            return httpx.Response(302, headers={"location": signed_wav_url}, request=request)
        raise AssertionError(f"unexpected case {case_name}")

    async def fake_resolve(*args: Any, **kwargs: Any) -> ResolvedWebcastAudio:
        return ResolvedWebcastAudio(
            vendor="q4",
            media_url=signed_wav_url,
            title="Signed WAV Call",
            is_hls=False,
        )

    monkeypatch.setattr("filings_library.worker.resolve_webcast_audio", fake_resolve)

    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path / "cas")
    store.upsert_company(
        CompanyTarget(source_key="wav-corp", name="WAV Corp", ticker="WAVC", exchange="XNYS")
    )
    job_id = store.enqueue_job(
        kind="audio_transcribe",
        payload={
            "source_key": "wav-corp",
            "external_id": f"webcast-wav-{case_name}",
            "source_url": "https://events.q4inc.com/attendee/999999",
            "title": "Signed WAV Call",
            "filing_date": "2026-04-20",
            "period_end": "2026-03-31",
        },
    )
    result = SyncResult()
    try:
        await _drain_audio_transcriptions(
            store=store,
            cas=cas,
            cfg=SyncConfig(
                parakeet_ssh_config="/tmp/fake-ssh-config",
                enable_webcast_asr=True,
            ),
            result=result,
            download_transport=httpx.MockTransport(_handler),
            url_resolver=lambda _h, _p: ["93.184.216.34"],
            transcriber=None,
            followed={"wav-corp"},
            today=date(2026, 4, 21),
        )
        row = store.conn.execute(
            "SELECT status, attempts, last_error FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
    finally:
        store.close()

    assert row is not None
    assert row["status"] == "pending"
    assert int(row["attempts"]) == 1
    last_error = str(row["last_error"])
    assert len(result.errors) == 1
    cli_error = result.errors[0]
    for diag in (last_error, cli_error):
        assert "media.example.com" in diag
        assert "signature=example-only" not in diag
        assert "token=secret" not in diag
        for tok in expected_tokens:
            assert tok in diag


def test_quota_rollback_leaves_zero_orphan_cas_bytes(tmp_path: Path) -> None:
    """Deferred cas_blobs writes leave cas.total_bytes() untouched on _QuotaRollback."""
    import hashlib

    from filings_library.models import DocumentRecord, ExtractedSection, FormFamily, SourceAdapter
    from filings_library.worker import _admit_and_persist_document, _QuotaRollback

    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path / "cas")
    store.upsert_company(
        CompanyTarget(source_key="epsilon", name="Epsilon Corp", ticker="EPSI", exchange="XNYS")
    )
    raw = b"X" * 2000
    md = b"# Rejected filing"
    rec = DocumentRecord(
        document_id="doc-rejected-cas",
        source_key="epsilon",
        adapter=SourceAdapter.SEC_EDGAR,
        external_id="ext-rej-1",
        form_type="10-K",
        form_family=FormFamily.ANNUAL_REPORT,
        title="10-K",
        filing_date="2026-03-01",
        period_end="2025-12-31",
        language="en",
        source_url="https://www.sec.gov/Archives/edgar/data/1/10k.htm",
        source_sha256=hashlib.sha256(raw).hexdigest(),
        source_mime="text/html",
        source_bytes=len(raw),
        refetchable=True,
        is_amendment=False,
        supersedes_document_id=None,
        converter_id="html",
        converter_version="1.0",
        markdown_sha256=hashlib.sha256(md).hexdigest(),
        page_count=1,
    )
    try:
        with pytest.raises(_QuotaRollback):
            _admit_and_persist_document(
                store=store,
                cas=cas,
                doc_record=rec,
                sections=[
                    ExtractedSection(
                        locator="s:0",
                        title="10-K",
                        ordinal=0,
                        markdown="# Rejected filing",
                        ocr_used=False,
                    )
                ],
                artifacts=[],
                cfg=SyncConfig(per_issuer_cap_bytes=500),
                global_cap_bytes=10_000_000,
                ref_date=date(2026, 4, 1),
                cas_blobs=(raw, md),
            )
        assert cas.total_bytes() == 0
        assert store.count_documents_for_issuer("epsilon") == 0
    finally:
        store.close()
