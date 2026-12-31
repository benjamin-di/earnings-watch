"""RFC 5280 AIA intermediate certificate recovery for incomplete TLS chains.

When an origin server omits an intermediate CA certificate (OpenSSL verify codes
20/21: unable to get local issuer certificate / unable to verify the first
certificate), browsers chase the leaf certificate's Authority Information Access
(CA Issuers) URI. This module performs that same bounded, SSRF-safe recovery
while keeping full system-root chain and hostname verification enabled.
"""

from __future__ import annotations

import asyncio
import os
import socket
import ssl
from urllib.parse import urlsplit

import httpx

from filings_library.url_safety import HostResolver, UnsafeUrlError, validate_public_https_url

# DER encoding of OID 1.3.6.1.5.5.7.48.2 (id-ad-caIssuers)
_OID_CA_ISSUERS_DER = b"\x06\x08\x2b\x06\x01\x05\x05\x07\x30\x02"
_MAX_AIA_URIS = 2
_MAX_AIA_CERT_BYTES = 65_536
_MAX_CACHE_ENTRIES = 64

_aia_context_cache: dict[tuple[str, int], ssl.SSLContext | None] = {}


def clear_aia_cache() -> None:
    """Clear the in-process AIA SSLContext cache (mainly for tests)."""
    _aia_context_cache.clear()


def is_missing_issuer_ssl_error(exc: BaseException) -> bool:
    """Return True if `exc` (or its cause chain) is a missing-intermediate TLS error."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLCertVerificationError):
            code = getattr(cur, "verify_code", None)
            if code in (20, 21):
                return True
            msg = str(cur).lower()
            if (
                "unable to get local issuer certificate" in msg
                or "unable to verify the first certificate" in msg
            ):
                return True
        msg = str(cur).lower()
        if (
            "unable to get local issuer certificate" in msg
            or "unable to verify the first certificate" in msg
        ):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _read_der_length(buf: bytes, pos: int) -> tuple[int, int] | None:
    if pos >= len(buf):
        return None
    first = buf[pos]
    if first < 0x80:
        return first, pos + 1
    num_bytes = first & 0x7F
    if num_bytes == 0 or num_bytes > 4 or pos + 1 + num_bytes > len(buf):
        return None
    length = int.from_bytes(buf[pos + 1 : pos + 1 + num_bytes], "big")
    return length, pos + 1 + num_bytes


def extract_aia_ca_issuer_uris(cert_der: bytes) -> list[str]:
    """Extract up to 2 HTTP(S) CA Issuers URIs from a DER-encoded X.509 certificate."""
    uris: list[str] = []
    seen: set[str] = set()
    start = 0
    while len(uris) < _MAX_AIA_URIS:
        idx = cert_der.find(_OID_CA_ISSUERS_DER, start)
        if idx == -1:
            break
        pos = idx + len(_OID_CA_ISSUERS_DER)
        start = pos
        if pos >= len(cert_der) or cert_der[pos] != 0x86:
            continue
        parsed = _read_der_length(cert_der, pos + 1)
        if parsed is None:
            continue
        length, val_start = parsed
        if length <= 0 or val_start + length > len(cert_der):
            continue
        try:
            uri = cert_der[val_start : val_start + length].decode("ascii").strip()
        except UnicodeDecodeError:
            continue
        if uri.startswith(("http://", "https://")) and uri not in seen:
            seen.add(uri)
            uris.append(uri)
    return uris


def _should_bypass_proxy(host: str) -> bool:
    raw = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    norm = host.lower().rstrip(".")
    for entry in raw.split(","):
        token = entry.strip().lower().lstrip(".")
        if not token:
            continue
        if token == "*" or norm == token or norm.endswith("." + token):
            return True
    return False


def _open_tcp_or_proxy_tunnel(host: str, port: int, timeout: float) -> socket.socket:
    proxy_url = (
        ""
        if _should_bypass_proxy(host)
        else (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or "").strip()
    )
    if proxy_url:
        parsed = urlsplit(proxy_url)
        proxy_host = parsed.hostname
        proxy_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if proxy_host:
            sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
            try:
                req = (
                    f"CONNECT {host}:{port} HTTP/1.1\r\n"
                    f"Host: {host}:{port}\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("ascii")
                sock.sendall(req)
                buf = bytearray()
                while b"\r\n\r\n" not in buf and len(buf) < 8192:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    buf.extend(chunk)
                status_line = bytes(buf).split(b"\r\n", 1)[0]
                if b" 200 " not in status_line:
                    sock.close()
                    raise OSError(f"Proxy CONNECT failed: {status_line!r}")
                return sock
            except Exception:
                sock.close()
                raise
    return socket.create_connection((host, port), timeout=timeout)


def _fetch_peer_leaf_der(host: str, port: int = 443, timeout: float = 10.0) -> bytes | None:
    """Perform a handshake-only TLS connect to read the peer's leaf DER certificate."""
    sock = _open_tcp_or_proxy_tunnel(host, port, timeout)
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with ctx.wrap_socket(sock, server_hostname=host) as ssock:
            return ssock.getpeercert(binary_form=True)
    finally:
        try:
            sock.close()
        except OSError:
            pass


