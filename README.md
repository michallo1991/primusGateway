# Primus Gateway — universal 0.4

Independent local tool gateway. Google Docs is one transport, Git is one
optional read-only module. No imports from World of Primus, no Gemini API key. The
default stdin transport has no inbound network listener; the optional REST
listener binds to loopback only. This is a standalone prototype, extracted
without campaign data or history. The original campaign gateway remains
unchanged.

## Run locally (Python 3.10+, Git for the Git plugin)

From the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
'REQUEST-a1: {"op":"tools.list"}' | .\.venv\Scripts\python.exe -m primus_gateway --repo C:\Projects\Example --allow README.md
'REQUEST-a2: {"op":"tools.call","args":{"tool":"git.head","arguments":{}}}' | .\.venv\Scripts\python.exe -m primus_gateway --repo C:\Projects\Example --allow README.md
```

Use a new request ID for each new request; exact repeats return the stored
response. To browse use git.tree and git.read with the SHA from git.head.
Only the current committed HEAD is exposed, not local changes or history.
Use repeatable --allow for explicit path patterns. Patterns use Python
fnmatch (asterisks can cross directory separators). Start with specific
files, not wildcards. Git must be trusted and available on PATH.

The built-in protocol provides system.ping, system.capabilities,
tools.list, tools.describe, tools.call and bounded tools.batch (up to
eight read-only calls). The Git adapter exposes git.head, git.tree,
git.read, git.search, git.log and git.diff. Reads and history are tied
to the current committed HEAD; working-tree changes, remotes, credentials
and Git write operations are not exposed. Search is bounded to 500 files / 20 MB per
request and returns at most 8 matches per page. Diffs are restricted to
allowlisted paths, an ancestor of the current commit, 50 paths and 2 MB
of source data per request.

### Multiple Git repositories by alias

The built-in read-only `git` module also supports multiple explicitly
configured repositories selected by readable aliases, never by model-supplied
paths. Configure it with a JSON object or a JSON file:

```powershell
python -m primus_gateway --module-config git=@C:\Private\git.json `
  --list-tools-json
```

```json
{
  "repositories": {
    "alpha": {"path": "C:\\Projects\\Alpha", "allow": ["README.md", "src/**"],
              "description": "Main project"},
    "notes": {"path": "C:\\Projects\\Notes", "allow": ["*.md"]}
  }
}
```

Multi-repository mode adds `git.repos`, `git.status`, `git.files`, `git.show`,
`git.branches`, `git.tags` and alias-based `git.head`, `git.read`,
`git.search`, `git.log`, `git.diff` with pagination, result limits, large-file
page reads and per-repository allowlists. Everything remains read-only: no
push, commit, file writes, remotes or credentials. Legacy `--repo/--allow`
keeps the original six tools and journal fingerprint. See
[GIT_MODULE.md](GIT_MODULE.md) for configuration, operations, limits,
security and REST/MCP/Sheets examples.

### Agent harness module

The built-in `agent_harness` module (`agent.*`) lets an external chat model,
for example Gemini through the Google Docs/Sheets mailbox, inspect and edit
explicitly configured workspaces and run operator-allowed command jobs on the
gateway computer. It offers `agent.info`, `agent.list`, `agent.read`,
`agent.search`, `agent.write`, `agent.edit`, `agent.exec` plus in-memory
background job tools (`agent.jobs`, `agent.job_status`, `agent.job_cancel`).
Reads are read-only; writes and commands are `writes_local` and require
operator-configured paths, patterns, command allowlists and/or an explicit
shell prefix. The module is not a sandbox and is activated only explicitly:

```powershell
python -m primus_gateway `
  --module-config agent_harness=@C:\Private\agent-harness.json `
  --document DOCUMENT_ID --oauth-client C:\Private\oauth-client.json
```

