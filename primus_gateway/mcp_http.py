"""Restricted Streamable HTTP MCP (2025-03-26 handshake; optional Bearer auth)."""
import http.client
import json
import re
import ssl
import threading
import time
from urllib.parse import urlsplit

from . import RELEASE
from .core import ToolError, encode, unique
from .mcp import MCPTools, MAX_MESSAGE, PROTOCOL_VERSION


def endpoint(value):
    if (not isinstance(value, str) or not value or len(value) > 2048
            or any(ord(c) <= 32 or ord(c) >= 127 for c in value) or "\\" in value):
        raise ValueError("invalid MCP endpoint")
    url = urlsplit(value)
    if (url.scheme not in ("http", "https") or not url.hostname
            or url.username is not None or url.password is not None
            or url.query or url.fragment or not url.path.startswith("/")
            or "%" in url.netloc or not (url.port is None or 1 <= url.port <= 65535)):
        raise ValueError("use an explicit MCP endpoint without credentials, query or fragment")
    if url.scheme == "http" and url.hostname not in ("127.0.0.1", "::1"):
        raise ValueError("plain HTTP is restricted to literal loopback addresses; use HTTPS remotely")
    return url


class MCPHttpClient(MCPTools):
    def __init__(self, url, *, name="local", timeout=20, bearer=None):
        self.url = endpoint(url)
        if bearer is not None:
            from .mcp_secrets import validate_token
            if self.url.scheme != "https":
                raise ValueError("Bearer credentials require HTTPS")
            validate_token(bearer)
        self._bearer = bearer
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name):
            raise ValueError("invalid MCP server name")
        self.name = name.lower()
        self.timeout = timeout
        self.lock = threading.Lock()
        self.next_id = 1
        self.session_id = None
        self.active = False
        self.tools = []

    def start(self):
        if self.active or self.next_id != 1:
            raise RuntimeError("MCP client cannot be restarted; create a new client")
        self.active = True
        try:
            deadline = time.monotonic() + self.timeout
            result = self._request("initialize", {
                "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                "clientInfo": {"name": "Primus Gateway", "version": RELEASE},
            }, deadline=deadline)
            if not isinstance(result, dict) or result.get("protocolVersion") != PROTOCOL_VERSION:
                raise ToolError("mcp_protocol_error")
            self._exchange("POST", {"jsonrpc": "2.0", "method": "notifications/initialized",
                                    "params": {}}, deadline, notification=True)
            self.tools = self._list_tools(deadline=deadline)
            return self
        except BaseException:
            self.close()
            raise

    def _remaining(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ToolError("mcp_timeout")
        return remaining

    def _exchange(self, method, message, deadline, *, notification=False):
        headers = {"Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": PROTOCOL_VERSION}
        if self._bearer is not None:
            headers["Authorization"] = "Bearer " + self._bearer
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        body = None
        if message is not None:
            body = encode(message).encode("utf-8")
            if len(body) > MAX_MESSAGE:
                raise ToolError("mcp_message_too_large")
            headers["Content-Type"] = "application/json"
        timeout = self._remaining(deadline)
        if self.url.scheme == "https":
            conn = http.client.HTTPSConnection(self.url.hostname, self.url.port,
                       timeout=timeout, context=ssl.create_default_context())
        else:
            conn = http.client.HTTPConnection(self.url.hostname, self.url.port, timeout=timeout)
        # http.client does not follow redirects, use ambient proxies or send cookies.
        try:
            conn.request(method, self.url.path, body=body, headers=headers)
            response = conn.getresponse()
            with response:
                if method == "DELETE":
                    return None
                if response.status in (401, 403):
                    raise ToolError("mcp_auth_rejected" if self._bearer is not None else "mcp_auth_required")
                if response.status == 404:
                    raise ToolError("mcp_disconnected")
                if notification:
                    if response.status != 202:
                        raise ToolError("mcp_protocol_error")
                    return None
                if response.status != 200:
                    raise ToolError("mcp_request_failed")
                session = response.getheader("Mcp-Session-Id")
                if session is not None:
                    if not re.fullmatch(r"[\x21-\x7e]{1,512}", session):
                        raise ToolError("mcp_protocol_error")
                    if message.get("method") == "initialize":
                        self.session_id = session
                    elif session != self.session_id:
                        raise ToolError("mcp_protocol_error")
                mime = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
                if mime == "application/json":
                    return self._result(self._read_json(response, deadline), message["id"])
                if mime == "text/event-stream":
                    return self._read_sse(response, deadline, message["id"])
                raise ToolError("mcp_protocol_error")
        except TimeoutError:
            raise ToolError("mcp_timeout") from None
        except (OSError, http.client.HTTPException):
            raise ToolError("mcp_disconnected") from None
        finally:
            conn.close()

    def _chunks(self, response, deadline):
        total = 0
        while True:
            self._remaining(deadline)
            data = response.read1(4096)
            self._remaining(deadline)
            if not data:
                return
            total += len(data)
            if total > MAX_MESSAGE:
                raise ToolError("mcp_message_too_large")
            yield data

    @staticmethod
    def _decode(raw):
        try:
            return json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                              parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        except (UnicodeError, ValueError, RecursionError):
            raise ToolError("mcp_protocol_error") from None

    def _read_json(self, response, deadline):
        return self._decode(b"".join(self._chunks(response, deadline)))

    def _read_sse(self, response, deadline, request_id):
        pending = b""
        data = []
        for chunk in self._chunks(response, deadline):
            pending += chunk
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                line = line.rstrip(b"\r")
                if line.startswith(b"data:"):
                    data.append(line[5:].removeprefix(b" "))
                elif not line and data:
                    raw = b"\n".join(data)
                    data = []
                    if not raw:
                        continue
                    message = self._decode(raw)
                    if isinstance(message, dict) and message.get("jsonrpc") == "2.0" and "id" not in message and isinstance(message.get("method"), str):
                        continue
                    return self._result(message, request_id)
        raise ToolError("mcp_disconnected")

    @staticmethod
    def _result(message, request_id):
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or type(message.get("id")) is not int or message["id"] != request_id
                or ("result" in message) == ("error" in message)):
            raise ToolError("mcp_protocol_error")
        if "error" in message:
            raise ToolError("mcp_request_failed")
        return message["result"]

    def _request(self, method, params, *, deadline=None):
        with self.lock:
            if not self.active:
                raise ToolError("mcp_disconnected")
            deadline = min(deadline, time.monotonic() + self.timeout) if deadline is not None else time.monotonic() + self.timeout
            request_id = self.next_id
            self.next_id += 1
            try:
                result = self._exchange("POST", {"jsonrpc": "2.0", "id": request_id,
                    "method": method, "params": params}, deadline)
                # Refuse a literal echoed credential rather than expose it via
                # discovery or a journaled tool result. Not a DLP sandbox.
                if self._bearer is not None and self._bearer in encode(result):
                    raise ToolError("mcp_sensitive_response")
                return result
            except ToolError as exc:
                if exc.code != "mcp_request_failed":
                    # Never reconnect or repeat an uncertain invocation automatically.
                    self.active = False
                raise

    def close(self):
        session, self.active = self.session_id, False
        self.tools = []
        if session:
            try:
                self._exchange("DELETE", None, time.monotonic() + min(self.timeout, 2))
            except Exception:
                pass
        self.session_id = None
        self._bearer = None
