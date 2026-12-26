# Earnings Watch MCP reference

[Install and initialize the local server](../README.md#connect-an-ai-assistant)
before connecting. Start with `earnings_status` for catalogue counts and freshness.
A separate worker collects data. For calendar questions, check coverage warnings
and cite the official source URLs.

## Tools

| Tool | Purpose |
| --- | --- |
| `earnings_upcoming` | Bounded upcoming dates with timing uncertainty |
| `earnings_recent` | Recent events and result documents |
| `earnings_get_events` | Evidence, revisions and recent history |
| `earnings_documents` | Official result-document links and verification status |
| `earnings_changes` | Cursor-based public change feed |
| `earnings_watchlist` | Your follows and registration states |
| `earnings_watch` | Follow an issuer, queue registration or resolve ambiguity |
| `earnings_unwatch` | Remove a manual follow |
| `earnings_calendar_plan` | Plan optional external calendar operations |
| `earnings_calendar_ack` | Record confirmed operations from a signed plan |
| `earnings_status` | Catalogue and maintenance status |
| `earnings_company_brief` | Calendar and available filings, results, financials, news and market data for a followed company |
| `earnings_market_data` | End-of-day price history and earnings reactions when market data is available |

## Prompts and calendar

- `earnings_briefing` summarizes the next seven days with uncertainty and sources.
- `results_brief` asks for verified documents and unverified candidates separately.
- `company_analysis` starts with the company brief. Deeper analysis requires [filings data](OPERATIONS.md#filings-and-financials) and access to the relevant filings or news tools. The local earnings server alone does not expose `filings_diff` or a news archive.
- `sync_to_my_outlook` plans optional changes. The client's external Outlook app applies them without attendees and acknowledges only confirmed writes. Earnings Watch needs no Microsoft credentials or calendar SDK.

Read `earnings://upcoming.ics` for a calendar snapshot. An event without a verified
time and timezone stays all-day. For a subscription, see [Connections](CONNECTIONS.md).

## HTTP

HTTP standalone mode uses a separate bearer token per person at `/users/<id>/mcp`. Gateway mode accepts a configured backend bearer and an immutable subject header from the admission gateway at `/mcp`. These modes are separate trust boundaries. See [permissions](PERMISSIONS.md).