Use [GEM.md](GEM.md) or [GEM_SHEETS.md](GEM_SHEETS.md) for the mailbox format
and [GEM_AGENT.md](GEM_AGENT.md) for agent workflow instructions. See
[AGENT_HARNESS.md](AGENT_HARNESS.md) for configuration, operations, limits,
permissions, security and REST/MCP/stdin examples.

## MCP stdio adapter (experimental)

The gateway can connect to multiple explicitly configured MCP servers. The server
command is selected by the computer's owner, never by the model:

```powershell
python -m primus_gateway --mcp-command C:\Tools\my-mcp-server.exe --mcp-name docs
```

Pass server arguments with repeatable `--mcp-arg` options. The adapter
performs MCP initialization and tool discovery, then exposes only tools
whose metadata declares `annotations.readOnlyHint: true` and does not
declare `destructiveHint: true`. The remote input schema is used to
validate calls. Tools without a read-only hint are hidden.

**Important:** MCP annotations are advisory, not a security sandbox.
A configured MCP server is arbitrary local code running with the user's
OS permissions and may perform actions independently of the tools it
advertises. Only configure servers you trust. The gateway does not launch
servers based on model-supplied commands. This prototype supports MCP
stdio tools only in this adapter, not MCP resources, prompts or server
installation.

## Google Docs (experimental)

Install with `python -m pip install -e ".[docs]"` in your virtual environment.
Enable the Google Docs API in a Google Cloud project and create an OAuth
client of type **Desktop app**. Configure the consent screen and add your
Google account as a test user if the app is not verified. Download the
client JSON outside your repositories, then run:

```powershell
.\.venv\Scripts\python.exe -m primus_gateway --repo C:\Projects\Example --allow README.md --document DOCUMENT_ID --oauth-client C:\Private\oauth-client.json
```

The first run opens a browser for consent; the refresh token is cached in
`~/.universal-gateway/token.json` (or `--token-file`) with restricted
permissions. Later runs reuse it. As an alternative, a dedicated Google
service account can be used with `--key C:\Private\service-account.json`;
keep that key outside all repos and restrict it to owner-only access
(e.g. chmod 600 on Linux/macOS). Give the user or service account editor
access to a fresh private Google document.

Use the instructions in GEM.md with the document link in a Gemini chat/Gem
that can read and append Google Docs. Stop with Ctrl+C.
Use a fresh private document for each repository or permission change.
Do not run multiple workers against one document. Polling retries
revision/network conflicts using a durable response journal. Mailboxes are
limited to 500,000 characters. Use `--archive-docs` to enable explicit,
journal-verified archiving of old complete pairs when the document is idle
and above 350,000 UTF-16 units; the newest three pairs and all notes or
pending requests are kept. Without that option, rotate to a fresh document
before the hard limit.

**Security:** every document editor can issue requests, every reader can
see the results, and Google retains document version history. A document
editor can also forge responses; this is a trusted mailbox, not an
authenticated model channel. The local journal contains private results.
Do not expose secrets even if committed; filename exclusions are not a
secret scanner. Use a dedicated checkout and narrow allowlist. Local
plugin code is trusted Python code, not sandboxed. The registry exposes only
explicitly enabled tools; the Git module is read-only and has no writes,
shell or remote Git operations. Local commands and file writes are available
only when the operator explicitly configures and grants the `agent_harness`
module (see [AGENT_HARNESS.md](AGENT_HARNESS.md)); configured commands are not
sandboxed. MCP server execution must be explicitly configured
by the local operator; the configured server itself is trusted code and
is not sandboxed. There is no automatic document rotation and the local
journal is never pruned automatically; Docs archiving is opt-in.

## SillyTavern headless mode (alpha)

Read-only `st.*` tools plus an MCP endpoint let any client play with SillyTavern cards and lorebooks without SillyTavern running. See [ST_HEADLESS.md](ST_HEADLESS.md).

### Live SillyTavern control (experimental)

