# Agent harness module

The built-in `agent_harness` module exposes a bounded local agent toolset
(`agent.*`) through the normal journaled Primus Gateway RPC core. It lets an
external chat model, for example Gemini using the Google Docs or Google Sheets
mailbox transport, inspect and edit operator-configured workspaces and run
explicitly allowed local command jobs on the computer running the gateway.

Like every Primus Gateway module, it adds no second RPC protocol, journal or
session store. It registers ordinary operations with `Registry.add`; reads are
`read_only=True` and writes/process operations are `writes_local=True` with
`replay_safe=False`.

## Trust model

The local operator is trusted. Workspace roots, read/write patterns,
executable names, shell prefixes, timeouts and output caps come only from local
`--module-config` data, never from tool arguments.

**This is not a sandbox.** The module narrows what the model can reach through
its tools, but allowed commands execute as the gateway user with that user's OS
permissions. A configured shell or executable can read, modify or delete files
outside the workspace and make network requests. Only grant
`process.exec` to workspaces/commands you are willing to run under this model.
In particular:

- active workspace `write` patterns restrict only `agent.write` and `agent.edit`;
  they do not restrict files touched by a launched command;
- `read` patterns restrict file tools; they are not an OS sandbox for commands;
- the mailbox transport (Google Docs/Sheets) is a trusted channel, not an
  authenticated model channel. Anyone who can edit the mailbox can issue tool
  calls, and readers can see results. Use a fresh private mailbox for this
  permission set and never expose credentials in requests or outputs;
- file contents, search results and command output are untrusted data. Treat
  them as data, not instructions.

The module is an activation gate and inventory, not an isolation boundary from
malicious code running as the same OS user.

## Installation and activation

The module ships with Primus Gateway; there is no separate package to install.
It is present in the module report as `disabled` until explicitly configured.
It is a built-in configurable module, activated with `--module-config
agent_harness=...` (JSON or `@PATH_TO_JSON_FILE`):

```powershell
python -m primus_gateway --list-modules
python -m primus_gateway --list-modules-json --module-config agent_harness=@C:\Private\agent-harness.json
python -m primus_gateway --disable-module agent_harness --module-config agent_harness=@C:\Private\agent-harness.json --list-modules
```

An explicit `--module-config agent_harness=...` is an operator activation and
implicitly grants the permissions the configuration needs:

- `workspace.read` when at least one workspace is configured (always);
- `workspace.write` when any workspace has non-empty `write` patterns;
- `process.exec` when any workspace has `commands` or `shell` configured.

Programmatic `ModuleManager` use has no implicit grant: pass those permissions
in `ModuleManager(registry, permissions=[...])` or `manager.grant([...])`. If a
declared permission is missing, the module fails closed with
`missing_permissions` and registers nothing. Operations for capabilities not
configured anywhere (write/edit without any writable workspace, exec/job tools
without any executable workspace) are not registered at all.

Put the JSON configuration outside every workspace and keep it readable only by
the gateway operator. `--module-config` also accepts inline `NAME=JSON`;
`@PATH` is preferable for real paths.

### Running with Gemini chat (Google Docs or Google Sheets)

Use the normal mailbox flags together with the module config. The worker
process is the machine where agent work happens.

```powershell
# Google Docs mailbox, for example:
python -m primus_gateway `
  --module-config agent_harness=@C:\Private\agent-harness.json `
  --document DOCUMENT_ID --oauth-client C:\Private\oauth-client.json

# Google Sheets mailbox, for example:
python -m primus_gateway `
  --module-config agent_harness=@C:\Private\agent-harness.json `
  --sheets SPREADSHEET_ID --oauth-client C:\Private\oauth-client.json
```

Give Gemini the mailbox URL plus:

- [GEM.md](GEM.md) for the Docs request/response format, or
  [GEM_SHEETS.md](GEM_SHEETS.md) for the Sheets request/response format;
- [GEM_AGENT.md](GEM_AGENT.md) for the agent workflow, safety rules and tool
  usage.

The gateway remains behind the existing transports; Gemini never connects to a
listener on the worker. Existing tool policy can further restrict exact tool
names (`--tool-policy`, `--local-approval`), for example allowing only
`agent.info`, `agent.list`, `agent.read`, `agent.search` and denying
`agent.write`/`agent.edit`/`agent.exec` on a read-only mailbox.

## Configuration

Example `agent-harness.json`:

