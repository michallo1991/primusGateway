import hashlib
import json
import unittest

from primus_gateway.core import MAX_RESPONSE, MIN_RESPONSE, Gateway, Registry, encode


def call(tool, **arguments):
    return encode({"op": "tools.call", "args": {"tool": tool, "arguments": arguments}})


def page_op(request_id, part):
    return encode({"op": "response.page", "args": {"request_id": request_id, "part": part}})


class PagingTest(unittest.TestCase):
    def setUp(self):
        self.big = {"text": "ą\"\\\n" * 60000, "n": 7}  # heavy JSON escaping
        self.calls = []
        registry = Registry()
        registry.add("demo.big", lambda a: self.calls.append(a) or self.big, "big", {}, enabled=True, read_only=True)
        self.gateway = Gateway(registry, ":memory:", "test")
        self.addCleanup(self.gateway.close)

    def collect(self, first, request_id):
        page = first["result"]["paged"]
        data = page["data"]
        for part in range(2, page["parts"] + 1):
            reply = self.gateway.handle(f"p{part}", page_op(request_id, part))
            self.assertLessEqual(len(encode(reply).encode()), MAX_RESPONSE)
            data += reply["result"]["paged"]["data"]
        self.assertEqual(page["sha256"], hashlib.sha256(data.encode()).hexdigest())
        return json.loads(data)

    def test_large_result_is_paged_and_reassembles_exactly(self):
        first = self.gateway.handle("big1", call("demo.big"))
        self.assertLessEqual(len(encode(first).encode()), MAX_RESPONSE)
        self.assertGreater(first["result"]["paged"]["parts"], 1)
        self.assertEqual({"result": self.big}, self.collect(first, "big1"))

    def test_retry_replays_pages_without_running_the_tool_again(self):
        first = self.gateway.handle("big2", call("demo.big"))
        self.assertEqual(first, self.gateway.handle("big2", call("demo.big")))
        self.assertEqual(1, len(self.calls))

    def test_small_results_and_bad_pages(self):
        self.gateway.handle("big3", call("demo.big"))
        self.assertEqual({"error": "invalid_arguments"}, self.gateway.handle("x1", page_op("big3", 999)))
        self.assertEqual({"error": "unknown_request"}, self.gateway.handle("x2", page_op("nope", 1)))

    def test_page_tool_survives_a_restrictive_policy(self):
        registry = Registry(policy={"demo.big": "allow"})
        registry.add("demo.big", lambda a: self.big, "big", {}, enabled=True, read_only=True)
        gateway = Gateway(registry, ":memory:", "p")
        self.addCleanup(gateway.close)
        first = gateway.handle("b", call("demo.big"))
        self.assertIn("paged", first["result"])
        self.assertIn("result", gateway.handle("q", page_op("b", 2)))


class ResponseLimitTest(unittest.TestCase):
    def gateway(self, result, **options):
        registry = Registry()
        registry.add("demo.big", lambda a: result, "big", {}, enabled=True, read_only=True)
        gateway = Gateway(registry, ":memory:", "limit", **options)
        self.addCleanup(gateway.close)
        return gateway

    def test_raised_limit_returns_in_one_round_what_the_default_pages(self):
        result = {"text": "x" * 80000}
        self.assertIn("paged", self.gateway(result).handle("a", call("demo.big"))["result"])
        raised = self.gateway(result, max_response=100_000)
        self.assertEqual({"result": result}, raised.handle("a", call("demo.big")))

    def test_pages_grow_with_the_limit_and_stay_under_it(self):
        result = {"text": "\"\\" * 100000}  # every character doubles again inside data
        gateway = self.gateway(result, max_response=100_000)
        first = gateway.handle("a", call("demo.big"))
        page = first["result"]["paged"]
        data = page["data"]
        self.assertEqual(37500, len(data))
        for part in range(2, page["parts"] + 1):
            reply = gateway.handle(f"p{part}", page_op("a", part))
            self.assertLessEqual(len(encode(reply).encode()), 100_000)
            data += reply["result"]["paged"]["data"]
        self.assertEqual({"result": result}, json.loads(data))

    def test_invalid_limits_are_rejected(self):
        for value in (MIN_RESPONSE - 1, 1_000_001, 100_000.0, True):
            with self.assertRaises(ValueError):
                self.gateway({}, max_response=value)


