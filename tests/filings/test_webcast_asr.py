"""Unit tests for allowlisted webcast audio resolvers, busy-retry, and worker integration."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

from filings_library.cas import ContentAddressedStore
from filings_library.extractor.app import ExtractorClient
from filings_library.models import FormFamily
from filings_library.store import FilingsStore
from filings_library.targets_client import LibraryTargetsClient
from filings_library.transcribe import (
    ASR_FORM_TYPE,
    TranscriptionBusyError,
    TranscriptSegment,
    run_remote_parakeet,
    segments_to_extracted_document,
)
from filings_library.webcast import (
    WebcastCaptchaRequiredError,
    WebcastNotReadyError,
    is_resolvable_webcast_url,
    resolve_webcast_audio,
)
from filings_library.worker import SyncConfig, sync_once


def _public_resolver(_h: str, _p: int) -> list[str]:
    return ["93.184.216.34"]


_PUBLIC_RESOLVER = _public_resolver


def test_is_resolvable_webcast_url_allowlist() -> None:
    assert is_resolvable_webcast_url("https://edge.media-server.com/mmc/p/abc12345")
    assert is_resolvable_webcast_url("https://edge.media-server.com/mmc/p/abc12345/")
    assert is_resolvable_webcast_url("https://events.q4inc.com/attendee/123456789")
    assert not is_resolvable_webcast_url("http://edge.media-server.com/mmc/p/abc12345")
    assert not is_resolvable_webcast_url("https://www.youtube.com/watch?v=12345")
    assert not is_resolvable_webcast_url("https://evil.example.com/mmc/p/abc12345")


@pytest.mark.asyncio
async def test_resolve_media_server_guestbook_and_hls_url() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.method == "GET" and request.url.path == "/mmc/p/exhash01":
            return httpx.Response(
                200,
                text="<script>MMC.player.Env.VERSIONTIME = '1793892791';</script>",
            )
        if "/load_content/true/html5/true/" in request.url.path:
            body = request.content.decode("utf-8", errors="ignore")
            if "user_data[email]" not in body:
                return httpx.Response(
                    200,
                    json={
                        "authentication_required": True,
                        "captcha_challenge_url": None,
                        "player_view_id": "pv-123",
                        "language": "en",
                        "design": {
                            "content_containers": [
                                {
                                    "fields": [
                                        {
                                            "data_name": "firstname",
                                            "type": "text",
                                            "mandatory": True,
                                        },
                                        {
                                            "data_name": "lastname",
                                            "type": "text",
                                            "mandatory": True,
                                        },
                                        {"data_name": "email", "type": "email", "mandatory": True},
                                        {
                                            "data_name": "submit",
                                            "type": "submit",
                                            "mandatory": True,
                                        },
                                    ]
                                }
                            ]
                        },
                    },
                )
            assert "research@example.net" in body
            return httpx.Response(
                200,
                json={
                    "authentication_required": False,
                    "player_view_id": "pv-123",
                    "language": "en",
                    "default_title": "Q3 2026 Example Corp Earnings Call",
                    "playlists": [{"hash": "pl01", "items": [{"hash": "it01"}]}],
                },
            )
        if "/bw/2000/i/it01/pl/pl01/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "item": {
                        "title": "Q3 2026 Example Corp Earnings Call",
                        "mode": "ondemand",
                        "clip": {
                            "master_path": "https://media.example.net/abc/audio_part1.m3u8",
                        },
                    }
                },
            )
        return httpx.Response(404)

    resolved = await resolve_webcast_audio(
        "https://edge.media-server.com/mmc/p/exhash01",
        transport=httpx.MockTransport(handler),
        resolver=_PUBLIC_RESOLVER,
        guestbook_email="research@example.net",
    )
    assert resolved.vendor == "media_server"
    assert resolved.media_url == "https://media.example.net/abc/audio_part1.m3u8"
    assert resolved.is_hls is True
    assert resolved.title == "Q3 2026 Example Corp Earnings Call"
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_resolve_media_server_guestbook_multivalues_dropdown() -> None:
    submitted_bodies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/mmc/p/exdrop01":
            return httpx.Response(200, text="MMC.player.Env.VERSIONTIME = '1793892791';")
        if "/load_content/true/html5/true/" in request.url.path:
            body = request.content.decode("utf-8", errors="ignore")
            if "user_data[email]" not in body:
                return httpx.Response(
                    200,
                    json={
                        "authentication_required": True,
                        "captcha_challenge_url": None,
                        "player_view_id": "pv-drop",
                        "language": "en",
                        "design": {
                            "content_containers": [
                                {
                                    "fields": [
                                        {"data_name": "email", "type": "email", "mandatory": True},
                                        {
                                            "data_name": "custom_2",
                                            "type": "dropdown",
                                            "mandatory": True,
                                            "value_parameters": [],
                                            "multiValues": [
                                                {"value": 1, "label": ["Sell-side analyst"]},
                                                {"value": 4, "label": ["Individual investor"]},
                                                {"value": 6, "label": ["Other"]},
                                            ],
                                        },
                                    ]
                                }
                            ]
                        },
                    },
                )
            submitted_bodies.append(body)
            return httpx.Response(
                200,
                json={
                    "authentication_required": False,
                    "player_view_id": "pv-drop",
                    "language": "en",
                    "playlists": [{"hash": "pl02", "items": [{"hash": "it02"}]}],
                },
            )
        if "/bw/2000/i/it02/pl/pl02/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "item": {
                        "title": "9M 2026 Example Bank Earnings Call",
                        "mode": "ondemand",
                        "clip": {
                            "master_path": "https://media.example.net/bank/mmccon_hls_.m3u8",
                        },
                    }
                },
            )
        return httpx.Response(404)

    resolved = await resolve_webcast_audio(
        "https://edge.media-server.com/mmc/p/exdrop01",
        transport=httpx.MockTransport(handler),
        resolver=_PUBLIC_RESOLVER,
        guestbook_email="research@example.net",
    )
    assert resolved.media_url == "https://media.example.net/bank/mmccon_hls_.m3u8"
    assert len(submitted_bodies) == 1
    assert 'name="user_data[custom_2]"' in submitted_bodies[0]
    assert "\r\n\r\n4\r\n" in submitted_bodies[0]


@pytest.mark.asyncio
async def test_resolve_media_server_refuses_captcha() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="MMC.player.Env.VERSIONTIME = '1793892791';")
        return httpx.Response(
            200,
            json={
                "authentication_required": True,
                "captcha_challenge_url": "https://edge.media-server.com/altcha/challenge",
            },
        )

    with pytest.raises(WebcastCaptchaRequiredError):
        await resolve_webcast_audio(
            "https://edge.media-server.com/mmc/p/exhash02",
            transport=httpx.MockTransport(handler),
            resolver=_PUBLIC_RESOLVER,
        )


@pytest.mark.asyncio
async def test_resolve_q4_prefers_audio_recording() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://attendees.events.q4inc.com/rest/v1/event/790745385"
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "title": "Example Corp Q4 Earnings Call",
                    "status": "ENDED",
                    "customRecordings": [
                        {
                            "name": "https://media.example.net/example/video.mp4",
                            "assetType": "VIDEO",
                            "duration": 3300.0,
                        },
                        {
                            "name": "https://media.example.net/example/audio.wav",
                            "assetType": "AUDIO",
                            "duration": 3301.5,
                            "chapters": [{"time": 0, "title": "Opening Remarks"}],
                        },
                    ],
                },
            },
        )

    resolved = await resolve_webcast_audio(
        "https://events.q4inc.com/attendee/790745385",
        transport=httpx.MockTransport(handler),
        resolver=_PUBLIC_RESOLVER,
    )
    assert resolved.vendor == "q4inc"
    assert resolved.media_url == "https://media.example.net/example/audio.wav"
    assert resolved.is_hls is False
    assert resolved.duration_seconds == 3301.5
    assert len(resolved.chapters) == 1


@pytest.mark.asyncio
async def test_resolve_q4_not_ready_when_no_recording() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {"status": "ENDED", "customRecordings": [], "broadcastRecordings": []},
            },
        )

    with pytest.raises(WebcastNotReadyError):
        await resolve_webcast_audio(
            "https://events.q4inc.com/attendee/999000111",
            transport=httpx.MockTransport(handler),
            resolver=_PUBLIC_RESOLVER,
        )


@pytest.mark.asyncio
async def test_run_remote_parakeet_raises_busy_on_exit_75(tmp_path: Path) -> None:
    busy_script = tmp_path / "busy_parakeet.py"
    busy_script.write_text("import sys\nsys.exit(75)\n", encoding="utf-8")
    wav_path = tmp_path / "sample.wav"
    wav_path.write_bytes(b"RIFF" + b"\x00" * 100)
    out_json = tmp_path / "segments.json"

    with pytest.raises(TranscriptionBusyError):
        await run_remote_parakeet(
            wav_path,
            out_json,
            command=(sys.executable, str(busy_script)),
            timeout_s=10.0,
        )


@pytest.mark.asyncio
async def test_run_remote_parakeet_broken_pipe_with_exit_75_raises_busy(tmp_path: Path) -> None:
    busy_script = tmp_path / "busy_parakeet_eof.py"
    busy_script.write_text("import sys\nsys.stdin.close()\nsys.exit(75)\n", encoding="utf-8")
    wav_path = tmp_path / "large_sample.wav"
    # Large enough to exceed OS pipe buffer and trigger BrokenPipeError during streaming.
    wav_path.write_bytes(b"RIFF" + b"\x00" * (2 * 1024 * 1024))
    out_json = tmp_path / "segments.json"

    with pytest.raises(TranscriptionBusyError):
        await run_remote_parakeet(
            wav_path,
            out_json,
            command=(sys.executable, str(busy_script)),
            timeout_s=10.0,
        )


def test_lease_job_prioritizes_newest_audio_transcribe_first(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    store.enqueue_job(
        "audio_transcribe",
        {"source_key": "ex", "external_id": "audio:old", "filing_date": "2016-01-14"},
    )
    store.enqueue_job(
        "audio_transcribe",
        {"source_key": "ex", "external_id": "audio:new", "filing_date": "2026-11-05"},
    )
    store.enqueue_job(
        "audio_transcribe",
        {"source_key": "ex", "external_id": "audio:mid", "filing_date": "2025-07-24"},
    )

    first = store.lease_job("w1")
    second = store.lease_job("w1")
    third = store.lease_job("w1")
    assert first is not None and first["payload"]["external_id"] == "audio:new"
    assert second is not None and second["payload"]["external_id"] == "audio:mid"
    assert third is not None and third["payload"]["external_id"] == "audio:old"


@pytest.mark.asyncio
async def test_stage_single_file_byterange_hls_rewrites_and_rejects_cross_host(
    tmp_path: Path,
) -> None:
    from filings_library.transcribe import _try_stage_single_file_byterange_hls

    m3u8 = "\n".join(
        [
            "#EXTM3U",
            "#EXT-X-VERSION:4",
            '#EXT-X-KEY:METHOD=AES-128,URI="call_part1.key"',
            "#EXTINF:4.0,",
            "#EXT-X-BYTERANGE:1024@0",
            "call_audio_part1.ts",
            "#EXTINF:4.0,",
            "#EXT-X-BYTERANGE:1024",
            "call_audio_part1.ts",
            "#EXT-X-ENDLIST",
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/call_audio_part1.m3u8"):
            return httpx.Response(200, text=m3u8)
        if request.url.path.endswith("/call_part1.key"):
            return httpx.Response(200, content=b"0123456789abcdef")
        if request.url.path.endswith("/call_audio_part1.ts"):
            return httpx.Response(200, content=b"\x47" * 2048)
        return httpx.Response(404)

    staged = await _try_stage_single_file_byterange_hls(
        "https://media.example.net/abc/call_audio_part1.m3u8",
        tmp_path,
        transport=httpx.MockTransport(handler),
        resolver=_PUBLIC_RESOLVER,
    )
    assert staged == tmp_path / "playlist.m3u8"
    assert (tmp_path / "segment.key").read_bytes() == b"0123456789abcdef"
    assert (tmp_path / "segment.ts").read_bytes() == b"\x47" * 2048
    rewritten = staged.read_text(encoding="utf-8")
    assert 'URI="segment.key"' in rewritten
    assert "call_audio_part1.ts" not in rewritten
    assert rewritten.count("segment.ts") == 2

    # Cross-host key URI must be rejected (returns None -> safe fallback).
    bad_m3u8 = m3u8.replace('URI="call_part1.key"', 'URI="https://evil.example.com/k.key"')

    def bad_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=bad_m3u8)

    rejected = await _try_stage_single_file_byterange_hls(
        "https://media.example.net/abc/call_audio_part1.m3u8",
        tmp_path / "bad",
        transport=httpx.MockTransport(bad_handler),
        resolver=_PUBLIC_RESOLVER,
    )
    assert rejected is None

    # Master playlist with multiple BANDWIDTH variants unwraps the lowest-bandwidth variant.
    master_m3u8 = "\n".join(
        [
            "#EXTM3U",
            "#EXT-X-STREAM-INF:BANDWIDTH=2080000,RESOLUTION=1280x720",
            "call_hd_part1.m3u8",
            "#EXT-X-STREAM-INF:BANDWIDTH=228000,RESOLUTION=320x180",
            "call_audio_part1.m3u8",
        ]
    )

    def master_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/master_part1.m3u8"):
            return httpx.Response(200, text=master_m3u8)
        return handler(request)

    master_dir = tmp_path / "master"
    master_dir.mkdir()
    staged_master = await _try_stage_single_file_byterange_hls(
        "https://media.example.net/abc/master_part1.m3u8",
        master_dir,
        transport=httpx.MockTransport(master_handler),
        resolver=_PUBLIC_RESOLVER,
    )
    assert staged_master == master_dir / "playlist.m3u8"
    assert (master_dir / "segment.ts").read_bytes() == b"\x47" * 2048


@pytest.mark.asyncio
@pytest.mark.parametrize("followed", [True, False])
async def test_sync_once_transcribes_webcasts_of_followed_companies_only(
    tmp_path: Path, followed: bool
) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)

    def targets_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "schema": 2,
                "generated_at": "2026-11-05T16:00:00Z",
                "companies": [
                    {
                        "source_key": "example-corp",
                        "ticker": "EXM",
                        "exchange": "XNYS",
                        "name": "Example Corp",
                        "followed": followed,
                        "ir_urls": {},
                        "verified_documents": [],
                        "ir_assets": [
                            {
                                "id": "wc-q4-1",
                                "event_id": "",
                                "url": "https://events.q4inc.com/attendee/790745385",
                                "title": "Q3 2026 Earnings Call Webcast",
                                "role": "webcast_page",
                                "category": "webcast_page",
                                "published_date": "2026-11-05",
                                "period": "2026-Q3",
                                "first_seen": "2026-11-05T15:00:00Z",
                            }
                        ],
                    }
                ],
                "scopes": [{"person": "alice", "source_keys": ["example-corp"]}],
            },
        )

    def download_handler(request: httpx.Request) -> httpx.Response:
        if "attendees.events.q4inc.com" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "title": "Q3 2026 Earnings Call",
                        "status": "ENDED",
                        "customRecordings": [
                            {
                                "name": "https://media.example.net/example/audio.wav",
                                "assetType": "AUDIO",
                            }
                        ],
                    },
                },
            )
        return httpx.Response(404)

    async def fake_transcriber(media_ref: bytes, filename: str):
        assert media_ref == b"https://media.example.net/example/audio.wav"
        assert filename == "audio.wav"
        raw_asr = json.dumps(
            {"segments": [{"start": 0.0, "end": 12.0, "text": "Welcome to Q3 earnings."}]}
        ).encode("utf-8")
        doc = segments_to_extracted_document(
            [TranscriptSegment(start=0.0, end=12.0, text="Welcome to Q3 earnings.")],
            converter_version="0.4.1",
        )
        return raw_asr, doc

    targets_client = LibraryTargetsClient(
        base_url="http://hub.example.com",
        token="t" * 32,
        transport=httpx.MockTransport(targets_handler),
        ttl_seconds=0.0,
    )
    res = await sync_once(
        store=store,
        cas=cas,
        targets_client=targets_client,
        extractor_client=ExtractorClient.in_process(),
        config=SyncConfig(enable_webcast_asr=True),
        download_transport=httpx.MockTransport(download_handler),
        url_resolver=_PUBLIC_RESOLVER,
        transcriber=fake_transcriber,
    )
    assert res.errors == []
    if not followed:
        assert res.transcriptions_queued == res.transcriptions_completed == 0
        return
    assert res.transcriptions_queued == 1
    assert res.transcriptions_completed == 1
    docs = {d.external_id: d for d in store.list_documents({"example-corp"})}
    assert docs["wc-q4-1"].form_family == FormFamily.WEBCAST
    assert docs["wc-q4-1:asr"].form_family == FormFamily.TRANSCRIPT
    assert docs["wc-q4-1:asr"].form_type == ASR_FORM_TYPE


def test_is_resolvable_media_server_with_lan_suffix() -> None:
    assert is_resolvable_webcast_url("https://edge.media-server.com/mmc/p/exlang01/lan/en")
    assert is_resolvable_webcast_url("https://edge.media-server.com/mmc/p/exlang02/lan/en/")


@pytest.mark.asyncio
async def test_resolve_media_server_init_access_denied_does_not_submit_guestbook() -> None:
    from filings_library.webcast import WebcastAccessDeniedError

    post_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_count
        if request.method == "GET":
            return httpx.Response(200, text="MMC.player.Env.VERSIONTIME = '1793892791';")
        post_count += 1
        return httpx.Response(
            200,
            json={
                "authentication_required": True,
                "player_view_id": None,
                "design": None,
                "errors": [
                    {
                        "id": 100000001,
                        "code": 1011,
                        "text": "Access to Player was denied\\nCode: 1011 - 100000001",
                        "msgid": "player.error.access_denied",
                    }
                ],
            },
        )

    with pytest.raises(WebcastAccessDeniedError):
        await resolve_webcast_audio(
            "https://edge.media-server.com/mmc/p/exdenied1",
            transport=httpx.MockTransport(handler),
            resolver=_PUBLIC_RESOLVER,
        )
    assert post_count == 1


@pytest.mark.asyncio
async def test_sync_once_not_ready_webcasts_do_not_starve_older_resolvable_webcasts(
    tmp_path: Path,
) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)

    def targets_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "schema": 2,
                "generated_at": "2026-11-30T00:00:00Z",
                "companies": [
                    {
                        "source_key": "example-corp",
                        "ticker": "EXM",
                        "exchange": "XNYS",
                        "name": "Example Corp",
                        "ir_urls": {},
                        "verified_documents": [],
                        "ir_assets": [
                            {
                                "id": "wc-new-empty-1",
                                "event_id": "",
                                "url": "https://events.q4inc.com/attendee/100000001",
                                "title": "Q4 2026 Call (no recording)",
                                "role": "webcast_page",
                                "category": "webcast_page",
                                "published_date": "2026-10-20",
                                "period": "2026-Q4",
                                "first_seen": "2026-10-20T15:00:00Z",
                            },
                            {
                                "id": "wc-old-good",
                                "event_id": "",
                                "url": "https://events.q4inc.com/attendee/100000002",
                                "title": "Q2 2026 Call (playable)",
                                "role": "webcast_page",
                                "category": "webcast_page",
                                "published_date": "2026-05-01",
                                "period": "2026-Q2",
                                "first_seen": "2026-05-01T15:00:00Z",
                            },
                        ],
                    }
                ],
                "scopes": [{"person": "alice", "source_keys": ["example-corp"]}],
            },
        )

    def download_handler(request: httpx.Request) -> httpx.Response:
        if "100000001" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "title": "Q4 2026 Call",
                        "status": "ENDED",
                        "customRecordings": [],
                        "broadcastRecordings": [],
                    },
                },
            )
        if "100000002" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "title": "Q2 2026 Call",
                        "status": "ENDED",
                        "customRecordings": [
                            {
                                "name": "https://media.example.net/example/q2.wav",
                                "assetType": "AUDIO",
                            }
                        ],
                    },
                },
            )
        return httpx.Response(404)

    async def fake_transcriber(media_ref: bytes, filename: str):
        raw_asr = json.dumps(
            {"segments": [{"start": 0.0, "end": 5.0, "text": "Q2 transcript."}]}
        ).encode("utf-8")
        doc = segments_to_extracted_document(
            [TranscriptSegment(start=0.0, end=5.0, text="Q2 transcript.")],
            converter_version="0.4.1",
        )
        return raw_asr, doc

    targets_client = LibraryTargetsClient(
        base_url="http://hub.example.com",
        token="t" * 32,
        transport=httpx.MockTransport(targets_handler),
        ttl_seconds=0.0,
    )
    cfg = SyncConfig(enable_webcast_asr=True, max_transcriptions_per_sync=1)

    # First sync: wc-new-empty-1 is not ready; it must not starve wc-old-good across syncs.
    res1 = await sync_once(
        store=store,
        cas=cas,
        targets_client=targets_client,
        extractor_client=ExtractorClient.in_process(),
        config=cfg,
        download_transport=httpx.MockTransport(download_handler),
        url_resolver=_PUBLIC_RESOLVER,
        transcriber=fake_transcriber,
    )
    res2 = await sync_once(
        store=store,
        cas=cas,
        targets_client=targets_client,
        extractor_client=ExtractorClient.in_process(),
        config=cfg,
        download_transport=httpx.MockTransport(download_handler),
        url_resolver=_PUBLIC_RESOLVER,
        transcriber=fake_transcriber,
    )
    res3 = await sync_once(
        store=store,
        cas=cas,
        targets_client=targets_client,
        extractor_client=ExtractorClient.in_process(),
        config=cfg,
        download_transport=httpx.MockTransport(download_handler),
        url_resolver=_PUBLIC_RESOLVER,
        transcriber=fake_transcriber,
    )
    assert res1.errors == [] and res2.errors == [] and res3.errors == []
    docs = {d.external_id: d for d in store.list_documents({"example-corp"})}
    assert "wc-old-good:asr" in docs
    # wc-new-empty-1 must not be re-enqueued during cooldown
    assert res2.transcriptions_completed == 1
    assert res3.transcriptions_queued == 0
    row = store.conn.execute(
        "SELECT status, last_error FROM jobs WHERE json_extract(payload_json, '$.external_id') = 'wc-new-empty-1:asr'"
    ).fetchone()
    assert row is not None and row["status"] == "done"
    assert "WebcastNotReadyError" in str(row["last_error"] or "")


@pytest.mark.asyncio
async def test_sync_once_routes_prepared_remarks_mp3_to_asr_not_extractor(
    tmp_path: Path,
) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)

    def targets_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "schema": 2,
                "generated_at": "2026-11-30T00:00:00Z",
                "companies": [
                    {
                        "source_key": "example-bank",
                        "ticker": "EXB",
                        "exchange": "XETR",
                        "name": "Example Bank",
                        "ir_urls": {},
                        "verified_documents": [],
                        "ir_assets": [
                            {
                                "id": "bank-mp3-1",
                                "event_id": "",
                                "url": "https://investor-relations.example.net/Q3-2026-Analyst-Call-Pre-Recorded-Remarks.mp3",
                                "title": "Q3 2026 Analyst Call Pre-Recorded Remarks",
                                "role": "prepared_remarks",
                                "category": "prepared_remarks",
                                "published_date": "2026-10-29",
                                "period": "2026-Q3",
                                "first_seen": "2026-10-29T10:00:00Z",
                            }
                        ],
                    }
                ],
                "scopes": [{"person": "alice", "source_keys": ["example-bank"]}],
            },
        )

    def download_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".mp3"):
            return httpx.Response(
                200, content=b"ID3" + b"\x00" * 64, headers={"Content-Type": "audio/mpeg"}
            )
        return httpx.Response(404)

    async def fake_transcriber(raw_bytes: bytes, filename: str):
        assert filename.endswith(".mp3")
        raw_asr = json.dumps(
            {"segments": [{"start": 0.0, "end": 4.0, "text": "Prepared remarks audio."}]}
        ).encode("utf-8")
        doc = segments_to_extracted_document(
            [TranscriptSegment(start=0.0, end=4.0, text="Prepared remarks audio.")],
            converter_version="0.4.1",
        )
        return raw_asr, doc

    targets_client = LibraryTargetsClient(
        base_url="http://hub.example.com",
        token="t" * 32,
        transport=httpx.MockTransport(targets_handler),
        ttl_seconds=0.0,
    )
    res = await sync_once(
        store=store,
        cas=cas,
        targets_client=targets_client,
        extractor_client=ExtractorClient.in_process(),
        config=SyncConfig(enable_webcast_asr=True),
        download_transport=httpx.MockTransport(download_handler),
        url_resolver=_PUBLIC_RESOLVER,
        transcriber=fake_transcriber,
    )
    assert res.errors == []
    assert res.transcriptions_completed == 1
    docs = {d.external_id: d for d in store.list_documents({"example-bank"})}
    assert docs["bank-mp3-1"].form_type == ASR_FORM_TYPE
