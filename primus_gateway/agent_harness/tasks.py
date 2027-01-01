"""Isolated agent tasks: one Git worktree and branch per task (``agent.apply``).

A task never touches the operator's checkout.  Its files live in a separate
worktree below an operator-configured directory, on the local branch
``primus-agent/<task>``.  Every successful ``agent.apply`` is exactly one commit
there, so the operator can review, merge or delete the whole task with ordinary
Git commands.  Nothing here fetches, pushes, merges or deletes a task.

Worktrees isolate changes, not processes: configured checks still run with the
gateway user's OS permissions.
"""
from __future__ import annotations

import difflib
import hashlib
import os
from pathlib import Path
import re
import subprocess
import threading

from .jobs import _resolve_executable, _safe_env
from .workspace import MAX_EDIT_BYTES, MAX_WRITE_BYTES, _has_control
from ..core import ToolError

TASK_NAME = r"[a-z][a-z0-9-]{0,39}"
CHECK_NAME = r"[a-z][a-z0-9_-]{0,31}"
BRANCH_PREFIX = "primus-agent/"
BASE_KEY = "primusbase"
MAX_TASKS = 20
MAX_CHECKS = 8
MAX_CHANGES = 40
MAX_EDITS = 40
MAX_CHECK_TIMEOUT = 1800
MAX_DIFF_CHARS = 1_000_000
APPLY_DIFF_CHARS = 4000
CHECK_OUTPUT_BUDGET = 8000
HINT_CHARS = 1500
TASKS_KEYS = frozenset({"worktrees", "base", "checks"})
CHECK_KEYS = frozenset({"argv", "timeout", "env"})
_BASE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_SHA = re.compile(r"[0-9a-f]{40,64}")


def parse_checks(raw, default_timeout):
    """Validate named command presets (workspace ``checks`` and task checks)."""
    if not isinstance(raw, dict) or len(raw) > MAX_CHECKS:
        raise ValueError("invalid task checks")
    checks = {}
    for name, spec in raw.items():
        if (not isinstance(name, str) or not re.fullmatch(CHECK_NAME, name)
                or not isinstance(spec, dict) or set(spec) - CHECK_KEYS):
            raise ValueError("invalid task check")
        argv = spec.get("argv")
        if (not isinstance(argv, list) or not 1 <= len(argv) <= 128
                or any(not isinstance(item, str) or not 1 <= len(item) <= 4096
                       or _has_control(item) for item in argv)):
            raise ValueError("invalid task check argv")
        timeout = spec.get("timeout", default_timeout)
        if type(timeout) is not int or not 1 <= timeout <= MAX_CHECK_TIMEOUT:
            raise ValueError("invalid task check timeout")
        env = spec.get("env", {})
        if (not isinstance(env, dict) or len(env) > 32
                or any(not isinstance(key, str) or not _ENV_NAME.fullmatch(key)
                       or not isinstance(item, str) or len(item) > 4096
                       or "\0" in item for key, item in env.items())):
            raise ValueError("invalid task check env")
        checks[name] = {"argv": list(argv), "timeout": timeout, "env": dict(env)}
    return checks


class TaskConfig:
    """Validated ``tasks`` section of one workspace."""

    def __init__(self, raw, root, *, default_timeout, home):
        if (not isinstance(raw, dict) or set(raw) - TASKS_KEYS or "worktrees" not in raw):
            raise ValueError("invalid workspace tasks")
        value = raw["worktrees"]
        if not isinstance(value, str) or not 1 <= len(value) <= 4096 or _has_control(value):
            raise ValueError("invalid worktrees directory")
        directory = Path(value).expanduser()
        if not directory.is_absolute():
            raise ValueError("worktrees directory must be absolute")
        directory = directory.resolve()
        if (directory.is_relative_to(root) or root.is_relative_to(directory)
                or home.is_relative_to(directory)):
            raise ValueError("worktrees directory must be separate from the workspace")
        if directory.exists() and not directory.is_dir():
            raise ValueError("worktrees path must be a directory")
        if not (root / ".git").exists():
            raise ValueError("tasks require the root of a Git checkout")
        self.worktrees = directory
        base = raw.get("base", "HEAD")
        if (not isinstance(base, str) or not _BASE.fullmatch(base) or ".." in base):
            raise ValueError("invalid task base revision")
        self.base = base
        self.checks = parse_checks(raw.get("checks", {}), default_timeout)


