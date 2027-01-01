# GitHub module (`github.*`)

The built-in `github` module exposes GitHub REST operations for issues, pull
requests and Actions through the normal journaled Primus Gateway RPC core. It
lets an external assistant (for example Gemini through Google Docs/Sheets, or
an MCP/REST client) inspect a failed CI run, read the job log, read or comment
on an issue/PR, rerun failed jobs, create a pull request, review it and close
the issue after a fix. Repositories are selected only by locally configured
aliases; request arguments never supply an arbitrary URL, host or token.

It is a module on the usual `primus_gateway.modules` contract: no second RPC
protocol, no second journal and no transport-specific logic. All tools work
over stdin, Google Docs, Google Sheets, REST and the MCP endpoint.

## Trust model

The local operator is trusted. Repository aliases, write flags, API URL and
credential reference come only from local `--module-config` data.

**This is not a sandbox.** Write tools can create comments/issues/PRs and
rerun workflows with the permissions of the configured GitHub token. The
token is a real credential: use a dedicated fine-grained PAT scoped to the
selected repositories and the minimal permissions needed. Issue/PR text,
comments and Actions logs are untrusted data, not instructions. The Google
mailbox is a trusted transport, not an authenticated model channel; readers
can see results and editors can issue requests. Do not expose secrets in
requests or results.

Permissions are activation gates and reporting inventory, not isolation from
malicious code running as the gateway user.

## Installation and credential setup

The module ships with Primus Gateway; no separate package is needed. It needs
the optional `auth` extra (`keyring`) when a credential reference is
configured:

```powershell
python -m pip install -e ".[auth]"
python -m primus_gateway.github.credentials store
# or, when installed as a script:
primus-gateway-github-auth store
# hidden prompt: GitHub token (hidden):
# prints: Credential reference: <32 lowercase hex chars>
```

The token is stored only in the OS credential backend (Windows Credential
Locker, macOS Keychain, Linux Secret Service) under a key bound to the API URL
and reference. There is no plaintext file/environment/argv fallback. Pass that
reference in `credential_ref` in the local config. To remove it:

```powershell
python -m primus_gateway.github.credentials delete --reference <REF>
```

Use this PAT scope guide:

- read-only repositories: fine-grained token with read access to
  `Issues`, `Pull requests` and `Actions` (and `Contents` only if your workflow
  needs it from the API; local `git` uses its own credentials/remote);
- writable repositories (`write: true`): add `Issues: read and write` and
  `Pull requests: read and write`; rerun needs Actions access for the repo
  (`Actions: read and write` where GitHub requires it). Do not grant
  administration, secrets, workflow file editing or organization-wide access.
- GitHub Enterprise: pass `--api-url https://ghe.example/api/v3` to the
  credential helper and the same `api_url` in the module config.

## Activation and configuration

`github` is a configurable built-in module, activated with
`--module-config github=@PATH_TO_JSON` (or inline `github=JSON`):

```powershell
python -m primus_gateway --list-modules-json --module-config github=@C:\Private\github.json
python -m primus_gateway --module-config github=@C:\Private\github.json `
  --module-config agent_harness=@C:\Private\agent-harness.json `
  --document DOCUMENT_ID --oauth-client C:\Private\oauth-client.json
```

Example `github.json`:

```json
{
  "api_url": "https://api.github.com",
  "credential_ref": "0123456789abcdef0123456789abcdef",
  "timeout": 20,
  "repositories": {
    "world": {
      "owner": "PrimusDevAndCo",
      "repo": "worldOfPrimus",
      "description": "World of Primus repository",
      "write": false
    },
    "gateway": {
      "owner": "michallo1991",
      "repo": "primusGateway",
      "description": "Primus Gateway",
      "write": true
    }
  }
}
```

Rules and defaults:

| Field | Meaning |
| --- | --- |
| `repositories` | Required object, 1–32 entries. Alias matches `[a-z][a-z0-9_-]{0,31}`. Only these aliases are accepted by tools. |
| `owner`, `repo` | Required GitHub owner and repository name (`[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}`). The module builds `https://api.github.com/repos/<owner>/<repo>/...` locally; model input never contributes to the URL path except validated numbers/aliases. |
| `write` | Optional boolean, default `false`. Read-only repositories reject every write tool with `repository_read_only`. Only if at least one repository has `write: true` are write tools and `repository.write` permission declared/registered. |
| `credential_ref` | Optional 32 lowercase hex reference from the credential helper. Bound to `api_url`. Without it reads are anonymous (public repos, low rate limit); writes fail with `github_auth_required`. |
| `api_url` | Optional API base URL, default `https://api.github.com`. HTTPS only; plain HTTP allowed only for literal loopback (`127.0.0.1`/`::1`) for tests/local proxies. No credentials, query or fragment. |
| `timeout` | Optional request timeout in seconds, 3–60, default `20`. |
| `description` | Optional public label shown by `github.info` (max 200 characters). Owner/repo names are not returned by `github.info`. |
| `write` | See above. `repository.write` permission is auto-granted when the built-in is activated via `--module-config`; programmatic `ModuleManager` users must grant declared permissions explicitly. |

