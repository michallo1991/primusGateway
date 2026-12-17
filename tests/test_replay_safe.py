import unittest

from primus_gateway.core import Gateway, Registry, encode


def call(tool):
    return encode({"op": "tools.call", "args": {"tool": tool, "arguments": {}}})


class ReplaySafeTest(unittest.TestCase):
    def setUp(self):
        self.runs = []
        self.receipts = {}
        registry = Registry()

        def idempotent(arguments):  # stands in for a handler with its own durable receipt
            self.runs.append("idem")
            return self.receipts.setdefault("r", {"n": len(self.receipts) + 1})

        registry.add("demo.idem", idempotent, "idempotent", {}, enabled=True, writes_local=True, replay_safe=True)
        registry.add("demo.plain", lambda a: self.runs.append("plain") or {"ok": 1}, "plain", {},
                     enabled=True, writes_local=True)
        self.gateway = Gateway(registry, ":memory:", "t")
        self.addCleanup(self.gateway.close)

    def crash_after_reservation(self, rid, tool):
        import hashlib
        digest = hashlib.sha256(call(tool).encode()).hexdigest()
        with self.gateway.db:
            self.gateway.db.execute("INSERT INTO rpc VALUES (?,?,?,NULL)", ("t", rid, digest))

    def test_reserved_idempotent_tool_is_replayed_to_its_receipt(self):
        self.crash_after_reservation("k1", "demo.idem")
        self.assertEqual({"result": {"n": 1}}, self.gateway.handle("k1", call("demo.idem")))
        self.assertEqual({"result": {"n": 1}}, self.gateway.handle("k1", call("demo.idem")))  # now journaled
        self.assertEqual(["idem"], self.runs)

    def test_reserved_plain_tool_still_reports_outcome_unknown(self):
        self.crash_after_reservation("k2", "demo.plain")
        self.assertEqual({"error": "outcome_unknown"}, self.gateway.handle("k2", call("demo.plain")))
        self.assertEqual([], self.runs)

    def test_changed_body_is_still_a_conflict(self):
        self.crash_after_reservation("k3", "demo.idem")
        self.assertEqual({"error": "request_id_conflict"}, self.gateway.handle("k3", call("demo.plain")))

    def test_flag_must_be_boolean(self):
        with self.assertRaises(ValueError):
            Registry().add("demo.x", lambda a: a, "x", {}, enabled=True, read_only=True, replay_safe="yes")


if __name__ == "__main__":
    unittest.main()
