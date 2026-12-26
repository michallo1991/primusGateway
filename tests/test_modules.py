import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from primus_gateway import PROTOCOL
from primus_gateway.builtin_modules import (GitModule, LegacyPluginModule, MCPModule,
                                            SillyTavernModule, mcp_permissions)
from primus_gateway.core import Gateway, Registry, ToolError, encode
from primus_gateway.modules import (Module, ModuleError, ModuleManager,
                                    OperationConflict, discover_modules,
                                    normalize_permissions, parse_module_configs)
from primus_gateway.st_headless import SillyTavernHeadless


class EchoModule(Module):
    name = "echo"
    version = "1"
    description = "Echo example."
    requires = ()
    permissions = ("demo.read",)
    config_schema = {
        "type": "object",
        "properties": {"prefix": {"type": "string", "maxLength": 20}},
        "additionalProperties": False,
    }

    def __init__(self):
        super().__init__()
        self.events = []
        self.prefix = ""

    def configure(self, config):
        super().configure(config)
        self.prefix = config.get("prefix", "")

    def register(self, registry):
        self.events.append("register")
        registry.add(
            "echo.say", lambda args: {"text": self.prefix + args["text"]},
            "Echo text.", {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"], "additionalProperties": False,
            }, enabled=True, read_only=True)

    def close(self):
        self.events.append("close")


class SimpleModule(Module):
    def __init__(self, name, operation="", *, permissions=(), requires=(),
                 handler=None, read_only=True, replay_safe=False):
        super().__init__()
        self.name = name
        self.description = "Test module " + name
        self.permissions = permissions
        self.requires = requires
        self.operation = operation or (name + ".ok")
        self.handler = handler or (lambda args: {"module": name})
        self.read_only = read_only
        self.replay_safe = replay_safe
        self.closed = 0

    def register(self, registry):
        registry.add(
            self.operation, self.handler, "Operation " + self.operation, {},
            enabled=True, read_only=self.read_only,
            writes_local=not self.read_only, replay_safe=self.replay_safe)

    def close(self):
        self.closed += 1


class ConfigModule(Module):
    name = "config"
    description = "Configuration validation fixture"
    config_schema = {
        "type": "object",
        "properties": {"count": {"type": "integer", "minimum": 1}},
        "required": ["count"],
        "additionalProperties": False,
    }

    def __init__(self):
        super().__init__()
        self.configured = False

    def configure(self, config):
        super().configure(config)
        self.configured = True

    def register(self, registry):
        registry.add("config.ok", lambda args: {"count": self.config["count"]},
                     "Config fixture", {}, enabled=True, read_only=True)


class RaiseConfigureModule(SimpleModule):
    def configure(self, config):
        raise RuntimeError("configure exploded")


class RaiseRegisterModule(SimpleModule):
    def register(self, registry):
        registry.add("broken.partial", lambda args: {"bad": True},
                     "Partial tool", {}, enabled=True, read_only=True, replay_safe=True)
        raise RuntimeError("register exploded")


class CloseFailModule(SimpleModule):
    def close(self):
        super().close()
        raise RuntimeError("close exploded")


class NodeModule(Module):
    description = "Dependency node"

    def __init__(self, name, requires=(), permissions=()):
        super().__init__()
        self.name = name
        self.requires = requires
        self.permissions = permissions
        self.register_called = False

    def register(self, registry):
        self.register_called = True
        registry.add(self.name + ".ok", lambda args: {"node": self.name},
                     "Node " + self.name, {}, enabled=True, read_only=True)


