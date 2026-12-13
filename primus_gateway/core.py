"""Transport-neutral RPC registry with a durable request journal."""
import hashlib
import json
import math
import re
import sqlite3

ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
LINE = re.compile(r"REQUEST-([A-Za-z0-9_-]{1,64}):[ \t]*(.*)")
ANSWER = re.compile(r"RESPONSE-([A-Za-z0-9_-]{1,64}):")
ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
MAX_REQUEST = 16000
MAX_RESPONSE = 32000


def encode(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True,
                       separators=(",", ":"), allow_nan=False)


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


class ToolError(Exception):
    """A deliberately small, non-sensitive public error code."""

    def __init__(self, code="tool_failed"):
        if not isinstance(code, str) or not ERROR_CODE.fullmatch(code):
            code = "tool_failed"
        super().__init__(code)


def _check_schema(value, schema, depth=0):
    """Validate the safe JSON-Schema subset used by plugins; no external dependency."""
    if depth > 16 or not isinstance(schema, dict):
        raise ToolError("invalid_arguments")
    kind = schema.get("type")
    matches = {
        "object": lambda v: isinstance(v, dict),
        "array": lambda v: isinstance(v, list),
        "string": lambda v: isinstance(v, str),
        "integer": lambda v: type(v) is int,
        "number": lambda v: type(v) in (int, float) and math.isfinite(v),
        "boolean": lambda v: type(v) is bool,
        "null": lambda v: v is None,
    }
    if kind is not None and (kind not in matches or not matches[kind](value)):
        raise ToolError("invalid_arguments")
    if "enum" in schema and value not in schema["enum"]:
        raise ToolError("invalid_arguments")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        additional = schema.get("additionalProperties", False)
        if not isinstance(properties, dict) or not isinstance(required, list):
            raise ToolError("invalid_tool_schema")
        if any(not isinstance(key, str) for key in required) or any(key not in value for key in required):
            raise ToolError("invalid_arguments")
        for key, item in value.items():
            if key in properties:
                _check_schema(item, properties[key], depth + 1)
            elif additional is False:
                raise ToolError("invalid_arguments")
            elif isinstance(additional, dict):
                _check_schema(item, additional, depth + 1)
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", 10000):
            raise ToolError("invalid_arguments")
        if "items" in schema:
            for item in value:
                _check_schema(item, schema["items"], depth + 1)
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", 1000000):
            raise ToolError("invalid_arguments")
        pattern = schema.get("pattern")
        if pattern is not None and (not isinstance(pattern, str) or not re.search(pattern, value)):
            raise ToolError("invalid_arguments")
    if type(value) in (int, float):
        if not math.isfinite(value):
            raise ToolError("invalid_arguments")
        if value < schema.get("minimum", -math.inf) or value > schema.get("maximum", math.inf):
            raise ToolError("invalid_arguments")