class TransportPagingTest(unittest.TestCase):
    def setUp(self):
        from primus_gateway.rest import RestGateway
        registry = Registry()
        registry.add("demo.big", lambda a: {"t": "x" * 100000}, "big", {}, enabled=True, read_only=True)
        self.gateway = Gateway(registry, ":memory:", "t")
        self.addCleanup(self.gateway.close)
        meta = {"scopes": frozenset(("read",)), "campaign_id": None}
        self.rest = RestGateway(self.gateway, {"r": meta, "other": meta})
        self.headers = {"Authorization": "Bearer r"}

    def test_rest_and_mcp_serve_pages_with_a_read_only_token(self):
        headers = dict(self.headers, **{"Idempotency-Key": "big-rest"})
        status, first = self.rest.handle_request(
            "POST", "/api/v1/call", headers, b'{"tool":"demo.big","arguments":{}}')
        self.assertEqual(200, status)
        self.assertGreater(first["paged"]["parts"], 1)
        status, second = self.rest.handle_request(
            "POST", "/api/v1/call", self.headers,
            b'{"tool":"gateway.response_page","arguments":{"request_id":"big-rest","part":2}}')
        self.assertEqual(2, second["paged"]["part"])
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "gateway_response_page", "arguments": {"request_id": "big-rest", "part": 3}}}
        _, reply = self.rest.handle_request("POST", "/mcp", self.headers, json.dumps(message).encode())
        self.assertFalse(reply["result"]["isError"])
        self.assertEqual(3, reply["result"]["structuredContent"]["paged"]["part"])
        message = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        _, listing = self.rest.handle_request("POST", "/mcp", self.headers, json.dumps(message).encode())
        self.assertIn("gateway_response_page", [t["name"] for t in listing["result"]["tools"]])

    def test_receipt_requires_original_credential(self):
        from primus_gateway.rest import ApiError, RestGateway

        original = dict(self.headers, **{"Idempotency-Key": "owned"})
        request = b'{"tool":"demo.big","arguments":{}}'
        first = self.rest.handle_request("POST", "/api/v1/call", original, request)
        self.assertEqual(first, self.rest.handle_request("POST", "/api/v1/call", original, request))

        other = dict(original, Authorization="Bearer other")
        with self.assertRaises(ApiError) as conflict:
            self.rest.handle_request("POST", "/api/v1/call", other, request)
        self.assertEqual(conflict.exception.code, "request_id_conflict")

        page = b'{"tool":"gateway.response_page","arguments":{"request_id":"owned","part":2}}'
        reassigned = RestGateway(self.gateway, {"r": {"scopes": {"read"}, "campaign_id": "new"}})
        for adapter, headers in ((self.rest, other), (reassigned, original)):
            with self.subTest(headers=headers):
                with self.assertRaises(ApiError) as missing:
                    adapter.handle_request("POST", "/api/v1/call", {"Authorization": headers["Authorization"]}, page)
                self.assertEqual(missing.exception.code, "unknown_request")

        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "gateway_response_page", "arguments": {"request_id": "owned", "part": 2}}}
        _, reply = self.rest.handle_request("POST", "/mcp", {"Authorization": "Bearer other"}, encode(request))
        self.assertTrue(reply["result"]["isError"])

    def test_legacy_journal_receipt_has_no_http_owner(self):
        from primus_gateway.rest import ApiError

        self.gateway.handle("legacy", call("demo.big"))
        request = b'{"tool":"gateway.response_page","arguments":{"request_id":"legacy","part":2}}'
        with self.assertRaises(ApiError) as missing:
            self.rest.handle_request("POST", "/api/v1/call", self.headers, request)
        self.assertEqual(missing.exception.code, "unknown_request")
        self.assertIn("result", self.gateway.handle("local-page", page_op("legacy", 2)))


if __name__ == "__main__":
    unittest.main()