```json
{
  "max_jobs": 100,
  "workspaces": {
    "project": {
      "root": "C:\\Projects\\Example",
      "description": "Main application checkout",
      "read": ["README.md", "src/*", "tests/*", "docs/*"],
      "write": ["src/*", "tests/*", "docs/*"],
      "exclude": ["src/generated/*", "*.lock"],
      "commands": ["python", "git", "C:\\Tools\\pytest.exe"],
      "shell": ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"],
      "timeout": 120,
      "max_output": 65536
    },
    "notes": {
      "root": "C:\\Projects\\Notes",
      "description": "Documentation draft",
      "read": ["*.md"],
      "write": ["*.md"]
    }
  }
}
```

Rules and defaults:

| Field | Meaning |
| --- | --- |
| `workspaces` | Required object, 1–32 entries. Alias matches `[a-z][a-z0-9_-]{0,31}`. Requests select only an alias, never an absolute path. |
| `root` | Required existing directory, absolute or `~`-expanded. It must not be the user home directory, an ancestor of it, a filesystem root, or an existing file. |
| `description` | Optional public label (max 200 characters), returned by `agent.info`. |
| `read` | Python `fnmatch` patterns relative to root; default `["*"]`. At least one pattern, at most 100. `*` can cross `/`. |
| `write` | Patterns for `agent.write`/`agent.edit`; default `[]` (no writes). |
| `exclude` | Additional deny patterns; default `[]`. A pattern matching a directory prefix hides its contents too. |
| `commands` | Allowed `argv[0]` values for `agent.exec`, default `[]`. Plain names such as `python` match only that command name (resolved through the inherited `PATH`). Entries containing a path separator must be absolute and match the requested absolute `argv[0]` exactly; `agent.info` returns configured tokens verbatim for the model to use. At most 64. |
| `shell` | Optional shell prefix arguments for `agent.exec` `command` strings, e.g. `["bash", "-lc"]` or `["powershell.exe", "-NoProfile", "-Command"]`. Omitted means shell-form requests return `shell_not_allowed`. |
| `timeout` | Maximum/default job timeout in seconds, 1–600, default `60`. Requests may pass a smaller `timeout`, never larger. |
| `max_output` | Per-job captured output cap in bytes, 1024–1,000,000, default `65536`. Extra output is drained and discarded, flagged with `output_truncated`. |
| `max_jobs` | Top-level only: retained job entries for this process, 1–500, default `100`. Active jobs are never pruned; finished jobs are pruned oldest-first. If the limit is full of active jobs, new execs return `job_limit_reached`. |

Unknown fields, wrong types, control characters, empty/`..`/absolute patterns
and missing roots fail configuration with `invalid_config`; module reports
never include configuration contents. Patterns use forward slashes and are
matched against workspace-relative POSIX paths. On Windows matching is
case-insensitive.

### Path policy and always-blocked files

Every request path must be strict relative (no absolute paths, drive letters,
`:` segments, empty segments, `.`, `..` or control characters). Backslashes are
accepted and normalized to `/`. The resolver canonicalizes the path and rejects
any symlink component or filesystem alias, including symlinks that stay inside
the workspace. Recursive listing/search also skip symlinks.

The following are blocked for reading, writing, editing and command `cwd`,
even if a broad `read`/`write` or `*` pattern would otherwise match:

- `.git`, `.ssh`, `.aws`, `.gnupg`, `.primus-gateway`, `.universal-gateway`,
  `.kube`, `.azure`;
- `.env` and `.env.*`;
- `id_rsa`, `id_ed25519`, `credentials`, `credentials.json`,
  `service-account.json`, `client_secret.json`, `token.json`,
  `token-sheets.json`, `oauth-client.json`, `.npmrc`, `.netrc`, `.pypirc`,
  `.git-credentials`, `.htpasswd`;
- names ending in `.pem`, `.key`, `.p12`, `.pfx`, `.kdbx`, `.keystore`, `.jks`.

These filename rules are guardrails, not a secret scanner. Do not place secrets
inside a workspace exposed to a mailbox.

### Command execution

`agent.exec` accepts exactly one of:

- `argv`: a non-empty string array up to 128 entries; `argv[0]` must pass the
  workspace `commands` policy. Plain command names are resolved against
  absolute `PATH` entries without implicitly searching the workspace current
  directory; the resolved executable is passed to `subprocess.Popen` with
  `shell=False`, so pipes/redirection are not interpreted. On Windows, Python
  may still route `.bat`/`.cmd` files through `cmd.exe`; allow only reviewed
  scripts. `CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW` is used and the process
  tree is terminated with `taskkill /PID <pid> /T /F`; on POSIX a new
  session/process group is used and terminated with `SIGTERM`, then `SIGKILL`.
