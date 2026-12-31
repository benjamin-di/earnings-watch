"""HTTP Range-based remote ZIP selective entry extractor.

Reads only the ZIP End-of-Central-Directory (EOCD), Central Directory, and requested entries
via HTTP `Range` (`206 Partial Content`) so 40-100 KB of XBRL linkbases can be extracted from
a 50 MB ESEF archive without downloading the full ZIP.
"""

from __future__ import annotations

import io
import re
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
_MAX_CD_BYTES = 8 * 1024 * 1024
_READ_CHUNK_BYTES = 65_536
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)


def _parse_content_range(header: str | None) -> tuple[int, int, int | None] | None:
    if not header:
        return None
    m = _CONTENT_RANGE_RE.match(header.strip())
    if m is None:
        return None
    cr_start = int(m.group(1))
    cr_end = int(m.group(2))
    raw_total = m.group(3)
    cr_total = None if raw_total == "*" else int(raw_total)
    if cr_start > cr_end:
        return None
    if cr_total is not None and cr_end >= cr_total:
        return None
    return cr_start, cr_end, cr_total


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
    max_cd_bytes: int = _MAX_CD_BYTES,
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
            resp = await ask_index(client, safe_url, max_bytes=max_full_fallback_bytes)
            resp.raise_for_status()
            out: dict[str, bytes] = {}
            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                for info in zf.infolist():
                    if info.is_dir() or not predicate(info.filename):
                        continue
                    if info.file_size > max_entry_uncompressed_bytes:
                        continue
                    try:
                        with zf.open(info, "r") as member:
                            buf = bytearray()
                            while True:
                                piece = member.read(_READ_CHUNK_BYTES)
                                if not piece:
                                    break
                                if len(buf) + len(piece) > max_entry_uncompressed_bytes:
                                    raise ValueError("ZIP entry exceeds uncompressed byte cap")
                                buf.extend(piece)
                            out[info.filename] = bytes(buf)
                    except ValueError:
                        continue
            return out
        return {}

    async def _get_range(start: int, end: int, *, max_range_bytes: int) -> bytes:
        if start < 0 or end < start or end >= size:
            raise ValueError("Invalid byte range requested")
        expected_len = end - start + 1
        if expected_len > max_range_bytes:
            raise ValueError("Requested byte range exceeds cap")
        r = await ask_index(
            client,
            safe_url,
            headers={"Range": f"bytes={start}-{end}"},
            max_bytes=expected_len,
        )
        if r.status_code == 206:
            parsed_cr = _parse_content_range(r.headers.get("content-range"))
            if parsed_cr is None:
                raise ValueError("Missing or malformed Content-Range on 206 response")
            cr_start, cr_end, cr_total = parsed_cr
            if cr_start != start or cr_end != end:
                raise ValueError("Content-Range does not match requested byte span")
            if cr_total is not None and cr_total != size:
                raise ValueError("Content-Range total does not match resource size")
            if len(r.content) != expected_len:
                raise ValueError("206 response length does not match requested byte span")
            return r.content
        if r.status_code == 200:
            if (
                start != 0
                or len(r.content) != expected_len
                or len(r.content) > max_full_fallback_bytes
            ):
                raise ValueError("Unexpected 200 OK response to byte-range request")
            return r.content
        r.raise_for_status()
        raise ValueError(f"Unexpected status {r.status_code} for byte-range request")

    tail_start = max(0, size - _EOCD_TAIL_BYTES)
    tail = await _get_range(tail_start, size - 1, max_range_bytes=_EOCD_TAIL_BYTES)
    eocd_off = tail.rfind(_EOCD_SIG)
    if eocd_off < 0 or eocd_off + 22 > len(tail):
        return {}

    _sig, _disk, _cd_disk, _d_cnt, _t_cnt, cd_size, cd_offset, _comm_len = struct.unpack_from(
        "<4sHHHHIIH", tail, eocd_off
    )
    if cd_size <= 0 or cd_size > max_cd_bytes or cd_offset + cd_size > size:
        return {}

    cd = await _get_range(cd_offset, cd_offset + cd_size - 1, max_range_bytes=max_cd_bytes)
    entries = _parse_central_directory(cd)

    max_comp_fetch_bytes = max_entry_uncompressed_bytes + 65_536
    result: dict[str, bytes] = {}
    for ent in entries:
        fname = str(ent["name"])
        if fname.endswith("/") or not predicate(fname):
            continue
        uncomp_sz = int(ent["uncomp_size"])
        comp_sz = int(ent["comp_size"])
        if (
            uncomp_sz > max_entry_uncompressed_bytes
            or comp_sz <= 0
            or comp_sz > max_comp_fetch_bytes
        ):
            continue
        rel_off = int(ent["rel_offset"])
        if rel_off < 0 or rel_off >= size:
            continue
        fetch_end = min(
            size - 1, rel_off + 30 + len(fname.encode("utf-8")) + _LOCAL_EXTRA_PAD + comp_sz
        )
        if fetch_end - rel_off + 1 > max_comp_fetch_bytes + 65_536:
            continue
        chunk = await _get_range(rel_off, fetch_end, max_range_bytes=max_comp_fetch_bytes + 65_536)
        if len(chunk) < 30 or chunk[:4] != _LOCAL_SIG:
            continue
        _, _, _, _, _, _, _, _, _, lf_len, lx_len = struct.unpack_from("<4sHHHHHIIIHH", chunk, 0)
        data_start = 30 + lf_len + lx_len
        data_end = data_start + comp_sz
        if data_end > max_comp_fetch_bytes + 65_536 or rel_off + data_end > size:
            continue
        if data_end > len(chunk):
            # Re-fetch exact range if local extra field exceeded pad
            chunk = await _get_range(
                rel_off, rel_off + data_end - 1, max_range_bytes=max_comp_fetch_bytes + 65_536
            )
        raw_payload = chunk[data_start:data_end]
        try:
            result[fname] = _decompress_entry(
                int(ent["comp_method"]), raw_payload, max_entry_uncompressed_bytes
            )
        except Exception:
            continue

    return result


__all__ = ["fetch_remote_zip_entries"]
