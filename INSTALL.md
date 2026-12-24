# Installation

Primus Gateway is a local Python application. It has no mandatory third-party
runtime dependencies; optional extras add Google transports and OS credential
storage.

## Requirements

- **Python 3.10 or newer** (3.12+ recommended; CI also tests newer versions).
- **Git** on `PATH` only if you use the Git plugin (`--repo` + `--allow`).
- **Tk** (`tkinter`) only for the optional desktop panel or local approval
  dialogs.
- **pip** for installation. A virtual environment is recommended.

Optional extras:

| Extra | Installs | Needed for |
| --- | --- | --- |
| `docs` | `google-auth`, `google-auth-oauthlib`, `requests` | Google Docs and Google Sheets transports |
| `auth` | `keyring` | Bearer credentials for HTTPS MCP servers |
| `all` | `docs` + `auth` | Full local feature set |

## One-command install

From a clone of this repository:

### Windows PowerShell

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

Options: `-Extras minimal|docs|auth|all` (default `all`), `-NoVenv`
(install into the selected Python environment), `-Python <executable>`.

### Linux / macOS

```bash
./install.sh
```

Options: `--extras minimal|docs|auth|all` (default `all`),
`--no-venv`, `--python python3.12`.

Both scripts create `.venv` next to the repository, install the package in
editable mode, and run `python -m primus_gateway --diagnose`.

## Install from PyPI

```bash
python -m venv .venv
.venv/bin/python -m pip install primus-gateway          # Windows: .venv\Scripts\python.exe
.venv/bin/python -m pip install "primus-gateway[all]"   # with Google and keyring extras
```

Until a stable release exists pip installs the newest alpha automatically; once
one exists, add `--pre` to get alphas and betas. Then run `primus-gateway-setup`.

## Manual installation

### Windows (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[all]"
.\.venv\Scripts\python.exe -m primus_gateway --diagnose
```

### Linux / macOS

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[all]"
.venv/bin/python -m primus_gateway --diagnose
```

Use a different extra to keep the installation smaller:

```bash
python -m pip install -e .              # standard library only
python -m pip install -e ".[docs]"      # Google Docs / Sheets
python -m pip install -e ".[auth]"      # OS keyring for HTTPS MCP
python -m pip install -e ".[all]"       # everything optional
```

After installation the package also provides console entry points:

| Entry point | Equivalent module command |
| --- | --- |
| `primus-gateway` | `python -m primus_gateway` |
| `primus-gateway-ui` | `python -m primus_gateway.desktop` |
| `primus-gateway-token` | `python -m primus_gateway.tokens` |
| `primus-gateway-mcp-secrets` | `python -m primus_gateway.mcp_secrets` |
| `primus-gateway-setup` | `python -m primus_gateway.setup_wizard` |

## Guided first-run setup

After installation, `primus-gateway-setup` (or
`python -m primus_gateway.setup_wizard`) turns "I have a repository and an AI
client" into a working local gateway. Run it without arguments for the
interactive version.

What it does:

1. Checks Python and Git (the same facts as `--diagnose`).
2. Validates what you expose: the repository must be a Git repository with at
   least one commit, must not be a drive root or your home folder, and the data
   folder must be outside it. Patterns made only of wildcards (`*`, `**/*`),
   absolute paths and `..` are refused; patterns that look like secrets or that
   cross folders get a warning.
3. Creates a private token (`read`; `read` + `write` only if you enable
   SillyTavern chat storage with `--st-chats`).
4. Writes `start.ps1`, `start.sh` and client snippets
   (`client-claude-code.txt`, `client-generic-mcp.json`, `client-rest.txt`) to
   `<data folder>/setup/<name>/`. The snippets contain your token, so they are
   private files; the terminal only shows their paths.
5. Starts the gateway on a free loopback port, checks `/health`, checks that a
   request without a token is refused, checks that your token lists tools, and
   stops it again (skip with `--no-verify`).

Options: `--repo`, `--allow` (repeatable), `--st-library`, `--st-chats`,
`--name`, `--port` (default 8080; the next free port is used if busy),
`--force` (replace a setup of the same name), `--no-verify`. Exit codes: 0 ok,
1 self-test failed, 2 invalid input.

It never edits other applications' settings and never writes into the exposed
repository. Google Sheets/Docs transports need your own OAuth client and are
not configured by the wizard; follow [docs/TRANSPORTS.md](docs/TRANSPORTS.md).
The launch scripts record the Python used during setup; rerun the wizard with
`--force` if you move or recreate the virtual environment.

## Verify the installation

```bash
python -m primus_gateway --version
python -m primus_gateway --diagnose
```