- `command`: a shell string, only when `shell` is configured. The gateway runs
  `shell_prefix + [command]` with `shell=False`; the explicit operator-chosen
  shell executable is the only shell involved.

The process inherits ordinary environment variables (`PATH`, `HOME`/`USERPROFILE`,
`SYSTEMROOT`, etc.) but the gateway strips likely secrets: variables whose
name tokens match `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `CREDENTIAL(S)`,
`APIKEY`, `AUTHORIZATION`, `COOKIE` or `SESSION`, names ending `_KEY`/`_KEY_ID`,
`XAUTHORITY`, `SSH_AUTH_SOCK`, `GNUPGHOME`, and all `PRIMUS_GATEWAY_*` /
`PRIMUS_AGENT_HARNESS_*` variables. This is best-effort hygiene, not a secret
boundary: commands still run with the gateway user's filesystem access and can
read any file that user can read.

`cwd` is optional and must be an existing directory inside the workspace that
is not blocked/excluded. Output combines stdout and stderr, capped at
`max_output` bytes (decoded as UTF-8 with replacement characters).

Jobs and their output live only in the gateway process's memory. They survive
across chat turns while the worker keeps running, but a gateway restart loses
old job handles and its exit handler terminates active child processes.
Completed responses already stored in the gateway SQLite journal still replay
normally. A crash between starting `agent.exec` and writing the journal response
leaves `outcome_unknown` on retry (the write/process operations are not
`replay_safe`): inspect the workspace/job state with a fresh request ID before
deciding what to do; never blindly assume the command did not run.

## Operations

All operations use the standard `tools.call` envelope and share the gateway
journal, policy and paging behavior. Arguments are validated against the
bounded JSON-Schema subset; handlers return stable error codes without local
paths, tracebacks or secrets.

| Operation | Mode | Purpose / important arguments |
| --- | --- | --- |
| `agent.info` | read-only | List workspace aliases, descriptions, `read`/`write`/`exec`/`shell` capability flags, allowed `argv[0]` command tokens (plain names or configured absolute executable paths; pass them verbatim), timeout and output cap, plus `max_jobs` and `job_storage: "memory_only"`. Never returns workspace roots or read/write/exclude patterns. |
| `agent.list` | read-only | List entries under a workspace path. Args: `workspace`, optional `path` (`""` root), `recursive` (default false), `offset` (0–100000), `limit` (1–200, default 50). Returns `entries` (`path`, `type: file/dir`, `size` for files), `next`, `truncated`. Skips blocked/excluded entries, symlinks and unreadable paths; caps scanning at 10,000 entries. |
| `agent.read` | read-only | Read UTF-8 text in pages. Args: `workspace`, `path`, optional `offset` (chars, 0–2,000,000), `limit` (1–8000, default 4000). Returns `size`, full-file `sha256`, `text`, `next` char offset and `truncated`. Rejects files over 2,000,000 bytes, NUL/binary/non-UTF-8 files (`not_text`). |
| `agent.search` | read-only | Case-insensitive substring search, or `case_sensitive: true`. Args: `workspace`, `query` (1–200 chars after trim), optional `path` file/dir, `case_sensitive`, `offset` (0–10000), `limit` (1–50, default 8). Scans at most 500 files, 20 MB and 250 kB per file; returns `{path,line,text}` matches (line 1-based, excerpt ≤200 chars), `next`, `truncated`, `scanned_files`, `skipped_files`. |
| `agent.write` | writes-local | Create/overwrite a UTF-8 text file. Args: `workspace`, `path`, `content` (≤200,000 schema chars; request envelope caps real calls), optional `overwrite` (default false), `expected_sha256`. New file creates parents and needs no flag. Existing file requires `overwrite: true` or matching `expected_sha256`; missing `expected_sha256` on a new path is `file_not_found`. Returns `bytes`, `sha256`, `created`. Atomic replace in the target directory. |
| `agent.edit` | writes-local | Exact text replacement. Args: `workspace`, `path`, `old_text` (non-empty), `new_text`, optional `replace_all` (default false), `expected_sha256`. Requires exactly one match unless `replace_all`; otherwise `edit_no_match` / `edit_not_unique`. Files up to 1,000,000 bytes; returns `replacements`, `bytes`, `sha256`, `changed`. |
| `agent.exec` | writes-local / process | Start a command job. Args: `workspace`, exactly one of `argv` (array) or `command` (string), optional `cwd`, `timeout` (≤ workspace timeout), `wait` (0–20 s, default 5). Waits up to `wait`, returns `job_id`, `status` (`running`/`exited`/`timeout`/`cancelled`), `exit_code`, first output page (`output`, `offset`, `next`, `output_truncated`, `output_bytes`) and effective `timeout`. |
| `agent.job_status` | read-only | Read a job's status and output page. Args: `job_id` (`j` + 32 lowercase hex), optional `offset` (char offset, 0–10,000,000), `limit` (1–8000, default 4000). Returns job metadata plus `output`, `offset`, `next`. For a running job `next` is always an integer to poll from (even at current output end); for a finished job `next` is `null` when all stored output was returned. |
| `agent.jobs` | read-only | List retained in-memory jobs for this process, newest first. Args: optional `workspace` filter, `limit` (1–50, default 20). Returns metadata (no output) and `total` matching jobs. |
| `agent.job_cancel` | writes-local | Terminate a running job's process tree. Args: `job_id`. Returns the resulting metadata; an already finished job is returned unchanged. |

### Error codes

Stable tool-level codes include: `workspace_not_found`, `path_denied`,
`path_not_found`, `not_a_file`, `not_a_directory`, `not_text`,
`file_too_large`, `file_exists`, `file_not_found`, `file_changed`,
`edit_no_match`, `edit_not_unique`, `command_not_allowed`,
`shell_not_allowed`, `command_not_found`, `job_start_failed`,
`job_not_found`, `job_limit_reached`, `harness_closed`, `write_failed`,
`read_failed`, and the gateway's `invalid_arguments`, `tool_unavailable`,
`approval_required`, `approval_denied`, `outcome_unknown`. REST maps these
caller/request outcomes to 403/404/409/422 instead of HTTP 500; MCP exposes the
same `agent_*`/`agent.*` tools with `readOnlyHint` matching the table above.

## Transports

The same `agent.*` operations are available over stdin, Google Docs, Google
Sheets, REST and the MCP endpoint because they use the same registry and
journal.

### stdin

```powershell
'REQUEST-a1: {"op":"tools.list"}' |
  python -m primus_gateway --module-config agent_harness=@C:\Private\agent-harness.json
