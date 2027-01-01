"""GitHub REST module (``github.*``) for Primus Gateway.

Operations are transport-neutral: the same tools work over stdin, Google
Docs/Sheets, REST and MCP.  Repository aliases and write flags come only from
local module configuration; request arguments never select arbitrary URLs or
credentials.  Tokens live in the OS credential store behind a reference.
"""
from __future__ import annotations

import re

from ..core import ToolError
from ..modules import Module, ModuleError
from .client import GitHubClient, _next_page, normalize_api_url, repo_path
from .credentials import CredentialStore, REF as CREDENTIAL_REF

MODULE_NAME = "github"
MODULE_VERSION = "1"
NETWORK_PERMISSION = "network.access"
READ_PERMISSION = "repository.read"
WRITE_PERMISSION = "repository.write"
CREDENTIAL_PERMISSION = "credential.read"

REPO_ALIAS = r"[a-z][a-z0-9_-]{0,31}"
REPO_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}\Z")
ALIAS_RE = re.compile(REPO_ALIAS + r"\Z")
DEFAULT_API_URL = "https://api.github.com"
MAX_BODY_CHARS = 12000
MAX_COMMENT_CHARS = 4000
MAX_PATCH_CHARS = 4000

GITHUB_CONFIG_SCHEMA = {
    "type": "object",
    "properties": {
        "api_url": {"type": "string", "minLength": 1, "maxLength": 512},
        "credential_ref": {"type": "string", "pattern": r"^[0-9a-f]{32}\Z"},
        "timeout": {"type": "integer", "minimum": 3, "maximum": 60},
        "repositories": {
            "type": "object",
            "minProperties": 1,
            "maxProperties": 32,
            "patternProperties": {
                r"^[a-z][a-z0-9_-]{0,31}\Z": {
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string", "minLength": 1, "maxLength": 100},
                        "repo": {"type": "string", "minLength": 1, "maxLength": 100},
                        "description": {"type": "string", "maxLength": 200},
                        "write": {"type": "boolean"},
                    },
                    "required": ["owner", "repo"],
                    "additionalProperties": False,
                }
            },
            "additionalProperties": False,
        },
    },
    "required": ["repositories"],
    "additionalProperties": False,
}


def _has_control(value):
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def github_permissions(config):
    """Declared permissions inferred from raw module configuration."""
    permissions = [NETWORK_PERMISSION, READ_PERMISSION]
    repositories = config.get("repositories") if isinstance(config, dict) else None
    values = list(repositories.values()) if isinstance(repositories, dict) else []
    if any(isinstance(item, dict) and item.get("write") is True for item in values):
        permissions.append(WRITE_PERMISSION)
    if isinstance(config, dict) and config.get("credential_ref"):
        permissions.append(CREDENTIAL_PERMISSION)
    return tuple(permissions)


class RepositorySpec:
    __slots__ = ("alias", "owner", "repo", "description", "write")

    def __init__(self, alias, owner, repo, description, write):
        self.alias = alias
        self.owner = owner
        self.repo = repo
        self.description = description
        self.write = write

    def public_info(self):
        return {"alias": self.alias, "description": self.description,
                "read": True, "write": self.write}

    def path(self, suffix=""):
        return repo_path(self.owner, self.repo, suffix)


def _login(user):
    return user.get("login") if isinstance(user, dict) and isinstance(user.get("login"), str) else None


def _labels(items):
    if not isinstance(items, list):
        return []
    result = []
    for item in items[:50]:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            result.append(item["name"])
        elif isinstance(item, str):
            result.append(item)
    return result


def _truncate(value, limit):
    if not isinstance(value, str):
        return "", False
    if len(value) > limit:
        return value[:limit], True
    return value, False


