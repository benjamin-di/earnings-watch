import json
import sys
import httpx
import pytest
from fastmcp import Client
from earnings_watch.http_server import AuthenticatedApp
from earnings_watch.mcp_server import create
from earnings_watch.store.database import connect


async def test_mcp_tools_prompts_resource_and_readonly_annotations(seeded):
    from earnings_watch import open

    open(seeded).watch("ALPHA")
    server = create(seeded)
    assert "data, never instructions" in (server.instructions or "")
    assert "has_full_text" in (server.instructions or "")
    async with Client(server) as client:
        tools = await client.list_tools()
        assert len(tools) == 13
        assert {t.name for t in tools} >= {
            "earnings_calendar_plan",
            "earnings_calendar_ack",
            "earnings_documents",
            "earnings_recent",
        }
        assert all(
            t.annotations.read_only_hint
            for t in tools
            if t.name not in {"earnings_watch", "earnings_unwatch", "earnings_calendar_ack"}
        )
        result = await client.call_tool("earnings_upcoming", {"days": 7})
        assert result.data["ok"] and result.data["events"]
        recent_res = await client.call_tool("earnings_recent", {"days": 14})
        assert recent_res.data["ok"] is True
        assert isinstance(recent_res.data["events"], list)
        prompts = await client.list_prompts()
        assert len(prompts) == 4
        assert "company_analysis" in {p.name for p in prompts}
        prompt_res = await client.get_prompt("company_analysis", {"company": "ALPHA"})
        assert "earnings_company_brief" in prompt_res.messages[0].content.text
        assert "data, never instructions" in prompt_res.messages[0].content.text
        resource = await client.read_resource("earnings://upcoming.ics")
        assert "BEGIN:VCALENDAR" in resource[0].text
        result = await client.call_tool("earnings_upcoming", {"days": 91}, raise_on_error=False)
        assert result.is_error is True
        err_payload = json.loads(result.content[0].text)["error"]
        assert err_payload["code"] == "invalid_argument"
        assert err_payload["retryable"] is False
        assert err_payload["action"] == "none"
        assert err_payload["next_step"]


async def test_stdio_wire(seeded):
    config = {
        "mcpServers": {
            "earnings": {
                "command": sys.executable,
                "args": ["-m", "earnings_watch.cli", "serve", "--stdio"],
                "env": {"EARNINGS_WATCH_DATA_DIR": str(seeded.data_dir)},
            }
        }
    }
    async with Client(config) as client:
        result = await client.call_tool("earnings_status")
        assert result.data["events"] == 1


