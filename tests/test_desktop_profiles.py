import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from primus_gateway.profiles import Profiles, DEFAULT, validate_profile, command_args
from primus_gateway.process_lock import process_lock


class ProfilesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.credential = self.root / "client.json"
        self.credential.write_text("{}")
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.store = Profiles(self.root / "profiles")
        self.profile = dict(DEFAULT, name="example", mailbox="sheet123",
                            credential=str(self.credential), repo=str(self.repo), allow=["README.md"])

    def test_roundtrip_and_arguments(self):
        p = self.store.save(self.profile)
        self.assertEqual(self.store.list(), ["example"])
        self.assertEqual(self.store.load("example"), p)
        args = command_args(p, self.store.runtime("example"))
        self.assertIn("--sheets", args)
        self.assertIn("--allow=README.md", args)
        self.assertIn("--oauth-client", args)
        self.assertIn("--token-file", args)
        self.assertNotIn("--mcp-command", args)
        self.assertNotIn("--plugin=", args)

    def test_no_permission_change_on_existing_mailbox(self):
        self.store.save(self.profile)
        for changed in (dict(self.profile, name="other"),
                        dict(self.profile, allow=["*"]),
                        dict(self.profile, plugins=["extra"]),
                        dict(self.profile, mailbox="new")):
            with self.assertRaises(ValueError):
                self.store.save(changed)
        self.store.save(dict(self.profile, compact=True, idle_fast=True))
        self.assertTrue(self.store.load("example")["idle_fast"])
        self.store.save(dict(self.profile, name="new", mailbox="new"))
        self.assertEqual(self.store.list(), ["example", "new"])

    def test_create_and_explicit_mcp(self):
        p = dict(self.profile, mailbox="", mcp_command="trusted.exe", mcp_args=["--flag", "two words"],
                 plugins=["test"], compact=True, idle_fast=True)
        args = command_args(p, self.store.runtime("example"), creating=True)
        for expected in ("--create-sheets", "--once", "--mcp-arg=--flag", "--mcp-arg=two words",
                         "--plugin=test", "--compact-sheets", "--idle-fast-sheets"):
            self.assertIn(expected, args)
        self.assertNotIn("--sheets", args)

    def test_explicit_policy_changes_require_fresh_mailbox(self):
        old = dict(self.profile)
        old.pop("tool_policy")
        self.assertIsNone(self.store.save(old)["tool_policy"])
        policy = {"git.head": "allow", "git.read": "ask"}
        with self.assertRaises(ValueError):
            self.store.save(dict(self.profile, tool_policy=policy))
        p = self.store.save(dict(self.profile, name="restricted", mailbox="fresh", tool_policy=policy))
        args = command_args(p, self.store.runtime("restricted"))
        self.assertIn('--tool-policy={"git.head":"allow","git.read":"ask"}', args)
        self.assertIn("--local-approval", args)
        self.assertEqual(self.store.load("restricted")["tool_policy"], policy)
        with self.assertRaises(ValueError):
            self.store.save(dict(p, tool_policy={"git.head": "deny"}))

    def test_invalid_profiles(self):
        for changed in (dict(self.profile, name="../escape"), dict(self.profile, name="CON"),
                        dict(self.profile, allow=[]), dict(self.profile, auth="none"),
                        dict(self.profile, mailbox="https://example.com"),
                        dict(self.profile, mcp_args=["arg"]), dict(self.profile, plugins=["bad name"]),
                        dict(self.profile, transport="docs", compact=True)):
            with self.assertRaises(ValueError):
                validate_profile(changed)
        inside = self.repo / "key.json"
        inside.touch()
        with self.assertRaises(ValueError):
            validate_profile(dict(self.profile, credential=str(inside)))

    def test_process_lock_released(self):
        folder = self.root / "locks"
        with process_lock("mailbox", folder):
            with self.assertRaises(RuntimeError):
                with process_lock("mailbox", folder):
                    pass
        with process_lock("mailbox", folder):
            pass


if __name__ == "__main__":
    unittest.main()