class Registry:
    def __init__(self):
        self.tools = {}

    def add(self, name, handler, description, schema, *, enabled=False, read_only=False):
        if (not isinstance(name, str)
                or not re.fullmatch(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+", name)
                or name in self.tools):
            raise ValueError("invalid or duplicate tool name")
        if not callable(handler) or not isinstance(description, str) or not description.strip():
            raise ValueError("invalid tool definition")
        if type(enabled) is not bool or type(read_only) is not bool or not isinstance(schema, dict):
            raise ValueError("invalid tool policy or schema")
        try:
            encode(schema)
        except (TypeError, ValueError):
            raise ValueError("schema must be JSON serializable") from None
        if schema.get("type", "object") != "object":
            raise ValueError("tool arguments schema must describe an object")
        if not isinstance(schema.get("properties", {}), dict):
            raise ValueError("schema properties must be an object")
        if not isinstance(schema.get("required", []), list):
            raise ValueError("schema required must be a list")
        public = dict(schema)
        self.tools[name] = (
            handler,
            {"name": name, "description": description[:500], "arguments": public,
             "read_only": read_only},
            enabled and read_only,
        )

    def call(self, op, args):
        if op == "system.ping" and not args:
            return {"pong": True, "protocol": 1}
        if op == "tools.list" and not args:
            return {"tools": [name for name, (_, _, allowed) in sorted(self.tools.items()) if allowed]}
        if op == "tools.describe" and set(args) == {"tool"} and isinstance(args["tool"], str):
            entry = self.tools.get(args["tool"])
            if entry and entry[2]:
                return entry[1]
            raise ToolError("tool_unavailable")
        if op != "tools.call" or set(args) != {"tool", "arguments"}:
            raise ToolError("invalid_request")
        if not isinstance(args["tool"], str) or not isinstance(args["arguments"], dict):
            raise ToolError("invalid_request")
        entry = self.tools.get(args["tool"])
        if not entry or not entry[2]:
            raise ToolError("tool_unavailable")
        _check_schema(args["arguments"], entry[1]["arguments"])
        return entry[0](args["arguments"])


class Gateway:
    def __init__(self, registry, database, channel):
        if not isinstance(channel, str) or not channel or len(channel) > 256:
            raise ValueError("channel must be a non-empty string of at most 256 characters")
        self.registry = registry
        self.channel = channel
        self.db = sqlite3.connect(database, timeout=15)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS rpc (
            channel TEXT NOT NULL, id TEXT NOT NULL, digest TEXT NOT NULL,
            response TEXT, PRIMARY KEY(channel,id))""")
        self.db.commit()

    def close(self):
        self.db.close()

    def handle(self, request_id, raw):
        if not isinstance(request_id, str) or not ID.fullmatch(request_id) or not isinstance(raw, str):
            return {"error": "invalid_request"}
        try:
            raw_bytes = raw.encode("utf-8")
        except UnicodeError:
            return {"error": "invalid_request"}
        if len(raw_bytes) > MAX_REQUEST:
            return {"error": "request_too_large"}
        digest = hashlib.sha256(raw_bytes).hexdigest()
        key = (self.channel, request_id)

        # Serialize reservation across processes. A crash after reservation is
        # deliberately reported as outcome_unknown rather than executing twice.
        try:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT digest,response FROM rpc WHERE channel=? AND id=?", key
            ).fetchone()
            if row:
                self.db.commit()
                if row[0] != digest:
                    return {"error": "request_id_conflict"}
                return json.loads(row[1]) if row[1] else {"error": "outcome_unknown"}
            self.db.execute("INSERT INTO rpc VALUES (?,?,?,NULL)", (*key, digest))
            self.db.commit()
        except sqlite3.Error:
            self.db.rollback()
            return {"error": "journal_unavailable"}

        try:
            request = json.loads(
                raw, object_pairs_hook=unique,
                parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
            )
            if not isinstance(request, dict) or set(request) - {"op", "args"}:
                raise ValueError()
            op, args = request.get("op"), request.get("args", {})
            if not isinstance(op, str) or not isinstance(args, dict):
                raise ValueError()
            response = {"result": self.registry.call(op, args)}
            if len(encode(response).encode("utf-8")) > MAX_RESPONSE:
                response = {"error": "response_too_large"}
        except ToolError as exc:
            response = {"error": str(exc)}
        except (ValueError, RecursionError, TypeError):
            response = {"error": "invalid_request"}
        except Exception:
            # Do not leak local paths, exception text, credentials or tracebacks.
            response = {"error": "tool_failed"}

        try:
            with self.db:
                self.db.execute(
                    "UPDATE rpc SET response=? WHERE channel=? AND id=?",
                    (encode(response), *key),
                )
        except sqlite3.Error:
            # The reservation remains; a retry must not repeat a possibly
            # completed side effect.
            return {"error": "outcome_unknown"}
        return response

    def responses(self, body, limit=8):
        """One response per unambiguous pending ID. Ignore prose and edited duplicates."""
        if not isinstance(body, str) or type(limit) is not int or not 1 <= limit <= 32:
            return []
        requests, answered = {}, set()
        for line in body.splitlines():
            match = ANSWER.match(line)
            if match:
                answered.add(match[1])
                continue
            match = LINE.fullmatch(line)
            if match:
                requests.setdefault(match[1], set()).add(match[2])
        result = []
        for rid, payloads in requests.items():
            if rid in answered:
                continue
            response = (
                self.handle(rid, next(iter(payloads)))
                if len(payloads) == 1 else {"error": "request_id_conflict"}
            )
            result.append(f"RESPONSE-{rid}: {encode(response)}")
            if len(result) >= limit:
                break
        return result
