# Changelog

All notable changes to Primus Gateway are documented here. The project follows
semantic versioning intent while remaining an alpha.

## Unreleased

### Added
- Modular gateway architecture: `primus_gateway.modules` (`Module`,
  `ModuleManager`), `--module`/`--module-config`/`--grant-permission`/
  `--disable-module`, `--list-modules[-json]`, built-in `git` (single and
  multi-repository aliases), `sillytavern_live` and `mcp` modules, isolated
  configuration/permission/lifecycle handling, and legacy plugin wrapping.
- Built-in `agent_harness` module (`agent.*`): workspace-scoped file listing,
  reading, searching, writing and exact editing plus bounded in-memory command
  jobs (`agent.exec`, `agent.jobs`, `agent.job_status`, `agent.job_cancel`),
  with explicit permissions, path/command allowlists, secret filename blocks
  and bounded output. Includes `AGENT_HARNESS.md` and the `skills/primus-dev/`
  workflow instructions for Gemini mailbox chats.
- `--worktree [ALIAS=]BRANCH_OR_FOLDER`: each gateway can serve its own
  existing Git worktree from a shared configuration (`--repo`, `git` and
  `agent_harness`). The desktop panel stores a worktree per profile.
- `--archive-sheets`: opt-in rotation of old answered Sheets mailbox rows into
  the local journal database, keeping the 10 newest pairs in the sheet.
- `--sheets-warn-rows`: warning before the Sheets row limit, with row counts,
  size and the oldest unresolved request.
- Agent harness tasks: `agent.apply`, `agent.task_status` and `agent.tasks`.
  One request applies an all-or-nothing multi-file change to an isolated Git
  worktree and branch and runs operator-configured checks; `agent.read`,
  `agent.list` and `agent.search` accept `task`.
- REST status mapping for agent harness caller errors and module error codes.
- Built-in `github` module (`github.*`): issues (list/get/comments/create/
  update/comment/close), pull requests (list/get/files/create/review) and
  GitHub Actions (runs/run/jobs/job logs, failed-job or full rerun). Read-only
  by default; write tools require per-repository `write: true` and a configured
  OS-keyring credential reference. Bounded stdlib HTTP client, trusted-only log
  redirects, stable error codes, REST status mapping, fake-API tests,
  `GITHUB_MODULE.md` and the `skills/primus-dev/GITHUB.md` attachment.
- `primus-gateway-github-auth` / `primus_gateway.github.credentials` helper for
  storing GitHub API tokens in the OS credential backend.
- `primus-gateway-new-session` / `python -m primus_gateway.new_session`: creates
  a new Sheets mailbox, a fresh `origin/main` worktree, optional generated
  agent-harness config, session `repo-map.md` and starts the gateway with the
  optimized settings; `--resume DIR` restarts a saved session.

### Changed
- Sheets responses use compact Unicode cells by default (24,000 characters,
  no `\uXXXX` escaping; `--ascii-sheets` restores legacy cells). Large
  successful results above `--sheets-spill` (default 1,500 bytes, up to 4 MB unpaged) are written
  once to a private Drive JSON file and Responses carries only a small link
  pointer; upload failure falls back to normal rows.
- Paged `result.paged.data` and REST/MCP/Docs output keep Unicode characters as
  UTF-8; non-ASCII pages are byte-bounded so the transport envelope stays under
  the response limit.
- The Sheets mailbox pages a response only above 100,000 bytes (was 32,000), so
  a batch of file reads arrives in one round. `--sheets-max-response` restores
  the old value or raises it. Other transports are unchanged.
- Startup `repo-map.md` in the session folder (next to `--database`, or
  `--repo-map PATH`): bounded file tree with sizes, branch status relative to
  `origin/main` and open pull requests; `--no-repo-map` disables it.
- Agent harness: `agent.list` skips build/tool caches by default and accepts
  `glob`/`names_only`; `agent.read` accepts 1-based `start_line`/`end_line`;
  workspace `checks` presets run via `agent.check`; `agent.exec` returns up to
  32,000 output characters and `agent.job_status` up to 64,000; `agent.info`
  reports local Git freshness. GitHub list tools accept `compact`/`fields`.
- Gemini instructions live only in the `skills/primus-dev/` skill (the old
  root `GEM*.md` files were removed); they document `tools.batch`,
  `response.page`, Drive spill pointers, the `agent.*` arguments, completion
  waits and pre-rotation Sheets behavior to save mailbox rounds.
- Agent harness and mailbox round-trip optimizations: larger `agent.*` default
  and maximum page limits (up to 16,000 characters), `tools.batch` up to 16
  calls, event-based job/check waits, cached Git environment, and up to eight
  queued Sheets requests answered per polling cycle.
- `tools.batch` runs consecutive read-only calls on a bounded eight-worker
  pool so independent reads overlap and hide network latency. Writes,
  approval-requiring calls, disabled tools and malformed calls stay
  serialized; results keep request order.
- The RPC request limit is 48,000 bytes (was 16,000) for every transport, equal
  to what the Sheets mailbox already accepted.
- Sheets mailbox responses from one polling cycle are coalesced into a single
  `Responses` append (bounded by size and flushed early after slow calls), and
  the GitHub client reuses keep-alive connections per host with stale-socket
  recovery and cleanup on module close.

### Documentation
- README, ARCHITECTURE and SECURITY documentation updated for modules, the
  agent harness trust model and error statuses.

## 0.6.0-alpha.3 (`0.6.0a3`) — 2026-12-19

