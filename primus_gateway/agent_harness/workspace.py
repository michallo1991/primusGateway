"""Workspace-scoped file and path policy for the agent harness module.

The module never accepts an absolute filesystem path from the model.  A
workspace alias selects an operator-configured root; every request path is a
strict relative path inside that root.  Read/write allowlists are additional
guardrails, not a sandbox: trusted commands launched with ``process.exec`` run
with the gateway user's OS permissions.
"""
from __future__ import annotations

import copy
import fnmatch
import hashlib
from itertools import islice
import os
from pathlib import Path
import re
import tempfile

from ..core import ToolError

WORKSPACE_NAME = r"[a-z][a-z0-9_-]{0,31}"
MAX_PATH_CHARS = 512
MAX_PATH_PARTS = 64
MAX_PATTERNS = 100
MAX_PATTERN_CHARS = 256
MAX_COMMANDS = 64
MAX_COMMAND_CHARS = 256
MAX_SHELL_ARGS = 8
MAX_TIMEOUT = 600
MAX_OUTPUT_BYTES = 1_000_000
DEFAULT_MAX_OUTPUT = 65_536
MAX_READ_BYTES = 2_000_000
MAX_EDIT_BYTES = 1_000_000
MAX_WRITE_BYTES = 200_000
MAX_SEARCH_FILES = 500
MAX_SEARCH_BYTES = 20_000_000
MAX_SEARCH_FILE_BYTES = 250_000
MAX_LIST_ENTRIES = 10_000

DEFAULT_READ = ("*",)
WORKSPACE_KEYS = frozenset({
    "root", "description", "read", "write", "exclude", "commands",
    "shell", "timeout", "max_output", "tasks", "checks",
})

# Build and tool caches are never useful to a model listing/searching a
# checkout. They are skipped by agent.list and agent.search even when read
# patterns would otherwise match; an explicit agent.read of a path still works.
DEFAULT_EXCLUDED_DIRS = frozenset({
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
    ".nox", ".venv", "venv", "node_modules", "dist", "build", ".next",
    ".nuxt", ".cache", ".parcel-cache", ".turbo",
})
DEFAULT_EXCLUDED_SUFFIXES = (".pyc", ".pyo")

# Always excluded, even if a broad allow pattern would otherwise match.
BLOCKED_DIRS = frozenset({
    ".git", ".ssh", ".aws", ".gnupg", ".primus-gateway",
    ".universal-gateway", ".kube", ".azure",
})
SENSITIVE_NAMES = frozenset({
    "id_rsa", "id_ed25519", "credentials", "credentials.json",
    "service-account.json", "client_secret.json", "token.json",
    "token-sheets.json", "oauth-client.json", ".npmrc", ".netrc",
    ".pypirc", ".git-credentials", ".htpasswd",
})
SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx", ".keystore", ".jks")


def _has_control(value):
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def _has_separator(value):
    return "/" in value or "\\" in value


def _windows():
    return os.name == "nt"


def _match(path, pattern):
    if _windows():
        return fnmatch.fnmatchcase(path.casefold(), pattern.casefold())
    return fnmatch.fnmatchcase(path, pattern)


def _patterns(values, label, *, minimum=0, maximum=MAX_PATTERNS):
    if not isinstance(values, list) or not minimum <= len(values) <= maximum:
        raise ValueError("invalid " + label + " patterns")
    result = []
    for value in values:
        if not isinstance(value, str) or not 1 <= len(value) <= MAX_PATTERN_CHARS:
            raise ValueError("invalid " + label + " pattern")
        if _has_control(value):
            raise ValueError("invalid " + label + " pattern")
        value = value.replace("\\", "/")
        if value.startswith("/") or ":" in value:
            raise ValueError("invalid " + label + " pattern")
        parts = value.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise ValueError("invalid " + label + " pattern")
        result.append(value)
    return tuple(result)


