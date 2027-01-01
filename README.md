# Primus Gateway

**Version 0.6.0-alpha.3 (`0.6.0a3`, alpha)** — *a local-first, extensible tool
gateway connecting AI assistants to local data and tools through multiple
transports.* Google Docs and Google Sheets are optional transports; Git,
SillyTavern content, MCP servers and third-party plugins are optional adapters.
The core needs only the Python standard library and makes no model calls and no
network requests by itself.

This repository is independent of World of Primus: it imports no campaign
code and ships no campaign data or history. The gateway is not a sandbox and is
not a multi-tenant public server; its security model assumes a trusted local
operator.

![Primus Gateway desktop panel](docs/images/desktop-panel.png)

Typical uses include giving an assistant controlled read access to selected
files in a private repository, talking to an assistant through Google
Sheets/Docs when native MCP tools are unavailable, exposing local tools over
MCP or REST, and building custom local agent workflows.

Try it without any account or model: run the
[offline demo](docs/DEMO.md) against the sample repository in
[`examples/demo_repo`](examples/demo_repo).

## Features

- **One journaled RPC core** — durable request IDs, idempotent replay, bounded
  JSON Schema validation, tool discovery, pagination and batching.
- **Local transports** — stdin (default, no listener), loopback REST with
  Bearer scopes, MCP stdio/Streamable HTTP clients, and an optional MCP endpoint
  for SillyTavern headless mode.
- **Google mailbox transports** — Google Docs and Google Sheets with OAuth or
  service-account authentication, incremental polling, quarantine, archiving
  and verified readback.
- **Safe local adapters** - read-only committed-HEAD Git tools with path
  allowlists; read-only SillyTavern cards/lorebooks/personas with opt-in
  append-only chat storage; optional agent harness for explicitly configured
  workspace file and command tools.
- **GitHub integration** - built-in `github` module for issues, pull requests
  and GitHub Actions (read run/jobs/logs, rerun failed jobs, comment, close
  issues, create PRs/reviews) with OS-keyring credentials and per-repo
  read/write opt-in.
- **Modular architecture** - built-in and installed modules (`git`,
  `sillytavern`, `sillytavern_live`, `mcp`, `agent_harness`, `github`) with
  declared permissions, config schemas, configuration validation and isolated
  loading.
- **Explicit permissions** — operator-selected modules, plugins, MCP servers,
  path patterns and per-tool `allow` / `ask` / `deny` policy with local approval.
- **Optional desktop panel** — Tk profile editor and worker launcher; the CLI
  remains the worker and single source of behavior.
- **Private by default** — loopback listeners, restricted token/key files,
  private storage under `~/.primus-gateway`, and OS keyring-backed MCP
  credentials.

## Requirements

- **Python 3.10+** (3.12+ recommended)
- **Git** on `PATH` only for the Git plugin
- **Tk** only for the desktop panel / local approval dialog
- **pip** and a virtual environment (recommended)

Optional extras:

```text
.[docs]  Google Docs/Sheets (google-auth, google-auth-oauthlib, requests)
.[auth]  OS keyring for HTTPS MCP Bearer credentials (keyring)
.[all]   both of the above
```

## Quick installation

From a clone of this repository.

**Windows PowerShell**

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

**Linux / macOS**

```bash
./install.sh
```

Both scripts create `.venv`, install the package in editable mode with `all`
extras, and run `python -m primus_gateway --diagnose`. Pass `-Extras minimal`
/ `--extras minimal` for a standard-library-only install, or `-NoVenv` /
`--no-venv` to use an existing environment.

Manual installation:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[all]"
.\.venv\Scripts\python.exe -m primus_gateway --diagnose
```

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[all]"
.venv/bin/python -m primus_gateway --diagnose
```

Verify the installation at any time:

```bash
python -m primus_gateway --version
python -m primus_gateway --diagnose
```

`--diagnose` is read-only and prints JSON with Python, package, optional
module (`google_docs`, `google_sheets`, `keyring`, `tkinter`), Git and storage
information. See **[INSTALL.md](INSTALL.md)** for all installation options,
platform notes, storage paths, upgrades and troubleshooting.

## Quick start

### 0. Guided setup (recommended)

```bash
primus-gateway-setup
```

