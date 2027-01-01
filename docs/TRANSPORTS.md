# Transports and adapters

All transports share the same `Gateway` core and durable journal; they differ
in how requests and responses travel and in their local configuration.

## Stdin (default, no listener)

```powershell
python -m primus_gateway --repo C:\Projects\Example --allow README.md
```

Send one `REQUEST-<id>: {"op":...}` line per request on standard input. The
gateway prints `RESPONSE-<id>: {...}`. `RESPONSE-...` lines in the input are
ignored, so captured logs can be replayed safely.

Quick example:

```powershell
'REQUEST-a1: {"op":"tools.list"}' | python -m primus_gateway --repo C:\Projects\Example --allow README.md
'REQUEST-a2: {"op":"tools.call","args":{"tool":"git.head","arguments":{}}}' | python -m primus_gateway --repo C:\Projects\Example --allow README.md
```

Use a new ID for each new request; exact repeats return the stored response.
`--allow` patterns use Python `fnmatch` semantics (asterisks can cross directory
separators). Start with specific files, not wildcards.

Built-in operations: `system.ping`, `system.capabilities`, `tools.list`,
`tools.describe`, `tools.call`, and bounded `tools.batch` (up to sixteen calls;
consecutive read-only calls run on a bounded worker pool to hide latency, while
writes and approval-requiring calls stay serialized and results keep request
order).
The Git plugin exposes `git.head`, `git.tree`, `git.read`, `git.search`,
`git.log` and `git.diff`, all tied to the current committed `HEAD` where
allowed by `--repo`/`--allow`.

## Google Docs (experimental; requires `docs` extra)

1. Enable the Google Docs API and create an OAuth client of type **Desktop
   app** (or a dedicated service account).
2. Install `pip install -e ".[docs]"`.
3. Save the OAuth client JSON outside all repositories.
4. Run:

```powershell
python -m primus_gateway --repo C:\Projects\Example --allow README.md `
  --document DOCUMENT_ID --oauth-client C:\Private\oauth-client.json
```

The first OAuth run opens a browser and caches the refresh token in the private
data directory (`~/.primus-gateway/token.json` by default, overridable with
`--token-file`; legacy fallback applies). Service-account alternative:

```powershell
python -m primus_gateway --repo C:\Projects\Example --allow README.md `
  --document DOCUMENT_ID --key C:\Private\service-account.json
```

Keep service-account keys outside repositories and owner-only (`chmod 600` on
POSIX). Give the account editor access to a fresh private document. Use
[skills/primus-dev/MAILBOX_DOCS.md](../skills/primus-dev/MAILBOX_DOCS.md) in a
Gemini chat that can read and append Google Docs.

**Mailbox behaviour:** every document editor can issue requests and every
reader can see responses; Google retains document version history. A document
editor can also forge responses. This is a trusted mailbox, not an
authenticated model channel. Polling retries revision/network conflicts using a
durable response journal. Mailboxes are limited to 500,000 characters. Use
`--archive-docs` for opt-in archival of old complete request/response pairs
when the document is idle and large; without it, rotate to a fresh document
before the hard limit. The local journal contains private results; do not
expose secrets and use a dedicated checkout with a narrow allowlist.

## Google Sheets (experimental; requires `docs` extra)

Create a fresh private mailbox spreadsheet with OAuth and the `drive.file`
scope:

```powershell
python -m primus_gateway --create-sheets "Primus Gateway" `
  --oauth-client C:\Private\oauth-client.json --repo C:\Projects\Example --allow README.md
