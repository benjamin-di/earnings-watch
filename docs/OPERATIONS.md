# Operations

## Start a watchlist

After [installation](../README.md#track-your-own-companies), you can register
known pages yourself. Copy [the fictional source](../examples/sources.yaml) to
`sources.yaml` and replace its issuer, ticker, exchange, calendar and results
URLs, fiscal year end and period scheme. Choose a stable, unique key.
Run the commands below from the directory containing your configuration file.
Substitute the same ticker and exchange you put in the file.

```sh
earnings-watch sources validate sources.yaml
earnings-watch sources import sources.yaml
earnings-watch watch TICKER --exchange MIC
earnings-watch watchlist
```

Importing a source registers the company without fetching any dates. To populate
a fresh calendar, configure a model and run `earnings-watch sweep`. Use
`earnings-watch upcoming --format json` to inspect times, uncertainty and URLs,
`earnings-watch show EVENT_ID` for evidence, or
`earnings-watch upcoming --format ics` for a calendar snapshot.

## Model setup

Use a signed-in CLI for registration and date extraction. Set `backends` to
`["claude-code"]` or `["codex"]` to use just one. To try multiple backends
in order, put this in `earnings-watch.toml`.

```toml
[llm]
backends = ["claude-code", "codex", "none"]
max_calls_per_run = 20
```

Supported minimum versions are Claude Code 2.1.312 and Codex 0.164.0. Run `earnings-watch doctor --live` to check capabilities and an optional model canary. The package has no login flow. Model usage follows your CLI account's limits and terms. Only an explicit sign-in or account-limit refusal, or a configured Codex endpoint that is unreachable or failing before any output, tries the next backend. A timed-out run is not repeated in the same tick.

Codex runs with `--ignore-user-config`. To send it through an OpenAI Responses-compatible endpoint, set both `codex_base_url` and `codex_key_env` (the name of the environment variable holding its key) under `[llm]`. The key itself never goes in the file. Use `https://` for any endpoint that is not on the local host. Claude Code receives `ANTHROPIC_BASE_URL` and `CLAUDE_CODE_MAX_RETRIES` from the environment, so a bounded retry count lets an unavailable endpoint fail before the task timeout.

## Filings and financials

For a new tool installation with filings support, use
`uv tool install 'earnings-watch[filings]'` in place of the base install.
Use `[filings,extractor]` for additional PDF and slide extraction dependencies.
Run `filings-library sync --help` for acquisition options. Installing the
dependencies alone leaves the library empty.

1. Configure the Earnings Watch HTTP service with `[serve] library_targets_tokens_env`
   listing the names of environment variables holding dedicated service tokens.
   Keep the internal company list private.
2. Give the filings worker the service base URL in `FILINGS_TARGETS_URL` and
   a matching private token file in `FILINGS_TARGETS_TOKEN_FILE`. For EDGAR,
   set `FILINGS_SEC_USER_AGENT` with a monitored contact address.
3. Run `filings-library sync --data-dir PATH` and point Earnings Watch at the
   populated directory with `EARNINGS_WATCH_FILINGS_DATA_DIR`. The earnings
   service reads `filings.sqlite3` there. Availability varies by issuer and period.

See [financial verification](FINANCIALS.md) for the distinction between verified,
unverified and withheld values. The optional `market` extra supplies additional
dependencies for `earnings-watch market-sync`.

### Market cache recovery

The worker stores public prices and exchange rates in `market.sqlite3` under
the data directory. If the cache is busy, `market-sync` exits with code 3.
Wait for the other writer to finish and retry. A successful retry keeps
previously committed history. Earlier writes in the same run may already
have committed when a later write fails.

An unrecognized or incomplete cache requires inspection. On a cache
`conflict` (exit 1), stop writers and preserve the database together with
any WAL, shared-memory and rollback journal files. Inspect a separate copy.
Do not delete individual files or change the database header to force a sync.

For caches created by versions 0.28 through 0.37, the worker initializes
the current tables in the same file. It leaves the old tables intact, so
they still use disk space. The next sync populates the new tables from
providers. Old prices are not converted or served as current history.

## Run from source

From a checkout, run `make bootstrap` and use `uv run earnings-watch` for
the CLI. After initialization, the same local database is available in Python.

```python
from earnings_watch import Settings, open as open_earnings

service = open_earnings(Settings())
print(service.upcoming(days=7)["events"])
```

`Settings()` uses the default data directory. For a custom TOML configuration
or environment overrides, use `earnings_watch.settings.load()` instead.

## Docker Compose

`compose.yaml` builds the calendar server and worker from a clean Git checkout
(the filings library and OIDC browser sign-in require additional storage,
acquisition and identity configuration). The build records the full source
revision and package version. Run the following from the repository root with
Python 3.12+ and Docker Compose. Keep your existing configuration if you have
already created one.

```sh
test -f earnings-watch.toml || cp earnings-watch.example.toml earnings-watch.toml
version=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')
docker compose build \
  --build-arg SOURCE_REVISION="$(git rev-parse HEAD)" \
  --build-arg PRODUCT_VERSION="$version"
docker compose run --rm server init
docker compose run --rm server users add example
docker compose up -d --no-build --pull never
```

Pre-built multi-architecture images for each release are also published to GHCR
as `ghcr.io/benjamin-di/earnings-watch`,
`ghcr.io/benjamin-di/earnings-watch-worker` and
`ghcr.io/benjamin-di/earnings-watch-filings`; pin published images by digest in
production deployments.

Save the returned token privately and use it only on that person's HTTP path. The server binds to loopback by default. Both images run as uid 1000; Compose drops capabilities, prevents privilege escalation and mounts the root filesystem read-only. The worker image includes pinned model CLIs. Their auth volume is optional with `backends=["none"]`. Configure CLI sign-in outside the read-only worker before enabling model maintenance. Protect auth files and the data volume from other users.

Use `--config PATH`, `--person ID`, and `--json` with the CLI. Settings come from TOML and `EARNINGS_WATCH_*` environment variables. See [architecture](ARCHITECTURE.md), [providers](PROVIDERS.md), [financial figures](FINANCIALS.md) and [design decisions](DESIGN.md).

## Development

`make check` verifies lock drift, lint, formatting, types, dependency boundaries, offline tests and wheel/source builds. Tests use synthetic issuers and fake network/model/account boundaries. Real-model and real-page checks are separate operator gates. Read [CONTRIBUTING.md](../CONTRIBUTING.md) and [SECURITY.md](../SECURITY.md).

See [implementation status](IMPLEMENTATION.md) for completed capabilities,
release gates and the production adapter work still required before cutover.

## Build identity

Connections pages, native MCP server information and retained diagnostics use the
identity embedded in the installed package. The identity contains the product
version and full source revision; each process also has its own diagnostic
instance identifier. Runtime environment variables and the working directory do
not change it. Missing or invalid package metadata reports `unknown`.

Source builds stamp this metadata before building the distributions or images.
Copying a source checkout without the build step does not establish its producing
revision. A footer or log identity identifies the running artifact; image digest,
deployment and provider acceptance remain separate evidence.

## Runtime operations

Initialize once with `earnings-watch init`. The default database is `$XDG_DATA_HOME/earnings-watch/earnings.db`, falling back to `~/.local/share/earnings-watch/earnings.db`. Set `EARNINGS_WATCH_DATA_DIR` or `[paths] data_dir` to use a persistent volume. `calendar.key` sits beside it. Do not store real state in a source checkout.

`doctor` checks database integrity and configured CLI versions/flags; `doctor --live` also invokes a model canary. `health` is an offline database check; a failed integrity check exits 1. The HTTP `/health` endpoint returns 503 on a failed integrity check or an unavailable database, and 200 only for `ok`. Health does not establish that a provider or account is currently usable. Exit codes are 0 for success, 1 for invalid/error and 3 for skipped/degraded/unavailable work.

Run one worker per data directory. A shared maintenance lock prevents overlapping sweeps, document polls, imports and restores. The UTC worker runs a daily sweep from 23:10 and a documents pass every ten minutes. The daily sweep checks every company. When some fail, only those are retried, first after one hour and then every four; a retry never replaces or postpones the next daily sweep, and a missed night is caught up after a restart. `earnings_status` reports the time of the last full sweep, not of a retry. Pause with `freeze`; resume with `unfreeze`. `preflight` and `docs-guard` are cheap operator probes; execution rechecks its gates.

Upcoming queries, reminder dates and document guards use the same UTC day as the
worker, regardless of the host timezone. With the model backend disabled, a sweep
skips registration and calendar extraction while retaining official release/link
polling. Disabled models do not make the daily sweep fail.

Release polling covers the day before an event through seven days afterward.
Its lifetime cap covers the full configured cadence (650 attempts per event
date); redating an event resets its attempt window. Per-host request budgets and
backoff still apply. Successfully discovered official documents and filing cursors
are saved even if a later issuer-page fetch fails. Model-backed document research
runs only until a release is verified; later polls check official providers and
the results page.

SEC acceptance timestamps retain their explicit timezone and fractional seconds.
Only legacy timestamps without an offset use the exchange's local timezone.

Use `sources validate FILE`, then `sources import FILE`. `watch TICKER --exchange MIC` creates a manual follow. Unknown issuers queue bounded research registration. `holdings sync --feed NAME FILE` atomically replaces one feed's entries and preserves manual follows; its YAML list must reference imported, unambiguous sources. `unwatch` removes a manual follow or mutes a holding; a mute survives the next holdings refresh.

`overrides set ID --kind remove` and `overrides set ID --kind timing_selection --payload JSON` record operator decisions. Timing selections require the candidate fingerprint, review date and reason. `overrides import FILE` accepts a list of `event_id`, `kind`, `payload`; `clear` removes one decision. A decision does not invent evidence.

Notifications are prepared durably but are not sent by the default worker. Invoke `notify --channel stdout` or `notify --channel webhook --url HTTPS_URL` explicitly. The three active kinds are results-out, useful local daily briefs and coalesced urgent timing changes. Existing historical delivery records are retained for reconciliation. Inspect without sending with `notify --preview` or `notify --inspect`. Resolve an unknown with `notify --resolve KEY --receipt FILE`, using transport evidence, person, key, current attempt and payload hash; never guess that a timed-out submission did not send. Delivery keys are stable. The outbox marks an attempt unknown before contacting a channel; an unknown outcome is never replayed automatically. Reconcile uncertain deliveries externally before migrating or replaying them. SMTP and direct Outlook writing remain external integrations. See [Connections setup](CONNECTIONS.md) for browser identity, feeds and settings.

Preparation refreshes an unsent daily brief from current facts and documents
after a transport-readiness delay. Once a submission is uncertain, its payload
and receipt identity remain fixed for external reconciliation. Urgent delivery
also rechecks the latest material transition before submission and supersedes
obsolete pending notices.

Use `backup NEW_PATH` for a consistent SQLite backup. A complete backup is published
atomically with private file permissions; an error leaves the destination available
for retry, and an existing destination is never replaced. The destination filesystem
must support hard links for this exclusive publication; unsupported storage fails
without publishing a backup. Maintenance retains seven
daily backups. Keep a separate protected copy and the signing key. To restore, stop
serving, `freeze`, run `restore BACKUP_PATH`, validate with `doctor`, then restart and
unfreeze. New restore files use private permissions. Do not treat rolling back an
image as a state rollback. Newer schema versions are refused.

Schema 2 decouples historical personal download receipts from the current public
document catalogue. Removing an event retires its catalogue documents but keeps
the user's files and receipts. A new download still requires a current catalogue
document; deleting a person removes that person's receipts.

Schema 3 adds personal profiles, notification preferences, persistent mutes,
revocable feed subscriptions and database identity for cursor invalidation after
restore. Schema-1 upgrades apply both migrations in the same transaction.

To upgrade a schema-1 or schema-2 database, freeze it and take a database backup with the old
version, preserve `calendar.key`, and stop the server and worker. Rehearse on a
copy first. Run `earnings-watch init` with the new version against the stopped
data directory, then run `doctor`, restart and unfreeze. The upgrade is atomic and
idempotent; ordinary reads and worker startup never migrate a database. An older
binary that supports only an earlier schema cannot read schema 3. Rollback requires the older binary and its matching
database backup, with the original signing key.

Legacy migration must use a stopped-state copy containing `ir-sources.yaml`, `events.yaml` and optionally `earnings-watch-mail.json`. Import into an empty database with `import --legacy DIR`. It splits facts, polling, documents and calendar state atomically and retains original projections in an unknown migration receipt. `export events --legacy`, `export sources --legacy` and `export mail --legacy` support rehearsal. Do not cut over a live installation until consumer parity, calendar/mail reconciliation, backup restoration and the quiet window have passed.

Explicit CLI downloads record a per-person receipt and cache public content by its
full SHA256 hash. A content change gets a new output file; earlier user downloads
are preserved. The internal blob cache evicts least recently used content within
`cache_max_mb` and removes abandoned cache entries on the next download. The small
conditional-response cache has the same byte ceiling and an additional 64-entry
limit. Cache files are disposable; include the database and desired user downloads
in backups. Python callers that record downloads must use the maintenance lock.

`make conformance` requires Node/npm and runs the pinned official MCP conformance
CLI against a disposable loopback HTTP server. Its committed baseline covers
initialization, ping, tool/resource/prompt discovery and DNS rebinding refusal.
The fixture supplies a synthetic gateway identity; real authentication refusals
and application tool calls are covered by the regular wire tests. Scenarios that
require the suite's named kitchen-sink tools are outside this application's
surface. Results are written under `.artifacts/conformance/`.

Public publication uses the tested wheel/source assets attached to the GitHub
release. The public `Release` workflow leaves PyPI disabled until
`PYPI_PUBLISH=true` and the PyPI trusted publisher is registered for repository
[earnings-watch](https://github.com/benjamin-di/earnings-watch), workflow
`release.yml`, environment `pypi`.
`MCP_REGISTRY_PUBLISH=true` enables the subsequent Registry job only after the
version is available on PyPI. Registry login uses GitHub OIDC and a verified
publisher binary. Re-dispatch the workflow on the release tag to finish a
publication after one-time account setup; no new images or distributions are
built when that GitHub release already exists.


Legacy imports seed the notification cursor and block new notification enqueue,
delivery and calendar plans for the migrating person. Imported calendar IDs and
fingerprints stay in the retained snapshot until externally verified; no event ID
is invented as a provider ID. Documents without verification timestamps remain
unverified, and release attempts/cursors keep their original budget and cadence.
Optional `events-overrides.yaml` removals and timing selections migrate with the
same transaction and identity mapping.

Use `review-legacy --json` to inspect desired calendar fingerprints, imported
remote markers and retained pending/mail evidence while effects remain blocked.
Protect that personal output. After reviewing real calendar/mail effects, run
`reconcile-legacy RECEIPT.json`.
The receipt requires `evidence` (a review reference), `notifications_reviewed: true`,
and `calendar` entries containing `key`, the **current desired** `fingerprint` and
confirmed `provider_id`. Every previously synced calendar key must be confirmed
or explicitly included in `calendar_absent` after an external absence check.
For example, a key has the form `earnings-watch:earnings:example:2026Q4`.
The command validates the complete receipt atomically. It records existing event
notices as a reviewed baseline and advances the change cursor so reconciliation
does not replay imported reminders/documents. New events or changed documents
retain normal delivery behavior. A failed review leaves all effects blocked.
This command records an external review; it cannot perform that review itself.

Legacy exports reflect current sources, documents, polling state and event
retirement. Original mail markers and pending effects remain preserved. Treat
these as read-only compatibility projections. Roll back using the original
stopped snapshot and matching legacy image, rather than resuming the old writer
against new calendar fingerprints or partially reconciled effects.

## Peer groups

A peer is a company kept for comparison that nobody follows. Peers are the same for every admitted
person and come from public filings only.

```console
earnings-watch peers sync banks peers.yaml   # make the group exactly what the file lists
earnings-watch peers list
```

The file has a `sources` list in the format of `sources import`; an entry can also be only
`key: name` for a company the catalogue already knows. A company that someone follows keeps its own
definition, and a key that belongs to another company is refused. An empty list removes the group.
The companies themselves stay in the catalogue. Importing a peer never answers someone's open
request for a company.

| Place | Peers |
|---|---|
| Bank Comps, a company's own page, filings tools with a named company | yes |
| Company list and search across companies | on request |
| Watchlist, Latest, alerts, digests, calendars | no |
| Research sweep, transcription | no |

The filings worker handles followed companies first. Then it spends at most 15 minutes per pass on
peers, longest waiting first, and asks each at most twice a day. A peer whose source did not answer
is asked again after an hour. Peers keep two years of figures, links to their annual reports instead
of the reports, no webcasts, and use at most half of the storage limit. When someone follows the
company, the reports take the place of the links.
