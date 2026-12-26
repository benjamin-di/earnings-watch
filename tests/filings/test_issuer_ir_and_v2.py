"""Tests for v2 targets compatibility and transcript/statements roles."""

from __future__ import annotations

import httpx

from filings_library.adapters.earnings_watch import EarningsWatchAdapter
from filings_library.models import (
    FormFamily,
)
from filings_library.targets_client import LibraryTargetsClient


def _public_resolver(host: str, port: int) -> list[str]:
    del host, port
    return ["93.184.216.34"]


async def test_targets_client_accepts_schema_v2_and_typed_ir_urls() -> None:
    v2_payload = {
        "schema": 2,
        "generated_at": "2026-11-27T00:00:00Z",
        "companies": [
            {
                "source_key": "acme-corp",
                "ticker": "ACME",
                "exchange": "XNAS",
                "name": "Acme Corp",
                "fy_end_month": 3,
                "period_scheme": "fiscal-q",
                "ir_urls": {
                    "calendar": "https://investor.acme.example/events",
                    "presentations": "https://investor.acme.example/presentations",
                    "transcripts": "https://investor.acme.example/transcripts",
                },
                "verified_documents": [
                    {
                        "id": "doc-1",
                        "event_id": "earnings:ACME:2026FQ3",
                        "url": "https://s2.q4cdn.com/99/q3-transcript.pdf",
                        "title": "Q3 2026 Earnings Call Transcript",
                        "role": "transcript",
                        "category": "transcript",
                        "first_seen": "2026-11-20T12:00:00Z",
                    },
                    {
                        "id": "doc-2",
                        "event_id": "earnings:ACME:2026FQ3",
                        "url": "https://s2.q4cdn.com/99/q3-statements.pdf",
                        "title": "Q3 2026 Financial Statements",
                        "role": "statements",
                        "first_seen": "2026-11-20T12:00:00Z",
                    },
                ],
            }
        ],
        "scopes": [{"person": "user-1", "source_keys": ["acme-corp"]}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=v2_payload)

    client = LibraryTargetsClient(
        base_url="http://targets.example.com",
        token="t" * 40,
        transport=httpx.MockTransport(handler),
    )
    payload = await client.fetch_targets()
    assert payload.schema_version == 2
    company = payload.companies[0]
    assert company.ir_urls == [
        "https://investor.acme.example/events",
        "https://investor.acme.example/presentations",
        "https://investor.acme.example/transcripts",
    ]

    adapter = EarningsWatchAdapter(resolver=_public_resolver)
    cands = await adapter.discover(company)
    by_id = {c.external_id: c for c in cands}
    assert by_id["doc-1"].form_family == FormFamily.TRANSCRIPT
    assert by_id["doc-2"].form_family == FormFamily.FINANCIAL_STATEMENTS
