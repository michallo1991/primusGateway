import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from primus_gateway.core import Registry, ToolError
from primus_gateway.mcp_config import MCPPool, import_config, validate_servers
from primus_gateway.mcp_http import MCPHttpClient
from primus_gateway.mcp_secrets import CredentialStore, account, SERVICE
from primus_gateway.profiles import DEFAULT, Profiles, command_args

URL = "https://example.test/mcp"
TOKEN = "fixture-secret-token.123"


class MemoryBackend:
    def __init__(self):
        self.items = {}

    def get_password(self, service, key):
        return self.items.get((service, key))

    def set_password(self, service, key, value):
        self.items[(service, key)] = value

    def delete_password(self, service, key):
        del self.items[(service, key)]


class CredentialTest(unittest.TestCase):
    def setUp(self):
        self.backend = MemoryBackend()
        self.store = CredentialStore(self.backend)
        self.ref = self.store.create("remote", URL, TOKEN)
        self.spec = dict(name="remote", url=URL, credential_ref=self.ref)

    def test_reference_is_bound_to_exact_label_endpoint_and_generation(self):
        self.assertEqual(self.store.get("remote", URL, self.ref), TOKEN)
        for label, url in (("other", URL), ("remote", URL + "/other")):
            with self.assertRaises(RuntimeError):
                self.store.get(label, url, self.ref)
        new = self.store.create("remote", URL, "replacement")
        self.assertNotEqual(new, self.ref)
        self.assertEqual(self.store.get("remote", URL, self.ref), TOKEN)
        self.store.delete("remote", URL, self.ref)
        with self.assertRaises(RuntimeError):
            self.store.get("remote", URL, self.ref)

    def test_no_plaintext_config_or_unauthenticated_fallback(self):
        for spec in (dict(self.spec, url="http://127.0.0.1/mcp"),
                     dict(self.spec, token=TOKEN), dict(self.spec, credential_ref=TOKEN)):
            with self.assertRaises(ValueError):
                validate_servers([spec])
        for token in ("bad\r\nheader", "", "two words", "a" * 8193):
            with self.assertRaises(ValueError):
                self.store.create("remote", URL, token)
        with self.assertRaises(ValueError):
            MCPHttpClient("http://127.0.0.1/mcp", bearer=TOKEN)
        raw = json.dumps({"servers": {
            "auth": {"type":"http","url":URL,"headers":{"Authorization":"Bearer " + TOKEN}},
            "ref": {"type":"http","url":URL,"credential_ref":self.ref}}})
        self.assertEqual(import_config(raw), ([], ["auth", "ref"]))
        with patch("primus_gateway.mcp_secrets.os_backend", side_effect=RuntimeError("unavailable")):
            with self.assertRaises(RuntimeError):
                CredentialStore()

    def test_preflight_missing_reference_starts_no_adapters(self):
        made = []
        def factory(*args, **kwargs):
            made.append(args)
            raise AssertionError("adapter should not start")
        self.store.delete("remote", URL, self.ref)
        pool = MCPPool([{"name":"local","command":"unused","args":[]}, self.spec],
                       factory=factory, http_factory=factory, credential_store=self.store)
        with self.assertRaises(RuntimeError):
            pool.start(Registry())
        self.assertEqual(made, [])

    def test_reference_only_in_profile_and_cli_and_scope_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            google = root / "client.json"
            google.write_text("{}")
            profiles = Profiles(root / "profiles")
            p = dict(DEFAULT, name="example", mailbox="sheet123", credential=str(google),
                     mcp_servers=[self.spec], tool_policy={})
            saved = profiles.save(p)
            self.assertNotIn(TOKEN, (profiles.root / "example.json").read_text())
            args = command_args(saved, profiles.runtime("example"))
            self.assertIn(self.ref, " ".join(args))
            self.assertNotIn(TOKEN, " ".join(args))
            replacement = self.store.create("remote", URL, "new-token")
            with self.assertRaises(ValueError):
                profiles.save(dict(p, mcp_servers=[dict(self.spec, credential_ref=replacement)]))

    def test_https_auth_headers_and_literal_echo_rejection(self):
        sent = []
        class Response:
            status = 200
            def __init__(self, value):
                self.stream = io.BytesIO(json.dumps(value).encode())
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def getheader(self, name, default=None):
                return "application/json" if name == "Content-Type" else default
            def read1(self, count):
                return self.stream.read(count)

        class Connection:
            def __init__(self, host, port, **kwargs):
                self.host = host
                self.context = kwargs["context"]
            def request(self, method, path, body=None, headers=None):
                self.request_body = json.loads(body)
                sent.append((self.host, path, dict(headers), self.context.check_hostname))
            def getresponse(self):
                return Response({"jsonrpc":"2.0","id":self.request_body["id"],
                                 "result":{"value":TOKEN}})
            def close(self):
                pass

        client = MCPHttpClient(URL, bearer=TOKEN)
        client.active = True
        with patch("primus_gateway.mcp_http.http.client.HTTPSConnection", Connection):
            with self.assertRaisesRegex(ToolError, "mcp_sensitive_response"):
                client._request("tools/call", {"name":"read","arguments":{}})
            with self.assertRaisesRegex(ToolError, "mcp_disconnected"):
                client._request("tools/call", {"name":"read","arguments":{}})
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0], ("example.test", "/mcp",
            {"Accept":"application/json, text/event-stream","MCP-Protocol-Version":"2025-03-26",
             "Authorization":"Bearer " + TOKEN, "Content-Type":"application/json"}, True))
        client.close()
        self.assertIsNone(client._bearer)

    def test_pool_passes_secret_only_to_http_client(self):
        made = []
        class Fake:
            def __init__(self, url, *, name, bearer):
                made.append((url, name, bearer))
            def start(self):
                pass
            def register(self, registry):
                pass
            def close(self):
                pass
        pool = MCPPool([self.spec], http_factory=Fake, credential_store=self.store)
        pool.start(Registry())
        pool.close()
        self.assertEqual(made, [(URL, "remote", TOKEN)])
