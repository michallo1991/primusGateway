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
- `process.exec` when any workspace has `commands`, `shell`, workspace
  `checks` or `tasks.checks` configured.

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

Give Gemini the mailbox URL plus the
[primus-dev skill](skills/primus-dev/SKILL.md), which links all attachments:

- [MAILBOX_DOCS.md](skills/primus-dev/MAILBOX_DOCS.md) for the Docs
  request/response format, or
  [MAILBOX_SHEETS.md](skills/primus-dev/MAILBOX_SHEETS.md) for Sheets;
- [AGENT.md](skills/primus-dev/AGENT.md) for the agent workflow, safety rules
  and tool usage;
- [GIT.md](skills/primus-dev/GIT.md) and
  [GITHUB.md](skills/primus-dev/GITHUB.md) for `git.*` and `github.*` tools.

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
      "checks": {
        "tests": {"argv": ["python", "-m", "pytest", "-q"], "timeout": 300},
        "git_status_main": {"argv": ["git", "status", "--short", "--branch"]}
      },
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
| `checks` | Up to 8 named command presets for `agent.check`: `argv` (required, model never supplies a command), `timeout` 1–1800 s (default: workspace `timeout`), optional `env` (max 32 names). Names appear in `agent.info`; running one uses `process.exec`. Useful for short diagnostics such as `audit_metrics` or `git_status_main`. |
| `max_output` | Per-job captured output cap in bytes, 1024–1,000,000, default `65536`. Extra output is drained and discarded, flagged with `output_truncated`. |
| `max_jobs` | Top-level only: retained job entries for this process, 1–500, default `100`. Active jobs are never pruned; finished jobs are pruned oldest-first. If the limit is full of active jobs, new execs return `job_limit_reached`. |

Unknown fields, wrong types, control characters, empty/`..`/absolute patterns
and missing roots fail configuration with `invalid_config`; module reports
never include configuration contents. Patterns use forward slashes and are
matched against workspace-relative POSIX paths. On Windows matching is
case-insensitive. `agent.list` and `agent.search` additionally skip build/tool
caches by default (`__pycache__`, `*.pyc`/`*.pyo`, `.pytest_cache`, `.mypy_cache`,
`.ruff_cache`, `.tox`, `.nox`, `.venv`, `venv`, `node_modules`, `dist`, `build`,
`.next`, `.nuxt`, `.cache`) even with a broad `read: ["*"]`; an explicit
`agent.read` of a named file is unaffected.

### Isolated tasks (`tasks`)

With `tasks`, the model changes code only on its own branch in a separate Git
worktree, and one request carries a whole change plus its verification. This is
the recommended setup for coding through a slow mailbox:

```json
{
  "workspaces": {
    "project": {
      "root": "C:\\Projects\\Example",
      "read": ["*"],
      "write": ["src/*", "tests/*", "docs/*"],
      "tasks": {
        "worktrees": "C:\\Private\\agent-worktrees",
        "base": "main",
        "checks": {
          "tests": {"argv": ["C:\\Projects\\Example\\.venv\\Scripts\\python.exe", "-m", "pytest", "-q"],
                    "timeout": 600, "env": {"PYTHONPATH": "src"}}
        }
      }
    }
  }
}
```

| Field | Meaning |
| --- | --- |
| `worktrees` | Required absolute directory outside `root` (and not containing it or the home directory). Created on first use; task files live in `<worktrees>/<alias>/<task>`. |
| `base` | Revision a new task starts from; default `HEAD` of the checkout at that moment. Uncommitted changes in the checkout are not included. |
| `checks` | Up to 8 named commands, run in order in the worktree after each `agent.apply`. `argv` is required, `timeout` is 1-1800 s (default: workspace `timeout`), `env` adds variables. The model selects names only; it cannot change a command. |

`root` must be the root of a Git checkout and `write` must be non-empty. The
model never writes to that checkout: `write` then applies to tasks only, and
`agent.write`/`agent.edit` return `task_required`. (`commands`/`shell`, if you
configure them, still run in the checkout; leave them out for a task-only
workspace.) `checks` need `process.exec`.

- Branches are named `primus-agent/<task>`. Each successful `agent.apply` with
  changes is one commit by "Primus Agent"; at most 20 tasks per workspace.
- The gateway never fetches, pushes, merges or deletes a task, and never reuses
  a branch it did not create. Repository hooks and system/global Git
  configuration are not used, so for example Git LFS files stay pointers.
- **Checks run code the model has just written**, with your OS permissions. The
  worktree isolates changes, not processes.
- A worktree holds tracked files only: no `.venv`, `node_modules` or `.env`. Use
  an absolute interpreter path. If the project is installed in editable mode,
  that environment may import the original checkout instead of the worktree;
  point `PYTHONPATH` at the worktree's source directory as above.
- Check results live in memory and are lost on restart; commits are not.

Review and finish a task locally:

```powershell
git diff main...primus-agent/fix-login
git merge --squash primus-agent/fix-login
git worktree remove C:\Private\agent-worktrees\project\fix-login
git branch -D primus-agent/fix-login
```

