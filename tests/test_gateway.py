import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from primus_gateway.core import MAX_REQUEST, Gateway, Registry, ToolError, encode
from primus_gateway.git_plugin import GitPlugin
from primus_gateway.google_docs import poll, document_id
from primus_gateway.google_auth import get_credentials, _save_token
from primus_gateway.storage import ensure_private_directory
from primus_gateway.mcp import MCPStdioClient
from primus_gateway.plugins import load_plugins


class CoreTest(unittest.TestCase):
    def setUp(self):
        self.registry = Registry()
        self.calls = []
        self.registry.add("demo.echo", lambda a: self.calls.append(a) or a,
                          "echo", {}, enabled=True, read_only=True)
        self.registry.add("demo.write", lambda a: self.fail("write executed"),
                          "write", {}, enabled=True, read_only=False)
        self.gateway = Gateway(self.registry, ":memory:", "test")
        self.addCleanup(self.gateway.close)

    def test_discovery_permissions_replay(self):
        gw = self.gateway
        self.assertEqual(gw.handle("list", '{"op":"tools.list"}'),
                         {"result":{"tools":["demo.echo"], "total":1, "next":None}})
        raw = encode({"op":"tools.call","args":{"tool":"demo.echo","arguments":{"value":1}}})
        self.assertEqual(gw.handle("a",raw), gw.handle("a",raw))
        self.assertEqual(len(self.calls),1)
        self.assertEqual(gw.handle("a",'{"op":"system.ping"}'), {"error":"request_id_conflict"})
        raw = encode({"op":"tools.call","args":{"tool":"demo.write","arguments":{}}})
        self.assertEqual(gw.handle("b",raw), {"error":"tool_unavailable"})
        description = gw.handle("describe", encode({"op": "tools.describe", "args": {"tool": "demo.echo"}}))
        self.assertEqual(description["result"]["name"], "demo.echo")
        caps = gw.handle("caps", encode({"op": "system.capabilities"}))
        self.assertIn("tools.batch", caps["result"]["operations"])
        batch = gw.handle("batch", encode({"op": "tools.batch", "args": {"calls": [
            {"tool": "demo.echo", "arguments": {"value": 2}},
            {"tool": "demo.write", "arguments": {}},
        ]}}))
        self.assertEqual(batch, {"result": {"results": [
            {"result": {"value": 2}}, {"error": "tool_unavailable"}]}})

    def test_batch_overlaps_read_only_calls_in_order(self):
        registry = Registry()
        barrier = threading.Barrier(3, timeout=10)

        def overlapping_read(args):
            barrier.wait()  # only passes when all three reads run concurrently
            return args["value"]

        registry.add("demo.read", overlapping_read, "read", {},
                     enabled=True, read_only=True)
        gw = Gateway(registry, ":memory:", "parallel")
        self.addCleanup(gw.close)
        result = gw.handle("batch", encode({"op": "tools.batch", "args": {"calls": [
            {"tool": "demo.read", "arguments": {"value": index}} for index in range(3)
        ]}}))
        # Serialized execution would trip the barrier and yield tool_failed.
        self.assertEqual(result, {"result": {"results": [
            {"result": 0}, {"result": 1}, {"result": 2}]}})

    def test_batch_serializes_writes_after_reads(self):
        registry = Registry()
        events, lock = [], threading.Lock()

        def slow_read(args):
            time.sleep(args["delay"])
            with lock:
                events.append("read")
            return args["value"]

        def tracked_write(args):
            with lock:
                events.append("write")
            return "written"

        registry.add("demo.read", slow_read, "read",
                     {"type": "object", "properties": {
                         "value": {"type": "string"}, "delay": {"type": "number"}}},
                     enabled=True, read_only=True)
        registry.add("demo.write", tracked_write, "write", {},
                     enabled=True, writes_local=True)
        gw = Gateway(registry, ":memory:", "order")
        self.addCleanup(gw.close)
        result = gw.handle("batch", encode({"op": "tools.batch", "args": {"calls": [
            {"tool": "demo.read", "arguments": {"value": "first", "delay": 0.05}},
            {"tool": "demo.read", "arguments": {"value": "second", "delay": 0.001}},
            {"tool": "demo.write", "arguments": {}},
        ]}}))
        # Results keep request order even though the second read finishes first.
        self.assertEqual(result, {"result": {"results": [
            {"result": "first"}, {"result": "second"}, {"result": "written"}]}})
        # The write only runs after every earlier read-only call completed.
        self.assertEqual(events[-1], "write")
        self.assertEqual(events.count("read"), 2)

    def test_duplicate_and_invalid(self):
        self.assertEqual(self.gateway.handle("a",'{"op":"system.ping","op":"tools.list"}'), {"error":"invalid_request"})
        body = 'REQUEST-x: {"op":"system.ping"}\nREQUEST-x: {"op":"tools.list"}'
        self.assertIn("request_id_conflict", self.gateway.responses(body)[0])
        self.assertEqual(self.gateway.responses(body+"\nRESPONSE-x: {}"), [])

    def test_tool_discovery_paginates(self):
        registry = Registry()
        for index in range(60):
            registry.add("demo.tool_" + str(index), lambda args: {}, "test tool", {},
                         enabled=True, read_only=True)
        first = registry.call("tools.list", {})
        second = registry.call("tools.list", {"offset": first["next"], "limit": 50})
        self.assertEqual(len(first["tools"]), 50)
        self.assertEqual(first["total"], 60)
        self.assertEqual(first["next"], 50)
        self.assertEqual(len(second["tools"]), 10)
        self.assertIsNone(second["next"])

    def test_argument_schema_is_enforced(self):
        strict = Registry()
        strict.add("demo.strict", lambda a: a, "strict",
                   {"type": "object", "properties": {"count": {"type": "integer", "minimum": 1}},
                    "required": ["count"], "additionalProperties": False},
                   enabled=True, read_only=True)
        gw = Gateway(strict, ":memory:", "schema")
        self.addCleanup(gw.close)
        def call(rid, args):
            return gw.handle(rid, encode({"op": "tools.call",
                "args": {"tool": "demo.strict", "arguments": args}}))
        self.assertEqual(call("good", {"count": 2}), {"result": {"count": 2}})
        self.assertEqual(call("missing", {}), {"error": "invalid_arguments"})
        self.assertEqual(call("wrong", {"count": True}), {"error": "invalid_arguments"})
        self.assertEqual(call("extra", {"count": 2, "unexpected": 1}), {"error": "invalid_arguments"})

    def test_json_schema_union_and_local_refs(self):
        strict = Registry()
        schema = {
            "type": "object",
            "$defs": {"label": {"type": "string", "minLength": 2}},
            "properties": {
                "optional": {"type": ["string", "null"]},
                "label": {"$ref": "#/$defs/label"},
            },
            "required": ["label"],
            "additionalProperties": False,
        }
        strict.add("demo.refs", lambda a: a, "refs", schema, enabled=True, read_only=True)
        gw = Gateway(strict, ":memory:", "refs")
        self.addCleanup(gw.close)
        def call(rid, args):
            return gw.handle(rid, encode({"op": "tools.call",
                "args": {"tool": "demo.refs", "arguments": args}}))
        self.assertEqual(call("valid", {"label": "ok", "optional": None}),
                         {"result": {"label": "ok", "optional": None}})
        self.assertEqual(call("short", {"label": "x"}), {"error": "invalid_arguments"})
        self.assertEqual(call("type", {"label": "ok", "optional": 3}),
                         {"error": "invalid_arguments"})

    def test_unsupported_schema_keywords_fail_closed(self):
        registry = Registry()
        base = {"type": "object", "properties": {"a": {"type": "string"}}}
        # A keyword the local validator does not enforce must not look validated.
        for extra in ({"dependentRequired": {"a": ["b"]}},
                      {"if": {"required": ["a"]}, "then": {"required": ["b"]}},
                      {"properties": {"a": {"type": "string", "format": "email"}}},
                      {"$defs": {"x": {"type": "string", "contentEncoding": "base64"}}}):
            with self.subTest(extra=extra):
                schema = dict(base, **extra)
                with self.assertRaises(ValueError):
                    registry.add("demo.unsupported", lambda a: a, "demo", schema,
                                 enabled=True, read_only=True)
        self.assertEqual(registry.tools, {})

    def test_annotation_keywords_register_like_real_mcp_schemas(self):
        registry = Registry()
        schema = {"$schema": "http://json-schema.org/draft-07/schema#", "type": "object",
                  "title": "Search", "description": "Search things",
                  "properties": {"q": {"type": "string", "description": "query",
                                       "default": "x", "examples": ["a"],
                                       "deprecated": False, "title": "Q"}},
                  "required": ["q"]}
        registry.add("demo.annotated", lambda a: a, "demo", schema,
                     enabled=True, read_only=True)
        self.assertIn("demo.annotated", registry.tools)

    def test_malformed_schema_keywords_are_rejected_at_registration(self):
        registry = Registry()
        for schema in ({"type": "object", "properties": {"a": {"minLength": "2"}}},
                       {"type": "object", "additionalProperties": "no"},
                       {"type": "object", "properties": {"a": {"items": True}}},
                       {"type": "object", "properties": {"a": {"pattern": "("}}},
                       {"type": "object", "properties": {"a": {"type": "mail"}}},
                       {"type": "object", "properties": {"a": {"multipleOf": 0}}},
                       {"type": "object", "properties": {"a": {"minimum": True}}},
                       {"type": "object", "properties": {"a": {"maximum": False}}},
                       {"type": "object", "required": ["a", "a"]}):
            with self.subTest(schema=schema):
                with self.assertRaises(ValueError):
                    registry.add("demo.malformed", lambda a: a, "demo", schema,
                                 enabled=True, read_only=True)
        self.assertEqual(registry.tools, {})

    def test_supported_schema_still_registers_and_enforces(self):
        registry = Registry()
        schema = {"type": "object",
                  "$defs": {"name": {"type": "string", "minLength": 2, "maxLength": 40}},
                  "properties": {"name": {"$ref": "#/$defs/name"},
                                 "tags": {"type": "array", "items": {"type": "string"},
                                          "maxItems": 3, "uniqueItems": True}},
                  "required": ["name"],
                  "additionalProperties": False}
        registry.add("demo.ok", lambda a: a, "demo", schema, enabled=True, read_only=True)
        gw = Gateway(registry, ":memory:", "schema-ok")
        self.addCleanup(gw.close)

        def call(rid, args):
            return gw.handle(rid, encode({"op": "tools.call",
                "args": {"tool": "demo.ok", "arguments": args}}))
        self.assertEqual(call("ok", {"name": "al", "tags": ["x", "y"]}),
                         {"result": {"name": "al", "tags": ["x", "y"]}})
        self.assertEqual(call("short", {"name": "a"}), {"error": "invalid_arguments"})
        self.assertEqual(call("dupe", {"name": "al", "tags": ["x", "x"]}),
                         {"error": "invalid_arguments"})

    def test_invalid_input_is_bounded(self):
        self.assertEqual(self.gateway.handle(None, "{}"), {"error": "invalid_request"})
        self.assertEqual(self.gateway.handle("large", " " * (MAX_REQUEST + 1)), {"error": "request_too_large"})
        self.assertEqual(self.gateway.responses("nothing", limit=0), [])

    def test_durable_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp)/"journal.db"
            raw = encode({"op":"tools.call","args":{"tool":"demo.echo","arguments":{}}})
            for _ in range(2):
                gw = Gateway(self.registry, db, "test")
                try:
                    self.assertEqual(gw.handle("id",raw), {"result":{}})
                finally:
                    gw.close()
            self.assertEqual(len(self.calls), 1)

    def test_reserved_request_is_not_replayed_after_uncertain_crash(self):
        import hashlib
        raw = encode({"op": "system.ping"})
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        with self.gateway.db:
            self.gateway.db.execute(
                "INSERT INTO rpc VALUES (?,?,?,NULL)",
                (self.gateway.channel, "uncertain", digest),
            )
        self.assertEqual(self.gateway.handle("uncertain", raw), {"error": "outcome_unknown"})

    def test_docs_transport(self):
        class Response:
            def raise_for_status(self): pass
            def json(self):
                return {"revisionId":"r1","body":{"content":[{"paragraph":{"elements":[
                    {"textRun":{"content":'REQUEST-p: {"op":"system.ping"}\n'}}]}}]}}
        class Session:
            def get(self,*a,**kw): return Response()
            def post(self,*a,**kw):
                self.payload=kw["json"]
                return Response()
        session=Session()
        self.assertEqual(poll(session,"test",self.gateway),1)
        self.assertEqual(session.payload["writeControl"],{"requiredRevisionId":"r1"})
        self.assertIn("RESPONSE-p:",session.payload["requests"][0]["insertText"]["text"])
        self.assertEqual(document_id("https://docs.google.com/document/d/abc/edit"),"abc")