def _issue_summary(item):
    if not isinstance(item, dict):
        raise ToolError("github_protocol_error")
    return {
        "number": item.get("number"),
        "title": item.get("title", ""),
        "state": item.get("state"),
        "state_reason": item.get("state_reason"),
        "author": _login(item.get("user")),
        "labels": _labels(item.get("labels")),
        "comments": item.get("comments", 0),
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "html_url": item.get("html_url"),
        "is_pull_request": isinstance(item.get("pull_request"), dict),
    }


def _issue_detail(item):
    result = _issue_summary(item)
    body, cut = _truncate(item.get("body"), MAX_BODY_CHARS)
    result["body"] = body
    result["body_truncated"] = cut
    result["assignees"] = [_login(value) for value in item.get("assignees", [])
                           if isinstance(value, dict) and _login(value)][:20] \
        if isinstance(item.get("assignees"), list) else []
    milestone = item.get("milestone")
    result["milestone"] = milestone.get("title") if isinstance(milestone, dict) else None
    result["closed_at"] = item.get("closed_at")
    return result


def _comment_summary(item):
    if not isinstance(item, dict):
        raise ToolError("github_protocol_error")
    body, cut = _truncate(item.get("body"), MAX_COMMENT_CHARS)
    return {
        "id": item.get("id"),
        "author": _login(item.get("user")),
        "body": body,
        "body_truncated": cut,
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "html_url": item.get("html_url"),
    }


def _pr_summary(item):
    if not isinstance(item, dict):
        raise ToolError("github_protocol_error")
    head = item.get("head") if isinstance(item.get("head"), dict) else {}
    base = item.get("base") if isinstance(item.get("base"), dict) else {}
    return {
        "number": item.get("number"),
        "title": item.get("title", ""),
        "state": item.get("state"),
        "draft": bool(item.get("draft")),
        "author": _login(item.get("user")),
        "head_ref": head.get("ref"),
        "head_sha": head.get("sha"),
        "base_ref": base.get("ref"),
        "base_sha": base.get("sha"),
        "merged_at": item.get("merged_at"),
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "html_url": item.get("html_url"),
    }


def _pr_detail(item):
    result = _pr_summary(item)
    body, cut = _truncate(item.get("body"), MAX_BODY_CHARS)
    result.update({
        "body": body,
        "body_truncated": cut,
        "labels": _labels(item.get("labels")),
        "merged": bool(item.get("merged")),
        "mergeable": item.get("mergeable"),
        "commits": item.get("commits"),
        "additions": item.get("additions"),
        "deletions": item.get("deletions"),
        "changed_files": item.get("changed_files"),
        "requested_reviewers": [
            _login(value) for value in item.get("requested_reviewers", [])
            if isinstance(value, dict) and _login(value)
        ][:20] if isinstance(item.get("requested_reviewers"), list) else [],
    })
    return result


def _pr_file_summary(item):
    if not isinstance(item, dict):
        raise ToolError("github_protocol_error")
    patch, cut = _truncate(item.get("patch"), MAX_PATCH_CHARS)
    return {
        "filename": item.get("filename"),
        "status": item.get("status"),
        "additions": item.get("additions"),
        "deletions": item.get("deletions"),
        "changes": item.get("changes"),
        "patch": patch,
        "patch_truncated": cut,
    }


def _run_summary(item):
    if not isinstance(item, dict):
        raise ToolError("github_protocol_error")
    return {
        "id": item.get("id"),
        "name": item.get("name"),
        "display_title": item.get("display_title"),
        "workflow_id": item.get("workflow_id"),
        "run_number": item.get("run_number"),
        "run_attempt": item.get("run_attempt"),
        "event": item.get("event"),
        "status": item.get("status"),
        "conclusion": item.get("conclusion"),
        "head_branch": item.get("head_branch"),
        "head_sha": item.get("head_sha"),
        "actor": _login(item.get("actor")),
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "html_url": item.get("html_url"),
    }


