import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from primus_gateway.core import Gateway, Registry, encode
from primus_gateway.git_plugin import GitPlugin
from primus_gateway.google_docs import poll, document_id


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
        self.assertEqual(gw.handle("list", '{"op":"tools.list"}'), {"result":{"tools":["demo.echo"]}})
        raw = encode({"op":"tools.call","args":{"tool":"demo.echo","arguments":{"value":1}}})
        self.assertEqual(gw.handle("a",raw), gw.handle("a",raw))
        self.assertEqual(len(self.calls),1)
        self.assertEqual(gw.handle("a",'{"op":"system.ping"}'), {"error":"request_id_conflict"})
        raw = encode({"op":"tools.call","args":{"tool":"demo.write","arguments":{}}})
        self.assertEqual(gw.handle("b",raw), {"error":"tool_unavailable"})
        description = gw.handle("describe", encode({"op": "tools.describe", "args": {"tool": "demo.echo"}}))
        self.assertEqual(description["result"]["name"], "demo.echo")

    def test_duplicate_and_invalid(self):
        self.assertEqual(self.gateway.handle("a",'{"op":"system.ping","op":"tools.list"}'), {"error":"invalid_request"})
        body = 'REQUEST-x: {"op":"system.ping"}\nREQUEST-x: {"op":"tools.list"}'
        self.assertIn("request_id_conflict", self.gateway.responses(body)[0])
        self.assertEqual(self.gateway.responses(body+"\nRESPONSE-x: {}"), [])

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

    def test_invalid_input_is_bounded(self):
        self.assertEqual(self.gateway.handle(None, "{}"), {"error": "invalid_request"})
        self.assertEqual(self.gateway.handle("large", " " * 16001), {"error": "request_too_large"})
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
                self.assertEqual(call("old","git.read",{"sha":sha,"path":"README.md"}),{"error":"base_changed"})
            finally:
                gw.close()


if __name__ == "__main__":
    unittest.main()
