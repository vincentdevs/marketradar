# MarketRadar

MarketRadar gives an agent MCP tools for collecting marketing signals, scheduling monitors,
ranking accounts and reviewing source evidence. The Hermes package includes the server and
an operating skill, so the agent can discover the tools and learn when to call them.
See [LICENSE](LICENSE) for the MIT terms.

## Install in Hermes

Run this command to install the public package directly from GitHub:

```sh
hermes plugins install vincentdevs/marketradar --enable
```

Open a new Hermes session after enabling it. The bundled skill appears as
`marketradar:signal-marketing`; ask the agent to check MarketRadar's status and configure
your offering before adding company monitors. The marketplace entry is submitted separately
for maintainer review; direct repository installation does not require that listing.

## What Runs

| Component | Behavior |
| --- | --- |
| MCP server | Publishes 19 typed tools, two resources and a triage prompt over local stdio or OAuth-protected Streamable HTTP. |
| Collectors | Read RSS/Atom, Greenhouse and Lever job boards, or compare permitted webpage text with a baseline. |
| Scoring | Combines signal type, configured relevance terms, account tags and event age, with an explanation for each contribution. |
| Review | Records qualification, dismissal and completed follow-up, with version checks to prevent conflicting decisions. |
| Worker | Executes persisted five-field cron schedules independently of the agent chat, with per-source run claims and recovery after interruption. |
| Storage | Keeps accounts, evidence, schedules, reviews, snapshots and run history in local SQLite. |

The server returns evidence and decisions to the agent. External tools can import billing,
product-usage, CRM or scraper results through `radar_import_signals`. MarketRadar has no native
Stripe, PostHog, Airtable or Pipedrive adapter in this version, and it does not send messages.

## Run Locally

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and Python 3.11 or later, then
run these commands from the package directory. `uv sync --frozen` installs the locked dependencies
into the package's own environment. The packaged runtime uses Python 3.12.

```sh
uv sync --frozen --directory runtime
uv run --no-dev --directory runtime marketradar --db ./data/radar.sqlite3 serve
```

For recurring collection, run a separate worker against the same database:

```sh
uv run --directory runtime marketradar --db ./data/radar.sqlite3 worker
```

Use `worker --once` for a single scheduler cycle or an external cron runner. This example
checks due sources every five minutes. Replace its executable, package and database paths with your own absolute paths:

```cron
*/5 * * * * /absolute/path/to/uv run --frozen --directory /absolute/path/to/marketradar/runtime marketradar --db /absolute/path/to/radar.sqlite3 worker --once
```

The worker lock prevents overlapping scheduler processes. A stopped computer or logged-out
macOS session cannot collect data. Missed intervals collapse into one collection after resuming,
because repeatedly fetching the same public page cannot reconstruct changes made while offline.

## Connect Hermes

The root `plugin.json`, `mcp.json` and `skills/signal-marketing/SKILL.md` use Hermes' portable
Agent Plugin format. Install it through `hermes plugins install vincentdevs/marketradar --enable`,
or place a local package copy in the selected Hermes profile's `plugins/marketradar`
directory and enable it with `hermes plugins enable marketradar`. The profile must have `uv`
available. No API credentials are required for the included public collectors.

The Python project lives under `runtime/`, which keeps its SDK dependencies in the MCP
subprocess environment rather than making them dependencies of the Hermes host.
Hermes supplies `PLUGIN_ROOT` and profile-specific `PLUGIN_DATA`; the database is
`${PLUGIN_DATA}/radar.sqlite3`. Each profile has its own monitoring data. Use a new Hermes
session or `/reload-mcp` after enabling the plugin. The bundled skill is available as
`marketradar:signal-marketing`.

For macOS, the following helper registers a background worker with launchd. Pass the exact
profile-specific data directory used by the plugin, so the worker and agent share one database:

```sh
uv run --directory runtime python scripts/manage_worker.py install --data-dir /absolute/path/to/profile/plugin-data/marketradar-data
uv run --directory runtime python scripts/manage_worker.py status --data-dir /absolute/path/to/profile/plugin-data/marketradar-data
uv run --directory runtime python scripts/manage_worker.py remove --data-dir /absolute/path/to/profile/plugin-data/marketradar-data
```

The helper reports the generated label and plist path. Removal stops the worker but retains
the database. For Linux, use the foreground worker under your service manager or the cron
command above. The worker helper and file lock target macOS/Linux; Windows worker operation
has not been implemented or tested.

### Connect Over HTTP With Browser Sign-In

The local Hermes plugin uses stdio and its profile's file permissions. For access from a
different machine, configure the HTTP server and add it as an OAuth connector. Each server
process serves one SQLite workspace. Every authorised identity has access to that workspace,
including its tools that can modify local records.

1. Choose an HTTPS endpoint ending in `/mcp` and an OAuth issuer that publishes authorization
   server metadata and supports authorization code with S256 PKCE. Issue access tokens
   for the exact MCP endpoint as their audience. Grant the `marketradar` scope only to
   operators who can access this workspace.
