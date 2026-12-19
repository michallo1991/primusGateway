# Changelog

All notable changes to Primus Gateway are documented here. The project follows
semantic versioning intent while remaining an alpha.

## Unreleased

Nothing yet.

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
