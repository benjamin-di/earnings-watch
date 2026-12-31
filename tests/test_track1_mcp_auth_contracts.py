"""Fail-first regression tests for Track 1 Slice D: MCP @envelope & duplicate bearer auth."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fastmcp.exceptions import ToolError

from earnings_watch.connections import create_app
from earnings_watch.errors import EarningsError
from earnings_watch.mcp_server import create, person_context
from earnings_watch.model.sources import FetchStrategy, PeriodScheme, Source
from earnings_watch.settings import Settings
from earnings_watch.store.database import Catalogue, add_person, initialize, sync_holdings
from earnings_watch.store.market import init_market_db, upsert_bars, upsert_instrument


def _make_settings(tmp_path: Path) -> Settings:
    settings = Settings(
        data_dir=tmp_path,
        directory_required=False,
        targets_tokens_env=["EARNINGS_TARGETS_TOKEN"],
        library_targets_tokens_env=["EARNINGS_LIBRARY_TARGETS_TOKEN"],
    )
    initialize(settings.db)
    init_market_db(settings.market_db)
    return settings


def test_earnings_market_data_enveloped_ok_error_and_size_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path)
    add_person(settings.db, "alice")
    Catalogue(settings.db).put_source(
        Source(
            key="example-corp",
            issuer="Example Corp",
            ticker="EXMP",
            exchange="XNYS",
            name="Example Corp",
            isin="US1234567890",
            sec_cik=123456,
            calendar_url="https://ir.example.com/calendar",
            fetch=FetchStrategy.PLAIN,
            period_scheme=PeriodScheme.CALENDAR_Q,
            fy_end_month=12,
        )
    )
    sync_holdings(settings.db, "alice", "portfolio", [{"ticker": "EXMP", "exchange": ""}])
    upsert_instrument(
        settings.market_db,
        source_key="example-corp",
        market_symbol="EXMP",
        market_exchange="XNYS",
        currency="USD",
        status="ok",
        market_cap=10_000_000_000.0,
        shares_outstanding=100_000_000.0,
        provider="yfinance (EXMP)",
        updated_at="2026-11-30T00:00:00+00:00",
    )
    upsert_bars(
        settings.market_db,
        "example-corp",
        [
            {
                "trade_date": "2026-11-26",
                "close_raw": 100.0,
                "adj_close": 100.0,
                "volume": 1000.0,
                "currency": "USD",
                "provider": "yfinance (EXMP)",
            }
        ],
    )

    server = create(settings)
    tok = person_context.set("alice")
    try:
        mkt_tool = asyncio.run(server.get_tool("earnings_market_data"))
        assert mkt_tool is not None

        # 1. Normal call includes "ok": True from @envelope.
        res = mkt_tool.fn(company="EXMP", period="1y")
        assert res["ok"] is True
        assert res["status"] == "ok"

        # 2. EarningsError is mapped to structured ToolError.
        from earnings_watch.service import PersonService

        def _boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise EarningsError("not_found", "unknown issuer")

        with monkeypatch.context() as mp:
            mp.setattr(PersonService, "company_brief_calendar", _boom)
            with pytest.raises(ToolError) as exc_info:
                mkt_tool.fn(company="EXMP", period="1y")
        envelope_err = json.loads(str(exc_info.value))
        assert envelope_err["ok"] is False
        assert envelope_err["error"]["code"] == "not_found"
    finally:
        person_context.reset(tok)

    # 3. Oversized payload (> 128 KiB MAX_RESPONSE) raises structured over_cap ToolError.
    from earnings_watch.engine import market as market_mod

    monkeypatch.setattr(
        market_mod,
        "build_market_payload",
        lambda **kwargs: {"status": "ok", "blob": "X" * (140 * 1024)},
    )
    server2 = create(settings)
    tok2 = person_context.set("alice")
    try:
        mkt_tool2 = asyncio.run(server2.get_tool("earnings_market_data"))
        assert mkt_tool2 is not None
        with pytest.raises(ToolError) as cap_exc:
            mkt_tool2.fn(company="EXMP", period="1y")
        cap_err = json.loads(str(cap_exc.value))
        assert cap_err["ok"] is False
        assert cap_err["error"]["code"] == "over_cap"
    finally:
        person_context.reset(tok2)


@pytest.mark.asyncio
async def test_internal_routes_reject_duplicate_authorization_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    targets_tok = "t" * 40
    library_tok = "l" * 40
    monkeypatch.setenv("EARNINGS_TARGETS_TOKEN", targets_tok)
    monkeypatch.setenv("EARNINGS_LIBRARY_TARGETS_TOKEN", library_tok)

    settings = _make_settings(tmp_path)
    app = create_app(settings, directory=None)

    async def _raw_asgi_status(
        method: str, path: str, headers: list[tuple[bytes, bytes]], body: bytes = b""
    ) -> int:
        status_holder: list[int] = []
        sent_body = False

        async def receive() -> dict[str, Any]:
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                status_holder.append(int(message["status"]))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": [(b"host", b"localhost"), *headers],
            "client": ("127.0.0.1", 12345),
            "server": ("localhost", 80),
        }
        await app(scope, receive, send)
        assert status_holder
        return status_holder[0]

    # Single valid Authorization works (non-401) for all 4 routes,
    # while duplicate Authorization headers MUST return 401 even when one is valid.
    routes = [
        ("GET", "/internal/targets", targets_tok, b""),
        ("POST", "/internal/news-links", targets_tok, b'{"links":[]}'),
        ("GET", "/internal/library-targets", library_tok, b""),
        ("GET", "/internal/ir-assets/asset_001/download", library_tok, b""),
    ]

    for method, path, valid_tok, body in routes:
        # Sanity: single valid token is authenticated (not 401).
        single_status = await _raw_asgi_status(
            method,
            path,
            [(b"authorization", f"Bearer {valid_tok}".encode("ascii"))],
            body=body,
        )
        assert single_status != 401, f"expected {path} to accept single valid bearer"

        # Duplicate Authorization (invalid first, valid second) -> 401.
        dup1 = await _raw_asgi_status(
            method,
            path,
            [
                (b"authorization", b"Bearer " + b"x" * 40),
                (b"authorization", f"Bearer {valid_tok}".encode("ascii")),
            ],
            body=body,
        )
        assert dup1 == 401, f"{path} accepted duplicate Authorization (invalid, valid)"

        # Duplicate Authorization (valid first, invalid second) -> 401.
        dup2 = await _raw_asgi_status(
            method,
            path,
            [
                (b"authorization", f"Bearer {valid_tok}".encode("ascii")),
                (b"authorization", b"Bearer " + b"y" * 40),
            ],
            body=body,
        )
        assert dup2 == 401, f"{path} accepted duplicate Authorization (valid, invalid)"

        # Duplicate identical valid Authorization headers -> 401.
        dup3 = await _raw_asgi_status(
            method,
            path,
            [
                (b"authorization", f"Bearer {valid_tok}".encode("ascii")),
                (b"authorization", f"Bearer {valid_tok}".encode("ascii")),
            ],
            body=body,
        )
        assert dup3 == 401, f"{path} accepted duplicate identical Authorization headers"