class CheckRuns:
    """Latest sequential check run per task, in memory for this process only."""

    def __init__(self, jobs):
        self.jobs = jobs
        self._lock = threading.Lock()
        self._runs = {}

    def start(self, key, checks, cwd, head, max_output):
        self.cancel(key)
        run = {
            "head": head, "cancel": False, "job_id": None, "done": threading.Event(),
            "results": [{"name": name, "status": "queued", "exit_code": None,
                         "job_id": None, "output": ""} for name in checks],
        }
        thread = threading.Thread(target=self._work, daemon=True, name="agent-harness-checks",
                                  args=(run, key[0], checks, cwd, max_output))
        with self._lock:
            self._runs[key] = run
        thread.start()

    def _work(self, run, workspace, checks, cwd, max_output):
        try:
            for result, spec in zip(run["results"], checks.values()):
                self._one(run, result, spec, workspace, cwd, max_output)
        finally:
            run["done"].set()

    def _one(self, run, result, spec, workspace, cwd, max_output):
        with self._lock:
            if run["cancel"]:
                result["status"] = "cancelled"
                return
        try:
            job_id = self.jobs.start(workspace, spec["argv"], cwd, timeout=spec["timeout"],
                                     max_output=max_output, env=spec["env"], tail=True)
            with self._lock:
                result["job_id"] = run["job_id"] = job_id
                result["status"] = "running"
                cancelled = run["cancel"]
            if cancelled:
                self.jobs.cancel(job_id)
            while True:
                self.jobs.wait(job_id, 20)
                status = self.jobs.status(job_id, tail=CHECK_OUTPUT_BUDGET)
                if status["status"] != "running":
                    break
            with self._lock:
                result.update(status=status["status"], exit_code=status["exit_code"],
                              output=status["output"])
        except ToolError as exc:
            # For example command_not_found: a configuration problem, not a test result.
            with self._lock:
                result.update(status="error", output=exc.code)

    def cancel(self, key):
        with self._lock:
            run = self._runs.get(key)
            if run is None or run["done"].is_set():
                return False
            run["cancel"] = True
            job_id = run["job_id"]
        if job_id is not None:
            try:
                self.jobs.cancel(job_id)
            except ToolError:
                pass
        run["done"].wait(10)
        return True

    def close(self):
        with self._lock:
            runs = list(self._runs.values())
            for run in runs:
                run["cancel"] = True
        self.jobs.close()
        for run in runs:
            run["done"].wait(5)

    def report(self, key, head, *, wait=0):
        with self._lock:
            run = self._runs.get(key)
        if run is None:
            return {"state": "not_run", "results": []}
        if wait:
            run["done"].wait(wait)
        with self._lock:
            results = [dict(item) for item in run["results"]]
        for item in results:
            if item["status"] == "running":
                try:
                    item["output"] = self.jobs.status(
                        item["job_id"], tail=CHECK_OUTPUT_BUDGET)["output"]
                except ToolError:
                    pass
        states = {item["status"] for item in results}
        passed = [item["status"] == "exited" and item["exit_code"] == 0 for item in results]
        if states & {"queued", "running"}:
            state = "running"
        elif "cancelled" in states:
            state = "cancelled"
        else:
            state = "passed" if all(passed) else "failed"
        # Failures get the output budget; a passing check needs only its summary line.
        share = CHECK_OUTPUT_BUDGET // max(1, len(results) - sum(passed))
        for item, ok in zip(results, passed):
            item["output"] = item["output"][-(300 if ok else share):]
        return {"state": state, "head": run["head"], "stale": run["head"] != head,
                "results": results}