class ModuleManagerTest(unittest.TestCase):
    def manager(self, permissions=(), registry=None):
        registry = registry or Registry()
        return ModuleManager(registry, permissions=permissions), registry

    def test_registration_enable_disable_and_report(self):
        manager, registry = self.manager(["demo.read"])
        echo = EchoModule()
        manager.add(echo, {"prefix": "> "}, enabled=True)
        disabled = SimpleModule("disabled")
        manager.add(disabled, enabled=False, source="installed")
        manager.load()
        self.assertEqual(registry.call("tools.list", {}),
                         {"tools": ["echo.say"], "total": 1, "next": None})
        self.assertEqual(registry.call("tools.call", {
            "tool": "echo.say", "arguments": {"text": "hi"}}), {"text": "> hi"})
        self.assertNotIn("disabled.ok", registry.tools)
        rows = {row["name"]: row for row in manager.report()}
        self.assertEqual(rows["echo"]["status"], "enabled")
        self.assertIsNone(rows["echo"]["error"])
        self.assertEqual(rows["echo"]["operations"], ["echo.say"])
        self.assertEqual(rows["echo"]["permissions"], ["demo.read"])
        self.assertEqual(rows["echo"]["source"], "builtin")
        self.assertEqual(rows["disabled"]["status"], "disabled")
        self.assertEqual(rows["disabled"]["operations"], [])
        self.assertEqual(rows["disabled"]["source"], "installed")
        caps = registry.call("system.capabilities", {})
        self.assertEqual(caps["protocol"], PROTOCOL)
        self.assertEqual(caps["tool_count"], 1)
        self.assertIn("tools.batch", caps["operations"])
        self.assertEqual([row["name"] for row in caps["modules"]], ["disabled", "echo"])
        manager.close()
        self.assertEqual(echo.events, ["register", "close"])
        self.assertEqual(disabled.closed, 0)

    def test_disable_and_enable_are_independent_and_preload_only(self):
        manager, registry = self.manager(["demo.read"])
        first = SimpleModule("first")
        second = SimpleModule("second")
        manager.add(first)
        manager.add(second)
        with self.assertRaises(ValueError):
            manager.disable("missing")
        manager.disable("first")
        manager.load()
        self.assertNotIn("first.ok", registry.tools)
        self.assertIn("second.ok", registry.tools)
        self.assertEqual({row["name"]: row["status"] for row in manager.report()},
                         {"first": "disabled", "second": "enabled"})
        with self.assertRaises(RuntimeError):
            manager.disable("second")
        with self.assertRaises(RuntimeError):
            manager.enable("first")

    def test_disabled_module_configuration_is_not_validated(self):
        manager = ModuleManager(Registry())
        manager.add(ConfigModule(), {"count": "wrong"}, enabled=False)
        manager.load()
        self.assertEqual(manager.report()[0]["status"], "disabled")
        self.assertNotIn("config.ok", manager.registry.tools)

    def test_operation_name_conflict_is_isolated_and_rolled_back(self):
        manager, registry = self.manager(["demo.read"])
        good = SimpleModule("good", operation="shared.op")
        conflict = SimpleModule("conflict")
        manager.add(good)
        # A module that adds one operation and then collides with an existing one.
        class Conflicting(Module):
            name = "conflicting"
            description = "Registers a partial tool before a conflict"

            def register(self, target):
                target.add("conflicting.partial", lambda args: {},
                           "Partial", {}, enabled=True, read_only=True, replay_safe=True)
                target.add("shared.op", lambda args: {},
                           "Conflict", {}, enabled=True, read_only=True)

        manager.add(Conflicting())
        manager.add(conflict)
        manager.load()
        self.assertIn("shared.op", registry.tools)
        self.assertNotIn("conflicting.partial", registry.tools)
        self.assertNotIn("conflicting.partial", registry.replay_safe)
        self.assertIn("conflict.ok", registry.tools)
        rows = {row["name"]: row for row in manager.report()}
        self.assertEqual(rows["good"]["status"], "enabled")
        self.assertEqual(rows["conflicting"]["status"], "failed")
        self.assertEqual(rows["conflicting"]["error"], "operation_conflict")
        self.assertEqual(rows["conflicting"]["operations"], [])
        self.assertEqual(rows["conflict"]["status"], "enabled")

    def test_reserved_core_operation_conflicts_with_module(self):
        manager = ModuleManager(Registry())
        manager.add(SimpleModule("core", operation="system.ping"))
        manager.load()
        self.assertEqual(manager.report()[0]["status"], "failed")
        self.assertEqual(manager.report()[0]["error"], "operation_conflict")
        self.assertNotIn("system.ping", manager.registry.tools)

    def test_missing_permissions_block_only_that_module(self):
        manager, registry = self.manager(["demo.read"])
        denied = SimpleModule("denied", permissions=("demo.read", "demo.net"))
        allowed = SimpleModule("allowed", permissions=("demo.read",))
        manager.add(denied)
        manager.add(allowed)
        manager.load()
        rows = {row["name"]: row for row in manager.report()}
        self.assertEqual(rows["denied"]["status"], "failed")
        self.assertEqual(rows["denied"]["error"], "missing_permissions")
        self.assertEqual(rows["denied"]["missing_permissions"], ["demo.net"])
        self.assertEqual(rows["denied"]["permissions"], ["demo.read", "demo.net"])
        self.assertEqual(rows["denied"]["operations"], [])
        self.assertNotIn("denied.ok", registry.tools)
        self.assertEqual(rows["allowed"]["status"], "enabled")
        self.assertIn("allowed.ok", registry.tools)
        self.assertEqual(denied.closed, 1)

        granted, granted_registry = self.manager(["demo.read", "demo.net"])
        granted.add(SimpleModule("denied", permissions=("demo.read", "demo.net")))
        granted.load()
        self.assertEqual(granted.report()[0]["status"], "enabled")
        self.assertIn("denied.ok", granted_registry.tools)
        with self.assertRaises(ValueError):
            ModuleManager(Registry(), permissions=["Bad Permission"])

    def test_invalid_configuration_is_reported_without_touching_others(self):
        manager, registry = self.manager()
        bad_schema = ConfigModule()
        good = SimpleModule("good")
        manager.add(bad_schema, {"count": 0})  # below minimum
        manager.add(good)
        manager.load()
        rows = {row["name"]: row for row in manager.report()}
        self.assertEqual(rows["config"]["status"], "failed")
        self.assertEqual(rows["config"]["error"], "invalid_config")
        self.assertEqual(rows["config"]["operations"], [])
        self.assertFalse(bad_schema.configured)
        self.assertNotIn("config.ok", registry.tools)
        self.assertEqual(rows["good"]["status"], "enabled")
        self.assertIn("good.ok", registry.tools)

        for config in ({"count": "x"}, {}, {"count": 1, "extra": 1}, [1]):
            with self.subTest(config=config):
                manager = ModuleManager(Registry())
                manager.add(ConfigModule(), config)
                manager.load()
                self.assertEqual(manager.report()[0]["error"], "invalid_config")

        manager = ModuleManager(Registry())
        manager.add(RaiseConfigureModule("raise_config"))
        manager.load()
        self.assertEqual(manager.report()[0]["status"], "failed")
        self.assertEqual(manager.report()[0]["error"], "invalid_config")

    def test_single_module_failure_does_not_damage_other_modules(self):
        manager, registry = self.manager()
        before = SimpleModule("before")
        broken_configure = RaiseConfigureModule("broken_config")
        broken_register = RaiseRegisterModule("broken_register")
        close_fail = CloseFailModule("close_fail")
        after = SimpleModule("after")
        for module in (before, broken_configure, broken_register, close_fail, after):
            manager.add(module)
        manager.load()
        rows = {row["name"]: row for row in manager.report()}
        self.assertEqual(rows["before"]["status"], "enabled")
        self.assertEqual(rows["broken_config"]["status"], "failed")
        self.assertEqual(rows["broken_config"]["error"], "invalid_config")
        self.assertEqual(rows["broken_register"]["status"], "failed")
        self.assertEqual(rows["broken_register"]["error"], "registration_failed")
        self.assertNotIn("broken.partial", registry.tools)
        self.assertNotIn("broken.partial", registry.replay_safe)
        self.assertEqual(rows["close_fail"]["status"], "enabled")
        self.assertEqual(rows["after"]["status"], "enabled")
        for name in ("before.ok", "close_fail.ok", "after.ok"):
            self.assertIn(name, registry.tools)
        manager.close()  # a failing close must not stop closing the rest
        self.assertEqual(before.closed, 1)
        self.assertEqual(close_fail.closed, 1)
        self.assertEqual(after.closed, 1)

    def test_runtime_handler_failure_is_isolated_by_the_core(self):
        def explode(args):
            raise RuntimeError("handler exploded")

        manager, registry = self.manager()
        manager.add(SimpleModule("bad", operation="bad.call", handler=explode))
        manager.add(SimpleModule("good", operation="good.call"))
        manager.load()
        gateway = Gateway(registry, ":memory:", "modules")
        self.addCleanup(gateway.close)
        raw_bad = encode({"op": "tools.call", "args": {
            "tool": "bad.call", "arguments": {}}})
        raw_good = encode({"op": "tools.call", "args": {
            "tool": "good.call", "arguments": {}}})
        self.assertEqual(gateway.handle("bad", raw_bad), {"error": "tool_failed"})
        self.assertEqual(gateway.handle("good", raw_good),
                         {"result": {"module": "good"}})

    def test_dependencies_order_and_failure_codes(self):
        manager, registry = self.manager()
        dependent = NodeModule("dependent", requires=("base",))
        base = NodeModule("base")
        manager.add(dependent)
        manager.add(base)
        manager.load()
        rows = {row["name"]: row for row in manager.report()}
        self.assertEqual(rows["base"]["status"], "enabled")
        self.assertEqual(rows["dependent"]["status"], "enabled")
        self.assertEqual(rows["dependent"]["requires"], ["base"])
        self.assertTrue(dependent.register_called)

        class Failing(SimpleModule):
            def register(self, target):
                raise RuntimeError("nope")

        manager = ModuleManager(Registry())
        manager.add(NodeModule("unknown_dep", requires=("missing",)))
        manager.add(NodeModule("off"), enabled=False)
        manager.add(NodeModule("disabled_dep", requires=("off",)))
        manager.add(Failing("bad"))
        manager.add(NodeModule("failed_dep", requires=("bad",)))
        manager.add(NodeModule("cycle_a", requires=("cycle_b",)))
        manager.add(NodeModule("cycle_b", requires=("cycle_a",)))
        manager.load()
        rows = {row["name"]: row for row in manager.report()}
        self.assertEqual(rows["unknown_dep"]["error"], "dependency_unavailable")
        self.assertEqual(rows["disabled_dep"]["error"], "dependency_disabled")
        self.assertEqual(rows["failed_dep"]["error"], "dependency_failed")
        self.assertEqual(rows["cycle_a"]["error"], "dependency_cycle")
        self.assertEqual(rows["cycle_b"]["error"], "dependency_cycle")

    def test_module_metadata_and_cli_parsers(self):
        with self.assertRaises(ValueError):
            ModuleManager(Registry()).add(SimpleModule("Bad Name"))
        manager = ModuleManager(Registry())
        manager.add(SimpleModule("same"))
        with self.assertRaises(ValueError):
            manager.add(SimpleModule("same"))
        with self.assertRaises(ValueError):
            manager.add(NodeModule("self_dep", requires=("self_dep",)))
        self.assertEqual(normalize_permissions(["a.b", "a.b", "c"]), ("a.b", "c"))
        with self.assertRaises(ValueError):
            normalize_permissions("a.b")
        self.assertEqual(parse_module_configs(['hello={"greeting":"Hi"}']),
                         {"hello": {"greeting": "Hi"}})
        for raw in (["bad"], ["hello=[]"], ["hello=null"], ["hello={}", "hello={}"]):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_module_configs(raw)
        self.assertIsInstance(discover_modules(), dict)

        class FactoryModule(SimpleModule):
            def __init__(self):
                super().__init__("factory")

        registry = Registry()
        manager = ModuleManager(registry, permissions=["demo.read"])
        manager.add(EchoModule, {"prefix": "x "})
        manager.add(lambda: FactoryModule())
        manager.add_unavailable("unreadable", "module_load_failed")
        manager.load()
        rows = {row["name"]: row for row in manager.report()}
        self.assertEqual(rows["echo"]["status"], "enabled")
        self.assertEqual(rows["factory"]["status"], "enabled")
        self.assertEqual(rows["unreadable"]["status"], "failed")
        self.assertEqual(rows["unreadable"]["error"], "module_load_failed")


