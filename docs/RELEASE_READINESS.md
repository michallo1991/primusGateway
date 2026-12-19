# Release readiness — 0.6.0-alpha.1

Status of the pre-announcement checklist (verified 2026-12-19 on commit `0bcccad`).

| Item | Status | Evidence |
| --- | --- | --- |
| CI on Linux and Windows | Done | `tests` and `release` workflows succeeded for `0bcccad` |
| Test suite | Done | 152 tests pass on Linux (Python 3.13); `compileall` clean |
| Demo without account or model | Done | `python examples/run_demo.py` prints `Demo OK` |
| Wheel/sdist build | Done | `python -m build`; `twine check` passes for both artifacts |
| Install outside checkout | Done | wheel installed in a fresh venv; `python -I -m primus_gateway --version` and `--diagnose` work |
| Git history clean | Done | 181 commits scanned for token/key patterns and credential/campaign file names: no real secrets or campaign data |
| Private vulnerability reporting | Done | enabled on GitHub |
| GitHub prerelease | Done | `v0.6.0-alpha.1`, prerelease, 2 assets |
| Clean-machine first run (Windows) | Open | needs manual test with `install.ps1` |
| Real integrations (Google OAuth, Docs, Sheets, SillyTavern, MCP) | Open | need live accounts; covered only by unit tests |
| Independent security review of the implementation | Open | recommended before a public beta |
| Repository description and topics | Open | set in GitHub settings (not writable from automation) |

Suggested description: *Bring your local tools to any AI assistant: a local gateway exposing tools over REST, MCP, Google Docs/Sheets and SillyTavern.*
Suggested topics: `mcp`, `ai-agents`, `llm`, `sillytavern`, `gemini`, `local-first`, `python`.

## Scope freeze

Until the alpha feedback round, accept only bug fixes, security fixes and documentation. New features wait for 0.7 (setup wizard, PyPI).