def _job_summary(item):
    if not isinstance(item, dict):
        raise ToolError("github_protocol_error")
    steps = []
    if isinstance(item.get("steps"), list):
        for step in item["steps"][:50]:
            if isinstance(step, dict):
                steps.append({
                    "number": step.get("number"),
                    "name": step.get("name"),
                    "status": step.get("status"),
                    "conclusion": step.get("conclusion"),
                })
    return {
        "id": item.get("id"),
        "run_id": item.get("run_id"),
        "name": item.get("name"),
        "status": item.get("status"),
        "conclusion": item.get("conclusion"),
        "started_at": item.get("started_at"),
        "completed_at": item.get("completed_at"),
        "runner_name": item.get("runner_name"),
        "html_url": item.get("html_url"),
        "steps": steps,
    }


ISSUE_COMPACT_KEYS = ("number", "state", "labels", "title", "updated_at")
PR_COMPACT_KEYS = ("number", "state", "draft", "title", "head_ref", "base_ref", "updated_at")
RUN_COMPACT_KEYS = ("id", "name", "status", "conclusion", "head_branch", "head_sha", "updated_at")


def _summaries(items, summarize, arguments, compact_keys):
    """Apply optional compact presets / explicit field lists to list results."""
    compact = arguments.get("compact", False)
    fields = arguments.get("fields")
    if type(compact) is not bool:
        raise ToolError("invalid_arguments")
    if fields is not None and (not isinstance(fields, list) or not fields
                               or len(fields) > 32
                               or any(not isinstance(field, str) or not 1 <= len(field) <= 64
                                      for field in fields)
                               or len(set(fields)) != len(fields)):
        raise ToolError("invalid_arguments")
    result = []
    for item in items:
        summary = summarize(item)
        if compact:
            summary = {key: summary[key] for key in compact_keys if key in summary}
        if fields is not None:
            unknown = [key for key in fields if key not in summary]
            if unknown:
                raise ToolError("invalid_arguments")
            summary = {key: summary[key] for key in fields}
        result.append(summary)
    return result


