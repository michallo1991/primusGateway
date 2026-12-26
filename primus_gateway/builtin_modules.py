"""Built-in gateway modules wrapping the existing domain adapters.

The adapters themselves (``git_plugin.py``, ``st_headless.py``, MCP clients)
stay unchanged and remain directly usable by third-party launch scripts such
as the World of Primus headless bridge.  These lightweight modules only add
the common metadata, configuration schema and permission declarations.
"""
from .agent_harness import AgentHarnessModule, harness_permissions
from .git_repositories import GitRepositories
from .github import GitHubModule, github_permissions
from .mcp_config import MCPPool
from .modules import Module, ModuleError
from .st_headless import SillyTavernHeadless
from .st_live import SillyTavernLiveModule

BUILTIN_MODULE_NAMES = ("git", "sillytavern", "sillytavern_live", "mcp",
                        "agent_harness", "github")
CONFIGURABLE_BUILTIN_MODULES = frozenset(("git", "sillytavern_live",
                                          "agent_harness", "github"))
MCP_PERMISSIONS = ("process.exec", "network.access", "credential.read")


GIT_REPOSITORY_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "minLength": 1, "maxLength": 4096},
        "allow": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 256},
            "minItems": 1,
            "maxItems": 100,
        },
        "description": {"type": "string", "maxLength": 200},
    },
    "required": ["path", "allow"],
    "additionalProperties": False,
}
GIT_ALLOW_SCHEMA = {
    "type": "array",
    "items": {"type": "string", "minLength": 1, "maxLength": 256},
    "minItems": 1,
    "maxItems": 100,
}


class GitModule(Module):
    name = "git"
    version = "2"
    description = ("Read-only Git tools for explicitly configured repositories "
                   "(legacy single repository or multi-repository aliases).")
    requires = ()
    permissions = ("repository.read", "process.exec")
    config_schema = {
        "type": "object",
        "properties": {
            # Legacy single-repository shape kept for --repo/--allow compatibility.
            "repo": {"type": "string", "minLength": 1, "maxLength": 4096},
            "allow": GIT_ALLOW_SCHEMA,
            # Multi-repository alias shape.
            "repositories": {
                "type": "object",
                "minProperties": 1,
                "maxProperties": 32,
                "additionalProperties": GIT_REPOSITORY_SCHEMA,
            },
        },
        "additionalProperties": False,
    }

    def __init__(self):
        super().__init__()
        self.repositories = None
        self.legacy_single = False

    def configure(self, config):
        super().configure(config)
        self.repositories = None
        self.legacy_single = False
        if "repositories" in config:
            if "repo" in config or "allow" in config:
                raise ValueError("invalid Git module configuration")
            self.repositories = GitRepositories(config["repositories"])
            return
        if not {"repo", "allow"} <= set(config):
            raise ValueError("invalid Git module configuration")
        try:
            self.repositories = GitRepositories({
                "default": {"path": config["repo"], "allow": list(config["allow"])}
            })
        except (OSError, TypeError, ValueError):
            raise ValueError("invalid Git module configuration") from None
        self.legacy_single = True

    def register(self, registry):
        if self.repositories is None:
            raise ModuleError("not_configured")
        if self.legacy_single:
            # Preserve the exact legacy tool names/schemas for --repo/--allow.
            self.repositories["default"].register(registry)
            self.repositories.register(registry, include_content=False, include_head=False)
        else:
            self.repositories.register(registry, include_content=True, include_head=True)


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