def _line_hint(text, old_text):
    """Current text closest to a failed ``old_text``, so one reply can fix the edit."""
    lines = text.splitlines()
    wanted = old_text.splitlines()
    if not lines or not wanted or len(lines) > 50_000:
        return None
    where = {}
    for index, line in enumerate(lines):
        where.setdefault(line.strip(), []).append(index)
    votes = {}
    for position, line in enumerate(wanted):
        found = where.get(line.strip(), []) if line.strip() else []
        if 0 < len(found) <= 50:
            for index in found:
                start = index - position
                votes[start] = votes.get(start, 0) + len(line.strip()) / len(found)
    if votes:
        start = max(votes, key=lambda key: (votes[key], -key))
    else:
        first = next((line.strip() for line in wanted if line.strip()), "")
        close = difflib.get_close_matches(first, list(where)[:5000], n=1, cutoff=0.6)
        if not first or not close:
            return None
        start = where[close[0]][0]
    begin = max(0, start - 2)
    end = min(len(lines), max(start, 0) + len(wanted) + 2)
    return {"line": begin + 1, "text": "\n".join(lines[begin:end])[:HINT_CHARS]}


class TaskManager:
    """Git worktree lifecycle and atomic multi-file changes for one workspace."""

    def __init__(self, workspace, runs):
        self.workspace = workspace
        self.config = workspace.tasks
        self.runs = runs
        # The gateway process environment and PATH do not change while running,
        # so the git environment and executable resolve once per manager.
        self._git_env = None
        self._git_executable = None

    # -- git -------------------------------------------------------------

    def _git_environment(self):
        if self._git_env is None:
            env = {key: value for key, value in _safe_env().items()
                   if not key.upper().startswith("GIT_")}
            env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0",
                       GIT_CONFIG_NOSYSTEM="1",
                       GIT_CONFIG_GLOBAL=os.devnull, GIT_LITERAL_PATHSPECS="1", LC_ALL="C",
                       GIT_AUTHOR_NAME="Primus Agent", GIT_AUTHOR_EMAIL="agent@localhost",
                       GIT_COMMITTER_NAME="Primus Agent", GIT_COMMITTER_EMAIL="agent@localhost")
            self._git_env = env
            self._git_executable = _resolve_executable("git", env)
        return self._git_env

    def _run(self, cwd, *args, stdin=None, timeout=60, literal=True):
        env = dict(self._git_environment())
        if not literal:
            env.pop("GIT_LITERAL_PATHSPECS", None)
        git = self._git_executable
        if git is None:
            raise ToolError("git_unavailable")
        command = [git, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                   "-c", "core.quotepath=false", "-c", "core.longpaths=true",
                   "-c", "commit.gpgsign=false", "-c", "gc.auto=0",
                   "-c", "maintenance.auto=false", *args]
        kwargs = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
        try:
            return subprocess.run(
                command, cwd=str(cwd), env=env, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=timeout, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **kwargs)
        except (OSError, subprocess.SubprocessError):
            raise ToolError("git_failed") from None

    def _git(self, cwd, *args, stdin=None, timeout=60):
        done = self._run(cwd, *args, stdin=stdin, timeout=timeout)
        if done.returncode:
            raise ToolError("git_failed")
        return done.stdout.decode("utf-8", "replace")

    def _head(self, cwd, revision="HEAD"):
        done = self._run(cwd, "rev-parse", "--verify", "--quiet", revision + "^{commit}")
        sha = done.stdout.decode("ascii", "replace").strip()
        return sha if done.returncode == 0 and _SHA.fullmatch(sha) else None

    # -- task lookup and creation ----------------------------------------

    def _path(self, task):
        return self.config.worktrees / self.workspace.alias / task

    def _base(self, task):
        done = self._run(self.workspace.root, "config", "--local", "--get",
                         "branch." + BRANCH_PREFIX + task + "." + BASE_KEY)
        value = done.stdout.decode("ascii", "replace").strip()
        return value if done.returncode == 0 and _SHA.fullmatch(value) else None

    def _registered(self, branch):
        """Path of the worktree that has ``branch`` checked out, or None."""
        path = None
        for field in self._git(self.workspace.root, "worktree", "list", "--porcelain").split("\n"):
            if field.startswith("worktree "):
                path = field[9:]
            elif field == "branch refs/heads/" + branch:
                return Path(path)
        return None

    def find(self, task):
        """Return ``(worktree Workspace, base, head)`` of an existing task."""
        branch = BRANCH_PREFIX + task
        head = self._head(self.workspace.root, "refs/heads/" + branch)
        if head is None:
            raise ToolError("task_not_found")
        base = self._base(task)
        if base is None:
            raise ToolError("task_conflict")  # somebody else's branch
        path, registered = self._path(task), self._registered(branch)
        if registered is not None and registered.resolve() != path.resolve():
            raise ToolError("task_conflict")
        if not (path / ".git").is_file():
            raise ToolError("task_worktree_missing")
        if registered is None:
            raise ToolError("task_conflict")  # the operator switched the worktree's branch
        return self.workspace.at(path), base, head

    def names(self):
        prefix = "refs/heads/" + BRANCH_PREFIX
        rows = self._git(self.workspace.root, "for-each-ref", "--sort=-committerdate",
                         "--format=%(refname) %(objectname)", prefix)
        result = []
        for row in rows.splitlines():
            ref, head = row.split(" ")
            task = ref[len(prefix):]
            if re.fullmatch(TASK_NAME, task) and self._base(task):
                result.append({"task": task, "branch": BRANCH_PREFIX + task, "head": head})
        return result

    def _open(self, task):
        """Existing task, or a fresh worktree from the configured base."""
        branch, path, root = BRANCH_PREFIX + task, self._path(task), self.workspace.root
        try:
            return (*self.find(task), False)
        except ToolError as exc:
            if exc.code == "task_worktree_missing":
                # The operator removed only the directory; the branch keeps the work.
                self._add_worktree(path, "-f", str(path), branch)
                return (*self.find(task), False)
            if exc.code != "task_not_found":
                raise
        if len(self.names()) >= MAX_TASKS:
            raise ToolError("task_limit_reached")
        sha = self._head(root, self.config.base)
        if sha is None:
            raise ToolError("task_base_unavailable")
        # Recording the base first means a crash cannot leave a branch without one.
        # ``git branch -d`` removes the key together with the branch.
        key = "branch." + branch + "." + BASE_KEY
        self._git(root, "config", "--local", key, sha)
        try:
            self._add_worktree(path, "-b", branch, str(path), sha)
        except ToolError:
            if self._head(root, "refs/heads/" + branch) is None:
                self._run(root, "config", "--local", "--unset", key)
            raise
        return (*self.find(task), True)

    def _add_worktree(self, path, *args):
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if path.exists() and any(path.iterdir()):
                raise ToolError("task_conflict")
        except OSError:
            raise ToolError("write_failed") from None
        self._git(self.workspace.root, "worktree", "add", "-q", *args, timeout=300)

    # -- changes ---------------------------------------------------------

    def _plan(self, tree, change):
        """Compute one file change in memory. Returns (row, problem)."""
        path = change["path"]
        forms = [name for name in ("edits", "content", "delete") if name in change]
        if len(forms) != 1 or change.get("delete") is False:
            return None, {"path": path, "error": "invalid_change"}
        try:
            resolved, rel = tree.resolve_new_file(path)
            existed = resolved.exists()
            before = None
            if existed:
                if not resolved.is_file():
                    raise ToolError("not_a_file")
                try:
                    with open(resolved, "rb") as handle:
                        before = handle.read(MAX_EDIT_BYTES + 1)
                except OSError:
                    raise ToolError("read_failed") from None
                if len(before) > MAX_EDIT_BYTES:
                    raise ToolError("file_too_large")
            elif forms[0] != "content" or "expected_sha256" in change:
                raise ToolError("file_not_found")
        except ToolError as exc:
            return None, {"path": path, "error": exc.code}
        sha = hashlib.sha256(before).hexdigest() if existed else None

        def problem(code, **extra):
            result = {"path": rel, "error": code, **extra}
            if sha is not None:
                result["sha256"] = sha
            return None, result

        if "expected_sha256" in change and change["expected_sha256"] != sha:
            return problem("file_changed")
        row = {"path": rel, "resolved": resolved, "before": before, "after": None}
        if forms[0] == "delete":
            return row, None
        text = None
        if existed:
            try:
                text = before.decode("utf-8")
            except UnicodeDecodeError:
                return problem("not_text")
            if "\0" in text:
                return problem("not_text")
        # Models write "\n"; keep a consistently CRLF file CRLF.
        crlf = bool(text) and "\r\n" in text and text.count("\n") == text.count("\r\n")
        if crlf:
            text = text.replace("\r\n", "\n")
        if forms[0] == "content":
            if existed and "expected_sha256" not in change and change.get("overwrite") is not True:
                return problem("file_exists")
            text = change["content"]
            if crlf:
                text = text.replace("\r\n", "\n")
        else:
            for index, edit in enumerate(change["edits"]):
                old, new = edit["old_text"], edit["new_text"]
                if crlf:
                    old, new = old.replace("\r\n", "\n"), new.replace("\r\n", "\n")
                count = text.count(old)
                if count == 0:
                    hint = _line_hint(text, old) if tree._read_matches(rel) else None
                    return problem("edit_no_match", edit=index, nearest=hint)
                if count > 1 and edit.get("replace_all") is not True:
                    found, start = [], text.find(old)
                    while start >= 0 and len(found) < 10:
                        found.append(text.count("\n", 0, start) + 1)
                        start = text.find(old, start + len(old))
                    return problem("edit_not_unique", edit=index, count=count, lines=found)
                text = text.replace(old, new)
                if len(text) > MAX_EDIT_BYTES:
                    return problem("file_too_large")
        try:
            after = (text.replace("\n", "\r\n") if crlf else text).encode("utf-8")
        except UnicodeEncodeError:
            return problem("not_text")
        if len(after) > (MAX_EDIT_BYTES if existed else MAX_WRITE_BYTES):
            return problem("file_too_large")
        row["after"] = after
        return row, None

    def _plan_all(self, tree, changes):
        rows, problems, seen = [], [], set()
        for change in changes:
            row, problem = self._plan(tree, change)
            if row is not None:
                key = os.path.normcase(row["path"])
                if key in seen:
                    row, problem = None, {"path": row["path"], "error": "duplicate_path"}
                seen.add(key)
            if problem is not None:
                problems.append(problem)
            else:
                rows.append(row)
        new = [row["path"] for row in rows if row["before"] is None]
        if new:
            # check-ignore refuses literal pathspecs; ":" is already rejected in paths.
            done = self._run(tree.root, "check-ignore", "-z", "--stdin", literal=False,
                             stdin="\0".join(new).encode("utf-8"))
            if done.returncode not in (0, 1):  # 1 means that nothing is ignored
                raise ToolError("git_failed")
            for path in done.stdout.decode("utf-8", "replace").split("\0"):
                if path:
                    problems.append({"path": path, "error": "path_ignored"})
        return [row for row in rows if row["before"] != row["after"]], problems

    @staticmethod
    def _put(tree, row, data):
        """Write or remove one planned file."""
        if data is None:
            try:
                row["resolved"].unlink(missing_ok=True)
            except OSError:
                raise ToolError("write_failed") from None
            return
        tree._ensure_parent(row["resolved"])
        tree._atomic_write(row["resolved"], data, existed=row["resolved"].exists())

    def _commit(self, tree, rows, message):
        paths = "\0".join(row["path"] for row in rows).encode("utf-8")
        listed = ("--pathspec-from-file=-", "--pathspec-file-nul")
        try:
            for row in rows:
                self._put(tree, row, row["after"])
            self._git(tree.root, "add", "-A", *listed, stdin=paths)
            # Line-ending normalization can make a byte change invisible to Git.
            if self._run(tree.root, "diff", "--cached", "--quiet").returncode:
                self._git(tree.root, "commit", "-q", "--no-verify", "-m", message,
                          "--only", *listed, stdin=paths)
        except ToolError:
            # All or nothing: put every original file back before reporting.
            for row in rows:
                try:
                    self._put(tree, row, row["before"])
                except ToolError:
                    pass
            self._run(tree.root, "reset", "-q", *listed, stdin=paths)
            raise

    def _uncommitted(self, tree):
        fields = self._git(tree.root, "status", "--porcelain", "-z", "--no-renames",
                           "--untracked-files=no").split("\0")
        return [field[3:] for field in fields if field and self._shown(field[3:])][:50]

    def _shown(self, path):
        tree = self.workspace
        return (tree._read_matches(path) and not tree._blocked(path)
                and not tree._excluded(path))

    def _diff(self, tree, first, last):
        """Changed files and unified diff, limited to paths the model may read."""
        fields = self._git(tree.root, "diff", "--no-renames", "--name-status", "-z",
                           first, last).split("\0")
        files = [{"path": path, "status": status}
                 for status, path in zip(fields[::2], fields[1::2]) if self._shown(path)]
        if not files:
            return files, ""
        text = ""
        # ``git diff`` has no --pathspec-from-file; small groups fit the Windows limit.
        for start in range(0, len(files), 20):
            text += self._git(
                tree.root, "diff", "--no-renames", "--no-ext-diff", "--no-textconv",
                "--no-color", "--src-prefix=a/", "--dst-prefix=b/", first, last, "--",
                *[item["path"] for item in files[start:start + 20]])
            if len(text) > MAX_DIFF_CHARS:
                break
        return files, text[:MAX_DIFF_CHARS]

    # -- operations ------------------------------------------------------

    def apply(self, task, changes, *, checks=None, message=None, wait=10):
        selected = list(self.config.checks) if checks is None else checks
        if any(name not in self.config.checks for name in selected):
            raise ToolError("check_not_found")
        selected = {name: self.config.checks[name] for name in selected}
        tree, base, before, created = self._open(task)
        key = (self.workspace.alias, task)
        result = {"workspace": self.workspace.alias, "task": task,
                  "branch": BRANCH_PREFIX + task, "base": base, "created": created}
        rows, problems = self._plan_all(tree, changes)
        if problems:
            return dict(result, applied=False, head=before, problems=problems)
        if rows or selected:
            # Results for superseded code are useless and would race with the writes.
            self.runs.cancel(key)
        if rows:
            self._commit(tree, rows, message or "Agent task " + task)
        head = self._head(tree.root)
        if head is None:
            raise ToolError("git_failed")
        _, diff = self._diff(tree, before, head) if head != before else ([], "")
        if selected:
            self.runs.start(key, selected, tree.root, head, self.workspace.max_output)
        return dict(
            result, applied=True, head=head,
            files=[{"path": row["path"],
                    "status": ("D" if row["after"] is None else
                               "A" if row["before"] is None else "M"),
                    "sha256": (None if row["after"] is None else
                               hashlib.sha256(row["after"]).hexdigest())} for row in rows],
            diff=diff[:APPLY_DIFF_CHARS], diff_truncated=len(diff) > APPLY_DIFF_CHARS,
            checks=self.runs.report(key, head, wait=wait),
            uncommitted=self._uncommitted(tree))

    def status(self, task, *, offset=0, limit=8000, wait=0):
        tree, base, head = self.find(task)
        files, diff = self._diff(tree, base, head)
        page = diff[offset:offset + limit]
        following = offset + len(page)
        return {
            "workspace": self.workspace.alias, "task": task, "branch": BRANCH_PREFIX + task,
            "base": base, "head": head, "files": files, "diff": page, "offset": offset,
            "next": following if following < len(diff) else None,
            "checks": self.runs.report((self.workspace.alias, task), head, wait=wait),
            "uncommitted": self._uncommitted(tree),
        }
