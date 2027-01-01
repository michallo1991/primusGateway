# Architecture

Primus Gateway is a standalone, transport-independent tool gateway. It keeps
the bounded RPC/journalling core separate from transports and adapters, and it
does not import campaign code or data from other repositories.

```text
 transport (stdin | Docs | Sheets | REST | MCP stdio/HTTP)
                       |
                       v
              Gateway / Registry / Policy
             /          |            \
      Git plugin   ST headless    MCP / plugins
             \          |            /
              durable SQLite journal
```

## Core pieces

| Module | Responsibility |
| --- | --- |
| `core.py` | RPC envelope validation, durable journal/idempotency, tool registry, bounded JSON Schema validation, batching and paging |
| `rest.py` | Loopback HTTP REST adapter with Bearer token scopes, `Idempotency-Key`, OpenAPI generation and response paging |
| `google_docs.py` / `google_sheets.py` / `google_auth.py` | Trusted Google mailbox transports, OAuth/service-account authentication, revision-aware writes |
| `archive.py` / `readback.py` | Explicit Docs/Sheets archiving and verified Docs readback for large Sheets responses |
| `spill.py` / `repo_map.py` | Drive JSON spill pointers for large Sheets responses and the startup `repo-map.md` session overview |
| `git_plugin.py` | Read-only committed-HEAD Git tools with path allowlists and secret-file exclusion |
| `st_headless.py` | Read-only SillyTavern cards/lorebooks/personas and opt-in append-only chat storage |
| `mcp.py` / `mcp_http.py` / `mcp_config.py` / `mcp_server.py` | MCP clients (stdio and Streamable HTTP), server implementation and configuration |
| `mcp_secrets.py` | OS keyring-backed Bearer credential references for HTTPS MCP servers |
| `plugins.py` | Entry-point discovery and explicit plugin loading (`primus_gateway.plugins`) |
| `modules.py` | Common module contract (`Module`, `ModuleManager`), configuration validation, declared permissions, dependencies and isolated lifecycle |
| `builtin_modules.py` | Built-in modules (`git`, `sillytavern`, `sillytavern_live`, `mcp`, `agent_harness`, `github`) and legacy plugin wrapper |
| `agent_harness/` | Local agent harness module (`agent.*`): workspace-scoped file tools, bounded command jobs, in-memory job manager |
| `github/` | GitHub REST module (`github.*`): issue/PR/Actions tools, bounded stdlib HTTP client, OS-keyring credential references |
| `git_repositories.py` | Multi-repository read-only Git module with aliases and pagination |
| `st_live.py` / `st_simulator.py` | Experimental live SillyTavern module (CDP backend and deterministic simulator) |
| `policy.py` / `tool_inventory.py` | Per-tool allow/ask/deny policy, local approval dialog and discovery inventory |
| `worktrees.py` | `--worktree`: moves configured checkout roots into an existing Git worktree |
| `storage.py` / `paths.py` / `process_lock.py` | Private directories/files, default data-home resolution and single-instance locks |
| `profiles.py` / `desktop.py` | Local desktop profiles and the optional Tk panel |
| `diagnostics.py` / `tokens.py` | Installation diagnostics and private REST token-file helper |

## Request lifecycle

1. A transport receives a request and an idempotency/request ID.
2. `Gateway` validates the envelope and looks up the `(channel, request_id)`
   pair in the SQLite journal.
3. If a stored response exists with the same canonical digest, it is replayed;
   a different digest for the same ID returns `request_id_conflict`.
4. New requests are claimed in the journal before execution. The scope
   fingerprint (`channel`) includes adapter configuration such as repo paths,
   plugin names, MCP definitions, library path and explicit tool policy, so
   permission changes use a new namespace.
5. The registry checks tool exposure, scope, policy/approval and bounded JSON
   Schema validation, then executes the handler.
6. The response is stored atomically. If the process dies between reserving an
   ID and storing the result, retries report `outcome_unknown` unless the tool
   declares `replay_safe=True` and keeps its own durable receipt.

## Trust model

The local operator is trusted. Models, tool arguments, repository text and
mailbox content are data. Modules, remote MCP endpoints, local plugins and MCP
stdio servers are trusted local code explicitly configured by the operator;
they are not sandboxed. Module permissions are activation gates and reporting
inventory, not isolation. In particular the `agent_harness` module's configured
commands run with the gateway user's OS permissions, and the `github` module's
configured token grants its real GitHub permissions to its operations. See
[../SECURITY.md](../SECURITY.md) for the complete policy.

## Storage layout

Private data defaults to `~/.primus-gateway` (override with
`PRIMUS_GATEWAY_HOME`; legacy fallback to `~/.universal-gateway` when the new
path does not exist):

- `rpc.sqlite3` — default CLI/Google journal;
- `token.json` / `token-sheets.json` — private Google OAuth caches;
- `locks/` — local process locks;
- `desktop/` — desktop profiles and per-profile runtime folders.

REST tokens and Google credential files are operator-supplied and must live
outside exposed repositories. On POSIX, private files and directories are
created with `0600`/`0700` permissions and token/key permissions are checked.

## Design constraints

- Standard library only at runtime; optional features use extras (`docs`,
  `auth`, `all`).
- No campaign-specific state or imports in this repository.
- Transports share the same journaled `Gateway` core; transport-specific
  behaviour stays in its adapter.
- Domain features are modules on the `primus_gateway.modules` contract; the
  core and transports know no domain feature. Module configuration, declared
  permissions and load lifecycle are reported through `--list-modules` and
  `system.capabilities`.
- Fail closed on malformed schemas, uncertain writes, incomplete mailboxes and
  unsupported MCP methods.
- Documentation is maintained alongside behavior; see
  [../CONTRIBUTING.md](../CONTRIBUTING.md).
