"""Multi-repository, read-only Git adapter built on the existing GitPlugin.

The original single-repository ``GitPlugin`` remains unchanged and is still
used for the legacy ``--repo/--allow`` tool set.  ``GitRepository`` extends it
with additional read-only views (status, file listing, specific revisions,
refs, paginated diffs) while reusing its safe Git invocation environment,
path allowlist and committed-blob enumeration (which omits symlinks and
submodules).  ``GitRepositories`` maps operator-chosen aliases to these
repositories; models only ever pass an alias, never a filesystem path.
"""
import re
from pathlib import Path

from .core import ToolError
from .git_plugin import SHA, GitPlugin

ALIAS = re.compile(r"[a-z][a-z0-9_-]{0,31}")
REVISION = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}")
MAX_REPOS = 32
MAX_OFFSET = 100000
MAX_FILE_BYTES = 2_000_000
DEFAULT_READ_CHARS = 3000
MAX_READ_CHARS = 4000
MAX_READ_OFFSET = 2_000_000
DEFAULT_LIST_LIMIT = 25
MAX_LIST_LIMIT = 50
MAX_LIST_SCAN = 20000
DEFAULT_STATUS_LIMIT = 25
MAX_STATUS_LIMIT = 50
MAX_STATUS_SCAN = 2000
DEFAULT_SEARCH_LIMIT = 8
MAX_SEARCH_LIMIT = 20
MAX_SEARCH_FILES = 500
MAX_SEARCH_BYTES = 20_000_000
MAX_SEARCH_FILE_BYTES = 250_000
MAX_SEARCH_OFFSET = 10000
DEFAULT_LOG_LIMIT = 10
MAX_LOG_LIMIT = 20
DEFAULT_REF_LIMIT = 25
MAX_REF_LIMIT = 50
DEFAULT_DIFF_CHARS = 3000
MAX_DIFF_CHARS = 4000
MAX_DIFF_OFFSET = 1_000_000
MAX_DIFF_PATHS = 50
MAX_DIFF_SOURCE_BYTES = 2_000_000


