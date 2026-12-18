"""Built-in gateway modules wrapping the existing domain adapters.

The adapters themselves (``git_plugin.py``, ``st_headless.py``, MCP clients)
stay unchanged and remain directly usable by third-party launch scripts such
as the World of Primus headless bridge.  These lightweight modules only add
the common metadata, configuration schema and permission declarations.
"""
from pathlib import Path

from .git_plugin import GitPlugin
from .mcp_config import MCPPool
from .modules import Module, ModuleError
from .st_headless import SillyTavernHeadless

BUILTIN_MODULE_NAMES = ("git", "sillytavern", "mcp")
MCP_PERMISSIONS = ("process.exec", "network.access", "credential.read")


class GitModule(Module):
    name = "git"
    version = "1"
    description = "Read-only Git tools for committed files under an explicit allowlist."
    requires = ()
    permissions = ("repository.read", "process.exec")
    config_schema = {
        "type": "object",
        "properties": {
            "repo": {"type": "string", "minLength": 1, "maxLength": 4096},
            "allow": {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": 256},
                "minItems": 1,
                "maxItems": 100,
            },
        },
        "required": ["repo", "allow"],
        "additionalProperties": False,
    }

    def __init__(self):
        super().__init__()
        self.plugin = None

    def configure(self, config):
        super().configure(config)
        try:
            self.plugin = GitPlugin(Path(config["repo"]), list(config["allow"]))
        except (OSError, ValueError):
            raise ValueError("invalid Git module configuration") from None

    def register(self, registry):
        if self.plugin is None:
            raise ModuleError("not_configured")
        self.plugin.register(registry)


class SillyTavernModule(Module):
    name = "sillytavern"
    version = "1"
    description = "SillyTavern-compatible headless library tools (st.*)."
    requires = ()
    permissions = ("library.read", "library.write")
    config_schema = {
        "type": "object",
        "properties": {
            "library": {"type": "string", "minLength": 1, "maxLength": 4096},
            "chats": {"type": "boolean"},
        },
        "required": ["library"],
        "additionalProperties": False,
    }

    def __init__(self):
        super().__init__()
        self.adapter = None

    def configure(self, config):
        super().configure(config)
        chats = config.get("chats", False)
        self.permissions = (("library.read", "library.write") if chats
                            else ("library.read",))
        try:
            self.adapter = SillyTavernHeadless(config["library"], chats=chats)
        except (OSError, ValueError):
            raise ValueError("invalid SillyTavern module configuration") from None

    def register(self, registry):
        if self.adapter is None:
            raise ModuleError("not_configured")
        self.adapter.register(registry)


def mcp_permissions(servers):
    permissions = []
    if any("command" in server for server in servers):
        permissions.append("process.exec")
    if any("url" in server for server in servers):
        permissions.append("network.access")
    if any("credential_ref" in server for server in servers):
        permissions.append("credential.read")
    return tuple(permissions)


class MCPModule(Module):
    name = "mcp"
    version = "1"
    description = "Read-only tools from explicitly configured trusted MCP servers."
    requires = ()
    permissions = MCP_PERMISSIONS
    config_schema = {
        "type": "object",
        "properties": {
            "servers": {
                "type": "array",
                "items": {"type": "object"},
                "minItems": 1,
                "maxItems": 6,
            },
        },
        "required": ["servers"],
        "additionalProperties": False,
    }

    def __init__(self):
        super().__init__()
        self.pool = None

    def configure(self, config):
        super().configure(config)
        try:
            self.pool = MCPPool(config["servers"])
        except ValueError:
            raise ValueError("invalid MCP module configuration") from None
        self.permissions = mcp_permissions(self.pool.servers)

    def register(self, registry):
        if self.pool is None:
            raise ModuleError("not_configured")
        self.pool.start(registry)

    def close(self):
        if self.pool is not None:
            self.pool.close()


class LegacyPluginModule(Module):
    """Adapter for the original ``primus_gateway.plugins`` entry point contract."""

    version = "0"
    description = "Installed legacy register(registry) plugin."
    requires = ()
    permissions = ("plugin.execute",)
    config_schema = {"type": "object", "properties": {}, "additionalProperties": False}

    def __init__(self, name, entry):
        super().__init__()
        self.name = name
        self.description = "Installed plugin entry point: " + name
        self._entry = entry

    def register(self, registry):
        try:
            register = self._entry.load()
        except Exception:
            raise ModuleError("plugin_load_failed") from None
        if not callable(register):
            raise ModuleError("invalid_plugin")
        register(registry)