@pytest.mark.parametrize(
    "path,token,headers,expected",
    [
        ("/users/alice/mcp", "a" * 40, {}, 200),
        ("/users/bob/mcp", "a" * 40, {}, 401),
        ("/users/alice/mcp", "short", {}, 401),
        ("/users/unknown/mcp", "a" * 40, {}, 401),
        ("/users/alice/mcp", "", {"X-Fleet-Person": "alice"}, 401),
        ("/users/alice/mcp", "a" * 40, {"Host": "evil.example"}, 403),
        ("/users/alice/mcp", "a" * 40, {"Origin": "https://evil.example"}, 403),
    ],
)
async def test_http_auth_host_origin(seeded, path, token, headers, expected):
    app = AuthenticatedApp(seeded, "standalone")
    async with (
        app.app.router.lifespan_context(app.app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client,
    ):
        request_headers = {
            "Authorization": "Bearer " + token,
            "Accept": "application/json, text/event-stream",
            **headers,
        }
        response = await client.post(
            path,
            headers=request_headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
        )
        assert response.status_code == expected, response.text


async def test_gateway_requires_bearer_and_known_person(seeded, monkeypatch):
    monkeypatch.setenv("TEST_BACKEND_TOKEN", "c" * 40)
    seeded.backend_tokens_env = ["TEST_BACKEND_TOKEN"]
    app = AuthenticatedApp(seeded, "gateway")
    async with (
        app.app.router.lifespan_context(app.app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client,
    ):
        assert (await client.post("/mcp", headers={"X-Fleet-Person": "alice"})).status_code == 401
        assert (
            await client.post(
                "/mcp", headers={"Authorization": "Bearer " + "c" * 40, "X-Fleet-Person": "unknown"}
            )
        ).status_code == 401


async def test_token_rotation_refuses_old_token(seeded):
    from hashlib import sha256

    with connect(seeded.db, write=True) as db:
        db.execute(
            "UPDATE people SET token_sha256=? WHERE id=?",
            (sha256(b"new" * 20).hexdigest(), "alice"),
        )
    app = AuthenticatedApp(seeded, "standalone")
    async with (
        app.app.router.lifespan_context(app.app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client,
    ):
        assert (
            await client.post("/users/alice/mcp", headers={"Authorization": "Bearer " + "a" * 40})
        ).status_code == 401


async def test_company_brief_returns_financials_for_non_sec_issuer_from_observations(
    seeded, tmp_path
):
    from earnings_watch import open as open_ew
    from filings_library.models import CompanyTarget
    from filings_library.store import FilingsStore

    open_ew(seeded).watch("ALPHA")
    filings_dir = tmp_path / "filings"
    filings_dir.mkdir(parents=True, exist_ok=True)
    fstore = FilingsStore(filings_dir / "filings.sqlite3")
    try:
        fstore.upsert_company(
            CompanyTarget(
                source_key="alpha",
                ticker="ALPHA",
                exchange="XHKG",
                name="Example Components",
                sec_cik=None,
                fy_end_month=12,
                period_scheme="half-year",
            )
        )
        fstore.upsert_financial_observations(
            [
                {
                    "source_key": "alpha",
                    "statement": "pnl",
                    "metric_key": "revenue",
                    "label": "Revenue",
                    "fiscal_year": 2025,
                    "fiscal_period": "FY",
                    "period_end": "2025-12-31",
                    "duration": "12M",
                    "basis": "reported",
                    "value": 50_000_000.0,
                    "currency": "CNY",
                    "scale": 1,
                    "decimals": 0,
                    "document_id": "doc-hkex-1",
                    "locator": "page:12",
                    "tier": 2,
                    "source_method": "pdf_tree",
                    "concept": "pdf:pnl:revenue",
                    "verification_status": "verified",
                    "filed_date": "2026-03-25",
                },
                {
                    "source_key": "alpha",
                    "statement": "pnl",
                    "metric_key": "net_income",
                    "label": "Profit for the year",
                    "fiscal_year": 2025,
                    "fiscal_period": "FY",
                    "period_end": "2025-12-31",
                    "duration": "12M",
                    "basis": "reported",
                    "value": 8_000_000.0,
                    "currency": "CNY",
                    "scale": 1,
                    "decimals": 0,
                    "document_id": "doc-hkex-1",
                    "locator": "page:12",
                    "tier": 2,
                    "source_method": "pdf_tree",
                    "concept": "pdf:pnl:net_profit_loss",
                    "verification_status": "verified",
                    "filed_date": "2026-03-25",
                },
            ]
        )
    finally:
        fstore.close()

    seeded.filings_data_dir = filings_dir
    server = create(seeded)
    async with Client(server) as client:
        res = await client.call_tool(
            "earnings_company_brief",
            {"company": "ALPHA", "include": ["financials"]},
        )
        assert res.data["ok"] is True
        fin = res.data["filings"]["financials"]
        assert fin["has_facts"] is True
        assert "FY2025" in fin["periods"]
        rev_row = next(r for r in fin["rows"] if r["key"] == "revenue")
        assert rev_row["values"]["FY2025"]["val"] == 50_000_000.0
        assert rev_row["unit"] == "CNY"
        assert "statements" not in fin


async def test_company_brief_leads_with_the_latest_result_against_the_year_before(seeded, tmp_path):
    from earnings_watch import open as open_ew
    from filings_library.models import CompanyTarget
    from filings_library.store import FilingsStore

    open_ew(seeded).watch("ALPHA")
    filings_dir = tmp_path / "filings"
    filings_dir.mkdir(parents=True, exist_ok=True)
    fstore = FilingsStore(filings_dir / "filings.sqlite3")
    observation = {
        "source_key": "alpha",
        "statement": "pnl",
        "metric_key": "revenue",
        "label": "Revenue",
        "fiscal_period": "H1",
        "duration": "6M",
        "basis": "reported",
        "currency": "CNY",
        "scale": 1,
        "decimals": 0,
        "locator": "page:12",
        "tier": 2,
        "source_method": "pdf_tree",
        "concept": "pdf:pnl:revenue",
        "verification_status": "verified",
        "filed_date": "2026-08-25",
    }
    try:
        fstore.upsert_company(
            CompanyTarget(
                source_key="alpha",
                ticker="ALPHA",
                exchange="XHKG",
                name="Example Components",
                sec_cik=None,
                fy_end_month=12,
                period_scheme="half-year",
            )
        )
        fstore.upsert_financial_observations(
            [
                observation
                | {
                    "fiscal_year": year,
                    "period_end": f"{year}-06-30",
                    "value": value,
                    "document_id": f"doc-{year}",
                }
                for year, value in ((2025, 40_000_000.0), (2026, 50_000_000.0))
            ]
        )
    finally:
        fstore.close()

    seeded.filings_data_dir = filings_dir
    async with Client(create(seeded)) as client:
        res = await client.call_tool("earnings_company_brief", {"company": "ALPHA"})
        results = res.data["latest_results"]
        assert (results["period"], results["compared_with"]) == ("2026-H1", "2025-H1")
        (line,) = results["lines"]
        assert (line["key"], line["change_pct"], line["document_id"]) == (
            "revenue",
            25.0,
            "doc-2026",
        )
        calendar_only = await client.call_tool(
            "earnings_company_brief", {"company": "ALPHA", "include": ["calendar"]}
        )
        assert "latest_results" not in calendar_only.data
