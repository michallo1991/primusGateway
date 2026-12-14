import unittest

from primus_gateway.core import Registry, Gateway, encode
from primus_gateway.policy import parse_policy


class ToolPolicyTest(unittest.TestCase):
    def make_gateway(self, policy, approve=None):
        calls = []
        registry = Registry(policy=policy, approve=approve)
        for name, enabled, read_only in [
            ("demo.read", True, True), ("demo.review", True, True),
            ("demo.secret", True, True), ("demo.disabled", False, True),
            ("demo.write", True, False),
        ]:
            registry.add(name, lambda args, name=name: calls.append((name, args)) or args,
                         name, {"type": "object", "properties": {"value": {"type": "integer"}},
                                "required": ["value"], "additionalProperties": False},
                         enabled=enabled, read_only=read_only)
        gw = Gateway(registry, ":memory:", "policy")
        self.addCleanup(gw.close)
        return gw, calls

    def request(self, gw, rid, tool, arguments=None):
        return gw.handle(rid, encode({"op": "tools.call", "args": {
            "tool": tool, "arguments": {"value": 1} if arguments is None else arguments}}))

    def test_explicit_policy_only_restricts_enabled_readonly_tools(self):
        gw, calls = self.make_gateway({"demo.read": "allow", "demo.review": "ask",
            "demo.secret": "deny", "demo.disabled": "allow", "demo.write": "allow"})
        names = gw.handle("list", encode({"op": "tools.list"}))["result"]["tools"]
        self.assertEqual(names, ["demo.read", "demo.review"])
        self.assertEqual(gw.handle("caps", encode({"op": "system.capabilities"}))["result"]["tool_count"], 2)
        for name in ("demo.secret", "demo.disabled", "demo.write", "demo.unknown"):
            self.assertEqual(self.request(gw, name.replace(".", "-"), name), {"error": "tool_unavailable"})
        description = gw.handle("describe", encode({"op": "tools.describe", "args": {"tool": "demo.review"}}))
        self.assertEqual(description["result"]["permission"], "ask")
        self.assertEqual(self.request(gw, "ask", "demo.review"), {"error": "approval_required"})
        self.assertEqual(self.request(gw, "read", "demo.read"), {"result": {"value": 1}})
        self.assertEqual(calls, [("demo.read", {"value": 1})])

    def test_approval_is_once_and_replay_does_not_prompt(self):
        reviews = []
        def approve(tool, args):
            reviews.append((tool, dict(args)))
            args["value"] = 100  # confirmation callback cannot alter invocation
            return len(reviews) == 1
        gw, calls = self.make_gateway({"demo.review": "ask"}, approve)
        self.assertEqual(self.request(gw, "bad", "demo.review", {}), {"error": "invalid_arguments"})
        self.assertEqual(reviews, [])
        first = self.request(gw, "first", "demo.review")
        self.assertEqual(first, {"result": {"value": 1}})
        self.assertEqual(self.request(gw, "first", "demo.review"), first)
        self.assertEqual(self.request(gw, "second", "demo.review"), {"error": "approval_denied"})
        self.assertEqual(self.request(gw, "second", "demo.review"), {"error": "approval_denied"})
        self.assertEqual(len(reviews), 2)
        self.assertEqual(calls, [("demo.review", {"value": 1})])
        self.assertEqual(self.request(gw, "first", "demo.review", {"value": 2}), {"error": "request_id_conflict"})

    def test_batch_and_callback_failure_fail_closed(self):
        def broken(*args):
            raise RuntimeError("no local display")
        gw, calls = self.make_gateway({"demo.review": "ask", "demo.read": "allow"}, broken)
        result = gw.handle("batch", encode({"op": "tools.batch", "args": {"calls": [
            {"tool": "demo.review", "arguments": {"value": 1}},
            {"tool": "demo.secret", "arguments": {"value": 1}},
            {"tool": "demo.read", "arguments": {"value": 2}},
        ]}}))
        self.assertEqual(result["result"]["results"], [{"error": "approval_denied"},
            {"error": "tool_unavailable"}, {"result": {"value": 2}}])
        self.assertEqual(calls, [("demo.read", {"value": 2})])

    def test_empty_policy_denies_all_and_invalid_config_rejected(self):
        gw, calls = self.make_gateway({})
        self.assertEqual(gw.handle("list", encode({"op": "tools.list"}))["result"]["total"], 0)
        self.assertEqual(self.request(gw, "read", "demo.read"), {"error": "tool_unavailable"})
        self.assertEqual(calls, [])
        for raw in ('null', '[]', '{"demo.read":"write"}', '{"*":"allow"}',
                    '{"demo.read":"deny","demo.read":"allow"}'):
            with self.assertRaises(ValueError):
                parse_policy(raw)
        self.assertEqual(parse_policy('{"demo.read":"allow"}'), {"demo.read": "allow"})


if __name__ == "__main__":
    unittest.main()
