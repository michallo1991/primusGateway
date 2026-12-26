"""Agent harness module tests (synthetic local workspaces only)."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from primus_gateway.agent_harness import (AgentHarness, AgentHarnessModule,
                                          JobManager, harness_permissions)
from primus_gateway.builtin_modules import BUILTIN_MODULE_NAMES, CONFIGURABLE_BUILTIN_MODULES
from primus_gateway.core import Gateway, Registry, ToolError, encode
from primus_gateway.modules import ModuleError, ModuleManager
from primus_gateway.policy import confirm_locally
from primus_gateway.rest import RestGateway

JOB_FIELDS = {"job_id", "workspace", "status", "exit_code", "created_at",
              "finished_at", "timeout", "output_bytes", "output_truncated"}
ALL_TOOLS = {
    "agent.info", "agent.list", "agent.read", "agent.search", "agent.write",
    "agent.edit", "agent.exec", "agent.job_status", "agent.jobs", "agent.job_cancel",
}


def make_workspace(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / "README.md").write_bytes(b"# Demo\nHello World\nsecond line\n")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_bytes(b"def greet():\n    return 'hello'\n")
    (root / "src" / "other.py").write_bytes(b"print('world')\n")
    (root / "docs").mkdir()
    (root / "docs" / "guide.md").write_bytes(b"world guide\n")
    (root / "binary.bin").write_bytes(b"\x00\x01binary")
    (root / "bad.txt").write_bytes(b"\xff\xfe\xfa")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_bytes(b"[core]\nrepositoryformatversion = 0\n")
    (root / ".ssh").mkdir()
    (root / ".ssh" / "id_rsa").write_bytes(b"PRIVATE")
    (root / ".env").write_bytes(b"SECRET=1\n")
    (root / "vendor").mkdir()
    (root / "vendor" / "lib.txt").write_bytes(b"world vendor\n")
    (root / "build").mkdir()
    (root / "build" / "out.txt").write_bytes(b"world build\n")


class HarnessCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.ws = self.base / "workspace"
        make_workspace(self.ws)
        self.config = {
            "workspaces": {
                "demo": {
                    "root": str(self.ws),
                    "description": "Demo workspace",
                    "read": ["README.md", "src/*", "docs/*", "binary.bin", "bad.txt",
                             "vendor/*", "build/*", ".env", ".git/*", ".ssh/*"],
                    "write": ["src/*", "docs/*", "new/*", "build/*", ".env", ".git/*", ".ssh/*"],
                    "exclude": ["build/*"],
                    "commands": [sys.executable],
                    "shell": [sys.executable, "-c"],
                    "timeout": 10,
                    "max_output": 4096,
                }
            }
        }

    def build(self, config=None, permissions=None, *, via_manager=True):
        config = self.config if config is None else config
        if permissions is None:
            permissions = harness_permissions(config)
        registry = Registry()
        if not via_manager:
            harness = AgentHarness(config)
            harness.register(registry)
            self.addCleanup(harness.close)
            return registry
        manager = ModuleManager(registry, permissions=permissions)
        manager.add(AgentHarnessModule(), config)
        manager.load()
        self.addCleanup(manager.close)
        return registry

    def call(self, registry, tool, **arguments):
        return registry.call("tools.call", {"tool": tool, "arguments": arguments})

    def error(self, registry, tool, **arguments):
        with self.assertRaises(ToolError) as caught:
            self.call(registry, tool, **arguments)
        return caught.exception.code

    def wait_finished(self, registry, job_id, timeout=8):
        deadline = time.monotonic() + timeout
        while True:
            result = self.call(registry, "agent.job_status", job_id=job_id)
            if result["status"] != "running":
                return result
            if time.monotonic() >= deadline:
                self.fail("job did not finish in time: " + repr(result))
            time.sleep(0.05)


class ModuleContractTest(HarnessCase):
    def test_registration_metadata_permissions_and_tool_flags(self):
        registry = self.build()
        self.assertIn("agent_harness", BUILTIN_MODULE_NAMES)
        self.assertIn("agent_harness", CONFIGURABLE_BUILTIN_MODULES)
        self.assertEqual(set(registry.tools), ALL_TOOLS)
        for name in ("agent.info", "agent.list", "agent.read", "agent.search",
                     "agent.jobs", "agent.job_status"):
            info = registry.tools[name][1]
            self.assertTrue(info["read_only"])
            self.assertFalse(info["writes_local"])
            self.assertTrue(registry.tools[name][2])
        for name in ("agent.write", "agent.edit", "agent.exec", "agent.job_cancel"):
            info = registry.tools[name][1]
            self.assertFalse(info["read_only"])
            self.assertTrue(info["writes_local"])
            self.assertTrue(registry.tools[name][2])
            self.assertNotIn(name, registry.replay_safe)
        info = self.call(registry, "agent.info")
        serialized = json.dumps(info)
        self.assertNotIn(str(self.ws), serialized)
        workspace = info["workspaces"][0]
        self.assertEqual(workspace["alias"], "demo")
        self.assertEqual(workspace["description"], "Demo workspace")
        self.assertTrue(workspace["read"])
        self.assertTrue(workspace["write"])
        self.assertTrue(workspace["exec"])
        self.assertTrue(workspace["shell"])
        self.assertEqual(workspace["commands"], [sys.executable])
        self.assertEqual((workspace["timeout"], workspace["max_output"]), (10, 4096))
        self.assertEqual(info["job_storage"], "memory_only")
        self.assertEqual(info["max_jobs"], 100)

    def test_harness_reports_and_module_lifecycle(self):
        registry = Registry()
        manager = ModuleManager(registry, permissions=harness_permissions(self.config))
        module = manager.add(AgentHarnessModule(), self.config)
        self.assertEqual(module.name, "agent_harness")
        report = manager.load()
        row = report[0]
        self.assertEqual(row["name"], "agent_harness")
        self.assertEqual(row["status"], "enabled")
        self.assertEqual(row["source"], "builtin")
        self.assertEqual(row["permissions"], ["workspace.read", "workspace.write", "process.exec"])
        self.assertEqual(set(row["operations"]), ALL_TOOLS)
        caps = registry.call("system.capabilities", {})
        self.assertEqual(caps["modules"][0]["name"], "agent_harness")
        tools = registry.call("tools.list", {})
        self.assertEqual(tools["total"], len(ALL_TOOLS))
        manager.close()
        manager.close()  # close is idempotent

    def test_dynamic_permissions_gate_the_whole_module(self):
        read_only = {"workspaces": {"demo": {"root": str(self.ws), "read": ["README.md"]}}}
        self.assertEqual(harness_permissions(read_only), ("workspace.read",))
        registry = Registry()
        manager = ModuleManager(registry, permissions=[])
        manager.add(AgentHarnessModule(), read_only)
        manager.load()
        row = manager.report()[0]
        self.assertEqual((row["status"], row["error"]), ("failed", "missing_permissions"))
        self.assertEqual(row["missing_permissions"], ["workspace.read"])
        self.assertEqual(registry.tools, {})
        manager.close()

        registry = Registry()
        manager = ModuleManager(registry, permissions=["workspace.read"])
        manager.add(AgentHarnessModule(), read_only)
        manager.load()
        row = manager.report()[0]
        self.assertEqual(row["status"], "enabled")
        self.assertEqual(row["permissions"], ["workspace.read"])
        self.assertEqual(set(registry.tools),
                         {"agent.info", "agent.list", "agent.read", "agent.search"})
        self.assertNotIn("agent.write", registry.tools)
        self.assertNotIn("agent.exec", registry.tools)
        manager.close()

        write_only = {"workspaces": {"demo": {"root": str(self.ws), "write": ["src/*"]}}}
        self.assertEqual(harness_permissions(write_only),
                         ("workspace.read", "workspace.write"))
        self.assertEqual(harness_permissions({"workspaces": {"demo": {
            "root": str(self.ws), "shell": [sys.executable, "-c"]}}}),
            ("workspace.read", "process.exec"))
        self.assertEqual(harness_permissions({"workspaces": "bad"}), ("workspace.read",))

        registry = Registry()
        manager = ModuleManager(registry, permissions=["workspace.read"])
        manager.add(AgentHarnessModule(), write_only)
        manager.load()
        row = manager.report()[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["missing_permissions"], ["workspace.write"])
        manager.close()

        # Only write/exec operations supported by the configuration are exposed.
        registry = Registry()
        manager = ModuleManager(registry, permissions=("workspace.read", "workspace.write"))
        manager.add(AgentHarnessModule(), write_only)
        manager.load()
        self.assertEqual(set(registry.tools), {
            "agent.info", "agent.list", "agent.read", "agent.search",
            "agent.write", "agent.edit",
        })
        manager.close()

    def test_configuration_fail_closed_and_aliases(self):
        invalid = [
            {},
            {"workspaces": {}},
            {"workspaces": {"Bad": {"root": str(self.ws)}}},
            {"workspaces": {"1bad": {"root": str(self.ws)}}},
            {"workspaces": {"ok\n": {"root": str(self.ws)}}},
            {"workspaces": {"demo": {"root": "relative/path"}}},
            {"workspaces": {"demo": {"root": str(self.ws / "missing")}}},
            {"workspaces": {"demo": {"root": str(self.ws / "README.md")}}},
            {"workspaces": {"demo": {"root": str(self.ws), "extra": 1}}},
            {"workspaces": {"demo": {"root": str(self.ws), "read": []}}},
            {"workspaces": {"demo": {"root": str(self.ws), "read": ["../x"]}}},
            {"workspaces": {"demo": {"root": str(self.ws), "write": ["/absolute"]}}},
            {"workspaces": {"demo": {"root": str(self.ws), "shell": []}}},
            {"workspaces": {"demo": {"root": str(self.ws), "commands": [""]}}},
            {"workspaces": {"demo": {"root": str(self.ws), "timeout": 0}}},
            {"workspaces": {"demo": {"root": str(self.ws), "timeout": 601}}},
            {"workspaces": {"demo": {"root": str(self.ws), "timeout": True}}},
            {"workspaces": {"demo": {"root": str(self.ws), "max_output": 100}}},
            {"workspaces": {"demo": {"root": str(self.ws)}}, "max_jobs": 0},
            {"workspaces": {"demo": {"root": str(self.ws)}}, "unexpected": True},
            {"workspaces": {alias: {"root": str(self.ws)} for alias in
                            ["a" + str(index) for index in range(33)]}},
        ]
        for config in invalid:
            with self.subTest(config=config):
                registry = Registry()
                manager = ModuleManager(registry, permissions=(
                    "workspace.read", "workspace.write", "process.exec"))
                manager.add(AgentHarnessModule(), config)
                manager.load()
                row = manager.report()[0]
                self.assertEqual(row["status"], "failed")
                self.assertEqual(row["error"], "invalid_config")
                self.assertEqual(registry.tools, {})
                self.assertNotIn("root", json.dumps(row))
                manager.close()

        # A workspace root may not be the user home or an ancestor of it.
        home = self.base / "home"
        home.mkdir()
        with self.assertRaises(ValueError):
            AgentHarness({"workspaces": {"home": {"root": str(home)},
                                         "parent": {"root": str(self.base)}}}, home=home)
        with self.assertRaises(ValueError):
            AgentHarness({"workspaces": {"home": {"root": str(home)}}}, home=home)

        # Aliases with digits, underscores and hyphens are valid.
        config = {"workspaces": {"project_1": {"root": str(self.ws)},
                                 "app-2": {"root": str(self.ws), "read": ["README.md"]}}}
        registry = self.build(config, via_manager=False)
        self.assertEqual({workspace["alias"] for workspace in
                          self.call(registry, "agent.info")["workspaces"]},
                         {"project_1", "app-2"})
        with self.assertRaises(ModuleError):
            AgentHarnessModule().register(Registry())

    def test_unconfigured_module_is_disabled_in_report(self):
        # A disabled module is not configured; an enabled empty one fails config.
        registry = Registry()
        manager = ModuleManager(registry)
        manager.add(AgentHarnessModule(), {}, enabled=False)
        manager.load()
        self.assertEqual(manager.report()[0]["status"], "disabled")
        self.assertEqual(registry.tools, {})
        manager.close()
        registry = Registry()
        manager = ModuleManager(registry)
        manager.add(AgentHarnessModule(), {}, enabled=True)
        manager.load()
        self.assertEqual(manager.report()[0]["error"], "invalid_config")
        manager.close()

    def test_cli_list_modules_and_discovery(self):
        config_path = self.base / "agent-harness.json"
        config_path.write_text(json.dumps(self.config), encoding="utf-8")
        fetch = subprocess.run(
            [sys.executable, "-m", "primus_gateway", "--list-modules-json",
             "--module-config", "agent_harness=@" + str(config_path)],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(fetch.returncode, 0, fetch.stderr)
        rows = {row["name"]: row for row in json.loads(fetch.stdout)}
        row = rows["agent_harness"]
        self.assertEqual(row["status"], "enabled")
        self.assertEqual(row["permissions"],
                         ["workspace.read", "workspace.write", "process.exec"])
        self.assertEqual(set(row["operations"]), ALL_TOOLS)
        self.assertEqual(fetch.stderr, "")

        bad_path = self.base / "bad-harness.json"
        bad_path.write_text('{"workspaces": {}}', encoding="utf-8")
        bad = subprocess.run(
            [sys.executable, "-m", "primus_gateway", "--list-modules-json",
             "--module-config", "agent_harness=@" + str(bad_path)],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(bad.returncode, 0, bad.stderr)
        row = {row["name"]: row for row in json.loads(bad.stdout)}["agent_harness"]
        self.assertEqual((row["status"], row["error"]), ("failed", "invalid_config"))
        self.assertIn("agent_harness unavailable: invalid_config", bad.stderr)

        tools = subprocess.run(
            [sys.executable, "-m", "primus_gateway", "--list-tools-json",
             "--module-config", "agent_harness=@" + str(config_path)],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(tools.returncode, 0, tools.stderr)
        inventory = {row["name"]: row for row in json.loads(tools.stdout)}
        self.assertEqual(set(inventory["agent.write"]), {"name", "eligible", "permission"})
        self.assertTrue(inventory["agent.write"]["eligible"])


class FileToolTest(HarnessCase):
    def test_list_filtering_pagination_and_recursive_walk(self):
        registry = self.build()
        entries = self.call(registry, "agent.list", workspace="demo")
        paths = {entry["path"]: entry for entry in entries["entries"]}
        self.assertEqual(set(paths), {"README.md", "binary.bin", "bad.txt", "docs", "src",
                                      "vendor"})
        self.assertNotIn(".env", paths)
        self.assertNotIn(".git", paths)
        self.assertNotIn(".ssh", paths)
        self.assertNotIn("build", paths)
        self.assertEqual(paths["README.md"]["type"], "file")
        self.assertEqual(paths["README.md"]["size"], 31)
        self.assertEqual(paths["src"]["type"], "dir")
        self.assertIsNone(entries["next"])
        self.assertFalse(entries["truncated"])

        first = self.call(registry, "agent.list", workspace="demo", recursive=True, limit=2)
        self.assertEqual(len(first["entries"]), 2)
        self.assertEqual(first["next"], 2)
        collected = list(first["entries"])
        offset = first["next"]
        while offset is not None:
            page = self.call(registry, "agent.list", workspace="demo", recursive=True,
                             offset=offset, limit=2)
            collected.extend(page["entries"])
            offset = page["next"]
        files = {entry["path"] for entry in collected if entry["type"] == "file"}
        self.assertEqual(files, {"README.md", "binary.bin", "bad.txt",
                                 "docs/guide.md", "src/app.py", "src/other.py",
                                 "vendor/lib.txt"})
        self.assertNotIn("build/out.txt", files)
        self.assertNotIn(".env", {entry["path"] for entry in collected})
        self.assertEqual([entry["path"].casefold() for entry in collected],
                         sorted(entry["path"].casefold() for entry in collected))

        source = self.call(registry, "agent.list", workspace="demo", path="src")
        self.assertEqual({entry["path"] for entry in source["entries"]},
                         {"src/app.py", "src/other.py"})
        self.assertEqual(self.error(registry, "agent.list", workspace="demo", path=".git"),
                         "path_denied")
        self.assertEqual(self.error(registry, "agent.list", workspace="demo", path="build"),
                         "path_denied")
        self.assertEqual(self.error(registry, "agent.list", workspace="demo", path="nope"),
                         "path_not_found")
        self.assertEqual(self.error(registry, "agent.list", workspace="demo", path="README.md"),
                         "not_a_directory")
        self.assertEqual(self.error(registry, "agent.list", workspace="missing"),
                         "workspace_not_found")

    def test_read_allowlist_and_secret_exclusion_are_enforced(self):
        restricted = {"workspaces": {"docs": {"root": str(self.ws),
                                              "read": ["docs/*", ".env", ".git/*"]}}}
        registry = self.build(restricted, via_manager=False)
        root = self.call(registry, "agent.list", workspace="docs")
        self.assertEqual({entry["path"] for entry in root["entries"]}, {"docs"})
        listing = self.call(registry, "agent.list", workspace="docs", path="docs")
        self.assertEqual({entry["path"] for entry in listing["entries"]}, {"docs/guide.md"})
        self.assertEqual(self.error(registry, "agent.read", workspace="docs",
                                    path="README.md"), "path_denied")
        self.assertEqual(self.error(registry, "agent.read", workspace="docs",
                                    path=".env"), "path_denied")
        self.assertEqual(self.error(registry, "agent.read", workspace="docs",
                                    path=".git/config"), "path_denied")
        self.assertEqual(self.error(registry, "agent.list", workspace="docs", path="src"),
                         "path_denied")
        search = self.call(registry, "agent.search", workspace="docs", query="world")
        self.assertEqual([match["path"] for match in search["matches"]], ["docs/guide.md"])
        # Write tools are not registered when no workspace is writable.
        self.assertNotIn("agent.write", registry.tools)

    def test_read_paging_errors_and_path_validation(self):
        registry = self.build()
        head = self.call(registry, "agent.read", workspace="demo", path="README.md",
                         limit=8)
        self.assertEqual(head["offset"], 0)
        self.assertEqual(head["next"], 8)
        self.assertTrue(head["truncated"])
        self.assertEqual(head["size"], 31)
        rest = self.call(registry, "agent.read", workspace="demo", path="README.md", offset=8)
        self.assertEqual(head["text"] + rest["text"],
                         "# Demo\nHello World\nsecond line\n")
        self.assertIsNone(rest["next"])
        self.assertFalse(rest["truncated"])
        past = self.call(registry, "agent.read", workspace="demo", path="README.md",
                         offset=1000)
        self.assertEqual((past["text"], past["next"]), ("", None))

        self.assertEqual(self.call(registry, "agent.read", workspace="demo",
                                   path="src/app.py")["text"],
                         "def greet():\n    return 'hello'\n")
        self.assertEqual(self.call(registry, "agent.read", workspace="demo",
                                   path="src\\app.py")["text"],
                         "def greet():\n    return 'hello'\n")
        for path, code in (
            ("binary.bin", "not_text"), ("bad.txt", "not_text"),
            ("src", "not_a_file"), ("missing.txt", "path_not_found"),
            (".env", "path_denied"), (".git/config", "path_denied"),
            (".ssh/id_rsa", "path_denied"),
            ("../outside", "invalid_arguments"), ("/etc/passwd", "path_denied"),
            ("C:/Windows/win.ini", "invalid_arguments"), ("", "invalid_arguments"),
            ("src//app.py", "invalid_arguments"), ("src/./app.py", "invalid_arguments"),
            ("src/app.py\x00", "invalid_arguments"),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.error(registry, "agent.read", workspace="demo",
                                            path=path), code)

        (self.ws / "src" / "huge.txt").write_bytes(b"a" * 2_000_001)
        self.assertEqual(self.error(registry, "agent.read", workspace="demo",
                                    path="src/huge.txt"), "file_too_large")

    def test_write_create_overwrite_hash_and_policy(self):
        registry = self.build()
        created = self.call(registry, "agent.write", workspace="demo",
                            path="new/sub/file.txt", content="pi\u00f3ro\n")
        self.assertTrue(created["created"])
        self.assertEqual(created["bytes"], len("pi\u00f3ro\n".encode("utf-8")))
        self.assertEqual(created["sha256"],
                         hashlib.sha256("pi\u00f3ro\n".encode("utf-8")).hexdigest())
        self.assertEqual((self.ws / "new" / "sub" / "file.txt").read_bytes(),
                         "pi\u00f3ro\n".encode("utf-8"))
        self.assertEqual(self.error(registry, "agent.write", workspace="demo",
                                    path="new/sub/file.txt", content="x"), "file_exists")
        overwritten = self.call(registry, "agent.write", workspace="demo",
                                path="new/sub/file.txt", content="x", overwrite=True)
        self.assertFalse(overwritten["created"])
        self.assertEqual((self.ws / "new" / "sub" / "file.txt").read_text(encoding="utf-8"), "x")

        read = self.call(registry, "agent.read", workspace="demo", path="src/app.py")
        expected = read["sha256"]
        self.assertEqual(expected, hashlib.sha256(
            (self.ws / "src" / "app.py").read_bytes()).hexdigest())
        self.assertEqual(self.error(registry, "agent.write", workspace="demo",
                                    path="src/app.py", content="new",
                                    expected_sha256="0" * 64), "file_changed")
        self.assertEqual((self.ws / "src" / "app.py").read_bytes(),
                         b"def greet():\n    return 'hello'\n")
        replaced = self.call(registry, "agent.write", workspace="demo", path="src/app.py",
                             content="new content\n", expected_sha256=expected)
        self.assertFalse(replaced["created"])
        self.assertEqual((self.ws / "src" / "app.py").read_bytes(), b"new content\n")
        self.assertEqual(self.error(registry, "agent.write", workspace="demo",
                                    path="src/missing.py", content="x",
                                    expected_sha256=expected), "file_not_found")

        for path, code in (
            ("README.md", "path_denied"), ("build/out.txt", "path_denied"),
            (".env", "path_denied"), (".git/config", "path_denied"),
            (".ssh/id_rsa", "path_denied"), ("../outside.txt", "invalid_arguments"),
            ("/tmp/outside.txt", "path_denied"),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.error(registry, "agent.write", workspace="demo",
                                            path=path, content="x"), code)
        self.assertEqual(self.error(registry, "agent.write", workspace="demo",
                                    path="src", content="x"), "path_denied")
        self.assertEqual(self.error(registry, "agent.write", workspace="demo",
                                    path="src/empty.txt", content="x" * 200_001),
                         "invalid_arguments")  # schema maxLength

    def test_edit_exact_unique_hash_and_errors(self):
        registry = self.build()
        original_sha = hashlib.sha256(
            (self.ws / "src" / "app.py").read_bytes()).hexdigest()
        self.assertEqual(self.error(registry, "agent.edit", workspace="demo",
                                    path="src/app.py", old_text="hello", new_text="world",
                                    expected_sha256="f" * 64), "file_changed")
        edited = self.call(registry, "agent.edit", workspace="demo", path="src/app.py",
                           old_text="hello", new_text="world",
                           expected_sha256=original_sha)
        self.assertEqual(edited["replacements"], 1)
        self.assertTrue(edited["changed"])
        self.assertEqual((self.ws / "src" / "app.py").read_bytes(),
                         b"def greet():\n    return 'world'\n")
        self.assertEqual(edited["sha256"],
                         hashlib.sha256((self.ws / "src" / "app.py").read_bytes()).hexdigest())

        self.assertEqual(self.error(registry, "agent.edit", workspace="demo",
                                    path="src/app.py", old_text="absent", new_text="x"),
                         "edit_no_match")
        self.assertEqual(self.error(registry, "agent.edit", workspace="demo",
                                    path="src/app.py", old_text="e", new_text="E"),
                         "edit_not_unique")
        multiple = self.call(registry, "agent.edit", workspace="demo", path="src/app.py",
                             old_text="e", new_text="E", replace_all=True)
        self.assertEqual(multiple["replacements"], 4)
        self.assertEqual((self.ws / "src" / "app.py").read_bytes(),
                         b"dEf grEEt():\n    rEturn 'world'\n")
        noop = self.call(registry, "agent.edit", workspace="demo", path="src/app.py",
                         old_text="world", new_text="world")
        self.assertFalse(noop["changed"])

        for path, code in (
            ("README.md", "path_denied"), ("new/missing.txt", "path_not_found"),
            ("src", "path_denied"), ("binary.bin", "path_denied"),
            ("new/dir", "path_not_found"), (".env", "path_denied"),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.error(registry, "agent.edit", workspace="demo",
                                            path=path, old_text="a", new_text="b"), code)
        # A readable binary file in a writable path still reports not_text.
        (self.ws / "src" / "raw.bin").write_bytes(b"\x00\xff")
        self.assertEqual(self.error(registry, "agent.edit", workspace="demo",
                                    path="src/raw.bin", old_text="a", new_text="b"),
                         "not_text")
        self.assertEqual(self.error(registry, "agent.edit", workspace="demo",
                                    path="src/app.py", old_text="", new_text="x"),
                         "invalid_arguments")

    def test_search_scope_paging_skips_and_errors(self):
        registry = self.build()
        found = self.call(registry, "agent.search", workspace="demo", query="world")
        self.assertEqual({match["path"] for match in found["matches"]},
                         {"README.md", "docs/guide.md", "src/other.py", "vendor/lib.txt"})
        by_path = {match["path"]: match for match in found["matches"]}
        self.assertEqual(by_path["README.md"]["line"], 2)
        self.assertEqual(by_path["README.md"]["text"], "Hello World")
        self.assertGreaterEqual(found["skipped_files"], 2)
        self.assertEqual(found["scanned_files"], 7)
        self.assertFalse(found["truncated"])

        sensitive = self.call(registry, "agent.search", workspace="demo", query="world",
                              case_sensitive=True)
        self.assertEqual({match["path"] for match in sensitive["matches"]},
                         {"docs/guide.md", "src/other.py", "vendor/lib.txt"})
        scoped = self.call(registry, "agent.search", workspace="demo", query="world",
                           path="src")
        self.assertEqual([match["path"] for match in scoped["matches"]], ["src/other.py"])
        single = self.call(registry, "agent.search", workspace="demo", query="greet",
                           path="src/app.py")
        self.assertEqual([(match["path"], match["line"]) for match in single["matches"]],
                         [("src/app.py", 1)])

        first = self.call(registry, "agent.search", workspace="demo", query="world", limit=1)
        self.assertEqual(len(first["matches"]), 1)
        self.assertEqual(first["next"], 1)
        second = self.call(registry, "agent.search", workspace="demo", query="world",
                           offset=first["next"], limit=1)
        self.assertEqual(second["next"], 2)
        self.assertNotEqual(first["matches"][0]["path"], second["matches"][0]["path"])

        for arguments, code in (
            ({"query": "   "}, "invalid_arguments"),
            ({"query": "x" * 201}, "invalid_arguments"),
            ({"query": "world", "path": "nope"}, "path_not_found"),
            ({"query": "world", "path": ".env"}, "path_denied"),
            ({"query": "world", "path": "../x"}, "invalid_arguments"),
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.error(registry, "agent.search", workspace="demo",
                                            **arguments), code)

    def test_symlink_escape_and_internal_symlinks_are_rejected(self):
        outside = self.base / "outside.txt"
        outside.write_bytes(b"outside secret\n")
        link = self.ws / "src" / "link.txt"
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available for this account")
        registry = self.build()
        self.assertEqual(self.error(registry, "agent.read", workspace="demo",
                                    path="src/link.txt"), "path_denied")
        self.assertEqual(self.error(registry, "agent.write", workspace="demo",
                                    path="src/link.txt", content="x", overwrite=True),
                         "path_denied")
        listing = self.call(registry, "agent.list", workspace="demo", path="src")
        self.assertNotIn("src/link.txt", {entry["path"] for entry in listing["entries"]})
        recursive = self.call(registry, "agent.list", workspace="demo", recursive=True)
        self.assertNotIn("src/link.txt", {entry["path"] for entry in recursive["entries"]})
        search = self.call(registry, "agent.search", workspace="demo", query="outside")
        self.assertEqual(search["matches"], [])
        # A symlink to another file inside the workspace is also not followed.
        internal = self.ws / "src" / "alias.txt"
        try:
            os.symlink(self.ws / "README.md", internal)
        except (OSError, NotImplementedError):
            return
        self.assertEqual(self.error(registry, "agent.read", workspace="demo",
                                    path="src/alias.txt"), "path_denied")


class CommandJobTest(HarnessCase):
    def exec_config(self, **workspace_overrides):
        workspace = {
            "root": str(self.ws),
            "read": ["*"],
            "commands": [sys.executable],
            "timeout": 5,
        }
        workspace.update(workspace_overrides)
        return {"workspaces": {"demo": workspace}}

    def test_argv_shell_exit_code_cwd_and_validation(self):
        config = self.exec_config(shell=[sys.executable, "-c"])
        registry = self.build(config)
        self.assertEqual(harness_permissions(config),
                         ("workspace.read", "process.exec"))
        result = self.call(registry, "agent.exec", workspace="demo",
                           argv=[sys.executable, "-c", "print('hello exec')"], wait=5)
        self.assertEqual(set(result), {"job_id", "workspace", "status", "exit_code",
                                       "output", "offset", "next", "output_bytes",
                                       "output_truncated", "timeout"})
        self.assertRegex(result["job_id"], r"^j[0-9a-f]{32}\Z")
        self.assertEqual((result["status"], result["exit_code"]), ("exited", 0))
        self.assertIn("hello exec", result["output"])
        self.assertIsNone(result["next"])

        failed = self.call(registry, "agent.exec", workspace="demo",
                           argv=[sys.executable, "-c",
                                 "import sys; print('bad', file=sys.stderr); sys.exit(3)"],
                           wait=5)
        self.assertEqual((failed["status"], failed["exit_code"]), ("exited", 3))
        self.assertIn("bad", failed["output"])

        shell = self.call(registry, "agent.exec", workspace="demo",
                          command="print('via shell')", wait=5)
        self.assertEqual((shell["status"], shell["exit_code"]), ("exited", 0))
        self.assertIn("via shell", shell["output"])
        self.assertEqual(self.call(registry, "agent.info")["workspaces"][0]["shell"], True)

        subdir = self.ws / "sub"
        subdir.mkdir()
        cwd = self.call(registry, "agent.exec", workspace="demo", cwd="sub", wait=5,
                        argv=[sys.executable, "-c",
                              "import os; print(os.path.basename(os.getcwd()))"])
        self.assertEqual((cwd["status"], cwd["output"].strip()), ("exited", "sub"))

        no_shell_config = self.exec_config()
        no_shell = self.build(no_shell_config, via_manager=False)
        self.assertEqual(self.error(no_shell, "agent.exec", workspace="demo",
                                    command="print(1)"), "shell_not_allowed")
        self.assertEqual(self.call(no_shell, "agent.exec", workspace="demo",
                                   argv=[sys.executable, "-c", "print(2)"],
                                   wait=5)["status"], "exited")

        self.assertEqual(self.error(registry, "agent.exec", workspace="demo",
                                    argv=["definitely-not-allowed", "x"]),
                         "command_not_allowed")
        self.assertEqual(self.error(registry, "agent.exec", workspace="demo",
                                    argv=["./python", "-V"]), "command_not_allowed")
        missing_tool = self.exec_config(commands=["definitely-missing-agent-tool-xyz"])
        missing_registry = self.build(missing_tool, via_manager=False)
        self.assertEqual(self.error(missing_registry, "agent.exec", workspace="demo",
                                    argv=["definitely-missing-agent-tool-xyz"]),
                         "command_not_found")

        for arguments, code in (
            ({"cwd": "../outside"}, "invalid_arguments"),
            ({"cwd": "README.md"}, "not_a_directory"),
            ({"cwd": "missing"}, "path_not_found"),
            ({"cwd": ".git"}, "path_denied"),
            ({"timeout": 6}, "invalid_arguments"),
            ({"timeout": 0}, "invalid_arguments"),
            ({"wait": 21}, "invalid_arguments"),
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.error(registry, "agent.exec", workspace="demo",
                                            argv=[sys.executable, "-c", "pass"],
                                            **arguments), code)
        # Schema oneOf rejects both or neither command form before the handler.
        self.assertEqual(self.error(registry, "agent.exec", workspace="demo"),
                         "invalid_arguments")
        self.assertEqual(self.error(registry, "agent.exec", workspace="demo",
                                    argv=[sys.executable, "-c", "pass"],
                                    command="pass"), "invalid_arguments")

    def test_environment_filtering_and_output_bounds(self):
        config = self.exec_config(max_output=1024)
        registry = self.build(config)
        script = ("import os; "
                  "print('V=' + os.environ.get('VISIBLE_VALUE', 'missing')); "
                  "print('S=' + os.environ.get('TEST_SECRET', 'missing')); "
                  "print('K=' + os.environ.get('MY_API_KEY', 'missing')); "
                  "print('G=' + os.environ.get('PRIMUS_GATEWAY_HOME', 'missing')); "
                  "print('A=' + os.environ.get('GIT_AUTHOR_NAME', 'missing'))")
        injected = {
            "VISIBLE_VALUE": "ok", "TEST_SECRET": "top-secret",
            "MY_API_KEY": "key-secret", "PRIMUS_GATEWAY_HOME": "C:/private-home",
            "GIT_AUTHOR_NAME": "Agent Author",
        }
        with mock.patch.dict(os.environ, injected):
            result = self.call(registry, "agent.exec", workspace="demo",
                               argv=[sys.executable, "-c", script], wait=5)
        self.assertEqual(result["status"], "exited")
        output = result["output"]
        self.assertIn("V=ok", output)
        self.assertIn("A=Agent Author", output)
        for secret in ("top-secret", "key-secret", "C:/private-home"):
            self.assertNotIn(secret, output)

        big = self.call(registry, "agent.exec", workspace="demo",
                        argv=[sys.executable, "-c", "print('A' * 5000)"], wait=5)
        self.assertEqual(big["status"], "exited")
        self.assertTrue(big["output_truncated"])
        self.assertGreaterEqual(big["output_bytes"], 5000)
        self.assertLessEqual(len(big["output"]), 1024)
        follow = self.call(registry, "agent.job_status", job_id=big["job_id"],
                           offset=0, limit=8000)
        self.assertLessEqual(len(follow["output"]), 1024)
        self.assertTrue(follow["output_truncated"])

    def test_async_polling_output_paging_cancel_and_timeout(self):
        registry = self.build(self.exec_config())
        script = ("import sys, time; "
                  "print('first-10', flush=True); time.sleep(0.8); "
                  "print('second-10', flush=True)")
        started = self.call(registry, "agent.exec", workspace="demo",
                            argv=[sys.executable, "-c", script], wait=0)
        job_id = started["job_id"]
        self.assertEqual(started["status"], "running")
        self.assertIsInstance(started["next"], int)
        running_page = self.call(registry, "agent.job_status", job_id=job_id,
                                 offset=0, limit=4)
        self.assertEqual(running_page["status"], "running")
        self.assertIsInstance(running_page["next"], int)
        finished = self.wait_finished(registry, job_id)
        self.assertEqual((finished["status"], finished["exit_code"]), ("exited", 0))
        self.assertIn("first-10", finished["output"])
        self.assertIn("second-10", finished["output"])
        self.assertIsNone(finished["next"])
        text = finished["output"]
        offset = 0
        pieces = []
        while offset is not None:
            page = self.call(registry, "agent.job_status", job_id=job_id,
                             offset=offset, limit=5)
            pieces.append(page["output"])
            offset = page["next"]
        self.assertEqual("".join(pieces), text)
        listed = self.call(registry, "agent.jobs", workspace="demo")
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["jobs"][0]["job_id"], job_id)
        self.assertEqual(set(listed["jobs"][0]), JOB_FIELDS)

        cancelling = self.call(registry, "agent.exec", workspace="demo",
                               argv=[sys.executable, "-c",
                                     "import time; print('sleeping', flush=True); time.sleep(30)"],
                               wait=0)
        before = time.monotonic()
        cancelled = self.call(registry, "agent.job_cancel", job_id=cancelling["job_id"])
        elapsed = time.monotonic() - before
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertLess(elapsed, 5)
        final = self.call(registry, "agent.job_status", job_id=cancelling["job_id"])
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(self.call(registry, "agent.job_cancel",
                                   job_id=cancelling["job_id"])["status"], "cancelled")
        self.assertEqual(self.error(registry, "agent.job_status", job_id="j" + "0" * 32),
                         "job_not_found")
        self.assertEqual(self.error(registry, "agent.job_cancel", job_id="j" + "0" * 32),
                         "job_not_found")
        self.assertEqual(self.error(registry, "agent.job_status", job_id="bad"),
                         "invalid_arguments")
        self.assertEqual(self.error(registry, "agent.jobs", workspace="missing"),
                         "workspace_not_found")

        timeout_start = time.monotonic()
        slow = self.call(registry, "agent.exec", workspace="demo",
                         argv=[sys.executable, "-c", "import time; time.sleep(30)"],
                         timeout=1, wait=0)
        timed = self.wait_finished(registry, slow["job_id"])
        self.assertEqual(timed["status"], "timeout")
        self.assertIsNotNone(timed["exit_code"])
        self.assertLess(time.monotonic() - timeout_start, 5)

    def test_job_history_limit_and_close_terminates_children(self):
        registry = self.build({"max_jobs": 1, "workspaces": {"demo": {
            "root": str(self.ws), "commands": [sys.executable], "timeout": 5}}})
        sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
        first = self.call(registry, "agent.exec", workspace="demo", argv=sleeper, wait=0)
        self.assertEqual(self.error(registry, "agent.exec", workspace="demo",
                                    argv=sleeper, wait=0), "job_limit_reached")
        self.call(registry, "agent.job_cancel", job_id=first["job_id"])
        self.wait_finished(registry, first["job_id"])
        quick = self.call(registry, "agent.exec", workspace="demo",
                          argv=[sys.executable, "-c", "print('ok')"], wait=5)
        self.assertEqual(quick["status"], "exited")
        self.assertEqual(self.error(registry, "agent.job_status",
                                    job_id=first["job_id"]), "job_not_found")
        self.assertEqual(self.call(registry, "agent.jobs")["jobs"][0]["job_id"],
                         quick["job_id"])

        registry = Registry()
        manager = ModuleManager(registry, permissions=("workspace.read", "process.exec"))
        config = {"workspaces": {"demo": {
            "root": str(self.ws), "commands": [sys.executable], "timeout": 60}}}
        manager.add(AgentHarnessModule(), config)
        manager.load()
        started_at = time.monotonic()
        job = self.call(registry, "agent.exec", workspace="demo", argv=sleeper, wait=0)
        manager.close()
        self.assertLess(time.monotonic() - started_at, 5)
        self.assertEqual(self.error(registry, "agent.job_status", job_id=job["job_id"]),
                         "job_not_found")
        with self.assertRaises(Exception):
            Registry().call("tools.call", {"tool": "agent.exec", "arguments": {}})

    def test_job_manager_direct_limits(self):
        manager = JobManager(max_jobs=2)
        self.addCleanup(manager.close)
        with self.assertRaises(ToolError) as caught:
            manager.status("not-a-job")
        self.assertEqual(caught.exception.code, "invalid_arguments")
        with self.assertRaises(ToolError) as caught:
            manager.status("j" + "0" * 32)
        self.assertEqual(caught.exception.code, "job_not_found")
        with self.assertRaises(ToolError) as caught:
            manager.cancel("bad")
        self.assertEqual(caught.exception.code, "invalid_arguments")
        with self.assertRaises(ToolError) as caught:
            manager.wait("j" + "0" * 32, 0)
        self.assertEqual(caught.exception.code, "job_not_found")
        with self.assertRaises(ValueError):
            JobManager(max_jobs=0)
        with self.assertRaises(ValueError):
            JobManager(max_jobs=10_000)
        self.assertEqual(manager.list()["total"], 0)


class GatewayIntegrationTest(HarnessCase):
    def test_gateway_journal_replay_and_rest_scopes(self):
        registry = self.build()
        gateway = Gateway(registry, ":memory:", "agent")
        self.addCleanup(gateway.close)
        raw = encode({"op": "tools.call", "args": {"tool": "agent.read",
                                                   "arguments": {"workspace": "demo",
                                                                 "path": "README.md"}}})
        first = gateway.handle("read-1", raw)
        self.assertIn("text", first["result"])
        second = gateway.handle("read-1", raw)
        self.assertEqual(first, second)
        other = encode({"op": "tools.call", "args": {
            "tool": "agent.read",
            "arguments": {"workspace": "demo", "path": "src/app.py"},
        }})
        conflict = gateway.handle("read-1", other)
        self.assertEqual(conflict, {"error": "request_id_conflict"})
        self.assertNotIn("agent.write", gateway.registry.replay_safe)

        rest = RestGateway(gateway, {"token": {"scopes": frozenset({"write"}),
                                               "campaign_id": None}})
        for name, scope in (("agent.info", "read"), ("agent.list", "read"),
                            ("agent.read", "read"), ("agent.search", "read"),
                            ("agent.jobs", "read"), ("agent.job_status", "read"),
                            ("agent.write", "write"), ("agent.edit", "write"),
                            ("agent.exec", "write"), ("agent.job_cancel", "write")):
            with self.subTest(name=name):
                self.assertEqual(rest._scope_for(name), scope)

    def test_tool_policy_can_deny_or_require_approval_for_agent_tools(self):
        config = self.config
        registry = Registry(policy={"agent.read": "allow", "agent.write": "ask",
                                    "agent.exec": "deny"})
        manager = ModuleManager(registry, permissions=harness_permissions(config))
        manager.add(AgentHarnessModule(), config)
        manager.load()
        self.addCleanup(manager.close)
        listed = registry.call("tools.list", {})
        self.assertEqual(listed["tools"], ["agent.read", "agent.write"])
        with self.assertRaises(ToolError) as caught:
            registry.call("tools.call", {"tool": "agent.write", "arguments": {
                "workspace": "demo", "path": "new/x.txt", "content": "x"}})
        self.assertEqual(caught.exception.code, "approval_required")
        with self.assertRaises(ToolError) as caught:
            registry.call("tools.call", {"tool": "agent.exec", "arguments": {
                "workspace": "demo", "argv": [sys.executable, "-c", "pass"]}})
        self.assertEqual(caught.exception.code, "tool_unavailable")
        self.assertEqual(registry.call("tools.call", {"tool": "agent.read", "arguments": {
            "workspace": "demo", "path": "README.md"}})["path"], "README.md")

        reviews = []
        def approve(tool, arguments):
            reviews.append((tool, dict(arguments)))
            return True
        registry = Registry(policy={"agent.write": "ask"}, approve=approve)
        manager = ModuleManager(registry, permissions=harness_permissions(config))
        manager.add(AgentHarnessModule(), config)
        manager.load()
        self.addCleanup(manager.close)
        result = registry.call("tools.call", {"tool": "agent.write", "arguments": {
            "workspace": "demo", "path": "new/approved.txt", "content": "ok"}})
        self.assertTrue(result["created"])
        self.assertEqual(len(reviews), 1)
        self.assertEqual((self.ws / "new" / "approved.txt").read_text(encoding="utf-8"), "ok")

    def test_agent_module_imports_no_gui_or_transport(self):
        source = (Path(__file__).resolve().parents[1] / "primus_gateway" / "agent_harness")
        for path in source.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            for forbidden in ("import tkinter", "google_docs", "google_sheets", "requests"):
                self.assertNotIn(forbidden, text)
        self.assertTrue(callable(confirm_locally))


if __name__ == "__main__":
    unittest.main()
