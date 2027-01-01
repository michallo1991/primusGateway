"""Local desktop profiles. Store paths and explicit permissions, never tokens."""
import hashlib
import json
import re
from pathlib import Path
import tempfile
import os

from .google_docs import document_id
from .google_sheets import spreadsheet_id
from .storage import ensure_private_directory
from .policy import validate_policy
from .mcp_config import combined_servers
from . import paths

NAME = re.compile(r"[A-Za-z0-9_-]{1,48}")
ROOT = paths.desktop()
DEFAULT = dict(name="", transport="sheets", mailbox="", auth="oauth",
               credential="", repo="", allow=[], plugins=[], mcp_command="",
               mcp_args=[], mcp_name="local", compact=False, idle_fast=False, tool_policy=None, mcp_servers=[],
               worktree="")


def validate_profile(value, *, creating=False):
    if (not isinstance(value, dict) or set(value) - set(DEFAULT)
            or (set(DEFAULT) - {"tool_policy", "mcp_servers", "worktree"}) - set(value)):
        raise ValueError("invalid profile fields")
    p = dict(DEFAULT, **value)
    p["tool_policy"] = validate_policy(p["tool_policy"])
    for key in ("name", "transport", "mailbox", "auth", "credential", "repo", "worktree", "mcp_command", "mcp_name"):
        if not isinstance(p[key], str) or "\0" in p[key] or len(p[key]) > 4096:
            raise ValueError("invalid profile field: " + key)
        p[key] = p[key].strip()
    if not NAME.fullmatch(p["name"]):
        raise ValueError("profile name: 1–48 letters, digits, underscores or hyphens")
    p["name"] = p["name"].lower()
    if re.fullmatch(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])", p["name"]):
        raise ValueError("reserved profile name")
    if p["transport"] not in ("sheets", "docs") or p["auth"] not in ("oauth", "service"):
        raise ValueError("invalid transport or authentication")
    if creating:
        if p["transport"] != "sheets" or p["auth"] != "oauth" or p["mailbox"]:
            raise ValueError("new mailbox requires Sheets, OAuth and an empty mailbox field")
    else:
        p["mailbox"] = (spreadsheet_id if p["transport"] == "sheets" else document_id)(p["mailbox"])
    for key in ("allow", "plugins", "mcp_args"):
        if (not isinstance(p[key], list) or len(p[key]) > 100 or
                any(not isinstance(item, str) or not item or "\0" in item or len(item) > 4096 for item in p[key])):
            raise ValueError("invalid list: " + key)
    if len(set(p["plugins"])) != len(p["plugins"]):
        raise ValueError("duplicate plugin")
    if any(not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name) for name in p["plugins"]):
        raise ValueError("invalid plugin name")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", p["mcp_name"]):
        raise ValueError("invalid MCP label")
    servers = combined_servers(p["mcp_command"], p["mcp_args"], p["mcp_name"], p["mcp_servers"])
    p["mcp_servers"] = servers[1:] if p["mcp_command"] else servers
    for key in ("compact", "idle_fast"):
        if type(p[key]) is not bool:
            raise ValueError("invalid tuning option")
    if p["transport"] != "sheets" and (p["compact"] or p["idle_fast"]):
        raise ValueError("tuning options require Sheets")
    if bool(p["repo"]) != bool(p["allow"]):
        raise ValueError("Git requires a repository and explicit allowed paths")
    if p["repo"]:
        repo = Path(p["repo"]).expanduser().resolve(strict=True)
        if not repo.is_dir():
            raise ValueError("repository must be a directory")
        p["repo"] = str(repo)
        if ROOT.resolve().is_relative_to(repo):
            raise ValueError("desktop storage must remain outside the exposed repository")
    if p["worktree"]:
        # Existence is checked when the worker starts: a removed worktree must
        # not make every saved profile unreadable.
        worktree = Path(p["worktree"]).expanduser()
        if not p["repo"] or not worktree.is_absolute():
            raise ValueError("a worktree requires a Git repository and an absolute folder")
        worktree = worktree.resolve()
        if ROOT.resolve().is_relative_to(worktree):
            raise ValueError("desktop storage must remain outside the exposed worktree")
        p["worktree"] = str(worktree)
    if not p["credential"]:
        raise ValueError("select a local Google credential JSON file")
    credential = Path(p["credential"]).expanduser().resolve(strict=True)
    if (not credential.is_file()
            or any(p[key] and credential.is_relative_to(Path(p[key])) for key in ("repo", "worktree"))):
        raise ValueError("keep credentials outside the exposed repository")
    p["credential"] = str(credential)
    return p