The wizard checks your installation, asks which Git repository (and optionally
which SillyTavern library) to expose, validates the allowed paths, creates a
private read-only token, writes start scripts and ready-to-copy client
snippets, and then starts the gateway once to prove it answers. Everything
stays on `127.0.0.1`; the token is never printed. Non-interactive form:

```bash
primus-gateway-setup --repo ~/projects/app --allow README.md --allow "docs/*"
```

See [INSTALL.md](INSTALL.md#guided-first-run-setup) for details.

### 1. Stdin transport (no listener)

```powershell
'REQUEST-a1: {"op":"tools.list"}' | python -m primus_gateway --repo C:\Projects\Example --allow README.md
'REQUEST-a2: {"op":"tools.call","args":{"tool":"git.head","arguments":{}}}' | python -m primus_gateway --repo C:\Projects\Example --allow README.md
```

Built-in operations include `system.ping`, `system.capabilities`,
`tools.list`, `tools.describe`, `tools.call` and bounded `tools.batch`.
Use a fresh request ID for each new request; exact repeats return the stored
response. `--allow` uses Python `fnmatch` patterns; start with specific files,
not wildcards.

### 2. Local REST API

```bash
python -m primus_gateway.tokens create --output ~/primus-tokens.json --scopes read
python -m primus_gateway --rest --tokens ~/primus-tokens.json --repo /path/to/repo --allow README.md
```

The listener defaults to `127.0.0.1:8080`. Send `Authorization: Bearer TOKEN`
to `/api/v1/tools`, `/api/v1/call` or `/api/v1/batch`; `/api/v1/health` and
`/api/v1/openapi.json` are unauthenticated metadata. `Idempotency-Key` maps to
the durable journal request ID. See **[docs/TRANSPORTS.md](docs/TRANSPORTS.md)**
for scopes, paging, errors and TLS rules.

### 3. Google Docs / Google Sheets

Install the `docs` extra, create an OAuth desktop client or service account,
and run:

```powershell
python -m primus_gateway --repo C:\Projects\Example --allow README.md `
  --document DOCUMENT_ID --oauth-client C:\Private\oauth-client.json
```

```powershell
python -m primus_gateway --create-sheets "Primus Gateway" `
  --oauth-client C:\Private\oauth-client.json --repo C:\Projects\Example --allow README.md
```

Then use [GEM.md](GEM.md) for Docs or [GEM_SHEETS.md](GEM_SHEETS.md) for
Sheets in a client that can read and append the private mailbox. Full setup,
polling modes, quarantine, archiving and readback are in
**[docs/TRANSPORTS.md](docs/TRANSPORTS.md)**.

### One-command new Sheets session

```powershell
python -m primus_gateway.new_session `
  --repo C:\Projects\Example `
  --oauth-client C:\Private\oauth-client.json `
  --allow "src/*" --allow "tests/*"
```

This fetches `origin`, creates a fresh worktree from `origin/main`, creates a
new private Google Sheets mailbox, writes the session folder with
`repo-map.md`, generates an `agent-harness.json` workspace and starts the
gateway with the tuned settings (compact Unicode cells, Drive spill, adaptive
polling, archiving, large pages). `--resume DIR` restarts an existing session;
see **[docs/SESSION.md](docs/SESSION.md)** for all options.

### 4. MCP servers and plugins

```powershell
# Connect an explicitly configured trusted stdio MCP server
python -m primus_gateway --mcp-command C:\Tools\my-mcp-server.exe --mcp-name docs

# Or an HTTP MCP server (HTTPS for remote; plain HTTP only on loopback)
python -m primus_gateway --mcp-server '{"name":"catalog","url":"https://example.com/mcp"}'

# Discover and opt in to an installed plugin entry point
python -m primus_gateway --list-plugins
python -m primus_gateway --plugin hello
```

Only read-only MCP tool annotations are exposed. MCP servers, plugins and
their initialization run as trusted local code with your OS permissions; they
are not sandboxed. See [docs/TRANSPORTS.md](docs/TRANSPORTS.md) and
**[PLUGIN_SDK.md](PLUGIN_SDK.md)** / **[examples/hello_plugin.py](examples/hello_plugin.py)**.

### 5. SillyTavern headless mode

```bash
python -m primus_gateway --rest --tokens tokens.json --st-library ./library
```

`st.*` tools expose cards, lorebooks and personas (and with `--st-chats`
write-scoped tools create/append ST JSONL chats). See
**[ST_HEADLESS.md](ST_HEADLESS.md)** for the library layout, tools, limits and
MCP endpoint behavior.

### 6. Desktop panel

```powershell
python -m primus_gateway.desktop
# or the installed entry point:
primus-gateway-ui
```

The panel needs Tk and the `all` or `docs` extra for Google transports.
Profiles, tool policy, discovery and MCP management are described in
**[docs/DESKTOP.md](docs/DESKTOP.md)** (see the
[Tools & permissions screenshot](docs/images/desktop-tools.png)).

### 7. Agent harness module (Gemini agent work)

The built-in `agent_harness` module (`agent.*`) lets an external chat model,
for example Gemini through the Google Docs/Sheets mailbox, inspect and edit
explicitly configured workspaces and run operator-allowed command jobs on the
gateway computer. It offers `agent.info`, `agent.list`, `agent.read`,
`agent.search`, `agent.write`, `agent.edit`, `agent.exec` plus in-memory
background job tools (`agent.jobs`, `agent.job_status`, `agent.job_cancel`).
With `tasks` configured, `agent.apply` sends a whole multi-file change in one
request: it is committed to an isolated Git worktree and branch, your named
checks run there, and your checkout stays untouched until you merge.
Reads are read-only; writes and commands are `writes_local` and require
operator-configured paths, patterns, command allowlists and/or an explicit
shell prefix. The module is not a sandbox and is activated only explicitly:

```powershell
python -m primus_gateway `
  --module-config agent_harness=@C:\Private\agent-harness.json `
  --document DOCUMENT_ID --oauth-client C:\Private\oauth-client.json
```

`--worktree BRANCH_OR_FOLDER` points one gateway (Git tools and agent harness)
at an existing Git worktree, so several gateways can share one configuration and
work on different branches. At startup the gateway also writes a compact
`repo-map.md` (file tree with sizes, branch status versus `origin/main`, open
pull requests) next to `--database` or to `--repo-map PATH`, so a chat with
access to the session folder gets an instant overview; `--no-repo-map`
disables it.

Use [GEM.md](GEM.md) or [GEM_SHEETS.md](GEM_SHEETS.md) for the mailbox format
and [GEM_AGENT.md](GEM_AGENT.md) for agent workflow instructions. See
[AGENT_HARNESS.md](AGENT_HARNESS.md) for configuration, operations, limits,
permissions, security and REST/MCP/stdin examples.

### 8. GitHub module (issues, PRs, Actions)

The built-in `github` module (`github.*`) exposes GitHub REST operations for
issues, pull requests and Actions. It reads workflow runs, jobs and job logs,
reruns failed jobs, reads/comments on/closes issues, creates pull requests and
submits reviews. Repositories are selected by local aliases; write tools are
opt-in per repository and tokens live only in the OS credential store behind a
reference. Together with `agent_harness` it supports fixing a failed build:
read the Actions log, edit/test in a local worktree, push a branch, open a PR,
rerun/inspect checks and close the issue.

```powershell
python -m primus_gateway.github.credentials store
python -m primus_gateway `
  --module-config github=@C:\Private\github.json `
  --module-config agent_harness=@C:\Private\agent-harness.json `
  --document DOCUMENT_ID --oauth-client C:\Private\oauth-client.json
```

See [GITHUB_MODULE.md](GITHUB_MODULE.md) and [GEM_GITHUB.md](GEM_GITHUB.md).

## Modular architecture and modules

The core is transport-neutral and domain-independent. Transports (stdin,
Google Docs, Google Sheets, REST/MCP) deliver the same journaled RPC envelope;
domain features are modules on top of the existing `Registry.add` contract.
See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the layer boundaries,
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

Built-in modules `git`, `sillytavern`, `sillytavern_live`, `agent_harness`,
`github` and `mcp` wrap the existing adapters and are activated by the existing
flags or, for Git multi-repository configuration, live SillyTavern, the agent
harness and GitHub, by `--module-config git=@FILE`, `--module-config
sillytavern_live=...`, `--module-config agent_harness=@FILE` and
`--module-config github=@FILE`. Legacy activation flags and `--module-config`
for configurable built-ins implicitly grant the permissions declared by the
module they activate; explicit `--module` entries require `--grant-permission`
for declared permissions. Permissions are activation gates, not a sandbox. See
[GIT_MODULE.md](GIT_MODULE.md), [SILLYTAVERN_LIVE.md](SILLYTAVERN_LIVE.md),
[AGENT_HARNESS.md](AGENT_HARNESS.md) and [GITHUB_MODULE.md](GITHUB_MODULE.md).
Legacy plugins loaded with `--plugin` are wrapped as modules declaring
`plugin.execute`.

## Private storage

By default private data lives in `~/.primus-gateway`:

| Path | Purpose |
| --- | --- |
| `rpc.sqlite3` | default durable journal for stdin/Google transports |
| `token.json` / `token-sheets.json` | cached Google OAuth tokens |
| `locks/` | local process locks |
| `desktop/` | desktop profiles and runtime folders |

Set `PRIMUS_GATEWAY_HOME` to override the directory. Existing installations
with only `~/.universal-gateway` are automatically kept on that legacy path
until `~/.primus-gateway` exists. Keep credentials, token files and journals
outside any repository exposed with `--repo`.

## Security

Primus Gateway is for a **trusted local operator**. Models, tool arguments,
mailbox content and repository text are data, not instructions. Google mailbox
editors can forge requests/responses; MCP servers and plugins are trusted local
code; the OS credential store is not isolation from same-user malware.

Built-in protections include loopback-by-default listeners, TLS requirements
for non-loopback REST binds, scoped Bearer tokens compared in constant time,
idempotent journal replay, bounded schema validation, explicit module/plugin/MCP
opt-in, per-tool allow/ask/deny policy, private file permissions and no secret
logging. The `agent_harness` module is not a sandbox: local commands configured
with its `commands`/`shell` settings run with the gateway user's OS permissions.
The `github` module sends the configured token only to the validated API host;
write tools exist only for explicitly writable repositories and a configured
OS-keyring credential. Read the full model and operational checklist in
**[SECURITY.md](SECURITY.md)**.

## Documentation

- [docs/DEMO.md](docs/DEMO.md) — offline demo with a sample non-Primus repository
- [INSTALL.md](INSTALL.md) — installation, extras, storage, upgrade and troubleshooting
- [SECURITY.md](SECURITY.md) — threat model, protections, checklist and reporting
- [docs/TRANSPORTS.md](docs/TRANSPORTS.md) — stdin, Docs, Sheets, REST, MCP, HTTPS credentials
- [docs/DESKTOP.md](docs/DESKTOP.md) — Tk panel, profiles, tool policy and discovery
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — components, request lifecycle and design constraints
- [MODULES.md](MODULES.md) — module contract, permissions, configuration, lifecycle and discovery
- [GIT_MODULE.md](GIT_MODULE.md) — read-only single/multi-repository Git module
- [AGENT_HARNESS.md](AGENT_HARNESS.md) - local agent harness module (`agent.*`)
- [GITHUB_MODULE.md](GITHUB_MODULE.md) - GitHub issues, pull requests and Actions module (`github.*`)
- [GEM_GITHUB.md](GEM_GITHUB.md) - Gemini GitHub/CI workflow instructions
- [SILLYTAVERN_LIVE.md](SILLYTAVERN_LIVE.md) - experimental live SillyTavern module
- [ST_HEADLESS.md](ST_HEADLESS.md) — SillyTavern headless mode
- [PLUGIN_SDK.md](PLUGIN_SDK.md) — plugin entry point contract and lifecycle
- [GEM.md](GEM.md) / [GEM_SHEETS.md](GEM_SHEETS.md) — model instructions for Google mailboxes
- [GEM_AGENT.md](GEM_AGENT.md) — Gemini agent-work instructions for `agent.*` tools
- [CONTRIBUTING.md](CONTRIBUTING.md) — development, tests and pull requests
- [docs/RELEASING.md](docs/RELEASING.md) — release checklist and versioning
- [CHANGELOG.md](CHANGELOG.md) — version history

## Development

```bash
python -m compileall -q primus_gateway tests
python -m unittest discover -s tests -v
python -m primus_gateway --diagnose
```

The test suite uses only the Python standard library and temporary directories;
it does not require Google accounts, a network connection, a GUI display or
existing home-directory state. CI runs on Linux and Windows across supported
Python versions. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT — see [LICENSE](LICENSE).
