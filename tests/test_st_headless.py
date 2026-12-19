"""Headless SillyTavern engine and MCP endpoint tests (synthetic data only)."""
import json
import tempfile
import unittest
from pathlib import Path

from primus_gateway.core import Gateway, Registry
from primus_gateway.rest import RestGateway, generate_token
from primus_gateway.st_headless import SillyTavernHeadless, normalize_entries, scan

CARD = {"spec": "chara_card_v2", "data": {
    "name": "Mira", "description": "{{char}} is a ferry captain.", "first_mes": "Hello, {{user}}.",
    "post_history_instructions": "Stay in character.",
    "character_book": {"entries": [
        {"id": 1, "keys": ["harbor"], "content": "The harbor has three piers.", "enabled": True,
         "insertion_order": 10},
        {"id": 2, "keys": ["pier"], "content": "Pier two is cursed.", "enabled": True,
         "insertion_order": 20},
        {"id": 3, "keys": [], "constant": True, "content": "It is always raining.", "enabled": True,
         "insertion_order": 5},
        {"id": 4, "keys": ["gold"], "secondary_keys": ["thief"], "selective": True,
         "extensions": {"selectiveLogic": 2}, "content": "Gold is scarce.", "enabled": True},
        {"id": 5, "keys": ["secret"], "content": "off", "enabled": False}]}}}
LOREBOOK = {"entries": {"0": {"uid": 0, "key": ["/dr[a-z]+n/i"], "content": "Dragons sleep.",
                              "order": 50, "position": 4, "depth": 1, "disable": False}}}


def make_library(root):
    for kind, name, value in (("cards", "Mira", CARD), ("lorebooks", "extra", LOREBOOK),
                              ("personas", "val", {"name": "Val", "description": "A smuggler."})):
        (root / kind).mkdir()
        (root / kind / (name + ".json")).write_text(json.dumps(value), encoding="utf-8")


