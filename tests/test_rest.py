"""REST adapter tests: auth, scopes, journal idempotency, size caps, live HTTP."""
import http.client
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from primus_gateway.core import MAX_REQUEST, Gateway, Registry, ToolError
from primus_gateway.rest import (
    MAX_BATCH_CALLS,
    ApiError,
    RestGateway,
    create_server,
    generate_token,
    load_tokens,
)
from primus_gateway.storage import ensure_private_directory


def make_gateway(policy=None):
    calls = []

    def echo(arguments):
        calls.append(arguments)
        return {"echo": arguments.get("value")}

    registry = Registry(policy=policy)
    registry.add("demo.echo", echo, "echo a value", {"type": "object",
                 "properties": {"value": {"type": "integer"}},
                 "required": ["value"], "additionalProperties": False},
                 enabled=True, read_only=True)
    registry.add("demo.mutate", echo, "mutate a value", {"type": "object",
                 "properties": {"value": {"type": "integer"}},
                 "required": ["value"], "additionalProperties": False},
                 enabled=True, read_only=False)
    gateway = Gateway(registry, ":memory:", "rest-test")
    return gateway, calls


class HandleRequestTest(unittest.TestCase):
    def setUp(self):
        self.gateway, self.calls = make_gateway()
        self.addCleanup(self.gateway.close)
        self.tokens = {
            "read-token": {"scopes": frozenset(("read",)), "campaign_id": None},
            "write-token": {"scopes": frozenset(("read", "write")), "campaign_id": None},
            "write-only": {"scopes": frozenset(("write",)), "campaign_id": None},
        }
        self.rest = RestGateway(self.gateway, self.tokens)

    def call(self, tool, arguments=None, *, token="write-token", key=None, extra=None):
        body = json.dumps({"tool": tool,
                           "arguments": {"value": 1} if arguments is None else arguments})
        headers = {"Authorization": "Bearer " + token}
        if key is not None:
            headers["Idempotency-Key"] = key
        if extra:
            headers.update(extra)
        return self.rest.handle_request("POST", "/api/v1/call", headers, body.encode())

    def test_health_and_openapi_are_public(self):
        status, payload = self.rest.handle_request("GET", "/api/v1/health", {}, b"")
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "healthy")
        status, doc = self.rest.handle_request("GET", "/api/v1/openapi.json", {}, b"")
        self.assertEqual(status, 200)
        self.assertEqual(doc["openapi"], "3.0.3")
        self.assertIn("/api/v1/call", doc["paths"])
        self.assertIn("demo.echo", doc["components"]["schemas"]["tools"])
        self.assertTrue(doc["components"]["schemas"]["tools"]["demo.echo"]["readOnly"])
        self.assertFalse(doc["components"]["schemas"]["tools"]["demo.mutate"]["readOnly"])

    def test_missing_or_invalid_token_is_unauthorized(self):
        with self.assertRaises(ApiError) as caught:
            self.call("demo.echo", token="")
        self.assertEqual((caught.exception.status, caught.exception.code), (401, "unauthorized"))
        headers = {"Authorization": "Bearer not-a-token"}
        with self.assertRaises(ApiError) as caught:
            self.rest.handle_request("POST", "/api/v1/call", headers, b'{"tool":"demo.echo","arguments":{"value":1}}')
        self.assertEqual((caught.exception.status, caught.exception.code), (401, "unauthorized"))
        with self.assertRaises(ApiError):
            self.rest.handle_request("GET", "/api/v1/tools", {}, b"")

    def test_tools_list_requires_read_scope(self):
        status, payload = self.rest.handle_request(
            "GET", "/api/v1/tools?limit=10", {"Authorization": "Bearer read-token"}, b"")
        self.assertEqual(status, 200)
        self.assertEqual(payload["tools"], ["demo.echo"])
        with self.assertRaises(ApiError) as caught:
            self.rest.handle_request("GET", "/api/v1/tools",
                                     {"Authorization": "Bearer write-only"}, b"")
        self.assertEqual((caught.exception.status, caught.exception.code), (403, "forbidden"))
        with self.assertRaises(ApiError) as caught:
            self.rest.handle_request("GET", "/api/v1/tools?offset=abc",
                                     {"Authorization": "Bearer read-token"}, b"")
        self.assertEqual((caught.exception.status, caught.exception.code), (400, "invalid_request"))

    def test_scope_model(self):
        self.assertEqual(self.call("demo.echo", {"value": 7}, token="read-token")[1], {"echo": 7})
        self.assertEqual(self.calls, [{"value": 7}])
        # A read-only token may not invoke tools that are not read-only.
        with self.assertRaises(ApiError) as caught:
            self.call("demo.mutate", token="read-token")
        self.assertEqual((caught.exception.status, caught.exception.code), (403, "forbidden"))
        # Write-scoped tokens reach the journal; demo.mutate is not exposed, so 404.
        with self.assertRaises(ApiError) as caught:
            self.call("demo.mutate", token="write-only")
        self.assertEqual((caught.exception.status, caught.exception.code), (404, "tool_unavailable"))
        # Unknown tools also require the write scope.
        with self.assertRaises(ApiError) as caught:
            self.call("demo.unknown", token="read-token")
        self.assertEqual((caught.exception.status, caught.exception.code), (403, "forbidden"))
        with self.assertRaises(ApiError) as caught:
            self.call("demo.unknown", token="write-only")
        self.assertEqual((caught.exception.status, caught.exception.code), (404, "tool_unavailable"))
        self.assertEqual(self.calls, [{"value": 7}])

    def test_idempotent_replay_and_conflict(self):
        first = self.call("demo.echo", {"value": 5}, key="req-1")
        self.assertEqual(first[1], {"echo": 5})
        replay = self.call("demo.echo", {"value": 5}, key="req-1")
        self.assertEqual(replay, first)
        self.assertEqual(self.calls, [{"value": 5}])  # executed exactly once
        with self.assertRaises(ApiError) as caught:
            self.call("demo.echo", {"value": 6}, key="req-1")
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "request_id_conflict"))
        with self.assertRaises(ApiError) as caught:
            self.call("demo.echo", key="bad key!")
        self.assertEqual((caught.exception.status, caught.exception.code), (400, "invalid_request"))

    def test_missing_idempotency_key_generates_one(self):
        self.assertEqual(self.call("demo.echo", {"value": 1})[1], {"echo": 1})
        self.assertEqual(self.call("demo.echo", {"value": 1})[1], {"echo": 1})
        self.assertEqual(len(self.calls), 2)

    def test_malformed_bodies_are_rejected(self):
        headers = {"Authorization": "Bearer write-token"}
        for body in (b"not json", b"[]", b'{"tool":"demo.echo"}',
                     b'{"tool":"demo.echo","arguments":{},"extra":1}',
                     b'{"tool":5,"arguments":{}}', b"\xff\xfe"):
            with self.assertRaises(ApiError) as caught:
                self.rest.handle_request("POST", "/api/v1/call", headers, body)
            self.assertEqual(caught.exception.status, 400)
            self.assertEqual(caught.exception.code, "invalid_request")

    def test_oversized_body_is_rejected_before_journal(self):
        headers = {"Authorization": "Bearer write-token", "Idempotency-Key": "big-1"}
        body = json.dumps({"tool": "demo.echo", "arguments": {"value": 1,
                         "pad": "x" * (MAX_REQUEST + 1)}}).encode()
        with self.assertRaises(ApiError) as caught:
            self.rest.handle_request("POST", "/api/v1/call", headers, body)
        self.assertEqual((caught.exception.status, caught.exception.code), (413, "request_too_large"))
        # Nothing was journaled: the same id with a small body still works.
        self.assertEqual(self.call("demo.echo", {"value": 2}, key="big-1")[1], {"echo": 2})

    def test_invalid_arguments_map_to_422(self):
        with self.assertRaises(ApiError) as caught:
            self.call("demo.echo", {})
        self.assertEqual((caught.exception.status, caught.exception.code), (422, "invalid_arguments"))

    def test_tool_errors_caused_by_the_caller_map_to_4xx(self):
        def failing(code):
            def handler(arguments):
                raise ToolError(code)
            return handler

        registry = Registry()
        expected = {"path_denied": 403, "not_found": 404, "base_changed": 409,
                    "count_mismatch": 409, "file_too_large": 422, "git_failed": 500}
        for code in expected:
            registry.add("demo." + code, failing(code), code, {"type": "object"},
                         enabled=True, read_only=True)
        gateway = Gateway(registry, ":memory:", "rest-status-test")
        self.addCleanup(gateway.close)
        rest = RestGateway(gateway, self.tokens)
        for code, status in expected.items():
            body = json.dumps({"tool": "demo." + code, "arguments": {}}).encode()
            with self.assertRaises(ApiError) as caught:
                rest.handle_request("POST", "/api/v1/call",
                                    {"Authorization": "Bearer read-token"}, body)
            self.assertEqual((caught.exception.status, caught.exception.code), (status, code))

    def test_batch_checks_all_scopes_before_journalling(self):
        headers = {"Authorization": "Bearer read-token"}
        body = json.dumps({"calls": [
            {"tool": "demo.echo", "arguments": {"value": 1}},
            {"tool": "demo.mutate", "arguments": {"value": 2}},
        ]}).encode()
        with self.assertRaises(ApiError) as caught:
            self.rest.handle_request("POST", "/api/v1/batch", headers, body)
        self.assertEqual((caught.exception.status, caught.exception.code), (403, "forbidden"))
        self.assertEqual(self.calls, [])  # nothing executed

    def test_batch_reports_per_call_results(self):
        headers = {"Authorization": "Bearer write-token", "Idempotency-Key": "batch-1"}
        body = json.dumps({"calls": [
            {"tool": "demo.echo", "arguments": {"value": 3}},
            {"tool": "demo.echo", "arguments": {}},
        ]}).encode()
        status, payload = self.rest.handle_request("POST", "/api/v1/batch", headers, body)
        self.assertEqual(status, 200)
        self.assertEqual(payload["results"], [{"result": {"echo": 3}},
                                              {"error": "invalid_arguments"}])
        replay = self.rest.handle_request("POST", "/api/v1/batch", headers, body)
        self.assertEqual(replay, (status, payload))

    def test_batch_size_and_shape_limits(self):
        headers = {"Authorization": "Bearer write-token"}
        too_many = json.dumps({"calls": [{"tool": "demo.echo", "arguments": {"value": i}}
                                         for i in range(MAX_BATCH_CALLS + 1)]}).encode()
        with self.assertRaises(ApiError) as caught:
            self.rest.handle_request("POST", "/api/v1/batch", headers, too_many)
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(ApiError) as caught:
            self.rest.handle_request("POST", "/api/v1/batch", headers, b'{"calls":[]}')
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(ApiError) as caught:
            self.rest.handle_request("POST", "/api/v1/batch", headers,
                                     b'{"calls":[{"tool":"demo.echo"}]}')
        self.assertEqual(caught.exception.status, 400)

    def test_method_and_endpoint_rules(self):
        headers = {"Authorization": "Bearer read-token"}
        with self.assertRaises(ApiError) as caught:
            self.rest.handle_request("GET", "/api/v1/call", headers, b"")
        self.assertEqual((caught.exception.status, caught.exception.code), (405, "method_not_allowed"))
        with self.assertRaises(ApiError) as caught:
            self.rest.handle_request("POST", "/api/v1/tools", headers, b"")
        self.assertEqual((caught.exception.status, caught.exception.code), (405, "method_not_allowed"))
        with self.assertRaises(ApiError) as caught:
            self.rest.handle_request("GET", "/api/v1/secret", headers, b"")
        self.assertEqual((caught.exception.status, caught.exception.code), (404, "not_found"))

    def test_reject_non_gateway_and_empty_tokens(self):
        with self.assertRaises(ValueError):
            RestGateway(object(), self.tokens)
        with self.assertRaises(ValueError):
            RestGateway(self.gateway, {})


class TokenFileTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, True)

    def write(self, entries):
        ensure_private_directory(self.directory)
        path = self.directory / "tokens.json"
        path.write_text(json.dumps(entries), encoding="utf-8")
        return path

    def test_load_valid_file_with_defaults(self):
        token, meta = generate_token(scopes=("read", "write"), campaign_id="camp-1")
        path = self.write([{"token": token, "scopes": meta["scopes"],
                           "campaign_id": meta["campaign_id"]},
                          {"token": "second-token"}])
        tokens = load_tokens(path)
        self.assertEqual(tokens[token]["scopes"], frozenset(("read", "write")))
        self.assertEqual(tokens[token]["campaign_id"], "camp-1")
        self.assertEqual(tokens["second-token"]["scopes"], frozenset(("read",)))
        self.assertIsNone(tokens["second-token"]["campaign_id"])

    def test_reject_invalid_files(self):
        good = {"token": "tok-1", "scopes": ["read"]}
        for entries in ([], [good] * 65, [good, {"token": "tok-1"}],
                        [dict(good, scopes=[])], [dict(good, scopes=["read", "admin"])],
                        [dict(good, scopes="read")], [dict(good, unknown=1)],
                        [{"scopes": ["read"]}], [dict(good, token="")],
                        [dict(good, token="t" * 257)],
                        [dict(good, campaign_id=5)], [dict(good, campaign_id="c" * 201)]):
            with self.assertRaises(ValueError):
                load_tokens(self.write(entries))
        with self.assertRaises(ValueError):
            load_tokens(self.write({"token": "tok-1"}))  # not a list
        oversized = self.directory / "big.json"
        oversized.write_text('[' + '"x"' * 21000 + ']')  # well past the 64 KB cap
        with self.assertRaises(ValueError):
            load_tokens(oversized)

    def test_generate_token_rejects_bad_scopes(self):
        for scopes in ((), ("read", "admin"), ("Read",)):
            with self.assertRaises(ValueError):
                generate_token(scopes=scopes)
        token, meta = generate_token()
        self.assertGreaterEqual(len(token), 32)
        self.assertEqual(meta["scopes"], ["read"])
        self.assertIsNone(meta["campaign_id"])