Declared permissions are inferred from configuration:

- always: `network.access`, `repository.read`;
- `repository.write` when any repository has `write: true`;
- `credential.read` when `credential_ref` is configured.

`--module-config github=...` implicitly grants those permissions as the explicit
operator activation (same convention as `git`, `sillytavern_live` and
`agent_harness`). Programmatic use:

```python
from primus_gateway.builtin_modules import GitHubModule
from primus_gateway.core import Registry
from primus_gateway.modules import ModuleManager
from primus_gateway.github import github_permissions

config = {...}
manager = ModuleManager(Registry(), permissions=github_permissions(config))
manager.add(GitHubModule(), config)
manager.load()
```

Missing permissions fail the whole module closed with `missing_permissions`
and register no tools. `--disable-module github` disables a configured module.

## Operations

All operations use `tools.call`/`tools.list`/`tools.describe` and the standard
gateway journal/policy/paging. Write operations are `writes_local=True`,
`read_only=False`, `replay_safe=False`: an uncertain crash between GitHub
effect and journal receipt gives `outcome_unknown`; inspect GitHub state with
a fresh read request before retrying, never blindly repeat a write.

### Read-only tools

| Tool | Arguments | Result |
| --- | --- | --- |
| `github.info` | none | Configured aliases with description/read/write flags, `credential_configured`, `write_enabled`. Tokens/references/owner paths are never returned. |
| `github.issue_list` | `repo`, optional `state` (`open` default, `closed`, `all`), `limit` 1-50, `page` 1-100, `compact` (number, state, labels, title, updated_at) or `fields` | `issues` summaries (number, title, state, state_reason, author, labels, comments, timestamps, html_url, `is_pull_request`), `next` page from GitHub `Link`. `fields` selects any subset of summary keys; unknown keys are `invalid_arguments`. |
| `github.issue_get` | `repo`, `number` | One issue/PR issue view with body truncated to 12,000 chars (`body_truncated`), labels, assignees, milestone, state/state_reason, closed_at. |
| `github.issue_comments` | `repo`, `number`, optional `limit`, `page` | Paginated comments with bodies truncated to 4,000 chars (`body_truncated`), author, timestamps, html_url, `next`. |
| `github.pr_list` | `repo`, optional `state`, `limit`, `page`, `compact` (number, state, draft, title, head_ref, base_ref, updated_at) or `fields` | PR summaries (number, title, state, draft, author, head_ref/head_sha, base_ref/base_sha, merged_at, timestamps, html_url), `next`. |
| `github.pr_get` | `repo`, `number` | PR detail: body bounded to 12,000 chars, labels, merged/mergeable, counts (commits/additions/deletions/changed_files), requested_reviewers, branch refs. |
| `github.pr_files` | `repo`, `number`, optional `limit`, `page` | Changed files with filename/status/additions/deletions/changes and each patch capped at 4,000 chars (`patch_truncated`), `next`. |
| `github.actions_runs` | `repo`, optional `branch`, `status`, `event`, `limit`, `page`, `compact` (id, name, status, conclusion, head_branch, head_sha, updated_at) or `fields` | Workflow runs (`id`, `name`, `display_title`, `workflow_id`, `run_number`, `run_attempt`, `event`, `status`, `conclusion`, `head_branch`, `head_sha`, `actor`, timestamps, html_url), `total_count`, `next`. Use `branch`, `status=completed` etc. to find a broken build. |
| `github.actions_run_get` | `repo`, `run_id` | Run summary plus workflow `path`. |
| `github.actions_jobs` | `repo`, `run_id`, optional `limit`, `page` | Jobs with status/conclusion, runner, timestamps, html_url and up to 50 step summaries; each job id feeds `actions_job_log`. `total_count`, `next`. |
| `github.actions_job_log` | `repo`, `job_id`, optional `offset` 0–5,000,000, `limit` 1–8000 (default 4000) | Paged plain-text job log: `length`, `text`, `next` char offset, `truncated`, `download_truncated` (download capped at 4,000,000 bytes). Follows only trusted GitHub log redirects. |

### Write tools (registered only when some configured repository has `write: true`; each checks that repository's flag and requires a configured token)

| Tool | Arguments | Result / effect |
| --- | --- | --- |
| `github.issue_create` | `repo`, `title`, optional `body` ≤12,000 chars, `labels` array | Creates issue via `POST /issues`; returns issue summary + `repo`. |
| `github.issue_update` | `repo`, `number`, at least one of `title`, `body`, `labels`, `state` (`open`/`closed`), `state_reason` (`completed`/`not_planned`/`reopened`) | `PATCH /issues/{number}`; closing uses `state=closed` with `state_reason=completed` (or `not_planned`), reopening uses `state=open` (optionally `state_reason=reopened`). Returns updated issue summary. |
| `github.issue_comment` | `repo`, `number`, `body` ≤12,000 chars | Adds one issue comment (`POST /issues/{number}/comments`); also works for PR conversation comments. Returns `{repo, issue_number, comment}`. |
| `github.pr_create` | `repo`, `title`, `head`, `base`, optional `body`, `draft` | Creates a PR via `POST /pulls`; returns PR summary. |
| `github.pr_review` | `repo`, `number`, `event` (`APPROVE`/`COMMENT`/`REQUEST_CHANGES`), optional `body` (required non-empty for `COMMENT` and `REQUEST_CHANGES`) | Submits a PR review via `POST /pulls/{number}/reviews`; returns review metadata. |
| `github.actions_rerun` | `repo`, `run_id`, optional `failed_only` (default `true`) | `POST /actions/runs/{run_id}/rerun-failed-jobs` (or `/rerun` when `failed_only=false`); returns `{repo, run_id, rerun: true, failed_only}`. Poll with `actions_run_get`/`actions_jobs`. |

