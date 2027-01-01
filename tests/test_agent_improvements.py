"""Tests for agent harness round-trip improvements."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from primus_gateway.agent_harness import AgentHarnessModule, harness_permissions
from primus_gateway.core import Registry, ToolError
from primus_gateway.modules import ModuleManager


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], text=True, stderr=subprocess.DEVNULL).strip()


class HarnessImprovementTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "workspace"
        self.root.mkdir()

    def build(self, workspace):
        workspace.setdefault("root", str(self.root))
        config = {"workspaces": {"demo": workspace}}
        registry = Registry()
        manager = ModuleManager(registry, permissions=harness_permissions(config))
        manager.add(AgentHarnessModule(), config)
        manager.load()
        self.addCleanup(manager.close)
        return registry, config

    def call(self, registry, tool, **arguments):
        return registry.call("tools.call", {
            "tool": tool, "arguments": {"workspace": "demo", **arguments}})

    def direct(self, registry, tool, **arguments):
        return registry.call("tools.call", {"tool": tool, "arguments": arguments})

    def error(self, registry, tool, **arguments):
        with self.assertRaises(ToolError) as caught:
            self.call(registry, tool, **arguments)
        return caught.exception.code

    def test_list_skips_caches_and_supports_names_only_and_glob(self):
        (self.root / "src").mkdir()
        (self.root / "src" / "app.py").write_text("print('world')\n")
        (self.root / "src" / "notes.txt").write_text("world\n")
        for folder in ("__pycache__", "node_modules/pkg", "dist",
                       ".pytest_cache", ".venv/lib", "build"):
            (self.root / folder).mkdir(parents=True, exist_ok=True)
        (self.root / "__pycache__" / "app.pyc").write_bytes(b"\0")
        (self.root / "node_modules" / "pkg" / "index.js").write_text("world\n")
        (self.root / "dist" / "bundle.js").write_text("world\n")
        (self.root / ".pytest_cache" / "state").write_text("world\n")
        (self.root / ".venv" / "lib" / "mod.py").write_text("world\n")
        registry, _ = self.build({"read": ["*"]})

        listed = self.call(registry, "agent.list", recursive=True, names_only=True)
        self.assertTrue(listed["names_only"])
        self.assertEqual(listed["entries"], ["src", "src/app.py", "src/notes.txt"])
        self.assertIsNone(listed["next"])

        python_only = self.call(registry, "agent.list", recursive=True,
                                names_only=True, glob="*.py")
        self.assertEqual(python_only["entries"], ["src/app.py"])
        scoped = self.call(registry, "agent.list", path="src", names_only=True,
                           glob="src/*.txt")
        self.assertEqual(scoped["entries"], ["src/notes.txt"])
        self.assertEqual(self.error(registry, "agent.list", glob=""), "invalid_arguments")

        found = self.call(registry, "agent.search", query="world")
        self.assertEqual([match["path"] for match in found["matches"]],
                         ["src/app.py", "src/notes.txt"])

    def test_read_accepts_one_based_line_ranges(self):
        (self.root / "lines.txt").write_bytes(b"one\ntwo\nthree\nfour\n")
        registry, _ = self.build({"read": ["*"]})
        result = self.call(registry, "agent.read", path="lines.txt",
                           start_line=2, end_line=3)
        self.assertEqual(result["text"], "two\nthree\n")
        self.assertEqual((result["start_line"], result["end_line"], result["total_lines"]),
                         (2, 3, 4))
        self.assertEqual(result["next"], len("one\ntwo\nthree\n"))
        self.assertTrue(result["truncated"])
        single = self.call(registry, "agent.read", path="lines.txt", start_line=4)
        self.assertEqual((single["text"], single["end_line"], single["next"]),
                         ("four\n", 4, None))
        self.assertFalse(single["truncated"])
        past = self.call(registry, "agent.read", path="lines.txt", start_line=99)
        self.assertEqual((past["text"], past["next"], past["truncated"]),
                         ("", None, False))
        self.assertEqual(self.error(registry, "agent.read", path="lines.txt",
                                    start_line=3, end_line=2), "invalid_arguments")
        self.assertEqual(self.error(registry, "agent.read", path="lines.txt",
                                    start_line=1, offset=2), "invalid_arguments")
        self.assertEqual(self.error(registry, "agent.read", path="lines.txt",
                                    start_line=0), "invalid_arguments")

    def test_workspace_checks_are_listed_and_runnable_by_name(self):
        registry, config = self.build({
            "read": ["*"],
            "checks": {
                "ok": {"argv": [sys.executable, "-c", "print('ok')"]},
                "bad": {"argv": [sys.executable, "-c", "import sys; sys.exit(3)"]},
            },
        })
        self.assertIn("process.exec", harness_permissions(config))
        self.assertIn("agent.check", registry.tools)
        self.assertNotIn("agent.exec", registry.tools)
        info = self.direct(registry, "agent.info")["workspaces"][0]
        self.assertEqual(info["checks"], ["bad", "ok"])
        self.assertTrue(info["check"])

        passed = self.call(registry, "agent.check", checks=["ok"], wait=20)
        self.assertEqual(passed["state"], "passed")
        self.assertEqual((passed["results"][0]["status"],
                          passed["results"][0]["exit_code"]), ("exited", 0))
        self.assertIn("ok", passed["results"][0]["output"])
        failed = self.call(registry, "agent.check", checks=["bad"], wait=20)
        self.assertEqual((failed["state"], failed["results"][0]["exit_code"]),
                         ("failed", 3))
        all_checks = self.call(registry, "agent.check", wait=20)
        self.assertEqual([item["name"] for item in all_checks["results"]], ["bad", "ok"])
        self.assertEqual(all_checks["state"], "failed")
        self.assertEqual(self.error(registry, "agent.check", checks=["missing"]),
                         "check_not_found")
        self.assertEqual(self.error(registry, "agent.check", checks=[]),
                         "invalid_arguments")

    def test_exec_returns_a_32k_page_and_job_status_allows_64k(self):
        registry, _ = self.build({
            "read": ["*"], "commands": [sys.executable], "max_output": 65536,
        })
        started = self.call(registry, "agent.exec",
                            argv=[sys.executable, "-c", "print('A' * 40000)"], wait=20)
        self.assertEqual(started["status"], "exited")
        self.assertEqual(len(started["output"]), 32000)
        self.assertEqual(started["next"], 32000)
        rest = self.direct(registry, "agent.job_status", job_id=started["job_id"],
                           offset=started["next"], limit=64000)
        self.assertEqual(rest["output"].rstrip("\r\n"), "A" * 8000)
        self.assertIsNone(rest["next"])

    def test_agent_info_reports_git_freshness_against_origin_main(self):
        repo = Path(self.temp.name) / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        git(repo, "checkout", "-q", "-b", "main")
        git(repo, "config", "user.email", "test@example.com")
        git(repo, "config", "user.name", "Test")
        (repo / "a.txt").write_text("one\n")
        git(repo, "add", "a.txt")
        git(repo, "commit", "-q", "-m", "first")
        origin = git(repo, "rev-parse", "HEAD")
        (repo / "a.txt").write_text("second version\n")
        git(repo, "commit", "-q", "-am", "second")
        git(repo, "update-ref", "refs/remotes/origin/main", origin)
        registry, _ = self.build({"root": str(repo), "read": ["*"]})
        info = self.direct(registry, "agent.info")["workspaces"][0]["git"]
        self.assertEqual(info["branch"], "main")
        self.assertEqual(info["origin_main"], origin)
        self.assertEqual((info["ahead"], info["behind"], info["stale"]), (1, 0, False))
        self.assertFalse(info["dirty"], git(repo, "status", "--porcelain"))


if __name__ == "__main__":
    unittest.main()