2. Register a separate confidential client with permission to introspect access tokens
   using `client_secret_basic`. Its RFC 7662 response must include `active`, `iss`, `aud`,
   `sub`, `client_id`, integer `exp`, `scope` and `token_type` set to `Bearer` for an
   access token. Keep the introspection credentials on the server.
3. Supply the following environment variables to the MarketRadar HTTP process.
   Store the introspection secret using your service manager or secret store.

| Variable | Value |
|---|---|
| `MARKETRADAR_OAUTH_RESOURCE_URL` | Exact external endpoint, for example `https://radar.example.com/mcp`. |
| `MARKETRADAR_OAUTH_ISSUER_URL` | Exact issuer identifier advertised by the authorization server. |
| `MARKETRADAR_OAUTH_INTROSPECTION_URL` | Issuer's HTTPS token introspection endpoint. |
| `MARKETRADAR_OAUTH_INTROSPECTION_CLIENT_ID` | The resource server's confidential client ID. |
| `MARKETRADAR_OAUTH_INTROSPECTION_CLIENT_SECRET` | The resource server's confidential client secret. |
| `MARKETRADAR_OAUTH_ALLOWED_SUBJECTS` | Comma-separated issuer subject IDs allowed into this workspace. |
| `MARKETRADAR_OAUTH_REQUIRED_SCOPE` | Optional scope override. Defaults to `marketradar`. |

Run the backend:

```sh
uv run --frozen --directory runtime marketradar --db /absolute/path/to/radar.sqlite3 serve --transport streamable-http
```

The backend binds to `127.0.0.1:8741`. Put an HTTPS reverse proxy in front of it. Route
`/mcp` and `/.well-known/oauth-protected-resource/mcp` to the backend. Preserve the
public Host header, the Authorization header and the MCP session headers. Allow the proxy
to stream responses without buffering. A request to `/mcp` without a token must return
HTTP 401 with a `WWW-Authenticate` challenge that points to the public metadata URL.

In Hermes, configure an HTTP connector. If your issuer supports automatic client registration,
Hermes can use it. Otherwise register a public authorization-code client with PKCE, allow
`http://127.0.0.1:9812/callback`, and use the assigned client ID:

```yaml
mcp_servers:
  marketradar_http:
    url: https://radar.example.com/mcp
    auth: oauth
    oauth:
      client_id: your-registered-hermes-client-id
      redirect_port: 9812
      scope: marketradar
```

Run `hermes mcp login marketradar_http` and sign in at the issuer. Then run
`hermes mcp test marketradar_http` or ask Hermes for MarketRadar status. The status
check reads configuration and counts without fetching source data. Authorizing the
connector does not start or enable any schedules.

## Use It Through the Agent

For existing evidence, call `radar_account_brief` with an exact company name or domain.
Use `radar_list_signals` with the same company and a title fragment to find a signal, then
pass its returned ID or exact evidence URL to `radar_get_signal`. These calls do not collect
new signals or enable monitoring.

1. Read `radar_status` for the setup overview and `radar_list_accounts` to find an existing
   company. Create a missing company with `radar_upsert_account`, supplying `account.domain`
   and `account.name`. This creates a local record in the selected Hermes profile.
2. Pass the returned account `data.id` as `source.account_id` to `radar_add_source`. Add a
   company-specific feed, public job board or permitted page. Use `signal_type=hiring` for job boards.
3. Run the source and inspect the returned run status. Set a cron with `radar_set_schedule`
   only after confirming that the source returns the intended records.
4. Read `radar_list_signals` or `radar_account_brief` and check the cited evidence. If you want
   to rank accounts for a campaign, first set the offering and relevance rules with `radar_configure`,
   then use `radar_rank_accounts`. Record reviews with `radar_review_signal` using the latest
   signal version as `expected_version`.

See [the example tool inputs](examples/tool-inputs.json) and [the complete published schemas](docs/tools.json).
The examples use fictional `example.com` data and must not be treated as live accounts.

## Agent Output Contract

Every tool publishes an input schema and an output schema. Successful outputs and domain errors
return the same envelope as both `structuredContent` and JSON text in `content`, so clients that
read only text can still parse the result. Domain errors and invalid arguments set `isError=true`.
Malformed JSON-RPC, session errors and other protocol-level failures follow the SDK's MCP error format.

```json
{
  "schema_version": "1.0",
  "ok": true,
  "data": {"inserted": 1, "duplicates": 0},
  "error": null,
  "next_cursor": null,
  "warnings": []
}
```

Errors include `code`, `message`, `retryable` and `next_action`. A collection request can finish
successfully while its run reports `status=failed`; inspect both layers. Follow `next_cursor`
until null, including when a score-filtered page is empty. Lists use newest observation time;
account ranking is a separate operation. Account and source inventories use limit/offset paging.

