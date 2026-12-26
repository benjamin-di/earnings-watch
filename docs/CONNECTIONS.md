# Connections setup and use

Sign in to see your next 30 days, add a company from the shared catalogue, or
request an unlisted ticker. Import holdings by pasting tickers/ISINs or uploading
a CSV; review the preview before replacement. Only company identities are kept.
Uploaded holdings, operator-synced holdings and the manual watchlist are separate.
Mute a holding to hide it across reads, notifications and feeds; the mute survives
refreshes. Unmute clears it, including a mute set for all exchanges. Removing a
watchlist row does not mute a holding of the same company. Exchange-qualified identities avoid ambiguous ticker selection.
If a ticker exists on several exchanges, enter one of the displayed MICs in
the Exchange field; no company is added until the identity is resolved. CSV
identity headers (`ticker` or `isin`, and optional `exchange`) ignore case and
surrounding spaces. A single identity column is sufficient; identity columns can
appear in any order among other columns. Duplicate identity columns are rejected
before import; rows without a ticker or ISIN, such as cash lines, are skipped.
A blank or whitespace-only ticker uses the row's ISIN when one is provided.

Notifications use your current sign-in directory email, shown read-only. New
people start with results-out enabled, daily brief and urgent changes disabled.
Choose your timezone and brief hour. Quiet days produce no brief. A submission
receipt confirms transport acceptance, not delivery to your inbox.

Subscribe from Calendar, or copy its private link into your calendar app's
subscribe-from-web setting. The link grants read access to your earnings events;
keep it private. Resetting it stops the old subscription. Calendar apps choose
refresh timing, often hours. For a particular event in your main calendar, ask
your MCP client to plan that event and apply it through your Outlook connector.
Earnings stores no calendar credentials. Unfollowing never deletes a delegated
personal-calendar entry. A verified publication clock is an instant without an
assumed duration in the subscription feed; an event without a verified clock
occupies its whole date.

![Tracked companies, next events and per-company alerts for a fictional watchlist](images/watchlist.svg)

## Operator setup

Initialize private persistent state with `earnings-watch init` before serving.
For browser sign-in, configure the public PKCE client at your identity provider:
callback `https://earnings.example/connections/callback`, launch
`https://earnings.example/connections/`. Example configuration:

```toml
[connections]
public_url = "https://earnings.example"
oidc_issuer = "https://identity.example"
oidc_client_id = "earnings-connections"
oidc_required_group = "earnings-users"

[serve]
allowed_hosts = ["earnings.example", "localhost"]
```

Serve with `earnings-watch serve --http --host 0.0.0.0 --mode standalone` behind
TLS. Standalone MCP users still need individual tokens from `users add`; browser
accounts are keyed by the verified immutable OIDC subject. The browser uses only
verified sign-in email without a directory. `users remove SUBJECT` deletes and
blocks recreation; explicit `users add SUBJECT` re-enrolls it.

To show an **Apps** switcher in the top bar across sibling web apps, set the
optional `SIGNIN_WINDOW_SUITE` environment variable to a JSON suite directory
consumed by `signin-window`:

```json
{
  "name": "Connect",
  "apps": [
    {
      "label": "Earnings",
      "url": "https://earnings.example.com/connections/",
      "section": "Workspaces",
      "description": "Dates and documents for your companies",
      "groups": ["earnings-users"]
    },
    {
      "label": "Filings",
      "url": "https://filings.example.com/",
      "section": "Workspaces",
      "description": "Read and compare company filings",
      "groups": ["filings-users"]
    }
  ]
}
```

When `SIGNIN_WINDOW_SUITE` is unset, the switcher is omitted. Links are filtered
by the signed-in visitor's OIDC groups and are navigation only; signed-out,
refused, and error pages never show the switcher.

The directory may also carry one top-level `"endpoint"` object (`title`, `url`,
optional `help`): an address for visitors to copy into another program. It is
shown as a collapsed row only when this application's entry sets
`"endpoint": true`.

Hosted mode additionally requires an exact-subject identity directory,
`directory_required = true`, and separate backend bearer environment references.
The admission gateway must overwrite `X-Fleet-Subject` from verified identity;
`X-Fleet-Person` is a display label. The directory returns only current admission,
email and display identity. Missing directory service refuses access rather than
using stale admission. `/monitor/mcp` exposes only shared acquisition status to
the backend credential, without creating a personal account.

Protect the database, signing key and browser state. Disable server/proxy access
logs, especially private calendar paths. Use role-separated server, worker and
notification processes. Back up and rehearse restoration before upgrading state;
`init` explicitly upgrades schema 1/2 to 3. Stop all writers for migration and
preserve original external-effect evidence. See [permissions](PERMISSIONS.md)
and [operations](OPERATIONS.md) for receipts and recovery.
