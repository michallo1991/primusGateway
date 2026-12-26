"""Local tool inventory and desktop policy editing without Tk dependencies."""
import json
from .mcp_config import combined_servers
from .policy import TOOL, MODES, validate_policy

MAX_TOOLS = 500


def inventory(registry):
    return [{"name": name, "eligible": bool(entry[2]),
             "permission": registry.permission(name)}
            for name, entry in sorted(registry.tools.items())]


def parse_inventory(raw):
    rows = json.loads(raw)
    if not isinstance(rows, list) or len(rows) > MAX_TOOLS:
        raise ValueError("invalid or oversized tool inventory")
    found = {}
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"name", "eligible", "permission"}
                or not isinstance(row["name"], str) or len(row["name"]) > 200
                or not TOOL.fullmatch(row["name"]) or row["name"] in found
                or type(row["eligible"]) is not bool
                or not isinstance(row["permission"], str) or row["permission"] not in MODES
                or (not row["eligible"] and row["permission"] != "deny")):
            raise ValueError("invalid tool inventory row")
        found[row["name"]] = row["eligible"]
    return found


def adapter_args(profile):
    """Same adapter arguments for inspection and execution; no auth or mailbox."""
    args = []
    if bool(profile["repo"]) != bool(profile["allow"]):
        raise ValueError("Git requires a repository and explicit allowed paths")
    if profile["repo"]:
        args += ["--repo", profile["repo"]]
        args += ["--allow=" + pattern for pattern in profile["allow"]]
        if profile.get("worktree"):
            args.append("--worktree=" + profile["worktree"])
    args += ["--plugin=" + name for name in profile["plugins"]]
    servers = combined_servers(profile["mcp_command"], profile["mcp_args"], profile["mcp_name"], profile.get("mcp_servers", []))
    if profile["mcp_command"]:
        args += ["--mcp-command", profile["mcp_command"], "--mcp-name", profile["mcp_name"]]
        args += ["--mcp-arg=" + item for item in profile["mcp_args"]]
    for server in (servers[1:] if profile["mcp_command"] else servers):
        args.append("--mcp-server=" + json.dumps(server, ensure_ascii=True, sort_keys=True, separators=(",", ":")))
    return args


class PolicyEditor:
    def __init__(self, policy=None):
        self.policy = validate_policy(policy)
        self.found = {}
        self.source = None

    def scan(self, raw, source):
        # Parse fully before replacing a prior successful inventory.
        self.found = parse_inventory(raw)
        self.source = tuple(source)

    def rows(self):
        names = set(self.found) | set(self.policy or {})
        return [(name,
                 "available" if self.found.get(name) else
                 "blocked" if name in self.found else "not discovered",
                 ("allow" if self.policy is None else self.policy.get(name, "deny"))
                 if self.found.get(name) else "deny",
                 (self.policy or {}).get(name, "—"))
                for name in sorted(names)]

    def restrict(self):
        if self.policy is None:
            self.policy = {}

    def set_mode(self, name, mode, source):
        if self.policy is None:
            raise ValueError("enable explicit policy first")
        if not isinstance(mode, str) or mode not in MODES:
            raise ValueError("invalid permission")
        if name not in self.found and name not in self.policy:
            raise ValueError("unknown tool")
        if mode != "deny" and (tuple(source) != self.source or not self.found.get(name)):
            raise ValueError("refresh discovery for the current adapters before granting access")
        updated = dict(self.policy)
        if mode == "deny":
            updated.pop(name, None)  # implicit deny; also remove stale grants
        else:
            updated[name] = mode
        self.policy = validate_policy(updated)