```

The command prints a mailbox URL. Put that URL into Gemini with the
[primus-dev skill](../skills/primus-dev/SKILL.md) and its
[MAILBOX_SHEETS.md](../skills/primus-dev/MAILBOX_SHEETS.md) attachment.
Restart with `--sheets ID_OR_LINK` instead
of `--create-sheets`; never create a new mailbox merely to restart. OAuth can
access sheets created/authorized for this application. For an existing private
spreadsheet, a dedicated service account with editor access can use
`--sheets ID --key PATH`.

The two tabs need exact headers:

| Tab | Columns |
| --- | --- |
| Requests | ID, Operation, Arguments, Status |
| Responses | ID, Result, Status, Part, Parts, SHA256, RequestSHA256 |

The gateway only appends response rows using RAW writes; request Status stays
`PENDING`, and completeness is determined by response rows. Responses larger
than 12,000 JSON characters are split and checksummed. The local RPC journal
stays authoritative for retries. Damaged/incomplete responses stop processing;
a bad request row is quarantined with an `ERROR` response (`0.5.2+`).

Useful options:

- `--max-response N` — page a response above `N` bytes for every transport
  (range 8,000–1,000,000; default 32,000, or 100,000 for Sheets). Sheets also
  accept `--sheets-max-response N`, which takes precedence.
- `--sheets-max-response N` — page a response only above `N` bytes (default
  100,000, range 8,000–1,000,000). Other transports page at 32,000. Paged
  `data` keeps Unicode characters as UTF-8 instead of `\uXXXX` escapes, and
  non-ASCII pages are byte-bounded so the transport envelope stays below the
  limit. Larger values need fewer `response.page` rounds; lower it if the model
  loses or truncates parts.
- `--sheets-spill N` — spill a successful response above `N` bytes (default
  1,500 with OAuth; disabled by default for a service-account key unless set)
  to one private JSON file in Google Drive and put only a small
  `{"result":{"spilled":{"url":...,"file_id":...,"bytes":...,"sha256":...}}}`
  pointer in Responses. The file contains the full unpaged `{"result": ...}` envelope (up to 4 MB, bypassing `response.page`);
  link metadata is cached in SQLite, so retries never upload twice. If Drive
  upload fails, the normal full response rows are written instead.
  `--no-sheets-spill` disables spilling; `--sheets-spill-folder ID` places files
  in a shared folder (needed when a service account creates them).
- `--readback` — mirror responses larger than 12,000 characters into a fresh
  private Docs document, verify the full payload by reading it back, and cache
  only the document link in SQLite. Creation is best-effort between polls.
- `--archive-sheets` — when the mailbox holds more than 200 rows or 60,000
  characters and is idle, move old answered pairs to the local `archive` table
  and delete them from both tabs in one atomic update. The 10 newest pairs stay.
- `--sheets-warn-rows N` — warn when either tab reaches `N` rows (default 3000
  of the 4000 limit, `0` disables), repeated every 10 minutes. The warning
  reports row counts, size in characters and the oldest unresolved request ID. The size of `Responses` is refreshed by full reads.
- `--compact-sheets` — use compact Unicode response cells (24,000 characters
  per cell, no `\uXXXX` escaping). This is now the default for Sheets;
  `--ascii-sheets` restores the legacy 12,000-character ASCII-escaped cells.
  Rows from both encodings can coexist in one Responses tab.
- `--idle-fast-sheets` — legacy idle-only polling that skips historical
  result cells while idle (full audits still occur).
- `--adaptive-poll` — bounded polling: 2 s after activity, 3 s after two idle
  minutes, 6 s after ten; HTTP 429 backs off 15/30/60 s and honours numeric
  `Retry-After`.
- `--stop-file PATH` / `--reload-file PATH` — local cooperative stop/reload
  (`reload` exits with code 75). An in-flight Google write is never killed.

`0.5.4+` uses incremental polling by default: full validation at startup and on
the first poll after each 30-second audit interval, metadata/ID/hash checks in
between, and a full read after any uncertainty. `snapshot()` still validates
the full payload.

Sheets rotation is opt-in (`--archive-sheets`); without it, reserve row space or
rotate to a fresh sheet. Only pairs with a completed receipt in the local journal
are removed, so appending an archived ID again replays its receipt without
running the tool. The model can no longer read archived responses from the
sheet. Do not sort or delete mailbox rows by hand while the worker runs. Receipts
belong to one configuration: rotate to a fresh sheet for a new
configuration/permission set, as rows from the old one are never archived.

## REST (local HTTP API)

```powershell
python -m primus_gateway.tokens create --output C:\Private\rest-tokens.json --scopes read
python -m primus_gateway --rest --tokens C:\Private\rest-tokens.json `
  --repo C:\Projects\Example --allow README.md
```

