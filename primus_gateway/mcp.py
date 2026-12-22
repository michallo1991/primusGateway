"""Minimal MCP stdio client exposing explicitly read-only tools as gateway plugins.

The configured MCP server is trusted local code and runs with the user's OS
permissions. MCP annotations are advisory; this adapter only exposes tools
marked readOnlyHint=true and never offers MCP write calls through this client.
"""
import json
import os
import queue
import re
import subprocess
import threading
import time
from collections import Counter

from . import RELEASE
from .core import ToolError, unique

MAX_MESSAGE = 1_000_000
PROTOCOL_VERSION = "2025-03-26"


class MCPTools:
    """Shared tool discovery and read-only registry mapping."""
    def _list_tools(self, *, deadline=None):
        tools, cursor, seen = [], None, set()
        for _ in range(20):
            params = {"cursor": cursor} if cursor else {}
            result = self._request("tools/list", params, deadline=deadline)
            if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
                raise ToolError("mcp_protocol_error")
            tools.extend(result["tools"])
            if len(tools) > 500:
                raise ToolError("mcp_tool_limit")
            cursor = result.get("nextCursor")
            if not cursor:
                return tools
            if not isinstance(cursor, str) or cursor in seen:
                raise ToolError("mcp_protocol_error")
            seen.add(cursor)
        raise ToolError("mcp_pagination_limit")

    @staticmethod
    def _safe_component(value):
        safe = re.sub(r"[^a-z0-9_]+", "_", str(value).lower()).strip("_")
        if not safe or not safe[0].isalpha():
            safe = "x_" + safe
        return safe[:64]

    def register(self, registry):
        # Ambiguous normalized names must never silently select one server tool.
        counts = Counter(self._safe_component(tool["name"]) for tool in self.tools
                         if isinstance(tool, dict) and isinstance(tool.get("name"), str))
        for tool in self.tools:
            if not isinstance(tool, dict):
                continue
            original = tool.get("name")
            annotations = tool.get("annotations", {})
            schema = tool.get("inputSchema")
            if (not isinstance(original, str) or not original or len(original) > 128
                    or not isinstance(annotations, dict)
                    or annotations.get("readOnlyHint") is not True
                    or annotations.get("destructiveHint") is True
                    or not isinstance(schema, dict)
                    or schema.get("type", "object") != "object"):
                continue
            gateway_name = "mcp_" + self._safe_component(self.name) + "." + self._safe_component(original)
            if counts[self._safe_component(original)] != 1:
                continue
            if gateway_name in registry.tools:
                raise ValueError("MCP tool namespace collision")
            description = tool.get("description") or "Read-only MCP tool"
            if not isinstance(description, str):
                description = "Read-only MCP tool"
            description = (description + " [MCP: " + self.name + "/" + original + "]")[:500]

            def handler(arguments, remote_name=original):
                result = self._request("tools/call", {"name": remote_name, "arguments": arguments})
                if not isinstance(result, dict) or result.get("isError") is True:
                    raise ToolError("mcp_tool_failed")
                if "structuredContent" in result:
                    return result["structuredContent"]
                return {"content": result.get("content", [])}

            try:
                registry.add(gateway_name, handler, description, schema,
                             enabled=True, read_only=True)
            except ValueError:
                # A collision or invalid remote schema is not exposed.
                continue


class MCPStdioClient(MCPTools):
    def __init__(self, command, *, name="local", timeout=20):
        if not isinstance(command, (list, tuple)) or not command or not all(
            isinstance(part, str) and part and "\0" not in part for part in command
        ):
            raise ValueError("MCP command must be a non-empty argument list")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name):
            raise ValueError("invalid MCP server name")
        self.command = list(command)
        self.name = name.lower()
        self.timeout = timeout
        self.process = None
        self.messages = queue.Queue(maxsize=256)
        self.lock = threading.Lock()
        self.next_id = 1
        self.tools = []

    def start(self):
        if self.process is not None:
            raise RuntimeError("MCP client already started")
        try:
            self.process = subprocess.Popen(
                self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                errors="strict", bufsize=1, shell=False,
            )
        except OSError:
            raise RuntimeError("could not start configured MCP server") from None
        threading.Thread(target=self._reader, daemon=True, name="primus-mcp-reader").start()
        try:
            deadline = time.monotonic() + self.timeout
            initialized = self._request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "Primus Gateway", "version": RELEASE},
            }, deadline=deadline)
            if not isinstance(initialized, dict) or initialized.get("protocolVersion") != PROTOCOL_VERSION:
                raise RuntimeError("MCP server negotiated an unsupported protocol version")
            self._notify("notifications/initialized", {})
            self.tools = self._list_tools(deadline=deadline)
            return self
        except Exception:
            self.close()
            raise

    def _reader(self):
        try:
            while self.process and self.process.stdout:
                line = self.process.stdout.readline(MAX_MESSAGE + 2)
                if not line:
                    self.messages.put(None)
                    return
                if len(line.encode("utf-8")) > MAX_MESSAGE or not line.endswith("\n"):
                    self.messages.put(ToolError("mcp_message_too_large"))
                    return
                self.messages.put(line)
        except Exception:
            try:
                self.messages.put(None)
            except Exception:
                pass

    def _send(self, message):
        if not self.process or self.process.poll() is not None or not self.process.stdin:
            raise ToolError("mcp_disconnected")
        raw = json.dumps(message, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
        if len(raw.encode("utf-8")) > MAX_MESSAGE:
            raise ToolError("mcp_message_too_large")
        try:
            self.process.stdin.write(raw + "\n")
            self.process.stdin.flush()
        except (OSError, UnicodeError):
            raise ToolError("mcp_disconnected") from None

    def _notify(self, method, params):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method, params, *, deadline=None):
        with self.lock:
            deadline = min(deadline, time.monotonic() + self.timeout) if deadline is not None else time.monotonic() + self.timeout
            request_id = self.next_id
            self.next_id += 1
            self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            while True:
                try:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise queue.Empty
                    line = self.messages.get(timeout=remaining)
                except queue.Empty:
                    self.close()
                    raise ToolError("mcp_timeout") from None
                if line is None:
                    self.close()
                    raise ToolError("mcp_disconnected")
                if isinstance(line, ToolError):
                    self.close()
                    raise line
                try:
                    message = json.loads(line, object_pairs_hook=unique)
                except (ValueError, RecursionError):
                    self.close()
                    raise ToolError("mcp_protocol_error") from None
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    self.close()
                    raise ToolError("mcp_protocol_error")
                # Notifications are legal while a request is outstanding.
                if "id" not in message:
                    continue
                if message.get("id") != request_id:
                    self.close()
                    raise ToolError("mcp_protocol_error")
                if "error" in message:
                    raise ToolError("mcp_request_failed")
                if "result" not in message:
                    self.close()
                    raise ToolError("mcp_protocol_error")
                return message["result"]

    def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        try:
            if process.stdin:
                process.stdin.close()
        except OSError:
            pass
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        try:
            if process.stdout:
                process.stdout.close()
        except OSError:
            pass

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
