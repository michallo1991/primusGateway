# Gateway modules (alpha)

Primus Gateway is split into three layers:

1. **Core** (`primus_gateway/core.py`) — the single journaled RPC engine,
   tool registry, schema validation, permission policy and `ToolError`.
   It imports no transport and no domain feature.
2. **Modules** (`primus_gateway/modules.py`) — named, configured bundles of
   operations with declared permissions, dependencies, configuration schema
   and an isolated lifecycle. Built-in modules wrap the existing adapters in
   `primus_gateway/builtin_modules.py`.
3. **Transports** (`google_docs.py`, `google_sheets.py`, `rest.py`,
   `mcp_server.py`, `transport.py`, stdin) — thin adapters that deliver the
   same `{"op","args"}` envelope to `Gateway.handle`. They do not duplicate
   RPC or session management.

`__main__.py` is the composition root: it parses local configuration, builds
the registry and module manager, and hands the resulting registry to one
transport. There is still exactly one RPC protocol, one journal and one
permission model.

## Module contract

A module subclasses `primus_gateway.modules.Module`:

```python
from primus_gateway.modules import Module


class HelloModule(Module):
    name = "hello"                     # lowercase, [a-z][a-z0-9_-]{0,63}
    version = "1.0"
    description = "Example module"
    requires = ()                      # names of other modules
    permissions = ("example.greet",)   # declared required permissions
    config_schema = {                  # existing bounded JSON-Schema subset
        "type": "object",
        "properties": {"greeting": {"type": "string", "minLength": 1}},
        "additionalProperties": False,
    }

    def configure(self, config):
        super().configure(config)      # keeps a copy in self.config
        self.greeting = config.get("greeting", "Hello")

    def register(self, registry):
        registry.add(
            "example.greet",
            lambda args: {"message": self.greeting + ", " + args["name"] + "!"},
            "Return a greeting.",
            {
                "type": "object",
                "properties": {"name": {"type": "string", "minLength": 1}},
                "required": ["name"],
                "additionalProperties": False,
            },
            enabled=True,
            read_only=True,
        )

    def close(self):
        pass
```

See [`examples/hello_module.py`](examples/hello_module.py) for the complete
minimal example.

### Operations

Operations are the gateway's existing tools: register them with
`registry.add(name, handler, description, schema, enabled=..., read_only=...,
writes_local=..., replay_safe=...)`. The gateway validates the bounded
JSON-Schema subset and `registry.call` enforces argument validation, policy
and approval exactly as before. Names must be lowercase dotted names such as
`example.greet`. Core protocol names (`system.*`, `tools.*`, `response.page`,
`gateway.response_page`) are reserved; a collision marks the module failed
with `operation_conflict` and rolls back every operation the module already
added, without touching other modules.

### Permissions

A module declares the capabilities it needs in `permissions` (or computes
them in `configure` based on validated configuration, as the SillyTavern
built-in does for `library.write`). Permission names use lowercase dotted
form, e.g. `repository.read`, `process.exec`, `network.access`,
`library.read`, `library.write`, `credential.read`, `plugin.execute`.

The operator grants permissions before loading:

- programmatically: `ModuleManager(registry, permissions=[...])` or
  `manager.grant([...])`;
- CLI: repeatable `--grant-permission PERM`.

If any declared permission is missing, the module fails closed with
`missing_permissions`, reports the missing names, and registers no
operations. Other modules are unaffected. Legacy activation flags
(`--repo`/`--allow`, `--st-library`/`--st-chats`, MCP server flags and
`--plugin`) keep their old opt-in meaning and implicitly grant the
permissions declared by the module they activate. Explicit `--module`
selection does not implicitly grant permissions.

Permissions are an activation gate and an inventory of what the operator
enabled, **not a sandbox**: module code is trusted local Python running with
the gateway user's OS permissions, like existing plugins and MCP servers.

### Configuration

`config_schema` describes a JSON object using the same schema validator as
tool arguments (`core.validate_schema` / `_check_schema`). Configuration is
validated before `configure(config)`; `configure` may enforce additional
domain rules and raise `ValueError` (or `ModuleError`) on invalid data.
Invalid or non-JSON configuration marks only that module failed with
`invalid_config` and registers nothing. The report never includes the
configuration contents.

### Dependencies

`requires` lists other module names that must be enabled and loaded
successfully first. Load order is deterministic and independent of the order
in which modules were added. Failure codes are `dependency_unavailable`
(unknown name), `dependency_disabled`, `dependency_failed` and
`dependency_cycle`.