Separate from the stateless `st.*` content engine, the optional
`sillytavern_live` module (`st.live.*`) controls a **real SillyTavern frontend
running in headless Chromium** through CDP, so a client can open existing
sessions, read native ST history, prepare context for an external model without
calling any model, or explicitly generate with the model configured in ST and
approve/cancel turns — without opening the visible ST UI. Config is explicit
(`--module-config sillytavern_live=...`); generation is disabled by default and
may use a paid ST provider only after opt-in. Tests and demos can use the
deterministic `backend: "simulator"` without ST, Chrome or paid calls. See
[SILLYTAVERN_LIVE.md](SILLYTAVERN_LIVE.md) for analysis, configuration,
operations, security and limitations.

### Crash between a tool and its journal entry

The gateway reserves a request ID before running a tool and stores the result
afterwards. If the process dies in between, a retry of the same ID reports
`outcome_unknown`, because the effect may already have happened. A tool that
is itself idempotent per request ID (it keeps its own durable receipt, like the
Primus campaign bridge) can opt in with `Registry.add(..., replay_safe=True)`
(0.5.3+): the retry then runs it again and gets its stored receipt, so the
client is never stuck. Do not set the flag on a tool without such a receipt.

## Modular architecture and modules

The core is transport-neutral and domain-independent. Transports (stdin,
Google Docs, Google Sheets, REST/MCP) deliver the same journaled RPC
envelope; domain features are modules on top of the existing `Registry.add`
contract. See [ARCHITECTURE.md](ARCHITECTURE.md) for the layer boundaries and
[MODULES.md](MODULES.md) for the module author guide and
[`examples/hello_module.py`](examples/hello_module.py) for a minimal module.

A module declares its operations, required permissions, dependencies and
configuration schema using `primus_gateway.modules.Module`. The module manager
validates configuration, checks operator grants, loads modules in dependency
order, isolates and rolls back a failing module, and reports status through
`system.capabilities` and local discovery:

```powershell
python -m primus_gateway --list-modules
python -m primus_gateway --list-modules-json
python -m primus_gateway --module hello --grant-permission example.greet
python -m primus_gateway --repo C:\Projects\Example --allow README.md --disable-module git
```

Built-in modules `git`, `sillytavern`, `sillytavern_live`, `agent_harness` and
`mcp` wrap the existing adapters and are activated by the existing flags below
or, for Git multi-repository configuration, live SillyTavern or the agent
harness, `--module-config git=JSON` / `--module-config sillytavern_live=...` /
`--module-config agent_harness=...`. Legacy activation flags and
`--module-config` for configurable built-ins implicitly grant the permissions
declared by the module they activate; explicit `--module` entries require
`--grant-permission` for declared permissions. `--module-config NAME=JSON`
also accepts `NAME=@PATH` for a local JSON file. Permissions are activation
gates, not a sandbox. Existing CLI invocations without the new flags keep the
same journal channel fingerprint. See [GIT_MODULE.md](GIT_MODULE.md) and
[AGENT_HARNESS.md](AGENT_HARNESS.md).

## Plugin contract

Create a local Python adapter with register(registry) and call
registry.add(name, handler, description, schema, enabled=True,
read_only=True). The gateway validates a bounded JSON Schema subset
(object, required, properties, additionalProperties, primitive types,
enum and basic bounds); plugin handlers must still validate domain rules.
Raise ToolError with a non-sensitive error code. See git_plugin.py and [PLUGIN_SDK.md](PLUGIN_SDK.md) for a complete
third-party plugin example and lifecycle contract. Legacy plugins loaded with
`--plugin` are wrapped as modules declaring `plugin.execute` (granted by the
legacy flag); new extensions should use the `primus_gateway.modules` entry
point group described in [MODULES.md](MODULES.md).

Third-party plugins can register a Python package entry point:

```toml
[project.entry-points."primus_gateway.plugins"]
my_tool = "my_package.gateway_plugin:register"
```

Install that package in the same Python environment, inspect installed
plugins with `python -m primus_gateway --list-plugins`, then opt in
explicitly with `--plugin my_tool`. Plugin imports execute local Python
code with the gateway user's permissions; only install trusted packages.
The gateway never loads every installed plugin automatically.

