"""Validated local MCP server configurations. No import executes a command."""
import json
import re
from .core import unique

MAX_SERVERS = 6
NAME = re.compile(r"[A-Za-z0-9_-]{1,32}")


def namespace(name):
    safe = re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_")
    return safe if safe and safe[0].isalpha() else "x_" + safe


def validate_servers(value):
    if not isinstance(value, list) or len(value) > MAX_SERVERS:
        raise ValueError("configure at most six MCP servers")
    seen, result = set(), []
    for server in value:
        if not isinstance(server, dict):
            raise ValueError("invalid MCP server")
        name = server.get("name")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError("invalid MCP server name")
        if set(server) in ({"name", "url"}, {"name", "url", "credential_ref"}):
            from .mcp_http import endpoint
            endpoint(server["url"])
            candidate = dict(name=name, url=server["url"])
            if "credential_ref" in server:
                from .mcp_secrets import account
                account(name, server["url"], server["credential_ref"])
                candidate["credential_ref"] = server["credential_ref"]
        elif set(server) == {"name", "command", "args"}:
            command, args = server["command"], server["args"]
            if (not isinstance(command, str) or not command.strip() or len(command) > 4096
                    or "\0" in command or "\n" in command or "\r" in command
                    or not isinstance(args, list) or len(args) > 100
                    or any(not isinstance(arg, str) or not arg or len(arg) > 4096 or "\0" in arg for arg in args)):
                raise ValueError("invalid MCP executable or argument list")
            candidate = dict(name=name, command=command, args=list(args))
        else:
            raise ValueError("MCP server requires name and URL or command and args")
        label = namespace(name)
        if label in seen:
            raise ValueError("duplicate or colliding MCP server label")
        seen.add(label)
        result.append(candidate)
    if len(json.dumps(result, ensure_ascii=True)) > 12000:
        raise ValueError("MCP configuration too large for portable command-line use")
    return result


def combined_servers(command="", args=None, name="local", extras=None):
    if args and not command:
        raise ValueError("MCP arguments require an executable")
    primary = [dict(name=name, command=command, args=args or [])] if command else []
    return validate_servers(primary + validate_servers([] if extras is None else extras))


def parse_server(raw):
    if len(raw) > 12000:
        raise ValueError("MCP configuration too large")
    return validate_servers([json.loads(raw, object_pairs_hook=unique)])[0]


def import_config(raw):
    """Recognize common mcpServers/servers JSON, without copying secrets/settings."""
    if len(raw) > 256000:
        raise ValueError("MCP import file too large")
    value = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(value, dict) or len(set(value) & {"mcpServers", "servers"}) != 1:
        raise ValueError("expected an mcpServers or servers JSON object")
    entries = value.get("mcpServers", value.get("servers"))
    if not isinstance(entries, dict) or len(entries) > 100:
        raise ValueError("invalid MCP server collection")
    accepted, skipped = [], []
    for name, spec in entries.items():
        # Never copy auth, environment, cwd or provider-specific fields.
        if not isinstance(spec, dict):
            skipped.append(name)
            continue
        try:
            if set(spec) <= {"type", "url"} and spec.get("type") in ("http", "streamable-http"):
                candidate = validate_servers([dict(name=name, url=spec.get("url"))])[0]
            elif (set(spec) <= {"command", "args", "type", "env"}
                    and spec.get("type", "stdio") == "stdio" and not spec.get("env")
                    and isinstance(spec.get("env", {}), dict)):
                candidate = validate_servers([dict(name=name, command=spec.get("command"),
                                                   args=spec.get("args", []))])[0]
            else:
                raise ValueError("unsupported server configuration")
        except ValueError:
            skipped.append(name)
            continue
        accepted.append(candidate)
    return validate_servers(accepted), skipped


class MCPPool:
    """All-or-nothing startup. Close every started client on failure."""
    def __init__(self, servers, factory=None, http_factory=None, credential_store=None):
        from .mcp import MCPStdioClient
        from .mcp_http import MCPHttpClient
        self.servers = validate_servers(servers)
        self.factory = factory or MCPStdioClient
        self.http_factory = http_factory or MCPHttpClient
        self.clients = []
        self.credential_store = credential_store

    def start(self, registry):
        if self.clients:
            raise RuntimeError("MCP pool already started")
        original = dict(registry.tools)
        try:
            # Preflight all references before starting any adapters. No token
            # is passed to the subprocess environment or argument list.
            tokens = {}
            if any("credential_ref" in server for server in self.servers):
                from .mcp_secrets import CredentialStore
                store = self.credential_store if self.credential_store is not None else CredentialStore()
                for server in self.servers:
                    if "credential_ref" in server:
                        tokens[server["name"]] = store.get(server["name"], server["url"], server["credential_ref"])
            for server in self.servers:
                if "url" in server:
                    options = {"bearer": tokens[server["name"]]} if server["name"] in tokens else {}
                    client = self.http_factory(server["url"], name=server["name"], **options)
                else:
                    client = self.factory([server["command"], *server["args"]], name=server["name"])
                self.clients.append(client)
                client.start()
                client.register(registry)
            return self
        except BaseException:
            registry.tools.clear()
            registry.tools.update(original)
            self.close()
            raise

    def close(self):
        clients, self.clients = self.clients, []
        for client in reversed(clients):
            try:
                client.close()
            except Exception:
                pass
