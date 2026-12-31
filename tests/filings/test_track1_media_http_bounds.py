"""Fail-first regression tests for Track 1 Slice D: bounded media and HTTP I/O."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from filings_library.cas import ContentAddressedStore
from filings_library.esef_http import ask_index
from filings_library.models import CompanyTarget, DocumentRecord
from filings_library.remote_zip import fetch_remote_zip_entries
from filings_library.segment_sync import sync_segments_for_company
from filings_library.store import FilingsStore
from filings_library.tls_aia import build_aia_ssl_context
from filings_library.transcribe import normalize_audio_to_wav, normalize_stream_to_wav

_PUBLIC_RESOLVER = lambda _host, _port: ["93.184.216.34"]  # noqa: E731


class _CountingByteStream(httpx.AsyncByteStream):
    """Streaming response body that counts yielded chunks to prove streaming aborts early."""

    def __init__(self, chunk: bytes, count: int) -> None:
        self._chunk = chunk
        self._count = count
        self.yielded_chunks = 0
        self.yielded_bytes = 0

    async def __aiter__(self):
        for _ in range(self._count):
            self.yielded_chunks += 1
            self.yielded_bytes += len(self._chunk)
            yield self._chunk


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_normalize_stream_to_wav_rejects_unsupported_hls_without_remote_ffmpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from filings_library import transcribe

    assert hasattr(transcribe, "UnsupportedHlsStreamError")
    unsupported_exc = transcribe.UnsupportedHlsStreamError

    ffmpeg_calls: list[tuple[str, ...]] = []

    async def fake_exec(*cmd: str, **kwargs: Any) -> Any:
        ffmpeg_calls.append(tuple(cmd))
        raise AssertionError(f"ffmpeg must not be invoked for unsupported HLS: {cmd}")

    monkeypatch.setattr(transcribe.asyncio, "create_subprocess_exec", fake_exec)

    cases = [
        # Cross-host segment URI
        "\n".join(
            [
                "#EXTM3U",
                "#EXT-X-VERSION:3",
                "#EXTINF:4.0,",
                "https://other.example.com/seg0.ts",
                "#EXT-X-ENDLIST",
            ]
        ),
        # fMP4 init segment (#EXT-X-MAP)
        "\n".join(
            [
                "#EXTM3U",
                "#EXT-X-VERSION:7",
                '#EXT-X-MAP:URI="init.mp4"',
                "#EXTINF:4.0,",
                "seg0.m4s",
                "#EXT-X-ENDLIST",
            ]
        ),
        # Missing #EXT-X-ENDLIST (live/unbounded playlist)
        "\n".join(
            [
                "#EXTM3U",
                "#EXT-X-VERSION:3",
                "#EXTINF:4.0,",
                "seg0.ts",
            ]
        ),
    ]

    for idx, playlist in enumerate(cases):

        def _handler(request: httpx.Request, body: str = playlist) -> httpx.Response:
            return httpx.Response(200, text=body)

        with pytest.raises(unsupported_exc):
            await normalize_stream_to_wav(
                f"https://media.example.net/call/case_{idx}.m3u8",
                tmp_path / f"out_{idx}.wav",
                transport=httpx.MockTransport(_handler),
                resolver=_PUBLIC_RESOLVER,
            )

    assert ffmpeg_calls == []


@pytest.mark.asyncio
async def test_normalize_stream_to_wav_stages_vod_multisegment_and_uses_file_crypto_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from filings_library import transcribe

    master_m3u8 = "\n".join(
        [
            "#EXTM3U",
            "#EXT-X-STREAM-INF:BANDWIDTH=1280000",
            "hi.m3u8",
            "#EXT-X-STREAM-INF:BANDWIDTH=128000",
            "lo.m3u8",
        ]
    )
    vod_m3u8 = "\n".join(
        [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            '#EXT-X-KEY:METHOD=AES-128,URI="audio.key"',
            "#EXTINF:4.0,",
            "part_0.ts",
            "#EXTINF:4.0,",
            "part_1.ts",
            "#EXT-X-ENDLIST",
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/master.m3u8"):
            return httpx.Response(200, text=master_m3u8)
        if path.endswith("/lo.m3u8"):
            return httpx.Response(200, text=vod_m3u8)
        if path.endswith("/audio.key"):
            return httpx.Response(200, content=b"0123456789abcdef")
        if path.endswith("/part_0.ts"):
            return httpx.Response(200, content=b"\x47" * 512)
        if path.endswith("/part_1.ts"):
            return httpx.Response(200, content=b"\x47" * 768)
        return httpx.Response(404)

    captured_cmds: list[list[str]] = []
    staged_snapshot: dict[str, Any] = {}

    class _FakeProc:
        returncode = 0
        pid = 12345

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def fake_exec(*cmd: str, **kwargs: Any) -> _FakeProc:
        argv = list(cmd)
        captured_cmds.append(argv)
        in_idx = argv.index("-i")
        playlist_path = Path(argv[in_idx + 1])
        staged_snapshot["playlist"] = playlist_path.read_text(encoding="utf-8")
        staged_snapshot["files"] = sorted(p.name for p in playlist_path.parent.iterdir())
        out_wav = Path(argv[-1])
        out_wav.write_bytes(b"RIFF" + b"\x00" * 100)
        return _FakeProc()

    monkeypatch.setattr(transcribe.asyncio, "create_subprocess_exec", fake_exec)

    wav_path = tmp_path / "call.wav"
    await normalize_stream_to_wav(
        "https://media.example.net/call/master.m3u8",
        wav_path,
        transport=httpx.MockTransport(handler),
        resolver=_PUBLIC_RESOLVER,
    )

    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]
    wl_idx = cmd.index("-protocol_whitelist")
    assert cmd[wl_idx + 1] == "file,crypto"
    assert "https" not in cmd[wl_idx + 1]
    assert "tcp" not in cmd[wl_idx + 1]
    assert "https://media.example.net/call/master.m3u8" not in cmd
    assert staged_snapshot["files"] == [
        "playlist.m3u8",
        "seg_0000.ts",
        "seg_0001.ts",
        "segment.key",
    ]
    assert 'URI="segment.key"' in staged_snapshot["playlist"]
    assert "seg_0000.ts" in staged_snapshot["playlist"]
    assert "seg_0001.ts" in staged_snapshot["playlist"]


@pytest.mark.asyncio
async def test_normalize_audio_to_wav_restricts_protocol_whitelist_to_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from filings_library import transcribe

    captured: list[list[str]] = []

    class _FakeProc:
        returncode = 0
        pid = 12346

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def fake_exec(*cmd: str, **kwargs: Any) -> _FakeProc:
        argv = list(cmd)
        captured.append(argv)
        Path(argv[-1]).write_bytes(b"RIFF" + b"\x00" * 100)
        return _FakeProc()

    monkeypatch.setattr(transcribe.asyncio, "create_subprocess_exec", fake_exec)

    raw_audio = tmp_path / "input.mp3"
    raw_audio.write_bytes(b"ID3" + b"\x00" * 64)
    wav_path = tmp_path / "out.wav"

    await normalize_audio_to_wav(raw_audio, wav_path)

    assert len(captured) == 1
    cmd = captured[0]
    assert "-protocol_whitelist" in cmd
    wl_idx = cmd.index("-protocol_whitelist")
    assert cmd[wl_idx + 1] == "file"


@pytest.mark.asyncio
async def test_esef_http_head_allows_huge_content_length_but_get_aborts_oversized_stream() -> None:
    stream = _CountingByteStream(b"A" * 4096, count=100)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={"Content-Length": str(500 * 1024 * 1024), "Accept-Ranges": "bytes"},
            )
        return httpx.Response(200, stream=stream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        head = await ask_index(
            client, "https://filings.xbrl.org/pkg.zip", method="HEAD", max_bytes=1024
        )
        assert head.status_code == 200
        assert head.headers["Content-Length"] == str(500 * 1024 * 1024)

        with pytest.raises(ValueError):
            await ask_index(
                client, "https://filings.xbrl.org/pkg.zip", method="GET", max_bytes=10_000
            )

    # Stream aborted early without consuming all 100 chunks (400 KiB).
    assert stream.yielded_chunks < 10


@pytest.mark.asyncio
async def test_remote_zip_rejects_oversized_200_and_malformed_206_content_range() -> None:
    zbytes = _make_zip_bytes({"pkg/a_pre.xml": b"<xml>ok</xml>"})
    oversized_stream = _CountingByteStream(b"Z" * 16_384, count=200)

    def handler_oversized_200(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={"Content-Length": str(len(zbytes)), "Accept-Ranges": "bytes"},
            )
        # Server ignores Range and streams a huge 200 OK body.
        return httpx.Response(200, stream=oversized_stream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_oversized_200)) as client:
        with pytest.raises(ValueError):
            await fetch_remote_zip_entries(
                client,
                "https://filings.xbrl.org/test/pkg.zip",
                lambda n: n.endswith(".xml"),
                allowed_hosts=frozenset({"filings.xbrl.org"}),
                resolver=_PUBLIC_RESOLVER,
            )

    assert oversized_stream.yielded_chunks < 20

    def handler_missing_content_range(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={"Content-Length": str(len(zbytes)), "Accept-Ranges": "bytes"},
            )
        rng = request.headers["Range"].removeprefix("bytes=")
        start, end = map(int, rng.split("-", 1))
        # Missing Content-Range header on 206 must be rejected.
        return httpx.Response(206, content=zbytes[start : end + 1])

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler_missing_content_range)
    ) as client:
        with pytest.raises(ValueError):
            await fetch_remote_zip_entries(
                client,
                "https://filings.xbrl.org/test/pkg.zip",
                lambda n: n.endswith(".xml"),
                allowed_hosts=frozenset({"filings.xbrl.org"}),
                resolver=_PUBLIC_RESOLVER,
            )


@pytest.mark.asyncio
async def test_segment_sync_aborts_oversized_stream_without_buffering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from filings_library import segment_sync

    monkeypatch.setattr(segment_sync, "MAX_INSTANCE_BYTES", 8192)
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path)
    company = CompanyTarget(
        source_key="example-corp",
        ticker="EXM",
        exchange="XNYS",
        name="Example Corp",
        sec_cik="0000123456",
    )
    store.upsert_company(company)
    store.upsert_document(
        DocumentRecord(
            document_id="doc-1",
            source_key="example-corp",
            adapter="sec_edgar",
            external_id="0000123456-25-000001:exm-20241231.htm",
            form_type="10-K",
            form_family="annual_report",
            filing_date="2025-02-15",
            title="10-K",
            source_url="https://www.sec.gov/Archives/edgar/data/123456/000012345625000001/exm-20241231.htm",
            source_mime="text/html",
            source_sha256="a" * 64,
            source_bytes=1024,
        )
    )

    big_stream = _CountingByteStream(b"X" * 4096, count=100)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/index.json"):
            return httpx.Response(
                200, json={"directory": {"item": [{"name": "exm-20241231_htm.xml"}]}}
            )
        return httpx.Response(200, stream=big_stream)

    written = await sync_segments_for_company(
        company,
        store,
        cas,
        user_agent="TestAgent/1.0 (test@example.com)",
        transport=httpx.MockTransport(handler),
        resolver=_PUBLIC_RESOLVER,
        min_interval_seconds=0.0,
    )
    assert written == 0
    assert big_stream.yielded_chunks < 10


@pytest.mark.asyncio
async def test_tls_aia_aborts_oversized_cert_stream_without_buffering() -> None:
    # Minimal synthetic DER bytes containing OID 1.3.6.1.5.5.7.48.2 (id-ad-caIssuers)
    # followed by [6] IA5String URI "http://aia.example.com/ca.cer".
    uri = b"http://aia.example.com/ca.cer"
    leaf_der = (
        b"\x30\x00"
        + b"\x06\x08\x2b\x06\x01\x05\x05\x07\x30\x02"
        + b"\x86"
        + bytes([len(uri)])
        + uri
    )

    big_stream = _CountingByteStream(b"C" * 8192, count=50)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=big_stream)

    ctx = await build_aia_ssl_context(
        "origin.example.com",
        resolver=_PUBLIC_RESOLVER,
        http_transport=httpx.MockTransport(handler),
        peer_cert_der=leaf_der,
    )
    assert ctx is None
    # 64 KiB cap = 8 chunks of 8 KiB; abort on 9th chunk instead of reading all 50.
    assert big_stream.yielded_chunks <= 10