## Tests

```powershell
python -m unittest discover -s tests -v
```

Planned: automatic Sheets rotation, richer MCP compatibility, and only
then a separate Primus campaign adapter. The standalone transport is
already reusable by a campaign without importing campaign data or state.
Keep the existing campaign journal untouched until migration tests pass.

## Development

The MIT-licensed project is in alpha. CI runs the standard-library test
suite on Python 3.10–3.12 under Linux and Windows:

```powershell
python -m compileall -q primus_gateway tests
python -m unittest discover -s tests -v
```

See LICENSE for terms. Do not treat this prototype as a hardened remote
execution service; the stdin transport has no network listener and the
REST listener binds to loopback by default.


## Google Sheets transport (experimental)

Enable **Google Sheets API** in the Google Cloud project. For OAuth, create
a new private mailbox with the restricted `drive.file` scope:

```powershell
python -m pip install -e ".[docs]"
python -m primus_gateway --create-sheets "Primus Gateway" --oauth-client C:\Private\oauth-client.json --repo C:\Projects\Example --allow README.md
```

The program prints the link. Copy it into Gemini with [GEM_SHEETS.md](GEM_SHEETS.md).
Restart with `--sheets ID_OR_LINK` instead of `--create-sheets`; never create
a new mailbox just to restart. OAuth can access only sheets authorized for
this application (a pre-existing manually created spreadsheet may not be
accessible). For an existing private sheet, alternatively use a dedicated
service account with editor access and `--sheets ID --key PATH`. The two
tabs require exact headers:

| Requests | ID | Operation | Arguments | Status |
| --- | --- | --- | --- | --- |
| Responses | ID | Result | Status | Part / Parts / SHA256 / RequestSHA256 |

The gateway only appends response rows using RAW writes; the request
Status stays PENDING, and response completeness determines completion.
Responses larger than 12,000 JSON characters are split and checksummed.
The local RPC journal remains authoritative for retries. An incomplete or
damaged response, a bad header or an incomplete row stops processing rather
than guessing. A bad *request* no longer stops the worker (0.5.2+): a
conflicting ID, an invalid row or an edited completed request is quarantined.
None of its variants is executed (a completed one is never re-run), it is
logged once, and an unanswered ID gets an `ERROR` row `request_id_conflict`
so the client resends under a new ID. Preparation and migration still use the
strict `snapshot()` and fail on any such row. Use one worker and a new sheet for each configuration/permission
change. Sheets and Docs have separate journal namespaces and OAuth caches.
Add `--readback` to mirror responses longer than 12,000 characters into a
fresh private Docs document, verify the full payload by reading it back,
and cache only the document link in SQLite. Readback creation is best-effort
between polls and never blocks the mailbox write. There is no automatic
Sheets rotation or archive yet (4,000 rows per tab; reserve space for a
maximum-sized response). Reads currently fetch both tabs as one batch,
not a cursor. A compromised spreadsheet editor can forge
requests and responses; checksums detect accidental corruption, not
authenticity. Do not reuse the original ad hoc test sheet without matching
headers and removing its test data; preferably create a fresh mailbox.

### Incremental polling and full audits

The worker validates the whole mailbox at startup and on the first poll
after each 30-second audit interval. Between audits it reads all request
rows, the response header, and response IDs, part numbers and hashes. The
worker uses the validated response index plus its acknowledged appends to
skip reading historical Result cells during both active and idle polling.

A changed request prefix, mismatched response metadata, quarantine, or an
uncertain append triggers a full read before the next dispatch. This keeps
duplicate request checks and response integrity validation in the existing
full parser. Edits to historical Result cells alone are detected at the next
full audit. Keep the mailbox append-only and run one response writer.
Explicit `snapshot()` reads, including migration and verified readback,
always validate the complete payload. Python callers can select full-only
polling with `SheetsTransport(..., incremental=False)`.

### Legacy experimental idle polling

