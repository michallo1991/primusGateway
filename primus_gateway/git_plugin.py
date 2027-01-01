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
DEFAULT_TREE_LIMIT = 200
MAX_TREE_LIMIT = 500
DEFAULT_READ_CHARS = 8000
MAX_READ_CHARS = 16000
DEFAULT_LOG_LIMIT = 10
MAX_LOG_LIMIT = 50
DEFAULT_DIFF_CHARS = 8000
MAX_DIFF_CHARS = 16000
DEFAULT_SEARCH_LIMIT = 25
MAX_SEARCH_LIMIT = 50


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
        if not isinstance(path, str) or not path or len(path) > 256:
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

    @staticmethod
    def limit(args, default, maximum):
        value = args.get("limit", default)
        if type(value) is not int or not 1 <= value <= maximum:
            raise ToolError("invalid_arguments")
        return value

    def tree(self, args):
        if set(args) - {"sha", "offset", "limit"}:
            raise ToolError("invalid_arguments")
        sha = self.revision(args)
        offset = self.offset(args)
        limit = self.limit(args, DEFAULT_TREE_LIMIT, MAX_TREE_LIMIT)
        # Keep memory and response size bounded even for very large repositories.
        rows = list(islice(self.entries(sha), offset, offset + limit + 1))
        paths = [path for path, _, _ in rows[:limit]]
        return {"sha": sha, "paths": paths,
                "next": offset + limit if len(rows) > limit else None}

    def read(self, args):
        if (set(args) - {"sha", "path", "offset", "limit"}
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
        limit = self.limit(args, DEFAULT_READ_CHARS, MAX_READ_CHARS)
        page = text[offset:offset + limit]
        return {"sha": sha, "path": path, "text": page,
                "next": offset + len(page) if offset + len(page) < len(text) else None}

    def log(self, args):
        if set(args) - {"sha", "offset", "limit"}:
            raise ToolError("invalid_arguments")
        sha, offset = self.revision(args), self.offset(args)
        limit = self.limit(args, DEFAULT_LOG_LIMIT, MAX_LOG_LIMIT)
        raw = self.git(
            "log", "--no-decorate", "--no-show-signature",
            "--max-count=" + str(limit + 1), "--skip=" + str(offset),
            "--format=%H%x1f%an%x1f%aI%x1f%s", sha,
        ).decode("utf-8", "replace")
        rows = []
        for line in raw.splitlines():
            parts = line.split("\x1f", 3)
            if len(parts) != 4:
                continue
            commit, author, date, subject = parts
            rows.append({"sha": commit, "author": "".join(c for c in author if c.isprintable())[:80],
                         "date": date[:40], "subject": "".join(c for c in subject if c.isprintable())[:160]})
        page = rows[:limit]
        return {"sha": sha, "commits": page,
                "next": offset + len(page) if len(rows) > limit else None}

    def diff(self, args):
        if set(args) - {"sha", "base", "path", "limit"} or not isinstance(args.get("base"), str):
            raise ToolError("invalid_arguments")
        sha = self.revision(args)
        limit = self.limit(args, DEFAULT_DIFF_CHARS, MAX_DIFF_CHARS)
        base = args["base"]
        if not SHA.fullmatch(base):
            raise ToolError("commit_sha_required")
        path = args.get("path")
        if path is not None and (not isinstance(path, str) or not self.allowed(path)):
            raise ToolError("path_denied")
        if base == sha:
            return {"base": base, "sha": sha, "files": 0, "diff": "", "truncated": False}
        merge_base = self.git("merge-base", base, sha).decode().strip()
        if merge_base != base:
            raise ToolError("base_not_ancestor")
        base_files = {entry[0]: entry[2] for entry in self.entries(base)}
        head_files = {entry[0]: entry[2] for entry in self.entries(sha)}
        if path is None:
            paths = sorted(set(base_files) | set(head_files))
            if len(paths) > 50:
                raise ToolError("too_many_paths")
        else:
            paths = [path]
        if not paths:
            return {"base": base, "sha": sha, "files": 0, "diff": "", "truncated": False}
        total_bytes = sum(base_files.get(item, 0) + head_files.get(item, 0) for item in paths)
        if total_bytes > 2_000_000:
            raise ToolError("diff_too_large")
        pathspecs = [":(literal)" + item for item in paths]
        raw = self.git(
            "diff", "--no-ext-diff", "--no-textconv",
            "--no-color", "--no-renames", "--unified=2", base, sha, "--", *pathspecs,
        ).decode("utf-8", "replace")
        return {"base": base, "sha": sha, "files": len(paths),
                "diff": raw[:limit], "truncated": len(raw) > limit}

    def search(self, args):
        if set(args) - {"sha", "query", "offset", "limit"} or not isinstance(args.get("query"), str):
            raise ToolError("invalid_arguments")
        sha, offset = self.revision(args), self.offset(args)
        limit = self.limit(args, DEFAULT_SEARCH_LIMIT, MAX_SEARCH_LIMIT)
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
                                    "text": line[:160]})
                    if len(matches) > offset + limit:
                        break
            if len(matches) > offset + limit:
                break
        page = matches[offset:offset + limit]
        more = len(matches) > offset + limit
        return {"sha": sha, "query": query, "matches": page,
                "next": offset + len(page) if more else None,
                "truncated": truncated, "skipped_files": skipped_files}

    def register(self, registry):
        definitions = [
            ("git.head", self.head, "Get current commit SHA.", {}, []),
            ("git.tree", self.tree, "List allowed committed paths.",
             {"sha": "string", "offset": "integer", "limit": "integer"}, ["sha"]),
            ("git.read", self.read, "Read committed UTF-8 text in pages.",
             {"sha": "string", "path": "string", "offset": "integer", "limit": "integer"}, ["sha", "path"]),
            ("git.search", self.search, "Search allowed committed text files.",
             {"sha": "string", "query": "string", "offset": "integer", "limit": "integer"}, ["sha", "query"]),
            ("git.log", self.log, "Read recent commit summaries from the current branch.",
             {"sha": "string", "offset": "integer", "limit": "integer"}, ["sha"]),
            ("git.diff", self.diff, "Compare the current commit with an ancestor, limited to allowed paths.",
             {"sha": "string", "base": "string", "path": "string", "limit": "integer"}, ["sha", "base"]),
        ]
        for name, fn, description, fields, required in definitions:
            schema = {
                "type": "object",
                "properties": {key: {"type": kind} for key, kind in fields.items()},
                "required": required,
                "additionalProperties": False,
            }
            registry.add(name, fn, description, schema, enabled=True, read_only=True)
