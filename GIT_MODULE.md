# Git module

Primus Gateway includes an optional, **read-only** Git module. It exposes
explicitly configured local/private repositories through the existing
journaled RPC core, so REST, MCP, Google Docs, Google Sheets and stdin clients
receive the same JSON responses and error codes. No second RPC system, session
store or transport-specific Git logic is introduced.

The original single-repository adapter (`git_plugin.py`, `--repo/--allow`) is
kept unchanged and remains the legacy mode. Multi-repository aliases are
implemented in `git_repositories.py` by extending `GitPlugin` and reusing its
safe Git invocation, path allowlist and committed-blob enumeration.

## Installation

Requirements: Python 3.10+ and a trusted `git` executable on `PATH`.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

The Git module is built in but remains disabled until the local operator
configures at least one repository. No repository is discovered
automatically.

## Configuration

### Multiple repositories (recommended)

Configuration is a JSON object passed to the built-in module via
`--module-config git=JSON` or `--module-config git=@PATH_TO_JSON_FILE`:

```json
{
  "repositories": {
    "alpha": {
      "path": "C:\\Projects\\Alpha",
      "allow": ["README.md", "src/**", "docs/**"],
      "description": "Main project"
    },
    "notes": {
      "path": "C:\\Projects\\PrivateNotes",
      "allow": ["*.md"]
    }
  }
}
```

Rules:

- `aliases` match `[a-z][a-z0-9_-]{0,31}`; at most 32 repositories.
- `path` must be an existing directory that is the **top-level** of a Git
  repository (resolved real path). It is never accepted from a request/model.
- `allow` is 1..100 Python `fnmatch` patterns relative to the repository root.
  `*` can cross directory separators. Start with specific paths, not `*`.
- `description` is an optional public label shown by `git.repos`; the local
  path and allowlist are configuration data and are not exposed by any
  operation.
- The config file/JSON must be readable only by the local operator as usual;
  keep it outside exposed repositories. It contains paths, not credentials.

Enable/disable and inspect the module:

```powershell
python -m primus_gateway --list-modules --module-config git=@C:\Private\git.json
python -m primus_gateway --list-tools-json --module-config git=@C:\Private\git.json
python -m primus_gateway --module-config git=@C:\Private\git.json --disable-module git
```

`--module-config git=...` is an explicit operator activation and implicitly
grants the permissions declared by the built-in Git module
(`repository.read`, `process.exec`). Programmatic `ModuleManager` use requires
passing those grants explicitly. Permissions are an activation gate and
reporting inventory, not a sandbox: the module is trusted local code.

### Legacy single repository

The existing flags continue to work unchanged and keep the historical journal
fingerprint and tool names:

```powershell
python -m primus_gateway --repo C:\Projects\Example --allow README.md
```

Do not combine `--repo/--allow` with `--module-config git=...`; choose one.
Legacy mode exposes alias `default` for the new alias-based operations.

## Operations (multi-repository mode)

All operations are `enabled=True, read_only=True`; none pushes, commits,
fetches, checks out or writes repository files. Responses include the alias
(`repo`) so results are unambiguous across repositories. Unknown/invalid
arguments return small machine-readable error codes.

