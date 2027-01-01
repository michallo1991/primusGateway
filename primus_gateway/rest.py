"""Minimal REST adapter over the durable RPC gateway.

The adapter adds no campaign or tool logic: every request is wrapped in the
shared ``{"op", "args"}`` envelope and delegated to ``Gateway.handle``, so the
SQLite journal remains the single source of truth for idempotency, exactly as
for the Google Docs/Sheets and stdin transports.

Security model:
- Bearer tokens with ``read``/``write`` scopes; read-only tools need ``read``,
  mutating tools need ``write``. Tokens are supplied by the local operator.
- ``Idempotency-Key`` maps to the journal request ID; replays with different
  credentials or a different body are reported as conflicts.
- Request bodies are capped at the journal's ``MAX_REQUEST`` and responses at
  ``MAX_RESPONSE``; oversized bodies are rejected before the journal.
- Errors carry small machine-readable codes; paths, tracebacks and tokens are
  never logged or returned.
- The server binds to loopback by default. A non-loopback bind requires TLS
  (the CLI refuses it otherwise); behind a reverse proxy keep the listener on
  loopback and terminate HTTPS at the proxy.
- Each connection has a read timeout, so a stalled client cannot hold the
  single-threaded server.
"""
import hashlib
import hmac
import json
import re
import secrets
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

from . import PROTOCOL, RELEASE
from .core import (MAX_BATCH_CALLS, MAX_REQUEST, PAGE_TOOL, Gateway, ToolError,
                   encode, unique, wire_encode)

MAX_TOKEN_LENGTH = 256
MAX_TOOL_NAME_LENGTH = 200
TOOL_NAME = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+")
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
SCOPES = frozenset(("read", "write"))

# Gateway/journal error code -> HTTP status. Unknown codes stay 500 so that
# internal failures never leak details to remote callers.
ERROR_STATUS = {
    "invalid_request": 400,
    "request_too_large": 413,
    "tool_unavailable": 404,
    "invalid_arguments": 422,
    "approval_required": 403,
    "approval_denied": 403,
    "request_id_conflict": 409,
    "outcome_unknown": 409,
    "journal_unavailable": 503,
    "retryable_storage_unavailable": 503,
    "response_too_large": 500,
    "unknown_request": 404,
    "tool_failed": 500,
    "invalid_tool_schema": 500,
    # Tool-level outcomes caused by the caller's request (not by a gateway fault).
    "path_denied": 403,
    "not_found": 404,
    "path_unavailable": 404,
    "not_text": 422,
    "commit_sha_required": 422,
    "too_many_paths": 422,
    "file_too_large": 422,
    "diff_too_large": 422,
    "chat_too_large": 422,
    "base_changed": 409,
    "base_not_ancestor": 409,
    "count_mismatch": 409,
    "chat_card_mismatch": 409,
    "storage_unavailable": 503,
    # Agent harness tool-level outcomes caused by the caller's request.
    "command_not_allowed": 403,
    "shell_not_allowed": 403,
    "workspace_not_found": 404,
    "path_not_found": 404,
    "job_not_found": 404,
    "file_changed": 409,
    "not_a_file": 422,
    "not_a_directory": 422,
    "file_exists": 422,
    "file_not_found": 422,
    "edit_no_match": 422,
    "edit_not_unique": 422,
    "command_not_found": 422,
    "job_limit_reached": 422,
    "harness_closed": 503,
    "task_not_found": 404,
    "check_not_found": 404,
    "tasks_not_enabled": 403,
    "task_required": 403,
    "task_conflict": 409,
    "task_worktree_missing": 409,
    "task_limit_reached": 422,
    "task_base_unavailable": 422,
    # GitHub module caller/environment outcomes.
    "repository_not_found": 404,
    "repository_read_only": 403,
    "github_auth_required": 403,
    "github_auth_failed": 401,
    "github_auth_unavailable": 503,
    "github_forbidden": 403,
    "github_not_found": 404,
    "github_rate_limited": 429,
    "github_timeout": 504,
    "github_unavailable": 503,
    "github_conflict": 409,
    "github_validation_failed": 422,
    "github_redirect_blocked": 502,
    "github_protocol_error": 502,
    "github_request_failed": 502,
    "github_response_too_large": 502,
    "github_request_too_large": 422,
}