def permission_key(p):
    # Tuning and display name do not change exposed capabilities.
    fields = [p["repo"], sorted(p["allow"]), sorted(p["plugins"]),
              p["mcp_command"], p["mcp_args"], p["mcp_name"], p["auth"], p["credential"]]
    if p.get("mcp_servers"):
        fields.append({"mcp_servers": p["mcp_servers"]})
    if p.get("worktree"):
        fields.append({"worktree": p["worktree"]})
    if p.get("tool_policy") is not None:
        fields.append({"tool_policy": p["tool_policy"]})
    return hashlib.sha256(json.dumps(fields, ensure_ascii=True, sort_keys=True).encode()).hexdigest()


class Profiles:
    def __init__(self, root=ROOT):
        self.root = Path(root)
        ensure_private_directory(self.root)

    def list(self):
        return sorted(path.stem for path in self.root.glob("*.json") if NAME.fullmatch(path.stem))

    def load(self, name):
        if not NAME.fullmatch(name):
            raise ValueError("invalid profile name")
        return validate_profile(json.loads((self.root / (name + ".json")).read_text(encoding="utf-8")))

    def save(self, value):
        p = validate_profile(value)
        if any(p[key] and self.root.resolve().is_relative_to(Path(p[key])) for key in ("repo", "worktree")):
            raise ValueError("profile storage must remain outside the exposed repository")
        # Bind a mailbox to one profile and one set of permissions. Reusing an
        # old mailbox with changed permissions can replay stale queued requests.
        for name in self.list():
            old = self.load(name)
            if (old["transport"], old["mailbox"]) == (p["transport"], p["mailbox"]):
                if old["name"] != p["name"] or permission_key(old) != permission_key(p):
                    raise ValueError("use a fresh mailbox for a new profile or permission change")
            if name == p["name"] and (old["transport"], old["mailbox"]) != (p["transport"], p["mailbox"]):
                raise ValueError("use a new profile name for a new mailbox")
        destination = self.root / (p["name"] + ".json")
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".profile-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(p, file, ensure_ascii=False, indent=2)
            os.replace(tmp, destination)
        finally:
            Path(tmp).unlink(missing_ok=True)
        return p

    def runtime(self, name):
        if not NAME.fullmatch(name):
            raise ValueError("invalid profile name")
        folder = self.root / "runtime" / name
        ensure_private_directory(folder)
        return folder


def command_args(profile, folder, *, creating=False):
    p = validate_profile(profile, creating=creating)
    args = ["--database", str(folder / "rpc.sqlite3")]
    if creating:
        args += ["--create-sheets", "Primus Gateway — " + p["name"], "--once"]
    else:
        args += ["--sheets" if p["transport"] == "sheets" else "--document", p["mailbox"]]
    args += ["--oauth-client" if p["auth"] == "oauth" else "--key", p["credential"]]
    if p["auth"] == "oauth":
        # Separate token for each profile and transport; creation/restart share it.
        args += ["--token-file", str(folder / ("token-" + p["transport"] + ".json"))]
    from .tool_inventory import adapter_args
    args += adapter_args(p)
    if p["tool_policy"] is not None:
        args += ["--tool-policy=" + json.dumps(p["tool_policy"], ensure_ascii=True, sort_keys=True, separators=(",", ":"))]
        if "ask" in p["tool_policy"].values():
            args.append("--local-approval")
    if p["transport"] == "sheets":
        # Compact Unicode cells are the CLI default; the profile flag opts in
        # or out explicitly so saved profiles keep their original behavior.
        args.append("--compact-sheets" if p["compact"] else "--ascii-sheets")
    if p["idle_fast"]:
        args.append("--idle-fast-sheets")
    return args