Use `--idle-fast-sheets` to skip downloading historical Result cells during
unchanged, idle cycles. The first read and at least one full audit every
30 seconds validate all response bodies. Idle checks still read all request
rows and the response ID/status/part/hash columns. Any change in that
metadata forces a complete validated snapshot before a tool can execute.
An append attempt invalidates the idle cache, including on an uncertain
network result. The public snapshot() method always reads the full mailbox.

This reduces bytes transferred while idle, not the number of API requests
per idle poll. A changed mailbox can incur an extra read. Edits to Result
alone are detected on the next full audit (or before any new dispatch),
not necessarily the very next idle poll. This option selects the legacy
idle-only algorithm instead of incremental polling.

### Adaptive polling and cooperative stop

Use `--adaptive-poll` to wait 2 seconds after recent activity, 3 seconds after
two idle minutes and 6 seconds after ten, paced by actual read calls. HTTP 429
backs off 15, 30 and 60 seconds; other retryable failures start at 6 seconds.
Numeric `Retry-After` is honored up to one hour. A locked local journal is
retried without executing or repeating a request. The fixed 3-second interval
remains the default.

`--stop-file PATH` and `--reload-file PATH` provide local cooperative control.
A stop exits normally; a reload exits with code 75 so a supervisor can restart
the worker after an update. An in-flight Google write is never killed.

## REST transport (local API)

Serve the same journaled RPC core over HTTP with `--rest`:

```powershell
python -m primus_gateway --rest --tokens C:\Private\rest-tokens.json --repo C:\Projects\Example --allow README.md
```

The listener binds to `127.0.0.1:8080` by default. Change the address with
`--host` and `--port`, and either terminate HTTPS with a reverse proxy or
pass `--tls-cert` and `--tls-key` directly. The token file is a private JSON
list of 1..64 `{"token", "scopes", "campaign_id"}` entries; scopes are
`read` and `write` (default `read`). Read-only tools need `read`; every
other tool needs `write`. Generate tokens yourself, keep the file outside
repositories, and restrict its permissions (600 outside Windows).

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | /api/v1/health | none | Liveness probe |
| GET | /api/v1/openapi.json | none | OpenAPI 3.0 document from the live registry |
| GET | /api/v1/tools | read | Tool inventory (`offset`, `limit` up to 50) |
| POST | /api/v1/call | read or write | One call: `{"tool", "arguments"}` |
| POST | /api/v1/batch | read or write | Up to 8 calls in one journaled request |

Send `Authorization: Bearer TOKEN`. `Idempotency-Key` (1..64 characters from
`A-Za-z0-9_-`) maps to the journal request ID: replaying a key returns the
stored response, and the same key with a different body is rejected with
409 instead of executing twice. Request bodies are capped at 16,000
characters; oversized request bodies are rejected before the journal.
Responses larger than 32,000 bytes are paged (0.5.1+): the journal keeps the
full result and the reply is `{paged:{request_id,part,parts,sha256,data}}`.
Fetch parts 2..`parts` with the original Bearer token and the read-scope tool `gateway.response_page`
(MCP: `gateway_response_page`, arguments `request_id` and `part`), concatenate
every `data`, verify `sha256` and parse the JSON (`{result:...}`). Errors return small machine-readable codes; paths, tracebacks
and tokens are never logged or returned. Tool policy `ask` is reported as
`approval_required` (403) over REST; use allow/deny policies or local
approval instead. REST requests use their own journal namespace
(`rest:` scope fingerprint), so request IDs cannot collide with stdin,
Docs or Sheets traffic. The journal stays authoritative across restarts.
Each HTTP receipt belongs to the token and its configured scopes and campaign.
An existing key cannot be reused under different credentials. Older HTTP receipts
without an owner cannot be retrieved over REST or MCP after upgrading.

When a tool marked `replay_safe` encounters a storage failure, the gateway returns
`retryable_storage_unavailable` (503 over REST). Retry with the same idempotency key
and identical request, including any tool-level request ID.

## Desktop panel (experimental)