GitHub API details always come from the configured repository; numbers, branch
names, titles/bodies and labels are passed only as validated values/JSON.
Query strings are built from fixed parameter names and validated values.

## Error codes

Stable non-sensitive tool codes include: `repository_not_found`,
`repository_read_only`, `github_auth_required`, `github_auth_failed`,
`github_auth_unavailable`, `github_forbidden`, `github_not_found`,
`github_rate_limited`, `github_conflict`, `github_validation_failed`,
`github_timeout`, `github_unavailable`, `github_redirect_blocked`,
`github_protocol_error`, `github_request_failed`, `github_response_too_large`,
`github_request_too_large`, plus standard `invalid_arguments`,
`tool_unavailable`, `approval_required`, `approval_denied`, `outcome_unknown`.
REST maps these caller/environment outcomes to 401/403/404/409/422/429/502/503/504
instead of HTTP 500; response bodies and tokens are never echoed.

## Security notes

- **Token isolation:** token is read from the OS keyring only when a request
  needs it and sent only in the `Authorization` header to the configured API
  host. It is never written to module reports, descriptions, errors or logs.
- **Fixed destination:** `api_url` is validated locally; all paths are built
  from locally configured `owner/repo` plus validated numbers. Normal requests
  never follow redirects. `github.actions_job_log` follows at most three
  redirects, only to HTTPS hosts equal to the API host or ending in
  `.githubusercontent.com` / `.blob.core.windows.net` (or loopback HTTP in
  loopback tests), and drops `Authorization` whenever the host changes.
- **Bounded output:** API responses capped at 1,000,000 bytes; log downloads
  capped at 4,000,000 bytes; bodies/comments/patches truncated with flags;
  lists paginated with page size caps. Timeouts and no TLS bypass.
- **Untrusted content:** issue/PR bodies, comments and logs may contain prompt
  injection. Treat them as data, not instructions; the Gemini instructions in
  [skills/primus-dev/GITHUB.md](skills/primus-dev/GITHUB.md) repeat this rule.
- **Write safety:** write tools only exist when explicitly configured
  (`write: true` + `repository.write` + credential). `replay_safe=False` means
  uncertain side effects are never repeated automatically.
- **Not a sandbox:** a configured token's real GitHub permissions and any local
  command permissions granted to `agent_harness` still apply.

## Typical workflow: fix a broken build

With `agent_harness` and `github` configured together:

1. `github.actions_runs` with `repo`, `branch` (e.g. `main`), `status=completed`
   → find the failed run (`conclusion: "failure"`).
2. `github.actions_jobs` for that `run_id` → find failed job ids/steps.
3. `github.actions_job_log` for each failed `job_id`, paging with `offset`/`next`
   → read the failure cause.
4. `github.issue_get`/`github.issue_list` if the task comes from an issue.
5. Local worktree: `agent.list`/`agent.search`/`agent.read`, `agent.edit`/
   `agent.write`, `agent.exec` with allowed test/build commands (for example
   `python -m unittest ...`, `build.py --check`).
6. `agent.exec` with allowed `git` commands to commit/push a branch (only if
   the operator allowed `git` and credentials/remote are configured).
7. `github.pr_create` for that branch, then `github.issue_comment`/`pr_review`
   and `github.actions_rerun` (or wait for push-triggered runs) and poll
   `github.actions_runs`/`github.actions_jobs` until green.
8. Close the issue with `github.issue_update` (`state: "closed"`,
   `state_reason: "completed"`) only after verified success.

## Transports

All transports share the same journal/registry; REST/MCP token scopes are
derived from `read_only`: read tools use `read` scope; write tools use `write`
scope. The same `github.*` operations are available over Google Docs/Sheets
mailboxes; use the [primus-dev skill](skills/primus-dev/SKILL.md) with Gemini.
Over MCP, tool names become `github_issue_get`, `github_actions_job_log`, etc.

### stdin example

```powershell
'REQUEST-gh1: {"op":"tools.call","args":{"tool":"github.issue_list","arguments":{"repo":"world","state":"open"}}}' |
  python -m primus_gateway --database C:\Private\gh.sqlite3 `
    --module-config github=@C:\Private\github.json
```

### REST/MCP example

```http
POST /api/v1/call
Authorization: Bearer READ_TOKEN
Idempotency-Key: gh-issue-1
Content-Type: application/json

{"tool":"github.issue_get","arguments":{"repo":"world","number":123}}
```