| Operation | Arguments | Defaults / limits | Result |
| --- | --- | --- | --- |
| `git.repos` | `offset?`, `limit?` | limit max 32 | `repositories`: `[{alias, description, read_only}]`, `total`, `next` |
| `git.head` | `repo` | — | `{repo, sha}` |
| `git.status` | `repo`, `offset?`, `limit?` | limit default 25 max 50 | `branch`, `detached`, `head`, `clean`, `counts`, `entries` (allowed paths only), `total`, `next`, `truncated` |
| `git.read` | `repo`, `path`, `offset?`, `limit?` | offset max 2,000,000 chars; limit default 3000 max 4000 chars; file max 2,000,000 bytes | `sha`, `path`, `size`, `offset`, `text`, `next`, `truncated` |
| `git.files` | `repo`, `revision?` (HEAD), `path?`, `recursive?` (false), `offset?`, `limit?` | limit default 25 max 50; scan cap 20,000 entries | `revision`, `sha`, `path`, `recursive`, `entries` (`{path,type,size?}`), `total`, `next`, `truncated` |
| `git.show` | `repo`, `revision`, `path`, `offset?`, `limit?` | same read limits | `revision`, `sha`, `path`, `size`, `offset`, `text`, `next`, `truncated` |
| `git.search` | `repo`, `query`, `revision?` (HEAD), `path?`, `offset?`, `limit?` | offset max 10,000; limit default 8 max 20; 500 files / 20 MB / 250 kB per file | `query`, `matches` (`{path,line,text}`), `next`, `truncated`, `skipped_files`, `scanned_files` |
| `git.log` | `repo`, `revision?` (HEAD), `offset?`, `limit?` | limit default 10 max 20 | `commits` (`{sha,author,date,subject}`), `next` |
| `git.diff` | `repo`, `base`, `revision?` (HEAD), `path?`, `offset?`, `limit?` | offset max 1,000,000 chars; limit default 3000 max 4000 chars; max 50 paths / 2 MB source data | `base`, `sha`, `files`, `offset`, `diff`, `next`, `truncated` |
| `git.branches` | `repo`, `offset?`, `limit?` | limit default 25 max 50 | `branches` (`{name,sha,type}`), `total`, `next` |
| `git.tags` | `repo`, `offset?`, `limit?` | limit default 25 max 50 | `tags` (`{name,sha,type}`), `total`, `next` |

Pagination convention: `next` is the offset for the next page or `null`.
`truncated` marks capped scans or more diff/read text available. Responses are
kept below the gateway response budget; clients can also use the core
`gateway.response_page`/`response.page` mechanism for any oversized result.

### Legacy operations (still available in legacy mode)

`git.head`, `git.tree`, `git.read`, `git.search`, `git.log`, `git.diff` keep
their original names, schemas, results and limits; the legacy adapter still
exposes only committed HEAD through those tools. Legacy mode additionally
provides the alias-based operations above except `git.read/search/log/diff`
(content is covered by the legacy tools and `git.show`), with alias
`default`.

## Security model

- **Read-only by default and in practice**: there is no push, commit, file
  modification, checkout, remote, fetch or shell operation.
- **Explicit repositories only**: a request selects a repository by alias.
  Filesystem paths in `repo` are rejected; unknown aliases return
  `repository_not_found`. The model cannot point the gateway at arbitrary
  system paths.
- **Per-repository and per-file allowlists**: every path goes through the
  repository's `allow` patterns plus the existing safety checks. Dot-prefixed
  components (including `.git`) and `..`, backslashes, control characters and
  sensitive filenames (`id_rsa`, `id_ed25519`, `credentials.json`,
  `service-account.json`, `client_secret.json`, `*.pem`, `*.key`, `*.p12`,
  `*.pfx`) are rejected even if a pattern matches.
- **Symlinks and submodules**: committed-tree enumeration only accepts regular
  blobs (`100644`/`100755`); symlinks (`120000`) and gitlinks (`160000`) are
  never listed, read, shown or searched. Working-tree content is never read,
  so symlinks are never followed. `git.status` reports only allowed path
  names/status codes, never targets or file contents.
- **Committed content reads**: `git.read`, `git.files`, `git.show`,
  `git.search`, `git.log`, `git.diff` operate on Git objects/revisions, not
  working-tree files. `git.status` reports local working-tree state for
  allowed paths.
- **No credential/config leakage**: Git runs with `GIT_CONFIG_NOSYSTEM=1`,
  `GIT_CONFIG_GLOBAL=os.devnull`, `GIT_TERMINAL_PROMPT=0`,
  `GIT_OPTIONAL_LOCKS=0`, `GIT_NO_REPLACE_OBJECTS=1` and inherited `GIT_*`
  variables removed (reusing `GitPlugin.git`). `git.repos` never exposes local
  paths, allowlists or Git configuration; `.git` files are unreachable.
- **Bounded input**: revisions match a strict safe grammar and are resolved
  with `rev-parse --verify`; path arguments must be safe relative paths.
