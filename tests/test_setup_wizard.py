"""First-run setup wizard: validation, written files, secrets hygiene, self-test."""
import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from primus_gateway import setup_wizard as wizard
from primus_gateway.setup_wizard import SetupError


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class WizardBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        patcher = mock.patch.dict(os.environ, {"PRIMUS_GATEWAY_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.repo = self.tmp / "project"
        self.repo.mkdir()
        (self.repo / "README.md").write_text("# demo\n", encoding="utf-8")
        git("init", "-q", cwd=self.repo)
        git("add", "-A", cwd=self.repo)
        git("-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-qm", "init", cwd=self.repo)

    def plan(self, **overrides):
        values = dict(name="demo", repo=str(self.repo), allow=["README.md"], library=None,
                      chats=False, port=wizard.DEFAULT_PORT)
        values.update(overrides)
        return wizard.build_plan(**values)


class ValidationTest(unittest.TestCase):
    def test_names(self):
        self.assertEqual(wizard.validate_name(" My-Setup_1 "), "my-setup_1")
        for bad in ("", "a b", "../x", "x" * 49):
            with self.assertRaises(SetupError):
                wizard.validate_name(bad)

    def test_allow_rejects_dangerous_patterns(self):
        for bad in ("*", "**", "*/*", "/etc/passwd", "C:/Windows/win.ini", "../x", "a/../b", "", "  "):
            with self.assertRaises(SetupError, msg=bad):
                wizard.validate_allow([bad])
        with self.assertRaises(SetupError):
            wizard.validate_allow([])

    def test_allow_normalises_and_warns(self):
        patterns, warnings = wizard.validate_allow(["docs\\*", "README.md", "README.md", ".env"])
        self.assertEqual(patterns, ["docs/*", "README.md", ".env"])
        self.assertEqual(len(warnings), 2)  # wildcard crossing folders + secret-looking name

    def test_free_port_skips_a_busy_port(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy_port = busy.getsockname()[1]
            self.assertNotEqual(wizard.free_port(max(busy_port, 1024)), busy_port)
        with self.assertRaises(SetupError):
            wizard.free_port(80)


class PlanTest(WizardBase):
    def test_repository_plan_is_read_only_loopback(self):
        plan = self.plan(allow=["README.md", "docs/*"])
        self.assertEqual(plan["scopes"], ["read"])
        command = plan["command"]
        self.assertIn("--rest", command)
        self.assertEqual(command[command.index("--host") + 1], "127.0.0.1")
        self.assertNotIn("--st-chats", command)
        self.assertEqual([command[i + 1] for i, part in enumerate(command) if part == "--allow"],
                         ["README.md", "docs/*"])

    def test_requires_something_to_expose_and_a_real_repo(self):
        with self.assertRaises(SetupError):
            self.plan(repo=None, allow=[])
        with self.assertRaises(SetupError):
            self.plan(repo=str(self.tmp / "missing"))
        plain = self.tmp / "plain"
        plain.mkdir()
        with self.assertRaises(SetupError):
            self.plan(repo=str(plain))  # not a git repository

    def test_refuses_storage_inside_exposed_repository(self):
        with mock.patch.dict(os.environ, {"PRIMUS_GATEWAY_HOME": str(self.repo / ".gw")}):
            with self.assertRaises(SetupError):
                self.plan()

    def test_chats_require_library_and_create_write_token(self):
        with self.assertRaises(SetupError):
            self.plan(chats=True)
        library = self.tmp / "lib"
        (library / "cards").mkdir(parents=True)
        plan = self.plan(repo=None, allow=[], library=str(library), chats=True)
        self.assertEqual(plan["scopes"], ["read", "write"])
        self.assertIn("--st-chats", plan["command"])
        with self.assertRaises(SetupError):
            self.plan(repo=None, allow=[], library=str(self.tmp))  # no cards/lorebooks/personas

    def test_allow_without_repo_is_an_error(self):
        library = self.tmp / "lib"
        (library / "cards").mkdir(parents=True)
        with self.assertRaises(SetupError):
            self.plan(repo=None, allow=["README.md"], library=str(library))


class FilesTest(WizardBase):
    def test_written_files_hold_the_token_only_privately(self):
        plan = self.plan()
        written = wizard.write_setup(plan)
        directory = plan["directory"]
        token = written["token"]
        stored = json.loads((directory / "tokens.json").read_text(encoding="utf-8"))
        self.assertEqual(stored[0]["token"], token)
        for launcher in ("start.ps1", "start.sh"):
            self.assertNotIn(token, (directory / launcher).read_text(encoding="utf-8"))
        mcp = json.loads((directory / "client-generic-mcp.json").read_text(encoding="utf-8"))
        entry = mcp["mcpServers"]["primus-demo"]
        self.assertEqual(entry["url"], plan["url"] + "/mcp")
        self.assertEqual(entry["headers"]["Authorization"], "Bearer " + token)
        self.assertIn(token, (directory / "client-claude-code.txt").read_text(encoding="utf-8"))
        if os.name != "nt":
            for path in directory.iterdir():
                self.assertEqual(path.stat().st_mode & 0o077, 0, path.name)

    def test_existing_setup_needs_force(self):
        plan = self.plan()
        wizard.write_setup(plan)
        with self.assertRaises(SetupError):
            wizard.write_setup(plan)
        wizard.write_setup(plan, force=True)

    def test_launchers_quote_unusual_paths(self):
        command = ["C:\\Program Files\\Python\\python.exe", "-m", "primus_gateway", "--allow", "it's here.md"]
        self.assertIn("'it''s here.md'", wizard.launcher_powershell(command))
        self.assertIn("'it'\"'\"'s here.md'", wizard.launcher_shell(command))


class InteractiveTest(WizardBase):
    def answers(self, *replies):
        lines = []
        with mock.patch("builtins.input", side_effect=list(replies)):
            result = wizard.interactive_answers(lines.append)
        return result, "\n".join(lines)

    def test_retries_bad_answers_and_collects_choices(self):
        result, shown = self.answers(
            "y", str(self.tmp / "nope"), str(self.repo),   # repo: first path is wrong
            "*", "README.md docs/*",                       # allow: wildcard refused, then accepted
            "n",                                           # no SillyTavern library
            "")                                            # default name
        self.assertEqual(result["repo"], str(self.repo))
        self.assertEqual(result["allow"], ["README.md", "docs/*"])
        self.assertEqual((result["name"], result["chats"], result["library"]), ("default", False, None))
        self.assertIn("repository folder not found", shown)
        self.assertIn("whole repository", shown)

    def test_input_ending_is_a_clean_error(self):
        with mock.patch("builtins.input", side_effect=EOFError):
            with self.assertRaises(SetupError):
                wizard.interactive_answers(lambda *_: None)


class MainTest(WizardBase):
    def run_main(self, *argv):
        lines = []
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = wizard.main(list(argv), out=lines.append)
        return code, "\n".join(lines), err.getvalue()

    def test_non_interactive_without_self_test_never_prints_the_token(self):
        code, output, _ = self.run_main("--repo", str(self.repo), "--allow", "README.md",
                                        "--name", "ci", "--no-verify")
        self.assertEqual(code, 0)
        token = json.loads((self.home / "setup" / "ci" / "tokens.json").read_text(encoding="utf-8"))[0]["token"]
        self.assertNotIn(token, output)
        self.assertIn("client-generic-mcp.json", output)

    def test_errors_use_exit_code_2(self):
        code, _, err = self.run_main("--repo", str(self.repo), "--allow", "*", "--no-verify")
        self.assertEqual(code, 2)
        self.assertIn("whole repository", err)

    def test_self_test_starts_the_real_gateway_and_stops_it(self):
        port = wizard.free_port(18800)
        code, output, _ = self.run_main("--repo", str(self.repo), "--allow", "README.md",
                                        "--port", str(port), "--name", "live")
        self.assertEqual(code, 0, output)
        self.assertIn("[ok] your token lists tools", output)
        with socket.socket() as probe:
            probe.settimeout(1)
            self.assertNotEqual(probe.connect_ex(("127.0.0.1", port)), 0)  # no process left behind


if __name__ == "__main__":
    unittest.main()
