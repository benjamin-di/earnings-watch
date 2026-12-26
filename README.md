# Earnings Watch

<!-- mcp-name: io.github.benjamin-di/earnings-watch -->

**When will a company publish results? When is the call?** Earnings Watch checks
each answer against the company's own words. Follow a watchlist, see which dates
are confirmed, and open the original announcement behind each event.

Self-hosted · Python 3.12+ · [MIT](https://github.com/benjamin-di/earnings-watch/blob/main/LICENSE) · [PyPI](https://pypi.org/project/earnings-watch/) · [Quickstart](#quickstart) · [MCP setup](#connect-an-ai-assistant) · [Self-hosting](https://github.com/benjamin-di/earnings-watch/blob/main/docs/OPERATIONS.md)

![Calendar showing separate results and call entries for Example Components, plus confirmed and estimated dates](https://github.com/benjamin-di/earnings-watch/raw/main/docs/images/calendar.svg)

*Calendar view with fictional companies, shown in New York time. Example Components
confirmed the date for its results. Only the call has a time.*

## Quickstart

Use [uv](https://github.com/astral-sh/uv) to check a fictional announcement. No account, database or model
is needed. The first run downloads the example and Python dependencies.

> Q3 2026 results will be published on 28 December 2026. The investor call starts at 09:00 America/New_York.

```sh
uv run https://github.com/benjamin-di/earnings-watch/raw/main/examples/timing.py
```

```text
2026-12-28  earnings       time unknown
2026-12-28  earnings-call  09:00 America/New_York
```

The [example](https://github.com/benjamin-di/earnings-watch/blob/main/examples/timing.py)
deliberately proposes 09:00 for both events. The verifier keeps that time only
for the call. In a calendar feed the results stay all-day. To experiment offline
after the first run, save the script and run `uv run --offline timing.py`.

## Track your own companies

Install the CLI and initialize your local SQLite database once.

```sh
uv tool install earnings-watch
earnings-watch init
earnings-watch doctor
```

A new database starts empty. You supply the companies to follow. There is no
bundled company list or market data subscription.

**To discover new dates**, sign in to your own Codex or Claude Code CLI and
choose it in `earnings-watch.toml` in the current directory. For example, with
Codex already signed in, use the following settings.

```toml
[llm]
backends = ["codex"]
max_calls_per_run = 20
```

Replace `TICKER` and `MIC` with the company's symbol and exchange code.
The sweep uses your model account and may incur usage charges.

```sh
earnings-watch watch TICKER --exchange MIC
earnings-watch sweep
earnings-watch watchlist
earnings-watch upcoming --format json
```

An unknown ticker starts as `queued`. Check the watchlist for registration
status. A registered company appears in the calendar once a date in the
requested window has supporting evidence. If you already know the official
pages, you can [import sources](https://github.com/benjamin-di/earnings-watch/blob/main/docs/OPERATIONS.md#start-a-watchlist).

**Without a model**, the default `none` backend keeps existing dates and can
check official releases around known events. It skips registration and new date
extraction. Run `earnings-watch worker` for recurring checks. See
[model setup](https://github.com/benjamin-di/earnings-watch/blob/main/docs/OPERATIONS.md#model-setup)
and [source coverage](https://github.com/benjamin-di/earnings-watch/blob/main/docs/PROVIDERS.md)
for issuer pages, SEC EDGAR and HKEX.

## Connect an AI assistant

After `earnings-watch init`, add this server to a local MCP client that can
find `earnings-watch` on its PATH. Use the same data directory as the CLI.

```json
{
  "mcpServers": {
    "earnings": {
      "command": "earnings-watch",
      "args": ["serve", "--stdio"]
    }
  }
}
```

First ask **“How many companies and events are in my earnings database?”**
The `earnings_status` tool works even on an empty database. Once your worker
has collected events and documents, try these questions.

- Which companies report next week? Separate confirmed dates from estimates and cite the announcements.
- Which dates changed since my last check? Show the previous dates.
- Find the latest results release and presentation for a company I follow. Which links are verified?

The server reads local data. It never runs a model or fetches company pages
while answering. See the [13 tools, four prompts and calendar resource](https://github.com/benjamin-di/earnings-watch/blob/main/docs/MCP.md).

## Calendar, alerts and research

- **Calendar and alerts.** [Set up browser sign-in](https://github.com/benjamin-di/earnings-watch/blob/main/docs/CONNECTIONS.md)
  to import a watchlist, manage alerts and subscribe to a private calendar feed.
  Email delivery needs a separate transport. Outlook updates are optional.
- **Company research.** With a populated [filings library](https://github.com/benjamin-di/earnings-watch/blob/main/docs/OPERATIONS.md#filings-and-financials),
  `earnings_company_brief` can compare results with the same period last year.
  Explore available filings, transcripts and [financial statements](https://github.com/benjamin-di/earnings-watch/blob/main/docs/FINANCIALS.md).
  Filing search and redlines require the separate filings tools.
- **Python and Docker.** [Run from source or use Compose](https://github.com/benjamin-di/earnings-watch/blob/main/docs/OPERATIONS.md#run-from-source)
  to build your own workflow.

[Architecture](https://github.com/benjamin-di/earnings-watch/blob/main/docs/ARCHITECTURE.md) ·
[Security](https://github.com/benjamin-di/earnings-watch/blob/main/SECURITY.md) ·
[Contributing](https://github.com/benjamin-di/earnings-watch/blob/main/CONTRIBUTING.md) ·
[Releases](https://github.com/benjamin-di/earnings-watch/releases)
