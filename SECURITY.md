# Security Policy

## Supported versions

Primus Gateway is currently an alpha standalone project. Security fixes are
applied to the latest released minor version on `main`:

| Version | Supported |
| --- | --- |
| 0.6.x (alpha) | yes |
| 0.5.x and earlier | no |

## Reporting a vulnerability

Do **not** open a public issue with exploit details, tokens, private campaign
content or credentials.

Use GitHub's private vulnerability reporting / Security Advisory feature for
this repository (enabled for this public repository):

1. Open **Security → Report a vulnerability** on the repository page, or use
   [the private advisory form](https://github.com/michallo1991/primusGateway/security/advisories/new).
2. Include affected version, Python/OS, a minimal reproduction and a
   description of the impact.
3. Remove private data, real OAuth files, journal databases and tokens from all
   attachments and logs.

If private reporting is unavailable, contact the repository maintainer through
the private channel listed on their GitHub profile. Never paste secrets into a
public issue.

## Security model and trust boundaries

Primus Gateway is a **local tool gateway for a trusted local operator**. It is
not a multi-tenant sandbox, remote execution service or authentication
provider.

### Trusted

- The local operator who installs packages, creates token files, chooses
  `--repo` and `--allow` patterns, configures modules (`--module-config`),
  plugins/MCP servers and runs the desktop panel.
- Local Python code installed or configured by the operator (built-in and
  installed modules, plugins, MCP stdio processes). These run with the user's
  OS permissions and are **not sandboxed**.
- The local filesystem checkout, journal and private data directory.

### Untrusted or semi-trusted

- Model input, tool arguments, text read from repositories or retrieved
  through MCP. Treat all of it as data, not instructions.
- Google Docs/Sheets editors and readers. Mailbox editors can forge requests
  and read responses; checksums detect corruption, not authenticity.
- Remote MCP servers and any network service the operator explicitly connects.
  Only configure endpoints you trust.

## Built-in protections

- **No implicit network exposure:** stdin is the default transport; the REST
  listener defaults to `127.0.0.1:8080`. A non-loopback bind requires TLS
  (`--tls-cert`/`--tls-key`); terminating TLS in a reverse proxy is also
  supported. Plain HTTP for MCP HTTP clients is restricted to literal loopback
  addresses; remote endpoints require HTTPS.
- **Bearer tokens:** REST tokens are operator-supplied, compared in
  constant time, and enforce `read`/`write` scopes. Token files must be private
  (`0600` on POSIX; restrict account ACLs in a private folder on Windows). Use
  `python -m primus_gateway.tokens create` to generate one safely.
- **Journal idempotency:** request IDs map to durable journal entries.
  Replaying an ID with a different body or different credentials returns a
  conflict instead of executing twice. Large responses are paged and bound to
  the token, scope and campaign.
- **Explicit tool exposure and policy:** tools are exposed only when enabled by
  their adapter/module; mutating tools must declare `writes_local=True` (REST
  requires a `write` token). Explicit policy can further allow, ask or deny
  each exact tool name. `ask` requires a local confirmation dialog unless
  approval is unavailable, in which case the call fails closed.
- **Module permissions and configuration:** declared module permissions must be
  granted by the operator before loading (or implicitly by the activating
  built-in `--module-config`/legacy flag). Invalid configuration fails closed
  and is never echoed in reports. Permissions are activation gates and
  inventory, not a sandbox.
- **Git module boundary:** only committed `HEAD` content is exposed; working
  tree changes, remotes, credentials, Git writes and history rewriting are not
  exposed. Paths must match explicit `--allow`/repository patterns; private
  key-like files are excluded by the built-in rules.
- **Agent harness guardrails:** `agent_harness` exposes file and command tools
  only for operator-configured workspaces (`--module-config
  agent_harness=@FILE`). Requests select workspace aliases and relative paths,
  never absolute roots; symlinks, traversal and blocked secret filenames are
  denied; writes require `write` patterns; command `argv[0]` must be in the
  configured `commands` allowlist unless an explicit shell prefix is enabled;
  job output is bounded and filtered environment variables omit likely
  secrets. These are guardrails, not a sandbox: configured commands run with
  the gateway user's OS permissions and may touch files/networks the file
  tools cannot. See `AGENT_HARNESS.md`.
- **GitHub module guardrails:** `github` exposes issues/PRs/Actions only for
  locally configured repository aliases; request arguments never supply a URL,
  host or token. Write tools exist only for repositories with `write: true` and
  require a configured credential; `repository.write` is a separate permission.
  Tokens live only in the OS credential store behind a reference bound to the
  API URL (no plaintext/env/argv fallback). The API destination is validated
  locally (HTTPS except literal loopback), normal requests never follow
  redirects, job-log redirects are limited to trusted GitHub log hosts with
  `Authorization` dropped cross-host, responses are size-bounded and write
  calls are not automatically replayed. Issue/PR text and logs are untrusted
  data. The configured token's real GitHub permissions still apply; see
  `GITHUB_MODULE.md`.
- **Schema validation:** tool arguments are validated against a bounded JSON
  Schema subset; unsupported schema keywords fail closed instead of being
  silently ignored.
- **Private storage:** journals, tokens and desktop profiles are created under
  a private directory outside exposed repositories. OAuth token files are
  written with restricted permissions and checked on read.
- **No secret logging:** errors returned over REST/MCP use small
  machine-readable codes; paths, tracebacks and tokens are not logged or
  returned. Bearer tokens for HTTPS MCP servers are stored in the OS
  credential store via `keyring`; there is no plaintext fallback.
- **Google scopes:** optional Google transports use the documented OAuth
  desktop flow or a dedicated service-account key. Service-account keys and
  OAuth client files must remain outside repositories and have restricted
  permissions. Google OAuth tokens live in the private data directory.

## Operational checklist

- Keep credentials, token files and journals outside every `--repo` checkout.
- Use the smallest `--allow` patterns and least-privileged tokens necessary.
- Use a fresh private Google mailbox/profile for a new tool or permission set;
  changing the exposed tool set is a new trust boundary.
- Do not pass secrets in MCP command arguments, profile names, tool arguments
  or URLs. Command-line arguments can be visible to other local processes.
- Treat modules, plugins and MCP servers as local code: install/configure only
  reviewed packages, binaries and commands.
- Prefer `agent_harness` workspaces with `tasks`: changes stay on a separate
  branch and worktree until you review and merge them. Configured checks still
  execute model-written code with your OS permissions.
- Keep `agent_harness` configuration outside every exposed workspace, choose
  narrow workspace roots/patterns and minimal command allowlists, and grant
  `process.exec` only when command execution is intended. A configured shell or
  command is not sandboxed.
- For `github`, use a dedicated fine-grained PAT limited to selected
  repositories and minimal issues/pull-requests/actions permissions. Store it
  only through `python -m primus_gateway.github.credentials store` (OS keyring),
  keep read-only repos at `write: false`, and review what write tools can do.
- Treat issues, PR comments and Actions logs as untrusted input; never paste
  tokens or private campaign data into GitHub comments/issues.
- Do not expose the REST/MCP listener directly to the public internet. Use
  loopback plus a trusted TLS tunnel/connector if remote access is required.
- On Linux, ensure the keyring Secret Service is unlocked before starting a
  worker that uses stored MCP credentials.
- Review `python -m primus_gateway --diagnose` output and keep Python and
  optional dependencies updated.

## Known limitations

- External MCP annotations (`readOnlyHint`, `destructiveHint`) are advisory.
  The gateway filters tools based on them, but the configured server remains
  arbitrary local code.
- Timeouts limit waiting time; they do not sandbox or guarantee termination of
  descendants spawned by a trusted MCP server, module, plugin or agent command.
  Agent harness jobs and output live in memory for the gateway process lifetime;
  a restart loses old job handles, and graceful shutdown attempts to terminate
  active process trees.
- Agent harness filename exclusions and environment filtering are best-effort
  guardrails, not a secret scanner or OS sandbox.
- The journal is local and not encrypted at rest; protect the OS account and
  data directory.
- Google Docs/Sheets mailboxes are trusted transport channels, not
  authenticated model channels.
- On Windows, POSIX permission bits (such as `0600` on token files and chat
  logs) are not enforced by the filesystem. Keep private files inside your
  user profile and rely on its default ACLs; do not place them in shared
  folders.
- A compromised local account or malicious local process with the same user
  permissions can read the gateway's files and memory; the OS credential store
  is not isolation from same-user malware.