- **No model-supplied shell commands**: Git is invoked as a fixed argument
  list via `subprocess` without a shell; no user command strings are executed.
- **Trusted local configuration**: the operator selects repositories and
  permits the module; this is not a Python sandbox for trusted plugin code.

## Transport examples

The same operation is available everywhere the gateway is exposed.

### stdin

```powershell
'REQUEST-g1: {"op":"tools.call","args":{"tool":"git.repos","arguments":{}}}' |
  .\.venv\Scripts\python.exe -m primus_gateway --database C:\Private\git.sqlite3 `
    --module-config git=@C:\Private\git.json
```

### REST

```powershell
python -m primus_gateway --rest --tokens C:\Private\tokens.json `
  --database C:\Private\rest.sqlite3 --module-config git=@C:\Private\git.json
```

```http
GET /api/v1/tools?limit=50
Authorization: Bearer READ_TOKEN

POST /api/v1/call
Authorization: Bearer READ_TOKEN
Idempotency-Key: status-1
Content-Type: application/json

{"tool":"git.status","arguments":{"repo":"alpha"}}
```

All Git tools are read-only, so a token with the `read` scope is sufficient;
batches up to 16 calls work through `/api/v1/batch`. Repeating the same
`Idempotency-Key`/body returns the journaled response.

### MCP (over the REST listener)

Tool names use underscores instead of dots, e.g. `git_status`, `git_read`,
`git_files`:

```json
{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{
  "name":"git_files",
  "arguments":{"repo":"alpha","path":"docs","limit":25}}}
```

`tools/list` advertises every enabled Git tool with its input schema and
`readOnlyHint: true`.

### Google Sheets / Google Docs

Add requests in the existing mailbox format, for example `git.repos` with
arguments `{}` or `git.read` with `{"repo":"alpha","path":"README.md"}`. The
worker returns the same `{"result": ...}` / `{"error": "code"}` envelope as
every other transport through `Gateway.handle`; the local journal remains the
idempotency source.

### Python (programmatic module manager)

```python
from primus_gateway.builtin_modules import GitModule
from primus_gateway.core import Registry
from primus_gateway.modules import ModuleManager

registry = Registry()
manager = ModuleManager(registry, permissions=("repository.read", "process.exec"))
manager.add(GitModule(), {"repositories": {
    "alpha": {"path": r"C:\Projects\Alpha", "allow": ["README.md", "src/**"]},
}})
manager.load()
assert manager.report()[0]["status"] == "enabled"
```

## Error codes

| Code | Meaning |
| --- | --- |
| `invalid_arguments` | Missing/wrong type/out-of-range argument |
| `repository_not_found` | Alias is not configured |
| `path_denied` | Path is outside the allowlist or unsafe |
| `path_unavailable` | Allowed path does not exist as a regular blob at that revision |
| `file_too_large` | File exceeds the 2,000,000-byte read cap |
| `not_text` | File is not UTF-8 text (binary/NUL) |
| `invalid_revision` | Revision syntax is unsafe or unsupported |
| `revision_unavailable` | Revision/branch/tag/commit cannot be resolved |
| `head_unavailable` | Repository has no resolvable HEAD yet |
| `base_not_ancestor` | `git.diff` base is not an ancestor of the revision |
| `too_many_paths` | More than 50 changed allowed paths in one diff |
| `diff_too_large` | Diff source data exceeds 2 MB |
| `git_failed` | Git executable failed or is unavailable |
| `tool_failed` | Unexpected handler failure (isolated by the core) |

## Known limitations

- No writes: push, commit, checkout, fetch/pull, submodule updates and file
  modification are intentionally out of scope.
- Content reads are committed-object reads; uncommitted working-tree content
  is not exposed (only `git.status` reports local changes for allowed paths).
- Allowlist patterns use Python `fnmatch` semantics (`*` crosses `/`); start
  narrow.
- At most 32 repositories; very large trees/searches stop at documented scan
  caps with `truncated: true`.
- No Git history rewriting, blame, patch application or remote credential
  handling.