The listener binds to `127.0.0.1:8080` by default. Change with `--host` and
`--port`; a non-loopback bind requires TLS via `--tls-cert`/`--tls-key` or a
reverse proxy that terminates HTTPS (keep the listener on loopback).
The token file is a private JSON list of 1–64
`{"token", "scopes", "campaign_id"}` entries; scopes are subsets of
`read`/`write` (default `read`). Read-only tools need `read`; every other tool
needs `write`.

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/api/v1/health` | none | Liveness probe |
| GET | `/api/v1/openapi.json` | none | OpenAPI 3.0 document from the live registry |
| GET | `/api/v1/tools` | read | Tool inventory (`offset`, `limit` up to 50) |
| POST | `/api/v1/call` | read or write | One call: `{"tool", "arguments"}` |
| POST | `/api/v1/batch` | read or write | Up to 16 calls in one journaled request |

Send `Authorization: Bearer TOKEN`. `Idempotency-Key` (1–64 chars
`A-Za-z0-9_-`) maps to journal request ID; replays return the stored response
and the same key with a different body/credentials returns 409/conflict.
Request bodies are capped at 48,000 bytes; oversized bodies are rejected
before the journal. Responses larger than 32,000 bytes are paged: the reply is
`{"paged":{"request_id","part","parts","sha256","data"}}`; fetch parts 2..parts
with the same token and read-scope tool `gateway.response_page` (MCP:
`gateway_response_page`) and verify `sha256`. REST receipts belong to the token,
scope and campaign; old unowned receipts cannot be retrieved after upgrade.

`approval_required` is reported as HTTP 403 for `ask` tools; use allow/deny or
local approval instead. REST has its own journal namespace (`rest:` plus the
scope fingerprint), so IDs do not collide with stdin/Docs/Sheets. When a
`replay_safe` tool hits a storage failure, REST returns
`retryable_storage_unavailable` (503); retry with the same idempotency key and
identical request.

### Error codes and HTTP statuses

Failures keep the same short machine-readable code in the body
(`{"error": "<code>", "message": "<code>"}`); the HTTP status tells clients
whose fault it was. Unknown codes are reported as 500 so that internals never
leak.

| Status | Codes |
| --- | --- |
| 400 | `invalid_request` |
| 401 | `github_auth_failed` |
| 403 | `approval_required`, `approval_denied`, `path_denied`, `command_not_allowed`, `shell_not_allowed`, `repository_read_only`, `github_auth_required`, `github_forbidden`, token lacks scope |
| 404 | `tool_unavailable`, `unknown_request`, `not_found`, `path_unavailable`, `workspace_not_found`, `path_not_found`, `job_not_found`, `repository_not_found`, `github_not_found` |
| 409 | `request_id_conflict`, `outcome_unknown`, `base_changed`, `base_not_ancestor`, `count_mismatch`, `chat_card_mismatch`, `file_changed`, `github_conflict` |
| 413 | `request_too_large` |
| 422 | `invalid_arguments`, `not_text`, `not_a_file`, `not_a_directory`, `file_exists`, `file_not_found`, `edit_no_match`, `edit_not_unique`, `command_not_found`, `job_limit_reached`, `commit_sha_required`, `too_many_paths`, `file_too_large`, `diff_too_large`, `chat_too_large`, `github_validation_failed`, `github_request_too_large` |
| 429 | `github_rate_limited` |
| 502 | `github_redirect_blocked`, `github_protocol_error`, `github_request_failed`, `github_response_too_large` |
| 503 | `journal_unavailable`, `retryable_storage_unavailable`, `storage_unavailable`, `harness_closed`, `github_auth_unavailable`, `github_unavailable` |
| 504 | `github_timeout` |
| 500 | everything else (`tool_failed`, `invalid_tool_schema`, ...) |

`invalid_arguments` is deliberately terse and does not name the offending
field, because error codes are journaled and replayed verbatim. Read the exact
argument schema of a tool from `/api/v1/openapi.json` (`parameters`) or, over
MCP, from `tools/list` (`inputSchema`) before calling it.

## MCP stdio adapter (experimental)

The gateway can connect to multiple explicitly configured MCP servers. The
server command is always selected by the local operator, never by the model:

```powershell
python -m primus_gateway --mcp-command C:\Tools\my-mcp-server.exe --mcp-name docs
```

Pass server arguments with repeatable `--mcp-arg` options (or use the desktop
MCP editor). The adapter performs MCP initialization and tool discovery, then
exposes only tools whose metadata declares `annotations.readOnlyHint: true` and
does not declare `destructiveHint: true`; the remote input schema is used to
validate calls. Tools without a read-only hint are hidden.

**Important:** MCP annotations are advisory, not a security sandbox. A
configured MCP server is arbitrary local code running with the user's OS
permissions and may act independently of advertised tools. Only configure
servers you trust. The gateway never launches model-supplied commands. This
adapter covers MCP stdio tools only (not resources/prompts/installation).

Additional servers use repeatable `--mcp-server` JSON objects with `name`,
`command`, and `args`. Startup is all-or-nothing: if any configured server
fails to initialize, started clients are closed and the gateway does not enter
the polling loop. Each MCP request has a deadline; timeouts do not sandbox
trusted code.

## Streamable HTTP MCP (experimental)

Use `--mcp-server` with a JSON object such as
`{"name":"catalog","url":"https://example.com/mcp"}` (CLI) or configure it in
the desktop MCP tab. For remote devices use HTTPS with a normally trusted
certificate. Plain HTTP is accepted only on literal loopback addresses
(`127.0.0.1` or `::1`); there is no insecure TLS bypass. The client does not
follow redirects, forward Google credentials, use ambient HTTP proxies/cookies,
or accept credentials/query parameters in endpoint URLs.

This implements the handshake-based MCP revision 2025-03-26 with JSON and POST
SSE responses, optional session IDs and best-effort session DELETE. Not
included: legacy GET SSE, persistent server-initiated streams, sampling,
elicitation, MCP OAuth, arbitrary custom headers, automatic session restart or
replay of failed calls. Incompatible servers fail closed. Protocol reference:
<https://modelcontextprotocol.io/specification/2025-03-26/basic/transports>.

### Bearer credentials for HTTPS MCP

Install `pip install -e ".[auth]"` and store a token in the OS credential store:

```powershell
python -m primus_gateway.mcp_secrets store --name catalog --url https://example.com/mcp
```

Windows uses Credential Locker, macOS Keychain, Linux Secret Service (running
and unlocked desktop keyring required). There is no plaintext or
environment-variable fallback. The output reference (32 lowercase hex chars)
is placed in the explicit server definition:

```json
{"name":"catalog","url":"https://example.com/mcp","credential_ref":"<32 lowercase hexadecimal characters>"}
```

The token is looked up only at worker startup/discovery and sent only in the
Authorization header to the configured HTTPS endpoint; never to Google, the
journal or a stdio command argument. A reference is bound to server label, URL
and random generation; editing label/URL detaches it. Delete a local reference
with `python -m primus_gateway.mcp_secrets delete ...`; this is not remote
revocation. Authenticated endpoints require HTTPS, including loopback.

## SillyTavern headless mode (alpha)

Read-only `st.*` tools plus `/mcp` expose SillyTavern cards, lorebooks and
personas (and optional opt-in append-only ST JSONL chat storage) so any MCP/REST
client can use ST content without SillyTavern running. See
[ST_HEADLESS.md](../ST_HEADLESS.md) for the library layout, tools, chat
storage and limits.