### A different worktree per gateway (`--worktree`)

Several gateways can share one configuration and each work in its own Git
worktree. Create the worktrees yourself, give every gateway its own mailbox and
select one by branch name or folder:

```powershell
git -C C:\Projects\Example worktree add C:\Projects\Example-feature feature/login

python -m primus_gateway `
  --module-config agent_harness=@C:\Private\agent-harness.json `
  --worktree feature/login `
  --sheets SECOND_SPREADSHEET_ID --oauth-client C:\Private\oauth-client.json
```

A single `--worktree BRANCH_OR_FOLDER` moves `--repo`, every `git` repository
and every workspace that is a Git checkout (a workspace below the root keeps its
subfolder); folders outside Git stay as configured. When several repositories
are configured, name the alias instead: `--worktree project=feature/login`
(repeatable; `--repo` has the alias `default`).

- The gateway never creates the worktree and refuses to start when the
  selection does not match exactly one.
- With `--worktree`, new tasks start from the selected worktree's `HEAD`;
  `tasks.base` is ignored for the moved workspace.
- Task names and `primus-agent/*` branches belong to the repository, so gateways
  sharing one `tasks.worktrees` directory see the same tasks. Do not apply
  changes to one task from two gateways at once.
- `commands` and `checks` with absolute paths keep pointing where you wrote them,
  for example at the main checkout's `.venv`.
- A different worktree is a different journal channel, so use a fresh mailbox
  when you move a gateway.

### One-command new session

`python -m primus_gateway.new_session --repo PATH --oauth-client FILE` (or
`primus-gateway-new-session`) fetches `origin`, creates a fresh worktree from
`origin/main`, creates a new Sheets mailbox, generates a practical
`agent-harness.json` workspace (unless `--agent-harness`/`--no-agent` is
given), writes `session.json` and starts the gateway with the optimized flags.
Use `--dry-run` to inspect the command, `--resume DIR` to restart a saved
session and see [docs/SESSION.md](docs/SESSION.md) for every option.

### Startup `repo-map.md` (session folder overview)

At startup the gateway writes one small Markdown overview to
`repo-map.md` next to `--database` by default (the desktop profile runtime
folder), or to `--repo-map PATH` (if `PATH` is an existing directory, the file
is `PATH/repo-map.md`). `--no-repo-map` disables it. The map contains:

- a bounded, name-sorted file tree with file sizes for every configured
  checkout/workspace (at most 5,000 files / 300,000 characters), skipping
  `__pycache__`, `node_modules`, `dist`, `build`, `.venv`, other tool caches and
  blocked secret names;
- the current branch, HEAD, locally known `origin/main`, `ahead`/`behind`
  counts, a `STALE` marker when behind, and whether tracked files are dirty;
- open pull requests (up to 20 per configured GitHub repository, compact
  fields) or an availability note when GitHub is not configured/authorized.

A chat that can read the session folder directly (for example a synced Drive
folder pointed to by `--repo-map`) gets the whole overview in one light read.
The map is informational and never fetches: run `git fetch origin` in your
session starter before creating/selecting the worktree so both the map and
`agent.info.git` compare against a fresh `origin/main`.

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
| `agent.info` | read-only | List workspace aliases, descriptions, `read`/`write`/`exec`/`shell` capability flags, allowed `argv[0]` command tokens (plain names or configured absolute executable paths; pass them verbatim), timeout and output cap, configured `checks` names and local Git status (`branch`, `head`, `origin_main`, `ahead`, `behind`, `stale`, `dirty`), plus `max_jobs` and `job_storage: "memory_only"`. Never returns workspace roots or read/write/exclude patterns. |
| `agent.list` | read-only | List entries under a workspace path. Args: `workspace`, optional `task` (read that task's worktree; also in `agent.read` and `agent.search`), `path` (`""` root), `recursive` (default false), `offset` (0–100000), `limit` (1–200, default 200), `glob` (fnmatch pattern; without `/` it also matches the basename) and `names_only` (return path strings instead of objects). Returns `entries` (`path`, `type: file/dir`, `size` for files), `next`, `truncated`. Skips blocked/excluded entries, build/tool caches, symlinks and unreadable paths; caps scanning at 10,000 entries. |
| `agent.read` | read-only | Read UTF-8 text in pages. Args: `workspace`, `path`, optional `offset` (chars, 0–2,000,000), `limit` (1–16000, default 8000) or `start_line`/`end_line` (1-based, inclusive; cannot be combined with a non-zero `offset`). Returns `size`, full-file `sha256`, `text`, `offset`, `next` char offset and `truncated`; line mode also returns `start_line`, `end_line` and `total_lines`. Rejects files over 2,000,000 bytes, NUL/binary/non-UTF-8 files (`not_text`). |
| `agent.search` | read-only | Case-insensitive substring search, or `case_sensitive: true`. Args: `workspace`, `query` (1–200 chars after trim), optional `path` file/dir, `case_sensitive`, `offset` (0–10000), `limit` (1–50, default 25). Scans at most 500 files, 20 MB and 250 kB per file; returns `{path,line,text}` matches (line 1-based, excerpt ≤200 chars), `next`, `truncated`, `scanned_files`, `skipped_files`. |
| `agent.write` | writes-local | Create/overwrite a UTF-8 text file. Args: `workspace`, `path`, `content` (≤200,000 schema chars; a whole request is limited to 48,000 bytes), optional `overwrite` (default false), `expected_sha256`. New file creates parents and needs no flag. Existing file requires `overwrite: true` or matching `expected_sha256`; missing `expected_sha256` on a new path is `file_not_found`. Returns `bytes`, `sha256`, `created`. Atomic replace in the target directory. |
| `agent.edit` | writes-local | Exact text replacement. Args: `workspace`, `path`, `old_text` (non-empty), `new_text`, optional `replace_all` (default false), `expected_sha256`. Requires exactly one match unless `replace_all`; otherwise `edit_no_match` / `edit_not_unique`. Files up to 1,000,000 bytes; returns `replacements`, `bytes`, `sha256`, `changed`. |
| `agent.exec` | writes-local / process | Start a command job. Args: `workspace`, exactly one of `argv` (array) or `command` (string), optional `cwd`, `timeout` (≤ workspace timeout), `wait` (0–20 s, default 5). Waits up to `wait`, returns `job_id`, `status` (`running`/`exited`/`timeout`/`cancelled`), `exit_code`, first output page (up to 32,000 characters: `output`, `offset`, `next`, `output_truncated`, `output_bytes`) and effective `timeout`. |
| `agent.check` | writes-local / process | Only when a workspace configures `checks`. Run configured named presets in order in the workspace root. Args: `workspace`, optional `checks` (names; default all), `wait` (0–20 s, default 10). The model cannot supply a command. Returns `state` (`passed`/`failed`/`running`) and per-check `name`, `status`, `exit_code`, `job_id`, `output` (tail up to 8,000 chars) and `output_truncated`; poll running jobs with `agent.job_status`. |
| `agent.job_status` | read-only | Read a job's status and output page. Args: `job_id` (`j` + 32 lowercase hex), optional `offset` (char offset, 0–10,000,000), `limit` (1–64000, default 16000). Returns job metadata plus `output`, `offset`, `next`. For a running job `next` is always an integer to poll from (even at current output end); for a finished job `next` is `null` when all stored output was returned. |
| `agent.jobs` | read-only | List retained in-memory jobs for this process, newest first. Args: optional `workspace` filter, `limit` (1–50, default 20). Returns metadata (no output) and `total` matching jobs. |
| `agent.apply` | writes-local / process | Only with `tasks`. Apply one multi-file change to a task, commit it and start checks. Args: `workspace`, `task` (`[a-z][a-z0-9-]*`, max 40), `changes` (0-40), optional `checks` (names; default all, `[]` none), `message`, `wait` (0-20 s, default 10). A change has `path` and exactly one of `edits` (`old_text`/`new_text`/`replace_all`, applied in order), `content` (existing files also need `overwrite` or `expected_sha256`) or `delete: true`; optional `expected_sha256`. All or nothing: `applied: false` lists every entry in `problems`, with the closest current text in `nearest`. Otherwise returns `files`, `diff` of this change (first 4000 chars), `checks` and `uncommitted`. |
| `agent.task_status` | read-only | Only with `tasks`. Args: `workspace`, `task`, `offset`, `limit` (max 16000), `wait` (0-20 s, default 0). Returns the whole diff against the base in pages, changed files, and `checks`: `state` (`not_run`/`running`/`passed`/`failed`/`cancelled`), `stale` and per-check `status`, `exit_code` and end of `output`. |
| `agent.tasks` | read-only | Only with `tasks`. List tasks of a `workspace` with branch and head. |
| `agent.job_cancel` | writes-local | Terminate a running job's process tree. Args: `job_id`. Returns the resulting metadata; an already finished job is returned unchanged. |

### Error codes

Stable tool-level codes include: `workspace_not_found`, `path_denied`,
`path_not_found`, `not_a_file`, `not_a_directory`, `not_text`,
`file_too_large`, `file_exists`, `file_not_found`, `file_changed`,
`edit_no_match`, `edit_not_unique`, `command_not_allowed`,
`shell_not_allowed`, `command_not_found`, `job_start_failed`,
`job_not_found`, `job_limit_reached`, `harness_closed`, `write_failed`,
`read_failed`, `task_required`, `tasks_not_enabled`, `task_not_found`,
`task_conflict` (the branch, worktree or directory is not the gateway's),
`task_worktree_missing` (the next `agent.apply` recreates it),
`task_limit_reached`, `task_base_unavailable`, `check_not_found`,
`git_unavailable`, `git_failed`, and the gateway's `invalid_arguments`, `tool_unavailable`,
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
[skills/primus-dev/AGENT.md](skills/primus-dev/AGENT.md) in the Gemini
instructions. Long-running commands return a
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
