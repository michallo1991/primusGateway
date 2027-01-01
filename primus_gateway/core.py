"""Transport-neutral RPC registry with a durable request journal."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import re
import sqlite3
import time
import threading

ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
LINE = re.compile(r"REQUEST-([A-Za-z0-9_-]{1,64}):[ \t]*(.*)")
ANSWER = re.compile(r"RESPONSE-([A-Za-z0-9_-]{1,64}):")
ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
MAX_REQUEST = 48000  # UTF-8 bytes; same as the Sheets mailbox, below its 50,000-character cell limit
MAX_RESPONSE = 32000
MIN_RESPONSE = 8000  # smallest allowed max_response (keeps paging functional)
MAX_BATCH_CALLS = 16  # tools.batch calls per request; the 48 kB request cap still applies
BATCH_PARALLEL_WORKERS = 8  # bounded pool overlapping independent read-only batch calls
PAGE_CHARS = 12000  # encode() is ASCII; worst-case JSON escaping stays well under MAX_RESPONSE
RESPONSE_CEILING = 1_000_000  # largest max_response a transport may ask for
PAGE_TOOL = "gateway.response_page"  # public name of op "response.page" in REST/MCP
PROTOCOL_OPERATIONS = ("system.ping", "system.capabilities", "tools.list",
                       "tools.describe", "tools.call", "tools.batch")


def encode(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True,
                       separators=(",", ":"), allow_nan=False)


def wire_encode(value):
    """Compact JSON for the wire: non-ASCII text stays UTF-8 instead of \\uXXXX.

    A string with lone surrogates cannot be written as UTF-8, so such values
    fall back to the ASCII ``encode`` representation.
    """
    text = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return encode(value)
    return text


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
        self.code = code
        super().__init__(code)


def _resolve_schema_ref(root, reference):
    if reference == "#":
        return root
    if not isinstance(reference, str) or not reference.startswith("#/"):
        raise ToolError("invalid_tool_schema")
    current = root
    for part in reference[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(current, dict) or part not in current:
            raise ToolError("invalid_tool_schema")
        current = current[part]
    if not isinstance(current, dict):
        raise ToolError("invalid_tool_schema")
    return current


def _check_schema(value, schema, depth=0, root=None):
    """Validate a useful local JSON-Schema subset without third-party dependencies."""
    if depth > 24 or not isinstance(schema, dict):
        raise ToolError("invalid_tool_schema")
    if root is None:
        root = schema

    if "$ref" in schema:
        target = _resolve_schema_ref(root, schema["$ref"])
        _check_schema(value, target, depth + 1, root)
        schema = {key: item for key, item in schema.items() if key != "$ref"}

    for branch in schema.get("allOf", []):
        _check_schema(value, branch, depth + 1, root)
    for keyword, exact in (("anyOf", False), ("oneOf", True)):
        if keyword in schema:
            branches = schema[keyword]
            if not isinstance(branches, list) or not branches:
                raise ToolError("invalid_tool_schema")
            passed = 0
            for branch in branches:
                try:
                    _check_schema(value, branch, depth + 1, root)
                    passed += 1
                except ToolError as exc:
                    if exc.code == "invalid_tool_schema":
                        raise
            if (passed != 1 if exact else passed < 1):
                raise ToolError("invalid_arguments")
    if "not" in schema:
        try:
            _check_schema(value, schema["not"], depth + 1, root)
        except ToolError as exc:
            if exc.code == "invalid_tool_schema":
                raise
        else:
            raise ToolError("invalid_arguments")

    matches = {
        "object": lambda item: isinstance(item, dict),
        "array": lambda item: isinstance(item, list),
        "string": lambda item: isinstance(item, str),
        "integer": lambda item: type(item) is int,
        "number": lambda item: type(item) in (int, float) and _finite(item),
        "boolean": lambda item: type(item) is bool,
        "null": lambda item: item is None,
    }
    kind = schema.get("type")
    if isinstance(kind, list):
        if not kind or not any(name in matches and matches[name](value) for name in kind):
            raise ToolError("invalid_arguments")
    elif kind is not None:
        if not isinstance(kind, str) or kind not in matches or not matches[kind](value):
            raise ToolError("invalid_arguments")

    if "const" in schema and value != schema["const"]:
        raise ToolError("invalid_arguments")
    if "enum" in schema:
        if not isinstance(schema["enum"], list) or value not in schema["enum"]:
            raise ToolError("invalid_arguments")

    if isinstance(value, dict):
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        patterns = schema.get("patternProperties", {})
        additional = schema.get("additionalProperties", True)
        if not isinstance(properties, dict) or not isinstance(patterns, dict):
            raise ToolError("invalid_tool_schema")
        if not isinstance(required, list) or any(not isinstance(key, str) for key in required):
            raise ToolError("invalid_tool_schema")
        if any(key not in value for key in required):
            raise ToolError("invalid_arguments")
        if len(value) < schema.get("minProperties", 0) or len(value) > schema.get("maxProperties", 10000):
            raise ToolError("invalid_arguments")
        for key, item in value.items():
            if key in properties:
                _check_schema(item, properties[key], depth + 1, root)
                continue
            matched = False
            for pattern, subschema in patterns.items():
                try:
                    applies = re.search(pattern, key) is not None
                except (TypeError, re.error):
                    raise ToolError("invalid_tool_schema") from None
                if applies:
                    _check_schema(item, subschema, depth + 1, root)
                    matched = True
            if not matched:
                if additional is False:
                    raise ToolError("invalid_arguments")
                if isinstance(additional, dict):
                    _check_schema(item, additional, depth + 1, root)
                elif additional is not True:
                    raise ToolError("invalid_tool_schema")

    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", 10000):
            raise ToolError("invalid_arguments")
        if schema.get("uniqueItems") is True:
            try:
                encoded = [encode(item) for item in value]
            except (TypeError, ValueError):
                raise ToolError("invalid_arguments") from None
            if len(set(encoded)) != len(encoded):
                raise ToolError("invalid_arguments")
        if "items" in schema:
            for item in value:
                _check_schema(item, schema["items"], depth + 1, root)

    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", 1000000):
            raise ToolError("invalid_arguments")
        if "pattern" in schema:
            try:
                if re.search(schema["pattern"], value) is None:
                    raise ToolError("invalid_arguments")
            except (TypeError, re.error):
                raise ToolError("invalid_tool_schema") from None

    if type(value) in (int, float):
        if not _finite(value):
            raise ToolError("invalid_arguments")
        if value < schema.get("minimum", -math.inf) or value > schema.get("maximum", math.inf):
            raise ToolError("invalid_arguments")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            raise ToolError("invalid_arguments")
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            raise ToolError("invalid_arguments")
        if "multipleOf" in schema:
            multiple = schema["multipleOf"]
            if type(multiple) not in (int, float) or multiple <= 0:
                raise ToolError("invalid_tool_schema")
            quotient = value / multiple
            if not math.isclose(quotient, round(quotient), rel_tol=1e-9, abs_tol=1e-9):
                raise ToolError("invalid_arguments")


SCHEMA_KEYWORDS = frozenset({
    "$ref", "$defs", "definitions", "type", "const", "enum", "properties",
    "required", "patternProperties", "additionalProperties", "minProperties",
    "maxProperties", "items", "minItems", "maxItems", "uniqueItems",
    "minLength", "maxLength", "pattern", "minimum", "maximum",
    "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "allOf", "anyOf", "oneOf", "not",
    # Annotation-only keywords: they never constrain a value, so ignoring
    # them is not a silently skipped constraint. MCP servers use them freely.
    "$schema", "$id", "$comment", "title", "description", "default",
    "examples", "deprecated", "readOnly", "writeOnly",
})
SCHEMA_TYPES = frozenset({"object", "array", "string", "integer", "number", "boolean", "null"})
SCHEMA_MAPS = ("$defs", "definitions", "properties", "patternProperties")
SCHEMA_LISTS = ("allOf", "anyOf", "oneOf")
SCHEMA_COUNTS = ("minProperties", "maxProperties", "minItems", "maxItems",
                 "minLength", "maxLength")
SCHEMA_NUMBERS = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum")


def validate_schema(schema, depth=0):
    """Reject a plugin schema this local validator would not fully enforce.

    The caller-side check enforces a documented subset. A schema that used a
    keyword outside that subset would look validated while its constraint was
    silently skipped, so registration fails closed instead.
    """
    if depth > 24 or not isinstance(schema, dict):
        raise ValueError("invalid tool schema")
    unknown = sorted(set(schema) - SCHEMA_KEYWORDS)
    if unknown:
        raise ValueError("unsupported schema keyword: " + unknown[0][:64])
    if "$ref" in schema:
        reference = schema["$ref"]
        if not isinstance(reference, str) or not (reference == "#" or reference.startswith("#/")):
            raise ValueError("invalid schema reference")
    if "type" in schema:
        kind = schema["type"]
        names = kind if isinstance(kind, list) else [kind]
        if (not names or any(not isinstance(name, str) or name not in SCHEMA_TYPES
                             for name in names)):
            raise ValueError("invalid schema type")
    if "const" in schema:
        try:
            encode(schema["const"])
        except (TypeError, ValueError):
            raise ValueError("schema const must be JSON serializable") from None
    if "enum" in schema:
        if not isinstance(schema["enum"], list) or not schema["enum"]:
            raise ValueError("invalid schema enum")
        try:
            encode(schema["enum"])
        except (TypeError, ValueError):
            raise ValueError("schema enum must be JSON serializable") from None
    for keyword in SCHEMA_MAPS:
        if keyword in schema:
            mapping = schema[keyword]
            if not isinstance(mapping, dict):
                raise ValueError("schema " + keyword + " must be an object")
            for key, subschema in mapping.items():
                if not isinstance(key, str):
                    raise ValueError("schema keys must be strings")
                if keyword == "patternProperties":
                    try:
                        re.compile(key)
                    except re.error:
                        raise ValueError("invalid schema pattern") from None
                validate_schema(subschema, depth + 1)
    if "required" in schema:
        required = schema["required"]
        if (not isinstance(required, list) or len(set(map(str, required))) != len(required)
                or any(not isinstance(key, str) for key in required)):
            raise ValueError("schema required must list unique strings")
    if "additionalProperties" in schema:
        additional = schema["additionalProperties"]
        if isinstance(additional, dict):
            validate_schema(additional, depth + 1)
        elif type(additional) is not bool:
            raise ValueError("schema additionalProperties must be a boolean or object")
    if "items" in schema:
        if not isinstance(schema["items"], dict):
            raise ValueError("only an object items schema is supported")
        validate_schema(schema["items"], depth + 1)
    if "not" in schema:
        validate_schema(schema["not"], depth + 1)
    for keyword in SCHEMA_LISTS:
        if keyword in schema:
            branches = schema[keyword]
            if not isinstance(branches, list) or not branches:
                raise ValueError("schema " + keyword + " must be a non-empty list")
            for branch in branches:
                validate_schema(branch, depth + 1)
    for keyword in SCHEMA_COUNTS:
        if keyword in schema and (type(schema[keyword]) is not int or schema[keyword] < 0):
            raise ValueError("schema " + keyword + " must be a non-negative integer")
    for keyword in SCHEMA_NUMBERS:
        if keyword in schema and not _finite(schema[keyword]):
            raise ValueError("schema " + keyword + " must be a finite number")
    if "multipleOf" in schema and not (type(schema["multipleOf"]) in (int, float)
                                        and schema["multipleOf"] > 0):
        raise ValueError("schema multipleOf must be positive")
    if "pattern" in schema:
        if not isinstance(schema["pattern"], str):
            raise ValueError("schema pattern must be a string")
        try:
            re.compile(schema["pattern"])
        except re.error:
            raise ValueError("invalid schema pattern") from None
    if "uniqueItems" in schema and type(schema["uniqueItems"]) is not bool:
        raise ValueError("schema uniqueItems must be a boolean")


def _finite(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


class Registry:
    def __init__(self, *, policy=None, approve=None, cache_ttl=300):
        from .policy import validate_policy
        self.tools = {}
        self.replay_safe = set()  # tools whose handler is itself idempotent per request ID
        self.policy = validate_policy(policy)
        self.approve = approve
        self.module_manager = None  # optional ModuleManager attached by the composition root
        self.cache_ttl = cache_ttl
        self._cache = {}  # (tool, args_json) -> (result, timestamp)
        self._cache_lock = threading.Lock()

    def permission(self, name):
        entry = self.tools.get(name)
        if not entry or not entry[2]:
            return "deny"
        return "allow" if self.policy is None else self.policy.get(name, "deny")

    def visible(self, name):
        return self.permission(name) != "deny"

    def add(self, name, handler, description, schema, *, enabled=False, read_only=False,
            writes_local=False, replay_safe=False):
        if (not isinstance(name, str)
                or not re.fullmatch(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+", name)
                or name in self.tools):
            raise ValueError("invalid or duplicate tool name")
        if not callable(handler) or not isinstance(description, str) or not description.strip():
            raise ValueError("invalid tool definition")
        if (type(enabled) is not bool or type(read_only) is not bool
                or type(writes_local) is not bool or not isinstance(schema, dict)
                or (read_only and writes_local)):
            raise ValueError("invalid tool policy or schema")
        try:
            encode(schema)
        except (TypeError, ValueError):
            raise ValueError("schema must be JSON serializable") from None
        validate_schema(schema)
        if schema.get("type", "object") != "object":
            raise ValueError("tool arguments schema must describe an object")
        if not isinstance(schema.get("properties", {}), dict):
            raise ValueError("schema properties must be an object")
        if not isinstance(schema.get("required", []), list):
            raise ValueError("schema required must be a list")
        if type(replay_safe) is not bool:
            raise ValueError("invalid replay_safe flag")
        public = dict(schema)
        if replay_safe:
            self.replay_safe.add(name)
        self.tools[name] = (
            handler,
            {"name": name, "description": description[:500], "arguments": public,
             "read_only": read_only, "writes_local": writes_local},
            enabled and (read_only or writes_local),
        )

    def call(self, op, args):
        if op == "system.ping" and not args:
            from . import PROTOCOL
            return {"pong": True, "protocol": PROTOCOL}
        if op == "system.capabilities" and not args:
            capabilities = {
                "protocol": 1,
                "operations": list(PROTOCOL_OPERATIONS),
                "tool_count": sum(1 for name in self.tools if self.visible(name)),
            }
            if self.module_manager is not None:
                capabilities["modules"] = self.module_manager.report()
            return capabilities
        if op == "tools.list" and set(args) <= {"offset", "limit"}:
            offset = args.get("offset", 0)
            limit = args.get("limit", 50)
            if type(offset) is not int or not 0 <= offset <= 100000:
                raise ToolError("invalid_arguments")
            if type(limit) is not int or not 1 <= limit <= 50:
                raise ToolError("invalid_arguments")
            names = [name for name in sorted(self.tools) if self.visible(name)]
            page = names[offset:offset + limit]
            return {"tools": page, "total": len(names),
                    "next": offset + len(page) if offset + len(page) < len(names) else None}
        if op == "tools.batch" and set(args) == {"calls"}:
            calls = args["calls"]
            if not isinstance(calls, list) or not 1 <= len(calls) <= MAX_BATCH_CALLS:
                raise ToolError("invalid_arguments")
            return {"results": self._batch(calls)}
        if op == "tools.describe" and set(args) == {"tool"} and isinstance(args["tool"], str):
            entry = self.tools.get(args["tool"])
            if entry and self.visible(args["tool"]):
                return (entry[1] if self.policy is None else
                        dict(entry[1], permission=self.permission(args["tool"])))
            raise ToolError("tool_unavailable")
        if op != "tools.call" or set(args) != {"tool", "arguments"}:
            raise ToolError("invalid_request")
        if not isinstance(args["tool"], str) or not isinstance(args["arguments"], dict):
            raise ToolError("invalid_request")
        entry = self.tools.get(args["tool"])
        mode = self.permission(args["tool"])
        if not entry or mode == "deny":
            raise ToolError("tool_unavailable")
        _check_schema(args["arguments"], entry[1]["arguments"])
        if mode == "ask":
            if self.approve is None:
                raise ToolError("approval_required")
            try:
                # Approve receives an independent snapshot of the exact
                # validated arguments, not a mutable reference to the call.
                approved = self.approve(args["tool"], json.loads(encode(args["arguments"])))
            except Exception:
                approved = False
            if approved is not True:
                raise ToolError("approval_denied")
        # --- result cache for read‑only, replay‑safe tools ---
        if entry[1].get("read_only", False) and args["tool"] in self.replay_safe:
            cache_key = (args["tool"], json.dumps(args["arguments"], sort_keys=True))
            with self._cache_lock:
                cached = self._cache.get(cache_key)
                if cached and (time.time() - cached[1]) < self.cache_ttl:
                    return cached[0]
        result = entry[0](args["arguments"])
        # store successful result in cache (errors are not cached)
        if entry[1].get("read_only", False) and args["tool"] in self.replay_safe:
            with self._cache_lock:
                self._cache[cache_key] = (result, time.time())
        return result

    def _batch_outcome(self, call):
        try:
            return {"result": self.call("tools.call", call)}
        except ToolError as exc:
            return {"error": str(exc)}
        except Exception:
            return {"error": "tool_failed"}

    def _batch_parallel(self, call):
        """Only enabled read-only tools with plain allow permission may overlap.

        Writes, approval-requiring calls, disabled tools and anything that is
        not a well-formed call stay serialized on the caller.
        """
        if not isinstance(call, dict) or set(call) != {"tool", "arguments"}:
            return False
        entry = self.tools.get(call["tool"]) if isinstance(call["tool"], str) else None
        return bool(entry) and entry[1]["read_only"] and self.permission(call["tool"]) == "allow"

    def _batch(self, calls):
        """Run batch calls in request order, overlapping independent read-only calls.

        Consecutive read-only calls run on a bounded pool so network and file
        latency hides behind each other. Every other call stays serialized on
        the caller and starts only after earlier read-only calls finished, so
        reads never race writes and results keep request order.

        Identical read‑only, replay‑safe calls (same tool + arguments) are
        executed only once; duplicates reuse the first result, reducing the
        total number of tool invocations.
        """
        parallel = [self._batch_parallel(call) for call in calls]
        if not any(parallel):
            return [self._batch_outcome(call) for call in calls]

        # --- deduplicate read‑only, replay‑safe calls ---
        # Build a deterministic key for each call that is read‑only and
        # replay‑safe, so that identical (tool, arguments) pairs collapse.
        keys = []
        for call in calls:
            if self._batch_parallel(call):
                try:
                    k = (call["tool"], json.dumps(call["arguments"], sort_keys=True))
                except Exception:
                    k = None
            else:
                k = None
            keys.append(k)

        first_idx = {}   # key -> first call index
        dup_of = {}      # call index -> first index it duplicates
        for i, k in enumerate(keys):
            if k is not None:
                if k in first_idx:
                    dup_of[i] = first_idx[k]
                else:
                    first_idx[k] = i

        dup_indices = set(dup_of.keys())

        results = [None] * len(calls)
        pending = []
        pool = ThreadPoolExecutor(max_workers=BATCH_PARALLEL_WORKERS)
        try:
            for index, call in enumerate(calls):
                if index in dup_indices:
                    # duplicate – we'll fill it after the first call finishes.
                    continue
                if parallel[index]:
                    pending.append((index, pool.submit(self._batch_outcome, call)))
                else:
                    for slot, future in pending:
                        results[slot] = future.result()
                    pending = []
                    results[index] = self._batch_outcome(call)
        finally:
            pool.shutdown(wait=True)
            for slot, future in pending:
                results[slot] = future.result()

        # Fill duplicate indices with the result of their first occurrence.
        for dup_idx, first_idx in dup_of.items():
            results[dup_idx] = results[first_idx]

        return results


class Gateway:
    def __init__(self, registry, database, channel, *, max_response=MAX_RESPONSE):
        if not isinstance(channel, str) or not channel or len(channel) > 256:
            raise ValueError("channel must be a non-empty string of at most 256 characters")
        if type(max_response) is not int or not MIN_RESPONSE <= max_response <= RESPONSE_CEILING:
            raise ValueError("invalid response limit")
        # A transport that carries larger replies pages later and in larger steps.
        self.max_response = max_response
        self.page_chars = PAGE_CHARS * max_response // MAX_RESPONSE
        self.registry = registry
        self.channel = channel
        self.db = sqlite3.connect(database, timeout=15)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS rpc (
                channel TEXT NOT NULL, id TEXT NOT NULL, digest TEXT NOT NULL,
                response TEXT, PRIMARY KEY(channel,id))""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS rpc_owner (
                channel TEXT NOT NULL, id TEXT NOT NULL, owner TEXT NOT NULL,
                PRIMARY KEY(channel,id),
                FOREIGN KEY(channel,id) REFERENCES rpc(channel,id) ON DELETE CASCADE)""")

    def close(self):
        self.db.close()

    def _pages(self, full):
        """Split the UTF-8 wire payload into pages that stay under max_response.

        Non-ASCII pages shrink so that even an ASCII-escaped transport envelope
        (up to six JSON characters per non-ASCII character) stays within the
        configured limit. Pure-ASCII payloads keep the full page budget.
        """
        raw = full.encode("utf-8")
        budget = self.page_chars
        if not full.isascii():
            budget = max(1024, min(budget, (self.max_response - 1024) // 3))
        chunks = []
        start = 0
        total = len(raw)
        while start < total:
            end = min(total, start + budget)
            while start < end < total and (raw[end] & 0xC0) == 0x80:
                end -= 1
            if end == start:  # defensive: a single character larger than budget
                end = min(total, start + 4)
                while end < total and (raw[end] & 0xC0) == 0x80:
                    end += 1
            chunks.append(raw[start:end].decode("utf-8"))
            start = end
        return raw, chunks

    def _paged(self, request_id, full, part):
        raw, chunks = self._pages(full)
        parts = len(chunks)
        if not 1 <= part <= parts:
            raise ToolError("invalid_arguments")
        return {"paged": {"request_id": request_id, "part": part, "parts": parts,
                          "bytes": len(raw),
                          "sha256": hashlib.sha256(raw).hexdigest(),
                          "data": chunks[part - 1]}}

    def _page_op(self, args, owner):
        if (set(args) != {"request_id", "part"} or not isinstance(args["request_id"], str)
                or type(args["part"]) is not int):
            raise ToolError("invalid_arguments")
        row = self.db.execute(
            "SELECT rpc.response FROM rpc LEFT JOIN rpc_owner USING (channel,id) "
            "WHERE rpc.channel=? AND rpc.id=? AND rpc_owner.owner IS ?",
            (self.channel, args["request_id"], owner),
        ).fetchone()
        if not row or not row[0]:
            raise ToolError("unknown_request")
        # The journal keeps the canonical ASCII encoding; re-encode the same
        # value into the compact UTF-8 wire form used by the first page.
        return self._paged(args["request_id"], wire_encode(json.loads(row[0])), args["part"])

    def _fit(self, request_id, response):
        """The response itself, or its first page when it exceeds max_response.

        The journal keeps the complete result, so a large answer is never lost and a
        retry with the same ID returns the same pages.
        """
        full = wire_encode(response)
        if len(full.encode("utf-8")) <= self.max_response:
            return response
        return {"result": self._paged(request_id, full, 1)}

    def fit(self, request_id, response):
        return self._fit(request_id, response)

    def _replay_safe(self, raw):
        try:
            request = json.loads(raw)
            args = request["args"]
            return (request["op"] == "tools.call" and args["tool"] in self.registry.replay_safe
                    and self.registry.permission(args["tool"]) != "deny")
        except (ValueError, KeyError, TypeError):
            return False

    def handle(self, request_id, raw, *, owner=None, page=True):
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

        # Serialize reservations across processes. Keep IDs reserved across credential
        # changes while allowing only the original credential to read a receipt.
        try:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT rpc.digest,rpc.response,rpc_owner.owner "
                "FROM rpc LEFT JOIN rpc_owner USING (channel,id) WHERE rpc.channel=? AND rpc.id=?", key
            ).fetchone()
            if row:
                self.db.commit()
                if row[2] != owner or row[0] != digest:
                    return {"error": "request_id_conflict"}
                if row[1]:
                    return self._fit(request_id, json.loads(row[1])) if page else json.loads(row[1])
                # Reserved but never completed (crash between the tool and the journal write).
                # Only a tool that is itself idempotent per request ID may be run again; for it
                # the retry replays its own durable receipt instead of repeating the effect.
                if not self._replay_safe(raw):
                    return {"error": "outcome_unknown"}
            else:
                self.db.execute("INSERT INTO rpc VALUES (?,?,?,NULL)", (*key, digest))
                if owner is not None:
                    self.db.execute("INSERT INTO rpc_owner VALUES (?,?,?)", (*key, owner))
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
            result = self._page_op(args, owner) if op == "response.page" else self.registry.call(op, args)
            response = {"result": result}
            encode(response)  # reject non-serializable results before they reach the journal
        except ToolError as exc:
            if exc.code == "storage_unavailable" and self._replay_safe(raw):
                return {"error": "retryable_storage_unavailable"}
            response = {"error": str(exc)}
        except (OSError, sqlite3.OperationalError):
            if self._replay_safe(raw):
                # Keep the reservation but leave the receipt open. The next attempt
                # can finish the tool's work using its own idempotency guarantees.
                return {"error": "retryable_storage_unavailable"}
            response = {"error": "tool_failed"}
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
        return self._fit(request_id, response) if page else response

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
            result.append(f"RESPONSE-{rid}: {wire_encode(response)}")
            if len(result) >= limit:
                break
        return result