Install the package in your own Python virtual environment (including Tk):

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[docs]"
.\.venv\Scripts\python.exe -m primus_gateway.desktop
```

The installed `primus-gateway-ui` entry point also opens the panel.
Connection, Tools & permissions, Advanced and Log tabs separate daily
operation from configuration. Pick Google Sheets or Docs, a credential
file, a private mailbox, and optional Git path allowlist. For a fresh
OAuth Sheets mailbox leave its ID blank and click Create private Sheets
mailbox, then Start gateway. Docs requires an existing document.
Plugin entry points are listed without importing them. Opt in by name.
MCP supports up to six configured stdio or Streamable HTTP servers;
the panel does not install servers or turn read-only annotations into a
sandbox. No automatic discovery or execution of downloaded tools.

Profiles are saved under ~/.universal-gateway/desktop with a separate
runtime directory, journal and token cache for each profile. They store
credential paths, not credential contents. Do not put secrets in MCP
arguments or profile names. Use a new profile and private mailbox when
changing exposed tools or permissions; existing profiles allow transport
tuning without changing their scope. Save, start and stop are local actions.
The panel runs the same CLI in a subprocess and uses a cooperative stop
signal rather than killing an in-flight operation. Authorization or a tool
call may need to finish before shutdown. The status "Worker running" means
the local mailbox lock is acquired, not a confirmed Google API health check.
One desktop instance and one standalone worker per mailbox are enforced
locally; this is not a distributed lock across computers or separate
campaign implementations.

The desktop is independent of World of Primus and does not migrate any
campaign state. Existing CLI options remain supported. Tkinter was chosen
over Electron or a local web service to avoid additional dependencies,
network exposure and a second RPC engine. The UI is English for this
standalone public project; localization and additional transport types can follow after testing. No automatic publication, write tools or remote
installation are enabled. The native window itself needs a manual GUI test.

## Per-tool permission policy (experimental)

In addition to selecting plugins and Git paths, restrict individual tool
names with an explicit JSON object. The desktop has a **Tool policy** tab with a local inventory and permission selector. The stored JSON format (also accepted by the CLI) is, for example:

```json
{"git.head":"allow","git.read":"ask","git.search":"deny"}
```

- **allow**: execute an enabled read-only tool after argument validation.
- **ask**: require local confirmation for that exact invocation. The desktop
  worker displays the validated arguments in a local window. Allow once
  authorizes only this call; close, deny, timeout (60 seconds), shutdown or
  an unavailable GUI deny it. No approval comes from Google or the model.
- **deny** (including unlisted names): hide the tool from discovery and
  reject calls, including calls inside a batch.

Existing profiles without an explicit policy preserve the previous read-only plugin opt-in behavior. New desktop profiles start with an empty explicit policy (deny every tool). The **Legacy access** button restores the old behavior only after confirmation. Policies never enable disabled
or write-capable tools, nor widen the Git path allowlist. Tool descriptions
include the effective permission when a policy is configured.
A denied invocation receives a terminal error; an exact retry with the same
request ID replays that result, not a second confirmation. Use a new ID only
for a new invocation after the user requests it. No automatic retry of a
denial. The journal stores results as before; no approval token is exposed
through RPC.

Local CLI discovery (uses configured trusted adapters, no Google access):

```powershell
python -m primus_gateway --repo C:\Projects\Example --allow README.md --list-tools
```

CLI workers can use `--tool-policy` with the JSON object as a single argument.
`--local-approval` explicitly enables the local GUI confirmation callback
for ask tools; otherwise ask fails with approval_required. The desktop
enables it when the profile contains ask. No display is needed for allow
or deny. Existing desktop profiles load without conversion; policy changes
require a new profile and private mailbox. When using the CLI directly,
also use a fresh mailbox for policy changes, not a live queue with old
requests. The journal scope includes the explicit policy.

This is an additional application-level restriction, not a sandbox for
trusted plugins or MCP executable code. Google mailbox editors can still
submit requests; only local approval can authorize an ask invocation.
No write tools, remote grants, automatic permanent approvals, or background
approval service have been introduced. Native approval dialog behavior
still needs a manual desktop test.

### Graphical tool discovery

1. Enter a profile name and configure Git paths, installed plugins and/or
   trusted local MCP servers. Google credentials and a mailbox are not
   required for discovery.
2. Open **Tool policy** and select **Discover tools**. After confirmation,
   a separate local process starts the configured adapters, lists their
   registered tools, then exits. The gateway does not authorize Google,
   create a mailbox, open its RPC journal or invoke registered handlers.
   Trusted plugin/MCP initialization itself may perform arbitrary actions.
3. Select an available tool and choose allow, ask or deny, then Apply.
   The table distinguishes discovered availability, effective permission
   and saved rules. Unavailable rules remain visible; denying them removes
   their saved grant. New discoveries never automatically receive a grant
   under an explicit policy. Refresh discovery after changing adapters;
   the editor rejects new grants based on an outdated configuration.
4. Save the profile or create a fresh private Sheets mailbox. Existing
   mailbox permission bindings cannot be silently changed.

The local CLI also supports `--list-tools-json` for structured inventory,
using exactly the same adapter options as a worker. It rejects Google
transport options. The inventory includes registered disabled tools, but
not MCP tools discarded by the existing read-only/schema filter. It is
not an assertion that third-party annotations are truthful.

Discovery is bounded by a 150-second subprocess timeout and runs outside
the UI event loop. Failures do not grant any additional permissions. The
desktop requires a valid profile name so discovery and execution use the
same working directory. Native window behavior has not been validated by
headless tests.

### Multiple MCP servers

Open the **MCP** tab to add, edit or remove up to six stdio or Streamable HTTP servers in a
profile. Each server has its own executable, arguments and unique label.
Tools appear under `mcp_<label>.<tool>`. Labels that normalize to the
same namespace are rejected; ambiguous normalized tool names are not
exposed. The read-only filter and per-tool permissions still apply.

**Import JSON…** accepts the command/args subset of configuration files
with either a top-level `mcpServers` or `servers` object:

```json
{
  "mcpServers": {
    "notes": {"command": "python", "args": ["C:/local/notes_server.py"]},
    "catalog": {"type": "stdio", "command": "node", "args": ["C:/local/catalog_server.js"]}
  }
}
```

Import only reads a local file, previews compatible entries and asks for
confirmation. Entries containing nonempty environment settings, authentication headers,
custom working directories, disabled flags or other unsupported
fields are skipped and reported. Secrets in command arguments are not
detected or redacted automatically: do not import such arguments. Use
absolute paths; the desktop starts servers from its profile runtime
directory, not the imported application's directory. Existing servers
are not silently replaced. No downloading or installation is performed
by the import feature. Trusted executable initialization can itself run
arbitrary local code or use the network.

After any MCP configuration change the desktop clears MCP grants and
discovery. A legacy-access profile becomes explicit deny-all. Discover
tools again and grant the necessary permissions. A change to an existing
mailbox binding requires a new profile and private mailbox.

The previous single-server CLI flags continue to work. Additional
servers use repeatable `--mcp-server` arguments, each a JSON object with
`name`, `command`, and `args`. With no additional servers, the old journal
fingerprint remains unchanged. Configurations with added servers include
their definitions in the scope fingerprint. The MCP adapter itself is
all-or-nothing: if a configured server fails to initialize, the MCP module
closes its started clients and registers none of its tools. Since MCP is a
module, other independently configured modules can still start and report the
failure through the module report (`--list-modules`). Each MCP request uses a
deadline, including notifications, and the startup discovery shares a
single per-server deadline. These timeouts do not sandbox trusted code
or guarantee cleanup of descendants independently spawned by that code.

No automatic environment-secret transfer, server
installation, write tools or live changes to a running worker are
supported by this stage. Native desktop dialogs need a manual GUI test.

### Streamable HTTP MCP (experimental)

In the **MCP** tab choose HTTP as the transport and enter an explicit
endpoint, for example `http://127.0.0.1:8000/mcp`. For remote devices
use HTTPS with a normally trusted certificate. Plain HTTP is accepted
only on literal loopback addresses (127.0.0.1 or ::1); there is no
insecure TLS bypass. The client does not follow redirects, forward
Google credentials, use ambient HTTP proxies or cookies, or accept
credentials/query parameters in endpoint URLs. Configure only trusted
endpoints. Remote servers receive MCP arguments when tools are called.

