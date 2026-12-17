import unittest

from primus_gateway.core import Gateway, Registry, ToolError, encode
from primus_gateway.rest import ApiError, RestGateway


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

    def test_http_request_with_storage_failure_retries_under_same_key(self):
        attempts = 0

        def finish(arguments):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ToolError("storage_unavailable")
            return {"finished": True}

        self.gateway.registry.add("demo.finish", finish, "finish", {},
                                  enabled=True, writes_local=True, replay_safe=True)
        rest = RestGateway(self.gateway, {"writer": {"scopes": {"write"}}})
        headers = {"Authorization": "Bearer writer", "Idempotency-Key": "key"}
        body = b'{"tool":"demo.finish","arguments":{}}'
        with self.assertRaises(ApiError) as failed:
            rest.handle_request("POST", "/api/v1/call", headers, body)
        self.assertEqual((503, "retryable_storage_unavailable"), (failed.exception.status, failed.exception.code))
        with self.assertRaises(ApiError) as conflict:
            rest.handle_request("POST", "/api/v1/call", headers, b'{"tool":"demo.plain","arguments":{}}')
        self.assertEqual(conflict.exception.code, "request_id_conflict")
        for _ in range(2):
            self.assertEqual((200, {"finished": True}), rest.handle_request("POST", "/api/v1/call", headers, body))
        self.assertEqual(attempts, 2)

    def test_other_tools_keep_the_result_of_a_storage_failure(self):
        def fail(arguments):
            self.runs.append("storage")
            raise OSError("storage")

        self.gateway.registry.add("demo.fail", fail, "fail", {}, enabled=True, writes_local=True)
        for _ in range(2):
            self.assertEqual({"error": "tool_failed"}, self.gateway.handle("fail", call("demo.fail")))
        self.assertEqual(self.runs, ["storage"])


if __name__ == "__main__":
    unittest.main()