class ApiError(Exception):
    """An HTTP-level error with a status code and a safe machine-readable reason."""

    def __init__(self, status, code, message=None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message or code


def generate_token(*, scopes=("read",), campaign_id=None):
    """Cryptographically secure Bearer token plus its metadata entry."""
    scopes = frozenset(scopes)
    if not scopes or not scopes <= SCOPES:
        raise ValueError("token scopes must be a non-empty subset of read/write")
    token = secrets.token_urlsafe(32)
    return token, {"scopes": sorted(scopes), "campaign_id": campaign_id}


def load_tokens(path):
    """Read and validate a private operator token file.

    Accepted shape: a JSON list of {"token", "scopes", "campaign_id"} entries.
    Scopes default to ["read"]; campaign_id is informational bookkeeping for
    the caller (per-campaign limits are enforced upstream, not here).
    """
    raw = path.read_bytes()
    if len(raw) > 64000:
        raise ValueError("token file too large")
    entries = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(entries, list) or not 1 <= len(entries) <= 64:
        raise ValueError("token file must list 1..64 tokens")
    tokens = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) - {"token", "scopes", "campaign_id"}:
            raise ValueError("invalid token entry")
        token = entry.get("token")
        if not isinstance(token, str) or not 1 <= len(token) <= MAX_TOKEN_LENGTH or token in tokens:
            raise ValueError("invalid or duplicate token")
        scopes = entry.get("scopes", ["read"])
        if not isinstance(scopes, list) or not scopes or any(scope not in SCOPES for scope in scopes):
            raise ValueError("token scopes must be a non-empty list of read/write")
        campaign_id = entry.get("campaign_id")
        if campaign_id is not None and (not isinstance(campaign_id, str) or len(campaign_id) > 200):
            raise ValueError("invalid campaign_id")
        tokens[token] = {"scopes": frozenset(scopes), "campaign_id": campaign_id}
    return tokens