class Headless(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        make_library(Path(self.tmp.name))
        self.registry = Registry()
        SillyTavernHeadless(self.tmp.name).register(self.registry)

    def call(self, tool, **arguments):
        return self.registry.call("tools.call", {"tool": tool, "arguments": arguments})

    def test_library_and_card(self):
        self.assertEqual(self.call("st.library")["cards"], ["Mira"])
        info = self.call("st.card", card="Mira")
        self.assertEqual((info["name"], info["lore_entries"]), ("Mira", 4))

    def test_activation_recursion_constant_and_disabled(self):
        out = self.call("st.assemble", card="Mira", persona="val",
                        history=[{"role": "user", "content": "We reach the harbor."}])
        ids = [e["id"] for e in out["activated"]]
        self.assertEqual(sorted(ids), [1, 2, 3])  # 2 via recursion, 5 disabled
        self.assertIn("It is always raining.", out["system"])
        self.assertIn("Val (persona)", out["system"])
        self.assertIn("Mira is a ferry captain.", out["system"])
        self.assertEqual(out["post_history"], "Stay in character.")
        self.assertIsNone(out["first_message"])

    def test_no_recursion_flag_and_greeting(self):
        out = self.call("st.assemble", card="Mira", user_name="Val", recursive=False,
                        history=[])
        self.assertEqual(out["first_message"], "Hello, Val.")
        out = self.call("st.assemble", card="Mira", recursive=False,
                        history=[{"role": "user", "content": "harbor"}])
        self.assertEqual(sorted(e["id"] for e in out["activated"]), [1, 3])

    def test_selective_not_any_and_regex_and_depth_injection(self):
        out = self.call("st.assemble", card="Mira", lorebooks=["extra"],
                        history=[{"role": "user", "content": "gold and a Dragon"},
                                 {"role": "assistant", "content": "ok"}])
        ids = {(e["book"], e["id"]) for e in out["activated"]}
        self.assertIn(("card", 4), ids)
        self.assertIn(("extra", 0), ids)
        self.assertEqual(out["history"][1]["content"], "Dragons sleep.")
        thief = self.call("st.lore", card="Mira", text="gold from a thief")
        self.assertNotIn(4, [e["id"] for e in thief["entries"]])

    def test_budget_keeps_higher_order(self):
        entries = normalize_entries({"entries": [
            {"keys": ["a"], "content": "x" * 10, "insertion_order": 1},
            {"keys": ["a"], "content": "y" * 10, "insertion_order": 9}]}, "b")
        kept, dropped = scan(entries, [{"role": "user", "content": "a"}], max_chars=12)
        self.assertEqual([e["content"][0] for e in kept], ["y"])
        self.assertEqual(len(dropped), 1)

    def test_history_trimmed_by_chars(self):
        history = [{"role": "user", "content": "m%03d " % i + "z" * 995} for i in range(10)]
        out = self.call("st.assemble", card="Mira", history=history, max_history_chars=3000)
        self.assertTrue(out["stats"]["truncated"])
        self.assertTrue(out["history"][-1]["content"].startswith("m009"))

    def test_clipping_and_entry_paging(self):
        big = {"data": dict(CARD["data"], character_book={"entries": [
            {"id": 9, "keys": [], "constant": True, "content": "L" * 20000, "enabled": True}]})}
        (Path(self.tmp.name) / "cards" / "Big.json").write_text(json.dumps(big), encoding="utf-8")
        out = self.call("st.assemble", card="Big", history=[], max_entry_chars=1000)
        self.assertTrue(out["activated"][0]["clipped"])
        self.assertLess(out["stats"]["system_chars"], 3000)
        page = self.call("st.entry", card="Big", id=9, offset=8000)
        self.assertEqual((page["total_chars"], len(page["text"]), page["next"]), (20000, 8000, 16000))
        self.assertIsNone(self.call("st.entry", card="Big", id=9, offset=16000)["next"])
        tight = self.call("st.assemble", card="Big", history=[], max_entry_chars=0, max_lore_chars=5000)
        self.assertEqual(len(tight["dropped_for_budget"]), 1)

    def test_path_traversal_and_missing(self):
        from primus_gateway.core import ToolError
        for bad in ("../x", "a/b", ".hidden"):
            with self.assertRaises(ToolError):
                self.call("st.card", card=bad)
        with self.assertRaises(ToolError):
            self.call("st.card", card="Nope")

    def test_dice(self):
        out = self.call("st.roll", formula="3d6+2")
        self.assertEqual(out["total"], sum(out["dice"]) + 2)
        pool = self.call("st.roll", pool=6, difficulty=7)
        self.assertEqual(len(pool["dice"]), 6)
        self.assertIn(pool["outcome"], ("success", "failure", "botch"))


class Chats(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        make_library(Path(self.tmp.name))

    def registry(self, chats):
        registry = Registry()
        SillyTavernHeadless(self.tmp.name, chats=chats).register(registry)
        return registry

    @staticmethod
    def call(registry, tool, **arguments):
        return registry.call("tools.call", {"tool": tool, "arguments": arguments})

    def test_writes_off_by_default(self):
        registry = self.registry(False)
        self.assertFalse(registry.visible("st.chat.append"))
        self.assertFalse(registry.visible("st.chat.open"))
        self.assertTrue(registry.visible("st.chat.list"))

    def test_open_append_assemble_roundtrip_and_st_format(self):
        r = self.registry(True)
        opened = self.call(r, "st.chat.open", chat="run1", card="Mira", user_name="Val")
        self.assertEqual((opened["created"], opened["count"]), (True, 0))
        self.assertFalse(self.call(r, "st.chat.open", chat="run1", card="Mira")["created"])
        done = self.call(r, "st.chat.append", chat="run1", expected_count=0, messages=[
            {"role": "user", "content": "We reach the harbor."},
            {"role": "assistant", "content": "Rain hammers the pier."}])
        self.assertEqual(done["count"], 2)
        out = self.call(r, "st.assemble", card="Mira", chat="run1")
        self.assertEqual([m["role"] for m in out["history"]], ["user", "assistant"])
        self.assertIn(1, [e["id"] for e in out["activated"]])
        lines = (Path(self.tmp.name) / "chats" / "run1.jsonl").read_text(encoding="utf-8").splitlines()
        header, first, second = [json.loads(x) for x in lines]
        self.assertIn("chat_metadata", header)
        self.assertEqual((first["name"], first["is_user"], first["mes"]), ("Val", True, "We reach the harbor."))
        self.assertEqual((second["name"], second["is_user"]), ("Mira", False))
        page = self.call(r, "st.chat.read", chat="run1", offset=1, limit=5)
        self.assertEqual((page["count"], len(page["messages"]), page["next"]), (2, 1, None))

    def test_chat_player_name_feeds_user_macro_unless_overridden(self):
        r = self.registry(True)
        self.call(r, "st.chat.open", chat="named", card="Mira", user_name="Val")
        self.assertEqual(self.call(r, "st.assemble", card="Mira", chat="named")["first_message"],
                         "Hello, Val.")
        explicit = self.call(r, "st.assemble", card="Mira", chat="named", user_name="Zed")
        self.assertEqual(explicit["first_message"], "Hello, Zed.")

    def test_retry_cannot_duplicate_and_validation(self):
        from primus_gateway.core import ToolError
        r = self.registry(True)
        self.call(r, "st.chat.open", chat="run2", card="Mira")
        msg = [{"role": "user", "content": "hi"}]
        self.call(r, "st.chat.append", chat="run2", expected_count=0, messages=msg)
        with self.assertRaises(ToolError) as ctx:
            self.call(r, "st.chat.append", chat="run2", expected_count=0, messages=msg)
        self.assertEqual(ctx.exception.code, "count_mismatch")
        for bad in ({"chat": "../x", "expected_count": 0, "messages": msg},
                    {"chat": "missing", "expected_count": 0, "messages": msg}):
            with self.assertRaises(ToolError):
                self.call(r, "st.chat.append", **bad)
        with self.assertRaises(ToolError):
            self.call(r, "st.assemble", card="Mira")  # neither history nor chat
        with self.assertRaises(ToolError):
            self.call(r, "st.assemble", card="Mira", chat="run2", history=[])

    def test_read_scope_cannot_write_over_mcp(self):
        from primus_gateway.rest import ApiError
        registry = self.registry(True)
        read, rmeta = generate_token(scopes=("read",))
        write, wmeta = generate_token(scopes=("read", "write"))
        gateway = Gateway(registry, ":memory:", "chat-test")
        self.addCleanup(gateway.close)
        rest = RestGateway(gateway, {read: rmeta, write: wmeta})

        def rpc(token, name, arguments):
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": name, "arguments": arguments}}
            return rest.handle_request("POST", "/mcp", {"Authorization": "Bearer " + token},
                                       json.dumps(body).encode())

        args = {"chat": "run3", "card": "Mira"}
        with self.assertRaises(ApiError) as ctx:
            rpc(read, "st_chat_open", args)
        self.assertEqual(ctx.exception.status, 403)
        _, ok = rpc(write, "st_chat_open", args)
        self.assertFalse(ok["result"]["isError"])
        _, listing = rest.handle_request("POST", "/mcp", {"Authorization": "Bearer " + write},
                                         json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode())
        flags = {t["name"]: t["annotations"]["readOnlyHint"] for t in listing["result"]["tools"]}
        self.assertFalse(flags["st_chat_append"])
        self.assertTrue(flags["st_assemble"])


class McpEndpoint(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        make_library(Path(self.tmp.name))
        registry = Registry()
        SillyTavernHeadless(self.tmp.name).register(registry)
        self.token, meta = generate_token(scopes=("read",))
        gateway = Gateway(registry, ":memory:", "mcp-test")
        self.addCleanup(gateway.close)
        self.rest = RestGateway(gateway, {self.token: meta})
        self.headers = {"Authorization": "Bearer " + self.token}

    def rpc(self, method, params=None, ident=1, headers=None, path="/mcp"):
        body = {"jsonrpc": "2.0", "method": method}
        if ident is not None:
            body["id"] = ident
        if params is not None:
            body["params"] = params
        return self.rest.handle_request("POST", path, self.headers if headers is None else headers, json.dumps(body).encode())

    def test_handshake_list_and_call(self):
        status, init = self.rpc("initialize", {"protocolVersion": "2025-03-26"})
        self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(self.rpc("notifications/initialized", ident=None), (202, None))
        _, listing = self.rpc("tools/list")
        names = {t["name"] for t in listing["result"]["tools"]}
        self.assertIn("st_assemble", names)
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in listing["result"]["tools"]))
        _, called = self.rpc("tools/call", {"name": "st_assemble", "arguments": {
            "card": "Mira", "history": [{"role": "user", "content": "harbor"}]}})
        self.assertFalse(called["result"]["isError"])
        self.assertEqual(called["result"]["structuredContent"]["character"], "Mira")

    def test_errors_and_auth(self):
        _, bad = self.rpc("tools/call", {"name": "st_nope", "arguments": {}})
        self.assertEqual(bad["error"]["code"], -32602)
        _, missing = self.rpc("tools/call", {"name": "st_card", "arguments": {"card": "Nope"}})
        self.assertTrue(missing["result"]["isError"])
        _, unknown = self.rpc("resources/list")
        self.assertEqual(unknown["error"]["code"], -32601)
        from primus_gateway.rest import ApiError
        with self.assertRaises(ApiError) as ctx:
            self.rpc("tools/list", headers={})
        self.assertEqual(ctx.exception.status, 401)
        with self.assertRaises(ApiError):
            self.rest.handle_request("GET", "/mcp", self.headers, b"")

    def test_secret_url_form(self):
        status, listing = self.rpc("tools/list", headers={}, path="/mcp/t/" + self.token)
        self.assertEqual(status, 200)
        from primus_gateway.rest import ApiError
        with self.assertRaises(ApiError):
            self.rpc("tools/list", headers={}, path="/mcp/t/wrong")


if __name__ == "__main__":
    unittest.main()