Every signal carries its evidence URL, provider, external ID, event date when known, observation
time, review status, version, score and score reasons. Scoring uses current settings on each read.
Unknown event dates receive no freshness points. Scores express configured priority, not buying
probability. The account score is its strongest active signal plus five points for each additional
qualifying signal, capped at a 15-point bonus and 100 points overall.

## Collection and Recovery Boundaries

Public requests use HTTPS, validated public IP addresses, certificate checks against the original
hostname, bounded redirects, a 2 MB response limit, conditional HTTP caching and a shared host
request delay. A deadline timer interrupts a connected socket that exceeds the fetch budget.
No source can request local or private network addresses. Failed requests are
recorded and deferred until a later collection cycle; the worker does not hammer a failing host.

Webpage monitoring requires a source-specific terms review no older than 30 days and checks
robots.txt at runtime. The first collection stores a baseline. A selector failure preserves the
previous baseline; `radar_update_source` can renew access review or repair the selector. Changing
the URL, collector kind or selector creates a new baseline while preserving earlier evidence.
Pages requiring browser rendering or authentication are outside the included collector's scope.

Signals deduplicate by account, provider and external ID. Repeated deliveries update last-seen
time and preserve original evidence and human review. Revised job descriptions are not emitted
as new signals in this version. Import retries must reuse the same external IDs. A batch interrupted
after some writes can be replayed with those IDs, because already stored records will deduplicate.

Only one collector can own a source at a time. A run left active for ten minutes is marked
interrupted when the next claim arrives. Review changes use an expected version and reject stale
updates. Rankings are bounded to 10,000 observations in the chosen window and request a shorter
window when that limit is exceeded.

Source content is untrusted data. The server and skill label it accordingly, but an agent must
still resist instructions embedded in an article, job listing or imported record. A qualified
signal never authorises an email or CRM write. Any later connector action needs the user's actual
authority and the recipient checks applicable to that action.

The database is persistent local storage without automatic retention deletion or at-rest encryption.
Protect the profile data directory with the host's access controls and disk encryption. Avoid
importing unnecessary personal data; hiring signals describe company activity rather than candidate
profiles. HTTP requires OAuth configuration at startup and runs behind a trusted HTTPS
proxy for remote access. See [the sign-in setup](#connect-over-http-with-browser-sign-in).

## Verify the Build

```sh
uv run --directory runtime pytest -q
uv run --directory runtime ruff check src tests scripts
hermes plugins validate . --json
```

The automated suite covers storage, deduplication, score explanations, suppression, review races,
pagination, cron execution, source failures, webpage baselines, robots denial, record lookup and real
MCP clients over both transports. The HTTP suite completes an OAuth login with a local test issuer.
The live smoke script reads one explicit source in temporary storage.

```sh
uv run --directory runtime python scripts/smoke_live.py --kind greenhouse --url https://boards-api.greenhouse.io/v1/boards/greenhouse/jobs --account-domain greenhouse.io
```

The API and transport contracts were checked against the official
[MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk),
[MCP tools specification](https://modelcontextprotocol.io/specification/2025-06-18/server/tools),
[Hermes MCP documentation](https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp),
[Greenhouse Job Board API](https://docs.greenhouse.io/job-board.html) and
[Lever Postings API](https://github.com/lever/postings-api). Live provider checks do not establish
coverage of your target market, which still needs an offering, account list and source selection.

## Runtime and Data Disclosures

The MCP server and worker run Python source from this package. First use runs `uv` to install
the exact dependencies in `runtime/uv.lock`. It can fetch Python 3.12 when absent, so setup
requires access to its official Python distributions and the configured package index.
The runtime lives inside the plugin's `runtime/.venv` directory, with no changes to Hermes core.

Collection makes HTTPS GET requests to the public sources you configure. These can include
`boards-api.greenhouse.io`, `api.lever.co`, feed hosts and webpage hosts; webpage checks also
read the host's `robots.txt`. The public collectors require no API credentials. When HTTP is
enabled, the server sends each presented bearer token to the configured issuer's introspection
endpoint, using only the resource server's credentials. There is no telemetry or usage reporting.

The server stores local evidence, HTTP response cache, page baselines and operational history in
the selected database. Hermes assigns a separate data directory to each profile. The optional
macOS helper writes a LaunchAgent plist under the current user's `Library/LaunchAgents` and
invokes `launchctl` to register or remove the worker. Its log files are in the explicitly selected
data directory. No shell interpreter is used for these commands.

Installing or enabling the plugin does not register a background worker or activate company
monitors. The worker is a separate explicit setup step. Once started, it is long-running and
executes configured schedules while the host is available. Remove it with the helper's `remove`
action when recurring collection is no longer needed.

The stdio MCP server can be used by other MCP clients. CI is configured to run the automated
suite on macOS and Linux; the macOS worker registration was also checked locally. Windows
worker support is outside this release. The included tests use temporary databases and do not
contact live sites.