class RestGateway:
    """Thin HTTP wrapper over Gateway.handle with Bearer auth and scopes."""

    def __init__(self, gateway, tokens):
        if not isinstance(gateway, Gateway):
            raise ValueError("gateway must be a Gateway instance")
        if not tokens:
            raise ValueError("a REST gateway requires at least one token")
        self.gateway = gateway
        self.tokens = dict(tokens)

    def authenticate(self, headers):
        """Resolve the Bearer token; constant-time across all configured tokens."""
        header = headers.get("Authorization")
        if not isinstance(header, str) or not header.startswith("Bearer "):
            raise ApiError(401, "unauthorized", "missing Bearer token")
        candidate = header[7:].strip()
        matched = None
        for token in self.tokens:
            if hmac.compare_digest(candidate.encode("utf-8"), token.encode("utf-8")):
                matched = token  # Compare every token; do not exit early.
        if matched is None:
            raise ApiError(401, "unauthorized", "invalid token")
        meta = self.tokens[matched]
        identity = encode([matched, sorted(meta["scopes"]), meta.get("campaign_id")])
        return dict(meta, journal_owner=hashlib.sha256(identity.encode("utf-8")).hexdigest())

    @staticmethod
    def _authorize(meta, scope):
        if scope not in meta["scopes"]:
            raise ApiError(403, "forbidden", "token lacks the " + scope + " scope")

    def _scope_for(self, name):
        """Read-only tools need read scope; everything else needs write scope."""
        if name == PAGE_TOOL:
            return "read"
        entry = self.gateway.registry.tools.get(name)
        if entry is None or not entry[1].get("read_only"):
            return "write"
        return "read"

    @staticmethod
    def _parse_body(body):
        if isinstance(body, bytes):
            try:
                body = body.decode("utf-8")
            except UnicodeError:
                raise ApiError(400, "invalid_request", "body must be UTF-8")
        if len(body.encode("utf-8")) > MAX_REQUEST:
            raise ApiError(413, "request_too_large", "body exceeds the size limit")
        try:
            return json.loads(body, object_pairs_hook=unique)
        except (ValueError, RecursionError):
            raise ApiError(400, "invalid_request", "body must be valid JSON")

    @staticmethod
    def _request_id(headers):
        request_id = headers.get("Idempotency-Key")
        if request_id is None:
            return str(uuid.uuid4())
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            raise ApiError(400, "invalid_request", "invalid Idempotency-Key")
        return request_id

    def handle_request(self, method, path, headers, body):
        """Dispatch one HTTP request; returns (status, payload) or raises ApiError."""
        parsed = urlparse(path)
        secret = re.fullmatch(r"/mcp/t/([A-Za-z0-9_-]{1,256})", parsed.path)
        if secret:
            # Opt-in secret-URL form for clients that cannot send headers.
            headers = dict(headers, Authorization="Bearer " + secret[1])
            parsed = parsed._replace(path="/mcp")
        if parsed.path == "/mcp":
            return self._mcp(method, headers, body)
        if parsed.path == "/api/v1/health" and method == "GET":
            return 200, {"status": "healthy", "protocol": PROTOCOL}
        if parsed.path == "/api/v1/openapi.json" and method == "GET":
            return 200, self.openapi()
        if parsed.path not in ("/api/v1/tools", "/api/v1/call", "/api/v1/batch"):
            raise ApiError(404, "not_found", "unknown endpoint")
        meta = self.authenticate(headers)
        if parsed.path == "/api/v1/tools":
            if method != "GET":
                raise ApiError(405, "method_not_allowed", "use GET")
            self._authorize(meta, "read")
            query = parse_qs(parsed.query)
            offset = self._int_param(query, "offset", 0)
            limit = self._int_param(query, "limit", 50)
            try:
                result = self.gateway.registry.call(
                    "tools.list", {"offset": offset, "limit": limit})
            except ToolError as exc:
                raise ApiError(422, exc.code) from None
            return 200, result
        if method != "POST":
            raise ApiError(405, "method_not_allowed", "use POST")
        request = self._parse_body(body)
        request_id = self._request_id(headers)
        if parsed.path == "/api/v1/call":
            if not isinstance(request, dict) or set(request) != {"tool", "arguments"}:
                raise ApiError(400, "invalid_request", "body must be exactly {tool, arguments}")
            name = request["tool"]
            if not isinstance(name, str) or not 1 <= len(name) <= MAX_TOOL_NAME_LENGTH:
                raise ApiError(400, "invalid_request", "invalid tool name")
            self._authorize(meta, self._scope_for(name))
            if name == PAGE_TOOL:  # built-in: reads the caller's own journaled result
                raw = encode({"op": "response.page", "args": request["arguments"]})
            else:
                raw = encode({"op": "tools.call",
                              "args": {"tool": name, "arguments": request["arguments"]}})
            return self._delegate(meta, request_id, raw)
        if not isinstance(request, dict) or set(request) != {"calls"}:
            raise ApiError(400, "invalid_request", "body must be exactly {calls}")
        calls = request["calls"]
        if not isinstance(calls, list) or not 1 <= len(calls) <= MAX_BATCH_CALLS:
            raise ApiError(400, "invalid_request", "calls must list 1..8 items")
        for call in calls:
            if not isinstance(call, dict) or set(call) != {"tool", "arguments"}:
                raise ApiError(400, "invalid_request", "each call must be {tool, arguments}")
            name = call["tool"]
            if not isinstance(name, str) or not 1 <= len(name) <= MAX_TOOL_NAME_LENGTH:
                raise ApiError(400, "invalid_request", "invalid tool name")
            self._authorize(meta, self._scope_for(name))
        raw = encode({"op": "tools.batch", "args": {"calls": calls}})
        return self._delegate(meta, request_id, raw)

    def _mcp(self, method, headers, body):
        """Minimal MCP server (streamable HTTP, JSON responses, tools only)."""
        from .mcp_server import handle
        if method != "POST":
            raise ApiError(405, "method_not_allowed", "use POST")
        meta = self.authenticate(headers)
        self._authorize(meta, "read")
        message = self._parse_body(body)
        request_id = self._request_id(headers)
        return handle(self, meta, request_id, message)

    @staticmethod
    def _int_param(query, key, default):
        values = query.get(key)
        if not values:
            return default
        try:
            return int(values[0])
        except ValueError:
            raise ApiError(400, "invalid_request", "invalid " + key) from None

    def _delegate(self, meta, request_id, raw):
        response = self.gateway.handle(request_id, raw, owner=meta["journal_owner"])
        if "result" in response:
            return 200, response["result"]
        code = response.get("error", "tool_failed")
        status = ERROR_STATUS.get(code, 500)
        raise ApiError(status, code)

    def openapi(self):
        """OpenAPI 3.0 document generated from the live registry."""
        registry = self.gateway.registry
        schemas = {}
        for name in sorted(registry.tools):
            entry = registry.tools[name]
            schemas[name] = {
                "description": entry[1].get("description", ""),
                "parameters": entry[1].get("arguments", {}),
                "readOnly": bool(entry[1].get("read_only")),
                "permission": registry.permission(name),
            }
        auth = [{"bearerAuth": []}]
        return {
            "openapi": "3.0.3",
            "info": {
                "title": "Primus Gateway REST API",
                "version": RELEASE,
                "description": "Campaign-agnostic RPC gateway; every call is journaled.",
            },
            "servers": [{"url": "http://127.0.0.1:8080"}],
            "security": auth,
            "paths": {
                "/api/v1/health": {"get": {
                    "summary": "Liveness probe",
                    "security": [],
                    "responses": {"200": {"description": "Service is healthy."}},
                }},
                "/api/v1/openapi.json": {"get": {
                    "summary": "This document",
                    "security": [],
                    "responses": {"200": {"description": "OpenAPI 3.0 description."}},
                }},
                "/api/v1/tools": {"get": {
                    "summary": "List visible tools",
                    "parameters": [
                        {"name": "offset", "in": "query", "schema": {"type": "integer", "minimum": 0}},
                        {"name": "limit", "in": "query", "schema": {"type": "integer", "minimum": 1, "maximum": 50}},
                    ],
                    "responses": {
                        "200": {"description": "Tool page with total and next offset."},
                        "401": {"description": "Missing or invalid Bearer token."},
                        "403": {"description": "Token lacks the read scope."},
                    },
                }},
                "/api/v1/call": {"post": {
                    "summary": "Invoke one tool (idempotent)",
                    "description": "Scope depends on the tool: read-only tools need read, "
                                   "mutating tools need write. Send Idempotency-Key to replay safely.",
                    "requestBody": {"required": True, "content": {"application/json": {
                        "schema": {"type": "object",
                                   "properties": {"tool": {"type": "string"},
                                                  "arguments": {"type": "object"}},
                                   "required": ["tool", "arguments"],
                                   "additionalProperties": False}}}},
                    "responses": {
                        "200": {"description": "Tool result."},
                        "400": {"description": "Malformed request or Idempotency-Key."},
                        "401": {"description": "Missing or invalid Bearer token."},
                        "403": {"description": "Wrong scope or approval required."},
                        "404": {"description": "Tool unavailable."},
                        "409": {"description": "Idempotency conflict or unknown outcome."},
                        "413": {"description": "Request body too large."},
                        "422": {"description": "Arguments failed the tool schema."},
                    },
                }},
                "/api/v1/batch": {"post": {
                    "summary": f"Invoke up to {MAX_BATCH_CALLS} tools in one journaled request",
                    "requestBody": {"required": True, "content": {"application/json": {
                        "schema": {"type": "object",
                                   "properties": {"calls": {"type": "array",
                                                             "minItems": 1, "maxItems": MAX_BATCH_CALLS,
                                                             "items": {"type": "object",
                                                                     "properties": {"tool": {"type": "string"},
                                                                                   "arguments": {"type": "object"}},
                                                                     "required": ["tool", "arguments"],
                                                                     "additionalProperties": False}}},
                                   "required": ["calls"],
                                   "additionalProperties": False}}}},
                    "responses": {
                        "200": {"description": "Per-call results; individual failures are reported per item."},
                        "400": {"description": "Malformed request or Idempotency-Key."},
                        "401": {"description": "Missing or invalid Bearer token."},
                        "403": {"description": "Wrong scope for at least one call."},
                        "409": {"description": "Idempotency conflict or unknown outcome."},
                        "413": {"description": "Request body too large."},
                    },
                }},
            },
            "components": {
                "securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}},
                "schemas": {"tools": schemas},
            },
        }