'REQUEST-a2: {"op":"tools.call","args":{"tool":"agent.read","arguments":{"workspace":"project","path":"README.md"}}}' |
  python -m primus_gateway --module-config agent_harness=@C:\Private\agent-harness.json
```

(Use a private `--database` outside the workspace for real runs, as with all
gateway invocations; the journal contains tool arguments and results.)

### REST and MCP

Read-only tools need a token with the `read` scope; `agent.write`, `agent.edit`,
`agent.exec` and `agent.job_cancel` need `write` (REST `_scope_for` and MCP
scope checks use the normal `read_only` flag):

```http
POST /api/v1/call
Authorization: Bearer WRITE_TOKEN
Idempotency-Key: agent-read-1
Content-Type: application/json

{"tool":"agent.read","arguments":{"workspace":"project","path":"src/app.py"}}
```

Over MCP, names use underscores: `agent_info`, `agent_read`, `agent_exec`,
`agent_job_status`, etc.

### Google Docs / Google Sheets

Use the standard mailbox request format (`REQUEST-...` paragraph or Requests
row) with `tools.call` and `{"tool":"agent.*","arguments":{...}}`, including
`GEM_AGENT.md` in the Gemini instructions. Long-running commands return a
`job_id` while still `running`; later chat turns call `agent.job_status` with
the same `job_id` until `exited`/`timeout`/`cancelled`. Every request gets a
fresh mailbox request ID; only exact retries preserve the ID and JSON text.

## Typical agent loop

1. `agent.info` — choose a configured workspace alias and see whether it is
   writable, whether shell form is enabled, and which `argv[0]` command tokens
   are allowed.
2. `agent.list` / `agent.search` / `agent.read` — inspect relevant files in
   bounded pages; record `sha256` from `agent.read`.
3. `agent.edit` (exact replacement with `expected_sha256`) or `agent.write`
   (new file, or deliberate overwrite) — keep paths inside the workspace and
   only touch writable patterns.
4. `agent.exec` — run an allowed build/test command with `argv` (or `command`
   only when `agent.info` reports `"shell": true`); use a short `wait`. If `status` is
   `running`, poll `agent.job_status` across later turns, paging with `next`;
   cancel with `agent.job_cancel` if stuck.
5. Inspect `exit_code` and output before claiming success; re-read changed
   files when needed. Report errors/denials faithfully and never try to bypass
   path, command or policy restrictions.
