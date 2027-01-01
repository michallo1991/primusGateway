"""Tests for the one-command new-session helper."""
import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from primus_gateway import new_session


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], text=True, stderr=subprocess.DEVNULL).strip()


class NewSessionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        git(self.repo, "checkout", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "test@example.com")
        git(self.repo, "config", "user.name", "Test")
        (self.repo / "app.py").write_bytes(b"print('old')\n")
        git(self.repo, "add", "app.py")
        git(self.repo, "commit", "-q", "-m", "old")
        origin = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "app.py").write_bytes(b"print('new')\n")
        git(self.repo, "commit", "-q", "-am", "new")
        git(self.repo, "update-ref", "refs/remotes/origin/main", origin)
        self.oauth = self.base / "oauth-client.json"
        self.oauth.write_text("{}")
        self.token = self.base / "token-sheets.json"
        self.sessions = self.base / "sessions"

    def run_main(self, *args, sheet="sheet-123"):
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(new_session, "create_mailbox_for",
                                return_value=sheet) as mailbox, \
                contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(errors):
            code = new_session.main(list(args))
        return code, output.getvalue(), errors.getvalue(), mailbox

    def new_args(self, *extra):
        return (
            "--repo", str(self.repo), "--oauth-client", str(self.oauth),
            "--token-file", str(self.token), "--sessions-dir", str(self.sessions),
            "--no-fetch", "--base", "origin/main", "--session-name", "demo",
            "--dry-run", *extra,
        )

    def test_new_session_creates_sheet_worktree_and_tuned_gateway_command(self):
        code, output, errors, mailbox = self.run_main(*self.new_args())
        self.assertEqual(code, 0, errors)
        mailbox.assert_called_once()
        self.assertIn("Mailbox: https://docs.google.com/spreadsheets/d/sheet-123/edit",
                      output)
        session_dirs = list(self.sessions.iterdir())
        self.assertEqual(len(session_dirs), 1)
        session_dir = session_dirs[0]
        session = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
        self.assertEqual(session["spreadsheet_id"], "sheet-123")
        self.assertEqual(session["title"].split(" — ")[0], "Primus Gateway")
        command = session["gateway_command"]
        for flag in ("--sheets", "sheet-123", "--database", str(session_dir / "rpc.sqlite3"),
                     "--sheets-max-response", "100000", "--sheets-spill", str(new_session.SPILL_DEFAULT),
                     "--compact-sheets", "--adaptive-poll", "--archive-sheets",
                     "--repo-map", str(session_dir / "repo-map.md"),
                     "--worktree", str(session_dir / "worktree")):
            self.assertIn(flag, command)
        self.assertIn("--module-config", command)
        self.assertIn("agent_harness=@" + str(session_dir / "agent-harness.json"), command)
        self.assertEqual(command[command.index("--token-file") + 1], str(self.token))
        # The worktree starts from the fetched/known origin/main commit.
        worktree = session_dir / "worktree"
        self.assertEqual((worktree / "app.py").read_bytes().replace(b"\r\n", b"\n"),
                         b"print('old')\n")
        self.assertTrue(session["branch"].startswith("session/"))
        self.assertTrue(session["branch"].endswith("-demo"))
        self.assertEqual(session["base_commit"], git(self.repo, "rev-parse", "origin/main"))
        self.assertEqual(session["head"], session["base_commit"])
        config = json.loads((session_dir / "agent-harness.json").read_text(encoding="utf-8"))
        workspace = config["workspaces"]["repo"]
        self.assertEqual(workspace["root"], str(self.repo.resolve()))
        self.assertEqual(workspace["read"], ["*"])
        self.assertIn("git_status", workspace["checks"])
        self.assertIn("Gateway command:", output)

    def test_resume_reuses_the_stored_command_without_a_new_sheet(self):
        code, _, errors, mailbox = self.run_main(*self.new_args())
        self.assertEqual(code, 0, errors)
        session_dir = next(self.sessions.iterdir())
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(new_session, "create_mailbox_for") as again, \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = new_session.main(["--resume", str(session_dir), "--dry-run"])
        self.assertEqual(code, 0, errors)
        again.assert_not_called()
        self.assertIn("Resuming session: " + str(session_dir), output.getvalue())
        self.assertIn("--sheets sheet-123", output.getvalue())

    def test_sheet_failure_cleans_up_the_worktree_and_branch(self):
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(new_session, "create_mailbox_for",
                               side_effect=new_session.SessionError("no Google")) as _, \
                contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(errors):
            code = new_session.main(list(self.new_args()))
        self.assertEqual(code, 2)
        self.assertIn("no Google", errors.getvalue())
        self.assertEqual(list(self.sessions.iterdir()) if self.sessions.exists() else [], [])
        self.assertEqual(git(self.repo, "branch", "--list", "session/*"), "")
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain").count("worktree "), 1)

    def test_no_agent_with_allow_exposes_git_module_and_no_worktree(self):
        code, output, errors, _ = self.run_main(
            "--repo", str(self.repo), "--oauth-client", str(self.oauth),
            "--token-file", str(self.token), "--sessions-dir", str(self.sessions),
            "--no-fetch", "--base", "origin/main", "--no-worktree", "--no-agent",
            "--allow", "app.py", "--dry-run")
        self.assertEqual(code, 0, errors)
        session = json.loads(next(self.sessions.iterdir()).joinpath(
            "session.json").read_text(encoding="utf-8"))
        command = session["gateway_command"]
        self.assertIn("--repo", command)
        self.assertIn("app.py", command)
        self.assertNotIn("--worktree", command)
        self.assertNotIn("--module-config", command)
        self.assertIsNone(session["agent_harness"])

    def test_custom_agent_config_is_not_overwritten(self):
        custom = self.base / "custom-agent.json"
        custom.write_text(json.dumps({"workspaces": {
            "notes": {"root": str(self.repo), "read": ["app.py"]}}}), encoding="utf-8")
        code, _, errors, _ = self.run_main(*self.new_args(
            "--agent-harness", str(custom)))
        self.assertEqual(code, 0, errors)
        session = json.loads(next(self.sessions.iterdir()).joinpath(
            "session.json").read_text(encoding="utf-8"))
        self.assertEqual(session["agent_harness"], str(custom.resolve()))
        self.assertFalse((next(self.sessions.iterdir()) / "agent-harness.json").exists())

    def test_errors_are_reported_without_traceback(self):
        code, _, errors, _ = self.run_main("--dry-run")
        self.assertEqual(code, 2)
        self.assertIn("--oauth-client is required", errors)
        code, _, errors, _ = self.run_main(
            "--repo", str(self.base / "missing"), "--oauth-client", str(self.oauth),
            "--sessions-dir", str(self.sessions), "--dry-run")
        self.assertEqual(code, 2)
        self.assertIn("repository folder not found", errors)

    def test_slug_and_agent_config_are_stable(self):
        self.assertEqual(new_session.slug("My Repo 2!"), "my-repo-2")
        self.assertEqual(new_session.slug("123"), "s-123")
        self.assertEqual(new_session.slug(""), "session")
        config = new_session.clean_agent_config(self.repo, "123 repo")
        workspace = config["workspaces"]["s-123-repo"]
        self.assertEqual(workspace["timeout"], 120)
        self.assertEqual(workspace["max_output"], 65536)
        self.assertNotIn("shell", workspace)


if __name__ == "__main__":
    unittest.main()
