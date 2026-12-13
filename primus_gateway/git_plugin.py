"""Read-only Git adapter. Only explicitly allowed committed text paths are exposed."""
import fnmatch
import os
from pathlib import Path
import re
import subprocess

from .core import ToolError

SHA = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")


class GitPlugin:
    def __init__(self, root, allow):
        self.root = Path(root).resolve(strict=True)
        self.allow = tuple(allow)
        if not self.root.is_dir() or not self.allow:
            raise ValueError("choose a repository and explicit path allowlist")
        if self.git("rev-parse", "--show-toplevel").decode().strip() != str(self.root):
            # Windows Git may return forward slashes.
            if Path(self.git("rev-parse", "--show-toplevel").decode().strip()).resolve() != self.root:
                raise ValueError("repository root required")

    def git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
        try:
            return subprocess.check_output(["git", "-C", str(self.root), *args],
                                           timeout=10, stderr=subprocess.DEVNULL, env=env)
        except (OSError, subprocess.SubprocessError):
            raise ToolError("git_failed") from None

    def head(self, args):
        if args:
            raise ToolError("invalid_request")
        return {"sha": self.git("rev-parse", "--verify", "HEAD").decode().strip()}

    def revision(self, args):
        sha = args.get("sha")
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise ToolError("commit_sha_required")
        # Restrict to the currently exposed commit; no arbitrary object/history access.
        if sha != self.head({})["sha"]:
            raise ToolError("base_changed")
        return sha

    def allowed(self, path):
        parts = path.split("/")
        if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
            return False
        if any(ord(c) < 32 or ord(c) == 127 for c in path) or "\\" in path:
            return False
        name = parts[-1].lower()
        if name in ("id_rsa", "id_ed25519", "credentials.json", "service-account.json") or name.endswith((".pem", ".key", ".p12", ".pfx")):
            return False
        return any(fnmatch.fnmatchcase(path, pattern) for pattern in self.allow)

    def entries(self, sha):
        data = self.git("ls-tree", "-r", "-z", "-l", sha)
        for row in data.split(b"\0"):
            if not row:
                continue
            meta, raw = row.split(b"\t", 1)
            mode, kind, oid, size = meta.split()
            if mode not in (b"100644", b"100755") or kind != b"blob":
                continue
            try:
                path = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if self.allowed(path):
                yield path, oid.decode(), int(size)

    @staticmethod
    def offset(args):
        value = args.get("offset", 0)
        if type(value) is not int or value < 0:
            raise ToolError("invalid_request")
        return value

    def tree(self, args):
        if set(args) - {"sha", "offset"}:
            raise ToolError("invalid_request")
        sha = self.revision(args)
        offset = self.offset(args)
        paths = [path for path, _, _ in self.entries(sha)]
        page = paths[offset:offset+50]
        return {"sha": sha, "paths": page, "next": offset+len(page) if offset+len(page)<len(paths) else None}

    def read(self, args):
        if set(args) - {"sha", "path", "offset"} or not isinstance(args.get("path"), str):
            raise ToolError("invalid_request")
        sha, offset = self.revision(args), self.offset(args)
        path = args["path"]
        if not self.allowed(path):
            raise ToolError("path_denied")
        entry = next((e for e in self.entries(sha) if e[0] == path), None)
        if not entry:
            raise ToolError("path_unavailable")
        _, oid, size = entry
        if size > 1_000_000:
            raise ToolError("file_too_large")
        data = self.git("cat-file", "blob", oid)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError("not_text") from None
        if "\0" in text:
            raise ToolError("not_text")
        page = text[offset:offset+2000]
        return {"sha": sha, "path": path, "text": page,
                "next": offset+len(page) if offset+len(page)<len(text) else None}

    def register(self, registry):
        for name, fn, description, fields, required in [
            ("git.head", self.head, "Get current commit SHA.", {}, []),
            ("git.tree", self.tree, "List allowed committed paths.", {"sha": "string", "offset": "integer"}, ["sha"]),
            ("git.read", self.read, "Read committed UTF-8 text in pages.", {"sha": "string", "path": "string", "offset": "integer"}, ["sha", "path"]),
        ]:
            schema = {"type": "object", "properties": {k: {"type": v} for k,v in fields.items()},
                      "required": required, "additionalProperties": False}
            registry.add(name, fn, description, schema, enabled=True, read_only=True)