class LiveServerTest(unittest.TestCase):
    def setUp(self):
        self.gateway, self.calls = make_gateway()
        self.addCleanup(self.gateway.close)
        self.server = create_server(self.gateway, {"live-token": {
            "scopes": frozenset(("read",)), "campaign_id": None}},
            host="127.0.0.1", port=0, log=lambda line: None)
        self.addCleanup(self.server.server_close)
        self.port = self.server.server_address[1]

    def request(self, method, path, headers=None, body=None):
        # Drive the server on this thread: the journal connection belongs to it.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            self.server.handle_request()  # processes exactly one request
            response = conn.getresponse()
            payload = json.loads(response.read())
            return response.status, payload
        finally:
            conn.close()

    def test_live_round_trip(self):
        self.assertEqual(self.request("GET", "/api/v1/health")[1]["status"], "healthy")
        status, payload = self.request("POST", "/api/v1/call",
                                       {"Authorization": "Bearer live-token",
                                        "Idempotency-Key": "live-1"},
                                       body=json.dumps({"tool": "demo.echo",
                                                        "arguments": {"value": 9}}))
        self.assertEqual((status, payload), (200, {"echo": 9}))
        self.assertEqual(self.calls, [{"value": 9}])
        # Replay with the same key returns the journaled answer, not a new call.
        status, payload = self.request("POST", "/api/v1/call",
                                       {"Authorization": "Bearer live-token",
                                        "Idempotency-Key": "live-1"},
                                       body=json.dumps({"tool": "demo.echo",
                                                        "arguments": {"value": 9}}))
        self.assertEqual((status, payload), (200, {"echo": 9}))
        self.assertEqual(len(self.calls), 1)
        status, payload = self.request("POST", "/api/v1/call",
                                       {"Authorization": "Bearer wrong"},
                                       body=json.dumps({"tool": "demo.echo",
                                                        "arguments": {"value": 1}}))
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"], "unauthorized")
        # Oversized Content-Length is rejected by the handler before reading.
        huge = json.dumps({"tool": "demo.echo",
                           "arguments": {"value": 1, "pad": "x" * (MAX_REQUEST + 1)}})
        status, payload = self.request("POST", "/api/v1/call",
                                       {"Authorization": "Bearer live-token"},
                                       body=huge)
        self.assertEqual((status, payload["error"]), (413, "request_too_large"))
        self.assertEqual(self.server.access_log[-1]["status"], 413)
        self.assertNotIn("pad", json.dumps(self.server.access_log))  # no bodies in logs

    def test_error_responses_hide_internals(self):
        status, payload = self.request("POST", "/api/v1/call",
                                       {"Authorization": "Bearer live-token"},
                                       body=b"{{{")
        self.assertEqual(status, 400)
        self.assertEqual(set(payload), {"error", "message"})
        self.assertNotIn("Traceback", json.dumps(payload))

    def test_foreign_host_header_is_refused_on_loopback(self):
        # DNS rebinding: a page on evil.example resolving to 127.0.0.1 sends its own Host.
        status, payload = self.request("GET", "/api/v1/health", {"Host": "evil.example"})
        self.assertEqual((status, payload["error"]), (403, "forbidden_host"))
        for host in ("127.0.0.1:8080", "localhost", "[::1]:9"):
            self.assertEqual(self.request("GET", "/api/v1/health", {"Host": host})[0], 200)

    def test_secret_url_token_is_not_written_to_the_access_log(self):
        self.request("POST", "/mcp/t/live-token", {"Content-Type": "application/json"}, body="{}")
        logged = json.dumps(self.server.access_log)
        self.assertNotIn("live-token", logged)
        self.assertIn("/mcp/t/<redacted>", logged)