class RestRequestHandler(BaseHTTPRequestHandler):
    server_version = "PrimusGatewayREST"
    # Socket timeout for reading the request line, headers and body, so a
    # stalled client cannot block the single-threaded server indefinitely.
    timeout = 15
    sys_version = ""

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_HEAD(self):
        self.send_error(405)

    def _dispatch(self, method):
        started = time.monotonic()
        status, payload = 500, {"error": "internal_error", "message": "unexpected server error"}
        try:
            length = self.headers.get("Content-Length")
            body = b""
            if length is not None:
                try:
                    size = int(length)
                except ValueError:
                    raise ApiError(400, "invalid_request", "invalid Content-Length") from None
                if size < 0:
                    raise ApiError(400, "invalid_request", "invalid Content-Length")
                if size > MAX_REQUEST:
                    raise ApiError(413, "request_too_large", "body exceeds the size limit")
                body = self.rfile.read(size) if size else b""
                if len(body) != size:
                    raise ApiError(400, "invalid_request", "truncated request body")
            headers = {key.title(): value for key, value in self.headers.items()}
            self.server.check_host(headers.get("Host"))
            status, payload = self.server.rest.handle_request(method, self.path, headers, body)
        except ApiError as exc:
            status, payload = exc.status, {"error": exc.code, "message": exc.message}
        except (BrokenPipeError, TimeoutError, ConnectionError):
            return
        except Exception:
            # Never leak paths, tracebacks or credentials to remote callers.
            status, payload = 500, {"error": "internal_error", "message": "unexpected server error"}
        self._respond(status, payload)
        duration = time.monotonic() - started
        # The secret-URL form carries the bearer token in the path: never log it.
        logged = re.sub(r"^/mcp/t/[^/?#]*", "/mcp/t/<redacted>", urlparse(self.path).path)
        self.server.log_access(method, logged, status, duration)

    def _respond(self, status, payload):
        if payload is None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        try:
            data = wire_encode(payload).encode("utf-8")
        except (TypeError, ValueError):
            status, data = 500, wire_encode({"error": "internal_error",
                                             "message": "unexpected server error"}).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def log_message(self, format, *args):
        pass  # Access logging is handled by RestServer.log_access.


