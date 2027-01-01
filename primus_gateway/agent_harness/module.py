"""Common-module implementation of the local agent harness (``agent.*``).

The module lets an external chat model (for example Gemini through the Google
Docs/Sheets mailbox transport) inspect and edit explicitly configured local
workspaces and run operator-allowed commands there.  It follows the regular
Primus Gateway module contract: operations are registered with
``Registry.add``, writes are ``writes_local``, and permissions are activation
gates/inventory rather than a sandbox.
"""
from __future__ import annotations

import time

from .jobs import (DEFAULT_MAX_JOBS, EXEC_OUTPUT_LIMIT, JOB_ID, JOB_OUTPUT_DEFAULT,
                   JOB_OUTPUT_MAX, MAX_JOBS, MAX_WAIT_SECONDS, JobManager)
from .tasks import (CHECK_NAME, CHECK_OUTPUT_BUDGET, MAX_CHANGES, MAX_CHECK_TIMEOUT,
                    MAX_CHECKS, MAX_EDITS, TASK_NAME, CheckRuns, TaskManager)
from .workspace import (MAX_OUTPUT_BYTES, MAX_PATH_CHARS, MAX_TIMEOUT, MAX_WRITE_BYTES,
                        WORKSPACE_NAME, Workspace)
from ..core import ToolError
from ..modules import Module, ModuleError

MODULE_NAME = "agent_harness"
MODULE_VERSION = "2"

READ_PERMISSION = "workspace.read"
WRITE_PERMISSION = "workspace.write"
EXEC_PERMISSION = "process.exec"

_WORKSPACE_REF = {
    "type": "object",
    "properties": {
        "root": {"type": "string", "minLength": 1, "maxLength": 4096},
        "description": {"type": "string", "maxLength": 200},
        "read": {
            "type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 256},
            "minItems": 1, "maxItems": 100,
        },
        "write": {
            "type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 256},
            "minItems": 0, "maxItems": 100,
        },
        "exclude": {
            "type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 256},
            "minItems": 0, "maxItems": 100,
        },
        "commands": {
            "type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 256},
            "minItems": 0, "maxItems": 64,
        },
        "shell": {
            "type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 256},
            "minItems": 1, "maxItems": 8,
        },
        "checks": {
            "type": "object",
            "maxProperties": MAX_CHECKS,
            "patternProperties": {
                "^" + CHECK_NAME + r"\Z": {
                    "type": "object",
                    "properties": {
                        "argv": {
                            "type": "array",
                            "items": {"type": "string", "minLength": 1,
                                      "maxLength": 4096},
                            "minItems": 1, "maxItems": 128,
                        },
                        "timeout": {"type": "integer", "minimum": 1,
                                    "maximum": MAX_CHECK_TIMEOUT},
                        "env": {
                            "type": "object", "maxProperties": 32,
                            "additionalProperties": {"type": "string",
                                                     "maxLength": 4096},
                        },
                    },
                    "required": ["argv"],
                    "additionalProperties": False,
                },
            },
            "additionalProperties": False,
        },
        "timeout": {"type": "integer", "minimum": 1, "maximum": MAX_TIMEOUT},
        "max_output": {"type": "integer", "minimum": 1024, "maximum": MAX_OUTPUT_BYTES},
        "tasks": {
            "type": "object",
            "properties": {
                "worktrees": {"type": "string", "minLength": 1, "maxLength": 4096},
                "base": {"type": "string", "minLength": 1, "maxLength": 200},
                "checks": {
                    "type": "object",
                    "maxProperties": MAX_CHECKS,
                    "patternProperties": {
                        "^" + CHECK_NAME + r"\Z": {
                            "type": "object",
                            "properties": {
                                "argv": {
                                    "type": "array",
                                    "items": {"type": "string", "minLength": 1,
                                              "maxLength": 4096},
                                    "minItems": 1, "maxItems": 128,
                                },
                                "timeout": {"type": "integer", "minimum": 1,
                                            "maximum": MAX_CHECK_TIMEOUT},
                                "env": {
                                    "type": "object", "maxProperties": 32,
                                    "additionalProperties": {"type": "string",
                                                             "maxLength": 4096},
                                },
                            },
                            "required": ["argv"],
                            "additionalProperties": False,
                        },
                    },
                    "additionalProperties": False,
                },
            },
            "required": ["worktrees"],
            "additionalProperties": False,
        },
    },
    "required": ["root"],
    "additionalProperties": False,
}