### Failure isolation and lifecycle

`ModuleManager.load()` configures and registers each enabled module
separately:

- an exception in `configure` → `invalid_config`;
- an exception in `register` → `registration_failed` (or `operation_conflict`
  / `invalid_operation`); operations added by that module are removed from
  `registry.tools` and `registry.replay_safe`, while earlier and later
  modules stay intact;
- `close()` is called best-effort in reverse load order; a failing `close()`
  never prevents closing the remaining modules;
- handler exceptions at request time are still isolated by `Gateway` as
  `tool_failed`.

Enable/disable selection (`enabled=`, `manager.enable()/disable()`, CLI
`--disable-module NAME`) happens before `load()`; changing configuration
requires a restart, matching the existing profile/mailbox model.

### Reporting

`ModuleManager.report()` returns a list of rows (sorted by name):

```json
{
  "name": "git",
  "version": "1",
  "description": "Read-only Git tools ...",
  "source": "builtin",
  "status": "enabled",
  "error": null,
  "requires": [],
  "permissions": ["repository.read", "process.exec"],
  "missing_permissions": [],
  "operations": ["git.diff", "git.head", "git.log", "git.read", "git.search", "git.tree"]
}
```

`status` is `pending`, `disabled`, `enabled` or `failed`. When a manager is
attached, `system.capabilities` includes the same rows under `"modules"`.
Without a manager (for example direct `Registry()` use by the World of Primus
headless bridge) `system.capabilities` keeps its historical shape without
`"modules"`.

CLI discovery uses the same adapters and does not touch Google or the journal:

```powershell
python -m primus_gateway --list-modules
python -m primus_gateway --list-modules-json --repo C:\Projects\Example --allow README.md
python -m primus_gateway --list-modules-json --disable-module git
```

## Installing and enabling external modules

Publish a `primus_gateway.modules` entry point whose value resolves to a
`Module` subclass, a `Module` instance or a zero-argument factory returning a
`Module` instance. The entry point name must match the module's `name`.

```toml
[project.entry-points."primus_gateway.modules"]
hello = "my_package.gateway_module:HelloModule"
```

Discovery reads entry-point metadata without importing module code. Loading
happens only when explicitly selected by the local operator:

```powershell
python -m primus_gateway --module hello --grant-permission example.greet
python -m primus_gateway --module hello --grant-permission example.greet `
  --module-config 'hello={"greeting":"Welcome"}'
