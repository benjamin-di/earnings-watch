# Earnings Watch

<!-- mcp-name: io.github.benjamin-di/earnings-watch -->

**Track earnings dates without mistaking the investor call for the results release — then inspect the filings and financials when results land.**

Earnings Watch is a self-hosted earnings calendar, filings library and MCP
server. Verify results dates and call times against official company
announcements, compare quarterly financial statements against the prior year,
and redline wording changes in SEC and HKEX filings.

[Quickstart](#quickstart) · [Filings workspace](#filings-and-financials-workspace) · [Track your own companies](#track-your-own-companies) · [MCP setup](#connect-an-ai-assistant) · [Self-hosting](https://github.com/benjamin-di/earnings-watch/blob/main/docs/OPERATIONS.md) · [Python 3.12+](https://pypi.org/project/earnings-watch/) · [MIT](https://github.com/benjamin-di/earnings-watch/blob/main/LICENSE)

![Alphabet Inc. (GOOGL) financials view in Earnings Watch showing Q3 2026 vs Q3 2025 latest results, segment revenue drivers, and verified Consolidated Statements of Income from public SEC EDGAR filings](https://github.com/benjamin-di/earnings-watch/raw/main/docs/images/alphabet-financials.png)

*Self-hosted web workspace showing Alphabet Inc. (`GOOGL`) from public SEC EDGAR
filings and market data: YoY results summary, segment drivers, and verified
statements.*

## What runs where

| Mode | What you get | Requirements |
| --- | --- | --- |
| **Offline quickstart** | Verify timing rules and diff filing excerpts locally | `uv` only (no account, database or model) |
| **CLI & local MCP** | Watchlist, verified events, `.ics` export, 13 stdio MCP tools | `uv tool install earnings-watch` (+ Codex or Claude Code CLI for live date discovery) |
| **Self-hosted web workspace** | Browser calendar, alerts, private `.ics` feed, plus `/filings` financials & YoY redlines | `earnings-watch[filings]`, OIDC browser sign-in and filings sync ([setup](https://github.com/benjamin-di/earnings-watch/blob/main/docs/CONNECTIONS.md)) |

## Filings and financials workspace

Once the [filings library](https://github.com/benjamin-di/earnings-watch/blob/main/docs/OPERATIONS.md#filings-and-financials)
is populated, each company page combines verified financial statements with a
filterable filing archive, section-indexed reader, and word-level year-over-year
redlines.

![NVIDIA Corp. (NVDA) filings archive in Earnings Watch showing 10-Q, 10-K, DEF 14A, and 8-K EX-99.1 earnings releases from public SEC EDGAR filings alongside market metrics](https://github.com/benjamin-di/earnings-watch/raw/main/docs/images/nvidia-filings.png)

*NVIDIA Corp. (`NVDA`) filing archive with category filters (`Results`,
`Quarterly`, `Annual`, `Proxy`) and public market summary.*

![Alphabet Inc. Q3 2026 Form 10-Q Management's Discussion and Analysis open alongside a YoY Redline comparing against the Q3 2025 Form 10-Q](https://github.com/benjamin-di/earnings-watch/raw/main/docs/images/alphabet-redline.png)

*Alphabet Inc. (`GOOGL`) Q3 2026 Form 10-Q open alongside a YoY Redline against
Q3 2025, highlighting newly added AI research disclosure in green and wording
revisions in red.*

## Quickstart

Try either example with [uv](https://github.com/astral-sh/uv). The first run
downloads the script and its dependencies. Both run locally with fictional data
and need no account, database or model.

### When should I check for results?

Example Components announces Monday results and a 9 a.m. call. A later notice
adds a publication time. Here’s how the two notices appear on your calendar.

| What the company says | Results | Investor call |
| --- | --- | --- |
| “Results on Monday. Call at 9 a.m.” | Monday, all day | Monday, 9 a.m. |
| “Results on Monday at 7 a.m. Call at 9 a.m.” | Monday, 7 a.m. | Monday, 9 a.m. |

![Calendar showing separate results and call entries for Example Components, plus confirmed and estimated dates](https://github.com/benjamin-di/earnings-watch/raw/main/docs/images/calendar.svg)

*Example Components, New York time. The company has confirmed a 9 a.m. call,
while the results release stays all-day until a publication time is announced.*

```sh
uv run https://github.com/benjamin-di/earnings-watch/raw/main/examples/timing.py
```

The [timing example](https://github.com/benjamin-di/earnings-watch/blob/main/examples/timing.py)
deliberately proposes 9 a.m. for both events in the first notice. The verifier
keeps that time only for the call. It accepts 7 a.m. for results once the company
says so.

### What changed in the filing?

One number changed in the customer disclosure. The largest customer now
accounts for more than a quarter of sales.

```sh
uv run https://github.com/benjamin-di/earnings-watch/raw/main/examples/changes.py
```

```text
Our largest customer represented [-12%-] {+27%+} of sales.
```

**Try your own excerpts.** Save [changes.py](https://github.com/benjamin-di/earnings-watch/blob/main/examples/changes.py)
and copy the same section from two filings into UTF-8 text files, older first.
After the sample run, you can compare them offline.

```sh
uv run --offline changes.py older.txt newer.txt
```

Use up to 10,000 characters per file. The example shows changed passages only.
If the comparison reaches 250 change blocks, it asks for shorter excerpts.

### Did higher sales translate into profit?

For the same fictional company, revenue grew 20% year over year while
operating income fell 10%. The company swung from a profit to a loss.

| Example Components | Q3 2025 | Q3 2026 | Year over year |
| --- | ---: | ---: | ---: |
| Revenue | $100m | $120m | +20% |
| Operating income | $20m | $18m | −10% |
| Net income | $12m | −$3m | Profit to loss |

To get this comparison for a company you follow, install the `filings` extra,
[populate the filings library](https://github.com/benjamin-di/earnings-watch/blob/main/docs/OPERATIONS.md#filings-and-financials)
and request quarterly results with `earnings_company_brief`. Coverage depends
on the statements available for both periods.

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
  To search and compare archived filings over MCP, use the separate filings tools.
- **Python and Docker.** [Run from source or use Compose](https://github.com/benjamin-di/earnings-watch/blob/main/docs/OPERATIONS.md#run-from-source)
  to build your own workflow.

[Architecture](https://github.com/benjamin-di/earnings-watch/blob/main/docs/ARCHITECTURE.md) ·
[Security](https://github.com/benjamin-di/earnings-watch/blob/main/SECURITY.md) ·
[Contributing](https://github.com/benjamin-di/earnings-watch/blob/main/CONTRIBUTING.md) ·
[Releases](https://github.com/benjamin-di/earnings-watch/releases)