class GitHubService:
    """Workspace-independent service behind ``github.*`` operations."""

    def __init__(self, config, *, credential_store=None):
        if not isinstance(config, dict) or set(config) - {"api_url", "credential_ref",
                                                          "timeout", "repositories"}:
            raise ValueError("invalid GitHub module configuration")
        repositories = config.get("repositories")
        if not isinstance(repositories, dict) or not 1 <= len(repositories) <= 32:
            raise ValueError("invalid GitHub repositories")
        self.repositories = {}
        for alias, raw in repositories.items():
            if not isinstance(alias, str) or not ALIAS_RE.fullmatch(alias):
                raise ValueError("invalid repository alias")
            if not isinstance(raw, dict) or not {"owner", "repo"} <= set(raw) \
                    or set(raw) - {"owner", "repo", "description", "write"}:
                raise ValueError("invalid repository configuration")
            owner, name = raw.get("owner"), raw.get("repo")
            if (not isinstance(owner, str) or not REPO_PART.fullmatch(owner)
                    or not isinstance(name, str) or not REPO_PART.fullmatch(name)):
                raise ValueError("invalid repository owner/name")
            description = raw.get("description", "")
            if (not isinstance(description, str) or len(description) > 200
                    or _has_control(description)):
                raise ValueError("invalid repository description")
            write = raw.get("write", False)
            if type(write) is not bool:
                raise ValueError("invalid repository write flag")
            self.repositories[alias] = RepositorySpec(alias, owner, name, description, write)
        self.api_url = normalize_api_url(config.get("api_url", DEFAULT_API_URL))
        self.credential_ref = config.get("credential_ref")
        if self.credential_ref is not None and (
                not isinstance(self.credential_ref, str)
                or not CREDENTIAL_REF.fullmatch(self.credential_ref)):
            raise ValueError("invalid GitHub credential reference")
        timeout = config.get("timeout", 20)
        if type(timeout) is not int or not 3 <= timeout <= 60:
            raise ValueError("invalid GitHub timeout")
        self._credential_store = credential_store
        self._token = None
        self.client = GitHubClient(
            self.api_url,
            token_provider=(self._load_token if self.credential_ref else None),
            timeout=timeout,
        )

    def close(self):
        self.client.close()

    def _load_token(self):
        if self._token is not None:
            return self._token
        try:
            if self._credential_store is None:
                self._credential_store = CredentialStore()
            token = self._credential_store.get(self.api_url, self.credential_ref)
        except Exception:
            raise ToolError("github_auth_unavailable") from None
        self._token = token
        return token

    def _repo(self, alias):
        if not isinstance(alias, str):
            raise ToolError("invalid_arguments")
        repository = self.repositories.get(alias)
        if repository is None:
            raise ToolError("repository_not_found")
        return repository

    def _writable(self, alias):
        repository = self._repo(alias)
        if not repository.write:
            raise ToolError("repository_read_only")
        return repository

    @staticmethod
    def _expect_dict(value):
        if not isinstance(value, dict):
            raise ToolError("github_protocol_error")
        return value

    @staticmethod
    def _expect_list(value):
        if not isinstance(value, list):
            raise ToolError("github_protocol_error")
        return value

    # -- info and issues -------------------------------------------------

    def info(self, arguments):
        return {
            "module": MODULE_NAME,
            "version": MODULE_VERSION,
            "repositories": [repo.public_info() for repo in self.repositories.values()],
            "credential_configured": self.credential_ref is not None,
            "write_enabled": any(repo.write for repo in self.repositories.values()),
        }

    def issue_list(self, arguments):
        repo = self._repo(arguments["repo"])
        state = arguments.get("state", "open")
        limit = arguments.get("limit", 20)
        page = arguments.get("page", 1)
        data, headers = self.client.request_json(
            "GET", repo.path("/issues"),
            query={"state": state, "per_page": limit, "page": page})
        items = self._expect_list(data)
        return {"repo": repo.alias, "state": state,
                "issues": _summaries(items, _issue_summary, arguments, ISSUE_COMPACT_KEYS),
                "next": _next_page(headers)}

    def issue_get(self, arguments):
        repo = self._repo(arguments["repo"])
        data, _ = self.client.request_json(
            "GET", repo.path("/issues/" + str(arguments["number"])))
        return {"repo": repo.alias, **_issue_detail(self._expect_dict(data))}

    def issue_comments(self, arguments):
        repo = self._repo(arguments["repo"])
        data, headers = self.client.request_json(
            "GET", repo.path("/issues/" + str(arguments["number"]) + "/comments"),
            query={"per_page": arguments.get("limit", 20),
                   "page": arguments.get("page", 1)})
        items = self._expect_list(data)
        return {"repo": repo.alias, "issue_number": arguments["number"],
                "comments": [_comment_summary(item) for item in items],
                "next": _next_page(headers)}

    def issue_create(self, arguments):
        repo = self._writable(arguments["repo"])
        body = {"title": arguments["title"]}
        if "body" in arguments:
            body["body"] = arguments["body"]
        if "labels" in arguments:
            body["labels"] = list(arguments["labels"])
        data, _ = self.client.request_json(
            "POST", repo.path("/issues"), body=body, auth_required=True)
        return {"repo": repo.alias, **_issue_summary(self._expect_dict(data))}

    def issue_update(self, arguments):
        repo = self._writable(arguments["repo"])
        body = {}
        for key in ("title", "body", "state", "state_reason", "labels"):
            if key in arguments:
                body[key] = list(arguments[key]) if key == "labels" else arguments[key]
        if not body:
            raise ToolError("invalid_arguments")
        data, _ = self.client.request_json(
            "PATCH", repo.path("/issues/" + str(arguments["number"])),
            body=body, auth_required=True)
        return {"repo": repo.alias, **_issue_summary(self._expect_dict(data))}

    def issue_comment(self, arguments):
        repo = self._writable(arguments["repo"])
        data, _ = self.client.request_json(
            "POST", repo.path("/issues/" + str(arguments["number"]) + "/comments"),
            body={"body": arguments["body"]}, auth_required=True)
        return {"repo": repo.alias, "issue_number": arguments["number"],
                "comment": _comment_summary(self._expect_dict(data))}

    # -- pull requests ---------------------------------------------------

    def pr_list(self, arguments):
        repo = self._repo(arguments["repo"])
        state = arguments.get("state", "open")
        data, headers = self.client.request_json(
            "GET", repo.path("/pulls"),
            query={"state": state, "per_page": arguments.get("limit", 20),
                   "page": arguments.get("page", 1)})
        items = self._expect_list(data)
        return {"repo": repo.alias, "state": state,
                "pulls": _summaries(items, _pr_summary, arguments, PR_COMPACT_KEYS),
                "next": _next_page(headers)}

    def pr_get(self, arguments):
        repo = self._repo(arguments["repo"])
        data, _ = self.client.request_json(
            "GET", repo.path("/pulls/" + str(arguments["number"])))
        return {"repo": repo.alias, **_pr_detail(self._expect_dict(data))}

    def pr_files(self, arguments):
        repo = self._repo(arguments["repo"])
        data, headers = self.client.request_json(
            "GET", repo.path("/pulls/" + str(arguments["number"]) + "/files"),
            query={"per_page": arguments.get("limit", 20),
                   "page": arguments.get("page", 1)})
        items = self._expect_list(data)
        return {"repo": repo.alias, "number": arguments["number"],
                "files": [_pr_file_summary(item) for item in items],
                "next": _next_page(headers)}

    def pr_create(self, arguments):
        repo = self._writable(arguments["repo"])
        body = {"title": arguments["title"], "head": arguments["head"],
                "base": arguments["base"]}
        if "body" in arguments:
            body["body"] = arguments["body"]
        if "draft" in arguments:
            body["draft"] = arguments["draft"]
        data, _ = self.client.request_json(
            "POST", repo.path("/pulls"), body=body, auth_required=True)
        return {"repo": repo.alias, **_pr_summary(self._expect_dict(data))}

    def pr_review(self, arguments):
        repo = self._writable(arguments["repo"])
        event = arguments["event"]
        body = {"event": event}
        if "body" in arguments:
            body["body"] = arguments["body"]
        if event != "APPROVE" and not body.get("body", "").strip():
            raise ToolError("invalid_arguments")
        data, _ = self.client.request_json(
            "POST", repo.path("/pulls/" + str(arguments["number"]) + "/reviews"),
            body=body, auth_required=True)
        review = self._expect_dict(data)
        text, cut = _truncate(review.get("body"), MAX_COMMENT_CHARS)
        return {
            "repo": repo.alias,
            "number": arguments["number"],
            "id": review.get("id"),
            "state": review.get("state"),
            "body": text,
            "body_truncated": cut,
            "submitted_at": review.get("submitted_at"),
            "html_url": review.get("html_url"),
        }

    # -- actions ---------------------------------------------------------

    def actions_runs(self, arguments):
        repo = self._repo(arguments["repo"])
        query = {"per_page": arguments.get("limit", 20),
                 "page": arguments.get("page", 1)}
        for key in ("branch", "status", "event"):
            if key in arguments:
                query[key] = arguments[key]
        data, headers = self.client.request_json(
            "GET", repo.path("/actions/runs"), query=query)
        payload = self._expect_dict(data)
        runs = self._expect_list(payload.get("workflow_runs"))
        return {"repo": repo.alias, "total_count": payload.get("total_count", len(runs)),
                "runs": _summaries(runs, _run_summary, arguments, RUN_COMPACT_KEYS),
                "next": _next_page(headers)}

    def actions_run_get(self, arguments):
        repo = self._repo(arguments["repo"])
        data, _ = self.client.request_json(
            "GET", repo.path("/actions/runs/" + str(arguments["run_id"])))
        run = _run_summary(self._expect_dict(data))
        payload = self._expect_dict(data)
        run["path"] = payload.get("path")
        return {"repo": repo.alias, **run}

    def actions_jobs(self, arguments):
        repo = self._repo(arguments["repo"])
        data, headers = self.client.request_json(
            "GET", repo.path("/actions/runs/" + str(arguments["run_id"]) + "/jobs"),
            query={"per_page": arguments.get("limit", 20),
                   "page": arguments.get("page", 1)})
        payload = self._expect_dict(data)
        jobs = self._expect_list(payload.get("jobs"))
        return {"repo": repo.alias, "run_id": arguments["run_id"],
                "total_count": payload.get("total_count", len(jobs)),
                "jobs": [_job_summary(item) for item in jobs],
                "next": _next_page(headers)}

    def actions_job_log(self, arguments):
        repo = self._repo(arguments["repo"])
        text, download_truncated = self.client.request_text(
            repo.path("/actions/jobs/" + str(arguments["job_id"]) + "/logs"))
        offset = arguments.get("offset", 0)
        limit = arguments.get("limit", 4000)
        chunk = text[offset:offset + limit]
        following = offset + len(chunk)
        next_offset = following if following < len(text) else None
        return {
            "repo": repo.alias,
            "job_id": arguments["job_id"],
            "length": len(text),
            "offset": offset,
            "text": chunk,
            "next": next_offset,
            "truncated": next_offset is not None,
            "download_truncated": download_truncated,
        }

    def actions_rerun(self, arguments):
        repo = self._writable(arguments["repo"])
        failed_only = arguments.get("failed_only", True)
        suffix = "/rerun-failed-jobs" if failed_only else "/rerun"
        self.client.request_json(
            "POST", repo.path("/actions/runs/" + str(arguments["run_id"]) + suffix),
            body={}, auth_required=True)
        return {"repo": repo.alias, "run_id": arguments["run_id"],
                "rerun": True, "failed_only": failed_only}

    # -- registration ----------------------------------------------------

    def definitions(self):
        repo_arg = {"type": "string", "minLength": 1, "maxLength": 32,
                    "pattern": r"^[a-z][a-z0-9_-]{0,31}\Z"}
        number = {"type": "integer", "minimum": 1, "maximum": 1000000000}
        identifier = {"type": "integer", "minimum": 1, "maximum": 9007199254740991}
        page = {"type": "integer", "minimum": 1, "maximum": 100}
        limit = {"type": "integer", "minimum": 1, "maximum": 50}
        body = {"type": "string", "maxLength": MAX_BODY_CHARS}
        title = {"type": "string", "minLength": 1, "maxLength": 256}
        labels = {"type": "array", "items": {"type": "string", "minLength": 1,
                                              "maxLength": 50},
                  "maxItems": 50, "uniqueItems": True}
        state_all = {"type": "string", "enum": ["open", "closed", "all"]}
        state_two = {"type": "string", "enum": ["open", "closed"]}
        view = {
            "compact": {"type": "boolean"},
            "fields": {"type": "array", "items": {"type": "string", "minLength": 1,
                                                   "maxLength": 64},
                       "minItems": 1, "maxItems": 32, "uniqueItems": True},
        }

        def schema(properties, required=()):
            return {"type": "object", "properties": properties,
                    "required": list(required), "additionalProperties": False}

        def issue_ref():
            return schema({"repo": repo_arg, "number": number}, ("repo", "number"))

        read_defs = [
            ("github.info", self.info,
             "List configured GitHub repository aliases and capabilities (read/write), "
             "whether a credential reference is configured, and whether write tools are "
             "enabled. Never returns owner/repository names, tokens or credential "
             "references.",
             schema({})),
            ("github.issue_list", self.issue_list,
             "List GitHub issues (and PRs, marked is_pull_request) for a configured "
             "repository alias. Args: repo, optional state open/closed/all, limit 1-50, "
             "page 1-100, compact=true (only number,state,labels,title,updated_at) or "
             "fields=[...] (any subset of the summary keys). Returns bounded summaries "
             "and next page number from Link.",
             schema({"repo": repo_arg, "state": state_all, "limit": limit, "page": page,
                     **view}, ("repo",))),
            ("github.issue_get", self.issue_get,
             "Read one issue or PR issue view, including a bounded body (12000 chars), "
             "labels, state, state_reason and assignees.",
             issue_ref()),
            ("github.issue_comments", self.issue_comments,
             "Read paginated comments for an issue or PR (bounded comment bodies, 4000 "
             "chars each). Args: repo, number, optional limit 1-50, page 1-100.",
             schema({"repo": repo_arg, "number": number, "limit": limit, "page": page},
                    ("repo", "number"))),
            ("github.pr_list", self.pr_list,
             "List pull requests for a configured repository alias. Args: repo, optional "
             "state open/closed/all, limit 1-50, page 1-100, compact=true (only "
             "number,state,draft,title,head_ref,base_ref,updated_at) or fields=[...].",
             schema({"repo": repo_arg, "state": state_all, "limit": limit, "page": page,
                     **view}, ("repo",))),
            ("github.pr_get", self.pr_get,
             "Read one pull request: branch/head/base, merge state, labels, counts and a "
             "bounded body (12000 chars).",
             issue_ref()),
            ("github.pr_files", self.pr_files,
             "List paginated changed files of a pull request with bounded patches (4000 "
             "chars each). Args: repo, number, optional limit 1-50, page 1-100.",
             schema({"repo": repo_arg, "number": number, "limit": limit, "page": page},
                    ("repo", "number"))),
            ("github.actions_runs", self.actions_runs,
             "List GitHub Actions workflow runs, optionally filtered by branch, status or "
             "event. Args: repo, optional branch, status, event, limit 1-50, page 1-100, "
             "compact=true (only id,name,status,conclusion,head_branch,head_sha,updated_at) "
             "or fields=[...]. Use to find a failed build/run for a branch or PR.",
             schema({"repo": repo_arg, "branch": {"type": "string", "minLength": 1,
                                                   "maxLength": 250},
                     "status": {"type": "string", "minLength": 1, "maxLength": 50},
                     "event": {"type": "string", "minLength": 1, "maxLength": 50},
                     "limit": limit, "page": page, **view}, ("repo",))),
            ("github.actions_run_get", self.actions_run_get,
             "Read one workflow run summary (status, conclusion, head branch/SHA, attempt, "
             "URL). Args: repo, run_id.",
             schema({"repo": repo_arg, "run_id": identifier}, ("repo", "run_id"))),
            ("github.actions_jobs", self.actions_jobs,
             "List jobs and steps for a workflow run, including each job's status, "
             "conclusion and id (use the job id with github.actions_job_log). Args: repo, "
             "run_id, optional limit 1-50, page 1-100.",
             schema({"repo": repo_arg, "run_id": identifier, "limit": limit, "page": page},
                    ("repo", "run_id"))),
            ("github.actions_job_log", self.actions_job_log,
             "Read a bounded page of one Actions job log (plain text, follows only "
             "GitHub log redirects). Args: repo, job_id, optional character offset, limit "
             "1-8000 (default 4000). Returns text, next offset, truncated and "
             "download_truncated.",
             schema({"repo": repo_arg, "job_id": identifier,
                     "offset": {"type": "integer", "minimum": 0, "maximum": 5000000},
                     "limit": {"type": "integer", "minimum": 1, "maximum": 8000}},
                    ("repo", "job_id"))),
        ]
        write_defs = [
            ("github.issue_create", self.issue_create,
             "Create an issue in a writable configured repository. Args: repo, title, "
             "optional body (<=12000 chars), labels. Requires repository.write and a "
             "configured credential.",
             schema({"repo": repo_arg, "title": title, "body": body, "labels": labels},
                    ("repo", "title"))),
            ("github.issue_update", self.issue_update,
             "Update/close/reopen an issue or PR issue view. Args: repo, number, and at "
             "least one of title, body, labels, state open/closed, state_reason "
             "completed/not_planned/reopened. Closing an issue: state=closed, "
             "state_reason=completed. Requires repository.write.",
             schema({"repo": repo_arg, "number": number, "title": title, "body": body,
                     "labels": labels, "state": state_two,
                     "state_reason": {"type": "string",
                                      "enum": ["completed", "not_planned", "reopened"]}},
                    ("repo", "number"))),
            ("github.issue_comment", self.issue_comment,
             "Add a comment to an issue or pull request (GitHub shares issue comments). "
             "Args: repo, number, body (<=12000 chars). Requires repository.write.",
             schema({"repo": repo_arg, "number": number, "body": body},
                    ("repo", "number", "body"))),
            ("github.pr_create", self.pr_create,
             "Create a pull request in a writable repository. Args: repo, title, head "
             "branch, base branch, optional body and draft. Requires repository.write.",
             schema({"repo": repo_arg, "title": title,
                     "head": {"type": "string", "minLength": 1, "maxLength": 250},
                     "base": {"type": "string", "minLength": 1, "maxLength": 250},
                     "body": body, "draft": {"type": "boolean"}},
                    ("repo", "title", "head", "base"))),
            ("github.pr_review", self.pr_review,
             "Submit a PR review. Args: repo, number, event APPROVE/COMMENT/"
             "REQUEST_CHANGES, optional body (required for COMMENT and REQUEST_CHANGES). "
             "Requires repository.write.",
             schema({"repo": repo_arg, "number": number,
                     "event": {"type": "string",
                               "enum": ["APPROVE", "COMMENT", "REQUEST_CHANGES"]},
                     "body": body}, ("repo", "number", "event"))),
            ("github.actions_rerun", self.actions_rerun,
             "Re-run a workflow run (default only failed jobs; failed_only=false reruns "
             "all jobs). Args: repo, run_id, optional failed_only. Requires "
             "repository.write.",
             schema({"repo": repo_arg, "run_id": identifier,
                     "failed_only": {"type": "boolean"}}, ("repo", "run_id"))),
        ]
        return read_defs, write_defs

    def register(self, registry):
        read_defs, write_defs = self.definitions()
        for name, handler, description, schema in read_defs:
            registry.add(name, handler, description, schema, enabled=True,
                         read_only=True, writes_local=False)
        if any(repo.write for repo in self.repositories.values()):
            for name, handler, description, schema in write_defs:
                registry.add(name, handler, description, schema, enabled=True,
                             read_only=False, writes_local=True)


class GitHubModule(Module):
    """Primus Gateway module exposing GitHub issues, PRs and Actions tools."""

    name = MODULE_NAME
    version = MODULE_VERSION
    description = ("GitHub REST tools for issues, pull requests and Actions "
                   "(read-only by default; write tools opt-in per repository).")
    requires = ()
    permissions = (NETWORK_PERMISSION, READ_PERMISSION)
    config_schema = GITHUB_CONFIG_SCHEMA

    def __init__(self, credential_store=None):
        super().__init__()
        self.credential_store = credential_store
        self.service = None

    def configure(self, config):
        super().configure(config)
        previous, self.service = self.service, None
        if previous is not None:
            previous.close()
        try:
            service = GitHubService(config, credential_store=self.credential_store)
        except (OSError, RuntimeError, ValueError, TypeError):
            raise ValueError("invalid GitHub module configuration") from None
        self.service = service
        self.permissions = github_permissions(config)

    def register(self, registry):
        if self.service is None:
            raise ModuleError("not_configured")
        self.service.register(registry)

    def close(self):
        service, self.service = self.service, None
        if service is not None:
            service.close()
