import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from primus_gateway.core import Gateway, Registry, encode
from primus_gateway.mcp import MCPStdioClient
from primus_gateway.mcp_config import MCPPool, combined_servers, import_config, validate_servers
from primus_gateway.profiles import DEFAULT, Profiles, command_args
from primus_gateway.tool_inventory import adapter_args, parse_inventory

SERVER = """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if "id" not in msg:
        continue
    if method == "initialize":
        result = {"protocolVersion":"2025-03-26","capabilities":{"tools":{}},"serverInfo":{"name":"fake","version":"1"}}
    elif method == "tools/list":
        result = {"tools":[{"name":"read","inputSchema":{"type":"object"},"annotations":{"readOnlyHint":True}},
                           {"name":"write","inputSchema":{"type":"object"},"annotations":{"readOnlyHint":False}}]}
    elif method == "tools/call":
        result = {"structuredContent":{"source":sys.argv[1]}}
    else:
        raise RuntimeError("unexpected method")
    print(json.dumps({"jsonrpc":"2.0","id":msg["id"],"result":result}),flush=True)
"""


def server(name):
    return {"name": name, "command": sys.executable, "args": ["-u", "-c", SERVER, name]}


class MultiMCPTest(unittest.TestCase):
    def test_import_only_compatible_stdio_entries(self):
        raw = json.dumps({"mcpServers": {
            "local": {"command": "python", "args": ["one argument", "--flag"]},
            "other": {"type": "stdio", "command": "node", "env": {}},
            "secret": {"command": "node", "env": {"TOKEN": "never copied"}},
            "remote": {"type": "http", "url": "https://example.test/mcp", "headers": {"Authorization": "never copied"}},
            "disabled": {"command": "node", "disabled": True},
            "cwd": {"command": "node", "cwd": "/tmp"},
        }})
        accepted, skipped = import_config(raw)
        self.assertEqual([x["name"] for x in accepted], ["local", "other"])
        self.assertEqual(accepted[0]["args"], ["one argument", "--flag"])
        self.assertEqual(set(skipped), {"secret", "remote", "disabled", "cwd"})
        self.assertNotIn("never copied", json.dumps(accepted))
        self.assertEqual(import_config('{"servers":{"a":{"type":"stdio","command":"python"}}}')[0][0]["name"], "a")

    def test_reject_collisions_and_invalid_config(self):
        for entries in ([server("Foo-Bar"), server("foo_bar")],
                        [server("FOO"), server("foo")],
                        [server("x"+str(i)) for i in range(7)],
                        [dict(server("x"), env={"KEY": "secret"})]):
            with self.assertRaises(ValueError):
                validate_servers(entries)
        with self.assertRaises(ValueError):
            combined_servers("python", [], "a-b", [server("a_b")])
        with self.assertRaises(ValueError):
            import_config('{"servers":{"a":{"command":"python"},"a":{"command":"node"}}}')

    def test_two_real_stdio_servers_independent_policies(self):
        registry = Registry(policy={"mcp_alpha.read": "allow", "mcp_beta.read": "ask"},
                            approve=lambda tool, arguments: tool == "mcp_beta.read")
        pool = MCPPool([server("alpha"), server("beta")])
        pool.start(registry)
        processes = [client.process for client in pool.clients]
        try:
            self.assertEqual(registry.call("tools.list", {})["tools"], ["mcp_alpha.read", "mcp_beta.read"])
            gw = Gateway(registry, ":memory:", "multi")
            try:
                for name in ("alpha", "beta"):
                    result = gw.handle(name, encode({"op": "tools.call", "args": {
                        "tool": "mcp_" + name + ".read", "arguments": {}}}))
                    self.assertEqual(result, {"result": {"source": name}})
                self.assertEqual(gw.handle("write", encode({"op": "tools.call", "args": {
                    "tool": "mcp_alpha.write", "arguments": {}}})), {"error": "tool_unavailable"})
            finally:
                gw.close()
        finally:
            pool.close()
        self.assertEqual(pool.clients, [])
        self.assertTrue(all(process.poll() is not None for process in processes))

    def test_partial_startup_rolls_back_registry_and_closes_every_client(self):
        made = []
        class Fake:
            def __init__(self, command, name):
                self.name = name
                self.closed = False
                made.append(self)
            def start(self):
                if self.name == "second":
                    raise RuntimeError("startup failed")
            def register(self, registry):
                registry.add("demo.first", lambda a: a, "test", {}, enabled=True, read_only=True)
            def close(self):
                self.closed = True
        registry = Registry()
        registry.add("demo.existing", lambda a: a, "existing", {}, enabled=True, read_only=True)
        pool = MCPPool([server("first"), server("second")], factory=Fake)
        with self.assertRaises(RuntimeError):
            pool.start(registry)
        self.assertEqual(set(registry.tools), {"demo.existing"})
        self.assertEqual(len(made), 2)
        self.assertTrue(all(client.closed for client in made))

    def test_ambiguous_remote_tool_names_not_exposed(self):
        client = MCPStdioClient(["unused"], name="test")
        client.tools = [{"name": name, "inputSchema": {}, "annotations": {"readOnlyHint": True}}
                        for name in ("read-file", "read_file", "safe")]
        registry = Registry()
        client.register(registry)
        self.assertEqual(set(registry.tools), {"mcp_test.safe"})

    def test_cli_discovery_and_profiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            credential = root / "client.json"
            credential.write_text("{}")
            store = Profiles(root / "profiles")
            p = dict(DEFAULT, name="example", mailbox="sheet123", credential=str(credential))
            old = dict(p)
            del old["mcp_servers"]
            del old["tool_policy"]
            self.assertEqual(store.save(old)["mcp_servers"], [])
            updated = dict(p, mcp_servers=[server("one"), server("two")], tool_policy={})
            with self.assertRaises(ValueError):
                store.save(updated)
            updated.update(name="multi", mailbox="fresh")
            saved = store.save(updated)
            self.assertEqual(store.load("multi"), saved)
            arguments = adapter_args(saved)
            self.assertEqual(sum(a.startswith("--mcp-server=") for a in arguments), 2)
            worker = command_args(saved, store.runtime("multi"))
            self.assertTrue(all(a in worker for a in arguments))
            result = subprocess.run([sys.executable, "-m", "primus_gateway",
                "--list-tools-json", *arguments], capture_output=True, text=True, timeout=60, check=True)
            self.assertEqual(parse_inventory(result.stdout), {"mcp_one.read": True, "mcp_two.read": True})


if __name__ == "__main__":
    unittest.main()