python -m primus_gateway --module hello --grant-permission example.greet --disable-module hello
```

`--module-config NAME=JSON` is repeatable and accepts a JSON object (or
`NAME=@PATH` for a local UTF-8 JSON file) for the matching `--module NAME`.
The built-in `git` and `sillytavern_live` modules also accept
`--module-config git=...` / `--module-config sillytavern_live=...` (see
[GIT_MODULE.md](GIT_MODULE.md) and [SILLYTAVERN_LIVE.md](SILLYTAVERN_LIVE.md)).
`--disable-module NAME` disables a configured
built-in, plugin or `--module` entry and adds a new scope component to the
local journal fingerprint. Existing invocations without the new flags keep
the exact historical journal fingerprint.

## Built-in modules

| Module | Activated by legacy flags | Config | Declared permissions | Operations |
| --- | --- | --- | --- | --- |
| `git` | `--repo PATH --allow PATTERN` (legacy) or `--module-config git=...` | legacy `{"repo": str, "allow": [str]}` or multi-repo `{"repositories": {alias: {"path": str, "allow": [str], "description": str?}}}` | `repository.read`, `process.exec` | legacy: `git.head`, `git.tree`, `git.read`, `git.search`, `git.log`, `git.diff`; multi adds `git.repos`, `git.status`, `git.files`, `git.show`, `git.branches`, `git.tags` and alias-based `git.head`, `git.read`, `git.search`, `git.log`, `git.diff` (see [GIT_MODULE.md](GIT_MODULE.md)) |
| `sillytavern` | `--st-library DIR` (and `--st-chats`) | `{"library": str, "chats": bool}` | `library.read` (+ `library.write` with chats) | `st.*` (Primus stateless content engine) |
| `sillytavern_live` | `--module-config sillytavern_live=...` (experimental real ST control via headless Chromium/CDP; `backend: "simulator"` for deterministic tests/demos) | `{"backend": "cdp" or "simulator", "st_url": str, "cdp_url": str, "allow_generation": bool, "timeout": number, "generation_timeout": number}` | `sillytavern.control` (+ `sillytavern.generate` when `allow_generation` is true) | `st.live.*` (see [SILLYTAVERN_LIVE.md](SILLYTAVERN_LIVE.md)) |
| `agent_harness` | `--module-config agent_harness=...` (agentic workspace file and command tools for external chat models) | `{"workspaces": {alias: {"root": str, "read"?: [str], "write"?: [str], "exclude"?: [str], "commands"?: [str], "shell"?: [str], "timeout"?: int, "max_output"?: int, "tasks"?: {"worktrees": str, "base"?: str, "checks"?: {name: {"argv": [str], "timeout"?: int, "env"?: {str: str}}}}}}, "max_jobs"?: int}` | `workspace.read` (+ `workspace.write` when any `write` patterns; `process.exec` when any `commands`, `shell` or task `checks`) | `agent.info`, `agent.list`, `agent.read`, `agent.search`, `agent.write`, `agent.edit`, `agent.exec`, `agent.jobs`, `agent.job_status`, `agent.job_cancel`, `agent.apply`, `agent.task_status`, `agent.tasks` (write/exec/job/task tools omitted when no workspace enables them; see [AGENT_HARNESS.md](AGENT_HARNESS.md)) |
| `github` | `--module-config github=...` (GitHub issues, pull requests and Actions; OS-keyring token reference) | `{"api_url"?: str, "credential_ref"?: hex32, "timeout"?: int, "repositories": {alias: {"owner": str, "repo": str, "description"?: str, "write"?: bool}}}` | `network.access`, `repository.read` (+ `repository.write` when any repo has `write: true`; `credential.read` when `credential_ref` is set) | `github.info`, `github.issue_list/get/comments`, `github.pr_list/get/files`, `github.actions_runs/run_get/jobs/job_log`; write tools `github.issue_create/update/comment`, `github.pr_create/review`, `github.actions_rerun` only when a repo has `write: true` (see [GITHUB_MODULE.md](GITHUB_MODULE.md)) |
| `mcp` | `--mcp-command`, `--mcp-server`, ... | `{"servers": [...]}` | `process.exec` / `network.access` / `credential.read` depending on servers | `mcp_<label>.*` |

All built-in modules are always present in the module report (as `disabled`
when not configured), so `--list-modules` shows what the gateway can run. The
original adapter classes (`GitPlugin`, `SillyTavernHeadless`, `MCPPool`) are
unchanged and remain directly usable without the module manager; the agent
harness and GitHub module are implemented as built-in module packages in
`primus_gateway/agent_harness/` and `primus_gateway/github/` and can also be
loaded programmatically with `AgentHarnessModule` / `GitHubModule`.

## Legacy plugins

The original `primus_gateway.plugins` entry point contract
(`register(registry)`) remains supported through `--plugin NAME` and
`--list-plugins`, and the Python function `plugins.load_plugins` is
unchanged. When loaded through the module manager, each legacy plugin is
wrapped in `LegacyPluginModule` with the declared permission
`plugin.execute`, automatically granted by the legacy `--plugin` flag. New
extensions should use the module contract above; `PLUGIN_SDK.md` documents
the legacy SDK.

## Compatibility with World of Primus

The World of Primus headless launcher constructs `Registry()`,
`Gateway(registry, ...)`, `rest.load_tokens/serve`, `SillyTavernHeadless`,
and the campaign bridge directly, and inspects `registry.tools` tuples.
Those APIs, the tuple layout `(handler, info, eligible)`, flags
`read_only`/`writes_local`/`replay_safe`, `ToolError`, `rest` endpoints and
all existing transport contracts are unchanged. Existing CLI invocations
without the new module flags behave as before and keep the same journal
channel fingerprint.

## Future modules (Git, SillyTavern, Local LLM, ...)

Git (including multi-repository aliases, see [GIT_MODULE.md](GIT_MODULE.md))
and SillyTavern already ship as built-in modules. New domain features
follow the same contract without touching `core.py` or transports:

- **Local LLM**: declare permissions such as `process.exec` (local process)
  or `network.access` (local HTTP endpoint), validate endpoint/model in
  `config_schema`, register `llm.*` operations (read-only or `writes_local`
  with `replay_safe` where appropriate), and return bounded results.
- **Other extensions**: use a unique operation prefix, keep secrets out of
  config reports/descriptions/errors, and declare only the permissions the
  operator should explicitly grant.
