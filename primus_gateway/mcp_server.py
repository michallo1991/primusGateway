"""Minimal MCP server over the REST listener: tools/list and tools/call only.

Lets MCP clients (for example ChatGPT developer-mode connectors) use the same
journaled, policy-filtered tools as the REST API.  Resources, prompts and
sampling are not offered.  Tool names are exposed with ``_`` instead of ``.``
because several clients accept only ``[A-Za-z0-9_-]``.
"""
from .core import encode

VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")


def public_name(name):
    return name.replace(".", "_")


def _visible(rest):
    registry = rest.gateway.registry
    return {public_name(n): n for n in sorted(registry.tools) if registry.visible(n)}


def _reply(ident, **body):
    return 200, dict(jsonrpc="2.0", id=ident, **body)


def _error(ident, code, message):
    return _reply(ident, error={"code": code, "message": message})


def handle(rest, meta, request_id, message):
    from . import RELEASE
    from .rest import ApiError
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" \
            or not isinstance(message.get("method"), str):
        return _error(None, -32600, "invalid request")
    ident, method = message.get("id"), message["method"]
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if "id" not in message:
        return 202, None  # notification, nothing to answer
    if method == "initialize":
        asked = params.get("protocolVersion")
        return _reply(ident, result={
            "protocolVersion": asked if asked in VERSIONS else VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "primus-gateway", "version": RELEASE}})
    if method == "ping":
        return _reply(ident, result={})
    names = _visible(rest)
    registry = rest.gateway.registry
    if method == "tools/list":
        tools = []
        for public, name in names.items():
            info = registry.tools[name][1]
            tools.append({"name": public, "description": info["description"],
                          "inputSchema": info["arguments"],
                          "annotations": {"readOnlyHint": bool(info["read_only"])}})
        return _reply(ident, result={"tools": tools})
    if method == "tools/call":
        name = names.get(params.get("name"))
        arguments = params.get("arguments", {})
        if name is None or not isinstance(arguments, dict):
            return _error(ident, -32602, "unknown tool or invalid arguments")
        try:
            rest._authorize(meta, rest._scope_for(name))
            raw = encode({"op": "tools.call", "args": {"tool": name, "arguments": arguments}})
            _, result = rest._delegate(request_id, raw)
            text, error = encode(result), False
        except ApiError as exc:
            if exc.status in (401, 403):
                raise
            text, error = encode({"error": exc.code}), True
        body = {"content": [{"type": "text", "text": text}], "isError": error}
        if not error and isinstance(result, dict):
            body["structuredContent"] = result
        return _reply(ident, result=body)
    return _error(ident, -32601, "method not found")