def _strings(values, label, *, minimum=1, maximum=MAX_SHELL_ARGS, max_chars=MAX_COMMAND_CHARS):
    if not isinstance(values, list) or not minimum <= len(values) <= maximum:
        raise ValueError("invalid " + label)
    for value in values:
        if not isinstance(value, str) or not 1 <= len(value) <= max_chars:
            raise ValueError("invalid " + label)
        if _has_control(value):
            raise ValueError("invalid " + label)
    return tuple(values)


class Workspace:
    """One operator-configured root with its local path and command policy."""

    def __init__(self, alias, raw, *, home=None):
        if not isinstance(alias, str) or re.fullmatch(WORKSPACE_NAME, alias) is None:
            raise ValueError("invalid workspace alias")
        if not isinstance(raw, dict) or set(raw) - WORKSPACE_KEYS or "root" not in raw:
            raise ValueError("invalid workspace configuration")
        self.alias = alias
        description = raw.get("description", "")
        if not isinstance(description, str) or len(description) > 200 or _has_control(description):
            raise ValueError("invalid workspace description")
        self.description = description

        root_value = raw["root"]
        if not isinstance(root_value, str) or not 1 <= len(root_value) <= 4096:
            raise ValueError("invalid workspace root")
        if "\0" in root_value:
            raise ValueError("invalid workspace root")
        root = Path(root_value).expanduser()
        if not root.is_absolute():
            raise ValueError("workspace root must be absolute")
        try:
            self.root = root.resolve(strict=True)
        except (OSError, RuntimeError):
            raise ValueError("workspace root does not exist") from None
        if not self.root.is_dir():
            raise ValueError("workspace root must be a directory")
        user_home = Path.home().resolve() if home is None else Path(home).resolve()
        if self.root == user_home or user_home.is_relative_to(self.root):
            raise ValueError("workspace root must not contain the user home directory")
        if self.root == Path(self.root.anchor):
            raise ValueError("filesystem root is not a workspace")

        read = raw.get("read", list(DEFAULT_READ))
        write = raw.get("write", [])
        exclude = raw.get("exclude", [])
        self.read_patterns = _patterns(read, "read", minimum=1)
        self.write_patterns = _patterns(write, "write")
        self.exclude_patterns = _patterns(exclude, "exclude")
        self.commands = _strings(raw.get("commands", []), "commands", minimum=0,
                                 maximum=MAX_COMMANDS)
        shell = raw.get("shell")
        self.shell = None if shell is None else _strings(shell, "shell")

        timeout = raw.get("timeout", 60)
        if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT:
            raise ValueError("invalid workspace timeout")
        self.timeout = timeout
        max_output = raw.get("max_output", DEFAULT_MAX_OUTPUT)
        if (type(max_output) is not int
                or not 1024 <= max_output <= MAX_OUTPUT_BYTES):
            raise ValueError("invalid workspace max_output")
        self.max_output = max_output
        self.checks = {}
        if "checks" in raw:
            from .tasks import parse_checks
            self.checks = parse_checks(raw["checks"], timeout)
        self.tasks = None
        if "tasks" in raw:
            from .tasks import TaskConfig
            if not self.write_patterns:
                raise ValueError("workspace tasks require write patterns")
            self.tasks = TaskConfig(raw["tasks"], self.root, default_timeout=timeout,
                                    home=user_home)

    def at(self, root):
        """The same path policy applied to a task worktree of this workspace."""
        clone = copy.copy(self)
        clone.root = Path(root).resolve(strict=True)
        clone.tasks = None
        return clone

    # -- public metadata -------------------------------------------------

    @property
    def writable(self):
        """Whether agent.write/agent.edit may change the configured root itself."""
        return bool(self.write_patterns) and self.tasks is None

    @property
    def executable(self):
        return bool(self.commands or self.shell)

    def public_commands(self):
        # These are the exact argv[0] tokens the command policy accepts. A
        # plain name matches by name; an absolute entry must be used verbatim.
        names = []
        for entry in self.commands:
            if entry not in names:
                names.append(entry)
        return names

    def public_info(self):
        check_names = list(self.checks)
        if self.tasks is not None:
            check_names.extend(name for name in self.tasks.checks if name not in check_names)
        try:
            from ..worktrees import git_state
            git = git_state(self.root)
        except Exception:
            git = None
        return {
            "alias": self.alias,
            "description": self.description,
            "read": True,
            "write": self.writable,
            "exec": self.executable,
            "shell": self.shell is not None,
            "commands": self.public_commands(),
            "timeout": self.timeout,
            "max_output": self.max_output,
            "tasks": self.tasks is not None,
            "checks": check_names,
            "check": bool(self.checks),
            "git": git,
        }

    # -- path and pattern policy ----------------------------------------

    @staticmethod
    def _parse(path, *, allow_empty=False):
        if not isinstance(path, str) or len(path) > MAX_PATH_CHARS:
            raise ToolError("invalid_arguments")
        if _has_control(path):
            raise ToolError("invalid_arguments")
        if path == "":
            if allow_empty:
                return []
            raise ToolError("invalid_arguments")
        if ":" in path:
            raise ToolError("invalid_arguments")
        text = path.replace("\\", "/")
        if text.startswith("/"):
            raise ToolError("path_denied")
        parts = text.split("/")
        if len(parts) > MAX_PATH_PARTS:
            raise ToolError("invalid_arguments")
        if any(part in ("", ".", "..") for part in parts):
            raise ToolError("invalid_arguments")
        if _windows() and any(part.endswith((" ", ".")) for part in parts):
            raise ToolError("invalid_arguments")
        return parts

    @staticmethod
    def _blocked(rel):
        if not rel:
            return False
        parts = rel.split("/")
        if any(part.casefold() in BLOCKED_DIRS for part in parts):
            return True
        name = parts[-1].casefold()
        if name == ".env" or name.startswith(".env."):
            return True
        if name in SENSITIVE_NAMES or name.endswith(SENSITIVE_SUFFIXES):
            return True
        return False

    @staticmethod
    def _default_ignored(rel):
        if not rel:
            return False
        parts = rel.split("/")
        if any(part.casefold() in DEFAULT_EXCLUDED_DIRS for part in parts):
            return True
        return parts[-1].casefold().endswith(DEFAULT_EXCLUDED_SUFFIXES)

    @classmethod
    def _glob_matches(cls, rel, base_rel, pattern):
        pattern = pattern.replace("\\", "/")
        candidates = [rel]
        if base_rel and rel.startswith(base_rel + "/"):
            candidates.append(rel[len(base_rel) + 1:])
        if "/" not in pattern:
            candidates.append(rel.rsplit("/", 1)[-1])
        for name in candidates:
            if _match(name, pattern):
                return True
            if pattern.startswith("**/") and _match(name, pattern[3:]):
                return True
        return False

    def _excluded(self, rel):
        if not rel:
            return False
        prefixes = []
        parts = rel.split("/")
        for index in range(1, len(parts) + 1):
            prefixes.append("/".join(parts[:index]))
        return any(_match(prefix, pattern) or _match(prefix + "/", pattern)
                   for prefix in prefixes for pattern in self.exclude_patterns)

    def _read_matches(self, rel):
        return any(_match(rel, pattern) for pattern in self.read_patterns)

    def _write_matches(self, rel):
        return any(_match(rel, pattern) for pattern in self.write_patterns)

    @staticmethod
    def _dir_reachable(rel, patterns):
        """Whether any pattern could match a file at or below directory rel."""
        if not rel:
            return True
        dparts = rel.split("/")
        for pattern in patterns:
            if _match(rel, pattern):
                return True
            pparts = pattern.split("/")
            literal = []
            for part in pparts:
                if any(char in part for char in "*?["):
                    break
                literal.append(part)
            if len(dparts) <= len(literal):
                if all(_match(dparts[index], literal[index]) for index in range(len(dparts))):
                    return True
            elif len(literal) < len(pparts):
                if all(_match(dparts[index], literal[index]) for index in range(len(literal))):
                    return True
        return False

    def _accessible(self, rel):
        if self._blocked(rel) or self._excluded(rel):
            raise ToolError("path_denied")

    def _resolve_existing(self, path, *, allow_empty=False):
        parts = self._parse(path, allow_empty=allow_empty)
        if not parts:
            return self.root, ""
        candidate = self.root.joinpath(*parts)
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            raise ToolError("path_not_found") from None
        if not resolved.is_relative_to(self.root):
            raise ToolError("path_denied")
        rel = resolved.relative_to(self.root).as_posix()
        logical = "/".join(parts)
        # Any symlink component or filesystem alias changes the canonical path.
        # The harness deliberately works only through direct paths inside root.
        if os.path.normcase(logical) != os.path.normcase(rel):
            raise ToolError("path_denied")
        return resolved, rel

    def _resolve_target(self, path):
        """Resolve an existing or not-yet-existing file path (no symlinks)."""
        parts = self._parse(path)
        candidate = self.root.joinpath(*parts)
        try:
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError):
            raise ToolError("path_denied") from None
        if not resolved.is_relative_to(self.root) or resolved == self.root:
            raise ToolError("path_denied")
        rel = resolved.relative_to(self.root).as_posix()
        logical = "/".join(parts)
        if os.path.normcase(logical) != os.path.normcase(rel):
            raise ToolError("path_denied")
        return resolved, rel

    def resolve_dir(self, path="", *, require_read=True):
        resolved, rel = self._resolve_existing(path, allow_empty=True)
        if not resolved.is_dir():
            raise ToolError("not_a_directory")
        self._accessible(rel)
        if require_read and rel and not self._dir_reachable(rel, self.read_patterns):
            raise ToolError("path_denied")
        return resolved, rel

    def resolve_cwd(self, path=""):
        return self.resolve_dir(path, require_read=False)[0]

    def resolve_file_for_read(self, path):
        resolved, rel = self._resolve_existing(path)
        if not resolved.is_file():
            raise ToolError("not_a_file")
        self._accessible(rel)
        if not self._read_matches(rel):
            raise ToolError("path_denied")
        return resolved, rel

    def resolve_existing_for_write(self, path):
        resolved, rel = self._resolve_existing(path)
        self._accessible(rel)
        if not self._write_matches(rel):
            raise ToolError("path_denied")
        return resolved, rel

    def resolve_new_file(self, path):
        resolved, rel = self._resolve_target(path)
        self._accessible(rel)
        if not self._write_matches(rel):
            raise ToolError("path_denied")
        return resolved, rel

    def _ensure_parent(self, resolved):
        parent = resolved.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
            real_parent = parent.resolve(strict=True)
        except OSError:
            raise ToolError("write_failed") from None
        if (real_parent != parent or not real_parent.is_relative_to(self.root)
                or not real_parent.is_dir()):
            raise ToolError("path_denied")

    def _atomic_write(self, resolved, data, *, existed):
        mode = None
        if existed and not _windows():
            try:
                mode = resolved.stat().st_mode & 0o7777
            except OSError:
                mode = None
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                    mode="wb", dir=str(resolved.parent), prefix=".agent-harness-",
                    delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            if not _windows():
                os.chmod(temporary, mode if mode is not None else 0o644)
            os.replace(temporary, resolved)
            temporary = None
        except OSError:
            raise ToolError("write_failed") from None
        finally:
            if temporary is not None:
                try:
                    temporary.unlink()
                except OSError:
                    pass

    # -- command policy --------------------------------------------------

    def command_allowed(self, argv0):
        if not isinstance(argv0, str) or not 1 <= len(argv0) <= MAX_COMMAND_CHARS:
            return False
        if _has_control(argv0) or "\0" in argv0:
            return False
        if _has_separator(argv0):
            if not os.path.isabs(argv0):
                return False
            try:
                target = os.path.normcase(os.path.abspath(argv0))
            except (OSError, ValueError):
                return False
            for entry in self.commands:
                if (_has_separator(entry) and os.path.isabs(entry)
                        and os.path.normcase(os.path.abspath(entry)) == target):
                    return True
            return False
        folded = argv0.casefold() if _windows() else argv0
        for entry in self.commands:
            if _has_separator(entry):
                continue
            if (entry.casefold() if _windows() else entry) == folded:
                return True
        return False

    # -- file operations -------------------------------------------------

    @staticmethod
    def _directory_entries(directory, *, error="read_failed"):
        """Read a bounded, name-sorted directory snapshot without loading huge dirs."""
        try:
            with os.scandir(directory) as iterator:
                entries = list(islice(iterator, MAX_LIST_ENTRIES + 1))
        except OSError:
            raise ToolError(error) from None
        overflow = len(entries) > MAX_LIST_ENTRIES
        if overflow:
            entries = entries[:MAX_LIST_ENTRIES]
        entries.sort(key=lambda item: item.name.casefold())
        return entries, overflow

    def list_entries(self, path="", *, recursive=False, offset=0, limit=50,
                     glob=None, names_only=False):
        if glob is not None and (not isinstance(glob, str) or not 1 <= len(glob) <= 256
                                 or _has_control(glob)):
            raise ToolError("invalid_arguments")
        base, base_rel = self.resolve_dir(path)
        rows = []
        scanned = 0
        truncated_scan = False

        def child_rel(parent_rel, name):
            return parent_rel + "/" + name if parent_rel else name

        def visit(directory, directory_rel, descend):
            nonlocal scanned, truncated_scan
            entries, overflow = self._directory_entries(directory)
            if overflow:
                truncated_scan = True
            for entry in entries:
                if scanned >= MAX_LIST_ENTRIES:
                    truncated_scan = True
                    return False
                scanned += 1
                try:
                    if entry.is_symlink():
                        continue
                except OSError:
                    continue
                rel = child_rel(directory_rel, entry.name)
                if self._blocked(rel) or self._excluded(rel) or self._default_ignored(rel):
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                    is_file = entry.is_file(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir:
                    if not self._dir_reachable(rel, self.read_patterns):
                        continue
                    rows.append({"path": rel, "type": "dir"})
                    if descend and not visit(entry.path, rel, True):
                        return False
                elif is_file:
                    if not self._read_matches(rel):
                        continue
                    try:
                        size = entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
                    rows.append({"path": rel, "type": "file", "size": size})
            return True

        visit(base, base_rel, bool(recursive))
        if glob is not None:
            rows = [row for row in rows
                    if self._glob_matches(row["path"], base_rel, glob)]
        rows.sort(key=lambda item: item["path"].casefold())
        page = rows[offset:offset + limit]
        following = offset + len(page)
        more = following < len(rows)
        next_offset = following if more or (truncated_scan and page) else None
        entries = [row["path"] for row in page] if names_only else page
        return {
            "workspace": self.alias,
            "path": base_rel,
            "recursive": bool(recursive),
            "entries": entries,
            "names_only": bool(names_only),
            "next": next_offset,
            "truncated": truncated_scan,
        }

    def read_text(self, path, *, offset=0, limit=4000, start_line=None, end_line=None):
        resolved, rel = self.resolve_file_for_read(path)
        try:
            with open(resolved, "rb") as handle:
                data = handle.read(MAX_READ_BYTES + 1)
        except OSError:
            raise ToolError("read_failed") from None
        if len(data) > MAX_READ_BYTES:
            raise ToolError("file_too_large")
        if b"\0" in data:
            raise ToolError("not_text")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError("not_text") from None
        if start_line is not None or end_line is not None:
            if (offset not in (0, None)
                    or not (start_line is None or type(start_line) is int and start_line >= 1)
                    or not (end_line is None or type(end_line) is int and end_line >= 1)):
                raise ToolError("invalid_arguments")
            if start_line is None:
                start_line = 1
            if end_line is None:
                end_line = start_line
            if end_line < start_line:
                raise ToolError("invalid_arguments")
            lines = text.splitlines(keepends=True)
            total_lines = len(lines)
            first = start_line
            last = min(end_line, total_lines)
            if first > total_lines:
                chunk = ""
                actual_end = total_lines
                char_offset = len(text)
            else:
                chunk = "".join(lines[first - 1:last])
                actual_end = last
                char_offset = len("".join(lines[:first - 1]))
            following = char_offset + len(chunk)
            next_offset = following if following < len(text) else None
            return {
                "workspace": self.alias,
                "path": rel,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "offset": char_offset,
                "start_line": start_line,
                "end_line": actual_end,
                "total_lines": total_lines,
                "text": chunk,
                "next": next_offset,
                "truncated": next_offset is not None,
            }
        chunk = text[offset:offset + limit]
        following = offset + len(chunk)
        next_offset = following if following < len(text) else None
        return {
            "workspace": self.alias,
            "path": rel,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "offset": offset,
            "text": chunk,
            "next": next_offset,
            "truncated": next_offset is not None,
        }

    def search(self, query, *, path="", case_sensitive=False, offset=0, limit=8):
        if not isinstance(query, str):
            raise ToolError("invalid_arguments")
        needle = query.strip()
        if not needle or len(needle) > 200:
            raise ToolError("invalid_arguments")
        folded_needle = needle if case_sensitive else needle.casefold()
        base, base_rel = self._resolve_existing(path, allow_empty=True)
        files = []
        file_limit_hit = [False]
        if base.is_file():
            self._accessible(base_rel)
            if not self._read_matches(base_rel):
                raise ToolError("path_denied")
            files.append((base, base_rel))
        elif base.is_dir():
            self._accessible(base_rel)
            if base_rel and not self._dir_reachable(base_rel, self.read_patterns):
                raise ToolError("path_denied")

            def walk(directory, directory_rel):
                if file_limit_hit[0]:
                    return
                try:
                    entries, overflow = self._directory_entries(directory, error="read_failed")
                except ToolError:
                    return
                if overflow:
                    file_limit_hit[0] = True
                for entry in entries:
                    if file_limit_hit[0]:
                        return
                    rel = directory_rel + "/" + entry.name if directory_rel else entry.name
                    try:
                        if entry.is_symlink():
                            continue
                        is_dir = entry.is_dir(follow_symlinks=False)
                        is_file = entry.is_file(follow_symlinks=False)
                    except OSError:
                        continue
                    if self._blocked(rel) or self._excluded(rel) or self._default_ignored(rel):
                        continue
                    if is_dir:
                        if self._dir_reachable(rel, self.read_patterns):
                            walk(entry.path, rel)
                    elif is_file and self._read_matches(rel):
                        if len(files) >= MAX_SEARCH_FILES:
                            file_limit_hit[0] = True
                            return
                        files.append((Path(entry.path), rel))

            walk(base, base_rel)
        else:
            raise ToolError("path_not_found")

        matches = []
        scanned_files = 0
        skipped_files = 0
        scanned_bytes = 0
        truncated = file_limit_hit[0]
        for file_path, rel in files:
            if len(matches) > offset + limit:
                break
            if scanned_files >= MAX_SEARCH_FILES:
                truncated = True
                break
            try:
                size = file_path.stat().st_size
            except OSError:
                skipped_files += 1
                continue
            if size > MAX_SEARCH_FILE_BYTES:
                skipped_files += 1
                continue
            if scanned_bytes + size > MAX_SEARCH_BYTES:
                truncated = True
                break
            scanned_files += 1
            try:
                data = file_path.read_bytes()
            except OSError:
                skipped_files += 1
                continue
            scanned_bytes += len(data)
            if b"\0" in data:
                skipped_files += 1
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                skipped_files += 1
                continue
            for line_number, line in enumerate(text.splitlines(), 1):
                haystack = line if case_sensitive else line.casefold()
                if folded_needle in haystack:
                    matches.append({"path": rel, "line": line_number,
                                    "text": line[:200]})
                    if len(matches) > offset + limit:
                        break
        page = matches[offset:offset + limit]
        following = offset + len(page)
        next_offset = following if len(matches) > offset + limit else None
        return {
            "workspace": self.alias,
            "query": needle,
            "matches": page,
            "next": next_offset,
            "truncated": truncated,
            "scanned_files": scanned_files,
            "skipped_files": skipped_files,
        }

    @staticmethod
    def _hash_file(path):
        digest = hashlib.sha256()
        try:
            with open(path, "rb") as handle:
                while True:
                    chunk = handle.read(65536)
                    if not chunk:
                        break
                    digest.update(chunk)
        except OSError:
            raise ToolError("read_failed") from None
        return digest.hexdigest()

    def write_text(self, path, content, *, overwrite=False, expected_sha256=None):
        if not isinstance(content, str):
            raise ToolError("invalid_arguments")
        data = content.encode("utf-8")
        if len(data) > MAX_WRITE_BYTES:
            raise ToolError("file_too_large")
        resolved, rel = self.resolve_new_file(path)
        existed = resolved.exists()
        if existed:
            if resolved.is_symlink() or not resolved.is_file():
                raise ToolError("not_a_file")
            if expected_sha256 is not None:
                if self._hash_file(resolved) != expected_sha256:
                    raise ToolError("file_changed")
            elif not overwrite:
                raise ToolError("file_exists")
        elif expected_sha256 is not None:
            raise ToolError("file_not_found")
        self._ensure_parent(resolved)
        self._atomic_write(resolved, data, existed=existed)
        return {
            "workspace": self.alias,
            "path": rel,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "created": not existed,
        }

    def edit_text(self, path, old_text, new_text, *, replace_all=False,
                  expected_sha256=None):
        if not isinstance(old_text, str) or not old_text or not isinstance(new_text, str):
            raise ToolError("invalid_arguments")
        resolved, rel = self.resolve_existing_for_write(path)
        if not resolved.is_file():
            raise ToolError("not_a_file")
        try:
            with open(resolved, "rb") as handle:
                data = handle.read(MAX_EDIT_BYTES + 1)
        except OSError:
            raise ToolError("read_failed") from None
        if len(data) > MAX_EDIT_BYTES:
            raise ToolError("file_too_large")
        if b"\0" in data:
            raise ToolError("not_text")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError("not_text") from None
        old_sha = hashlib.sha256(data).hexdigest()
        if expected_sha256 is not None and old_sha != expected_sha256:
            raise ToolError("file_changed")
        count = text.count(old_text)
        if count == 0:
            raise ToolError("edit_no_match")
        if count > 1 and not replace_all:
            raise ToolError("edit_not_unique")
        updated = (text.replace(old_text, new_text) if replace_all
                   else text.replace(old_text, new_text, 1))
        new_data = updated.encode("utf-8")
        if len(new_data) > MAX_EDIT_BYTES:
            raise ToolError("file_too_large")
        replacements = count if replace_all else 1
        if new_data != data:
            self._atomic_write(resolved, new_data, existed=True)
        return {
            "workspace": self.alias,
            "path": rel,
            "replacements": replacements,
            "bytes": len(new_data),
            "sha256": hashlib.sha256(new_data).hexdigest(),
            "changed": new_data != data,
        }
