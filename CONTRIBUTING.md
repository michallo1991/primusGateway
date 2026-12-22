# Contributing

Thank you for considering a contribution to Primus Gateway.

## Before you start

- Open an issue for substantial features, new transports or changes to the
  trust/security model so the design can be discussed first.
- Never include private campaign data, real tokens, OAuth files, service
  account keys, journals or personal paths in issues, commits or tests.
- Keep the standalone project free of imports from World of Primus or other
  campaign repositories.

## Development setup

```bash
python -m venv .venv
# Windows:
.\.venv\Scripts\python.exe -m pip install -e ".[all]"
# Linux/macOS:
.venv/bin/python -m pip install -e ".[all]"
```

The runtime package has no mandatory third-party dependencies. Keep new
runtime dependencies out unless they are genuinely required; put optional
features behind extras in `pyproject.toml` and update
[INSTALL.md](INSTALL.md) and `requirements` guidance.

## Tests

```bash
python -m compileall -q primus_gateway tests
python -m unittest discover -s tests -v
python -m primus_gateway --diagnose
```

Tests use only the Python standard library and temporary directories. Do not
make tests depend on real Google accounts, network access, a GUI display or
existing files under the user's home directory. CI runs the suite on Linux and
Windows across supported Python versions.

## Code and documentation style

- Keep the existing standard-library style and small focused modules.
- Validate untrusted input; return small stable error codes and never leak
  paths, tokens, tracebacks or provider response bodies.
- Preserve backward compatibility for existing journals, desktop profiles and
  private storage. Document migrations explicitly.
- Update the relevant documentation (`README.md`, `INSTALL.md`,
  `docs/TRANSPORTS.md`, `docs/DESKTOP.md`, `ST_HEADLESS.md`, `PLUGIN_SDK.md`)
  when behavior or flags change.
- Add a `CHANGELOG.md` entry under **Unreleased** for user-visible changes.
- Keep English for public project docs, code comments and CLI messages; this is
  the standalone public project language.

## Pull requests

- Describe the problem, the chosen approach and any security implications.
- Mention the tests you ran and any manual/GUI verification still needed.
- Keep changes focused; avoid unrelated formatting or generated-file churn.
- New tools/transports must document scopes, trust assumptions, failure modes
  and tests for invalid input and replay behavior.

## Security issues

Do not open a public pull request or issue for a vulnerability. Follow
[SECURITY.md](SECURITY.md).
