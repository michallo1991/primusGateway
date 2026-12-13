import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from primus_gateway.core import Registry
from primus_gateway.profiles import DEFAULT, command_args
from primus_gateway.tool_inventory import PolicyEditor, adapter_args, inventory, parse_inventory


class InventoryTest(unittest.TestCase):
    def make_inventory(self):
        registry = Registry(policy={"demo.read": "ask"})
        for name, enabled, read_only in [
            ("demo.read", True, True), ("demo.new", True, True),
            ("demo.write", True, False), ("demo.disabled", False, True),
        ]:
            registry.add(name, lambda a: self.fail("discovery executed a tool"),
                         name, {}, enabled=enabled, read_only=read_only)
        return json.dumps(inventory(registry))

    def test_inventory_contains_denied_tools_without_execution(self):
        raw = self.make_inventory()
        self.assertEqual(parse_inventory(raw), {
            "demo.read": True, "demo.new": True,
            "demo.write": False, "demo.disabled": False})
        rows = {r["name"]: r for r in json.loads(raw)}
        self.assertEqual(rows["demo.read"]["permission"], "ask")
        self.assertEqual(rows["demo.new"]["permission"], "deny")

    def test_new_tools_are_denied_and_old_grants_not_silently_removed(self):
        editor = PolicyEditor({"demo.read": "ask", "demo.missing": "allow"})
        editor.scan(self.make_inventory(), ("profile",))
        rows = {name: (state, effective, saved) for name, state, effective, saved in editor.rows()}
        self.assertEqual(rows["demo.new"], ("available", "deny", "—"))
        self.assertEqual(rows["demo.missing"], ("not discovered", "deny", "allow"))
        self.assertEqual(editor.policy, {"demo.read": "ask", "demo.missing": "allow"})
        editor.set_mode("demo.new", "allow", ("profile",))
        self.assertEqual(editor.policy["demo.new"], "allow")
        editor.set_mode("demo.missing", "deny", ("profile",))
        self.assertNotIn("demo.missing", editor.policy)

    def test_reject_grants_to_unavailable_or_stale_tools(self):
        editor = PolicyEditor({})
        editor.scan(self.make_inventory(), ("profile",))
        for name, source in [("demo.read", ("changed",)), ("demo.write", ("profile",)),
                             ("demo.disabled", ("profile",)), ("demo.unknown", ("profile",))]:
            with self.assertRaises(ValueError):
                editor.set_mode(name, "allow", source)
        self.assertEqual(editor.policy, {})
        editor.set_mode("demo.read", "ask", ("profile",))
        self.assertEqual(editor.policy, {"demo.read": "ask"})

    def test_legacy_and_invalid_inventory(self):
        editor = PolicyEditor()
        editor.scan(self.make_inventory(), ("profile",))
        self.assertEqual(dict((r[0], r[2]) for r in editor.rows())["demo.new"], "allow")
        with self.assertRaises(ValueError):
            editor.set_mode("demo.new", "deny", ("profile",))
        editor.restrict()
        self.assertEqual(editor.policy, {})
        before = editor.found.copy()
        for raw in ('{}', '[{"name":"bad","eligible":true,"permission":"allow"}]',
                    '[{"name":"demo.x","eligible":false,"permission":"allow"}]'):
            with self.assertRaises(ValueError):
                editor.scan(raw, ("other",))
        self.assertEqual(editor.found, before)
        self.assertEqual(editor.source, ("profile",))

    def test_cli_discovery_uses_same_adapters_without_journal_or_google(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            database = root / "never-created.sqlite"
            profile = dict(DEFAULT, repo=str(root), allow=["README.md"])
            args = adapter_args(profile)
            result = subprocess.run([sys.executable, "-m", "primus_gateway",
                "--list-tools-json", "--database", str(database), *args],
                capture_output=True, text=True, check=True, timeout=30)
            rows = parse_inventory(result.stdout)
            self.assertTrue(rows["git.head"])
            self.assertTrue(rows["git.read"])
            self.assertFalse(database.exists())
            # Discovery never receives a credential or transport.
            self.assertNotIn("--oauth-client", args)
            self.assertNotIn("--sheets", args)
            rejected = subprocess.run([sys.executable, "-m", "primus_gateway",
                "--list-tools-json", "--sheets", "example", "--oauth-client", "unused"],
                capture_output=True, text=True, timeout=30)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("local discovery does not accept a Google transport", rejected.stderr)


if __name__ == "__main__":
    unittest.main()
