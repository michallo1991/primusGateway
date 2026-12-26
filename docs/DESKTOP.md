# Desktop panel (experimental)

The optional Tk desktop panel runs the same CLI worker as a local subprocess.
It is a convenience front-end; it is not a separate RPC engine.

![Primus Gateway desktop panel — Connection](images/desktop-panel.png)

![Primus Gateway desktop panel — Tools and permissions](images/desktop-tools.png)

## Run

Install the package into a Python environment that includes Tk, for example:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[all]"
.\.venv\Scripts\python.exe -m primus_gateway.desktop
```

The installed `primus-gateway-ui` entry point also opens the panel. Use
`python -m primus_gateway --diagnose` to check whether `tkinter` is available.

## Profiles

The panel has **Connection**, **Tools & permissions**, **Advanced** and **Log**
areas separating daily operation from configuration.

Profiles are saved under `~/.primus-gateway/desktop` (or
`PRIMUS_GATEWAY_HOME/desktop`), each with a separate runtime directory, journal
and token cache. They store credential paths, not credential contents. Do not
put secrets in MCP arguments or profile names.

Pick Google Sheets or Docs, a credential file, a private mailbox, and an
optional Git path allowlist. For a fresh OAuth Sheets mailbox leave its ID
blank and click **Create private Sheets mailbox**, then start the gateway. Docs
requires an existing document. Plugin entry points are listed without importing
them; opt in by name.

**Worktree per gateway.** On **Tools & permissions**, pick the worktree this
profile serves; the list comes from `git worktree list` of the selected
repository, and an empty value means the repository folder itself. Create
worktrees yourself (`git worktree add`). The choice is part of the profile's
permissions, so another worktree needs a new profile and mailbox. The panel runs
one gateway at a time; to run several together, start CLI workers with
`--worktree` (see [AGENT_HARNESS.md](../AGENT_HARNESS.md)). The panel itself does
not configure the agent harness.

Changing the exposed tool set or permissions requires a **new profile and a
fresh private mailbox**. Existing profiles allow transport tuning without
changing their scope. The panel saves, starts and stops local actions; the
worker uses a cooperative stop signal rather than killing an in-flight
operation, so an authorization or tool call may need to finish before shutdown.
The status "Worker running" means the local mailbox lock is acquired, not a
confirmed Google API health check. One desktop instance and one standalone
worker per mailbox are enforced locally; this is not a distributed lock.

## Start at Windows sign-in

Save and test a profile, then open **Advanced → Start at sign-in** and confirm
its permissions. The panel registers a per-user Windows startup entry and
starts the saved profile in the background. Closing the panel leaves that
worker running. The worker reuses the saved mailbox, OAuth cache and journal
after sign-in. Existing profiles keep their manual start behavior until you
enable autostart. Install the package in the Python environment that the
panel uses, as in the example above.

The background status shows **Online** after Google confirms a mailbox read.
Transient connection failures retry with backoff, including when credentials
are refreshed at startup. When consent is required, **Reconnect Google** opens
the consent flow and resumes the same profile when it completes. Tool rules
set to **ask** still require local approval. If another worker owns the
mailbox, stop it and select **Start now**. **Disable autostart** removes the
startup entry and stops the background worker after its current operation.

## Per-tool permission policy

Restrict individual tool names with an explicit JSON object, for example:

```json
{"git.head":"allow", "git.read":"ask", "git.search":"deny"}
```

- **allow** — execute an enabled read-only tool after argument validation.
- **ask** — require local confirmation for that exact invocation. The worker
  displays validated arguments in a local window. Allow once authorizes only
  this call; close, deny, timeout (60 seconds), shutdown or an unavailable GUI
  deny it. No approval comes from Google or the model.
- **deny** (including unlisted names) — hide the tool from discovery and reject
  calls, including calls inside a batch.

Existing profiles without an explicit policy preserve the previous read-only
plugin opt-in behavior. New desktop profiles start with an empty explicit
policy (deny every tool). **Legacy access** restores the old behavior after
confirmation. Policies never enable disabled or write-capable tools, nor widen
the Git path allowlist.

A denied invocation receives a terminal error; an exact retry with the same
request ID replays that result, not a second confirmation. Use a new ID only
for a new invocation after the user requests it.

CLI equivalents: `--list-tools`, `--list-tools-json`, `--tool-policy '<json>'`
and `--local-approval` (the latter requires a policy). The desktop enables
local approval when the profile contains `ask`.

## Graphical tool discovery

1. Enter a profile name and configure Git paths, installed plugins and/or
   trusted local MCP servers. Google credentials/mailbox are not required for
   discovery.
2. Open **Tool policy** and select **Discover tools**. After confirmation a
   separate local process starts the configured adapters, lists registered
   tools and exits. The gateway does not authorize Google, create a mailbox,
   open its RPC journal or invoke handlers. Trusted plugin/MCP initialization
   can itself perform arbitrary actions.
3. Select an available tool and choose allow, ask or deny, then Apply. The
   table distinguishes discovered availability, effective permission and saved
   rules. Unavailable rules remain visible; denying them removes saved grants.
   New discoveries never automatically receive a grant under an explicit
   policy. Refresh discovery after changing adapters; the editor rejects new
   grants based on an outdated configuration.
4. Save the profile or create a fresh private Sheets mailbox. Existing mailbox
   permission bindings cannot be silently changed.

Discovery has a 150-second subprocess timeout and runs outside the UI event
loop. Failures grant no permissions. Native window behavior requires manual
GUI testing.

## MCP servers in the panel

Use the **MCP** tab to add, edit or remove up to six stdio or Streamable HTTP
servers in a profile. Each server has a unique label; tools appear under
`mcp_<label>.<tool>`. Labels normalizing to the same namespace are rejected and
ambiguous names are not exposed. Read-only filtering and per-tool permissions
still apply.

**Import JSON…** accepts the command/args subset of configuration files with a
top-level `mcpServers` or `servers` object:

```json
{
  "mcpServers": {
    "notes": {"command": "python", "args": ["C:/local/notes_server.py"]},
    "catalog": {"type": "stdio", "command": "node", "args": ["C:/local/catalog_server.js"]}
  }
}
```

Import only reads a local file, previews compatible entries and asks for
confirmation. Entries with non-empty environment settings, auth headers,
custom working directories, disabled flags or other unsupported fields are
skipped and reported. Secrets in command arguments are not detected or
redacted automatically: do not import such arguments. Use absolute paths; the
desktop starts servers from its profile runtime directory, not the imported
application's directory. Existing servers are not silently replaced. No
downloading or installation is performed by import. Trusted executable
initialization can run arbitrary local code or use the network.

After any MCP configuration change, the desktop clears MCP grants and
discovery. A legacy-access profile becomes explicit deny-all. Discover tools
again and grant the necessary permissions. Changing an existing mailbox binding
requires a new profile and private mailbox.

Streamable HTTP servers use explicit endpoints such as
`http://127.0.0.1:8000/mcp` (plain HTTP only for loopback) or HTTPS for remote
devices. JSON import accepts entries with explicit `"type": "http"` or
`"streamable-http"` and a compatible URL, without authentication fields. A
profile can mix stdio and HTTP servers. Tool policy, namespace collision
protection and read-only annotations apply equally.

For HTTPS Bearer tokens install the `auth` extra, select an HTTPS server and
click **Set token…**. Enter the token in the masked dialog. The profile stores
only a random credential reference; tokens live in the OS credential store
(Windows Credential Locker, macOS Keychain, Linux Secret Service). There is no
plaintext/environment fallback. Editing the label or URL detaches the reference;
replacement creates a new reference requiring a fresh profile/mailbox. The
panel does not revoke remote tokens or automatically delete obsolete keyring
entries; remove them locally and revoke at the provider when appropriate.

The desktop is independent of World of Primus and does not migrate campaign
state. Existing CLI options remain supported.
