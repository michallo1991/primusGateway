# Primus Gateway — universal prototype 0.1

Independent local tool gateway. Google Docs is one transport, Git is one
optional plugin. No imports from World of Primus, no Gemini API key, no
inbound network listener. This is a standalone prototype, extracted without campaign data or history.
The original campaign gateway remains unchanged.

## Run locally (Python 3.10+, Git for the Git plugin)

From the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
'REQUEST-a1: {"op":"tools.list"}' | .\.venv\Scripts\python.exe -m primus_gateway --repo C:\Projects\Example --allow README.md
'REQUEST-a2: {"op":"tools.call","args":{"tool":"git.head","arguments":{}}}' | .\.venv\Scripts\python.exe -m primus_gateway --repo C:\Projects\Example --allow README.md
```

Use a new request ID for each new request; exact repeats return the stored
response. To browse use git.tree and git.read with the SHA from git.head.
Only the current committed HEAD is exposed, not local changes or history.
Use repeatable --allow for explicit path patterns. Patterns use Python
fnmatch (asterisks can cross directory separators). Start with specific
files, not wildcards. Git must be trusted and available on PATH.

## Google Docs (experimental)

Install with `python -m pip install -e ".[docs]"` in your virtual environment.
Enable the Google Docs API in a Google Cloud project, create a dedicated
service account without project roles, keep its key outside all repos,
and give it editor access to a fresh private Google document. Run:

```powershell
.\.venv\Scripts\python.exe -m primus_gateway --repo C:\Projects\Example --allow README.md --document DOCUMENT_ID --key C:\Private\service-account.json
```

Use the instructions in GEM.md with the document link in a Gemini chat/Gem
that can read and append Google Docs. The prototype uses service-account
auth; simplified OAuth onboarding is planned. Stop with Ctrl+C.
Use a fresh private document for each repository or permission change.
Do not run multiple workers against one document. Polling retries
revision/network conflicts using a durable response journal.

**Security:** every document editor can issue requests, every reader can
see the results, and Google retains document version history. A document
editor can also forge responses; this is a trusted mailbox, not an
authenticated model channel. The local journal contains private results.
Do not expose secrets even if committed; filename exclusions are not a
secret scanner. Use a dedicated checkout and narrow allowlist. Local
plugin code is trusted Python code, not sandboxed. The initial registry
only exposes explicitly enabled read-only tools. No writes, shell tool,
remote Git operations, arbitrary MCP servers or dynamic plugin loading.
No automatic cleanup/rotation of the document or journal yet.

## Plugin contract

Create a local Python adapter with register(registry) and call
registry.add(name, handler, description, schema, enabled=True,
read_only=True). The handler receives a dictionary and must validate all
arguments. Raise ToolError with a non-sensitive error code. JSON schemas
are discovery metadata, not automatic validation in this prototype.
See git_plugin.py for the reference adapter.

## Tests

```powershell
python -m unittest discover -s tests -v
```

Planned: OAuth, document rotation, config profiles, automated schema
validation, policy-bound local approvals, an MCP client, GUI, and only
then a separate Primus campaign adapter. Keep the existing campaign
gateway and its journal untouched until migration tests pass.