async def build_aia_ssl_context(
    host: str,
    *,
    port: int = 443,
    timeout: float = 10.0,
    resolver: HostResolver | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    peer_cert_der: bytes | None = None,
) -> ssl.SSLContext | None:
    """Build a verifying SSLContext augmented with AIA CA Issuers intermediates.

    Full system-root chain and hostname verification remain strictly enabled;
    OpenSSL still rejects any intermediate that does not chain to a trusted root.
    """
    cache_key = (host.lower().rstrip("."), port)
    if peer_cert_der is None and http_transport is None and cache_key in _aia_context_cache:
        return _aia_context_cache[cache_key]

    try:
        leaf_der = (
            peer_cert_der
            if peer_cert_der is not None
            else await asyncio.to_thread(_fetch_peer_leaf_der, cache_key[0], port, timeout)
        )
    except Exception:
        return None
    if not leaf_der:
        return None

    uris = extract_aia_ca_issuer_uris(leaf_der)
    if not uris:
        return None

    pem_chunks: list[str] = []
    async with httpx.AsyncClient(
        transport=http_transport,
        timeout=timeout,
        follow_redirects=False,
    ) as client:
        for raw_uri in uris:
            try:
                safe_uri = validate_public_https_url(
                    raw_uri,
                    allow_http_in_tests=True,
                    allowed_ports=(80, 443),
                    resolver=resolver,
                )
            except UnsafeUrlError:
                continue
            try:
                async with client.stream("GET", safe_uri) as resp:
                    if resp.status_code != 200:
                        continue
                    chunks = bytearray()
                    too_large = False
                    async for chunk in resp.aiter_bytes():
                        if len(chunks) + len(chunk) > _MAX_AIA_CERT_BYTES:
                            too_large = True
                            break
                        chunks.extend(chunk)
                    if too_large or not chunks:
                        continue
                    body = bytes(chunks)
                if b"-----BEGIN CERTIFICATE-----" in body:
                    pem_chunks.append(body.decode("ascii", errors="strict"))
                else:
                    pem_chunks.append(ssl.DER_cert_to_PEM_cert(body))
            except Exception:
                continue

    if not pem_chunks:
        return None

    ctx = ssl.create_default_context()
    try:
        ctx.load_verify_locations(cadata="\n".join(pem_chunks))
    except ssl.SSLError:
        return None

    if peer_cert_der is None and http_transport is None:
        if len(_aia_context_cache) >= _MAX_CACHE_ENTRIES:
            _aia_context_cache.clear()
        _aia_context_cache[cache_key] = ctx
    return ctx