class GoogleAuthTest(unittest.TestCase):
    def test_auth_method_must_be_explicit(self):
        with self.assertRaises(ValueError):
            get_credentials()
        with self.assertRaises(ValueError):
            get_credentials(service_account="key.json", oauth_client="client.json")
        with self.assertRaises(ValueError):
            get_credentials(oauth_client="client.json")

    def test_private_storage_does_not_change_shared_parent_permissions(self):
        if os.name == "nt":
            self.skipTest("POSIX directory modes are not available on Windows")
        with tempfile.TemporaryDirectory() as tmp:
            shared = Path(tmp) / "shared"
            shared.mkdir()
            shared.chmod(0o755)
            with self.assertRaises(PermissionError):
                ensure_private_directory(shared)
            import stat
            self.assertEqual(stat.S_IMODE(shared.stat().st_mode), 0o755)
            private = Path(tmp) / "new" / "nested"
            ensure_private_directory(private)
            self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o700)

    def test_token_cache_is_written_atomically_with_private_permissions(self):
        class Credentials:
            def to_json(self):
                return '{"token":"test"}'
        with tempfile.TemporaryDirectory() as tmp:
            token = Path(tmp) / "private" / "token.json"
            _save_token(token, Credentials())
            self.assertEqual(token.read_text(encoding="utf-8"), '{"token":"test"}')
            self.assertFalse(token.with_name("token.json.tmp").exists())
            if os.name != "nt":
                import stat
                self.assertEqual(stat.S_IMODE(token.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(token.parent.stat().st_mode), 0o700)


class AuthorizedSessionTest(unittest.TestCase):
    def test_uses_explicit_auth_arguments(self):
        import types
        from unittest.mock import patch
        from primus_gateway import google_auth

        class Session:
            def __init__(self, credentials):
                self.credentials = credentials

        module = types.ModuleType("google.auth.transport.requests")
        module.AuthorizedSession = Session
        with patch.dict(sys.modules, {"google.auth.transport.requests": module}), \
                patch.object(google_auth, "get_credentials", return_value="cred") as get:
            session = google_auth.authorized_session(service_account="key.json")
        self.assertEqual("cred", session.credentials)
        get.assert_called_once_with(service_account="key.json", oauth_client=None,
                                    token_file=None, scopes=None)


class PluginTest(unittest.TestCase):
    def test_only_explicitly_selected_entry_points_are_loaded(self):
        calls = []
        class EntryPoint:
            name = "sample"
            def load(self):
                calls.append("loaded")
                return lambda registry: registry.add(
                    "sample.echo", lambda args: {"ok": True}, "sample tool", {},
                    enabled=True, read_only=True)
        registry = Registry()
        load_plugins(registry, ["sample"], available={"sample": EntryPoint()})
        self.assertEqual(calls, ["loaded"])
        self.assertEqual(registry.call("tools.list", {})["tools"], ["sample.echo"])
        with self.assertRaises(ValueError):
            load_plugins(registry, ["missing"], available={})
        self.assertEqual(calls, ["loaded"])

class MCPTest(unittest.TestCase):
    def test_timeout_terminates_desynchronized_server(self):
        client = MCPStdioClient([sys.executable, "-u", "-c", "import time; time.sleep(5)"],
                                name="slow", timeout=0.1)
        with self.assertRaises(ToolError):
            client.start()
        self.assertIsNone(client.process)

    def test_stdio_discovery_and_read_only_filter(self):
        script = r"""
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    result = None
    if method == "initialize":
        result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "fake", "version": "1"}}
    elif method == "tools/list":
        schema = {"type": "object", "properties": {"name": {"type": "string"}},
                  "required": ["name"], "additionalProperties": False}
        result = {"tools": [
            {"name": "read_info", "description": "Read a test value",
             "inputSchema": schema, "annotations": {"readOnlyHint": True}},
            {"name": "write_data", "description": "Write data",
             "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": False}}
        ]}
    elif method == "tools/call":
        args = message["params"]["arguments"]
        result = {"content": [{"type": "text", "text": "ok"}],
                  "structuredContent": {"greeting": "hello " + args["name"]}}
    if "id" in message:
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
"""
        client = MCPStdioClient([sys.executable, "-u", "-c", script], name="test").start()
        try:
            registry = Registry()
            client.register(registry)
            self.assertEqual(registry.call("tools.list", {})["tools"], ["mcp_test.read_info"])
            gw = Gateway(registry, ":memory:", "mcp")
            try:
                raw = encode({"op": "tools.call", "args": {
                    "tool": "mcp_test.read_info", "arguments": {"name": "Primus"}}})
                self.assertEqual(gw.handle("call", raw),
                                 {"result": {"greeting": "hello Primus"}})
            finally:
                gw.close()
        finally:
            client.close()


class GitTest(unittest.TestCase):
    def test_committed_only_and_allowlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            def git(*args):
                subprocess.run(["git","-C",tmp,*args],check=True,capture_output=True)
            git("init")
            git("config","user.email","test@example.invalid")
            git("config","user.name","Test")
            (root/"README.md").write_text("committed",encoding="utf-8")
            (root/"secret.txt").write_text("secret",encoding="utf-8")
            (root/"private.pem").write_text("private",encoding="utf-8")
            git("add",".")
            git("commit","-m","fixture")
            (root/"README.md").write_text("dirty",encoding="utf-8")
            plugin=GitPlugin(root,["*.md","*.pem"])
            registry=Registry()
            plugin.register(registry)
            gw=Gateway(registry,":memory:","git")
            try:
                def call(rid,tool,arguments):
                    return gw.handle(rid,encode({"op":"tools.call","args":{"tool":tool,"arguments":arguments}}))
                sha=call("head","git.head",{})["result"]["sha"]
                self.assertEqual(call("tree","git.tree",{"sha":sha})["result"]["paths"],["README.md"])
                self.assertEqual(call("read","git.read",{"sha":sha,"path":"README.md"})["result"]["text"],"committed")
                search = call("search","git.search",{"sha":sha,"query":"COMMIT"})
                self.assertEqual(search["result"]["matches"][0]["text"], "committed")
                for i,path in enumerate(["secret.txt","private.pem","../README.md",".git/config"]):
                    self.assertEqual(call("deny"+str(i),"git.read",{"sha":sha,"path":path}),{"error":"path_denied"})
                git("add","README.md")
                git("commit","-m","new head")
                new_sha=call("head2","git.head",{})["result"]["sha"]
                self.assertEqual(call("old","git.read",{"sha":sha,"path":"README.md"}),{"error":"base_changed"})
                history = call("log","git.log",{"sha":new_sha})
                self.assertEqual(len(history["result"]["commits"]), 2)
                diff = call("diff","git.diff",{"sha":new_sha,"base":sha,"path":"README.md"})
                self.assertIn("-committed", diff["result"]["diff"])
                self.assertIn("+dirty", diff["result"]["diff"])
            finally:
                gw.close()


    def test_git_plugin_larger_pages_and_explicit_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                subprocess.run(["git", "-C", tmp, *args], check=True, capture_output=True)
            git("init")
            git("config", "user.email", "test@example.invalid")
            git("config", "user.name", "Test")
            for i in range(20):
                (root / f"f{i:02d}.md").write_text("needle\n" * 15 + "x" * 3000, encoding="utf-8")
            git("add", ".")
            git("commit", "-m", "fixture")
            plugin = GitPlugin(root, ["*.md"])
            registry = Registry()
            plugin.register(registry)
            gw = Gateway(registry, ":memory:", "git-limits")
            try:
                def call(rid, tool, arguments):
                    return gw.handle(rid, encode({"op": "tools.call", "args": {"tool": tool, "arguments": arguments}}))
                sha = call("h", "git.head", {})["result"]["sha"]
                full_tree = call("t1", "git.tree", {"sha": sha})["result"]
                self.assertEqual(len(full_tree["paths"]), 20)
                self.assertIsNone(full_tree["next"])
                small_tree = call("t2", "git.tree", {"sha": sha, "limit": 5})["result"]
                self.assertEqual(len(small_tree["paths"]), 5)
                self.assertEqual(small_tree["next"], 5)
                read_default = call("r1", "git.read", {"sha": sha, "path": "f00.md"})["result"]
                self.assertGreater(len(read_default["text"]), 2000)
                self.assertIsNone(read_default["next"])
                read_small = call("r2", "git.read", {"sha": sha, "path": "f00.md", "limit": 100})["result"]
                self.assertEqual(len(read_small["text"]), 100)
                self.assertEqual(read_small["next"], 100)
                search_default = call("s1", "git.search", {"sha": sha, "query": "needle"})["result"]
                self.assertEqual(len(search_default["matches"]), 25)
                self.assertEqual(search_default["next"], 25)
                self.assertEqual(call("bad", "git.tree", {"sha": sha, "limit": 501}), {"error": "invalid_arguments"})
            finally:
                gw.close()


if __name__ == "__main__":
    unittest.main()