`--diagnose` is read-only: it does not open the journal, contact Google, or
create data files. It prints JSON with the Python version, package path,
optional-module availability (`google_docs`, `google_sheets`, `keyring`,
`tkinter`), Git availability and the resolved private storage directory.

The command exits with status 1 only when Python is older than 3.10.
Unavailable optional modules are informational; install the matching extra if
you need that transport or feature.

## Create a REST token file

REST requires a private JSON token file. The helper generates one secure token
and writes it with private permissions:

```bash
python -m primus_gateway.tokens create --output ~/primus-tokens.json --scopes read
# read + write scopes:
python -m primus_gateway.tokens create --output ~/primus-tokens.json --scopes read,write
# validate an existing file without printing tokens:
python -m primus_gateway.tokens check --tokens ~/primus-tokens.json
```

`create` prints the token once because you need it in the client. The token
file is never stored inside the exposed repository; on POSIX it is created with
`0600` permissions. On Windows keep it in a private user directory with
restricted account ACLs. Keep the file outside any directory exposed through
`--repo`.

Then start the REST listener:

```bash
python -m primus_gateway --rest --tokens ~/primus-tokens.json
```

## Storage locations

By default Primus Gateway stores private data under `~/.primus-gateway`:

| Path | Contents |
| --- | --- |
| `~/.primus-gateway/rpc.sqlite3` | durable RPC journal (default for CLI/stdin/Google transports) |
| `~/.primus-gateway/token.json` | cached Google OAuth token for Docs |
| `~/.primus-gateway/token-sheets.json` | cached Google OAuth token for Sheets |
| `~/.primus-gateway/locks/` | local process locks |
| `~/.primus-gateway/desktop/` | desktop profiles and runtime folders |

Set `PRIMUS_GATEWAY_HOME` to use another directory:

```bash
export PRIMUS_GATEWAY_HOME=/path/to/private/gateway-data
# PowerShell:
$env:PRIMUS_GATEWAY_HOME = "D:\Private\gateway-data"
```

Legacy compatibility: if `~/.primus-gateway` does not exist yet and
`~/.universal-gateway` already exists (the pre-0.6 default name used by
earlier releases), the legacy directory is used automatically. Once you move
the files to `~/.primus-gateway`, the new path is preferred. Never place the
journal or credentials inside a repository exposed with `--repo`.

## Google authentication setup

1. Enable the **Google Docs API** and/or **Google Sheets API** in a Google
   Cloud project.
2. Create an OAuth client of type **Desktop app** and download the JSON file
   outside all repositories, or create a dedicated service account for a
   private document/spreadsheet.
3. Install the `docs` extra.
4. Run the corresponding command; the first OAuth run opens a browser.

See [docs/TRANSPORTS.md](docs/TRANSPORTS.md) for Google Docs, Google Sheets,
OAuth scope details and archive/readback options.

## Platform notes

- **Windows:** use `py -3` instead of `python` if needed. PowerShell script
  execution may require `-ExecutionPolicy Bypass -File`.
- **Linux:** the desktop panel and approval dialog need Tk (`python3-tk` or
  your distribution's Tk package). OS-keyring MCP credentials need a running,
  unlocked Secret Service (for example GNOME Keyring or KWallet).
- **macOS:** the desktop panel uses the system Tk; keyring uses Keychain.
- **Headless servers:** use the stdin, REST or MCP transports. No GUI is
  required unless you use the desktop panel or `--local-approval`.

## Upgrading and uninstalling

```bash
# from the repository
python -m pip install -e ".[all]" --upgrade
```

Uninstall the package with `python -m pip uninstall primus-gateway` and delete
the `.venv` directory if you created one. Private data remains in
`~/.primus-gateway` until you remove it yourself; back up profiles and tokens
before deleting that directory.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `install Google dependencies with: pip install "primus-gateway[docs]"` | install the `docs` extra |
| `OS credential store unavailable` | install the `auth` extra and unlock the OS keyring (Linux needs Secret Service) |
| `No module named tkinter` | install Tk for your Python distribution |
| `REST token file permissions must be restricted` | `chmod 600 tokens.json` on POSIX |
| `--rest requires --tokens` | create a token file with `python -m primus_gateway.tokens create ...` |
| `--repo and explicit --allow patterns must be supplied together` | pass both `--repo PATH` and at least one `--allow PATTERN` |
| `could not initialize all configured MCP servers` | check each trusted MCP command/endpoint and rerun |
| `another local instance already owns this lock` | stop the existing worker/desktop instance or choose a fresh private mailbox/profile |

Run `python -m primus_gateway --diagnose` first when reporting an installation
problem. For security issues follow [SECURITY.md](SECURITY.md).
