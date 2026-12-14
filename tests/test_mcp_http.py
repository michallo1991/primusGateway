"""HTTP protocol tests use only an ephemeral loopback server."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sys
import subprocess
import threading
import unittest

from primus_gateway.core import Gateway, Registry, ToolError, encode
from primus_gateway.mcp_config import MCPPool, import_config, validate_servers
from primus_gateway.mcp_http import MCPHttpClient, endpoint


@contextmanager
def local_server(*, sse=False, failure=None, stateless=False):
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, code, body=b"", content_type="application/json", headers=None):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_POST(self):
            msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = msg["method"]
            seen.append((method, dict(self.headers)))
            if method == "initialize":
                if failure == "redirect":
                    self.send(302, headers={"Location": "/other"})
                    return
                if failure == "auth":
                    self.send(401)
                    return
                result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}}
            elif not stateless and self.headers.get("Mcp-Session-Id") != "test-session":
                self.send(404)
                return
            elif method == "notifications/initialized":
                self.send(202)
                return
            elif method == "tools/list":
                result = {"tools": [
                    {"name":"read","inputSchema":{"type":"object"},"annotations":{"readOnlyHint":True}},
                    {"name":"write","inputSchema":{"type":"object"},"annotations":{"readOnlyHint":False}}
                ]}
            elif method == "tools/call":
                if failure == "expired":
                    self.send(404)
                    return
                result = {"structuredContent": {"value": msg["params"]["arguments"]}}
            else:
                self.send(400)
                return
            reply = {"jsonrpc":"2.0","id":msg["id"],"result":result}
            if method == "tools/call" and failure == "wrong_id":
                reply["id"] += 1
            if method == "tools/call" and failure == "large":
                reply["result"] = "x" * 1000001
            body = json.dumps(reply).encode()
            headers = {"Mcp-Session-Id": "test-session"} if method == "initialize" and not stateless else {}
            if sse:
                body = (b": comment\r\n\r\ndata: {\"jsonrpc\":\"2.0\",\"method\":\"notifications/progress\"}\r\n\r\n"
                        b"event: message\r\ndata: " + body + b"\r\n\r\n")
            self.send(200, body, "text/event-stream" if sse else "application/json", headers)

        def do_DELETE(self):
            seen.append(("DELETE", dict(self.headers)))
            self.send(204)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:" + str(server.server_port) + "/mcp", seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


class HTTPTest(unittest.TestCase):
    def test_json_and_sse_sessions_use_same_policy(self):
        for sse, stateless in ((False, False), (True, False), (False, True)):
            with self.subTest(sse=sse, stateless=stateless), local_server(sse=sse, stateless=stateless) as (url, seen):
                registry = Registry(policy={"mcp_remote.read": "ask"},
                                    approve=lambda name, args: args == {"allowed": True})
                pool = MCPPool([{"name":"remote","url":url}])
                pool.start(registry)
                try:
                    self.assertEqual(registry.call("tools.list", {})["tools"], ["mcp_remote.read"])
                    gw = Gateway(registry, ":memory:", "http")
                    try:
                        raw = encode({"op":"tools.call","args":{"tool":"mcp_remote.read","arguments":{"allowed":True}}})
                        answer = gw.handle("one", raw)
                        self.assertEqual(answer, {"result":{"value":{"allowed":True}}})
                        self.assertEqual(gw.handle("one", raw), answer)
                        denied = encode({"op":"tools.call","args":{"tool":"mcp_remote.read","arguments":{}}})
                        self.assertEqual(gw.handle("two", denied), {"error":"approval_denied"})
                    finally:
                        gw.close()
                finally:
                    pool.close()
                expected = ["initialize", "notifications/initialized", "tools/list", "tools/call"]
                if not stateless:
                    expected.append("DELETE")
                self.assertEqual([x[0] for x in seen], expected)

    def test_no_retry_after_session_expiry_or_invalid_reply(self):
        for failure, code in (("expired", "mcp_disconnected"), ("wrong_id", "mcp_protocol_error"),
                              ("large", "mcp_message_too_large")):
            with self.subTest(failure=failure), local_server(failure=failure) as (url, seen):
                client = MCPHttpClient(url).start()
                try:
                    with self.assertRaisesRegex(ToolError, code):
                        client._request("tools/call", {"name":"read","arguments":{}})
                    with self.assertRaisesRegex(ToolError, "mcp_disconnected"):
                        client._request("tools/call", {"name":"read","arguments":{}})
                    self.assertEqual([x[0] for x in seen].count("tools/call"), 1)
                finally:
                    client.close()

    def test_redirect_and_auth_not_followed(self):
        for failure, code in (("redirect", "mcp_request_failed"), ("auth", "mcp_auth_required")):
            with local_server(failure=failure) as (url, seen):
                with self.assertRaisesRegex(ToolError, code):
                    MCPHttpClient(url).start()
                self.assertEqual([x[0] for x in seen], ["initialize"])

    def test_mixed_stdio_http_inventory_in_same_worker(self):
        from test_multi_mcp import server
        from primus_gateway.tool_inventory import parse_inventory
        with local_server() as (url, seen):
            configs = [server("local"), {"name":"remote","url":url}]
            args = ["--mcp-server=" + json.dumps(spec) for spec in configs]
            result = subprocess.run([sys.executable, "-m", "primus_gateway",
                "--list-tools-json", *args], capture_output=True, text=True,
                timeout=60, check=True)
            self.assertEqual(parse_inventory(result.stdout),
                             {"mcp_local.read": True, "mcp_remote.read": True})
            self.assertEqual([x[0] for x in seen],
                             ["initialize", "notifications/initialized", "tools/list", "DELETE"])

    def test_config_and_import(self):
        for url in ("http://192.168.1.2/mcp", "http://localhost/mcp",
                    "https://user:pass@example.com/mcp", "https://example.com/mcp?token=secret",
                    "file:///tmp/test", "https://example.com/mcp#fragment"):
            with self.assertRaises(ValueError):
                endpoint(url)
        self.assertEqual(endpoint("https://example.com/mcp").hostname, "example.com")
        self.assertEqual(endpoint("http://[::1]:8000/mcp").hostname, "::1")
        servers, skipped = import_config(json.dumps({"servers": {
            "remote":{"type":"http","url":"https://example.com/mcp"},
            "local":{"command":"python","args":["server.py"]},
            "auth":{"type":"http","url":"https://example.com/mcp","headers":{"Authorization":"secret"}},
            "old":{"type":"sse","url":"https://example.com/sse"}
        }}))
        self.assertEqual(servers[0], {"name":"remote","url":"https://example.com/mcp"})
        self.assertEqual(len(servers), 2)
        self.assertEqual(skipped, ["auth", "old"])
        with self.assertRaises(ValueError):
            validate_servers([servers[0], {"name":"REMOTE","command":"python","args":[]}])