class BuiltinModuleTest(unittest.TestCase):
    def test_git_module_config_and_registration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
            (root / "README.md").write_text("hello", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "init"], check=True)
            registry = Registry()
            manager = ModuleManager(registry, permissions=GitModule.permissions)
            manager.add(GitModule(), {"repo": str(root), "allow": ["README.md"]})
            manager.load()
            self.assertEqual(manager.report()[0]["status"], "enabled")
            self.assertIn("git.head", registry.tools)
            self.assertEqual(registry.call("tools.call", {
                "tool": "git.head", "arguments": {}})["sha"],
                subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"]).decode().strip())
            manager.close()

        manager = ModuleManager(Registry(), permissions=GitModule.permissions)
        manager.add(GitModule(), {"repo": str(Path(tempfile.gettempdir()) / "missing-repo"),
                                  "allow": ["README.md"]})
        manager.load()
        self.assertEqual(manager.report()[0]["error"], "invalid_config")

    def test_sillytavern_module_permission_depends_on_chats(self):
        with tempfile.TemporaryDirectory() as tmp:
            library = Path(tmp)
            (library / "cards").mkdir()
            registry = Registry()
            manager = ModuleManager(registry, permissions=["library.read"])
            manager.add(SillyTavernModule(), {"library": str(library)})
            manager.load()
            self.assertEqual(manager.report()[0]["status"], "enabled")
            self.assertEqual(manager.report()[0]["permissions"], ["library.read"])
            self.assertIn("st.library", registry.tools)
            self.assertNotIn("st.chat.append", registry.tools)

            registry = Registry()
            manager = ModuleManager(registry, permissions=["library.read"])
            manager.add(SillyTavernModule(), {"library": str(library), "chats": True})
            manager.load()
            self.assertEqual(manager.report()[0]["status"], "failed")
            self.assertEqual(manager.report()[0]["error"], "missing_permissions")
            self.assertEqual(manager.report()[0]["missing_permissions"], ["library.write"])
            self.assertNotIn("st.library", registry.tools)

            registry = Registry()
            manager = ModuleManager(registry, permissions=["library.read", "library.write"])
            manager.add(SillyTavernModule(), {"library": str(library), "chats": True})
            manager.load()
            self.assertEqual(manager.report()[0]["status"], "enabled")
            self.assertIn("st.chat.append", registry.tools)

    def test_mcp_module_permissions_and_invalid_config(self):
        self.assertEqual(mcp_permissions([{"name": "a", "command": "python", "args": []}]),
                         ("process.exec",))
        self.assertEqual(mcp_permissions([{"name": "a", "url": "https://example.com/mcp"}]),
                         ("network.access",))
        self.assertEqual(mcp_permissions([
            {"name": "a", "command": "python", "args": []},
            {"name": "b", "url": "https://example.com/mcp", "credential_ref": "0" * 32},
        ]), ("process.exec", "network.access", "credential.read"))
        manager = ModuleManager(Registry())
        manager.add(MCPModule(), {"servers": [{"name": "bad"}]})
        manager.load()
        self.assertEqual(manager.report()[0]["status"], "failed")
        self.assertEqual(manager.report()[0]["error"], "invalid_config")
        manager = ModuleManager(Registry(), permissions=["process.exec"])
        manager.add(MCPModule(), {"servers": "not-a-list"})
        manager.load()
        self.assertEqual(manager.report()[0]["error"], "invalid_config")

    def test_legacy_plugin_module_and_legacy_registry_contract(self):
        calls = []

        class EntryPoint:
            name = "sample"

            def load(self):
                calls.append("loaded")

                def register(registry):
                    registry.add("sample.echo", lambda args: {"ok": True}, "sample tool", {},
                                 enabled=True, read_only=True)
                return register

        registry = Registry()
        manager = ModuleManager(registry, permissions=["plugin.execute"])
        manager.add(LegacyPluginModule("sample", EntryPoint()), enabled=True, source="plugin")
        manager.load()
        self.assertEqual(calls, ["loaded"])
        self.assertEqual(manager.report()[0]["status"], "enabled")
        self.assertEqual(registry.call("tools.call", {
            "tool": "sample.echo", "arguments": {}}), {"ok": True})

        registry = Registry()
        manager = ModuleManager(registry)
        manager.add(LegacyPluginModule("sample", EntryPoint()))
        manager.load()
        self.assertEqual(manager.report()[0]["error"], "missing_permissions")
        self.assertNotIn("sample.echo", registry.tools)

        # Existing direct Registry usage (World of Primus style) stays unchanged.
        registry = Registry()
        with tempfile.TemporaryDirectory() as tmp:
            SillyTavernHeadless(tmp).register(registry)
        self.assertIn("st.library", registry.tools)
        entry = registry.tools["st.library"]
        self.assertTrue(entry[2])
        self.assertEqual(entry[1]["read_only"], True)
        self.assertEqual(entry[1]["writes_local"], False)
        caps = registry.call("system.capabilities", {})
        self.assertNotIn("modules", caps)
        self.assertEqual(caps["operations"], [
            "system.ping", "system.capabilities", "tools.list",
            "tools.describe", "tools.call", "tools.batch"])

    def test_example_minimal_module_loads_and_runs(self):
        path = Path(__file__).resolve().parent.parent / "examples" / "hello_module.py"
        spec = importlib.util.spec_from_file_location("hello_module_example", path)
        module_spec = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module_spec)
        registry = Registry()
        manager = ModuleManager(registry, permissions=["example.greet"])
        manager.add(module_spec.HelloModule(), {"greeting": "Welcome"})
        manager.load()
        self.assertEqual(manager.report()[0]["status"], "enabled")
        self.assertEqual(registry.call("tools.call", {
            "tool": "example.greet", "arguments": {"name": "Ada"}}),
            {"message": "Welcome, Ada!"})


