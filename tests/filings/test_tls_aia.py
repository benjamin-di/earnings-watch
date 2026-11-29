"""Tests for RFC 5280 AIA intermediate certificate recovery."""

from __future__ import annotations

import ssl

import httpx
import pytest

from filings_library.tls_aia import (
    build_aia_ssl_context,
    clear_aia_cache,
    extract_aia_ca_issuer_uris,
    is_missing_issuer_ssl_error,
)


def _encode_aia_der(uri: str) -> bytes:
    encoded = uri.encode("ascii")
    oid = b"\x06\x08\x2b\x06\x01\x05\x05\x07\x30\x02"
    if len(encoded) < 0x80:
        length_bytes = bytes([len(encoded)])
    else:
        raw_len = len(encoded).to_bytes((len(encoded).bit_length() + 7) // 8, "big")
        length_bytes = bytes([0x80 | len(raw_len)]) + raw_len
    return b"\x30\x82\x01\x00" + oid + b"\x86" + length_bytes + encoded + b"\x00\x00"


def test_extract_aia_ca_issuer_uris_parses_short_and_long_der():
    short_uri = "http://ca.example.com/intermediate.crt"
    long_uri = "http://ca.example.com/" + ("a" * 130) + ".crt"
    blob = _encode_aia_der(short_uri) + _encode_aia_der(long_uri)
    assert extract_aia_ca_issuer_uris(blob) == [short_uri, long_uri]


def test_is_missing_issuer_ssl_error_matches_codes_and_rejects_other_errors():
    err20 = ssl.SSLCertVerificationError(1, "unable to get local issuer certificate")
    err20.verify_code = 20
    wrapped = httpx.ConnectError("connect failed")
    wrapped.__cause__ = err20
    assert is_missing_issuer_ssl_error(wrapped) is True

    err_exp = ssl.SSLCertVerificationError(1, "certificate has expired")
    err_exp.verify_code = 10
    wrapped_exp = httpx.ConnectError("expired")
    wrapped_exp.__cause__ = err_exp
    assert is_missing_issuer_ssl_error(wrapped_exp) is False


@pytest.mark.asyncio
async def test_build_aia_ssl_context_blocks_private_aia_uri():
    clear_aia_cache()
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, content=b"should-not-fetch")

    cert_der = _encode_aia_der("http://127.0.0.1/internal.crt")
    ctx = await build_aia_ssl_context(
        "ir.example.com",
        peer_cert_der=cert_der,
        http_transport=httpx.MockTransport(handler),
        resolver=lambda host, port: ["127.0.0.1"],
    )
    assert ctx is None
    assert called is False


@pytest.mark.asyncio
async def test_build_aia_ssl_context_loads_valid_pem_intermediate_and_keeps_verify():
    clear_aia_cache()
    # Extract a real PEM cert from the system default CA bundle as a syntactically valid test cert
    default_ctx = ssl.create_default_context()
    ca_ders = default_ctx.get_ca_certs(binary_form=True)
    if not ca_ders:
        import certifi

        ca_ders = ssl.create_default_context(cafile=certifi.where()).get_ca_certs(binary_form=True)
    assert ca_ders, "CA store should contain at least one certificate"
    sample_der = ca_ders[0]

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://ca.example.com/intermediate.crt"
        return httpx.Response(200, content=sample_der)

    cert_der = _encode_aia_der("http://ca.example.com/intermediate.crt")
    ctx = await build_aia_ssl_context(
        "ir.example.com",
        peer_cert_der=cert_der,
        http_transport=httpx.MockTransport(handler),
        resolver=lambda host, port: ["93.184.216.34"],
    )
    assert ctx is not None
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