def _int_arg(args, key, default, minimum, maximum):
    value = args.get(key, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ToolError("invalid_arguments")
    return value


def _clean_text(value, limit):
    return "".join(c for c in value if c.isprintable())[:limit]


def _safe_path(path, *, allow_empty=False):
    if not isinstance(path, str):
        return None
    if path == "":
        return "" if allow_empty else None
    if (len(path) > 256 or "\\" in path or "\0" in path
            or any(ord(c) < 32 or ord(c) == 127 for c in path)):
        return None
    parts = path.split("/")
    if any(part in ("", ".", "..") or part.startswith(".") for part in parts):
        return None
    return path


def _under_prefix(path, prefix):
    if not prefix:
        return True
    return path == prefix or path.startswith(prefix + "/")


def _changed_state(xy):
    if xy == "??":
        return "untracked"
    if "U" in xy or xy in ("AA", "DD"):
        return "unmerged"
    if "D" in xy:
        return "deleted"
    if "A" in xy:
        return "added"
    if "R" in xy:
        return "renamed"
    if "C" in xy:
        return "copied"
    if "M" in xy or "T" in xy:
        return "modified"
    return "changed"


class GitRepository(GitPlugin):
    """One allowlisted repository; extends GitPlugin without replacing it."""

    def __init__(self, alias, root, allow, description=""):
        super().__init__(root, allow)
        self.alias = alias
        self.description = description

    def _try_git(self, *args):
        try:
            return self.git(*args)
        except ToolError:
            return None

    def head_sha(self):
        try:
            return self.head({})["sha"]
        except ToolError:
            raise ToolError("head_unavailable") from None

    def resolve_revision(self, revision):
        if (not isinstance(revision, str) or not REVISION.fullmatch(revision)
                or ".." in revision or "//" in revision or revision.endswith("/")
                or "@{" in revision or "\\" in revision):
            raise ToolError("invalid_revision")
        try:
            raw = self.git("rev-parse", "--verify", "--quiet", revision + "^{commit}")
        except ToolError:
            raise ToolError("revision_unavailable") from None
        sha = raw.decode("ascii", "ignore").strip()
        if not SHA.fullmatch(sha):
            raise ToolError("revision_unavailable")
        return sha

    def branch_info(self):
        head = None
        try:
            head = self.head_sha()
        except ToolError:
            head = None
        branch_bytes = self._try_git("symbolic-ref", "--quiet", "--short", "HEAD")
        if branch_bytes is not None:
            branch = _clean_text(branch_bytes.decode("utf-8", "replace").strip(), 200)
            return branch or None, False, head
        return None, head is not None, head

    def status_view(self, offset, limit):
        raw = self.git("status", "--porcelain=v1", "-z",
                       "--untracked-files=all", "--no-renames")
        entries = []
        truncated = False
        for record in raw.split(b"\0"):
            if not record:
                continue
            if len(entries) >= MAX_STATUS_SCAN:
                truncated = True
                break
            if len(record) < 4:
                continue
            xy = record[:2].decode("ascii", "ignore")
            try:
                path = record[3:].decode("utf-8")
            except UnicodeDecodeError:
                continue
            if not self.allowed(path):
                continue
            entries.append({
                "path": path,
                "state": _changed_state(xy),
                "index": xy[0],
                "worktree": xy[1],
            })
        entries.sort(key=lambda item: item["path"])
        total = len(entries)
        page = entries[offset:offset + limit]
        counts = {}
        for item in entries:
            counts[item["state"]] = counts.get(item["state"], 0) + 1
        branch, detached, head = self.branch_info()
        return {
            "repo": self.alias,
            "branch": branch,
            "detached": detached,
            "head": head,
            "clean": total == 0,
            "counts": counts,
            "entries": page,
            "total": total,
            "offset": offset,
            "next": offset + len(page) if offset + len(page) < total else None,
            "truncated": truncated,
        }

    def read_blob(self, sha, path, offset, limit):
        if not self.allowed(path):
            raise ToolError("path_denied")
        entry = next((item for item in self.entries(sha) if item[0] == path), None)
        if not entry:
            raise ToolError("path_unavailable")
        _, oid, size = entry
        if size > MAX_FILE_BYTES:
            raise ToolError("file_too_large")
        data = self.git("cat-file", "blob", oid)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError("not_text") from None
        if "\0" in text:
            raise ToolError("not_text")
        page = text[offset:offset + limit]
        next_offset = offset + len(page) if offset + len(page) < len(text) else None
        return {
            "sha": sha,
            "path": path,
            "size": size,
            "offset": offset,
            "text": page,
            "next": next_offset,
            "truncated": next_offset is not None,
        }

    def files_view(self, sha, revision, path, recursive, offset, limit):
        unsigned = _safe_path(path, allow_empty=True)
        if unsigned is None:
            raise ToolError("path_denied")
        prefix = unsigned
        prefix_parts = prefix.split("/") if prefix else []
        visible = {}
        scanned = 0
        truncated = False
        for entry_path, _oid, size in self.entries(sha):
            if scanned >= MAX_LIST_SCAN:
                truncated = True
                break
            scanned += 1
            if prefix:
                if entry_path == prefix:
                    rel_parts = []
                elif entry_path.startswith(prefix + "/"):
                    rel_parts = entry_path[len(prefix) + 1:].split("/")
                else:
                    continue
            else:
                rel_parts = entry_path.split("/")
            if not rel_parts:
                visible[entry_path] = {"path": entry_path, "type": "file", "size": size}
                continue
            if recursive:
                visible[entry_path] = {"path": entry_path, "type": "file", "size": size}
                for index in range(1, len(rel_parts)):
                    directory = "/".join(prefix_parts + rel_parts[:index])
                    visible[directory] = {"path": directory, "type": "dir"}
            elif len(rel_parts) == 1:
                visible[entry_path] = {"path": entry_path, "type": "file", "size": size}
            else:
                directory = "/".join(prefix_parts + [rel_parts[0]])
                visible[directory] = {"path": directory, "type": "dir"}
        rows = [visible[key] for key in sorted(visible)]
        total = len(rows)
        page = rows[offset:offset + limit]
        return {
            "repo": self.alias,
            "revision": revision,
            "sha": sha,
            "path": prefix,
            "recursive": recursive,
            "entries": page,
            "total": total,
            "offset": offset,
            "next": offset + len(page) if offset + len(page) < total else None,
            "truncated": truncated,
        }

    def search_view(self, sha, revision, query, path, offset, limit):
        unsigned = _safe_path(path, allow_empty=True)
        if unsigned is None:
            raise ToolError("path_denied")
        prefix = unsigned
        normalized = query.strip().casefold()
        if not normalized or len(normalized) > 200:
            raise ToolError("invalid_arguments")
        matches = []
        skipped_files = 0
        scanned_files = 0
        scanned_bytes = 0
        truncated = False
        for entry_path, oid, size in self.entries(sha):
            if not _under_prefix(entry_path, prefix):
                continue
            if scanned_files >= MAX_SEARCH_FILES or scanned_bytes >= MAX_SEARCH_BYTES:
                truncated = True
                break
            if size > MAX_SEARCH_FILE_BYTES:
                skipped_files += 1
                continue
            data = self.git("cat-file", "blob", oid)
            scanned_files += 1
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
                if normalized in line.casefold():
                    matches.append({"path": entry_path, "line": line_number,
                                    "text": line[:160]})
                    if len(matches) > offset + limit:
                        break
            if len(matches) > offset + limit:
                break
        page = matches[offset:offset + limit]
        more = len(matches) > offset + limit
        return {
            "repo": self.alias,
            "revision": revision,
            "sha": sha,
            "query": normalized,
            "matches": page,
            "offset": offset,
            "next": offset + len(page) if more else None,
            "truncated": truncated,
            "skipped_files": skipped_files,
            "scanned_files": scanned_files,
        }

    def log_view(self, sha, revision, offset, limit):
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
            rows.append({
                "sha": commit,
                "author": _clean_text(author, 80),
                "date": date[:40],
                "subject": _clean_text(subject, 160),
            })
        page = rows[:limit]
        return {
            "repo": self.alias,
            "revision": revision,
            "sha": sha,
            "commits": page,
            "offset": offset,
            "next": offset + len(page) if len(rows) > limit else None,
        }

    def diff_view(self, base, head, revision, path, offset, limit):
        if path is not None:
            if not isinstance(path, str) or not self.allowed(path):
                raise ToolError("path_denied")
        if base == head:
            return {
                "repo": self.alias, "base": base, "sha": head, "revision": revision,
                "path": path, "files": 0, "offset": offset, "diff": "",
                "next": None, "truncated": False,
            }
        merge_base = self.git("merge-base", base, head).decode().strip()
        if merge_base != base:
            raise ToolError("base_not_ancestor")
        base_files = {entry[0]: entry[2] for entry in self.entries(base)}
        head_files = {entry[0]: entry[2] for entry in self.entries(head)}
        if path is None:
            paths = sorted(set(base_files) | set(head_files))
            if len(paths) > MAX_DIFF_PATHS:
                raise ToolError("too_many_paths")
        else:
            paths = [path]
        if not paths:
            return {
                "repo": self.alias, "base": base, "sha": head, "revision": revision,
                "path": path, "files": 0, "offset": offset, "diff": "",
                "next": None, "truncated": False,
            }
        total_bytes = sum(base_files.get(item, 0) + head_files.get(item, 0)
                          for item in paths)
        if total_bytes > MAX_DIFF_SOURCE_BYTES:
            raise ToolError("diff_too_large")
        pathspecs = [":(literal)" + item for item in paths]
        raw = self.git(
            "diff", "--no-ext-diff", "--no-textconv",
            "--no-color", "--no-renames", "--unified=2", base, head, "--", *pathspecs,
        ).decode("utf-8", "replace")
        page = raw[offset:offset + limit]
        next_offset = offset + len(page) if offset + len(page) < len(raw) else None
        return {
            "repo": self.alias,
            "base": base,
            "sha": head,
            "revision": revision,
            "path": path,
            "files": len(paths),
            "offset": offset,
            "diff": page,
            "next": next_offset,
            "truncated": next_offset is not None,
        }

    def refs_view(self, prefix, key, offset, limit):
        raw = self.git(
            "for-each-ref",
            "--format=%(refname:short)\x1f%(objectname)\x1f%(objecttype)",
            prefix,
        ).decode("utf-8", "replace")
        rows = []
        for line in raw.splitlines():
            parts = line.split("\x1f")
            if len(parts) != 3:
                continue
            name = _clean_text(parts[0], 200)
            sha = parts[1].strip()
            kind = _clean_text(parts[2], 20)
            if not name or not SHA.fullmatch(sha):
                continue
            rows.append({"name": name, "sha": sha, "type": kind})
        total = len(rows)
        page = rows[offset:offset + limit]
        return {
            "repo": self.alias,
            key: page,
            "total": total,
            "offset": offset,
            "next": offset + len(page) if offset + len(page) < total else None,
        }


def _schema(properties, required=()):
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


REPO_PROP = {"type": "string", "minLength": 1, "maxLength": 32}
REV_PROP = {"type": "string", "minLength": 1, "maxLength": 200}
PATH_PROP = {"type": "string", "minLength": 1, "maxLength": 256}
OPTIONAL_PATH_PROP = {"type": "string", "maxLength": 256}
OFFSET_PROP = {"type": "integer", "minimum": 0}
LIMIT_PROP = {"type": "integer", "minimum": 1}


class GitRepositories:
    """Explicit alias -> repository map; never accepts a path from a request."""

    def __init__(self, repositories):
        if not isinstance(repositories, dict) or not 1 <= len(repositories) <= MAX_REPOS:
            raise ValueError("configure 1..%d Git repositories" % MAX_REPOS)
        self.repositories = {}
        for alias in sorted(repositories):
            spec = repositories[alias]
            if not isinstance(alias, str) or not ALIAS.fullmatch(alias):
                raise ValueError("invalid Git repository alias")
            if (not isinstance(spec, dict)
                    or not {"path", "allow"} <= set(spec)
                    or set(spec) - {"path", "allow", "description"}):
                raise ValueError("invalid Git repository configuration")
            path = spec["path"]
            if not isinstance(path, str) or not 1 <= len(path) <= 4096:
                raise ValueError("invalid Git repository path")
            description = spec.get("description", "")
            if (not isinstance(description, str) or len(description) > 200
                    or any(ord(c) < 32 or ord(c) == 127 for c in description)):
                raise ValueError("invalid Git repository description")
            try:
                repository = GitRepository(alias, Path(path), spec["allow"], description)
            except (OSError, TypeError, ValueError):
                raise ValueError("invalid Git repository configuration") from None
            self.repositories[alias] = repository

    def __getitem__(self, alias):
        return self.repositories[alias]

    def _repo(self, args):
        alias = args.get("repo")
        if not isinstance(alias, str) or len(alias) > 64:
            raise ToolError("invalid_arguments")
        repository = self.repositories.get(alias)
        if repository is None:
            raise ToolError("repository_not_found")
        return repository

    # -- operations -----------------------------------------------------

    def repos(self, args):
        if set(args) - {"offset", "limit"}:
            raise ToolError("invalid_arguments")
        offset = _int_arg(args, "offset", 0, 0, MAX_OFFSET)
        limit = _int_arg(args, "limit", MAX_REPOS, 1, MAX_REPOS)
        rows = [{
            "alias": repository.alias,
            "description": repository.description,
            "read_only": True,
        } for repository in (self.repositories[key] for key in sorted(self.repositories))]
        total = len(rows)
        page = rows[offset:offset + limit]
        return {
            "repositories": page,
            "total": total,
            "offset": offset,
            "next": offset + len(page) if offset + len(page) < total else None,
        }

    def head(self, args):
        if set(args) != {"repo"}:
            raise ToolError("invalid_arguments")
        repository = self._repo(args)
        return {"repo": repository.alias, "sha": repository.head_sha()}

    def status(self, args):
        if set(args) - {"repo", "offset", "limit"}:
            raise ToolError("invalid_arguments")
        repository = self._repo(args)
        offset = _int_arg(args, "offset", 0, 0, MAX_OFFSET)
        limit = _int_arg(args, "limit", DEFAULT_STATUS_LIMIT, 1, MAX_STATUS_LIMIT)
        return repository.status_view(offset, limit)

    def read(self, args):
        if set(args) - {"repo", "path", "offset", "limit"}:
            raise ToolError("invalid_arguments")
        repository = self._repo(args)
        path = args.get("path")
        if not isinstance(path, str):
            raise ToolError("invalid_arguments")
        offset = _int_arg(args, "offset", 0, 0, MAX_READ_OFFSET)
        limit = _int_arg(args, "limit", DEFAULT_READ_CHARS, 1, MAX_READ_CHARS)
        sha = repository.head_sha()
        result = repository.read_blob(sha, path, offset, limit)
        return {"repo": repository.alias, **result}

    def show(self, args):
        if set(args) - {"repo", "revision", "path", "offset", "limit"}:
            raise ToolError("invalid_arguments")
        repository = self._repo(args)
        revision = args.get("revision")
        path = args.get("path")
        if not isinstance(revision, str) or not isinstance(path, str):
            raise ToolError("invalid_arguments")
        offset = _int_arg(args, "offset", 0, 0, MAX_READ_OFFSET)
        limit = _int_arg(args, "limit", DEFAULT_READ_CHARS, 1, MAX_READ_CHARS)
        sha = repository.resolve_revision(revision)
        result = repository.read_blob(sha, path, offset, limit)
        return {"repo": repository.alias, "revision": revision, **result}

    def files(self, args):
        if set(args) - {"repo", "revision", "path", "recursive", "offset", "limit"}:
            raise ToolError("invalid_arguments")
        repository = self._repo(args)
        revision = args.get("revision", "HEAD")
        if not isinstance(revision, str):
            raise ToolError("invalid_arguments")
        path = args.get("path", "")
        if not isinstance(path, str):
            raise ToolError("invalid_arguments")
        recursive = args.get("recursive", False)
        if type(recursive) is not bool:
            raise ToolError("invalid_arguments")
        offset = _int_arg(args, "offset", 0, 0, MAX_OFFSET)
        limit = _int_arg(args, "limit", DEFAULT_LIST_LIMIT, 1, MAX_LIST_LIMIT)
        sha = repository.resolve_revision(revision)
        return repository.files_view(sha, revision, path, recursive, offset, limit)

    def search(self, args):
        if set(args) - {"repo", "query", "revision", "path", "offset", "limit"}:
            raise ToolError("invalid_arguments")
        repository = self._repo(args)
        query = args.get("query")
        revision = args.get("revision", "HEAD")
        path = args.get("path", "")
        if (not isinstance(query, str) or not isinstance(revision, str)
                or not isinstance(path, str)):
            raise ToolError("invalid_arguments")
        offset = _int_arg(args, "offset", 0, 0, MAX_SEARCH_OFFSET)
        limit = _int_arg(args, "limit", DEFAULT_SEARCH_LIMIT, 1, MAX_SEARCH_LIMIT)
        sha = repository.resolve_revision(revision)
        return repository.search_view(sha, revision, query, path, offset, limit)

    def log(self, args):
        if set(args) - {"repo", "revision", "offset", "limit"}:
            raise ToolError("invalid_arguments")
        repository = self._repo(args)
        revision = args.get("revision", "HEAD")
        if not isinstance(revision, str):
            raise ToolError("invalid_arguments")
        offset = _int_arg(args, "offset", 0, 0, MAX_OFFSET)
        limit = _int_arg(args, "limit", DEFAULT_LOG_LIMIT, 1, MAX_LOG_LIMIT)
        sha = repository.resolve_revision(revision)
        return repository.log_view(sha, revision, offset, limit)

    def diff(self, args):
        if set(args) - {"repo", "base", "revision", "path", "offset", "limit"}:
            raise ToolError("invalid_arguments")
        repository = self._repo(args)
        base = args.get("base")
        revision = args.get("revision", "HEAD")
        path = args.get("path")
        if (not isinstance(base, str) or not isinstance(revision, str)
                or (path is not None and not isinstance(path, str))):
            raise ToolError("invalid_arguments")
        offset = _int_arg(args, "offset", 0, 0, MAX_DIFF_OFFSET)
        limit = _int_arg(args, "limit", DEFAULT_DIFF_CHARS, 1, MAX_DIFF_CHARS)
        base_sha = repository.resolve_revision(base)
        head_sha = repository.resolve_revision(revision)
        return repository.diff_view(base_sha, head_sha, revision, path, offset, limit)

    def branches(self, args):
        if set(args) - {"repo", "offset", "limit"}:
            raise ToolError("invalid_arguments")
        repository = self._repo(args)
        offset = _int_arg(args, "offset", 0, 0, MAX_OFFSET)
        limit = _int_arg(args, "limit", DEFAULT_REF_LIMIT, 1, MAX_REF_LIMIT)
        return repository.refs_view("refs/heads", "branches", offset, limit)

    def tags(self, args):
        if set(args) - {"repo", "offset", "limit"}:
            raise ToolError("invalid_arguments")
        repository = self._repo(args)
        offset = _int_arg(args, "offset", 0, 0, MAX_OFFSET)
        limit = _int_arg(args, "limit", DEFAULT_REF_LIMIT, 1, MAX_REF_LIMIT)
        return repository.refs_view("refs/tags", "tags", offset, limit)

    def register(self, registry, *, include_content=True, include_head=True):
        definitions = [
            ("git.repos", self.repos, "List configured Git repository aliases (no paths or config).",
             _schema({"offset": OFFSET_PROP, "limit": LIMIT_PROP}), []),
            ("git.status", self.status,
             "Show read-only working-tree status for allowed paths in one repository.",
             _schema({"repo": REPO_PROP, "offset": OFFSET_PROP, "limit": LIMIT_PROP},
                     ["repo"]), ["repo"]),
            ("git.files", self.files,
             "List allowed files and directories at a revision, with pagination.",
             _schema({"repo": REPO_PROP, "revision": REV_PROP, "path": OPTIONAL_PATH_PROP,
                      "recursive": {"type": "boolean"}, "offset": OFFSET_PROP,
                      "limit": LIMIT_PROP}, ["repo"]), ["repo"]),
            ("git.show", self.show,
             "Read an allowed text file from a specific branch, tag or commit revision.",
             _schema({"repo": REPO_PROP, "revision": REV_PROP, "path": PATH_PROP,
                      "offset": OFFSET_PROP, "limit": LIMIT_PROP},
                     ["repo", "revision", "path"]), ["repo", "revision", "path"]),
            ("git.branches", self.branches, "List branches with pagination.",
             _schema({"repo": REPO_PROP, "offset": OFFSET_PROP, "limit": LIMIT_PROP},
                     ["repo"]), ["repo"]),
            ("git.tags", self.tags, "List tags with pagination.",
             _schema({"repo": REPO_PROP, "offset": OFFSET_PROP, "limit": LIMIT_PROP},
                     ["repo"]), ["repo"]),
        ]
        if include_head:
            definitions.append((
                "git.head", self.head, "Get current commit SHA of one repository.",
                _schema({"repo": REPO_PROP}, ["repo"]), ["repo"]))
        if include_content:
            definitions += [
                ("git.read", self.read, "Read an allowed committed text file at HEAD in pages.",
                 _schema({"repo": REPO_PROP, "path": PATH_PROP,
                          "offset": OFFSET_PROP, "limit": LIMIT_PROP},
                         ["repo", "path"]), ["repo", "path"]),
                ("git.search", self.search,
                 "Search allowed committed text files in one repository or subtree.",
                 _schema({"repo": REPO_PROP, "query": {"type": "string", "minLength": 1,
                                                       "maxLength": 200},
                          "revision": REV_PROP, "path": OPTIONAL_PATH_PROP,
                          "offset": OFFSET_PROP, "limit": LIMIT_PROP},
                         ["repo", "query"]), ["repo", "query"]),
                ("git.log", self.log, "Read commit history of one repository, with pagination.",
                 _schema({"repo": REPO_PROP, "revision": REV_PROP,
                          "offset": OFFSET_PROP, "limit": LIMIT_PROP},
                         ["repo"]), ["repo"]),
                ("git.diff", self.diff,
                 "Read a bounded, paginated diff between an ancestor and a revision.",
                 _schema({"repo": REPO_PROP, "base": REV_PROP, "revision": REV_PROP,
                          "path": OPTIONAL_PATH_PROP, "offset": OFFSET_PROP,
                          "limit": LIMIT_PROP}, ["repo", "base"]), ["repo", "base"]),
            ]
        for name, handler, description, schema, _required in definitions:
            registry.add(name, handler, description, schema,
                         enabled=True, read_only=True)