CLI: repeat `--mcp-server` with a JSON object such as
`{"name":"catalog","url":"https://example.com/mcp"}`.
JSON import accepts entries with explicit type `http` or
`streamable-http` and a compatible URL, without authentication fields.
A profile can mix stdio and HTTP servers. Tool policy, namespace
collision protection and read-only annotations apply equally.

This deliberately implements the handshake-based MCP revision
2025-03-26 used by the existing stdio adapter, with JSON and POST
SSE responses, optional session IDs and best-effort session DELETE.
No legacy GET-based SSE, persistent server-initiated stream, sampling,
elicitation, MCP OAuth, arbitrary custom headers, automatic session restart or replay
of a failed call. Incompatible servers fail closed. HTTP reads have
socket timeouts, response size limits and elapsed-time checks between
chunks; OS DNS/connection and individual blocking reads can exceed
the nominal elapsed-time budget. No claim of full MCP conformance.
Protocol reference:
https://modelcontextprotocol.io/specification/2025-03-26/basic/transports

The tests use ephemeral loopback HTTP servers. Live remote TLS
deployments and native desktop dialogs require separate testing.

### Bearer credentials for HTTPS MCP

Install the optional OS credential-store dependency:

```powershell
python -m pip install -e ".[docs,auth]"
```

In **MCP**, add/select an HTTPS server and click **Set token…**. Enter the
token in the masked dialog. The profile stores a random credential
reference, not the token. Windows uses Credential Locker; macOS uses
Keychain; Linux uses Secret Service (a running, unlocked desktop
keyring is required). If the selected OS backend is unavailable, the
operation fails; there is no plaintext or environment-variable fallback.
The token is looked up only at worker startup, including tool discovery.
It is sent only in the Authorization header to the explicitly configured
HTTPS endpoint, never to Google, the RPC journal, or a stdio subprocess
argument. Remote servers receive their own credentials and tool arguments.
Only trust servers and local plugins you have reviewed. The OS store is
not isolation from malicious code running as the same user.

