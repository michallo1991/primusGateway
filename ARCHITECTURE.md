# Architecture

Primus Gateway is a standalone local tool gateway. It contains no campaign
data, does not import World of Primus, and exposes one journaled RPC contract
regardless of how requests arrive.

## Layers and dependency rules

```
            transports (stdin, Google Docs, Google Sheets, REST/MCP HTTP)
                                   |
                                   v
 core.py: Gateway (journal, replay, paging) + Registry (tools, policy, schema)
                                   ^
                                   |
 modules.py: Module / ModuleManager / ModuleRegistry (permissions, config, report)
                                   ^
                                   |
 builtin_modules.py: GitModule, SillyTavernModule, MCPModule, LegacyPluginModule
                                   ^
                                   |
 __main__.py: CLI composition root (parser, local files, module selection)
```

- **Core** (`core.py`, `policy.py`): the only RPC engine, durable SQLite
  journal, idempotency/replay rules, response paging, schema validation, tool
  visibility and exact-name `allow`/`ask`/`deny` policy. It does not import
  transports or domain adapters.
- **Modules** (`modules.py`, `builtin_modules.py`): a common interface for
  registering operations via `registry.add`, declaring permissions and
  dependencies, validating module configuration, enabling/disabling modules
  and reporting their status. Module failures are isolated and rolled back.
- **Domain adapters** (`git_plugin.py`, `st_headless.py`, `mcp.py`,
  `mcp_http.py`, `mcp_config.py`, `mcp_secrets.py`): existing read-only
  implementations. Built-in modules wrap them; they stay directly usable.
- **Transports** (`google_docs.py`, `google_sheets.py`, `rest.py`,
  `mcp_server.py`, `transport.py`, `archive.py`, `readback.py`, stdin in
  `__main__.py`): adapters that delegate to `Gateway.handle` /
  `Gateway.responses`. They add transport authentication/scopes and wire
  formatting, not a second RPC system or session store.
- **Desktop UI** (`desktop.py`, `profiles.py`, `tool_inventory.py`): local
  profile management and policy editing; it launches the same CLI.

Dependencies point inward: transports and modules depend on core, never the
reverse; core depends on neither. `__main__.py` is the only place that wires
concrete transports and modules together.

## Request flow

1. A transport receives `{"op","args"}` (or a transport-specific envelope
   mapped to it) and calls `Gateway.handle(request_id, raw)`.
2. `Gateway` validates request size/JSON, reserves the `(channel, id)` in the
   SQLite journal, and calls `Registry.call(op, args)`.
3. `Registry` handles the built-in protocol (`system.ping`,
   `system.capabilities`, `tools.list`, `tools.describe`, `tools.call`,
   `tools.batch`) or dispatches `tools.call` to a registered operation after
   schema validation and policy/approval checks.
4. The response is stored in the journal and returned (paged when larger than
   the transport budget).

## Extension points

- **New module**: implement `Module` in `primus_gateway.modules`, register
  operations with `registry.add`, declare `requires`, `permissions` and
  `config_schema`; publish a `primus_gateway.modules` entry point. See
  `MODULES.md` and `examples/hello_module.py`.
- **New transport**: wrap `Gateway.handle` / `Gateway.responses` with the
  transport's authentication and framing; keep `{"op","args"}` and the
  existing error codes. Do not add another journal or session manager.
- **Built-in domain modules**: Git, SillyTavern, live SillyTavern, MCP and the
  agent harness (`primus_gateway/agent_harness/`, `agent.*`) use the same
  module contract without touching the core or transports. A Local LLM module
  can likewise declare its process or network permissions and config schema
  without core changes. World of Primus uses the same core/adapters directly
  and needs no module manager.

## Non-goals / boundaries

- No campaign-specific data or state in this repository.
- No second RPC protocol, no new session store.
- No automatic plugin/module installation or auto-enable of installed code.
- No Python sandbox: modules, legacy plugins and MCP servers are trusted
  local code; permissions are explicit activation gates and reporting, not
  isolation from malicious code running as the same OS user.
