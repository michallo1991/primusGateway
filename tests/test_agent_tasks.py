"""Agent task tests: isolated worktrees, atomic changes and configured checks."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from primus_gateway.agent_harness import AgentHarness, harness_permissions
from primus_gateway.core import Gateway, Registry, ToolError, encode
from primus_gateway.rest import RestGateway

TASK_TOOLS = {"agent.apply", "agent.task_status", "agent.tasks"}
APP = "def add(a, b):\n    return a - b\n\n\ndef twice(value):\n    return value * 2\n"
FIX = [{"path": "src/app.py", "edits": [{"old_text": "return a - b", "new_text": "return a + b"}]}]
TEST = "import sys; sys.path.insert(0, 'src'); import app; assert app.add(2, 2) == 4, 'bad sum'"


def git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", *args],
        cwd=root, env=env, check=True, capture_output=True).stdout.decode("utf-8").strip()


class TaskCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo, self.trees = self.base / "repo", self.base / "trees"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "src" / "app.py").write_bytes(APP.encode())
        (self.repo / "src" / "win.txt").write_bytes(b"one\r\ntwo\r\n")
        (self.repo / "src" / "secret.txt").write_bytes(b"hidden\n")
        (self.repo / "README.md").write_bytes(b"# Demo\n")
        (self.repo / ".gitignore").write_bytes(b"*.log\n__pycache__/\n")
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "init")
        self.sha = git(self.repo, "rev-parse", "HEAD")
        self.workspace = {
            "root": str(self.repo), "read": ["src/app.py", "src/n*", "src/win.txt", "README.md"],
            "write": ["src/*"], "timeout": 20,
            "tasks": {"worktrees": str(self.trees), "checks": {
                "tests": {"argv": [sys.executable, "-B", "-c", TEST]}}},
        }

    def build(self):
        harness = AgentHarness({"workspaces": {"demo": self.workspace}})
        self.addCleanup(harness.close)
        self.harness, self.registry = harness, Registry()
        harness.register(self.registry)
        return self.registry

    def call(self, tool, **arguments):
        return self.registry.call("tools.call", {
            "tool": tool, "arguments": {"workspace": "demo", **arguments}})

    def apply(self, changes, task="fix-add", **arguments):
        return self.call("agent.apply", task=task, changes=changes, **arguments)

    def error(self, tool, **arguments):
        with self.assertRaises(ToolError) as caught:
            self.call(tool, **arguments)
        return caught.exception.code

    def tree(self, task="fix-add"):
        return self.trees / "demo" / task

    def assert_checkout_untouched(self):
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.sha)
        self.assertEqual(git(self.repo, "rev-parse", "--abbrev-ref", "HEAD"), "main")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")


class ApplyTest(TaskCase):
    def test_one_call_changes_files_on_a_branch_and_runs_checks(self):
        self.build()
        result = self.apply(FIX + [{"path": "src/new/util.py", "content": "X = 1\n"}],
                            message="Fix add", wait=20)
        self.assertTrue(result["applied"] and result["created"])
        self.assertEqual(result["base"], self.sha)
        self.assertEqual([(f["path"], f["status"]) for f in result["files"]],
                         [("src/app.py", "M"), ("src/new/util.py", "A")])
        self.assertIn("+    return a + b", result["diff"])
        self.assertIn("+X = 1", result["diff"])
        self.assertFalse(result["diff_truncated"])
        self.assertEqual((result["checks"]["state"], result["checks"]["stale"]), ("passed", False))
        self.assertEqual(result["uncommitted"], [])
        self.assertNotIn(str(self.base), json.dumps(result))
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s|%an", result["branch"]),
                         "Fix add|Primus Agent")
        self.assertEqual(git(self.repo, "rev-parse", result["branch"]), result["head"])
        self.assert_checkout_untouched()

    def test_later_calls_continue_the_task_and_status_shows_the_whole_diff(self):
        self.build()
        first = self.apply([{"path": "src/new.py", "content": "A = 1\n"}], wait=20)
        self.assertEqual(first["checks"]["state"], "failed")
        failed = first["checks"]["results"][0]
        self.assertEqual((failed["name"], failed["exit_code"]), ("tests", 1))
        self.assertIn("bad sum", failed["output"])
        second = self.apply(FIX, wait=20)
        self.assertFalse(second["created"])
        self.assertEqual(second["checks"]["state"], "passed")
        self.assertNotIn("new.py", second["diff"])
        status = self.call("agent.task_status", task="fix-add")
        self.assertEqual({f["path"] for f in status["files"]}, {"src/app.py", "src/new.py"})
        self.assertIsNone(status["next"])
        pages, offset = "", 0
        while offset is not None:
            page = self.call("agent.task_status", task="fix-add", offset=offset, limit=50)
            pages, offset = pages + page["diff"], page["next"]
        self.assertEqual(pages, status["diff"])
        self.assertEqual([t["task"] for t in self.call("agent.tasks")["tasks"]], ["fix-add"])

    def test_any_problem_leaves_everything_unchanged_and_reports_all(self):
        self.build()
        self.apply([], checks=[])
        result = self.apply([
            {"path": "src/app.py", "edits": [
                {"old_text": "def twice(value):\n    return value * 3\n", "new_text": "x"}]},
            {"path": "src/good.py", "content": "ok\n"},
            {"path": "src/win.txt", "content": "blind\n"},
            {"path": "src/missing.py", "delete": True},
            {"path": "README.md", "content": "denied\n"},
            {"path": "src/x.log", "content": "ignored\n"},
            {"path": "src/good.py", "content": "twice\n"},
            {"path": "src/both.py", "content": "a", "delete": True},
            {"path": "../escape.py", "content": "a"},
        ])
        self.assertFalse(result["applied"])
        problems = {(p["path"], p["error"]) for p in result["problems"]}
        self.assertEqual(problems, {
            ("src/app.py", "edit_no_match"), ("src/win.txt", "file_exists"),
            ("src/missing.py", "file_not_found"), ("README.md", "path_denied"),
            ("src/x.log", "path_ignored"), ("src/good.py", "duplicate_path"),
            ("src/both.py", "invalid_change"), ("../escape.py", "invalid_arguments")})
        hint = result["problems"][0]["nearest"]
        self.assertIn("def twice(value):\n    return value * 2", hint["text"])
        self.assertEqual(len(result["problems"][0]["sha256"]), 64)
        self.assertEqual(result["head"], self.sha)
        self.assertFalse((self.tree() / "src" / "good.py").exists())
        self.assertEqual(git(self.tree(), "status", "--porcelain"), "")

    def test_edit_rules_ambiguity_sequence_hash_and_delete(self):
        self.build()
        result = self.apply([{"path": "src/app.py", "edits": [
            {"old_text": "return", "new_text": "yield"}]}], checks=[])
        self.assertEqual((result["problems"][0]["count"], result["problems"][0]["lines"]),
                         (2, [2, 6]))
        sha = result["problems"][0]["sha256"]
        stale = self.apply([{**FIX[0], "expected_sha256": "0" * 64}], checks=[])
        self.assertEqual((stale["problems"][0]["error"], stale["problems"][0]["sha256"]),
                         ("file_changed", sha))
        done = self.apply([
            {"path": "src/app.py", "expected_sha256": sha, "edits": [
                {"old_text": "return", "new_text": "yield", "replace_all": True},
                {"old_text": "yield a - b", "new_text": "yield a"}]},
            {"path": "src/win.txt", "delete": True}], checks=[])
        self.assertTrue(done["applied"])
        self.assertEqual(done["checks"]["state"], "not_run")
        self.assertIn("yield a\n", (self.tree() / "src" / "app.py").read_text())
        self.assertFalse((self.tree() / "src" / "win.txt").exists())
        self.assertEqual(git(self.tree(), "status", "--porcelain"), "")

    def test_crlf_files_match_model_newlines_and_stay_crlf(self):
        self.build()
        self.assertTrue(self.apply([{"path": "src/win.txt", "edits": [
            {"old_text": "one\ntwo", "new_text": "one\nmiddle\ntwo"}]}], checks=[])["applied"])
        self.assertEqual((self.tree() / "src" / "win.txt").read_bytes(),
                         b"one\r\nmiddle\r\ntwo\r\n")

    def test_failed_commit_restores_files_and_index(self):
        self.build()
        self.apply([], checks=[])
        manager = self.harness.tasks["demo"]
        original = manager._git

        def broken(cwd, *args, **kwargs):
            if args[0] == "commit":
                raise ToolError("git_failed")
            return original(cwd, *args, **kwargs)

        with mock.patch.object(manager, "_git", broken):
            self.assertEqual(self.error("agent.apply", task="fix-add", changes=FIX + [
                {"path": "src/new.py", "content": "x\n"}, {"path": "src/win.txt", "delete": True}]),
                "git_failed")
        self.assertEqual(git(self.tree(), "status", "--porcelain"), "")
        self.assertEqual((self.tree() / "src" / "app.py").read_bytes(), APP.encode())

    def test_task_views_use_worktree_and_direct_writes_are_refused(self):
        self.build()
        self.apply(FIX, checks=[])
        self.assertIn("a + b", self.call("agent.read", path="src/app.py", task="fix-add")["text"])
        self.assertIn("a - b", self.call("agent.read", path="src/app.py")["text"])
        self.assertEqual(len(self.call("agent.search", query="a + b", task="fix-add")["matches"]), 1)
        self.assertEqual(self.call("agent.search", query="a + b")["matches"], [])
        self.assertEqual(self.error("agent.read", path=".git", task="fix-add"), "path_denied")
        self.assertEqual(self.error("agent.read", path="src/app.py", task="none"), "task_not_found")
        self.assertNotIn("agent.write", self.registry.tools)
        self.assertNotIn("agent.exec", self.registry.tools)
        self.workspace, plain = {"root": str(self.repo), "write": ["src/*"]}, self.workspace
        harness = AgentHarness({"workspaces": {"demo": plain, "direct": self.workspace}})
        self.addCleanup(harness.close)
        self.registry = Registry()
        harness.register(self.registry)
        self.assertEqual(self.error("agent.write", path="src/n.py", content="x"), "task_required")
        self.assertEqual(self.error("agent.apply", workspace="direct", task="a", changes=[]),
                         "tasks_not_enabled")

    def test_diff_hides_paths_outside_read_policy(self):
        self.build()
        result = self.apply([{"path": "src/secret.txt", "edits": [
            {"old_text": "nothing", "new_text": "x"}]}], checks=[])
        self.assertIsNone(result["problems"][0]["nearest"])
        result = self.apply([{"path": "src/secret.txt", "content": "changed\n",
                              "overwrite": True}], checks=[])
        self.assertTrue(result["applied"])
        self.assertEqual(result["diff"], "")
        self.assertEqual(self.call("agent.task_status", task="fix-add")["files"], [])

    @unittest.skipIf(os.name == "nt", "symlink creation needs privileges")
    def test_committed_symlink_cannot_redirect_a_change(self):
        outside = self.base / "outside.txt"
        outside.write_text("safe")
        (self.repo / "src" / "link.txt").symlink_to(outside)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "link")
        self.build()
        for change in ({"content": "x", "overwrite": True}, {"delete": True}):
            result = self.apply([{"path": "src/link.txt", **change}], checks=[])
            self.assertEqual(result["problems"][0]["error"], "path_denied")
        self.assertEqual(outside.read_text(), "safe")

    @unittest.skipIf(os.name == "nt", "POSIX hook script")
    def test_repository_hooks_do_not_run(self):
        marker = self.base / "hook-ran"
        for name in ("post-checkout", "pre-commit", "post-commit", "reference-transaction"):
            hook = self.repo / ".git" / "hooks" / name
            hook.parent.mkdir(exist_ok=True)
            hook.write_text("#!/bin/sh\ntouch '%s'\n" % marker)
            hook.chmod(0o755)
        self.build()
        self.assertTrue(self.apply(FIX, checks=[])["applied"])
        self.assertFalse(marker.exists())


class LifecycleTest(TaskCase):
    def test_restart_and_missing_worktree_keep_the_work(self):
        self.build()
        head = self.apply(FIX, checks=[])["head"]
        self.harness.close()
        self.build()
        status = self.call("agent.task_status", task="fix-add")
        self.assertEqual((status["head"], status["base"]), (head, self.sha))
        self.assertEqual(status["checks"]["state"], "not_run")
        for path in sorted(self.tree().rglob("*"), reverse=True):
            path.rmdir() if path.is_dir() else path.unlink()
        self.tree().rmdir()
        self.assertEqual(self.error("agent.task_status", task="fix-add"), "task_worktree_missing")
        result = self.apply([], wait=20)
        self.assertEqual((result["created"], result["head"], result["checks"]["state"]),
                         (False, head, "passed"))

    def test_foreign_or_switched_branches_are_never_taken_over(self):
        git(self.repo, "branch", "primus-agent/mine")
        self.build()
        self.assertEqual(self.error("agent.apply", task="mine", changes=FIX), "task_conflict")
        self.assertEqual(self.call("agent.tasks")["tasks"], [])
        self.apply([], checks=[])
        git(self.tree(), "switch", "-q", "-c", "elsewhere")
        self.assertEqual(self.error("agent.apply", task="fix-add", changes=FIX), "task_conflict")
        self.assertEqual(git(self.repo, "rev-parse", "elsewhere"), self.sha)

    def test_removed_task_name_restarts_from_the_current_base(self):
        self.build()
        self.apply(FIX, checks=[])
        git(self.repo, "merge", "-q", "primus-agent/fix-add")
        git(self.repo, "worktree", "remove", str(self.tree()))
        git(self.repo, "branch", "-q", "-d", "primus-agent/fix-add")
        result = self.apply([], checks=[])
        self.assertTrue(result["created"])
        self.assertEqual(result["base"], git(self.repo, "rev-parse", "HEAD"))
        self.assertNotEqual(result["base"], self.sha)

    def test_occupied_directory_limit_and_bad_base(self):
        self.tree("busy").mkdir(parents=True)
        (self.tree("busy") / "file").write_text("mine")
        self.build()
        self.assertEqual(self.error("agent.apply", task="busy", changes=[]), "task_conflict")
        self.assertNotIn("busy", (self.repo / ".git" / "config").read_text())
        with mock.patch("primus_gateway.agent_harness.tasks.MAX_TASKS", 1):
            self.apply([], checks=[])
            self.assertEqual(self.error("agent.apply", task="more", changes=[]),
                             "task_limit_reached")
        self.workspace["tasks"]["base"] = "no-such-branch"
        self.build()
        self.assertEqual(self.error("agent.apply", task="other", changes=[]),
                         "task_base_unavailable")

    def test_uncommitted_checkout_changes_stay_out_and_worktree_edits_are_reported(self):
        (self.repo / "src" / "app.py").write_bytes(b"work in progress\n")
        self.build()
        self.assertTrue(self.apply(FIX, checks=[])["applied"])
        self.assertEqual((self.repo / "src" / "app.py").read_bytes(), b"work in progress\n")
        (self.tree() / "README.md").write_bytes(b"manual edit\n")
        result = self.apply([{"path": "src/new.py", "content": "x\n"}], checks=[])
        self.assertEqual(result["uncommitted"], ["README.md"])
        self.assertNotIn("README", result["diff"])
        self.assertEqual((self.tree() / "README.md").read_bytes(), b"manual edit\n")


class CheckTest(TaskCase):
    def checks(self, **checks):
        self.workspace["tasks"]["checks"] = {
            name: value if isinstance(value, dict) else {"argv": [sys.executable, "-c", value]}
            for name, value in checks.items()}

    def test_selection_order_errors_env_and_output_tail(self):
        self.workspace["max_output"] = 1024
        self.checks(
            noisy="print('x' * 5000); print('VERDICT'); raise SystemExit(3)",
            env={"argv": [sys.executable, "-c", "import os; print(os.environ['MODE'])"],
                 "env": {"MODE": "strict"}},
            missing={"argv": ["no-such-command-for-primus"]})
        self.build()
        result = self.apply([], wait=20)["checks"]
        self.assertEqual(result["state"], "failed")
        rows = {row["name"]: row for row in result["results"]}
        self.assertEqual(rows["noisy"]["exit_code"], 3)
        self.assertIn("VERDICT", rows["noisy"]["output"])
        self.assertIn("strict", rows["env"]["output"])
        self.assertEqual((rows["missing"]["status"], rows["missing"]["output"]),
                         ("error", "command_not_found"))
        only = self.apply([], checks=["env"], wait=20)["checks"]
        self.assertEqual((only["state"], len(only["results"])), ("passed", 1))
        self.assertEqual(self.error("agent.apply", task="fix-add", changes=FIX, checks=["nope"]),
                         "check_not_found")
        self.assertEqual(git(self.tree(), "rev-parse", "HEAD"), self.sha)

    def test_polling_superseding_and_stale_results(self):
        self.checks(slow="import time; print('started', flush=True); time.sleep(30)",
                    after="print('second')")
        self.build()
        started = time.monotonic()
        first = self.apply([], wait=0)["checks"]
        self.assertEqual(first["state"], "running")
        self.assertEqual(self.call("agent.task_status", task="fix-add", wait=1)["checks"]["state"],
                         "running")
        # A rejected change must not disturb the running checks.
        self.assertFalse(self.apply([{"path": "src/none.py", "delete": True}])["applied"])
        self.assertEqual(self.call("agent.task_status", task="fix-add")["checks"]["state"],
                         "running")
        checks = self.apply(FIX, checks=[])["checks"]
        self.assertEqual((checks["state"], checks["stale"]), ("cancelled", True))
        self.assertEqual([row["status"] for row in checks["results"]], ["cancelled", "cancelled"])
        self.apply([], checks=["slow"], wait=0)
        self.harness.close()
        self.assertLess(time.monotonic() - started, 20)


class ConfigurationTest(TaskCase):
    def test_tools_and_permissions_follow_configuration(self):
        registry = self.build()
        self.assertLessEqual(TASK_TOOLS | {"agent.job_status", "agent.job_cancel"},
                             set(registry.tools))
        self.assertTrue(registry.tools["agent.apply"][1]["writes_local"])
        self.assertTrue(registry.tools["agent.task_status"][1]["read_only"])
        for name, entry in registry.tools.items():
            self.assertIn("task", entry[1]["arguments"]["properties"]) if name in (
                "agent.read", "agent.list", "agent.search") else None
        for _, _, description, _, _ in self.harness.definitions():
            self.assertLessEqual(len(description), 500)
        info = registry.call("tools.call", {"tool": "agent.info", "arguments": {}})["workspaces"][0]
        self.assertEqual((info["tasks"], info["checks"], info["write"]), (True, ["tests"], False))
        config = {"workspaces": {"demo": self.workspace}}
        self.assertEqual(harness_permissions(config),
                         ("workspace.read", "workspace.write", "process.exec"))
        del self.workspace["tasks"]["checks"]
        self.assertEqual(harness_permissions(config), ("workspace.read", "workspace.write"))
        self.assertNotIn("agent.job_status", self.build().tools)
        self.assertEqual(self.apply(FIX)["checks"], {"state": "not_run", "results": []})

    def test_invalid_task_configuration_fails_closed(self):
        plain = self.base / "plain"
        plain.mkdir()
        good = self.workspace["tasks"]
        cases = [
            {"root": str(plain)}, {"write": []}, {"tasks": {}},
            {"tasks": {**good, "extra": 1}},
            {"tasks": {**good, "worktrees": "relative"}},
            {"tasks": {**good, "worktrees": str(self.repo / "trees")}},
            {"tasks": {**good, "worktrees": str(self.base)}},
            {"tasks": {**good, "worktrees": str(self.repo / "README.md")}},
            {"tasks": {**good, "base": "--upload-pack=x"}},
            {"tasks": {**good, "base": "a..b"}},
            {"tasks": {**good, "checks": {"Bad Name": {"argv": ["x"]}}}},
            {"tasks": {**good, "checks": {"a": {"argv": []}}}},
            {"tasks": {**good, "checks": {"a": {"argv": ["x"], "timeout": 9999}}}},
            {"tasks": {**good, "checks": {"a": {"argv": ["x"], "env": {"A=B": "x"}}}}},
        ]
        for change in cases:
            with self.subTest(change=change), self.assertRaises(ValueError):
                AgentHarness({"workspaces": {"demo": {**self.workspace, **change}}})

    def test_schema_rejects_bad_arguments_and_gateway_replays_once(self):
        registry = self.build()
        for arguments in ({"task": "../x"}, {"task": "Bad"}, {"task": "a", "changes": [{}]},
                          {"task": "a", "message": "  "}, {"task": "a", "wait": 21},
                          {"task": "a", "changes": [{"path": "a", "edits": []}]}):
            self.assertEqual(self.error("agent.apply", **{"changes": [], **arguments}),
                             "invalid_arguments")
        gateway = Gateway(registry, str(self.base / "rpc.sqlite3"), "test")
        self.addCleanup(gateway.close)
        raw = encode({"op": "tools.call", "args": {"tool": "agent.apply", "arguments": {
            "workspace": "demo", "task": "fix-add", "changes": FIX, "checks": []}}})
        first = gateway.handle("r1", raw)
        self.assertTrue(first["result"]["applied"])
        self.assertEqual(gateway.handle("r1", raw), first)
        self.assertEqual(git(self.repo, "rev-list", "--count", "main..primus-agent/fix-add"), "1")
        rest = RestGateway(gateway, {"t" * 32: {"scopes": ["read"]}})
        self.assertEqual(rest._scope_for("agent.apply"), "write")
        self.assertEqual(rest._scope_for("agent.task_status"), "read")


if __name__ == "__main__":
    unittest.main()
