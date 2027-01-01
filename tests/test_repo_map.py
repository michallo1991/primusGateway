"""Tests for the startup repo-map.md snapshot."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from primus_gateway import repo_map
from primus_gateway.core import ToolError

PROJECT = Path(__file__).resolve().parents[1]


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], text=True, stderr=subprocess.DEVNULL).strip()


def make_repo(base):
    repo = base / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    (repo / "app.py").write_text("print('hello')\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")
    for folder in ("__pycache__", "node_modules/pkg", "dist", ".pytest_cache",
                   ".venv/lib", "build"):
        (repo / folder).mkdir(parents=True, exist_ok=True)
    (repo / "__pycache__" / "app.cpython-314.pyc").write_bytes(b"\0" * 40)
    (repo / "node_modules" / "pkg" / "index.js").write_text("noise\n")
    (repo / "dist" / "bundle.js").write_text("noise\n")
    (repo / ".pytest_cache" / "state").write_text("noise\n")
    (repo / ".venv" / "lib" / "mod.py").write_text("noise\n")
    (repo / "build" / "out.txt").write_text("noise\n")
    (repo / ".env").write_text("SECRET=1\n")
    git(repo, "add", "app.py", "docs/guide.md")
    git(repo, "commit", "-q", "-m", "first")
    first = git(repo, "rev-parse", "HEAD")
    (repo / "app.py").write_text("print('newer')\n", encoding="utf-8")
    git(repo, "commit", "-q", "-am", "second")
    git(repo, "update-ref", "refs/remotes/origin/main", git(repo, "rev-parse", "HEAD"))
    git(repo, "reset", "-q", "--hard", first)
    return repo


class RepoMapTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.repo = make_repo(self.base)

    def test_render_has_sizes_git_status_and_skips_noise_and_secrets(self):
        text = repo_map.render(self.repo, {}, generated="2027-01-01 00:00 UTC")
        self.assertIn("# Repository map", text)
        self.assertIn("Generated at gateway startup: 2027-01-01 00:00 UTC", text)
        self.assertIn("app.py (", text)
        self.assertIn("docs/", text)
        self.assertIn("guide.md (", text)
        self.assertIn("behind 1", text)
        self.assertIn("STALE", text)
        self.assertIn("GitHub module is not configured", text)
        for noise in ("__pycache__", "node_modules", "dist", ".pytest_cache",
                      ".venv", "build", "app.cpython", ".env", "SECRET"):
            self.assertNotIn(noise, text)

    def test_open_pull_requests_use_compact_github_rows(self):
        class FakeGitHub:
            repositories = {"gateway": object()}

            def __init__(self):
                self.calls = []

            def pr_list(self, arguments):
                self.calls.append(arguments)
                return {"pulls": [{"number": 5, "title": "Fix build", "draft": True,
                                   "head_ref": "fix/build", "base_ref": "main",
                                   "updated_at": "2027-01-01T10:00:00Z"}],
                        "next": None}

        github = FakeGitHub()
        text = repo_map.render(self.repo, {}, github=github)
        self.assertEqual(github.calls, [{"repo": "gateway", "state": "open",
                                         "limit": repo_map.MAX_PR_ROWS, "compact": True}])
        self.assertIn("### `gateway`", text)
        self.assertIn("#5 Fix build (draft)", text)
        self.assertIn("`fix/build` -> `main`", text)

    def test_pr_errors_are_reported_without_leaking_details(self):
        class FailingGitHub:
            repositories = {"gateway": object()}

            def pr_list(self, arguments):
                raise ToolError("github_auth_unavailable")

        text = repo_map.render(self.repo, {}, github=FailingGitHub())
        self.assertIn("unavailable (github_auth_unavailable)", text)

    def test_cli_writes_repo_map_next_to_database(self):
        database = self.base / "session" / "rpc.db"
        done = subprocess.run(
            [sys.executable, "-m", "primus_gateway", "--database", str(database),
             "--repo", str(self.repo), "--allow", "app.py"],
            input='REQUEST-r1: {"op":"system.ping"}\n', cwd=str(PROJECT),
            capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        path = database.parent / "repo-map.md"
        self.assertTrue(path.is_file())
        text = path.read_text(encoding="utf-8")
        self.assertIn("# Repository map", text)
        self.assertIn("app.py (", text)
        self.assertNotIn("__pycache__", text)

    def test_cli_can_disable_or_redirect_the_map(self):
        database = self.base / "session2" / "rpc.db"
        target = self.base / "shared" / "map.md"
        done = subprocess.run(
            [sys.executable, "-m", "primus_gateway", "--database", str(database),
             "--repo", str(self.repo), "--allow", "app.py", "--repo-map", str(target)],
            input='REQUEST-r1: {"op":"system.ping"}\n', cwd=str(PROJECT),
            capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(target.is_file())
        self.assertFalse((database.parent / "repo-map.md").exists())

        database3 = self.base / "session3" / "rpc.db"
        done = subprocess.run(
            [sys.executable, "-m", "primus_gateway", "--database", str(database3),
             "--repo", str(self.repo), "--allow", "app.py", "--no-repo-map"],
            input='REQUEST-r1: {"op":"system.ping"}\n', cwd=str(PROJECT),
            capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse((database3.parent / "repo-map.md").exists())


if __name__ == "__main__":
    unittest.main()
