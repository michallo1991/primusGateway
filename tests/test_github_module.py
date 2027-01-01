"""GitHub module tests against an ephemeral loopback fake API server."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

from primus_gateway.builtin_modules import (BUILTIN_MODULE_NAMES,
                                            CONFIGURABLE_BUILTIN_MODULES)
from primus_gateway.core import Gateway, Registry, ToolError, encode
from primus_gateway.github import (CredentialStore, GitHubClient, GitHubModule,
                                   normalize_api_url, github_permissions)
from primus_gateway.github.credentials import account
from primus_gateway.modules import ModuleManager

READ_TOOLS = {
    "github.info", "github.issue_list", "github.issue_get", "github.issue_comments",
    "github.pr_list", "github.pr_get", "github.pr_files", "github.actions_runs",
    "github.actions_run_get", "github.actions_jobs", "github.actions_job_log",
}
WRITE_TOOLS = {
    "github.issue_create", "github.issue_update", "github.issue_comment",
    "github.pr_create", "github.pr_review", "github.actions_rerun",
}


class FakeBackend:
    def __init__(self):
        self.data = {}

    def get_password(self, service, key):
        return self.data.get((service, key))

    def set_password(self, service, key, value):
        self.data[(service, key)] = value

    def delete_password(self, service, key):
        self.data.pop((service, key), None)


class FakeGitHubServer:
    def __init__(self):
        self.routes = {}
        self.requests = []
        owner = self

        class CountingHTTPServer(ThreadingHTTPServer):
            daemon_threads = True

            def __init__(self, *args, **kwargs):
                self.connections = 0
                super().__init__(*args, **kwargs)

            def get_request(self):
                request, address = super().get_request()
                self.connections += 1
                return request, address

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _handle(self):
                parsed = urlsplit(self.path)
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length else b""
                body = None
                if raw:
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        body = raw
                record = {
                    "method": self.command,
                    "path": parsed.path,
                    "query": parse_qs(parsed.query),
                    "headers": {key.lower(): value for key, value in self.headers.items()},
                    "body": body,
                    "raw": raw,
                }
                owner.requests.append(record)
                route = owner.routes.get((self.command, parsed.path))
                if route is None:
                    result = (404, {"message": "not found"}, {})
                elif callable(route):
                    result = route(record)
                else:
                    result = route
                status, payload, headers = result
                if isinstance(payload, (dict, list)):
                    data = json.dumps(payload).encode("utf-8")
                    content_type = "application/json"
                elif isinstance(payload, str):
                    data = payload.encode("utf-8")
                    content_type = "text/plain; charset=utf-8"
                else:
                    data = payload
                    content_type = "text/plain; charset=utf-8"
                self.send_response(status)
                headers = dict(headers)
                drop = headers.pop("X-Test-Drop-After-Response", None)
                headers.setdefault("Content-Type", content_type)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if data:
                    self.wfile.write(data)
                if drop:
                    self.close_connection = True

            do_GET = _handle
            do_POST = _handle
            do_PATCH = _handle
            do_PUT = _handle
            do_DELETE = _handle

        self.server = CountingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:" + str(self.server.server_port)

    @property
    def connections(self):
        return self.server.connections

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def route(self, method, path, status=200, payload=None, headers=None):
        self.routes[(method, path)] = (status, {} if payload is None else payload,
                                       headers or {})

    def last_request(self):
        return self.requests[-1]


@contextmanager
def fake_github():
    server = FakeGitHubServer()
    try:
        yield server
    finally:
        server.close()


def credential(config, token="test-token"):
    backend = FakeBackend()
    store = CredentialStore(backend)
    reference = store.create(config["api_url"], token)
    config["credential_ref"] = reference
    return store, reference


class GitHubCase(unittest.TestCase):
    def setUp(self):
        self.git = FakeGitHubServer()
        self.addCleanup(self.git.close)
        self.api = self.git.url

    def build(self, *, write=True, token="test-token", repositories=None,
              extra=None, permissions=None):
        config = {
            "api_url": self.api,
            "repositories": repositories or {
                "demo": {"owner": "octo", "repo": "widget", "description": "Test repo",
                         "write": write}},
        }
        if extra:
            config.update(extra)
        store = None
        if token is not None:
            store = CredentialStore(FakeBackend())
            config["credential_ref"] = store.create(self.api, token)
        registry = Registry()
        manager = ModuleManager(registry,
                                permissions=(github_permissions(config)
                                             if permissions is None else permissions))
        manager.add(GitHubModule(credential_store=store), config)
        report = manager.load()
        self.addCleanup(manager.close)
        self.config = config
        self.report = report[0]
        self.store = store
        return registry, manager

    def call(self, registry, tool, **arguments):
        return registry.call("tools.call", {"tool": tool, "arguments": arguments})

    def error(self, registry, tool, **arguments):
        with self.assertRaises(ToolError) as caught:
            self.call(registry, tool, **arguments)
        return caught.exception.code

    @staticmethod
    def route(server, method, path, status=200, payload=None, headers=None):
        server.routes[(method, path)] = (status, payload, headers or {})


class CredentialStoreTest(unittest.TestCase):
    def test_create_get_delete_bound_to_url_and_reference(self):
        backend = FakeBackend()
        store = CredentialStore(backend)
        api = "https://api.github.com"
        reference = store.create(api, "ghp_test_token")
        self.assertRegex(reference, r"^[0-9a-f]{32}$")
        self.assertEqual(store.get(api, reference), "ghp_test_token")
        self.assertNotEqual(account(api, reference), account("https://ghe.example/api/v3", reference))
        with self.assertRaises(RuntimeError):
            store.get("https://ghe.example/api/v3", reference)
        with self.assertRaises(RuntimeError):
            store.get(api, "0" * 32)
        store.delete(api, reference)
        with self.assertRaises(RuntimeError):
            store.get(api, reference)
        with self.assertRaises(ValueError):
            store.create(api, "bad token")
        with self.assertRaises(ValueError):
            account(api, "bad-reference")
        with self.assertRaises(ValueError):
            account("ftp://api.github.com", reference)

    def test_api_url_normalization(self):
        self.assertEqual(normalize_api_url("https://api.github.com/"), "https://api.github.com")
        self.assertEqual(normalize_api_url("https://ghe.example/api/v3/"),
                         "https://ghe.example/api/v3")
        self.assertEqual(normalize_api_url("http://127.0.0.1:9000"), "http://127.0.0.1:9000")
        for bad in ("http://example.com", "https://user:pass@example.com", "https://example.com/?x=1",
                    "https://example.com/#f", "https://example.com/a b", "", "file:///tmp/x"):
            with self.subTest(url=bad), self.assertRaises(ValueError):
                normalize_api_url(bad)


class ModuleContractTest(GitHubCase):
    def test_permissions_registration_info_and_policy_flags(self):
        self.assertIn("github", BUILTIN_MODULE_NAMES)
        self.assertIn("github", CONFIGURABLE_BUILTIN_MODULES)
        registry, _ = self.build(write=True)
        self.assertEqual(self.report["status"], "enabled")
        self.assertEqual(self.report["permissions"], [
            "network.access", "repository.read", "repository.write", "credential.read"])
        self.assertEqual(set(registry.tools), READ_TOOLS | WRITE_TOOLS)
        for name in READ_TOOLS:
            info = registry.tools[name][1]
            self.assertTrue(info["read_only"])
            self.assertFalse(info["writes_local"])
        for name in WRITE_TOOLS:
            info = registry.tools[name][1]
            self.assertFalse(info["read_only"])
            self.assertTrue(info["writes_local"])
            self.assertNotIn(name, registry.replay_safe)
        info = self.call(registry, "github.info")
        self.assertEqual(info["module"], "github")
        self.assertTrue(info["credential_configured"])
        self.assertTrue(info["write_enabled"])
        self.assertEqual(info["repositories"][0]["alias"], "demo")
        self.assertTrue(info["repositories"][0]["write"])
        serialized = json.dumps(info)
        for secret in (self.config["credential_ref"], "test-token", "octo", "widget"):
            self.assertNotIn(secret, serialized)

    def test_read_only_configuration_omits_write_tools_and_permissions(self):
        registry, _ = self.build(write=False, token=None)
        self.assertEqual(self.report["permissions"], ["network.access", "repository.read"])
        self.assertEqual(set(registry.tools), READ_TOOLS)
        info = self.call(registry, "github.info")
        self.assertFalse(info["credential_configured"])
        self.assertFalse(info["write_enabled"])

    def test_permission_gate_and_dynamic_write_permission(self):
        config = {"repositories": {"demo": {"owner": "octo", "repo": "widget", "write": True}}}
        self.assertEqual(github_permissions(config), (
            "network.access", "repository.read", "repository.write"))
        for permissions, missing in (
                ([], ["network.access", "repository.read", "repository.write"]),
                (["network.access"], ["repository.read", "repository.write"]),
                (["network.access", "repository.read"], ["repository.write"])):
            registry = Registry()
            manager = ModuleManager(registry, permissions=permissions)
            manager.add(GitHubModule(), config)
            manager.load()
            row = manager.report()[0]
            self.assertEqual((row["status"], row["error"]), ("failed", "missing_permissions"))
            self.assertEqual(row["missing_permissions"], missing)
            self.assertEqual(registry.tools, {})
            manager.close()

    def test_invalid_configuration_fails_closed(self):
        bad_configs = [
            {},
            {"repositories": {}},
            {"repositories": {"Bad": {"owner": "octo", "repo": "widget"}}},
            {"repositories": {"demo": {"owner": "../octo", "repo": "widget"}}},
            {"repositories": {"demo": {"owner": "octo", "repo": "bad/name"}}},
            {"repositories": {"demo": {"owner": "octo", "repo": "widget", "extra": 1}}},
            {"repositories": {"demo": {"owner": "octo", "repo": "widget", "write": "yes"}}},
            {"repositories": {"demo": {"owner": "octo", "repo": "widget"}}, "x": 1},
            {"repositories": {"demo": {"owner": "octo", "repo": "widget"}},
             "credential_ref": "not-a-ref"},
            {"repositories": {"demo": {"owner": "octo", "repo": "widget"}},
             "api_url": "http://example.com"},
            {"repositories": {"demo": {"owner": "octo", "repo": "widget"}}, "timeout": 2},
            {"repositories": {alias: {"owner": "octo", "repo": "r" + str(i)}
                              for i, alias in enumerate(["a" + str(n) for n in range(33)])}},
        ]
        for config in bad_configs:
            with self.subTest(config=config):
                registry = Registry()
                manager = ModuleManager(registry, permissions=(
                    "network.access", "repository.read", "repository.write", "credential.read"))
                manager.add(GitHubModule(), config)
                manager.load()
                row = manager.report()[0]
                self.assertEqual((row["status"], row["error"]), ("failed", "invalid_config"))
                self.assertEqual(registry.tools, {})
                manager.close()

    def test_cli_list_modules_json(self):
        config_path = Path(tempfile.mkdtemp()) / "github.json"
        self.addCleanup(lambda: config_path.unlink(missing_ok=True))
        config = {"api_url": "https://api.github.com",
                  "credential_ref": "0" * 32,
                  "repositories": {"demo": {"owner": "octo", "repo": "widget", "write": True}}}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-m", "primus_gateway", "--list-modules-json",
             "--module-config", "github=@" + str(config_path)],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = {row["name"]: row for row in json.loads(result.stdout)}
        row = rows["github"]
        self.assertEqual(row["status"], "enabled")
        self.assertEqual(row["permissions"], [
            "network.access", "repository.read", "repository.write", "credential.read"])
        self.assertEqual(set(row["operations"]), READ_TOOLS | WRITE_TOOLS)
        self.assertNotIn(config["credential_ref"], result.stdout)


class ReadOperationsTest(GitHubCase):
    ISSUE = {
        "number": 7, "title": "Broken build on main", "state": "open", "state_reason": None,
        "user": {"login": "alice"}, "labels": [{"name": "bug"}, {"name": "ci"}],
        "comments": 2, "created_at": "2026-12-20T10:00:00Z",
        "updated_at": "2026-12-21T10:00:00Z",
        "html_url": "https://github.com/octo/widget/issues/7",
        "body": "x" * 13000, "assignees": [{"login": "bob"}], "milestone": {"title": "M1"},
        "closed_at": None,
    }
    PR = {
        "number": 12, "title": "Fix build", "state": "open", "draft": True,
        "user": {"login": "alice"},
        "head": {"ref": "fix/build", "sha": "a" * 40},
        "base": {"ref": "main", "sha": "b" * 40},
        "merged_at": None, "created_at": "2026-12-20T10:00:00Z",
        "updated_at": "2026-12-21T10:00:00Z",
        "html_url": "https://github.com/octo/widget/pull/12",
        "pull_request": {"url": "https://api.github.com/repos/octo/widget/pulls/12"},
        "body": "y" * 13000, "labels": [{"name": "ci"}], "merged": False,
        "mergeable": True, "commits": 2, "additions": 10, "deletions": 3,
        "changed_files": 2, "requested_reviewers": [{"login": "carol"}],
    }
    RUN = {
        "id": 99, "name": "CI", "display_title": "Fix build", "workflow_id": 5,
        "run_number": 17, "run_attempt": 2, "event": "push", "status": "completed",
        "conclusion": "failure", "head_branch": "main", "head_sha": "c" * 40,
        "actor": {"login": "alice"}, "created_at": "2026-12-20T10:00:00Z",
        "updated_at": "2026-12-20T10:05:00Z",
        "html_url": "https://github.com/octo/widget/actions/runs/99",
        "path": ".github/workflows/ci.yml",
    }

    def test_issue_list_get_comments_and_pagination(self):
        self.route(self.git, "GET", "/repos/octo/widget/issues", 200, [self.ISSUE, self.PR],
                   {"Link": '<https://api.github.com/repos/octo/widget/issues?page=2>; rel="next"'})
        self.route(self.git, "GET", "/repos/octo/widget/issues/7", 200, self.ISSUE)
        self.route(self.git, "GET", "/repos/octo/widget/issues/7/comments", 200,
                   [{"id": 1, "user": {"login": "bob"}, "body": "z" * 5000,
                     "created_at": "2026-12-20T11:00:00Z", "updated_at": "2026-12-20T11:00:00Z",
                     "html_url": "https://github.com/octo/widget/issues/7#issuecomment-1"}])
        registry, _ = self.build(write=False)
        listed = self.call(registry, "github.issue_list", repo="demo", limit=2, page=1)
        request = self.git.last_request()
        self.assertEqual(request["path"], "/repos/octo/widget/issues")
        self.assertEqual(request["query"], {"state": ["open"], "per_page": ["2"], "page": ["1"]})
        self.assertEqual(request["headers"].get("authorization"), "Bearer test-token")
        self.assertEqual(request["headers"].get("x-github-api-version"), "2022-11-28")
        self.assertEqual(listed["next"], 2)
        self.assertEqual([item["number"] for item in listed["issues"]], [7, 12])
        self.assertEqual(listed["issues"][0]["labels"], ["bug", "ci"])
        self.assertEqual(listed["issues"][0]["author"], "alice")
        self.assertFalse(listed["issues"][0]["is_pull_request"])
        self.assertTrue(listed["issues"][1]["is_pull_request"])

        detail = self.call(registry, "github.issue_get", repo="demo", number=7)
        self.assertEqual(detail["body"], "x" * 12000)
        self.assertTrue(detail["body_truncated"])
        self.assertEqual(detail["labels"], ["bug", "ci"])
        self.assertEqual(detail["assignees"], ["bob"])
        self.assertEqual(detail["milestone"], "M1")
        self.assertEqual(detail["repo"], "demo")
        comments = self.call(registry, "github.issue_comments", repo="demo", number=7)
        self.assertEqual(comments["comments"][0]["body"], "z" * 4000)
        self.assertTrue(comments["comments"][0]["body_truncated"])
        self.assertIsNone(comments["next"])
        self.assertEqual(self.error(registry, "github.issue_get", repo="missing", number=1),
                         "repository_not_found")
        self.assertEqual(self.error(registry, "github.issue_list", repo="demo", state="bad"),
                         "invalid_arguments")

    def test_compact_and_field_selection_for_list_tools(self):
        self.route(self.git, "GET", "/repos/octo/widget/issues", 200, [self.ISSUE, self.PR])
        self.route(self.git, "GET", "/repos/octo/widget/pulls", 200, [self.PR])
        self.route(self.git, "GET", "/repos/octo/widget/actions/runs", 200,
                   {"total_count": 1, "workflow_runs": [self.RUN]})
        registry, _ = self.build(write=False)
        issues = self.call(registry, "github.issue_list", repo="demo", compact=True)
        self.assertEqual(set(issues["issues"][0]),
                         {"number", "state", "labels", "title", "updated_at"})
        picked = self.call(registry, "github.issue_list", repo="demo",
                           fields=["number", "title"])
        self.assertEqual(set(picked["issues"][0]), {"number", "title"})
        pulls = self.call(registry, "github.pr_list", repo="demo", compact=True)
        self.assertEqual(set(pulls["pulls"][0]),
                         {"number", "state", "draft", "title", "head_ref",
                          "base_ref", "updated_at"})
        runs = self.call(registry, "github.actions_runs", repo="demo", compact=True)
        self.assertEqual(set(runs["runs"][0]),
                         {"id", "name", "status", "conclusion", "head_branch",
                          "head_sha", "updated_at"})
        selected = self.call(registry, "github.actions_runs", repo="demo",
                             compact=True, fields=["id", "conclusion"])
        self.assertEqual(selected["runs"], [{"id": 99, "conclusion": "failure"}])
        for tool, arguments in (
            ("github.issue_list", {"fields": ["nope"]}),
            ("github.issue_list", {"compact": "yes"}),
            ("github.pr_list", {"fields": []}),
        ):
            with self.subTest(tool=tool, arguments=arguments):
                self.assertEqual(self.error(registry, tool, repo="demo", **arguments),
                                 "invalid_arguments")

    def test_pr_list_get_files_and_bounds(self):
        self.route(self.git, "GET", "/repos/octo/widget/pulls", 200, [self.PR])
        self.route(self.git, "GET", "/repos/octo/widget/pulls/12", 200, self.PR)
        self.route(self.git, "GET", "/repos/octo/widget/pulls/12/files", 200,
                   [{"filename": "a.py", "status": "modified", "additions": 5,
                     "deletions": 1, "changes": 6, "patch": "p" * 5000}],
                   {"Link": '<https://api.github.com/repos/octo/widget/pulls/12/files?page=2>; rel="next"'})
        registry, _ = self.build(write=False)
        listed = self.call(registry, "github.pr_list", repo="demo", state="all")
        self.assertEqual(listed["pulls"][0]["number"], 12)
        self.assertTrue(listed["pulls"][0]["draft"])
        self.assertEqual(listed["pulls"][0]["head_ref"], "fix/build")
        self.assertEqual(listed["pulls"][0]["base_ref"], "main")
        detail = self.call(registry, "github.pr_get", repo="demo", number=12)
        self.assertEqual(len(detail["body"]), 12000)
        self.assertTrue(detail["body_truncated"])
        self.assertEqual(detail["changed_files"], 2)
        self.assertEqual(detail["requested_reviewers"], ["carol"])
        files = self.call(registry, "github.pr_files", repo="demo", number=12, limit=1)
        self.assertEqual(files["next"], 2)
        self.assertEqual(files["files"][0]["patch"], "p" * 4000)
        self.assertTrue(files["files"][0]["patch_truncated"])
        self.assertEqual(self.git.last_request()["query"],
                         {"per_page": ["1"], "page": ["1"]})

    def test_actions_runs_jobs_and_paginated_logs(self):
        self.route(self.git, "GET", "/repos/octo/widget/actions/runs", 200,
                   {"total_count": 5, "workflow_runs": [self.RUN]},
                   {"Link": '<https://api.github.com/repos/octo/widget/actions/runs?page=2>; rel="next"'})
        self.route(self.git, "GET", "/repos/octo/widget/actions/runs/99", 200, self.RUN)
        self.route(self.git, "GET", "/repos/octo/widget/actions/runs/99/jobs", 200,
                   {"total_count": 1, "jobs": [{
                       "id": 77, "run_id": 99, "name": "tests", "status": "completed",
                       "conclusion": "failure", "started_at": "2026-12-20T10:01:00Z",
                       "completed_at": "2026-12-20T10:04:00Z", "runner_name": "ubuntu-1",
                       "html_url": "https://github.com/octo/widget/actions/runs/99/job/77",
                       "steps": [{"number": 1, "name": "Run tests", "status": "completed",
                                  "conclusion": "failure"}]}]})
        self.route(self.git, "GET", "/repos/octo/widget/actions/jobs/77/logs", 302, b"",
                   {"Location": "/signed/job-77"})
        log_text = "0123456789abcdefghij" * 5
        self.route(self.git, "GET", "/signed/job-77", 200, log_text,
                   {"Content-Type": "text/plain; charset=utf-8"})
        registry, _ = self.build(write=False)
        runs = self.call(registry, "github.actions_runs", repo="demo", branch="main",
                         status="completed", limit=2)
        self.assertEqual(runs["total_count"], 5)
        self.assertEqual(runs["runs"][0]["conclusion"], "failure")
        self.assertEqual(runs["runs"][0]["actor"], "alice")
        self.assertEqual(runs["next"], 2)
        self.assertEqual(self.git.last_request()["query"],
                         {"per_page": ["2"], "page": ["1"], "branch": ["main"],
                          "status": ["completed"]})
        run = self.call(registry, "github.actions_run_get", repo="demo", run_id=99)
        self.assertEqual((run["run_number"], run["run_attempt"], run["path"]),
                         (17, 2, ".github/workflows/ci.yml"))
        jobs = self.call(registry, "github.actions_jobs", repo="demo", run_id=99)
        self.assertEqual(jobs["jobs"][0]["id"], 77)
        self.assertEqual(jobs["jobs"][0]["steps"][0]["conclusion"], "failure")
        page = self.call(registry, "github.actions_job_log", repo="demo", job_id=77,
                         offset=10, limit=20)
        self.assertEqual(page["text"], log_text[10:30])
        self.assertEqual(page["next"], 30)
        self.assertEqual(page["length"], len(log_text))
        self.assertTrue(page["truncated"])
        self.assertFalse(page["download_truncated"])
        self.assertTrue(any(req["path"] == "/signed/job-77" for req in self.git.requests))
        tail = self.call(registry, "github.actions_job_log", repo="demo", job_id=77,
                         offset=len(log_text) - 5)
        self.assertEqual(tail["text"], log_text[-5:])
        self.assertIsNone(tail["next"])
        self.assertFalse(tail["truncated"])

    def test_actions_accept_large_run_and_job_ids(self):
        run_id, job_id = 163379339940, 9007199254740991
        self.route(self.git, "GET", f"/repos/octo/widget/actions/runs/{run_id}", 200,
                   {**self.RUN, "id": run_id})
        self.route(self.git, "GET", f"/repos/octo/widget/actions/runs/{run_id}/jobs", 200,
                   {"total_count": 1, "jobs": [{
                       "id": job_id, "run_id": run_id, "name": "tests", "status": "completed",
                       "conclusion": "success", "steps": []}]})
        self.route(self.git, "GET", f"/repos/octo/widget/actions/jobs/{job_id}/logs", 200,
                   "ok", {"Content-Type": "text/plain; charset=utf-8"})
        registry, _ = self.build(write=False)
        run = self.call(registry, "github.actions_run_get", repo="demo", run_id=run_id)
        self.assertEqual(run["id"], run_id)
        jobs = self.call(registry, "github.actions_jobs", repo="demo", run_id=run_id)
        self.assertEqual(jobs["jobs"][0]["id"], job_id)
        log = self.call(registry, "github.actions_job_log", repo="demo", job_id=job_id)
        self.assertEqual(log["text"], "ok")

    def test_log_redirect_to_foreign_host_is_blocked(self):
        self.route(self.git, "GET", "/repos/octo/widget/actions/jobs/78/logs", 302, b"",
                   {"Location": "https://evil.example/steal"})
        registry, _ = self.build(write=False)
        self.assertEqual(self.error(registry, "github.actions_job_log", repo="demo",
                                    job_id=78), "github_redirect_blocked")
        self.assertEqual(len(self.git.requests), 1)

    def test_error_mapping_invalid_json_and_response_limits(self):
        self.route(self.git, "GET", "/repos/octo/widget/issues", 401,
                   {"message": "secret server detail"})
        self.route(self.git, "GET", "/repos/octo/widget/pulls/1", 403, {"message": "nope"})
        self.route(self.git, "GET", "/repos/octo/widget/pulls/2", 403, {"message": "limit"},
                   {"x-ratelimit-remaining": "0"})
        self.route(self.git, "GET", "/repos/octo/widget/pulls/3", 404, {"message": "nope"})
        self.route(self.git, "GET", "/repos/octo/widget/pulls/4", 422, {"message": "bad"})
        self.route(self.git, "GET", "/repos/octo/widget/pulls/5", 500, {"message": "boom"})
        self.route(self.git, "GET", "/repos/octo/widget/pulls/6", 429, {"message": "slow"})
        self.route(self.git, "GET", "/repos/octo/widget/pulls/7", 200, b"{not json")
        self.route(self.git, "GET", "/repos/octo/widget/pulls/8", 302, b"",
                   {"Location": "/elsewhere"})
        registry, _ = self.build(write=False)
        self.assertEqual(self.error(registry, "github.issue_list", repo="demo"),
                         "github_auth_failed")
        expected = {1: "github_forbidden", 2: "github_rate_limited",
                    3: "github_not_found", 4: "github_validation_failed",
                    5: "github_unavailable", 6: "github_rate_limited",
                    7: "github_protocol_error", 8: "github_redirect_blocked"}
        for number, code in expected.items():
            with self.subTest(number=number):
                self.assertEqual(self.error(registry, "github.pr_get", repo="demo",
                                            number=number), code)

        client = GitHubClient(self.api, token="x", max_response=16)
        self.route(self.git, "GET", "/repos/octo/widget/large", 200,
                   {"data": "x" * 100})
        with self.assertRaises(ToolError) as caught:
            client.request_json("GET", "/repos/octo/widget/large")
        self.assertEqual(caught.exception.code, "github_response_too_large")

    def test_anonymous_read_and_credential_failure(self):
        self.route(self.git, "GET", "/repos/octo/widget/issues", 200, [])
        registry, _ = self.build(write=False, token=None)
        self.call(registry, "github.issue_list", repo="demo")
        self.assertNotIn("authorization", self.git.last_request()["headers"])

        self.git.requests.clear()
        config = {"api_url": self.api, "credential_ref": "f" * 32,
                  "repositories": {"demo": {"owner": "octo", "repo": "widget"}}}
        registry = Registry()
        manager = ModuleManager(registry, permissions=github_permissions(config))
        manager.add(GitHubModule(credential_store=CredentialStore(FakeBackend())), config)
        manager.load()
        self.addCleanup(manager.close)
        self.assertEqual(self.error(registry, "github.issue_list", repo="demo"),
                         "github_auth_unavailable")
        self.assertEqual(self.git.requests, [])

    def test_client_reuses_keep_alive_connection_until_closed(self):
        self.route(self.git, "GET", "/repos/octo/widget/issues", 200, [])
        client = GitHubClient(self.api, token="secret")
        self.addCleanup(client.close)
        client.request_json("GET", "/repos/octo/widget/issues")
        client.request_json("GET", "/repos/octo/widget/issues")
        self.assertEqual(self.git.connections, 1)
        client.close()
        client.request_json("GET", "/repos/octo/widget/issues")
        self.assertEqual(self.git.connections, 2)

    def test_client_does_not_reuse_connection_closed_by_server(self):
        self.route(self.git, "GET", "/repos/octo/widget/issues", 200, [],
                   {"Connection": "close"})
        client = GitHubClient(self.api, token="secret")
        self.addCleanup(client.close)
        client.request_json("GET", "/repos/octo/widget/issues")
        client.request_json("GET", "/repos/octo/widget/issues")
        self.assertEqual(self.git.connections, 2)

    def test_client_reconnects_when_server_drops_idle_connection(self):
        self.route(self.git, "GET", "/repos/octo/widget/issues", 200, [],
                   {"X-Test-Drop-After-Response": "1"})
        client = GitHubClient(self.api, token="secret")
        self.addCleanup(client.close)
        client.request_json("GET", "/repos/octo/widget/issues")
        client.request_json("GET", "/repos/octo/widget/issues")
        self.assertEqual(len(self.git.requests), 2)
        self.assertEqual(self.git.connections, 2)

    def test_client_follows_only_trusted_https_redirect_hosts(self):
        client = GitHubClient("https://api.github.com", token="secret")
        from primus_gateway.github.client import _redirect_target
        self.assertEqual(
            _redirect_target("https://api.github.com/repos/a/b/actions/jobs/1/logs",
                             "https://pipelines.actions.githubusercontent.com/signed?x=1"),
            "https://pipelines.actions.githubusercontent.com/signed?x=1")
        with self.assertRaises(ToolError) as caught:
            _redirect_target("https://api.github.com/x", "https://evil.example/x")
        self.assertEqual(caught.exception.code, "github_redirect_blocked")
        with self.assertRaises(ToolError):
            _redirect_target("https://api.github.com/x", "http://api.github.com/x")
        self.assertEqual(_redirect_target("https://api.github.com/x", "/relative"),
                         "https://api.github.com/relative")


class WriteOperationsTest(GitHubCase):
    def setUp(self):
        super().setUp()
        self.issue = {
            "number": 42, "title": "Bug", "state": "open", "state_reason": None,
            "user": {"login": "bot"}, "labels": [], "comments": 0,
            "created_at": "2026-12-20T10:00:00Z", "updated_at": "2026-12-20T10:00:00Z",
            "html_url": "https://github.com/octo/widget/issues/42",
            "pull_request": {"url": "https://api.github.com/repos/octo/widget/pulls/42"},
        }
        self.closed = dict(self.issue, state="closed", state_reason="completed",
                           closed_at="2026-12-21T10:00:00Z", labels=[{"name": "done"}])
        self.pr = {
            "number": 15, "title": "Fix", "state": "open", "draft": False,
            "user": {"login": "bot"}, "head": {"ref": "fix", "sha": "a" * 40},
            "base": {"ref": "main", "sha": "b" * 40}, "merged_at": None,
            "created_at": "2026-12-20T10:00:00Z", "updated_at": "2026-12-20T10:00:00Z",
            "html_url": "https://github.com/octo/widget/pull/15",
        }

    def test_issue_create_comment_update_close_and_validation(self):
        self.route(self.git, "POST", "/repos/octo/widget/issues", 201, self.issue)
        self.route(self.git, "POST", "/repos/octo/widget/issues/42/comments", 201,
                   {"id": 9, "user": {"login": "bot"}, "body": "hello",
                    "created_at": "2026-12-20T10:01:00Z",
                    "updated_at": "2026-12-20T10:01:00Z",
                    "html_url": "https://github.com/octo/widget/issues/42#issuecomment-9"})
        self.route(self.git, "PATCH", "/repos/octo/widget/issues/42", 200, self.closed)
        registry, _ = self.build(write=True)
        created = self.call(registry, "github.issue_create", repo="demo", title="Bug",
                            body="details", labels=["bug", "P1"])
        request = self.git.last_request()
        self.assertEqual(request["method"], "POST")
        self.assertEqual(request["body"], {"title": "Bug", "body": "details",
                                           "labels": ["bug", "P1"]})
        self.assertEqual(request["headers"].get("content-type"), "application/json")
        self.assertEqual(request["headers"].get("authorization"), "Bearer test-token")
        self.assertEqual((created["number"], created["repo"]), (42, "demo"))
        self.assertTrue(created["is_pull_request"])

        commented = self.call(registry, "github.issue_comment", repo="demo", number=42,
                              body="hello")
        self.assertEqual(commented["comment"]["id"], 9)
        self.assertEqual(self.git.last_request()["body"], {"body": "hello"})

        updated = self.call(registry, "github.issue_update", repo="demo", number=42,
                            state="closed", state_reason="completed", labels=["done"])
        self.assertEqual(updated["state"], "closed")
        self.assertEqual(updated["state_reason"], "completed")
        self.assertEqual(updated["labels"], ["done"])
        self.assertEqual(self.git.last_request()["method"], "PATCH")
        self.assertEqual(self.git.last_request()["body"],
                         {"state": "closed", "state_reason": "completed", "labels": ["done"]})
        before = len(self.git.requests)
        self.assertEqual(self.error(registry, "github.issue_update", repo="demo",
                                    number=42), "invalid_arguments")
        self.assertEqual(len(self.git.requests), before)
        self.assertEqual(self.error(registry, "github.issue_update", repo="demo",
                                    number=42, state="merged"), "invalid_arguments")

    def test_pr_create_review_rerun_and_read_only_repository(self):
        self.route(self.git, "POST", "/repos/octo/widget/pulls", 201, self.pr)
        self.route(self.git, "POST", "/repos/octo/widget/pulls/15/reviews", 200,
                   {"id": 3, "state": "COMMENTED", "body": "please fix",
                    "submitted_at": "2026-12-20T10:02:00Z",
                    "html_url": "https://github.com/octo/widget/pull/15#pullrequestreview-3"})
        self.route(self.git, "POST", "/repos/octo/widget/actions/runs/99/rerun-failed-jobs",
                   201, {})
        self.route(self.git, "POST", "/repos/octo/widget/actions/runs/98/rerun", 201, {})
        registry, _ = self.build(write=True)
        pr = self.call(registry, "github.pr_create", repo="demo", title="Fix",
                       head="fix", base="main", body="body", draft=True)
        self.assertEqual((pr["number"], pr["head_ref"], pr["base_ref"]), (15, "fix", "main"))
        self.assertEqual(self.git.last_request()["body"], {
            "title": "Fix", "head": "fix", "base": "main", "body": "body", "draft": True})

        self.assertEqual(self.error(registry, "github.pr_review", repo="demo",
                                    number=15, event="COMMENT"), "invalid_arguments")
        review = self.call(registry, "github.pr_review", repo="demo", number=15,
                           event="COMMENT", body="please fix")
        self.assertEqual((review["id"], review["state"]), (3, "COMMENTED"))
        self.assertEqual(self.git.last_request()["body"],
                         {"event": "COMMENT", "body": "please fix"})
        self.route(self.git, "POST", "/repos/octo/widget/pulls/15/reviews", 200,
                   {"id": 4, "state": "APPROVED", "body": "",
                    "submitted_at": "2026-12-20T10:03:00Z", "html_url": "https://x"})
        approve = self.call(registry, "github.pr_review", repo="demo", number=15,
                            event="APPROVE")
        self.assertEqual(approve["state"], "APPROVED")
        self.assertEqual(self.git.last_request()["body"], {"event": "APPROVE"})

        rerun = self.call(registry, "github.actions_rerun", repo="demo", run_id=99)
        self.assertEqual((rerun["rerun"], rerun["failed_only"]), (True, True))
        self.assertEqual(self.git.last_request()["path"],
                         "/repos/octo/widget/actions/runs/99/rerun-failed-jobs")
        all_jobs = self.call(registry, "github.actions_rerun", repo="demo", run_id=98,
                             failed_only=False)
        self.assertFalse(all_jobs["failed_only"])
        self.assertEqual(self.git.last_request()["path"],
                         "/repos/octo/widget/actions/runs/98/rerun")

        self.assertEqual(self.error(registry, "github.actions_rerun", repo="missing",
                                    run_id=1), "repository_not_found")

    def test_write_denied_on_read_only_repo_without_request(self):
        repositories = {"demo": {"owner": "octo", "repo": "widget", "write": False},
                        "other": {"owner": "octo", "repo": "other", "write": True}}
        registry, _ = self.build(write=True, repositories=repositories)
        self.assertEqual(self.error(registry, "github.issue_create", repo="demo",
                                    title="x"), "repository_read_only")
        self.assertEqual(self.error(registry, "github.actions_rerun", repo="demo",
                                    run_id=1), "repository_read_only")
        self.assertEqual(self.git.requests, [])

    def test_write_requires_credentials(self):
        registry, _ = self.build(write=True, token=None)
        self.assertEqual(self.error(registry, "github.issue_create", repo="demo",
                                    title="x"), "github_auth_required")
        self.assertEqual(self.git.requests, [])
        config = {"api_url": self.api, "credential_ref": "a" * 32,
                  "repositories": {"demo": {"owner": "octo", "repo": "widget", "write": True}}}
        registry = Registry()
        manager = ModuleManager(registry, permissions=github_permissions(config))
        manager.add(GitHubModule(credential_store=CredentialStore(FakeBackend())), config)
        manager.load()
        self.addCleanup(manager.close)
        self.assertEqual(self.error(registry, "github.issue_create", repo="demo",
                                    title="x"), "github_auth_unavailable")
        self.assertEqual(self.git.requests, [])


class GatewayIntegrationTest(GitHubCase):
    def test_gateway_journal_rest_scopes_and_policy(self):
        self.route(self.git, "GET", "/repos/octo/widget/issues", 200, [])
        registry, _ = self.build(write=True)
        gateway = Gateway(registry, ":memory:", "github")
        self.addCleanup(gateway.close)
        raw = encode({"op": "tools.call", "args": {
            "tool": "github.issue_list", "arguments": {"repo": "demo"}}})
        first = gateway.handle("gh-1", raw)
        self.assertIn("issues", first["result"])
        self.assertEqual(first, gateway.handle("gh-1", raw))
        from primus_gateway.rest import RestGateway
        rest = RestGateway(gateway, {"token": {"scopes": frozenset({"write"}),
                                               "campaign_id": None}})
        for name in READ_TOOLS:
            self.assertEqual(rest._scope_for(name), "read")
        for name in WRITE_TOOLS:
            self.assertEqual(rest._scope_for(name), "write")

        patched = Registry(policy={"github.issue_list": "allow", "github.issue_get": "deny"})
        manager = ModuleManager(patched, permissions=github_permissions(self.config))
        manager.add(GitHubModule(credential_store=self.store), self.config)
        manager.load()
        self.addCleanup(manager.close)
        names = patched.call("tools.list", {})["tools"]
        self.assertEqual(names, ["github.issue_list"])


if __name__ == "__main__":
    unittest.main()