A reference is bound to the exact server label, URL, and a random
generation. Editing the label or URL detaches the old reference.
A replacement creates a new reference instead of overwriting an old
credential; this changes the profile binding and requires a fresh
profile and mailbox. Detaching a token or discarding an edited profile
does not revoke the previous token on the remote service or automatically
delete its keyring entry. Remove obsolete entries locally and revoke them
at the provider when appropriate. Keep the references for cleanup.

CLI (interactive hidden input; no token in the command line):

```powershell
python -m primus_gateway.mcp_secrets store --name catalog --url https://example.com/mcp
```

Use the printed reference in an explicit server definition:

```json
{"name":"catalog","url":"https://example.com/mcp","credential_ref":"<32 lowercase hexadecimal characters>"}
```

Delete an obsolete local reference with
`python -m primus_gateway.mcp_secrets delete --name catalog --url https://example.com/mcp --reference REFERENCE`.
This removes the local entry only; it is not remote revocation.
Never import raw Authorization headers, secrets, or credential references
from another application's configuration. Authenticated endpoints require
HTTPS, including loopback. Missing/rejected credentials fail closed.
Literal echoes of the token in a tool result are rejected; this is not
general data-loss prevention. OAuth discovery/refresh, arbitrary auth
headers and automated token rotation are outside this first version.

Backend APIs are provided by Python keyring:
https://keyring.readthedocs.io/en/stable/