First release published to PyPI (`pip install primus-gateway`; add `--pre`
once a stable version exists).

### Security
- REST: a token passed in the `/mcp/t/<token>` URL form is masked
  (`<redacted>`) in the access log and on the console.
- REST: a loopback listener rejects a foreign `Host` header with 403
  `forbidden_host` (DNS-rebinding protection). TLS listeners on external
  interfaces are unchanged.

### Fixed
- Tests: the two REST security tests added in the Host/log hardening were placed
  after `unittest.main()` and never ran; they now live in `LiveServerTest`.

### Added
- Release workflow job `pypi` using PyPI Trusted Publishing, disabled until the
  repository variable `PYPI_PUBLISH` is `true`; setup steps in `docs/RELEASING.md`.
- `primus-gateway-setup` first-run wizard (`python -m primus_gateway.setup_wizard`):
  interactive or flag-driven setup that validates the exposed repository and
  allow-list, creates a private token, writes launch scripts and client
  snippets, and self-tests a real gateway process. Local-first and read-only by
  default; the token is never printed.

## 0.6.0-alpha.2 (`0.6.0a2`) — 2026-12-19

Fixes found while verifying the 0.6.0-alpha.1 release from its published wheel.

### Fixed
- REST: tool errors caused by the caller's request no longer return HTTP 500.
  `path_denied` is now 403; `not_found` and `path_unavailable` 404;
  `base_changed`, `base_not_ancestor`, `count_mismatch` and `chat_card_mismatch`
  409; `not_text`, `commit_sha_required`, `too_many_paths`, `file_too_large`,
  `diff_too_large` and `chat_too_large` 422; `storage_unavailable` 503. Error
  codes and response bodies are unchanged; only the HTTP status differs, so
  monitoring no longer counts client mistakes as server failures. Unknown codes
  still map to 500.
- SillyTavern headless: `st.assemble` with `chat` now uses the chat's own player
  name for `{{user}}` (precedence: `user_name` argument, persona, chat header)
  instead of falling back to "User".

### Documentation
- `docs/TRANSPORTS.md`: table of error codes and HTTP statuses, and a note that
  `invalid_arguments` is intentionally terse (read the tool schema from
  `/api/v1/openapi.json` or MCP `tools/list`).
- `SECURITY.md`: on Windows, POSIX mode bits (0600) are not enforced; protect
  private files through the user profile ACLs.

## 0.6.0-alpha.1 (`0.6.0a1`) — 2026-12-19

First public alpha release preparation.

### Added
- `PRIMUS_GATEWAY_HOME` override and default private storage at
  `~/.primus-gateway`, with automatic legacy fallback to `~/.universal-gateway`
  when the new directory does not exist.
- `python -m primus_gateway --version` and read-only `--diagnose` JSON output
  for checking Python, optional modules, Git and storage paths.
- `python -m primus_gateway.tokens` / `primus-gateway-token` helper to create
  and validate private REST token files.
- `primus-gateway-mcp-secrets` console entry point.
- `all` install extra and expanded package metadata.
- `install.ps1` and `install.sh` bootstrap scripts.
- Public documentation: `INSTALL.md`, `SECURITY.md`, `CONTRIBUTING.md`,
  `docs/ARCHITECTURE.md`, `docs/TRANSPORTS.md`, `docs/DESKTOP.md`, and
  `CHANGELOG.md`.
- Distribution manifest including docs, examples and root documentation.
- Offline demo with a self-contained non-Primus sample repository and
  documentation (`docs/DEMO.md`, `examples/run_demo.py`).
- Desktop panel screenshot in the README.
- Release workflow that builds and publishes versioned sdist/wheel artifacts
  on `v*` tags.

### Changed
- Public README reorganized around installation, quick start, transports and
  security with links to detailed documents.
- MCP client identity version now follows the package release instead of a
  hard-coded prototype version.
- CI workflow modernized for current Python versions and safer defaults.
- Version set to `0.6.0-alpha.1` (PEP 440 `0.6.0a1`).

### Fixed
- REST token helper and private storage helpers now create new files with mode
  `0600` before writing, fixing the Linux group/other-readable token permission
  regression and rejecting non-private files on POSIX.

## 0.5.4

- Incremental Sheets polling: validate response metadata/IDs and avoid
  re-reading historical result bodies between periodic full audits.
- Bind HTTP receipts and paged response ownership to token, scope and
  campaign.
- `replay_safe=True` tools retry cleanly after a storage failure before the
  journal response is stored, returning `retryable_storage_unavailable` until
  the retry succeeds.

## 0.5.3

- `Registry.add(..., replay_safe=True)` for tools that keep their own durable
  request receipt; retries after an interrupted call replay that receipt
  instead of returning `outcome_unknown`.

## 0.5.2

- Sheets quarantine for conflicting/invalid request rows; invalid requests are
  isolated with an `ERROR` response instead of stopping the whole worker.
  Strict `snapshot()` and migration still fail on such rows.

## 0.5.1

- Paging for responses larger than 32,000 bytes
  (`{paged: {request_id, part, parts, sha256, data}}`) plus the
  `gateway.response_page` / `gateway_response_page` read-scope helper.

## 0.5.0

- SillyTavern headless mode: read-only `st.*` tools, MCP endpoint, optional
  opt-in append-only ST JSONL chat storage.
- `SillyTavernHeadless` library support (`cards/`, `lorebooks/`, `personas/`).