class RestServer(HTTPServer):
    """HTTP server carrying a RestGateway plus a bounded access log."""

    def __init__(self, address, rest_gateway, *, log=None):
        super().__init__(address, RestRequestHandler)
        self.rest = rest_gateway
        self.log = log if log is not None else (lambda line: print(line, flush=True))
        self.access_log = []

    def check_host(self, host_header):
        """Refuse foreign Host headers on a loopback listener (DNS rebinding)."""
        if not is_loopback_host(self.server_address[0]):
            return  # TLS listener on a real interface: Host is the public name.
        host = (host_header or "").strip()
        if host.startswith("["):
            name = host[1:].split("]", 1)[0]
        else:
            name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
        if not is_loopback_host(name):
            raise ApiError(403, "forbidden_host", "unexpected Host header")

    def log_access(self, method, path, status, duration):
        entry = {"method": method, "path": path, "status": status,
                 "duration_ms": round(duration * 1000, 2), "timestamp": time.time()}
        self.access_log.append(entry)
        if len(self.access_log) > 1000:
            del self.access_log[:-1000]
        self.log("REST | %s %s %s %.2f ms" % (method, path, status, entry["duration_ms"]))

    def serve_until(self, stop=None):
        """Serve one request per loop until the stop callback says stop."""
        try:
            while stop is None or not stop():
                self.handle_request()
        except KeyboardInterrupt:
            pass
        finally:
            self.server_close()


def is_loopback_host(host):
    """True only for literal loopback addresses and ``localhost``."""
    import ipaddress
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def create_server(gateway, tokens, *, host="127.0.0.1", port=8080, log=None,
                  ssl_context=None):
    """Build a RestServer; optionally wrap the listening socket in TLS.

    Bearer tokens must never cross the network in clear text, so a
    non-loopback bind without TLS is refused here as well as in the CLI.
    """
    if ssl_context is None and not is_loopback_host(host):
        raise ValueError("a non-loopback REST listener requires TLS")
    server = RestServer((host, port), RestGateway(gateway, tokens), log=log)
    if ssl_context is not None:
        server.socket = ssl_context.wrap_socket(server.socket, server_side=True)
    return server


def serve(gateway, tokens, *, host="127.0.0.1", port=8080, stop=None, log=None,
          ssl_context=None):
    """Serve the REST API until stopped; closes the journal afterwards."""
    server = create_server(gateway, tokens, host=host, port=port, log=log,
                           ssl_context=ssl_context)
    try:
        server.serve_until(stop=stop)
    finally:
        gateway.close()