class CliModuleTest(unittest.TestCase):
    def test_cli_module_listing_disable_and_inventory_compatibility(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            database = root / "never-created.sqlite"
            common = [sys.executable, "-m", "primus_gateway", "--database", str(database)]
            listed = subprocess.run(
                [*common, "--list-modules-json", "--repo", str(root), "--allow", "README.md"],
                capture_output=True, text=True, check=True, timeout=30)
            rows = {row["name"]: row for row in json.loads(listed.stdout)}
            self.assertEqual(rows["git"]["status"], "enabled")
            self.assertIn("git.head", rows["git"]["operations"])
            self.assertEqual(rows["sillytavern"]["status"], "disabled")
            self.assertEqual(rows["mcp"]["status"], "disabled")
            disabled = subprocess.run(
                [*common, "--list-modules-json", "--repo", str(root), "--allow", "README.md",
                 "--disable-module", "git"], capture_output=True, text=True, check=True, timeout=30)
            rows = {row["name"]: row for row in json.loads(disabled.stdout)}
            self.assertEqual(rows["git"]["status"], "disabled")
            self.assertEqual(rows["git"]["operations"], [])
            inventory = subprocess.run(
                [*common, "--list-tools-json", "--repo", str(root), "--allow", "README.md",
                 "--disable-module", "git"], capture_output=True, text=True, check=True, timeout=30)
            self.assertEqual(json.loads(inventory.stdout), [])
            human = subprocess.run([*common, "--list-modules"], capture_output=True, text=True,
                                   check=True, timeout=30)
            self.assertIn("git = disabled", human.stdout)
            self.assertFalse(database.exists())
            unknown_module = subprocess.run(
                [*common, "--list-modules", "--module", "not-installed"],
                capture_output=True, text=True, timeout=30)
            self.assertNotEqual(unknown_module.returncode, 0)


if __name__ == "__main__":
    unittest.main()
