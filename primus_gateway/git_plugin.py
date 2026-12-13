"""Read-only Git adapter. Only explicitly allowed committed text paths are exposed."""
import fnmatch
from itertools import islice
import os
from pathlib import Path
import re
import subprocess

from .core import ToolError

SHA = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
MAX_OFFSET = 100000


class GitPlugin:
    def __init__(self, root, allow):
        self.root = Path(root).resolve(strict=True)
        self.allow = tuple(allow)
        if (not self.root.is_dir() or not self.allow or len(self.allow) > 100
                or any(not isinstance(p, str) or not p or len(p) > 256
                       or p.startswith(("/", "\\")) or ".." in p.split("/")
                       or any(ord(c) < 32 for c in p) for p in self.allow)):
            raise ValueError("choose a repository and explicit safe path allowlist")
        top = Path(self.git("rev-parse", "--show-toplevel").decode().strip()).resolve()
        if top != self.root:
            raise ValueError("repository root required")

    def git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(
            GIT_OPTIONAL_LOCKS="0",
            GIT_TERMINAL_PROMPT="0",
            GIT_NO_REPLACE_OBJECTS="1",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
        )
        try:
            return subprocess.check_output(
                ["git", "-C", str(self.root), *args],
                timeout=15, stderr=subprocess.DEVNULL, env=env,
            )
        except (OSError, subprocess.SubprocessError):
            raise ToolError("git_failed") from None

    def head(self, args):
        if args:
            raise ToolError("invalid_arguments")
        return {"sha": self.git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()}

    def revision(self, args):
        sha = args.get("sha")
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise ToolError("commit_sha_required")
        if sha != self.head({})["sha"]:
            raise ToolError("base_changed")
        return sha

    def allowed(self, path):
        if not isinstance(path, str) or not path or len(path) > 1024:
            return False
        parts = path.split("/")
        if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
            return False
        if any(ord(c) < 32 or ord(c) == 127 for c in path) or "\\" in path:
            return False
        name = parts[-1].lower()
        if (name in ("id_rsa", "id_ed25519", "credentials.json",
                     "service-account.json", "client_secret.json")
                or name.endswith((".pem", ".key", ".p12", ".pfx"))):
            return False
        return any(fnmatch.fnmatchcase(path, pattern) for pattern in self.allow)

    def entries(self, sha):
        data = self.git("ls-tree", "-r", "-z", "-l", sha)
        for row in data.split(b"\0"):
            if not row:
                continue
            meta, raw = row.split(b"\t", 1)
            mode, kind, oid, size = meta.split()
            # Symlinks, submodules and non-blob entries are deliberately omitted.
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
        if type(value) is not int or not 0 <= value <= MAX_OFFSET:
            raise ToolError("invalid_arguments")
        return value

    def tree(self, args):
        if set(args) - {"sha", "offset"}:
            raise ToolError("invalid_arguments")
        sha = self.revision(args)
        offset = self.offset(args)
        # Keep memory and response size bounded even for very large repositories.
        rows = list(islice(self.entries(sha), offset, offset + 26))
        paths = [path for path, _, _ in rows[:25]]
        return {"sha": sha, "paths": paths,
                "next": offset + 25 if len(rows) > 25 else None}

    def read(self, args):
        if (set(args) - {"sha", "path", "offset"}
                or not isinstance(args.get("path"), str)):
            raise ToolError("invalid_arguments")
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
        page = text[offset:offset + 2000]
        return {"sha": sha, "path": path, "text": page,
                "next": offset + len(page) if offset + len(page) < len(text) else None}

    def search(self, args):
        if set(args) - {"sha", "query", "offset"} or not isinstance(args.get("query"), str):
            raise ToolError("invalid_arguments")
        sha, offset = self.revision(args), self.offset(args)
        query = args["query"].strip().casefold()
        if not query or len(query) > 200:
            raise ToolError("invalid_arguments")
        matches = []
        skipped_files = 0
        scanned_bytes = 0
        truncated = False
        for index, (path, oid, size) in enumerate(self.entries(sha)):
            if index >= 500 or scanned_bytes >= 20_000_000:
                truncated = True
                break
            if size > 250_000:
                skipped_files += 1
                continue
            data = self.git("cat-file", "blob", oid)
            scanned_bytes += len(data)
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                skipped_files += 1
                continue
            if "\0" in text:
                skipped_files += 1
                continue
            for line_number, line in enumerate(text.splitlines(), 1):
                if query in line.casefold():
                    matches.append({"path": path, "line": line_number,
                                    "text": line[:240]})
                    if len(matches) > offset + 20:
                        break
            if len(matches) > offset + 20:
                break
        page = matches[offset:offset + 20]
        more = len(matches) > offset + 20
        return {"sha": sha, "query": query, "matches": page,
                "next": offset + len(page) if more else None,
                "truncated": truncated, "skipped_files": skipped_files}

    def register(self, registry):
        definitions = [
            ("git.head", self.head, "Get current commit SHA.", {}, []),
            ("git.tree", self.tree, "List allowed committed paths.",
             {"sha": "string", "offset": "integer"}, ["sha"]),
            ("git.read", self.read, "Read committed UTF-8 text in pages.",
             {"sha": "string", "path": "string", "offset": "integer"}, ["sha", "path"]),
            ("git.search", self.search, "Search allowed committed text files.",
             {"sha": "string", "query": "string", "offset": "integer"}, ["sha", "query"]),
        ]
        for name, fn, description, fields, required in definitions:
            schema = {
                "type": "object",
                "properties": {key: {"type": kind} for key, kind in fields.items()},
                "required": required,
                "additionalProperties": False,
            }
            registry.add(name, fn, description, schema, enabled=True, read_only=True)
