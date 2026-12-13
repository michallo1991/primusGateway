"""Small RPC registry and durable, at-most-once request journal."""
import hashlib
import json
import re
import sqlite3

ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
LINE = re.compile(r"REQUEST-([A-Za-z0-9_-]{1,64}):[ \t]*(.*)")
ANSWER = re.compile(r"RESPONSE-([A-Za-z0-9_-]{1,64}):")
MAX_REQUEST = 16000
MAX_RESPONSE = 32000


def encode(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


class ToolError(Exception):
    """Public, non-sensitive error code."""


class Registry:
    def __init__(self):
        self.tools = {}

    def add(self, name, handler, description, schema, *, enabled=False, read_only=False):
        if not re.fullmatch(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+", name) or name in self.tools:
            raise ValueError("invalid or duplicate tool name")
        self.tools[name] = (handler, {"name": name, "description": description,
                                      "arguments": schema, "read_only": read_only},
                            enabled and read_only)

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
        # Schemas describe the interface; handlers must validate all arguments.
        return entry[0](args["arguments"])


class Gateway:
    def __init__(self, registry, database, channel):
        self.registry = registry
        self.channel = channel
        self.db = sqlite3.connect(database, timeout=10)
        self.db.execute("""CREATE TABLE IF NOT EXISTS rpc (
            channel TEXT NOT NULL, id TEXT NOT NULL, digest TEXT NOT NULL,
            response TEXT, PRIMARY KEY(channel,id))""")
        self.db.commit()

    def close(self):
        self.db.close()

    def handle(self, request_id, raw):
        if not ID.fullmatch(request_id) or len(raw) > MAX_REQUEST:
            return {"error": "invalid_request"}
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        key = (self.channel, request_id)
        # Reserve before invoking code; crashes leave an explicit uncertain outcome.
        with self.db:
            row = self.db.execute("SELECT digest,response FROM rpc WHERE channel=? AND id=?", key).fetchone()
            if row:
                if row[0] != digest:
                    return {"error": "request_id_conflict"}
                return json.loads(row[1]) if row[1] else {"error": "outcome_unknown"}
            inserted = self.db.execute("INSERT OR IGNORE INTO rpc VALUES (?,?,?,NULL)", (*key, digest))
            if inserted.rowcount != 1:
                return {"error": "retry_same_id"}
        try:
            request = json.loads(raw, object_pairs_hook=unique, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            if not isinstance(request, dict) or set(request) - {"op", "args"}:
                raise ValueError()
            op, args = request.get("op"), request.get("args", {})
            if not isinstance(op, str) or not isinstance(args, dict):
                raise ValueError()
            response = {"result": self.registry.call(op, args)}
            encoded = encode(response)
            if len(encoded) > MAX_RESPONSE:
                response = {"error": "response_too_large"}
        except ToolError as exc:
            response = {"error": str(exc)}
        except (ValueError, RecursionError):
            response = {"error": "invalid_request"}
        except Exception:
            response = {"error": "tool_failed"}
        with self.db:
            self.db.execute("UPDATE rpc SET response=? WHERE channel=? AND id=?", (encode(response), *key))
        return response

    def responses(self, body, limit=8):
        """One response per unambiguous pending ID. Ignore prose and edited duplicates."""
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
            response = self.handle(rid, next(iter(payloads))) if len(payloads) == 1 else {"error": "request_id_conflict"}
            result.append(f"RESPONSE-{rid}: {encode(response)}")
            if len(result) >= limit:
                break
        return result