AGENT_HARNESS_CONFIG_SCHEMA = {
    "type": "object",
    "properties": {
        "workspaces": {
            "type": "object",
            "minProperties": 1,
            "maxProperties": 32,
            "patternProperties": {
                r"^[a-z][a-z0-9_-]{0,31}\Z": _WORKSPACE_REF,
            },
            "additionalProperties": False,
        },
        "max_jobs": {"type": "integer", "minimum": 1, "maximum": MAX_JOBS},
    },
    "required": ["workspaces"],
    "additionalProperties": False,
}


def harness_permissions(config):
    """Declared permissions inferred from a raw module configuration."""
    permissions = [READ_PERMISSION]
    workspaces = config.get("workspaces") if isinstance(config, dict) else None
    values = list(workspaces.values()) if isinstance(workspaces, dict) else []
    if any(isinstance(item, dict) and item.get("write") for item in values):
        permissions.append(WRITE_PERMISSION)
    if any(isinstance(item, dict) and (
            item.get("commands") or item.get("shell") or item.get("checks")
            or (isinstance(item.get("tasks"), dict) and item["tasks"].get("checks")))
           for item in values):
        permissions.append(EXEC_PERMISSION)
    return tuple(permissions)


class AgentHarness:
    """Runtime behind ``agent.*``: workspaces, bounded file tools and shell jobs."""

    def __init__(self, config, *, home=None):
        if not isinstance(config, dict) or set(config) - {"workspaces", "max_jobs"}:
            raise ValueError("invalid agent harness configuration")
        workspaces = config.get("workspaces")
        if not isinstance(workspaces, dict) or not 1 <= len(workspaces) <= 32:
            raise ValueError("invalid agent harness workspaces")
        max_jobs = config.get("max_jobs", DEFAULT_MAX_JOBS)
        if type(max_jobs) is not int or not 1 <= max_jobs <= MAX_JOBS:
            raise ValueError("invalid agent harness max_jobs")
        self.workspaces = {}
        for alias, raw in workspaces.items():
            if not isinstance(alias, str) or not alias:
                raise ValueError("invalid workspace alias")
            self.workspaces[alias] = Workspace(alias, raw, home=home)
        self.max_jobs = max_jobs
        self.jobs = JobManager(max_jobs=max_jobs)
        self.runs = CheckRuns(self.jobs)
        self.tasks = {alias: TaskManager(workspace, self.runs)
                      for alias, workspace in self.workspaces.items()
                      if workspace.tasks is not None}

    def close(self):
        self.runs.close()  # also closes the job manager

    # -- helpers ---------------------------------------------------------

    def _workspace(self, alias):
        if not isinstance(alias, str):
            raise ToolError("invalid_arguments")
        workspace = self.workspaces.get(alias)
        if workspace is None:
            raise ToolError("workspace_not_found")
        return workspace

    def _tasks_for(self, alias):
        self._workspace(alias)
        if alias not in self.tasks:
            raise ToolError("tasks_not_enabled")
        return self.tasks[alias]

    def _readable(self, arguments):
        """The configured root, or the worktree of the requested task."""
        if "task" in arguments:
            return self._tasks_for(arguments["workspace"]).find(arguments["task"])[0]
        return self._workspace(arguments["workspace"])

    def _direct(self, arguments):
        workspace = self._workspace(arguments["workspace"])
        if workspace.tasks is not None:
            raise ToolError("task_required")  # changes go through agent.apply
        return workspace

    def _apply(self, arguments):
        return self._tasks_for(arguments["workspace"]).apply(
            arguments["task"], arguments["changes"], checks=arguments.get("checks"),
            message=arguments.get("message"), wait=arguments.get("wait", 10))

    def _task_status(self, arguments):
        return self._tasks_for(arguments["workspace"]).status(
            arguments["task"], offset=arguments.get("offset", 0),
            limit=arguments.get("limit", 8000), wait=arguments.get("wait", 0))

    def _task_list(self, arguments):
        return {"workspace": arguments["workspace"],
                "tasks": self._tasks_for(arguments["workspace"]).names()}

    def _info(self, arguments):
        return {
            "module": MODULE_NAME,
            "version": MODULE_VERSION,
            "workspaces": [workspace.public_info()
                           for workspace in self.workspaces.values()],
            "max_jobs": self.max_jobs,
            "job_storage": "memory_only",
        }

    def _list(self, arguments):
        workspace = self._readable(arguments)
        return workspace.list_entries(
            arguments.get("path", ""),
            recursive=arguments.get("recursive", False),
            offset=arguments.get("offset", 0),
            limit=arguments.get("limit", 200),
            glob=arguments.get("glob"),
            names_only=arguments.get("names_only", False),
        )

    def _read(self, arguments):
        workspace = self._readable(arguments)
        return workspace.read_text(
            arguments["path"],
            offset=arguments.get("offset", 0),
            limit=arguments.get("limit", 8000),
            start_line=arguments.get("start_line"),
            end_line=arguments.get("end_line"),
        )

    def _search(self, arguments):
        workspace = self._readable(arguments)
        return workspace.search(
            arguments["query"],
            path=arguments.get("path", ""),
            case_sensitive=arguments.get("case_sensitive", False),
            offset=arguments.get("offset", 0),
            limit=arguments.get("limit", 25),
        )

    def _write(self, arguments):
        workspace = self._direct(arguments)
        return workspace.write_text(
            arguments["path"], arguments["content"],
            overwrite=arguments.get("overwrite", False),
            expected_sha256=arguments.get("expected_sha256"),
        )

    def _edit(self, arguments):
        workspace = self._direct(arguments)
        return workspace.edit_text(
            arguments["path"], arguments["old_text"], arguments["new_text"],
            replace_all=arguments.get("replace_all", False),
            expected_sha256=arguments.get("expected_sha256"),
        )

    def _exec(self, arguments):
        workspace = self._workspace(arguments["workspace"])
        has_argv = "argv" in arguments
        has_command = "command" in arguments
        if has_argv == has_command:
            raise ToolError("invalid_arguments")
        if has_argv:
            argv = arguments["argv"]
            if not isinstance(argv, list) or not 1 <= len(argv) <= 128:
                raise ToolError("invalid_arguments")
            for item in argv:
                if not isinstance(item, str) or not 1 <= len(item) <= 4096:
                    raise ToolError("invalid_arguments")
                if any(ord(char) < 32 or ord(char) == 127 for char in item):
                    raise ToolError("invalid_arguments")
            if not workspace.command_allowed(argv[0]):
                raise ToolError("command_not_allowed")
            process_argv = list(argv)
        else:
            command = arguments["command"]
            if not isinstance(command, str) or not 1 <= len(command) <= 4000:
                raise ToolError("invalid_arguments")
            if any(ord(char) < 32 and char not in "\t\n\r" or ord(char) == 127
                   for char in command) or "\0" in command:
                raise ToolError("invalid_arguments")
            if workspace.shell is None:
                raise ToolError("shell_not_allowed")
            process_argv = list(workspace.shell) + [command]
        cwd = workspace.resolve_cwd(arguments.get("cwd", ""))
        timeout = arguments.get("timeout", workspace.timeout)
        if type(timeout) is not int or not 1 <= timeout <= workspace.timeout:
            raise ToolError("invalid_arguments")
        wait = arguments.get("wait", 5)
        if type(wait) is not int or not 0 <= wait <= MAX_WAIT_SECONDS:
            raise ToolError("invalid_arguments")
        job_id = self.jobs.start(workspace.alias, process_argv, cwd,
                                 timeout=timeout, max_output=workspace.max_output)
        if wait:
            self.jobs.wait(job_id, wait)
        result = self.jobs.status(job_id, offset=0, limit=EXEC_OUTPUT_LIMIT)
        return {
            "job_id": result["job_id"],
            "workspace": result["workspace"],
            "status": result["status"],
            "exit_code": result["exit_code"],
            "output": result["output"],
            "offset": result["offset"],
            "next": result["next"],
            "output_bytes": result["output_bytes"],
            "output_truncated": result["output_truncated"],
            "timeout": result["timeout"],
        }

    def _check(self, arguments):
        workspace = self._workspace(arguments["workspace"])
        names = arguments.get("checks")
        if names is None:
            names = list(workspace.checks)
        elif (not isinstance(names, list) or not names
              or any(not isinstance(name, str) for name in names)
              or len(set(names)) != len(names)):
            raise ToolError("invalid_arguments")
        if not names:
            raise ToolError("check_not_found")
        for name in names:
            if name not in workspace.checks:
                raise ToolError("check_not_found")
        wait = arguments.get("wait", 10)
        if type(wait) is not int or not 0 <= wait <= MAX_WAIT_SECONDS:
            raise ToolError("invalid_arguments")
        deadline = time.monotonic() + wait
        results = []
        for name in names:
            spec = workspace.checks[name]
            job_id = self.jobs.start(
                workspace.alias, spec["argv"], workspace.root,
                timeout=spec["timeout"], max_output=workspace.max_output,
                env=spec["env"], tail=True)
            remaining = deadline - time.monotonic()
            if remaining > 0:
                self.jobs.wait(job_id, min(MAX_WAIT_SECONDS, int(remaining)))
            status = self.jobs.status(job_id, tail=CHECK_OUTPUT_BUDGET)
            results.append({
                "name": name,
                "status": status["status"],
                "exit_code": status["exit_code"],
                "job_id": job_id,
                "output": status["output"],
                "output_truncated": status["output_truncated"],
            })
        states = {item["status"] for item in results}
        if "running" in states:
            state = "running"
        elif all(item["status"] == "exited" and item["exit_code"] == 0 for item in results):
            state = "passed"
        else:
            state = "failed"
        return {"workspace": workspace.alias, "state": state, "results": results}

    def _jobs(self, arguments):
        workspace = arguments.get("workspace")
        if workspace is not None and workspace not in self.workspaces:
            raise ToolError("workspace_not_found")
        return self.jobs.list(workspace=workspace, limit=arguments.get("limit", 20))

    def _job_status(self, arguments):
        return self.jobs.status(
            arguments["job_id"],
            offset=arguments.get("offset", 0),
            limit=arguments.get("limit", JOB_OUTPUT_DEFAULT),
        )

    def _job_cancel(self, arguments):
        return self.jobs.cancel(arguments["job_id"])

    # -- registration ----------------------------------------------------

    def definitions(self):
        workspace_arg = {"type": "string", "minLength": 1, "maxLength": 32,
                         "pattern": r"^[a-z][a-z0-9_-]{0,31}\Z"}
        relative_path = {"type": "string", "maxLength": MAX_PATH_CHARS}
        required_path = {"type": "string", "minLength": 1, "maxLength": MAX_PATH_CHARS}
        sha256 = {"type": "string", "pattern": r"^[0-9a-f]{64}\Z"}
        job_id = {"type": "string", "pattern": r"^j[0-9a-f]{32}\Z"}
        task = {"type": "string", "minLength": 1, "maxLength": 40,
                "pattern": "^" + TASK_NAME + r"\Z"}
        # Only offered when some workspace has tasks; other schemas stay unchanged.
        in_task = {"task": task} if self.tasks else {}

        def schema(properties, required=()):
            return {
                "type": "object",
                "properties": properties,
                "required": list(required),
                "additionalProperties": False,
            }

        return [
            (
                "agent.info",
                self._info,
                ("List operator-configured workspaces and their capabilities (read, "
                 "write, exec, explicit shell, allowed argv[0] command tokens, timeout, "
                 "output cap). Use returned command tokens verbatim as argv[0]. Does not "
                 "expose workspace roots or read/write/exclude patterns."),
                schema({}),
                True,
            ),
            (
                "agent.list",
                self._list,
                ("List readable files and directories inside a configured workspace. "
                 "Paths are workspace-relative with '/' separators. Skips symlinks, "
                 "blocked secret paths, build/tool caches (__pycache__, node_modules, "
                 "dist, .venv, ...) and entries outside read patterns. Supports "
                 "non-recursive or recursive pagination, optional glob filtering and "
                 "names_only=true to return just path strings."),
                schema({
                    "workspace": workspace_arg,
                    **in_task,
                    "path": relative_path,
                    "recursive": {"type": "boolean"},
                    "offset": {"type": "integer", "minimum": 0, "maximum": 100000},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                    "glob": {"type": "string", "minLength": 1, "maxLength": 256},
                    "names_only": {"type": "boolean"},
                }, ("workspace",)),
                True,
            ),
            (
                "agent.read",
                self._read,
                ("Read a UTF-8 text file in pages from a configured workspace. "
                 "Returns the full-file sha256 for optimistic concurrency (pass it as "
                 "expected_sha256 to agent.write/agent.edit). Use offset/limit as "
                 "character pagination, or start_line/end_line (1-based, inclusive) "
                 "to read exact lines; files over 2,000,000 bytes, binary files and "
                 "blocked secret paths are rejected."),
                schema({
                    "workspace": workspace_arg,
                    **in_task,
                    "path": required_path,
                    "offset": {"type": "integer", "minimum": 0, "maximum": 2000000},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 16000},
                    "start_line": {"type": "integer", "minimum": 1, "maximum": 2000000},
                    "end_line": {"type": "integer", "minimum": 1, "maximum": 2000000},
                }, ("workspace", "path")),
                True,
            ),
            (
                "agent.search",
                self._search,
                ("Case-insensitive substring search (optional case_sensitive) across "
                 "readable UTF-8 workspace files. Scans at most 500 files, 20 MB and "
                 "250 kB per file; returns path, 1-based line and a 200-character excerpt. "
                 "Paging uses offset and limit; check truncated and skipped_files."),
                schema({
                    "workspace": workspace_arg,
                    "query": {"type": "string", "minLength": 1, "maxLength": 200},
                    **in_task,
                    "path": relative_path,
                    "case_sensitive": {"type": "boolean"},
                    "offset": {"type": "integer", "minimum": 0, "maximum": 10000},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                }, ("workspace", "query")),
                True,
            ),
            (
                "agent.write",
                self._write,
                ("Create a UTF-8 text file or replace an existing file in a writable "
                 "workspace path. New files require no flag; existing files require "
                 "overwrite=true or expected_sha256 from a previous read/edit result. "
                 "Parent directories are created. Returns byte count and sha256."),
                schema({
                    "workspace": workspace_arg,
                    "path": required_path,
                    "content": {"type": "string", "maxLength": MAX_WRITE_BYTES},
                    "overwrite": {"type": "boolean"},
                    "expected_sha256": sha256,
                }, ("workspace", "path", "content")),
                False,
            ),
            (
                "agent.edit",
                self._edit,
                ("Exact text replacement in an existing writable UTF-8 workspace file. "
                 "old_text must match exactly once unless replace_all=true; otherwise "
                 "edit_no_match/edit_not_unique is returned. Pass expected_sha256 to "
                 "reject stale content. Files up to 1,000,000 bytes; returns new sha256."),
                schema({
                    "workspace": workspace_arg,
                    "path": required_path,
                    "old_text": {"type": "string", "minLength": 1, "maxLength": 12000},
                    "new_text": {"type": "string", "maxLength": 12000},
                    "replace_all": {"type": "boolean"},
                    "expected_sha256": sha256,
                }, ("workspace", "path", "old_text", "new_text")),
                False,
            ),
            (
                "agent.exec",
                self._exec,
                ("Start a bounded command job in a configured workspace. Provide either "
                 "argv (no shell; argv[0] must be operator-allowed) or command (needs a "
                 "configured shell). Runs asynchronously in the gateway, waits up to wait "
                 "seconds (0-20), returns job_id/status/output (first page up to 32000 "
                 "chars) and next offset. Use agent.job_status (limit up to 64000) or "
                 "agent.job_cancel. timeout must not exceed the workspace limit."),
                {
                    **schema({
                        "workspace": workspace_arg,
                        "argv": {
                            "type": "array",
                            "items": {"type": "string", "minLength": 1, "maxLength": 4096},
                            "minItems": 1, "maxItems": 128,
                        },
                        "command": {"type": "string", "minLength": 1, "maxLength": 4000},
                        "cwd": relative_path,
                        "timeout": {"type": "integer", "minimum": 1, "maximum": MAX_TIMEOUT},
                        "wait": {"type": "integer", "minimum": 0, "maximum": MAX_WAIT_SECONDS},
                    }, ("workspace",)),
                    "oneOf": [
                        {"required": ["argv"]},
                        {"required": ["command"]},
                    ],
                },
                False,
            ),
            (
                "agent.check",
                self._check,
                ("Run operator-configured named check presets of a workspace in order "
                 "(agent.info lists names). The model never supplies a command. Args: "
                 "workspace, optional checks (names; default all), wait (0-20 s). Returns "
                 "state, per-check status/exit_code/job_id and output tail; poll a "
                 "running check with agent.job_status."),
                schema({
                    "workspace": workspace_arg,
                    "checks": {
                        "type": "array", "minItems": 1, "maxItems": MAX_CHECKS,
                        "uniqueItems": True,
                        "items": {"type": "string", "pattern": "^" + CHECK_NAME + r"\Z"},
                    },
                    "wait": {"type": "integer", "minimum": 0, "maximum": MAX_WAIT_SECONDS},
                }, ("workspace",)),
                False,
            ),
            (
                "agent.job_status",
                self._job_status,
                ("Return one job's status, exit_code and bounded output page. offset is "
                 "a character offset; limit is 1-64000 (default 16000). For a running job next is always "
                 "an integer to poll from (it advances past returned text and stays at "
                 "the current end when no new output exists); for a finished job next is "
                 "null when all stored output has been returned."),
                schema({
                    "job_id": job_id,
                    "offset": {"type": "integer", "minimum": 0, "maximum": 10000000},
                    "limit": {"type": "integer", "minimum": 1, "maximum": JOB_OUTPUT_MAX},
                }, ("job_id",)),
                True,
            ),
            (
                "agent.jobs",
                self._jobs,
                ("List recent in-memory command jobs for this gateway process, newest "
                 "first (optional workspace filter, limit 1-50). Job history and output "
                 "are not persisted across gateway restarts."),
                schema({
                    "workspace": workspace_arg,
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                }),
                True,
            ),
            (
                "agent.job_cancel",
                self._job_cancel,
                ("Request cancellation of a running command job and terminate its "
                 "process tree. Returns the current job status; finished jobs are "
                 "returned unchanged."),
                schema({"job_id": job_id}, ("job_id",)),
                False,
            ),
            (
                "agent.apply",
                self._apply,
                ("Apply one multi-file change to an isolated task branch, then run the "
                 "configured checks. All or nothing: on applied=false nothing changed; fix "
                 "every entry in problems (nearest shows the current text) and resend. Each "
                 "change has path and exactly one of edits, content or delete=true. A new "
                 "task name starts from the base commit; reuse the name to continue. checks "
                 "defaults to all, [] skips; changes=[] only runs them. Poll "
                 "agent.task_status."),
                schema({
                    "workspace": workspace_arg,
                    "task": task,
                    "changes": {
                        "type": "array", "maxItems": MAX_CHANGES,
                        "items": schema({
                            "path": required_path,
                            "edits": {
                                "type": "array", "minItems": 1, "maxItems": MAX_EDITS,
                                "items": schema({
                                    "old_text": {"type": "string", "minLength": 1,
                                                 "maxLength": 40000},
                                    "new_text": {"type": "string", "maxLength": 40000},
                                    "replace_all": {"type": "boolean"},
                                }, ("old_text", "new_text")),
                            },
                            "content": {"type": "string", "maxLength": MAX_WRITE_BYTES},
                            "delete": {"type": "boolean"},
                            "overwrite": {"type": "boolean"},
                            "expected_sha256": sha256,
                        }, ("path",)),
                    },
                    "checks": {
                        "type": "array", "maxItems": MAX_CHECKS, "uniqueItems": True,
                        "items": {"type": "string", "pattern": "^" + CHECK_NAME + r"\Z"},
                    },
                    "message": {"type": "string", "minLength": 1, "maxLength": 1000,
                                "pattern": r"^[^\x00]*\S[^\x00]*\Z"},
                    "wait": {"type": "integer", "minimum": 0, "maximum": MAX_WAIT_SECONDS},
                }, ("workspace", "task", "changes")),
                False,
            ),
            (
                "agent.task_status",
                self._task_status,
                ("Show one task: changed files, unified diff against its base commit (paged "
                 "with offset/limit and next) and the latest check results with the end of "
                 "their output. Use wait (0-20 seconds) to let running checks finish. "
                 "checks.stale means they ran for an older commit; uncommitted lists tracked "
                 "files changed outside agent.apply."),
                schema({
                    "workspace": workspace_arg,
                    "task": task,
                    "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 16000},
                    "wait": {"type": "integer", "minimum": 0, "maximum": MAX_WAIT_SECONDS},
                }, ("workspace", "task")),
                True,
            ),
            (
                "agent.tasks",
                self._task_list,
                ("List existing agent tasks of a workspace, most recently changed first. "
                 "Only the operator merges or removes tasks, locally with Git."),
                schema({"workspace": workspace_arg}, ("workspace",)),
                True,
            ),
        ]

    def register(self, registry):
        writable = any(workspace.writable for workspace in self.workspaces.values())
        executable = any(workspace.executable for workspace in self.workspaces.values())
        workspace_checks = any(workspace.checks for workspace in self.workspaces.values())
        write_tools = frozenset(("agent.write", "agent.edit"))
        job_tools = frozenset(("agent.job_status", "agent.jobs", "agent.job_cancel"))
        task_tools = frozenset(("agent.apply", "agent.task_status", "agent.tasks"))
        checks = any(manager.config.checks for manager in self.tasks.values())
        for name, handler, description, schema, read_only in self.definitions():
            if name in write_tools and not writable:
                continue
            if name == "agent.exec" and not executable:
                continue
            if name == "agent.check" and not workspace_checks:
                continue
            if name in job_tools and not (executable or checks or workspace_checks):
                continue
            if name in task_tools and not self.tasks:
                continue
            registry.add(
                name, handler, description, schema,
                enabled=True, read_only=read_only, writes_local=not read_only,
            )


class AgentHarnessModule(Module):
    """Primus Gateway module exposing the local agent harness (``agent.*``)."""

    name = MODULE_NAME
    version = MODULE_VERSION
    description = ("Agentic workspace harness for external chat models: configured "
                   "file read/write/edit/search and bounded local command jobs.")
    requires = ()
    permissions = (READ_PERMISSION,)
    config_schema = AGENT_HARNESS_CONFIG_SCHEMA

    def __init__(self):
        super().__init__()
        self.harness = None

    def configure(self, config):
        super().configure(config)
        previous = self.harness
        self.harness = None
        if previous is not None:
            previous.close()
        try:
            harness = AgentHarness(config)
        except (OSError, RuntimeError, ValueError, TypeError):
            raise ValueError("invalid agent harness configuration") from None
        self.harness = harness
        self.permissions = harness_permissions(config)

    def register(self, registry):
        if self.harness is None:
            raise ModuleError("not_configured")
        self.harness.register(registry)

    def close(self):
        if self.harness is not None:
            self.harness.close()