class ListenerSafetyTest(unittest.TestCase):
    def test_non_loopback_bind_requires_tls(self):
        gateway, _ = make_gateway()
        self.addCleanup(gateway.close)
        for host in ("0.0.0.0", "::", "192.168.1.5", "example.com"):
            with self.subTest(host=host):
                with self.assertRaises(ValueError):
                    create_server(gateway, {}, host=host, port=0, log=lambda line: None)

    def test_loopback_hosts_are_recognised(self):
        from primus_gateway.rest import is_loopback_host
        for host in ("127.0.0.1", "localhost", "::1", "[::1]"):
            self.assertTrue(is_loopback_host(host), host)
        for host in ("0.0.0.0", "10.0.0.1", "", "localhost.evil.com"):
            self.assertFalse(is_loopback_host(host), host)

    def test_handler_has_read_timeout(self):
        from primus_gateway.rest import RestRequestHandler
        self.assertTrue(0 < RestRequestHandler.timeout <= 60)

    def test_cli_refuses_public_host_without_tls(self):
        import subprocess, sys
        result = subprocess.run(
            [sys.executable, "-m", "primus_gateway", "--rest", "--tokens", "nofile.json",
             "--host", "0.0.0.0"], capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("loopback", result.stderr)


if __name__ == "__main__":
    unittest.main()
