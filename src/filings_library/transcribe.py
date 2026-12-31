"""Bounded stdio client for remote Parakeet ASR worker and `ts:MM:SS` Markdown formatter."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import urljoin, urlsplit

import httpx

from filings_library.models import ExtractedDocument, ExtractedSection
from filings_library.url_safety import (
    HostResolver,
    TransientDnsError,
    UnsafeUrlError,
    validate_public_https_url,
)

PARAKEET_MODEL_NAME = "parakeet-unified-en-0.6b-int8"
ASR_FORM_TYPE = "earnings_call_transcript_asr"
_MAX_HEADER = 4096
_MAX_WAV = 768 * 1024 * 1024
_MAX_JSON = 32 * 1024 * 1024
_CHUNK = 256 * 1024
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


class TranscriptionError(RuntimeError):
    """Raised when audio normalization or remote Parakeet transcription fails."""


class TranscriptionBusyError(TranscriptionError):
    """Raised when the remote Parakeet worker is busy (exit code 75 / EX_TEMPFAIL)."""


class UnsupportedHlsStreamError(TranscriptionError):
    """Raised when an HLS playlist cannot be safely staged locally within bounds."""


@dataclass(frozen=True)
class ParakeetProvenance:
    engine_version: str
    model_sha256: str
    threads: int
    source_revision: str


@dataclass(frozen=True)
class TranscriptSegment:
    start: float
    end: float
    text: str


def _encode_header(header: dict[str, object]) -> bytes:
    return json.dumps(header, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"


async def _read_header(reader: asyncio.StreamReader) -> dict[str, Any]:
    try:
        line = await reader.readuntil(b"\n")
        if len(line) > _MAX_HEADER:
            raise TranscriptionError("worker header exceeds limit")
        header = json.loads(line)
    except (ValueError, RecursionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        raise TranscriptionError("invalid worker header") from None
    if (
        not isinstance(header, dict)
        or type(header.get("version")) is not int
        or header["version"] != 1
    ):
        raise TranscriptionError("unsupported worker protocol")
    return header


def _bounded_size(header: dict[str, Any], key: str, limit: int) -> int:
    size = header.get(key)
    if type(size) is not int or not 0 < size <= limit:
        raise TranscriptionError(f"invalid worker field {key}")
    return size


async def _read_body(reader: asyncio.StreamReader, dest: BinaryIO, remaining: int) -> None:
    try:
        while remaining:
            chunk = await reader.readexactly(min(remaining, _CHUNK))
            dest.write(chunk)
            remaining -= len(chunk)
    except asyncio.IncompleteReadError:
        raise TranscriptionError("incomplete worker body") from None


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


async def _drain_and_wait(proc: asyncio.subprocess.Process, *, timeout_s: float) -> None:
    assert proc.stdout is not None
    async with asyncio.timeout(timeout_s):
        while await proc.stdout.read(_CHUNK):
            pass
        await proc.wait()


async def run_remote_parakeet(
    wav_path: Path,
    output_path: Path,
    *,
    command: Sequence[str],
    timeout_s: float = 3700.0,
) -> ParakeetProvenance:
    """Stream normalized 16 kHz mono WAV to the remote Parakeet worker over bounded stdio v1."""
    wav_size = wav_path.stat().st_size
    if not 44 < wav_size <= _MAX_WAV:
        raise TranscriptionError("WAV size outside worker limit")
    try:
        proc = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
            limit=_MAX_HEADER,
        )
    except (OSError, ValueError):
        raise TranscriptionError("unable to start parakeet worker command") from None
    assert proc.stdin is not None and proc.stdout is not None
    try:
        async with asyncio.timeout(timeout_s):
            proc.stdin.write(
                _encode_header({"version": 1, "model": PARAKEET_MODEL_NAME, "wav_size": wav_size})
            )
            with wav_path.open("rb") as media:
                while chunk := media.read(_CHUNK):
                    proc.stdin.write(chunk)
                    await proc.stdin.drain()
            header = await _read_header(proc.stdout)
            if header.get("model") != PARAKEET_MODEL_NAME:
                raise TranscriptionError("worker returned a different model")
            digest = header.get("model_sha256")
            engine_version = header.get("engine_version")
            revision = header.get("source_revision")
            if (
                not isinstance(digest, str)
                or not _SHA256_RE.fullmatch(digest)
                or not isinstance(engine_version, str)
                or not engine_version
                or not re.fullmatch(r"[0-9A-Za-z.+_-]{1,80}", engine_version)
                or not isinstance(revision, str)
                or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", revision)
            ):
                raise TranscriptionError("invalid worker provenance")
            threads = _bounded_size(header, "threads", 32)
            json_size = _bounded_size(header, "json_size", _MAX_JSON)
            with output_path.open("wb") as segments:
                await _read_body(proc.stdout, segments, json_size)
            trailing = await proc.stdout.read(1)
            rc = await proc.wait()
            if rc == 75:
                raise TranscriptionBusyError("parakeet worker is busy (EX_TEMPFAIL)")
            if trailing or rc:
                raise TranscriptionError("worker returned an invalid response")
            return ParakeetProvenance(engine_version, digest, threads, revision)
    except TranscriptionError:
        if proc.returncode is None:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(1.0):
                    await proc.wait()
        if proc.returncode == 75:
            raise TranscriptionBusyError("parakeet worker is busy (EX_TEMPFAIL)") from None
        raise
    except TimeoutError:
        raise TranscriptionError("parakeet worker command timed out") from None
    except OSError:
        if proc.returncode is None:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(1.0):
                    await proc.wait()
        if proc.returncode == 75:
            raise TranscriptionBusyError("parakeet worker is busy (EX_TEMPFAIL)") from None
        raise TranscriptionError("parakeet worker transport failed") from None
    finally:
        if not proc.stdin.is_closing():
            proc.stdin.transport.abort()
        try:
            await _drain_and_wait(proc, timeout_s=2.0)
        except TimeoutError:
            _kill_group(proc)
            with contextlib.suppress(TimeoutError):
                await _drain_and_wait(proc, timeout_s=5.0)


def ssh_parakeet_command(ssh_config: Path | str) -> tuple[str, ...]:
    """Build the restricted BatchMode SSH command for the remote Parakeet worker."""
    return (
        "ssh",
        "-F",
        str(ssh_config),
        "-o",
        "BatchMode=yes",
        "-T",
        "parakeet-worker",
    )


async def normalize_audio_to_wav(
    raw_audio_path: Path,
    wav_path: Path,
    *,
    max_duration_s: int = 9000,
    timeout_s: float = 300.0,
) -> None:
    """Convert downloaded audio/video into 16 kHz mono PCM WAV via `ffmpeg`."""
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-protocol_whitelist",
        "file",
        "-t",
        str(max_duration_s),
        "-i",
        str(raw_audio_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(wav_path),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        raise TranscriptionError(f"ffmpeg unavailable: {exc}") from exc
    try:
        async with asyncio.timeout(timeout_s):
            _, stderr = await proc.communicate()
    except TimeoutError:
        _kill_group(proc)
        raise TranscriptionError("ffmpeg audio normalization timed out") from None
    if proc.returncode != 0 or not wav_path.exists():
        err = (stderr or b"").decode("utf-8", errors="replace")[:300]
        raise TranscriptionError(f"ffmpeg failed ({proc.returncode}): {err}")


_MAX_HLS_PLAYLIST_BYTES = 2 * 1024 * 1024
_MAX_HLS_KEY_BYTES = 64
_MAX_HLS_SEGMENT_BYTES = 512 * 1024 * 1024
_MAX_HLS_VOD_SEGMENTS = 400
_MAX_HLS_VOD_TOTAL_BYTES = 256 * 1024 * 1024
_HLS_STAGE_TIMEOUT_S = 300.0
_HLS_KEY_URI_RE = re.compile(r'URI="([^"]+)"')
_HLS_BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)")


def _hls_host(url: str) -> str:
    return (urlsplit(url).hostname or "<unknown>").lower()


async def _fetch_hls_bounded_bytes(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int,
    resource: str = "playlist",
) -> bytes:
    """Stream an HTTPS HLS playlist or key with a hard byte cap before buffering.

    Raises `TranscriptionError` on transient HTTP/network failures (429/5xx, transport errors)
    and `UnsupportedHlsStreamError` on permanent/policy rejections (4xx, oversize).
    Diagnostics include only resource kind, hostname, status, and error category.
    """
    host = _hls_host(url)
    try:
        async with client.stream("GET", url) as resp:
            if resp.status_code == 429 or resp.status_code >= 500:
                raise TranscriptionError(
                    f"Transient HLS {resource} HTTP {resp.status_code} from {host}"
                )
            if resp.status_code != 200:
                raise UnsupportedHlsStreamError(
                    f"HLS {resource} HTTP {resp.status_code} from {host}"
                )
            buf = bytearray()
            async for chunk in resp.aiter_bytes(_CHUNK):
                if len(buf) + len(chunk) > max_bytes:
                    raise UnsupportedHlsStreamError(
                        f"HLS {resource} from {host} exceeds max_bytes limit ({max_bytes})"
                    )
                buf.extend(chunk)
            return bytes(buf)
    except (UnsupportedHlsStreamError, TranscriptionError):
        raise
    except (httpx.HTTPError, TimeoutError) as exc:
        raise TranscriptionError(
            f"Transient HLS {resource} fetch failure from {host}: {type(exc).__name__}"
        ) from exc


def _select_lowest_bandwidth_variant(master_text: str) -> str | None:
    """Pick the lowest-BANDWIDTH variant URI from an HLS master playlist."""
    candidates: list[tuple[int, str]] = []
    lines = [line.strip() for line in master_text.splitlines()]
    for idx, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        m = _HLS_BANDWIDTH_RE.search(line)
        bw = int(m.group(1)) if m else 10**9
        for nxt in lines[idx + 1 :]:
            if not nxt or nxt.startswith("#"):
                continue
            candidates.append((bw, nxt))
            break
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[0][1]


def _check_same_host_https(
    raw: str,
    *,
    base_url: str,
    base_host: str,
    resolver: HostResolver | None = None,
    resource: str = "playlist",
) -> str | None:
    resolved = urljoin(base_url, raw)
    rp = urlsplit(resolved)
    if rp.scheme != "https" or (rp.hostname or "").lower() != base_host:
        return None
    try:
        validate_public_https_url(resolved, resolver=resolver)
    except TransientDnsError as exc:
        raise TranscriptionError(
            f"Transient DNS failure validating HLS {resource} host {base_host}"
        ) from exc
    except UnsafeUrlError:
        return None
    return resolved


async def _resolve_hls_media_playlist(
    client: httpx.AsyncClient,
    media_url: str,
    *,
    base_host: str,
    resolver: HostResolver | None = None,
) -> tuple[str, str]:
    """Fetch an HLS playlist once, unwrapping at most one master playlist level."""
    playlist_url = media_url
    raw = await _fetch_hls_bounded_bytes(
        client, playlist_url, max_bytes=_MAX_HLS_PLAYLIST_BYTES, resource="playlist"
    )
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise UnsupportedHlsStreamError("HLS playlist is not valid UTF-8") from exc
    if "#EXT-X-STREAM-INF" in text:
        variant_raw = _select_lowest_bandwidth_variant(text)
        if variant_raw is None:
            raise UnsupportedHlsStreamError("HLS master playlist has no selectable variant")
        variant_url = _check_same_host_https(
            variant_raw,
            base_url=playlist_url,
            base_host=base_host,
            resolver=resolver,
            resource="variant playlist",
        )
        if variant_url is None:
            raise UnsupportedHlsStreamError("HLS variant URI rejected by same-host HTTPS policy")
        playlist_url = variant_url
        raw = await _fetch_hls_bounded_bytes(
            client, playlist_url, max_bytes=_MAX_HLS_PLAYLIST_BYTES, resource="variant playlist"
        )
        try:
            text = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise UnsupportedHlsStreamError("HLS variant playlist is not valid UTF-8") from exc
        if "#EXT-X-STREAM-INF" in text:
            raise UnsupportedHlsStreamError("Nested HLS master playlists are unsupported")
    return playlist_url, text


async def _stage_hls_playlist(
    media_url: str,
    stage_dir: Path,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: HostResolver | None = None,
    allow_multisegment: bool = True,
    max_segments: int = _MAX_HLS_VOD_SEGMENTS,
    max_total_bytes: int = _MAX_HLS_VOD_TOTAL_BYTES,
    timeout_s: float = _HLS_STAGE_TIMEOUT_S,
) -> Path:
    """Fetch and stage a bounded VOD HLS playlist locally in a single playlist fetch.

    Raises `TranscriptionError` on transient network/timeout/429/5xx failures (retryable)
    and `UnsupportedHlsStreamError` on structural or policy rejections (permanent).
    """
    parsed = urlsplit(media_url)
    if parsed.scheme != "https" or not parsed.path.lower().endswith(".m3u8"):
        raise UnsupportedHlsStreamError("HLS URL must be an https:// .m3u8 playlist")
    base_host = (parsed.hostname or "").lower()
    if not base_host:
        raise UnsupportedHlsStreamError("HLS URL missing host")
    if (
        _check_same_host_https(
            media_url, base_url=media_url, base_host=base_host, resolver=resolver
        )
        is None
    ):
        raise UnsupportedHlsStreamError("HLS URL rejected by public HTTPS safety check")

    try:
        async with (
            asyncio.timeout(timeout_s),
            httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, read=120.0),
                follow_redirects=False,
                transport=transport,
            ) as client,
        ):
            playlist_url, text = await _resolve_hls_media_playlist(
                client, media_url, base_host=base_host, resolver=resolver
            )
            if "#EXT-X-MAP" in text:
                raise UnsupportedHlsStreamError("HLS #EXT-X-MAP (fMP4) streams are unsupported")

            lines = text.splitlines()
            if not any(line.strip() == "#EXT-X-ENDLIST" for line in lines):
                raise UnsupportedHlsStreamError("HLS playlist missing #EXT-X-ENDLIST (non-VOD)")

            is_byterange = "#EXT-X-BYTERANGE:" in text
            if not is_byterange and not allow_multisegment:
                raise UnsupportedHlsStreamError("HLS playlist is not a single-file byterange VOD")

            key_uris: set[str] = set()
            seg_raws: list[str] = []
            for line in lines:
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.startswith("#EXT-X-KEY:"):
                    m = _HLS_KEY_URI_RE.search(stripped)
                    if m is not None:
                        key_uris.add(m.group(1))
                elif not stripped.startswith("#"):
                    seg_raws.append(stripped)

            if len(key_uris) > 1:
                raise UnsupportedHlsStreamError("HLS playlist has multiple encryption keys")

            key_url: str | None = None
            if key_uris:
                key_url = _check_same_host_https(
                    next(iter(key_uris)),
                    base_url=playlist_url,
                    base_host=base_host,
                    resolver=resolver,
                    resource="key",
                )
                if key_url is None:
                    raise UnsupportedHlsStreamError(
                        "HLS key URI rejected by same-host HTTPS policy"
                    )
                key_bytes = await _fetch_hls_bounded_bytes(
                    client, key_url, max_bytes=_MAX_HLS_KEY_BYTES, resource="key"
                )
                if not 1 <= len(key_bytes) <= _MAX_HLS_KEY_BYTES:
                    raise UnsupportedHlsStreamError("HLS key size out of bounds")
                (stage_dir / "segment.key").write_bytes(key_bytes)

            if is_byterange:
                seg_unique = set(seg_raws)
                if len(seg_unique) != 1:
                    raise UnsupportedHlsStreamError(
                        "Byterange HLS playlist must reference exactly one segment URI"
                    )
                seg_url = _check_same_host_https(
                    next(iter(seg_unique)),
                    base_url=playlist_url,
                    base_host=base_host,
                    resolver=resolver,
                    resource="segment",
                )
                if seg_url is None:
                    raise UnsupportedHlsStreamError(
                        "HLS segment URI rejected by same-host HTTPS policy"
                    )
                seg_path = stage_dir / "segment.ts"
                written = 0
                try:
                    async with client.stream("GET", seg_url) as sresp:
                        if sresp.status_code == 429 or sresp.status_code >= 500:
                            raise TranscriptionError(
                                f"Transient HLS segment HTTP {sresp.status_code} from {base_host}"
                            )
                        if sresp.status_code != 200:
                            raise UnsupportedHlsStreamError(
                                f"HLS segment HTTP {sresp.status_code} from {base_host}"
                            )
                        with seg_path.open("wb") as fh:
                            async for chunk in sresp.aiter_bytes(_CHUNK):
                                written += len(chunk)
                                if written > _MAX_HLS_SEGMENT_BYTES:
                                    raise UnsupportedHlsStreamError(
                                        "HLS byterange segment exceeds byte cap"
                                    )
                                fh.write(chunk)
                except (UnsupportedHlsStreamError, TranscriptionError):
                    raise
                except (httpx.HTTPError, TimeoutError) as exc:
                    raise TranscriptionError(
                        f"Transient HLS segment fetch failure from {base_host}: {type(exc).__name__}"
                    ) from exc
                if written == 0:
                    raise UnsupportedHlsStreamError("HLS segment is empty")

                rewritten: list[str] = []
                for line in lines:
                    stripped = line.strip()
                    if stripped.startswith("#EXT-X-KEY:") and key_url is not None:
                        rewritten.append(
                            _HLS_KEY_URI_RE.sub('URI="segment.key"', stripped, count=1)
                        )
                    elif stripped and not stripped.startswith("#"):
                        rewritten.append("segment.ts")
                    else:
                        rewritten.append(stripped)
            else:
                if not seg_raws or len(seg_raws) > max_segments:
                    raise UnsupportedHlsStreamError(
                        f"HLS VOD segment count ({len(seg_raws)}) out of bounds (1..{max_segments})"
                    )
                seg_urls: list[str] = []
                for seg_raw in seg_raws:
                    seg_url = _check_same_host_https(
                        seg_raw,
                        base_url=playlist_url,
                        base_host=base_host,
                        resolver=resolver,
                        resource="segment",
                    )
                    if seg_url is None:
                        raise UnsupportedHlsStreamError(
                            "HLS VOD segment URI rejected by same-host HTTPS policy"
                        )
                    seg_urls.append(seg_url)

                total_written = 0
                local_seg_names: list[str] = []
                for idx, seg_url in enumerate(seg_urls):
                    local_name = f"seg_{idx:04d}.ts"
                    seg_path = stage_dir / local_name
                    seg_written = 0
                    try:
                        async with client.stream("GET", seg_url) as sresp:
                            if sresp.status_code == 429 or sresp.status_code >= 500:
                                raise TranscriptionError(
                                    f"Transient HLS segment HTTP {sresp.status_code} from {base_host}"
                                )
                            if sresp.status_code != 200:
                                raise UnsupportedHlsStreamError(
                                    f"HLS segment HTTP {sresp.status_code} from {base_host}"
                                )
                            with seg_path.open("wb") as fh:
                                async for chunk in sresp.aiter_bytes(_CHUNK):
                                    seg_written += len(chunk)
                                    total_written += len(chunk)
                                    if total_written > max_total_bytes:
                                        raise UnsupportedHlsStreamError(
                                            "HLS VOD total staged bytes exceed cap"
                                        )
                                    fh.write(chunk)
                    except (UnsupportedHlsStreamError, TranscriptionError):
                        raise
                    except (httpx.HTTPError, TimeoutError) as exc:
                        raise TranscriptionError(
                            f"Transient HLS segment fetch failure from {base_host}: {type(exc).__name__}"
                        ) from exc
                    if seg_written == 0:
                        raise UnsupportedHlsStreamError("HLS VOD segment is empty")
                    local_seg_names.append(local_name)

                rewritten = []
                seg_idx = 0
                for line in lines:
                    stripped = line.strip()
                    if stripped.startswith("#EXT-X-KEY:") and key_url is not None:
                        rewritten.append(
                            _HLS_KEY_URI_RE.sub('URI="segment.key"', stripped, count=1)
                        )
                    elif stripped and not stripped.startswith("#"):
                        rewritten.append(local_seg_names[seg_idx])
                        seg_idx += 1
                    else:
                        rewritten.append(stripped)

            local_playlist = stage_dir / "playlist.m3u8"
            local_playlist.write_text("\n".join(rewritten) + "\n", encoding="utf-8")
            return local_playlist
    except (UnsupportedHlsStreamError, TranscriptionError):
        raise
    except (TimeoutError, httpx.HTTPError) as exc:
        raise TranscriptionError(
            f"HLS staging timed out or failed transiently for {base_host}: {type(exc).__name__}"
        ) from exc


async def _try_stage_single_file_byterange_hls(
    media_url: str,
    stage_dir: Path,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: HostResolver | None = None,
) -> Path | None:
    """Download a single-file `#EXT-X-BYTERANGE` HLS playlist locally, or return `None`."""
    try:
        return await _stage_hls_playlist(
            media_url,
            stage_dir,
            transport=transport,
            resolver=resolver,
            allow_multisegment=False,
        )
    except (UnsupportedHlsStreamError, TranscriptionError):
        return None


async def normalize_stream_to_wav(
    media_url: str,
    wav_path: Path,
    *,
    max_duration_s: int = 9000,
    timeout_s: float = 600.0,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: HostResolver | None = None,
) -> None:
    """Stage a validated HTTPS HLS playlist locally and normalize to 16 kHz mono WAV via `ffmpeg`.

    Never grants `ffmpeg` network access: stages single-file `#EXT-X-BYTERANGE` or finite VOD
    multi-segment HLS playlists via bounded HTTPS streaming and runs `ffmpeg` strictly with
    `-protocol_whitelist file,crypto -allowed_extensions m3u8,key,ts`.
    """
    if not media_url.startswith("https://"):
        raise TranscriptionError("normalize_stream_to_wav requires an https:// URL")
    with tempfile.TemporaryDirectory(prefix="filings-hls-", dir=wav_path.parent) as hls_tmp:
        stage_dir = Path(hls_tmp)
        staged_playlist = await _stage_hls_playlist(
            media_url, stage_dir, transport=transport, resolver=resolver
        )
        cmd = [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-protocol_whitelist",
            "file,crypto",
            "-allowed_extensions",
            "m3u8,key,ts",
            "-t",
            str(max_duration_s),
            "-i",
            str(staged_playlist),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(wav_path),
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            raise TranscriptionError(f"ffmpeg unavailable: {exc}") from exc
        try:
            async with asyncio.timeout(timeout_s):
                _, stderr = await proc.communicate()
        except TimeoutError:
            _kill_group(proc)
            raise TranscriptionError("ffmpeg stream normalization timed out") from None
        if proc.returncode != 0 or not wav_path.exists() or wav_path.stat().st_size <= 44:
            err = (stderr or b"").decode("utf-8", errors="replace")[:300]
            raise TranscriptionError(f"ffmpeg stream failed ({proc.returncode}): {err}")


def _format_ts(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def parse_parakeet_segments(raw_json: bytes) -> list[TranscriptSegment]:
    """Parse Parakeet worker JSON output into ordered `TranscriptSegment` items.

    Supports both the native `local-transcriber` wire format
    (`{"source": {"kind": "parakeet"}, "transcription": [{"offsets": {"from": ms, "to": ms}, "text": ...}]}`)
    and generic `{"segments": [{"start": s, "end": s, "text": ...}]}` payloads.
    """
    data = json.loads(raw_json.decode("utf-8"))
    if isinstance(data, dict):
        items = data.get("transcription") if "transcription" in data else data.get("segments")
    else:
        items = data
    if not isinstance(items, list):
        raise TranscriptionError("unexpected parakeet JSON payload")
    segments: list[TranscriptSegment] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        text = " ".join(str(item.get("text") or "").split())
        if not text:
            continue
        offsets = item.get("offsets")
        if isinstance(offsets, dict):
            start = float(offsets.get("from") or 0.0) / 1000.0
            end = float(offsets.get("to") or offsets.get("from") or 0.0) / 1000.0
        else:
            start = float(item.get("start") or 0.0)
            end = float(item.get("end") or start)
        segments.append(TranscriptSegment(start=start, end=end, text=text))
    return segments


def segments_to_extracted_document(
    segments: Sequence[TranscriptSegment],
    *,
    converter_version: str = "1.0.0",
    chunk_seconds: int = 300,
) -> ExtractedDocument:
    """Group timestamped ASR segments into searchable `ts:MM:SS` sections."""
    if not segments:
        raise TranscriptionError("transcription produced zero speech segments")

    buckets: dict[int, list[TranscriptSegment]] = {}
    for seg in segments:
        bucket = max(0, int(seg.start // chunk_seconds))
        buckets.setdefault(bucket, []).append(seg)

    sections: list[ExtractedSection] = []
    md_parts: list[str] = []
    for ordinal, bucket_idx in enumerate(sorted(buckets)):
        group = buckets[bucket_idx]
        start_label = _format_ts(group[0].start)
        end_label = _format_ts(group[-1].end)
        locator = f"ts:{start_label}"
        title = f"Transcript {start_label}–{end_label}"
        lines = [f"[{_format_ts(s.start)}] {s.text}" for s in group]
        section_md = f"## {title}\n\n" + "\n\n".join(lines)
        sections.append(
            ExtractedSection(
                locator=locator,
                title=title,
                ordinal=ordinal,
                markdown=section_md,
                ocr_used=False,
            )
        )
        md_parts.append(section_md)

    return ExtractedDocument(
        converter_id=PARAKEET_MODEL_NAME,
        converter_version=converter_version,
        locator_kind="section",
        markdown="\n\n".join(md_parts) + "\n",
        sections=sections,
        page_count=None,
        ocr_pages=[],
        warnings=[],
    )
