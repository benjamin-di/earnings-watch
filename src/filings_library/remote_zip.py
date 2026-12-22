"""HTTP Range-based remote ZIP selective entry extractor.

Reads only the ZIP End-of-Central-Directory (EOCD), Central Directory, and requested entries
via HTTP `Range` (`206 Partial Content`) so 40-100 KB of XBRL linkbases can be extracted from
a 50 MB ESEF archive without downloading the full ZIP.
"""

from __future__ import annotations

import io
import struct
import zipfile
import zlib
from collections.abc import Callable
from typing import Any

import httpx

from filings_library.esef_http import ask_index
from filings_library.url_safety import HostResolver, validate_public_https_url

_EOCD_SIG = b"PK\x05\x06"
_CD_SIG = b"PK\x01\x02"
_LOCAL_SIG = b"PK\x03\x04"
_EOCD_TAIL_BYTES = 65_536
_LOCAL_EXTRA_PAD = 512


def _parse_central_directory(cd: bytes) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    pos = 0
    total = len(cd)
    while pos + 46 <= total and cd[pos : pos + 4] == _CD_SIG:
        (
            _sig,
            _ver_made,
            _ver_need,
            _flags,
            comp_method,
            _mtime,
            _mdate,
            _crc,
            comp_sz,
            uncomp_sz,
            fname_len,
            extra_len,
            comm_len,
            _disk,
            _iattr,
            _eattr,
            rel_off,
        ) = struct.unpack_from("<4sHHHHHHIIIHHHHHII", cd, pos)
        name_start = pos + 46
        name_end = name_start + fname_len
        if name_end > total:
            break
        fname = cd[name_start:name_end].decode("utf-8", errors="replace")
        entries.append(
            {
                "name": fname,
                "comp_method": comp_method,
                "comp_size": comp_sz,
                "uncomp_size": uncomp_sz,
                "rel_offset": rel_off,
            }
        )
        pos = name_end + extra_len + comm_len
    return entries


def _decompress_entry(comp_method: int, raw: bytes, max_uncompressed_bytes: int) -> bytes:
    if comp_method == 0:
        if len(raw) > max_uncompressed_bytes:
            raise ValueError("ZIP entry exceeds uncompressed byte cap")
        return raw
    if comp_method == 8:
        decomp = zlib.decompressobj(-15)
        out = decomp.decompress(raw, max_uncompressed_bytes + 1)
        if len(out) > max_uncompressed_bytes:
            raise ValueError("ZIP entry exceeds uncompressed byte cap")
        return out
    raise ValueError(f"Unsupported ZIP compression method: {comp_method}")


async def fetch_remote_zip_entries(
    client: httpx.AsyncClient,
    url: str,
    predicate: Callable[[str], bool],
    *,
    allowed_hosts: frozenset[str],
    resolver: HostResolver | None = None,
    max_entry_uncompressed_bytes: int = 15_000_000,
    max_full_fallback_bytes: int = 5_000_000,
) -> dict[str, bytes]:
    """Fetch only entries matching `predicate(filename)` from a remote ZIP using HTTP `Range`."""
    safe_url = validate_public_https_url(url, allowed_hosts=allowed_hosts, resolver=resolver)

    head = await ask_index(client, safe_url, method="HEAD")
    head.raise_for_status()
    raw_len = head.headers.get("content-length") or ""
    accept_ranges = (head.headers.get("accept-ranges") or "").lower()
    size = int(raw_len) if raw_len.isdigit() else 0

    if size <= 0 or "bytes" not in accept_ranges:
        if 0 < size <= max_full_fallback_bytes:
            resp = await ask_index(client, safe_url)
            resp.raise_for_status()
            out: dict[str, bytes] = {}
            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                for info in zf.infolist():
                    if info.is_dir() or not predicate(info.filename):
                        continue
                    if info.file_size > max_entry_uncompressed_bytes:
                        continue
                    out[info.filename] = zf.read(info.filename)
            return out
        return {}

    async def _get_range(start: int, end: int) -> bytes:
        r = await ask_index(client, safe_url, headers={"Range": f"bytes={start}-{end}"})
        if r.status_code not in (200, 206):
            r.raise_for_status()
        return r.content

    tail_start = max(0, size - _EOCD_TAIL_BYTES)
    tail = await _get_range(tail_start, size - 1)
    eocd_off = tail.rfind(_EOCD_SIG)
    if eocd_off < 0 or eocd_off + 22 > len(tail):
        return {}

    _sig, _disk, _cd_disk, _d_cnt, _t_cnt, cd_size, cd_offset, _comm_len = struct.unpack_from(
        "<4sHHHHIIH", tail, eocd_off
    )
    if cd_size <= 0 or cd_offset + cd_size > size:
        return {}

    cd = await _get_range(cd_offset, cd_offset + cd_size - 1)
    entries = _parse_central_directory(cd)

    result: dict[str, bytes] = {}
    for ent in entries:
        fname = str(ent["name"])
        if fname.endswith("/") or not predicate(fname):
            continue
        uncomp_sz = int(ent["uncomp_size"])
        comp_sz = int(ent["comp_size"])
        if uncomp_sz > max_entry_uncompressed_bytes or comp_sz <= 0:
            continue
        rel_off = int(ent["rel_offset"])
        fetch_end = min(
            size - 1, rel_off + 30 + len(fname.encode("utf-8")) + _LOCAL_EXTRA_PAD + comp_sz
        )
        chunk = await _get_range(rel_off, fetch_end)
        if len(chunk) < 30 or chunk[:4] != _LOCAL_SIG:
            continue
        _, _, _, _, _, _, _, _, _, lf_len, lx_len = struct.unpack_from("<4sHHHHHIIIHH", chunk, 0)
        data_start = 30 + lf_len + lx_len
        data_end = data_start + comp_sz
        if data_end > len(chunk):
            # Re-fetch exact range if local extra field exceeded pad
            chunk = await _get_range(rel_off, rel_off + data_end - 1)
        raw_payload = chunk[data_start:data_end]
        try:
            result[fname] = _decompress_entry(
                int(ent["comp_method"]), raw_payload, max_entry_uncompressed_bytes
            )
        except Exception:
            continue

    return result


__all__ = ["fetch_remote_zip_entries"]
