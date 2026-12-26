# Plugin SDK (alpha, legacy compatibility)

> New extensions should use the common module contract in
> [MODULES.md](MODULES.md) and the `primus_gateway.modules` entry point group.
> The `primus_gateway.plugins` contract documented here remains supported for
> existing plugins and `--plugin NAME` still works unchanged.

A plugin is an installed Python package that publishes an entry point in
the `primus_gateway.plugins` group. The gateway discovers entry-point
metadata without importing plugin code and loads only the names selected
by the local operator.

## Minimal implementation

```python
def register(registry):
    def greet(arguments):
        return {"message": "Hello, " + arguments["name"] + "!"}

    registry.add(
        "example.greet",
        greet,
        "Return a greeting.",
        {
            "type": "object",
            "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 80}},
            "required": ["name"],
            "additionalProperties": False,
        },
        enabled=True,
        read_only=True,
    )
```

See `examples/hello_plugin.py` for the same example.

## Publish the entry point

In the plugin package's `pyproject.toml`:

```toml
[project.entry-points."primus_gateway.plugins"]
hello = "my_package.gateway_plugin:register"
```

Install the package into the same Python environment as Primus Gateway.
Then inspect and explicitly enable it:

```powershell
python -m primus_gateway --list-plugins
python -m primus_gateway --plugin hello
```

Combine `--plugin` with `--document`, `--repo`, `--mcp-command` and
other local configuration as required.

## Contract

- Entry point must resolve to a callable `register(registry)`.
- Register tool names in lowercase dotted form, e.g. `example.lookup`.
- Handler receives one dictionary and returns JSON-serializable data.
- Validate domain-specific constraints in the handler.
- Raise `ToolError("stable_error_code")` for expected, safe failures.
- Declare a JSON Schema object for arguments. The gateway validates a
  bounded subset including primitive types, required/properties,
  additionalProperties, patternProperties, items, bounds, enums, unions,
  local references and `$defs`. Registration fails closed on any other
  keyword (`format`, `if`/`then`, `dependentRequired`, tuple `items`,
  boolean subschemas and similar), so a constraint is never silently
  skipped while the schema looks validated. Keep unsupported constraints
  in the handler and document them in the description.
- Set `enabled=True, read_only=True` only for operations that do not
  modify state. Other tools remain unavailable to the model.
- Keep secrets out of schemas, descriptions, error messages and results.

## Trust and lifecycle

A Python plugin is arbitrary local code. Importing it can execute code
with the gateway user's OS permissions; there is no Python sandbox.
Install only packages you trust and enable them deliberately. The gateway
does not install plugins or load every installed plugin automatically.

The current SDK is synchronous. Handlers should have bounded execution
time and response size. Do not launch shell commands from model-controlled
arguments. Long-running jobs, explicit write approvals and async lifecycle
are planned but are not part of this alpha contract.
